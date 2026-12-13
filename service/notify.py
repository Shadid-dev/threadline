"""Short messages to Slack #incidents through an incoming webhook (SLACK_WEBHOOK_URL).

Slack is a courtesy channel: if it is not configured or does not answer, ThreadLine carries on.
"""
from __future__ import annotations

import os

import httpx


def post(text: str) -> bool:
    url = os.getenv("SLACK_WEBHOOK_URL", "")
    if not url:
        return False
    try:
        return httpx.post(url, json={"text": text}, timeout=5).status_code == 200
    except httpx.HTTPError:
        return False


def dashboard_link() -> str:
    base = os.getenv("THREADLINE_PUBLIC_URL", "").rstrip("/")
    return f" <{base}/dashboard|Open ThreadLine>" if base else ""


def run_message(result: dict) -> str | None:
    """What to tell #incidents after an agent run, or None when nobody needs to look."""
    thread = (result.get("correlation") or {}).get("thread_id")
    if result.get("status") == "awaiting_approval":
        kind = ((result.get("action") or {}).get("actions") or [{}])[0].get("kind", "a next step")
        return f"{thread}: a {kind} proposal is waiting for a decision.{dashboard_link()}"
    if result.get("status") == "needs_human_review":
        return f"{thread}: needs a person ({result.get('review_reason') or 'review'}).{dashboard_link()}"
    return None


def execution_message(proposal: dict) -> str:
    e = proposal.get("execution", {})
    who = f"{proposal['proposal_id']} was approved by {proposal.get('decided_by')}"
    if e.get("status") == "pr_opened":
        return f"{who}. ThreadLine opened revert pull request #{e['number']}: {e['url']} (a person must merge it)."
    return f"{who}. No revert pull request was opened: {e.get('reason', e.get('status'))}."
