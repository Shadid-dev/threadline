"""ThreadLine as an MCP server: read-only tools that any MCP client (Claude Desktop, Claude Code,
an IDE agent) can call to look at incidents.

The tools only read. Approving, rejecting, deleting and choosing a service stay on the dashboard,
where a named person does them (H2) and every step is in the audit log (H3).
"""
from __future__ import annotations

import os
from datetime import datetime
from typing import Any
from urllib.parse import urlparse

from fastapi import HTTPException
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings

mcp = MCPServer(
    "ThreadLine",
    instructions="ThreadLine groups signals from GitHub, CartNow, Jira and Slack into incidents. "
                 "These tools only read. Decisions are made by a named person on the ThreadLine dashboard.",
)

# service/app.py hands over the same functions that serve the dashboard (attach), so an AI client
# and a person always see the same incidents.
_read = {}


def attach(overview, detail, pending) -> None:
    _read.update(overview=overview, detail=detail, pending=pending)


@mcp.tool()
def list_incidents(include_deleted: bool = False) -> list[dict[str, Any]]:
    """List incidents, most recent first: number, service, where it stands in plain words (Needs you,
    In progress, Resolved, Archived), which tools reported, and how many signals."""
    rows = _read["overview"]()
    return [{"thread_id": r["thread_id"], "service": r["service"], "status": r["status"],
             "group": r["group"], "where_it_stands": r["line"], "needs_a_person": r["needs_you"],
             "sources": r["sources"], "signals": r["signals"], "last_activity": r["last_activity"],
             "first_report": r["headline"]}
            for r in rows if include_deleted or r["group"] != "deleted"]


@mcp.tool()
def get_incident(thread_id: str) -> dict[str, Any]:
    """One incident: where it stands in plain words, the suggested next step, every signal (a readable
    name, its exact words and a link to where it came from), the suspected code change, the summary,
    what is waiting for a person, and earlier incidents with the same failure."""
    try:
        data = _read["detail"](thread_id.strip().upper())
    except HTTPException:                    # the dashboard's 404: say it in words the AI can act on
        raise ToolError(f"No incident called {thread_id}. Call list_incidents to see the numbers.") from None
    thread, runs = data["thread"], [r for r in data["runs"] if r["status"] != "duplicate_ignored"]
    latest = runs[-1]["result"] if runs else {}
    summary = (latest.get("summary") or {}).get("summary") or {}
    pending = next((p for p in data["approvals"] if p["status"] == "pending"), None)
    names, guide = data["names"], data["guide"]
    return {
        "thread_id": thread["thread_id"], "service": thread["service"], "status": thread["status"],
        "where_it_stands": guide["line"], "group": guide["group"], "needs_a_person_now": guide["needs_you"],
        "solved": guide["solved"], "archives_at": guide["archive_at"],
        "suggested_next_step": data["suggestion"]["text"], "suggestion_by": data["suggestion"]["by"],
        "seen_before": data["seen_before"] or None,
        "signals": [{"name": names[s["signal_id"]]["name"], "signal_id": s["signal_id"], "source": s["source"], "time": s["timestamp"],
                     "words": s["content"], "link": data["links"].get(s["signal_id"])}
                    for s in sorted(thread["signals"].values(), key=lambda s: datetime.fromisoformat(s["timestamp"]))],
        "suspected_change": latest.get("attribution"),
        "summary": [c["text"] for c in summary.get("claims", [])],
        "needs_a_person": latest.get("review_reason"),
        "waiting_for_decision": pending and {"proposal_id": pending["proposal_id"], "kind": pending["action"]["kind"],
                                             "name": data["proposal_names"][pending["proposal_id"]],
                                             "proposal": step(pending)},
        "decisions": [{"proposal_id": p["proposal_id"], "status": p["status"], "by": p.get("decided_by"),
                       "reason": p.get("reason")} for p in data["approvals"] if p.get("decided_by")],
    }


@mcp.tool()
def pending_decisions() -> list[dict[str, Any]]:
    """Every proposal waiting for a person, across all incidents. Decide them on the dashboard."""
    return [{"proposal_id": p["proposal_id"], "thread_id": p["thread_id"], "kind": p["action"]["kind"],
             "proposal": step(p), "rollback": p["action"].get("rollback")}
            for p in _read["pending"]()]


def step(proposal: dict) -> str:
    """The proposed step in words. Proposals saved before Dec 11 have only a kind (e.g. inspect_evidence)."""
    return proposal["action"].get("proposal") or proposal["action"]["kind"].replace("_", " ")


def http_app():
    """The MCP endpoint as a small web app that service/app.py mounts at /mcp.

    MCP refuses requests whose Host header it does not know (protection against DNS rebinding),
    so it is told which addresses are ThreadLine's own: this computer, and the public Render address.
    """
    public = urlparse(os.getenv("THREADLINE_PUBLIC_URL", ""))
    hosts = ["127.0.0.1:*", "localhost:*"] + ([public.netloc] if public.netloc else [])
    origins = ["http://127.0.0.1:*", "http://localhost:*"] + ([f"{public.scheme}://{public.netloc}"] if public.netloc else [])
    security = TransportSecuritySettings(allowed_hosts=hosts, allowed_origins=origins)
    return mcp.streamable_http_app(streamable_http_path="/", stateless_http=True, json_response=True,
                                   transport_security=security)


class AnswerWithoutSlash:
    """Answer /mcp itself instead of redirecting to /mcp/.

    FastAPI sends a request for /mcp to /mcp/ with HTTP 307. Claude's connector check does not
    follow redirects, so it reported "Couldn't find an MCP server" (seen on Dec 13).
    This changes the path before routing, so both addresses get the MCP answer directly.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] == "/mcp":
            scope = {**scope, "path": "/mcp/", "raw_path": b"/mcp/"}
        await self.app(scope, receive, send)
