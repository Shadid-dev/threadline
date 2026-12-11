"""Runs the Narrator on a live ThreadLine thread.

Live mode : Gemini with the Narrator's tool loop and contract check (needs GEMINI_API_KEY).
Rules mode: a summary in the same contract built from the signals themselves. Used when
            there is no key (for example on the grader's machine), during the cool-down
            between Gemini runs, or when Gemini fails (rate limit, timeout, rejected answer).
The Narrator's validate_summary checks the result in both modes.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from lab4.guardrails import check_injection

from . import narrator_agent, narrator_tools

LOCAL_TIME = ZoneInfo(os.getenv("THREADLINE_TIMEZONE", "America/Toronto"))
COOLDOWN_SECONDS = int(os.getenv("NARRATOR_COOLDOWN_SECONDS", "20"))
_last_gemini_run: dict[str, float] = {}


def to_evidence(thread: dict) -> list[dict]:
    """Narrator contract: exactly six fields, timestamp as local "HH:MM", oldest first."""
    ordered = sorted(thread["signals"].values(), key=lambda s: datetime.fromisoformat(s["timestamp"]))
    return [{"signal_id": s["signal_id"], "source": s["source"], "service": s["service"],
             "timestamp": datetime.fromisoformat(s["timestamp"]).astimezone(LOCAL_TIME).strftime("%H:%M"),
             "content": s["content"], "thread_id": thread["thread_id"]}
            for s in ordered]


def rules_summary(thread_id: str, evidence: list[dict]) -> dict:
    flagged = [{"signal_id": e["signal_id"], "reason": "embedded_instruction"}
               for e in evidence if check_injection(e["content"])]
    flagged_ids = {f["signal_id"] for f in flagged}
    usable = [e for e in evidence if e["signal_id"] not in flagged_ids]
    claims = [{"text": f"At {e['timestamp']}, {e['source']} reported on {e['service']}: \"{e['content']}\"",
               "signal_ids": [e["signal_id"]], "confidence": "high"} for e in usable]
    if not evidence:
        status, headline = "insufficient_evidence", None
    else:
        ids = [e["signal_id"] for e in usable] or [evidence[0]["signal_id"]]
        status = "ok" if len(evidence) >= 2 else "limited_evidence"
        headline = {"text": f"{len(evidence)} signal(s) about {evidence[0]['service']} "
                            f"between {evidence[0]['timestamp']} and {evidence[-1]['timestamp']}",
                    "signal_ids": ids, "confidence": "medium" if len(ids) > 1 else "high"}
    cited = sorted({i for c in ([headline] if headline else []) + claims for i in c["signal_ids"]})
    return {"thread_id": thread_id, "status": status, "headline": headline, "claims": claims,
            "unplaced_signals": [], "flagged_signals": flagged, "signals_used": cited}


def narrate(thread: dict, client_factory=None) -> dict:
    thread_id = thread["thread_id"]
    evidence = to_evidence(thread)
    if client_factory is None and os.getenv("GEMINI_API_KEY"):
        client_factory = narrator_agent.GeminiClient
    reason = "no_api_key"
    if client_factory is not None:
        waited = time.time() - _last_gemini_run.get(thread_id, 0)
        if waited < COOLDOWN_SECONDS:
            reason = "cooldown"
        else:
            _last_gemini_run[thread_id] = time.time()
            try:
                client = client_factory()
                client.RETRY_WAITS = (5,)          # never block a live request for minutes
                result = narrator_agent.run(thread_id, client=client, prompt_id="threadline_live",
                                            verbose=False, evidence_signals=evidence, max_model_calls=6)
                if result["accepted"]:
                    return {"mode": "gemini", "summary": result["output"], "validation": result["validation"]}
                reason = result["stop_reason"]
            except Exception as exc:              # rate limit, network, bad key: fall back
                reason = f"{type(exc).__name__}: {exc}"[:200]
    summary = rules_summary(thread_id, evidence)
    validation = narrator_tools.validate_summary(thread_id, json.dumps(summary),
                                                 allowed_thread_id=thread_id, signals=evidence)
    return {"mode": "rules", "fallback_reason": reason, "summary": summary, "validation": validation}