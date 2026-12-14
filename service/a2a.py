"""ThreadLine as an A2A agent: other AI agents can discover it and ask it about incidents.

Discovery: GET /.well-known/agent-card.json describes who ThreadLine is and what it can do.
Talking:   POST /a2a with a JSON-RPC "message/send" whose text names an incident (THR-015)
           or asks what is waiting for a decision. ThreadLine only answers; it never acts.
"""
from __future__ import annotations

import os
import re
import uuid

PROTOCOL_VERSION = "0.3.0"


def agent_card() -> dict:
    """The public description another agent reads before it sends anything."""
    base = os.getenv("THREADLINE_PUBLIC_URL", "http://127.0.0.1:8000").rstrip("/")
    return {
        "protocolVersion": PROTOCOL_VERSION,
        "name": "ThreadLine",
        "description": "Groups signals from GitHub, CartNow, Jira and Slack into incidents and explains "
                       "them with evidence. Read only: decisions are made by a named person on the dashboard.",
        "url": f"{base}/a2a",
        "preferredTransport": "JSONRPC",
        "version": "1.0.0",
        "capabilities": {"streaming": False, "pushNotifications": False},
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "skills": [
            {"id": "incident-summary", "name": "Explain an incident",
             "description": "Given an incident number, returns its signals, suspected code change and next step.",
             "tags": ["incident", "evidence"], "examples": ["What happened in THR-015?"]},
            {"id": "pending-decisions", "name": "List pending decisions",
             "description": "Lists every proposal waiting for a person, across all incidents.",
             "tags": ["approval"], "examples": ["What is waiting for a decision?"]},
        ],
    }


def answer(text: str, read) -> str:
    """Reply in plain words. read: the MCP tools' functions (the same data the dashboard shows)."""
    found = re.search(r"THR-?\s*0*(\d+)", text, re.IGNORECASE)
    if found:
        incident = read["get_incident"](f"THR-{int(found.group(1)):03}")
        lines = [f"{incident['thread_id']} ({incident['service'] or 'no service yet'}): {incident['where_it_stands']}",
                 f"Suggested next step: {incident['suggested_next_step']}"]
        if incident["seen_before"]:
            lines.append(incident["seen_before"])
        n = len(incident["signals"])
        lines.append(f"{n} signal{'s' if n != 1 else ''}:")
        lines += [f"- {s['name']}: {s['words']}" for s in incident["signals"]]
        change = (incident["suspected_change"] or {}).get("attributed_change_signal_id")
        if change:
            named = next((s["name"] for s in incident["signals"] if s["signal_id"] == change), change)
            lines.append(f"Suspected change: {named} ({incident['suspected_change']['confidence']} confidence, a person confirms).")
        waiting = incident["waiting_for_decision"]
        lines.append(f"Waiting for a person: the {waiting['name']} ({waiting['proposal_id']})." if waiting
                     else "Nothing is waiting for a decision.")
        return "\n".join(lines)
    pending = read["pending_decisions"]()
    if not pending:
        return "Nothing is waiting for a decision."
    return "Waiting for a person:\n" + "\n".join(f"- {p['proposal_id']} in {p['thread_id']}: {p['proposal']}" for p in pending)


def handle(request: dict, read) -> dict:
    """One JSON-RPC request in, one JSON-RPC response out."""
    rid = request.get("id")
    if request.get("jsonrpc") != "2.0" or request.get("method") != "message/send":
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "Only message/send is supported"}}
    message = (request.get("params") or {}).get("message") or {}
    text = " ".join(p.get("text", "") for p in message.get("parts", []) if p.get("kind") == "text")
    try:
        reply = answer(text, read)
    except Exception as exc:                       # an unknown incident number, for example
        reply = str(exc)
    return {"jsonrpc": "2.0", "id": rid,
            "result": {"kind": "message", "role": "agent", "messageId": str(uuid.uuid4()),
                       "parts": [{"kind": "text", "text": reply}]}}
