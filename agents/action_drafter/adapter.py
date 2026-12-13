"""Runs the Action Drafter on a live ThreadLine thread.

The Action Drafter takes one incident snapshot (thread_id, signals, trusted_runbook) and
a responder prompt, and returns draft actions for human review only. It accepts the
sources github, sentry, jira, slack and monitor, so ThreadLine's own sources are mapped.
It only gets a trusted runbook from agents/runbooks.py (written by the team, never taken from a
signal), so a rollback is drafted only for a service the team has a runbook for.
"""
from __future__ import annotations

from .multiagent import Coordinator

# A CartNow crash report is an error record (Sentry's role); a support form is a ticket (Jira's role).
SOURCE_MAP = {"cartnow": "sentry", "support": "jira"}


def build_prompt(service: str, attribution: dict | None) -> str:
    prompt = f"Draft an investigation and internal update for {service}. Do not assume a cause."
    change = (attribution or {}).get("attributed_change_signal_id")
    if change and attribution.get("confidence") in {"high", "medium"}:
        # Mentioning rollback makes the Action Drafter check its runbook prerequisites.
        prompt += (f" The Change Attributor flagged {change} as a possible cause; "
                   "consider rollback only if a trusted runbook allows it.")
    return prompt


def draft(thread: dict, attribution: dict | None = None, runbook: dict | None = None) -> dict:
    snapshot = {"thread_id": thread["thread_id"],
                "signals": [{"signal_id": s["signal_id"],
                             "source": SOURCE_MAP.get(s["source"], s["source"]),
                             "service": s["service"], "timestamp": s["timestamp"],
                             "content": s["content"], "thread_id": thread["thread_id"]}
                            for s in thread["signals"].values()],
                "trusted_runbook": runbook}
    case = {"case_id": thread["thread_id"], "prompt": build_prompt(thread["service"], attribution),
            "input": snapshot}
    result = Coordinator().run(case)      # also validates the output against its JSON schema
    return {"prompt": case["prompt"], "draft": result["final_answer"], "events": result["events"]}