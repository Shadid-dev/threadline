"""Source adapters: turn a tool's own webhook message into ThreadLine's 5-field signal.

GitHub (push events), Slack (messages in #incidents) and Jira (new tickets). Each tool signs
every delivery with a secret shared only with ThreadLine, so anything unsigned is rejected.
"""
from __future__ import annotations

import hashlib
import hmac
import time
from datetime import datetime, timezone

# Which product area each repository belongs to.
REPO_SERVICES = {"cartnow": "checkout"}
KNOWN_SERVICES = sorted(set(REPO_SERVICES.values()))


def verify_signature(secret: str, body: bytes, signature_header: str | None) -> bool:
    """GitHub (X-Hub-Signature-256) and Jira (X-Hub-Signature) both send sha256=<HMAC of the raw body>."""
    if not secret or not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header)   # constant-time comparison


verify_github_signature = verify_signature


def verify_slack_signature(secret: str, body: bytes, timestamp: str | None, signature: str | None,
                           now: float | None = None) -> bool:
    """Slack signs 'v0:<timestamp>:<raw body>' and sends X-Slack-Signature: v0=<hex>.
    A request older than five minutes is refused, so a recorded request cannot be replayed."""
    if not secret or not timestamp or not signature:
        return False
    try:
        if abs((now or time.time()) - int(timestamp)) > 300:
            return False
    except ValueError:
        return False
    base = b"v0:" + timestamp.encode() + b":" + body
    expected = "v0=" + hmac.new(secret.encode(), base, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def guess_service(text: str) -> str | None:
    """A message or ticket names its service in words; no match means unknown (missing_service)."""
    lowered = text.lower()
    return next((service for service in KNOWN_SERVICES if service in lowered), None)


def github_push_signal(payload: dict) -> dict | None:
    """One push to the main branch -> one signal. Other branches and empty pushes -> None."""
    repo = payload.get("repository", {}).get("name")
    commit = payload.get("head_commit")
    if payload.get("ref") != "refs/heads/main" or not commit or repo not in REPO_SERVICES:
        return None
    pushed_at = payload["repository"].get("pushed_at")      # when GitHub received the push (Unix time)
    if isinstance(pushed_at, int):
        when = datetime.fromtimestamp(pushed_at, tz=timezone.utc)
    else:
        when = datetime.fromisoformat(commit["timestamp"])
    short = commit["id"][:7]
    title = commit["message"].splitlines()[0][:200]
    who = payload.get("pusher", {}).get("name", "unknown")
    return {"signal_id": f"SIG-GH-{short}",
            "source": "github",
            "service": REPO_SERVICES[repo],
            "timestamp": when.isoformat(timespec="seconds"),
            "content": f"Push to {repo} main by {who}: {title} ({short})"}


def slack_bot_ids(payload: dict) -> set[str]:
    """Every id that names the app or bot behind a Slack post (empty for a person's message)."""
    event = payload.get("event") or {}
    profile = event.get("bot_profile") or {}
    return {i for i in (event.get("bot_id"), event.get("app_id"), profile.get("id"), profile.get("app_id")) if i}


def slack_message_signal(payload: dict, accept_bots: set[str] | frozenset = frozenset()) -> dict | None:
    """A new message in #incidents -> one signal. Edits, joins and most bot posts -> None.

    A person's message is always accepted. A bot's post is accepted only when one of its ids is in
    accept_bots (SLACK_ACCEPT_BOTS, e.g. the CartNow Support app) and it is not ThreadLine itself:
    ThreadLine's own notices in #incidents must never come back as signals.
    """
    event = payload.get("event") or {}
    if payload.get("type") != "event_callback" or event.get("type") != "message":
        return None
    text = (event.get("text") or "").strip()
    bots = slack_bot_ids(payload)
    if bots:
        own = payload.get("api_app_id")
        if (own and own in bots) or not (bots & set(accept_bots)):
            return None
        if event.get("subtype") not in (None, "bot_message"):
            return None
    elif event.get("subtype"):
        return None
    if not text:
        return None
    ts = event["ts"]                     # e.g. "1797012345.678900": Slack's id and time for the message
    return {"signal_id": "SIG-SL-" + ts.replace(".", "-"),
            "source": "slack",
            "service": guess_service(text),
            "timestamp": datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat(timespec="seconds"),
            "content": text[:500]}


def _plain_text(value) -> str:
    """Jira descriptions arrive as plain text or as a document tree (Atlassian Document Format)."""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        if value.get("type") == "text":
            return value.get("text", "")
        return " ".join(part for part in (_plain_text(c) for c in value.get("content", [])) if part).strip()
    return ""


def jira_issue_signal(payload: dict) -> dict | None:
    """A newly created ticket -> one signal. Updates and other events -> None."""
    issue = payload.get("issue") or {}
    if payload.get("webhookEvent") != "jira:issue_created" or not issue.get("key"):
        return None
    fields = issue.get("fields") or {}
    summary = (fields.get("summary") or "").strip()
    description = _plain_text(fields.get("description"))
    created = payload.get("timestamp")   # milliseconds since 1970, set by Jira
    when = datetime.fromtimestamp(created / 1000, tz=timezone.utc) if isinstance(created, (int, float)) \
        else datetime.now(timezone.utc)
    content = f"Ticket {issue['key']}: {summary}" + (f". {description}" if description else "")
    labels = [str(label).lower() for label in fields.get("labels") or []]
    labelled = next((label for label in labels if label in KNOWN_SERVICES), None)   # set by CartNow's Help form
    return {"signal_id": "SIG-JR-" + issue["key"],
            "source": "jira",
            "service": labelled or guess_service(f"{summary} {description}"),
            "timestamp": when.isoformat(timespec="seconds"),
            "content": content[:500]}
