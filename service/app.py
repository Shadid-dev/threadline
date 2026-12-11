"""ThreadLine web service: the existing lab4 pipeline behind an HTTP API.

Run locally from the repository root:
    python3 -m uvicorn service.app:app --reload
Then open http://127.0.0.1:8000/docs to try every endpoint in the browser.
"""

from __future__ import annotations
import os
import threading

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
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


@app.post("/signals")
def post_signal(signal: Signal):
    with LOCK:
        try:
            output = SYSTEM.run(signal.model_dump())
        except ValueError as exc:            # G1 rejected the signal; nothing was stored
            raise HTTPException(status_code=422, detail=str(exc))
    return output["result"]


@app.get("/threads")
def list_threads():
    return STORE.threads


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


def process_github_signal(signal: dict) -> None:
    """Runs in a worker thread after GitHub already has its reply."""
    with LOCK:
        SYSTEM.run(signal)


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
    background.add_task(process_github_signal, signal)
    return {"ok": True, "accepted": signal["signal_id"]}