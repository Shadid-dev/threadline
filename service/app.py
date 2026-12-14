"""ThreadLine web service: the existing lab4 pipeline behind an HTTP API.

Signals arrive from CartNow (/signals), GitHub (/ingest/github), Slack (/ingest/slack) and
Jira (/ingest/jira). An approved rollback is the only action ThreadLine carries out: the
executor opens a revert pull request, and a person merges it on GitHub.
Each signal keeps a link to where it came from (a commit, a ticket, a Slack message), and an
incident can be deleted and restored by a named person: nothing is erased, so a thread number
is never given to another incident. When the agents need a person (no service known, or a G2 flag),
the person answers on the dashboard: they choose the service (the agents then continue) or record
their review. service/guide.py turns all of it into plain words: readable names for signals, one
line saying whether a person is needed, whether the incident is solved (resolved incidents move to
Archived after 24 hours), earlier incidents with the same failure, and a suggested next step.

Run locally from the repository root:
    python3 -m uvicorn service.app:app --reload
Then open http://127.0.0.1:8000/dashboard for the dashboard,
or http://127.0.0.1:8000/docs to try every endpoint in the browser.
"""

from __future__ import annotations
import contextlib
import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel

from lab4.approval import ApprovalError
from agents.pipeline import ThreadLinePipeline
from service import guide, notify, suggest
from service.executor import RevertExecutor
from service.sources import (KNOWN_SERVICES, fallback_link, github_push_link, github_push_signal, jira_issue_link, jira_issue_signal,
                             slack_bot_ids, slack_message_link, slack_message_signal, verify_signature,
                             verify_slack_signature)
from service.storage import Database, DbApprovalQueue, DbThreadStore
from service import a2a, mcp_server

MCP_APP = mcp_server.http_app()      # /mcp: the same incidents for AI clients such as Claude (read only)


@contextlib.asynccontextmanager
async def lifespan(app):
    async with mcp_server.mcp.session_manager.run():   # MCP needs this running while the service is up
        yield


app = FastAPI(title="ThreadLine", description="Shared incident context for responders and agents.", lifespan=lifespan)
app.mount("/mcp", MCP_APP)
app.add_middleware(mcp_server.AnswerWithoutSlash)    # /mcp answers directly, no redirect to /mcp/

# One database, store, approval queue and Supervisor for the whole service.
DB = Database()                      # DATABASE_URL, or a local SQLite file by default
STORE = DbThreadStore(DB)
QUEUE = DbApprovalQueue(DB)
SYSTEM = ThreadLinePipeline(store=STORE, queue=QUEUE)   # all five agents
LOCK = threading.Lock()   # one signal at a time, so two requests never edit the store together
EXECUTOR = RevertExecutor()                              # CARTNOW_GITHUB_TOKEN, or nothing is opened
LAST_NOTICE: dict[str, tuple] = {}   # thread -> what #incidents was last told, so nothing is posted twice
SLACK_BOTS_SEEN: dict[str, str] = {}  # ids of bots whose posts were ignored (shown on /health for set up)


class Signal(BaseModel):
    """The 5-field signal every source is converted into (same fields G1 checks)."""
    signal_id: str
    source: str
    service: str | None
    timestamp: str
    content: str


class ThreadAction(BaseModel):
    """Who deletes or restores an incident, and why (kept in the thread's history)."""
    by: str
    reason: str = ""


class ServiceChoice(BaseModel):
    """A person names the service of an incident the agents could not place."""
    service: str
    by: str


class Decision(BaseModel):
    """A responder's answer to a pending proposal (H2: name and reason are required)."""
    decision: str     # "approve" or "reject"
    by: str
    reason: str


@app.get("/health")
def health():
    narrator_mode = "gemini" if os.getenv("GEMINI_API_KEY") else "rules"
    return {"status": "ok", "narrator": narrator_mode, "threads": len(STORE.threads),
            "slack_bots_ignored": SLACK_BOTS_SEEN}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def process(signal: dict, link: str | None = None) -> dict:
    """Run the five agents on one signal and keep what each of them produced (for the dashboard).
    link: where a person can open the signal (a commit, a ticket, a Slack message), if any."""
    received = now()
    with LOCK:
        started = now()                      # later than received when another signal was being processed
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
            if link:
                DB.put("links", {**DB.get("links", {}), signal["signal_id"]: link})
            DB.add_run({"thread_id": correlation["thread_id"], "signal_id": signal["signal_id"],
                        "received_at": received, "started_at": started, "finished_at": now(),
                        "status": result["status"], "withdrawn": withdrawn,
                        "result": result, "trace": output["trace"]})
        message = None
        if correlation and correlation.get("state_changed"):
            thread = next((t for t in STORE.threads if t["thread_id"] == correlation["thread_id"]), None)
            message = notice_for(result, thread)
        sweep()
    if message:
        notify.post(message)                 # outside the lock: Slack must never hold up the next signal
    return result


def remember_related(thread: dict) -> list[dict]:
    """Earlier incidents with the same failure, worked out once when the first failure arrives,
    so the list does not change later when the older incidents are archived."""
    stored = DB.get("related", {})
    if thread["thread_id"] not in stored and any(s["source"] != "github" for s in thread["signals"].values()):
        stored[thread["thread_id"]] = guide.related(thread, STORE.threads)
        DB.put("related", stored)
    return stored.get(thread["thread_id"], [])


def assessment_of(thread: dict) -> dict:
    return guide.assess(thread, DB.runs(thread["thread_id"]), QUEUE.for_thread(thread["thread_id"]),
                        STORE.history(thread["thread_id"]))


def notice_for(result: dict, thread: dict | None) -> str | None:
    """The #incidents message for this run, unless #incidents was already told the same thing."""
    if thread is None:
        return None
    seen_before = guide.related_line(remember_related(thread))
    assessment = assessment_of(thread)
    key = notify.notice_key(result, thread, assessment)
    if not key or LAST_NOTICE.get(thread["thread_id"]) == key:
        return None
    LAST_NOTICE[thread["thread_id"]] = key
    return notify.run_message(result, thread, assessment, seen_before)


def sweep() -> list[str]:
    """Archive every resolved incident whose 24 hours have passed. Call with LOCK held.
    Nothing is erased; a person can restore it, and new failures start a new incident that
    points back to this one (guide.related)."""
    archived = []
    for thread in [t for t in STORE.threads if t["status"] == "open"]:
        assessment = assessment_of(thread)
        if guide.archive_due(assessment):
            STORE.set_status(thread["thread_id"], "archived", "ThreadLine",
                             f"resolved ({assessment['solved_because']}) and quiet for {guide.ARCHIVE_HOURS:g} hours")
            archived.append(thread["thread_id"])
    return archived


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
    thread = find_thread(thread_id)
    runs, approvals, history = DB.runs(thread_id), QUEUE.for_thread(thread_id), STORE.history(thread_id)
    assessment = guide.assess(thread, runs, approvals, history)
    names = guide.signal_names(thread)
    found = DB.get("related", {}).get(thread_id, [])
    return {"thread": thread, "runs": runs, "approvals": approvals, "links": links_for(thread), "history": history,
            "names": names, "proposal_names": {p["proposal_id"]: guide.proposal_name(p, names) for p in approvals},
            "guide": assessment, "suggestion": suggestion_for(thread, assessment, approvals, found),
            "related": found, "seen_before": guide.related_line(found),
            "came_back_in": [tid for tid, rows in DB.get("related", {}).items()
                             if any(r["thread_id"] == thread_id for r in rows)]}


def suggestion_for(thread: dict, assessment: dict, approvals: list[dict], found: list[dict]) -> dict:
    """Gemini's wording of the next step when it is ready and passed its checks, otherwise the rules'."""
    rules = guide.rules_suggestion(thread, assessment, approvals, found)
    hit = suggest.cached(DB, thread["thread_id"], suggest.facts_key(assessment, rules))
    if hit:
        return {k: v for k, v in hit.items() if k != "key"}
    suggest.refresh_later(DB, LOCK, thread, assessment, rules)      # ready on the next refresh
    return rules


def find_thread(thread_id: str) -> dict:
    thread = next((t for t in STORE.threads if t["thread_id"] == thread_id), None)
    if thread is None:
        raise HTTPException(status_code=404, detail=f"unknown thread {thread_id}")
    return thread


def links_for(thread: dict) -> dict:
    """signal id -> address where a person can open it (GitHub commit, Jira ticket, Slack message)."""
    stored = DB.get("links", {})
    links = {sid: stored.get(sid) or fallback_link(signal) for sid, signal in thread["signals"].items()}
    return {sid: url for sid, url in links.items() if url}


def reviewed_after(thread_id: str, when: str | None) -> dict | None:
    """The latest "reviewed" entry written after the given time, if any. Runs recorded before
    Dec 11 have no time (timings were added then): any review counts for those."""
    since = datetime.fromisoformat(when).replace(microsecond=0) if when else None
    later = [h for h in STORE.history(thread_id)
             if h["event"] == "reviewed" and (since is None or datetime.fromisoformat(h["at"]) >= since)]
    return later[-1] if later else None


@app.get("/services")
def services():
    """The services ThreadLine knows, for the dashboard's "which service is this?" choice."""
    return {"services": KNOWN_SERVICES}


@app.post("/threads/{thread_id}/service")
def assign_service(thread_id: str, choice: ServiceChoice):
    """missing_service, answered: a named person chooses the service, then the agents continue
    (Change Attributor, Narrator, Grounding Validator, Action Drafter) and a proposal can follow."""
    by = choice.by.strip()
    if not by:
        raise HTTPException(status_code=409, detail="a name is required")
    if choice.service not in KNOWN_SERVICES:
        raise HTTPException(status_code=409, detail=f"unknown service; choose one of: {', '.join(KNOWN_SERVICES)}")
    message = None
    with LOCK:
        thread = find_thread(thread_id)
        if thread["status"] != "open":
            raise HTTPException(status_code=409, detail=f"{thread_id} is {thread['status']}; restore it first")
        if thread["service"]:
            raise HTTPException(status_code=409, detail=f"{thread_id} already belongs to {thread['service']}")
        started = now()
        STORE.assign_service(thread_id, choice.service, by)
        output = SYSTEM.reassess(thread_id, by)
        result = output["result"]
        latest = max(thread["signals"].values(), key=lambda s: datetime.fromisoformat(s["timestamp"]))
        DB.add_run({"thread_id": thread_id, "signal_id": latest["signal_id"], "received_at": started,
                    "started_at": started, "finished_at": now(), "status": result["status"], "withdrawn": [],
                    "result": result, "trace": output["trace"]})
        updated = find_thread(thread_id)
        message = notice_for(result, updated)
    if message:
        notify.post(message)
    return result


@app.post("/threads/{thread_id}/review")
def mark_reviewed(thread_id: str, action: ThreadAction):
    """For an incident that needs a person but has nothing to approve (for example a G2 flag):
    a named person records that they looked at it, and what they decided."""
    by = action.by.strip()
    if not by:
        raise HTTPException(status_code=409, detail="a name is required")
    with LOCK:
        thread = find_thread(thread_id)
        runs = [r for r in DB.runs(thread_id) if r["status"] != "duplicate_ignored"]
        if not runs or runs[-1]["status"] != "needs_human_review":
            raise HTTPException(status_code=409, detail=f"{thread_id} does not need a review")
        if runs[-1]["result"].get("review_reason") == "missing_service":
            raise HTTPException(status_code=409, detail="choose the service instead; the agents then continue")
        entry = STORE.record(thread_id, "reviewed", by, action.reason.strip())
    return {"thread": thread, "entry": entry, "history": STORE.history(thread_id)}


@app.post("/threads/{thread_id}/delete")
def delete_thread(thread_id: str, action: ThreadAction):
    """Move an incident to Deleted. A name is required; pending proposals are withdrawn."""
    return change_thread_status(thread_id, action, "deleted")


@app.post("/threads/{thread_id}/restore")
def restore_thread(thread_id: str, action: ThreadAction):
    return change_thread_status(thread_id, action, "open")


def change_thread_status(thread_id: str, action: ThreadAction, status: str) -> dict:
    if not action.by.strip():
        raise HTTPException(status_code=409, detail="a name is required")
    with LOCK:                               # same lock as /signals: one writer at a time
        thread = find_thread(thread_id)
        if thread["status"] == status:
            raise HTTPException(status_code=409, detail=f"{thread_id} is already {status}")
        withdrawn = []
        if status == "deleted":
            withdrawn = QUEUE.withdraw_pending(thread_id, f"incident deleted by {action.by.strip()}")
        thread = STORE.set_status(thread_id, status, action.by.strip(), action.reason.strip())
    return {"thread": thread, "withdrawn": withdrawn, "history": STORE.history(thread_id)}


@app.get("/overview")
def overview():
    """One row per thread for the dashboard's thread list, most recent activity first.
    group and line come from service/guide.py: Needs you, In progress, Resolved, Archived, Deleted."""
    with LOCK:
        sweep()                              # resolved for 24 hours -> Archived
    rows = []
    related = DB.get("related", {})
    for thread in STORE.threads:
        runs = [r for r in DB.runs(thread["thread_id"]) if r["status"] != "duplicate_ignored"]
        last = runs[-1]["result"] if runs else {}
        status = last.get("status", "no_run_recorded")
        decided = next((p for p in QUEUE.for_thread(thread["thread_id"])
                        if p["proposal_id"] == last.get("approval_id")), {})
        if status == "awaiting_approval" and decided.get("status") in {"approved", "rejected", "superseded"}:
            status = decided["status"]           # the person (or a newer proposal) already answered it
        if status == "needs_human_review" and reviewed_after(thread["thread_id"], runs[-1].get("finished_at")):
            status = "reviewed"                  # a person looked at it after the latest run
        signals = sorted(thread["signals"].values(), key=lambda s: datetime.fromisoformat(s["timestamp"]))
        reports = [s for s in signals if s["source"] != "github"] or signals
        deleted = thread["status"] == "deleted"
        assessment = guide.assess(thread, runs, QUEUE.for_thread(thread["thread_id"]), STORE.history(thread["thread_id"]))
        names = guide.signal_names(thread)
        first = reports[0]["signal_id"] if reports else None
        rows.append({"group": assessment["group"], "line": assessment["line"], "needs_you": assessment["needs_you"],
                     "solved": assessment["solved"], "archived": thread["status"] == "archived",
                     "seen_before": bool(related.get(thread["thread_id"])),
                     "names": [names[s["signal_id"]]["name"] for s in signals],
                     "first_report": names[first]["name"] if first else None,
                     "thread_id": thread["thread_id"], "service": thread["service"],
                     "last_activity": thread["last_activity"], "signals": len(thread["signals"]),
                     "status": "deleted" if deleted else status, "review_reason": last.get("review_reason"),
                     "deleted": deleted, "sources": list(dict.fromkeys(s["source"] for s in signals)),
                     "signal_ids": [s["signal_id"] for s in signals],
                     "headline": reports[0]["content"][:120] if reports else ""})
    return sorted(rows, key=lambda r: datetime.fromisoformat(r["last_activity"]), reverse=True)


@app.get("/approvals")
def pending_approvals():
    return QUEUE.pending()


@app.post("/approvals/{proposal_id}")
def decide(proposal_id: str, decision: Decision):
    try:
        with LOCK:                           # same lock as /signals: one writer at a time
            proposal = QUEUE.decide(proposal_id, decision.decision, decision.by, decision.reason)
            if proposal["status"] == "approved" and proposal["action"].get("rollback"):
                # The only action ThreadLine carries out, and only after a named person approved it.
                proposal = QUEUE.record_execution(proposal_id, EXECUTOR.run(proposal))
    except ApprovalError as exc:             # H2 refused the decision; nothing changed
        raise HTTPException(status_code=409, detail=str(exc))
    if proposal.get("execution"):
        notify.post(notify.execution_message(proposal))
    return proposal


@app.post("/ingest/github", status_code=202)
async def ingest_github(request: Request, background: BackgroundTasks):
    """GitHub webhook. Only signed push events for a known repository become signals.

    GitHub waits at most 10 seconds for a reply, so the agents run after the reply is sent.
    """
    body = await request.body()
    secret = os.getenv("GITHUB_WEBHOOK_SECRET", "")
    if not verify_signature(secret, body, request.headers.get("X-Hub-Signature-256")):
        raise HTTPException(status_code=401, detail="invalid or missing GitHub signature")
    event = request.headers.get("X-GitHub-Event")
    if event == "ping":
        return {"ok": True, "message": "pong"}
    if event != "push":
        return {"ok": True, "ignored": f"event {event}"}
    payload = await request.json()
    signal = github_push_signal(payload)
    if signal is None:
        return {"ok": True, "ignored": "not a push to main of a known repository"}
    background.add_task(process, signal, github_push_link(payload))      # runs in a worker thread after the reply
    return {"ok": True, "accepted": signal["signal_id"]}


@app.post("/ingest/slack")
async def ingest_slack(request: Request, background: BackgroundTasks):
    """Slack Events API: messages in channels the ThreadLine app was invited to (#incidents).

    Slack waits at most 3 seconds for a reply, so the agents run after the reply is sent.
    """
    body = await request.body()
    if not verify_slack_signature(os.getenv("SLACK_SIGNING_SECRET", ""), body,
                                  request.headers.get("X-Slack-Request-Timestamp"),
                                  request.headers.get("X-Slack-Signature")):
        raise HTTPException(status_code=401, detail="invalid or missing Slack signature")
    payload = json.loads(body)
    if payload.get("type") == "url_verification":
        return {"challenge": payload.get("challenge")}       # Slack's one time check of this address
    accept = {i.strip() for i in os.getenv("SLACK_ACCEPT_BOTS", "").split(",") if i.strip()}
    signal = slack_message_signal(payload, accept)
    if signal is None:
        bots = slack_bot_ids(payload)
        if bots and payload.get("api_app_id") not in bots and len(SLACK_BOTS_SEEN) < 10:
            name = ((payload.get("event") or {}).get("bot_profile") or {}).get("name") \
                or (payload.get("event") or {}).get("username") or "unknown"
            SLACK_BOTS_SEEN[", ".join(sorted(bots))] = name   # helps find the ids for SLACK_ACCEPT_BOTS
        return {"ok": True, "ignored": "not a new message from a person or an accepted app"}
    background.add_task(process, signal, slack_message_link(payload))
    return {"ok": True, "accepted": signal["signal_id"]}


@app.post("/ingest/jira", status_code=202)
async def ingest_jira(request: Request, background: BackgroundTasks):
    """Jira webhook for new tickets. Jira waits at most 5 seconds, so the agents run after the reply."""
    body = await request.body()
    if not verify_signature(os.getenv("JIRA_WEBHOOK_SECRET", ""), body, request.headers.get("X-Hub-Signature")):
        raise HTTPException(status_code=401, detail="invalid or missing Jira signature")
    payload = json.loads(body)
    signal = jira_issue_signal(payload)
    if signal is None:
        return {"ok": True, "ignored": "not a new ticket"}
    background.add_task(process, signal, jira_issue_link(payload))
    return {"ok": True, "accepted": signal["signal_id"]}


DASHBOARD = Path(__file__).with_name("dashboard.html")


@app.get("/", include_in_schema=False)
def home():
    return RedirectResponse("/dashboard")


@app.get("/dashboard", response_class=HTMLResponse, include_in_schema=False)
def dashboard():
    """The one page dashboard (v2.0 report, Section 5.3). It reads the API and sends only human decisions."""
    return DASHBOARD.read_text(encoding="utf-8")


mcp_server.attach(overview, thread_detail, pending_approvals)   # the MCP tools read through these


@app.get("/.well-known/agent-card.json", include_in_schema=False)
def agent_card():
    """A2A discovery: what ThreadLine is and what it can answer."""
    return a2a.agent_card()


@app.post("/a2a")
async def a2a_message(request: Request):
    """A2A: another agent asks a question (JSON-RPC message/send); ThreadLine answers, read only."""
    return a2a.handle(await request.json(), {"get_incident": mcp_server.get_incident,
                                             "pending_decisions": mcp_server.pending_decisions})

