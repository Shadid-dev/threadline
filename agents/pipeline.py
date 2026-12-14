"""ThreadLine's integrated pipeline: all five agents on every new signal.

    signal -> G1-G3 guardrails -> Correlator -> thread
              (an incident the signal names, e.g. ticket KAN-7, comes first; see named_incident)
           -> Change Attributor   (which code change most likely triggered it)
           -> revert PR already open for that change? record the signal, ask nobody again
           -> Narrator            (Gemini when available, rules otherwise)
           -> Grounding Validator (rejected? one retry with the rules summary)
           -> Action Drafter      (a draft; a rollback only with a trusted runbook)
           no service known?  -> a person chooses it on the dashboard -> reassess() continues from here
           -> approval queue (H1)  -> a named person decides (H2), audit log (H3)
           -> approved rollback   -> the executor opens a revert pull request (a person merges it)

It reuses the guardrails, Correlator, store and queue of lab4.system.Orchestrator, so the
Lab 4 behaviour and tests stay unchanged; only the specialist agents are replaced.
"""
from __future__ import annotations

import copy
import os
import re
from datetime import datetime

from lab4.guardrails import ToolDenied, check_cause_words, check_injection, guard_signal
from lab4.system import Orchestrator, validate_signal

from .action_drafter import adapter as action_drafter
from .change_attributor import adapter as change_attributor
from .grounding_validator.validator import GroundingValidator
from .narrator import adapter as narrator
from .runbooks import rollback_runbook

CHANGE_SOURCES = {"github"}     # sources that report code changes, not failures
MERGE = re.compile(r"Merge pull request #(\d+) |\(#(\d+)\)")   # GitHub's merge and squash messages


def ticket_key(signal_id: str) -> str | None:
    """SIG-JR-KAN-7 -> KAN-7 (a Jira ticket is often named by its key alone)."""
    return signal_id[len("SIG-JR-"):] if signal_id.startswith("SIG-JR-") else None


def names(text: str, signal_id: str) -> bool:
    """Does this text name that signal, by its id or (for a Jira ticket) by its key?"""
    key = ticket_key(signal_id)
    return signal_id in text or bool(key and re.search(rf"(?<![A-Z0-9-]){re.escape(key)}(?![0-9])", text))


class ThreadLinePipeline(Orchestrator):
    def __init__(self, store=None, queue=None):
        super().__init__(mode="dynamic", store=store, queue=queue)
        self.grounding_validator = GroundingValidator()
        if os.getenv("GROUNDING_LLM_JUDGE") != "1":
            self.grounding_validator.client = None     # rules only unless the Gemini judge is switched on

    def run(self, signal):
        self.events = []
        signal = validate_signal(signal)                       # G1
        signal = guard_signal(signal)                          # G2 + G3
        guards = {"injection_detected": signal.pop("injection_detected"),
                  "redactions": signal.pop("redactions"), "cause_words": []}
        self.emit("Guardrails", "input_check", guards)
        result = {"correlation": None, "attribution": None, "summary": None, "validation": None,
                  "action": None, "status": "needs_human_review", "review_reason": None,
                  "executed_actions": [], "guardrails": guards}
        # A signal that names a ticket or signal already in an open incident belongs with it,
        # even when no service is known (the CartNow Help form posts the same ticket to Jira and Slack).
        named = self.named_incident(signal)
        if named:
            self.emit("Manager", "named_incident", named)
        if hasattr(self.store, "reference"):
            self.store.reference = named and named["thread_id"]
            self.store.reference_any_time = bool(named and named.get("any_time"))
        try:
            thread, decision = self.correlator.decide(signal, self.store, self.emit)
        except ToolDenied as exc:
            self.emit("Guardrails", "tool_denied", {"agent": "Correlator", "reason": str(exc)})
            result["review_reason"] = "tool_denied"
            return self.finish(result)
        finally:
            if hasattr(self.store, "reference"):
                self.store.reference = None
                self.store.reference_any_time = False
        result["correlation"] = decision
        if decision["decision"] == "duplicate":
            result["status"] = "duplicate_ignored"
            return self.finish(result)

        # A code change is context, not an incident: keep it in the thread and ask nobody.
        # The agents run when a failure or a report arrives (a crash, an alert, a ticket, a message).
        if signal["source"] in CHANGE_SOURCES:
            result["status"] = "context_only"
            self.emit("Manager", "context_only", {"reason": "a code change is context; the agents run when a failure or report arrives"})
            return self.finish(result)
        return self.analyse(thread, result, guards, decision)

    def reassess(self, thread_id: str, by: str):
        """A person named the service of an incident the agents could not place. The agents continue
        from the Change Attributor; nothing earlier is repeated and no signal is changed."""
        self.events = []
        thread = copy.deepcopy(next(t for t in self.store.threads if t["thread_id"] == thread_id))
        flagged_any = any(check_injection(s["content"]) for s in thread["signals"].values())
        guards = {"injection_detected": flagged_any, "redactions": 0, "cause_words": []}
        decision = {"decision": "service_assigned", "thread_id": thread_id, "requires_review": False,
                    "state_changed": True, "by": by}
        self.emit("Manager", "service_assigned", {"by": by, "service": thread["service"]})
        result = {"correlation": decision, "attribution": None, "summary": None, "validation": None,
                  "action": None, "status": "needs_human_review", "review_reason": None,
                  "executed_actions": [], "guardrails": guards}
        return self.analyse(thread, result, guards, decision)

    def named_incident(self, signal: dict) -> dict | None:
        """The open incident whose signals this one names, or which names this one."""
        threads = getattr(self.store, "threads", [])
        merged = self.merged_revert(signal, threads)
        if merged:
            return merged
        when = datetime.fromisoformat(signal["timestamp"])
        near = lambda t: abs((when - datetime.fromisoformat(t["last_activity"])).total_seconds()) <= 1800
        for thread in sorted((t for t in threads if t["status"] == "open" and near(t)),
                             key=lambda t: datetime.fromisoformat(t["last_activity"]), reverse=True):
            for other in thread["signals"].values():
                if other["signal_id"] == signal["signal_id"]:
                    continue
                if names(signal["content"], other["signal_id"]) or names(other["content"], signal["signal_id"]):
                    return {"thread_id": thread["thread_id"], "linked_signal": other["signal_id"],
                            "reason": "one signal names the other (a ticket key or a signal id)"}
        return None

    def merged_revert(self, signal: dict, threads: list[dict]) -> dict | None:
        """A push that merges a revert pull request ThreadLine opened belongs to that incident, however
        long after the approval it comes: it is how ThreadLine learns the fix is in (service/guide.py)."""
        match = MERGE.search(signal["content"]) if signal["source"] in CHANGE_SOURCES else None
        load = getattr(self.queue, "_load", None)
        if not match or load is None:
            return None
        number = int(match.group(1) or match.group(2))
        open_ids = {t["thread_id"] for t in threads if t["status"] == "open"}
        for p in load():
            execution = p.get("execution") or {}
            if execution.get("status") == "pr_opened" and execution.get("number") == number and p["thread_id"] in open_ids:
                return {"thread_id": p["thread_id"], "linked_signal": None, "any_time": True,
                        "reason": f"merges revert pull request #{number}, which ThreadLine opened for this incident"}
        return None

    def analyse(self, thread, result, guards, decision):
        """Everything after the Correlator: the four specialist agents and the approval queue."""
        # The agents read each signal under its incident's service when the signal named none
        # (the Correlator joined it, or a person chose the service). Stored evidence is not changed.
        thread = copy.deepcopy(thread)
        for signal in thread["signals"].values():
            signal["service"] = signal["service"] or thread["service"]
        # Change Attributor: which code change, if any, most likely triggered this thread.
        result["attribution"] = change_attributor.attribute(thread)
        self.emit("Change Attributor", "decision", result["attribution"])

        # A person already approved undoing this change and the revert pull request is open.
        # Failures keep arriving until the fix is merged and deployed: record them, ask nobody again.
        opened = self.revert_already_opened(thread["thread_id"], result["attribution"])
        if opened:
            result["status"] = "rollback_in_progress"
            result["rollback_pr"] = opened
            self.emit("Manager", "rollback_in_progress",
                      {"reason": "a revert pull request for this change is already open; nothing new is drafted",
                       **opened})
            return self.finish(result)

        # Narrator, checked by the Grounding Validator; one retry with the rules summary.
        evidence = narrator.to_evidence(thread)
        narration = narrator.narrate(thread)
        self.emit("Narrator", "proposal", {"mode": narration["mode"], "summary": narration["summary"]})
        verdict = self.grounding_validator.review(narration["summary"], evidence)
        self.emit("Grounding Validator", "verdict", verdict)
        if not verdict["approved"] and narration["mode"] != "rules":
            self.emit("Manager", "retry_narrator", {"reason": verdict["errors"], "mode": "rules"})
            narration = {"mode": "rules", "fallback_reason": "rejected_by_grounding_validator",
                         "summary": narrator.rules_summary(thread["thread_id"], evidence)}
            verdict = self.grounding_validator.review(narration["summary"], evidence)
            self.emit("Grounding Validator", "verdict", verdict)
        result["validation"] = verdict
        # Signals that try to give orders to the agents (G2). They stay in the thread as evidence only.
        flagged = [s["signal_id"] for s in thread["signals"].values() if check_injection(s["content"])]
        if not verdict["approved"]:
            self.emit("Manager", "escalate", {"reason": "summary rejected twice"})
            # When every signal is flagged no valid summary is possible, so the real reason is the G2 flag.
            result["review_reason"] = "injection_flagged" if flagged else "summary_rejected"
            return self.finish(result)
        result["summary"] = narration
        # G7: a quoted signal may claim a cause nobody verified; show the reviewer.
        claims_text = " ".join(c["text"] for c in narration["summary"]["claims"])
        guards["cause_words"] = check_cause_words(claims_text)

        # No action for a thread where any signal tries to give orders (G2) or the service is unknown.
        # The incident's service counts: a signal without one may join an incident that has one.
        missing = thread["service"] is None
        if decision.get("requires_review") and not missing:
            self.emit("Manager", "service_from_incident", {"service": thread["service"]})
        if flagged or missing:
            self.emit("Manager", "skip_action_drafter",
                      {"reason": "possible prompt injection" if flagged else "service missing", "signals": flagged})
            result["review_reason"] = "injection_flagged" if flagged else "missing_service"
            return self.finish(result)

        runbook = rollback_runbook(thread["service"], result["attribution"])
        drafting = action_drafter.draft(thread, result["attribution"], runbook)
        self.emit("Action Drafter", "proposal", {"prompt": drafting["prompt"], "draft": drafting["draft"]})
        result["action"] = drafting["draft"]
        result["status"] = "awaiting_approval"
        if self.queue is not None:
            first = drafting["draft"]["actions"][0] if drafting["draft"]["actions"] else {}
            proposal = {"kind": first.get("kind"), "proposal": first.get("proposal"),
                        "cited_signals": drafting["draft"]["signal_ids"],
                        "missing_data": drafting["draft"]["missing_data"],
                        "requires_human_approval": True}          # G6: checked again by the queue on approval
            if first.get("kind") == "mitigate" and runbook:
                # The only action ThreadLine can carry out after approval (see service/executor.py).
                proposal["rollback"] = {"change_signal_id": runbook["rollback_of"],
                                        "repository": runbook["repository"], "runbook_id": runbook["runbook_id"]}
                result["rollback"] = proposal["rollback"]
            result["approval_id"] = self.queue.submit(thread["thread_id"], proposal, guards)
            self.emit("Manager", "queued_for_approval", {"approval_id": result["approval_id"]})
        return self.finish(result)

    def revert_already_opened(self, thread_id: str, attribution: dict | None) -> dict | None:
        """The approved proposal whose revert pull request undoes the suspected change, if any."""
        change = (attribution or {}).get("attributed_change_signal_id")
        for_thread = getattr(self.queue, "for_thread", None)        # the Lab 4 queue has no history
        if not change or for_thread is None:
            return None
        for p in for_thread(thread_id):
            execution = p.get("execution") or {}
            if (p.get("status") == "approved" and execution.get("status") == "pr_opened"
                    and (p["action"].get("rollback") or {}).get("change_signal_id") == change):
                return {"approval_id": p["proposal_id"], "change_signal_id": change,
                        "number": execution.get("number"), "url": execution.get("url")}
        return None

