"""Runs the Change Attributor on a live ThreadLine thread.

The Change Attributor's tools read signals from a JSON file (THREADLINE_FIXTURE) and expect
UTC timestamps without an offset. This adapter writes the thread in that format to a
temporary file, runs the agent unchanged, then removes the file.

"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone

from . import attribution, tools

# ThreadLine source -> the source names his rules understand.
# A CartNow crash report is an error record, the same role Sentry plays in his design.
SOURCE_MAP = {"cartnow": "sentry", "support": "jira"}


def _utc_naive(timestamp: str) -> str:
    """'2026-12-10T19:17:02-05:00' -> '2026-12-11T00:17:02' (UTC, no offset)."""
    return datetime.fromisoformat(timestamp).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def attribute(thread: dict) -> dict:
    records = [{"signal_id": s["signal_id"],
                "source": SOURCE_MAP.get(s["source"], s["source"]),
                "service": s["service"],
                "timestamp": _utc_naive(s["timestamp"]),
                "content": s["content"],
                "thread_id": thread["thread_id"]}
               for s in thread["signals"].values()]
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
        json.dump(records, handle)
        path = handle.name
    previous = os.environ.get("THREADLINE_FIXTURE")
    os.environ["THREADLINE_FIXTURE"] = path
    try:
        decision = attribution.choose_attribution(thread["thread_id"])
        decision["validation"] = tools.validate_attribution_output(thread["thread_id"], decision)
        return decision
    finally:
        if previous is None:
            os.environ.pop("THREADLINE_FIXTURE", None)
        else:
            os.environ["THREADLINE_FIXTURE"] = previous
        os.remove(path)