"""Source adapters: turn a tool's own webhook message into ThreadLine's 5-field signal.

GitHub (push events). GitHub signs every delivery with the shared secret, so ThreadLine
can reject messages that did not come from GitHub.
"""
from __future__ import annotations

import hashlib
import hmac
from datetime import datetime, timezone

# Which product area each repository belongs to.
REPO_SERVICES = {"cartnow": "checkout"}


def verify_github_signature(secret: str, body: bytes, signature_header: str | None) -> bool:
    """GitHub sends X-Hub-Signature-256: sha256=<HMAC of the raw body made with the secret>."""
    if not secret or not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header)   # constant-time comparison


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

