"""Short messages to Slack #incidents through an incoming webhook (SLACK_WEBHOOK_URL).

Each message says which tools the evidence came from, which code change the Change Attributor
suspects, whether a person is needed (the line from service/guide.py), whether the same failure was
seen in an earlier incident, and links straight to that incident on the dashboard. A notice is also
posted when a merged revert resolves an incident, and when a failure arrives after the merge.
Slack is a courtesy channel: if it is not configured or does not answer, ThreadLine carries on.
"""
from __future__ import annotations

import os
import re

import httpx

from service import guide

SOURCE_NAMES = {"github": "GitHub", "cartnow": "CartNow", "jira": "Jira", "slack": "Slack",
                "monitor": "Monitor", "support": "Support"}
KIND_NAMES = {"investigate": "investigation", "mitigate": "mitigation", "communicate": "communication"}
REASON_WORDS = {"missing_service": "no service could be identified",
                "injection_flagged": "a signal tries to give orders to the agents",
                "summary_rejected": "the summary failed the grounding check twice",
                "tool_denied": "a guardrail blocked an agent's tool call"}
PUSH = re.compile(r"^Push to (?P<repo>\S+) main by (?P<who>\S+): (?P<title>.*) \((?P<short>[0-9a-f]{7})\)$")


def post(text: str) -> bool:
    url = os.getenv("SLACK_WEBHOOK_URL", "")
    if not url:
        return False
    try:
        return httpx.post(url, json={"text": text}, timeout=5).status_code == 200
    except httpx.HTTPError:
        return False


def dashboard_link(thread_id: str | None = None) -> str:
    """A Slack link that opens the dashboard on this incident (or the dashboard when no id)."""
    base = os.getenv("THREADLINE_PUBLIC_URL", "").rstrip("/")
    if not base:
        return ""
    if thread_id:
        return f" <{base}/dashboard?thread={thread_id}|Open {thread_id} in ThreadLine>"
    return f" <{base}/dashboard|Open ThreadLine>"


def with_article(words: str) -> str:
    return ("an " if words[:1].lower() in "aeiou" else "a ") + words


def joined(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def sources_of(thread: dict | None) -> list[str]:
    seen = []
    for signal in sorted((thread or {}).get("signals", {}).values(), key=lambda s: s["timestamp"]):
        name = SOURCE_NAMES.get(signal["source"], signal["source"])
        if name not in seen:
            seen.append(name)
    return seen


def suspect(result: dict, thread: dict | None) -> str:
    """The suspected change in words, e.g. GitHub push 7b4a903 by Shadid-dev, "Fix totals" (high confidence)."""
    attribution = result.get("attribution") or {}
    change = attribution.get("attributed_change_signal_id")
    if not change:
        return ""
    content = ((thread or {}).get("signals", {}).get(change) or {}).get("content", "")
    match = PUSH.match(content)
    what = f'GitHub push {match["short"]} by {match["who"]}, "{match["title"]}"' if match \
        else guide.name_of(guide.signal_names(thread), change) if thread else change
    return f" Likely trigger: {what} ({attribution.get('confidence', 'unknown')} confidence)."


TOLD_STAGES = {"fix_failed", "resolved_by_revert"}    # posted even though no agent asks anything


def notice_key(result: dict, thread: dict | None, assessment: dict | None = None) -> tuple | None:
    """What a notice would say, in a comparable form: an identical notice is not posted twice."""
    status = result.get("status")
    stage = (assessment or {}).get("stage")
    if stage in TOLD_STAGES:
        return (stage, len((thread or {}).get("signals", {})) if stage == "fix_failed" else 0)
    if status not in ("awaiting_approval", "needs_human_review"):
        return None
    kind = ((result.get("action") or {}).get("actions") or [{}])[0].get("kind")
    attribution = (result.get("attribution") or {}).get("attributed_change_signal_id")
    return (status, kind, bool(result.get("rollback")), result.get("review_reason"),
            tuple(sources_of(thread)), attribution)


def run_message(result: dict, thread: dict | None = None, assessment: dict | None = None,
                seen_before: str = "") -> str | None:
    """What to tell #incidents after an agent run, or None when nobody needs to look.
    Every notice starts with "THR-n, " so service/sources.py never reads it back as a signal."""
    thread_id = (result.get("correlation") or {}).get("thread_id")
    service = (thread or {}).get("service") or "unknown service"
    signals = len((thread or {}).get("signals", {}))
    found = sources_of(thread)
    head = f"{thread_id}, {service} incident"
    if found:
        head += f": {signals} signal{'s' if signals != 1 else ''} from {joined(found)}."
    else:
        head += "."
    stage = (assessment or {}).get("stage")
    again = f" {seen_before}" if seen_before and stage != "resolved_by_revert" else ""
    if stage in TOLD_STAGES:
        return f"{head} {assessment['line']}{again}{dashboard_link(thread_id)}"
    if result.get("status") == "awaiting_approval":
        kind = ((result.get("action") or {}).get("actions") or [{}])[0].get("kind", "next step")
        what = "rollback" if result.get("rollback") else KIND_NAMES.get(kind, kind)
        line = assessment["line"] if assessment and assessment.get("needs_you") else \
            f"{with_article(what).capitalize()} proposal is waiting for a decision."
        return f"{head}{suspect(result, thread)} {line}{again}{dashboard_link(thread_id)}"
    if result.get("status") == "needs_human_review":
        reason = REASON_WORDS.get(result.get("review_reason"), "it needs a review")
        return f"{head} It needs a person: {reason}.{again}{dashboard_link(thread_id)}"
    return None


def execution_message(proposal: dict) -> str:
    e = proposal.get("execution", {})
    who = f"{proposal['proposal_id']} was approved by {proposal.get('decided_by')}"
    link = dashboard_link(proposal.get("thread_id"))
    if e.get("status") == "pr_opened":
        return (f"{who}. ThreadLine opened revert pull request #{e['number']}: {e['url']} "
                f"(a person must merge it).{link}")
    return f"{who}. No revert pull request was opened: {e.get('reason', e.get('status'))}.{link}"
