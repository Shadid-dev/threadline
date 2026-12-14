"""Persistent storage for the ThreadLine service (step 13).

Threads and approvals are kept in a database instead of memory or local files,
so they survive restarts. The rules stay in lab4: these classes only change WHERE
data is saved, never WHAT is allowed.

    DATABASE_URL not set        ->  SQLite file service_data/threadline.db (local runs)
    DATABASE_URL=postgresql://  ->  Postgres, e.g. Render Postgres (online)
"""
from __future__ import annotations

import copy
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from lab4.approval import ApprovalQueue
from lab4.system import ThreadStore


class Database:
    """Two tables: 'state' holds the current threads and approvals as JSON;
    'audit_log' is H3 and is append-only (INSERT only, never UPDATE or DELETE).

    Works with SQLite (local file) or Postgres (Render). Only three things differ:
    how we connect, the ? / %s placeholder, and the auto-numbered id column."""

    def __init__(self, url: str | None = None):
        url = url or os.getenv("DATABASE_URL") or "sqlite:///service_data/threadline.db"
        self.url = url
        self.kind = "postgres" if url.startswith(("postgres://", "postgresql://")) else "sqlite"
        if self.kind == "sqlite":
            if not url.startswith("sqlite:///"):
                raise ValueError("DATABASE_URL must start with sqlite:///, postgres:// or postgresql://")
            path = Path(url.removeprefix("sqlite:///"))
            path.parent.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(path, check_same_thread=False)
        else:
            import psycopg                   # only needed online, so SQLite users need not install it
            self.conn = psycopg.connect(url, autocommit=True)
        id_column = "INTEGER PRIMARY KEY" if self.kind == "sqlite" else "BIGSERIAL PRIMARY KEY"
        self._run("CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        self._run(f"CREATE TABLE IF NOT EXISTS audit_log (id {id_column}, entry TEXT NOT NULL)")
        self._run(f"CREATE TABLE IF NOT EXISTS runs (id {id_column}, thread_id TEXT NOT NULL, record TEXT NOT NULL)")

    def _run(self, sql, params=()):
        """Run one statement and save it. SQL is written with ?; Postgres gets %s."""
        if self.kind == "postgres":
            sql = sql.replace("?", "%s")
        cursor = self.conn.execute(sql, params)
        if self.kind == "sqlite":
            self.conn.commit()
        return cursor

    def get(self, key, default):
        row = self._run("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def put(self, key, value):
        self._run("INSERT INTO state (key, value) VALUES (?, ?) "
                  "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                  (key, json.dumps(value)))

    def append_audit(self, entry):
        self._run("INSERT INTO audit_log (entry) VALUES (?)", (json.dumps(entry),))

    def audit_entries(self):
        return [json.loads(r[0]) for r in self._run("SELECT entry FROM audit_log ORDER BY id").fetchall()]

    def add_run(self, record):
        """One row per processed signal with everything the agents produced. Append-only, like the audit log."""
        self._run("INSERT INTO runs (thread_id, record) VALUES (?, ?)", (record["thread_id"], json.dumps(record)))

    def runs(self, thread_id):
        rows = self._run("SELECT record FROM runs WHERE thread_id = ? ORDER BY id", (thread_id,)).fetchall()
        return [json.loads(r[0]) for r in rows]


WINDOW_SECONDS = 1800       # the Correlator's 30-minute window


class DbThreadStore(ThreadStore):
    """lab4 ThreadStore that loads its threads at start and saves after every change.

    Two changes to lab4's candidate rule, both found in live tests on Dec 13:
      * Webhooks arrive out of order. A Jira ticket created one second before its Slack post
        can arrive one second after it, so a signal may also be up to 30 minutes OLDER than
        the incident's last signal (lab4 accepted only newer ones and opened a second incident).
      * An incident that the signal names (a ticket key such as KAN-7, or a signal id such as
        an error reference) comes first, even when no service is known. The pipeline sets
        `reference` for the signal it is correlating (agents/pipeline.py).
    """

    def __init__(self, db: Database):
        super().__init__(threads=db.get("threads", []))
        self.db = db
        self.reference: str | None = None
        self.reference_any_time = False     # a merge of a revert PR finds its incident even after 30 minutes

    def candidates(self, service, timestamp):
        now = datetime.fromisoformat(timestamp)
        near = lambda t: abs((now - datetime.fromisoformat(t["last_activity"])).total_seconds()) <= WINDOW_SECONDS
        open_threads = self.list_open_threads()
        found = sorted((t for t in open_threads if service is not None and t["service"] == service and near(t)),
                       key=lambda t: (datetime.fromisoformat(t["last_activity"]), t["thread_id"]), reverse=True)
        named = next((t for t in open_threads if t["thread_id"] == self.reference
                      and (near(t) or self.reference_any_time)), None)
        if named:
            found = [named] + [t for t in found if t["thread_id"] != named["thread_id"]]
        return found

    def commit(self, signal, thread_id=None):
        thread, changed = super().commit(signal, thread_id)   # all lab4 checks run here
        if changed:
            stored = next(t for t in self.threads if t["thread_id"] == thread["thread_id"])
            # last activity is the newest signal, even when an older one arrives late
            stored["last_activity"] = max((s["timestamp"] for s in stored["signals"].values()), key=datetime.fromisoformat)
            if stored["service"] is None and signal["service"] is not None:
                stored["service"] = signal["service"]     # a joining signal tells us the service
            self.db.put("threads", self.threads)
            thread = copy.deepcopy(stored)
        return thread, changed

    def set_status(self, thread_id: str, status: str, by: str, reason: str) -> dict:
        """Delete ("deleted"), archive ("archived") or restore ("open") an incident. Nothing is erased: the thread, its
        signals and its number stay in the database, so a number is never given to another
        incident and the audit trail stays whole. A deleted thread is not open, so the
        Correlator never attaches new signals to it (lab4 ThreadStore.candidates)."""
        thread = next((t for t in self.threads if t["thread_id"] == thread_id), None)
        if thread is None:
            raise KeyError(thread_id)
        thread["status"] = status
        self.db.put("threads", self.threads)
        self.record(thread_id, {"deleted": "deleted", "archived": "archived"}.get(status, "restored"), by, reason)
        return copy.deepcopy(thread)

    def assign_service(self, thread_id: str, service: str, by: str) -> dict:
        """A person names the service of an incident the agents could not place (missing_service)."""
        thread = next(t for t in self.threads if t["thread_id"] == thread_id)
        thread["service"] = service
        self.db.put("threads", self.threads)
        self.record(thread_id, "service_assigned", by, f"service set to {service}")
        return copy.deepcopy(thread)

    def record(self, thread_id: str, event: str, by: str, reason: str) -> dict:
        """Append to the incident's history (who did what, when, why). Entries are never edited."""
        entry = {"event": event, "by": by, "reason": reason, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        history = self.db.get("thread_history", {})
        history.setdefault(thread_id, []).append(entry)
        self.db.put("thread_history", history)
        return entry

    def history(self, thread_id: str) -> list[dict]:
        return self.db.get("thread_history", {}).get(thread_id, [])


class DbApprovalQueue(ApprovalQueue):
    """lab4 ApprovalQueue (H1-H3 rules unchanged) with the database instead of files."""

    def __init__(self, db: Database):
        self.db = db

    def _load(self):
        return copy.deepcopy(self.db.get("approvals", []))

    def _save(self, items):
        self.db.put("approvals", items)

    def _audit(self, entry):
        self.db.append_audit(entry)

    def for_thread(self, thread_id):
        return [p for p in self._load() if p["thread_id"] == thread_id]

    def submit(self, thread_id, action, guardrails):
        """H1, plus: a newer proposal for a thread replaces that thread's older pending ones."""
        new_id = super().submit(thread_id, action, guardrails)
        self.withdraw_pending(thread_id, "a newer proposal replaced it", keep=new_id)
        return new_id

    def withdraw_pending(self, thread_id, reason, keep=None):
        """Mark the thread's pending proposals superseded and log each one (H3).
        Nothing is approved this way; a withdrawn draft can no longer be approved."""
        items = self._load()
        replaced = [p for p in items
                    if p["thread_id"] == thread_id and p["status"] == "pending" and p["proposal_id"] != keep]
        for p in replaced:
            p["status"] = "superseded"
            p["superseded_by"] = keep
            p["superseded_reason"] = reason
        if replaced:
            self._save(items)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        for p in replaced:
            self._audit({"time": now, "proposal_id": p["proposal_id"], "event": "superseded",
                         "by": "Supervisor", "replaced_by": keep, "reason": reason})
        return [p["proposal_id"] for p in replaced]

    def record_execution(self, proposal_id, execution):
        """Store what the executor did with an approved proposal, and log it (H3)."""
        items = self._load()
        proposal = next(p for p in items if p["proposal_id"] == proposal_id)
        proposal["execution"] = execution
        proposal["executed"] = execution["status"] == "pr_opened"
        self._save(items)
        details = {k: v for k, v in execution.items() if k != "status"}
        self._audit({"time": datetime.now(timezone.utc).isoformat(timespec="seconds"), "proposal_id": proposal_id,
                     "event": "execution_" + execution["status"], "by": "ThreadLine executor", **details})
        return proposal
