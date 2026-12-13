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


def slack_message_signal(payload: dict) -> dict | None:
    """A new message written by a person -> one signal. Edits, joins and bot posts -> None.
    Ignoring bot posts matters: ThreadLine's own messages in #incidents must not become signals."""
    event = payload.get("event") or {}
    if payload.get("type") != "event_callback" or event.get("type") != "message":
        return None
    if event.get("subtype") or event.get("bot_id") or not (event.get("text") or "").strip():
        return None
    ts = event["ts"]                     # e.g. "1797012345.678900": Slack's id and time for the message
    text = event["text"].strip()[:500]
    return {"signal_id": "SIG-SL-" + ts.replace(".", "-"),
            "source": "slack",
            "service": guess_service(text),
            "timestamp": datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat(timespec="seconds"),
            "content": text}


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
    return {"signal_id": "SIG-JR-" + issue["key"],
            "source": "jira",
            "service": guess_service(f"{summary} {description}"),
            "timestamp": when.isoformat(timespec="seconds"),
            "content": content[:500]}
