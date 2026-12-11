"""ThreadLine web service: the existing lab4 pipeline behind an HTTP API.

Run locally from the repository root:
    python3 -m uvicorn service.app:app --reload
Then open http://127.0.0.1:8000/dashboard for the dashboard,
or http://127.0.0.1:8000/docs to try every endpoint in the browser.
"""

from __future__ import annotations
import os
import threading
from datetime import datetime, timezone
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel

from lab4.approval import ApprovalError
from agents.pipeline import ThreadLinePipeline
from service.sources import github_push_signal, verify_github_signature
from service.storage import Database, DbApprovalQueue, DbThreadStore

app = FastAPI(title="ThreadLine", description="Shared incident context for responders and agents.")

# One database, store, approval queue and Supervisor for the whole service.
DB = Database()                      # DATABASE_URL, or a local SQLite file by default
STORE = DbThreadStore(DB)
QUEUE = DbApprovalQueue(DB)
SYSTEM = ThreadLinePipeline(store=STORE, queue=QUEUE)   # all five agents
LOCK = threading.Lock()   # one signal at a time, so two requests never edit the store together


class Signal(BaseModel):
    """The 5-field signal every source is converted into (same fields G1 checks)."""
    signal_id: str
    source: str
    service: str | None
    timestamp: str
    content: str


class Decision(BaseModel):
    """A responder's answer to a pending proposal (H2: name and reason are required)."""
    decision: str     # "approve" or "reject"
    by: str
    reason: str


@app.get("/health")
def health():
    narrator_mode = "gemini" if os.getenv("GEMINI_API_KEY") else "rules"
    return {"status": "ok", "narrator": narrator_mode, "threads": len(STORE.threads)}


def process(signal: dict) -> dict:
    """Run the five agents on one signal and keep what each of them produced (for the dashboard)."""
    with LOCK:
        output = SYSTEM.run(signal)
        result = output["result"]
        correlation = result["correlation"]
        if correlation:                      # None only when a guardrail stopped the Correlator
            withdrawn = []
            if correlation["state_changed"] and "approval_id" not in result:
                # New evidence arrived but no new proposal was drafted (for example a G2 flag):
                # an older pending proposal was based on an older picture, so it is withdrawn.
                withdrawn = QUEUE.withdraw_pending(correlation["thread_id"],
                                                   f"new signal {signal['signal_id']} arrived; no new proposal")
            DB.add_run({"thread_id": correlation["thread_id"], "signal_id": signal["signal_id"],
                        "received_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        "status": result["status"], "withdrawn": withdrawn,
                        "result": result, "trace": output["trace"]})
    return result


@app.post("/signals")
def post_signal(signal: Signal):
    try:
        return process(signal.model_dump())
    except ValueError as exc:                # G1 rejected the signal; nothing was stored
        raise HTTPException(status_code=422, detail=str(exc))


@app.get("/threads")
def list_threads():
    return STORE.threads


@app.get("/threads/{thread_id}")
def thread_detail(thread_id: str):
    """One thread with every agent run and every proposal: what the dashboard shows."""
    thread = next((t for t in STORE.threads if t["thread_id"] == thread_id), None)
    if thread is None:
        raise HTTPException(status_code=404, detail=f"unknown thread {thread_id}")
    return {"thread": thread, "runs": DB.runs(thread_id), "approvals": QUEUE.for_thread(thread_id)}


@app.get("/overview")
def overview():
    """One row per thread for the dashboard's thread list, most recent activity first."""
    rows = []
    for thread in STORE.threads:
        runs = [r for r in DB.runs(thread["thread_id"]) if r["status"] != "duplicate_ignored"]
        last = runs[-1]["result"] if runs else {}
        status = last.get("status", "no_run_recorded")
        decided = next((p for p in QUEUE.for_thread(thread["thread_id"])
                        if p["proposal_id"] == last.get("approval_id")), {})
        if status == "awaiting_approval" and decided.get("status") in {"approved", "rejected", "superseded"}:
            status = decided["status"]           # the person (or a newer proposal) already answered it
        rows.append({"thread_id": thread["thread_id"], "service": thread["service"],
                     "last_activity": thread["last_activity"], "signals": len(thread["signals"]),
                     "status": status, "review_reason": last.get("review_reason")})
    return sorted(rows, key=lambda r: datetime.fromisoformat(r["last_activity"]), reverse=True)


@app.get("/approvals")
def pending_approvals():
    return QUEUE.pending()


@app.post("/approvals/{proposal_id}")
def decide(proposal_id: str, decision: Decision):
    try:
        with LOCK:                           # same lock as /signals: one writer at a time
            return QUEUE.decide(proposal_id, decision.decision, decision.by, decision.reason)
    except ApprovalError as exc:             # H2 refused the decision; nothing changed
        raise HTTPException(status_code=409, detail=str(exc))


@app.post("/ingest/github", status_code=202)
async def ingest_github(request: Request, background: BackgroundTasks):
    """GitHub webhook. Only signed push events for a known repository become signals.

    GitHub waits at most 10 seconds for a reply, so the agents run after the reply is sent.
    """
    body = await request.body()
    secret = os.getenv("GITHUB_WEBHOOK_SECRET", "")
    if not verify_github_signature(secret, body, request.headers.get("X-Hub-Signature-256")):
        raise HTTPException(status_code=401, detail="invalid or missing GitHub signature")
    event = request.headers.get("X-GitHub-Event")
    if event == "ping":
        return {"ok": True, "message": "pong"}
    if event != "push":
        return {"ok": True, "ignored": f"event {event}"}
    signal = github_push_signal(await request.json())
    if signal is None:
        return {"ok": True, "ignored": "not a push to main of a known repository"}
    background.add_task(process, signal)      # runs in a worker thread after the reply
    return {"ok": True, "accepted": signal["signal_id"]}


DASHBOARD = Path(__file__).with_name("dashboard.html")


@app.get("/", include_in_schema=False)
def home():
    return RedirectResponse("/dashboard")


@app.get("/dashboard", response_class=HTMLResponse, include_in_schema=False)
def dashboard():
    """The one page dashboard (v2.0 report, Section 5.3). It reads the API and sends only human decisions."""
    return DASHBOARD.read_text(encoding="utf-8")
