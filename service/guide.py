"""Plain words for people: readable names, where an incident stands, and what to do next.

Everything here is computed by rules from what is stored (signals, agent runs, proposals and the
incident's history). Nothing here changes evidence or decides anything for a person.

    signal_names()  SIG-GH-7b4a903   -> "GitHub push 7b4a903"
                    SIG-JR-KAN-7     -> "Jira ticket KAN-7"
                    SIG-CN-193012-A1B2 -> "CartNow error A1B2"
                    SIG-SL-...       -> "Slack message 1" (Slack has no number of its own)
    assess()        which group an incident is in (Needs you, In progress, Resolved, Archived,
                    Deleted), one line saying why, whether it is solved, and when it archives
    related()       earlier incidents with the same failure (a problem that came back)
    rules_suggestion() the next step in words, built from rule-gathered facts; the LLM version
                    (service/suggest.py) may only rephrase these facts
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from lab4.guardrails import check_injection

QUIET_MINUTES = 30            # same as the Correlator's window: after it, no signal can join any more
ARCHIVE_HOURS = float(os.getenv("ARCHIVE_AFTER_HOURS", "24"))
RELATED_DAYS = 30
LOCAL_TIME = ZoneInfo(os.getenv("THREADLINE_TIMEZONE", "America/Toronto"))
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
CHANGE_SOURCES = {"github"}

SOURCE_NAMES = {"github": "GitHub", "cartnow": "CartNow", "jira": "Jira", "slack": "Slack",
                "monitor": "Monitor", "support": "Support"}
SOURCE_KINDS = {"github": "push", "cartnow": "error", "jira": "ticket", "slack": "message",
                "monitor": "alert", "support": "report"}
KIND_WORDS = {"investigate": "investigation step", "mitigate": "mitigation step", "communicate": "message to customers"}
PUSH = re.compile(r"^Push to (?P<repo>\S+) main by (?P<who>\S+): (?P<title>.*) \((?P<short>[0-9a-f]{7})\)$")
ERROR_NAME = re.compile(r"\b[A-Z][A-Za-z]*(?:Error|Exception)\b")
STOP = set("the and for with from this that are was were has have not but you your our its into onto then than "
           "there their them they what when which who will would can could cannot about after before over under "
           "please anyone else customer customers ticket report reported says said".split())


def parse(iso: str) -> datetime:
    return datetime.fromisoformat(iso)


def clock(iso: str) -> str:
    """7:31 PM, in ThreadLine's time zone. Built by hand: "%-I" does not exist on Windows."""
    t = parse(iso).astimezone(LOCAL_TIME)
    return f"{t.hour % 12 or 12}:{t.minute:02d} {'AM' if t.hour < 12 else 'PM'}"


def day(iso: str) -> str:
    t = parse(iso).astimezone(LOCAL_TIME)
    return f"{MONTHS[t.month - 1]} {t.day}"           # "Dec 14"; not strftime, which depends on the locale


# ---------------------------------------------------------------- readable names

def signal_names(thread: dict) -> dict[str, dict]:
    """signal id -> {"name": source and number, "detail": the gist in a few words}.

    The id stays the reference in the audit trail; the name is what a person reads."""
    names, counters = {}, {}
    for s in sorted(thread["signals"].values(), key=lambda s: parse(s["timestamp"])):
        sid, src, content = s["signal_id"], s["source"], s["content"]
        source = SOURCE_NAMES.get(src, src.title())
        kind = SOURCE_KINDS.get(src, "signal")
        push = PUSH.match(content) if src == "github" else None
        if push:
            name, detail = f"GitHub push {push['short']}", f'"{push["title"]}" by {push["who"]}'
        elif sid.startswith("SIG-GH-"):
            name, detail = f"GitHub push {sid[7:]}", content
        elif sid.startswith("SIG-JR-"):
            key = sid[7:]
            name, detail = f"Jira ticket {key}", re.sub(rf"^Ticket {re.escape(key)}:\s*", "", content)
        elif sid.startswith("SIG-CN-"):
            name, detail = f"CartNow error {sid.rsplit('-', 1)[-1]}", content
        else:                                # Slack, monitors, test signals: number them in this incident
            counters[src] = counters.get(src, 0) + 1
            name, detail = f"{source} {kind} {counters[src]}", content
        names[sid] = {"name": name, "detail": detail[:140], "source": source, "time": clock(s["timestamp"])}
    return names


def name_of(names: dict, signal_id: str | None) -> str:
    return (names.get(signal_id) or {}).get("name", signal_id or "")


def proposal_name(proposal: dict, names: dict) -> str:
    """APR-023 -> "rollback of GitHub push 7b4a903" (the number stays in small print)."""
    action = proposal.get("action") or {}
    rollback = action.get("rollback")
    if rollback:
        return f"rollback of {name_of(names, rollback.get('change_signal_id'))}"
    return KIND_WORDS.get(action.get("kind"), (action.get("kind") or "next step").replace("_", " "))


# ---------------------------------------------------------------- where an incident stands

def merge_of(pr_number: int, signals: list[dict]) -> dict | None:
    """The push that merged revert pull request #n (GitHub's merge or squash message names it)."""
    for s in signals:
        if s["source"] == "github" and (f"Merge pull request #{pr_number} " in s["content"]
                                        or f"(#{pr_number})" in s["content"]):
            return s
    return None


def _latest(entries: list[dict], *events: str) -> dict | None:
    found = [h for h in entries if h["event"] in events]
    return found[-1] if found else None


def assess(thread: dict, runs: list[dict], approvals: list[dict], history: list[dict],
           now: datetime | None = None) -> dict:
    """Where the incident stands, by rules only.

    group:        needs_you | in_progress | resolved | archived | deleted
    line:         one sentence, starting with what the reader must know
    needs_you:    a person has to act in ThreadLine (approve, reject, choose a service, review)
    solved:       ThreadLine considers it resolved, and solved_because says why
    archive_at:   when a resolved incident moves to Archived (24 hours after it was resolved)
    """
    now = now or datetime.now(timezone.utc)
    names = signal_names(thread)
    signals = sorted(thread["signals"].values(), key=lambda s: parse(s["timestamp"]))
    # A failure report is evidence; a message flagged by G2 (it tries to give orders) never is,
    # so it can neither keep an incident open nor say that a fix did not work.
    failures = [s for s in signals if s["source"] not in CHANGE_SOURCES and not check_injection(s["content"])]
    runs = [r for r in runs if r["status"] != "duplicate_ignored"]
    last = runs[-1] if runs else None
    result = last["result"] if last else {}
    pending = next((p for p in approvals if p["status"] == "pending"), None)
    out = {"group": "in_progress", "line": "", "needs_you": False, "solved": False, "solved_because": None,
           "resolved_at": None, "archive_at": None, "stage": "watching", "facts": []}
    fact = lambda text, ids=(): out["facts"].append({"text": text, "signal_ids": [i for i in ids if i]})

    change = (result.get("attribution") or {}).get("attributed_change_signal_id")
    if change:
        fact(f"The Change Attributor suspects {name_of(names, change)} "
             f"({(result.get('attribution') or {}).get('confidence', 'unknown')} confidence); a person must confirm it.",
             [change])
    if failures:
        fact(f"{len(failures)} failure report{'s' if len(failures) != 1 else ''} so far, the latest is "
             f"{name_of(names, failures[-1]['signal_id'])} at {clock(failures[-1]['timestamp'])}: "
             f"\"{failures[-1]['content'][:120]}\"", [failures[-1]["signal_id"]])

    if thread["status"] == "deleted":
        h = _latest(history, "deleted") or {}
        out.update(group="deleted", stage="deleted",
                   line=f"Deleted{' by ' + h['by'] if h.get('by') else ''}. Kept for the record; nothing to do.")
        return out
    if thread["status"] == "archived":
        h = _latest(history, "archived") or {}
        out.update(group="archived", stage="archived", solved=True, solved_because=h.get("reason"),
                   line=f"Archived{' on ' + day(h['at']) if h.get('at') else ''}: {h.get('reason') or 'resolved and quiet'}. "
                        "Restore it to work on it again.")
        return out

    # 1. Something waits for a decision in ThreadLine.
    if pending:
        what = proposal_name(pending, names)
        out.update(group="needs_you", needs_you=True, stage="decide_rollback" if pending["action"].get("rollback") else "decide",
                   line=f"Needs you: approve or reject the {what}.")
        fact(f"Waiting for a decision: the {what} ({pending['proposal_id']}).", pending["action"].get("cited_signals", [])[:3])
        return out
    review_after = None
    if last and result.get("status") == "needs_human_review":
        since = parse(last["finished_at"]).replace(microsecond=0) if last.get("finished_at") else None
        review_after = next((h for h in reversed(history) if h["event"] == "reviewed"
                             and (since is None or parse(h["at"]) >= since)), None)
        if not review_after:
            reason = result.get("review_reason")
            line = {"missing_service": "Needs you: choose which service this is about, then the agents continue.",
                    "injection_flagged": "Needs you: a message here tries to give orders to the agents. Review it.",
                    "summary_rejected": "Needs you: the summary failed its grounding check twice. Read the evidence.",
                    }.get(reason, "Needs you: review this incident.")
            out.update(group="needs_you", needs_you=True, stage=reason or "review", line=line)
            if reason == "injection_flagged":
                flagged = [e for e in last.get("trace", []) if e.get("event") == "skip_action_drafter"]
                ids = (flagged[-1]["payload"].get("signals") if flagged else []) or []
                fact("A message tries to give orders to the agents, so nothing was drafted: "
                     + ", ".join(name_of(names, i) for i in ids), ids)
            elif reason == "missing_service":
                fact("No known service is named, so the agents stopped before drafting anything.",
                     [failures[-1]["signal_id"]] if failures else [])
            return out

    # 2. A rollback was approved: is the revert merged, and did the failures stop?
    opened = [p for p in approvals if p["status"] == "approved" and (p.get("execution") or {}).get("status") == "pr_opened"]
    if opened:
        p = opened[-1]
        number = p["execution"]["number"]
        merge = merge_of(number, signals)
        if not merge:
            out.update(stage="merge_pr", line=f"Waiting on GitHub: someone must merge revert pull request #{number}. "
                                              "Nothing to approve in ThreadLine.")
            fact(f"{p.get('decided_by')} approved the rollback; ThreadLine opened revert pull request #{number}, "
                 "which is not merged yet.", [p["action"]["rollback"].get("change_signal_id")])
            return out
        after = [s for s in failures if parse(s["timestamp"]) > parse(merge["timestamp"])]
        if after:
            out.update(group="needs_you", needs_you=True, stage="fix_failed",
                       line=f"Needs you: {name_of(names, after[-1]['signal_id'])} arrived after revert pull request "
                            f"#{number} was merged, so the fix may not have worked.")
            fact(f"Revert pull request #{number} was merged at {clock(merge['timestamp'])} "
                 f"({name_of(names, merge['signal_id'])}), and {len(after)} failure report"
                 f"{'s' if len(after) != 1 else ''} arrived after it.", [merge["signal_id"], after[-1]["signal_id"]])
            return out
        return _resolved(out, merge["timestamp"], history, now,
                         f"revert pull request #{number} was merged at {clock(merge['timestamp'])} and no failure has arrived since",
                         [merge["signal_id"]], stage="resolved_by_revert")

    # 3. A person decided (approved, rejected) or reviewed, and nothing new failed after that.
    decided = [p for p in approvals if p.get("decided_at") and p["status"] in ("approved", "rejected")]
    marks = [{"at": p["decided_at"], "by": p.get("decided_by"), "what": f"{p['status']} the {proposal_name(p, names)}"}
             for p in decided]
    if review_after:
        marks.append({"at": review_after["at"], "by": review_after["by"], "what": "reviewed it"})
    if marks:
        mark = max(marks, key=lambda m: parse(m["at"]))
        return _quiet(out, mark["at"], failures, history, now,
                      f"{mark['by']} {mark['what']} at {clock(mark['at'])}", stage="decided")

    # 4. Only code changes so far, or the agents are still waiting for more.
    if not failures:
        return _quiet(out, thread["last_activity"], failures, history, now, "only code changes arrived",
                      stage="code_only")
    out.update(line="No action needed yet: ThreadLine is collecting signals.", stage="watching")
    return out


def _quiet(out, since_iso, failures, history, now, what, stage):
    """Resolved once QUIET_MINUTES pass with no failure after `since`; until then, watching."""
    since = parse(since_iso)
    later = [s for s in failures if parse(s["timestamp"]) > since]
    if later:                                  # the agents will have run again; treat as watching
        out.update(stage="watching", line="No action needed yet: new signals arrived after the last decision.")
        return out
    done = since + timedelta(minutes=QUIET_MINUTES)
    if now < done:
        out.update(stage=f"{stage}_watching",
                   line=f"No action needed: {what}. ThreadLine calls it resolved at {clock(done.isoformat())} "
                        "if no failure arrives.")
        out["facts"].append({"text": f"{what[0].upper() + what[1:]}; no failure has arrived since.", "signal_ids": []})
        return out
    return _resolved(out, done.isoformat(), history, now,
                     f"{what}, and nothing failed in the {QUIET_MINUTES} minutes after", [], stage=f"resolved_{stage}")


def _resolved(out, at_iso, history, now, because, ids, stage):
    archive_at = parse(at_iso) + timedelta(hours=ARCHIVE_HOURS)
    restored = _latest(history, "restored")
    if restored and parse(restored["at"]) > parse(at_iso):   # a person brought it back: count from then
        archive_at = parse(restored["at"]) + timedelta(hours=ARCHIVE_HOURS)
    out.update(group="resolved", solved=True, solved_because=because, resolved_at=at_iso, stage=stage,
               archive_at=archive_at.isoformat(timespec="seconds"),
               line=f"Resolved: {because}. Moves to Archived on {day(archive_at.isoformat())} at {clock(archive_at.isoformat())}.")
    out["facts"].append({"text": f"Resolved: {because}.", "signal_ids": ids})
    return out


def archive_due(assessment: dict, now: datetime | None = None) -> bool:
    now = now or datetime.now(timezone.utc)
    return assessment["group"] == "resolved" and assessment["archive_at"] is not None \
        and now >= parse(assessment["archive_at"])


# ---------------------------------------------------------------- a problem that came back

def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z][a-z_]{2,}", text.lower()) if w not in STOP}


def similar(a: str, b: str) -> str | None:
    """Why two failure reports look like the same problem, or None.
    Same error name (ZeroDivisionError), or at least 60 percent of the words in common."""
    shared = set(ERROR_NAME.findall(a)) & set(ERROR_NAME.findall(b))
    if shared:
        return f"the same error, {sorted(shared)[0]}"
    wa, wb = _words(a), _words(b)
    if len(wa) >= 3 and len(wb) >= 3 and len(wa & wb) / len(wa | wb) >= 0.6:
        return "a very similar report"
    return None


def related(thread: dict, threads: list[dict], now: datetime | None = None) -> list[dict]:
    """Earlier incidents (any state except deleted, within 30 days) with the same failure.
    Newest first; each says why it matches."""
    now = now or datetime.now(timezone.utc)
    mine = [s for s in thread["signals"].values() if s["source"] not in CHANGE_SOURCES]
    if not mine:
        return []
    first = min(parse(s["timestamp"]) for s in thread["signals"].values())
    found = []
    for other in threads:
        if other["thread_id"] == thread["thread_id"] or other["status"] == "deleted":
            continue
        if thread["service"] and other["service"] and thread["service"] != other["service"]:
            continue
        if parse(other["last_activity"]) > first or now - parse(other["last_activity"]) > timedelta(days=RELATED_DAYS):
            continue
        for s in mine:
            why = next((w for o in other["signals"].values() if o["source"] not in CHANGE_SOURCES
                        for w in [similar(s["content"], o["content"])] if w), None)
            if why:
                found.append({"thread_id": other["thread_id"], "why": why, "status": other["status"],
                              "last_activity": other["last_activity"]})
                break
    return sorted(found, key=lambda r: parse(r["last_activity"]), reverse=True)


def related_line(found: list[dict]) -> str:
    """"This looks like THR-009 (archived): the same error, ZeroDivisionError. It is the 2nd time."""
    if not found:
        return ""
    top = found[0]
    state = {"archived": "archived", "open": "earlier"}.get(top["status"], top["status"])
    times = len(found) + 1
    nth = {2: "2nd", 3: "3rd"}.get(times, f"{times}th")
    return f"Seen before: this looks like {top['thread_id']} ({state}, {day(top['last_activity'])}), {top['why']}. This is the {nth} time."


# ---------------------------------------------------------------- the next step, by rules

def rules_suggestion(thread: dict, assessment: dict, approvals: list[dict], found: list[dict]) -> dict:
    """What a person should do next, in words, from the facts the rules gathered. Never states a cause."""
    names = signal_names(thread)
    stage = assessment["stage"]
    failures = [s for s in sorted(thread["signals"].values(), key=lambda s: parse(s["timestamp"]))
                if s["source"] not in CHANGE_SOURCES]
    errors = [f for f in failures if f["source"] in ("cartnow", "monitor")] or failures   # an error says most
    latest = name_of(names, failures[-1]["signal_id"]) if failures else "the latest signal"
    error = name_of(names, errors[-1]["signal_id"]) if errors else latest
    pending = next((p for p in approvals if p["status"] == "pending"), None)
    service = thread["service"] or "the service"
    ids = [failures[-1]["signal_id"]] if failures else []
    if stage in ("decide_rollback", "fix_failed"):
        ids = [errors[-1]["signal_id"]] if errors else ids
    if stage == "decide_rollback":
        change = name_of(names, pending["action"]["rollback"]["change_signal_id"])
        text = (f"Open {change} and {error} side by side. If the push touched the code in that error, approve the rollback "
                f"and ThreadLine opens a revert pull request for you to merge; if it did not, reject it and say why.")
        ids = [pending["action"]["rollback"]["change_signal_id"]] + ids
    elif stage == "decide":
        text = (f"Read {latest}, then approve the {proposal_name(pending, names)} to record that the {service} owner "
                f"is looking at it, or reject it if this is not a real problem.")
    elif stage == "missing_service":
        text = f"Read {latest} and choose the product area it describes under Next step; the agents then continue."
    elif stage == "injection_flagged":
        text = ("Do not follow the instructions in the flagged message. Check whether it also describes a real problem, "
                "then mark the incident as reviewed, or delete it if it is a test.")
    elif stage == "summary_rejected":
        text = "Read the exact quotes under Evidence and record your review; no unchecked summary is shown."
    elif stage == "merge_pr":
        p = [a for a in approvals if (a.get("execution") or {}).get("status") == "pr_opened"][-1]
        text = (f"Merge revert pull request #{p['execution']['number']} on GitHub, then try the checkout once. "
                "ThreadLine marks this resolved when no failure arrives after the merge.")
    elif stage == "fix_failed":
        text = (f"The errors continued after the revert, so look beyond the reverted push: compare {error} with the "
                f"earlier reports and ask the {service} owner to investigate.")
    elif stage.startswith("resolved"):
        text = (f"Nothing to do. Optionally confirm {service} works for a customer; ThreadLine archives this on "
                f"{day(assessment['archive_at'])}.")
    elif stage.endswith("_watching"):
        text = "Nothing to do now. ThreadLine keeps watching and calls this resolved if no failure arrives."
    elif stage in ("deleted", "archived"):
        text = "Nothing to do. Restore it only if the problem comes back."
    else:
        text = "Nothing to decide yet. ThreadLine runs the agents again when the next signal arrives."
    if found and not stage.startswith("resolved") and stage not in ("deleted", "archived"):
        text = f"This happened before in {found[0]['thread_id']}: open it to see what fixed it last time. " + text
    return {"text": text, "by": "rules", "signal_ids": [i for i in ids if i]}
