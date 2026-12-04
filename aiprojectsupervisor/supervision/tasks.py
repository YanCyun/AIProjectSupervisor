from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from contextlib import contextmanager
from enum import StrEnum
from pathlib import Path
from uuid import uuid4


class State(StrEnum):
    CREATED = "CREATED"
    PREFLIGHT = "PREFLIGHT"
    DEVELOPING = "DEVELOPING"
    DEVELOPED = "DEVELOPED"
    VALIDATING = "VALIDATING"
    REVIEWING = "REVIEWING"
    CHANGES_REQUESTED = "CHANGES_REQUESTED"
    FIXING = "FIXING"
    ACCEPTED = "ACCEPTED"
    REJECTED = "REJECTED"
    BLOCKED = "BLOCKED"
    INTERRUPTED = "INTERRUPTED"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"


ACTIVE = frozenset({
    State.PREFLIGHT, State.DEVELOPING, State.DEVELOPED, State.VALIDATING,
    State.REVIEWING, State.CHANGES_REQUESTED, State.FIXING,
})
TRANSITIONS = {
    State.CREATED: {State.PREFLIGHT, State.CANCELLED},
    State.PREFLIGHT: {State.DEVELOPING, State.DEVELOPED},
    State.DEVELOPING: {State.DEVELOPED},
    State.DEVELOPED: {State.VALIDATING},
    State.VALIDATING: {State.REVIEWING, State.CHANGES_REQUESTED},
    State.REVIEWING: {State.ACCEPTED, State.CHANGES_REQUESTED},
    State.CHANGES_REQUESTED: {State.FIXING},
    State.FIXING: {State.DEVELOPED},
    State.INTERRUPTED: {*ACTIVE, State.CANCELLED, State.BLOCKED, State.FAILED},
    State.BLOCKED: {State.INTERRUPTED},
    State.ACCEPTED: {State.BLOCKED},
}
STOPS = {State.INTERRUPTED, State.CANCELLED, State.FAILED, State.BLOCKED, State.REJECTED}


def canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def fingerprint(value) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


class Cancelled(ValueError):
    """Operator requested cancellation."""


class EvidenceLimit(ValueError):
    """The task has used its evidence budget."""


class Store:
    """Persist each state update and its audit event in the same transaction."""

    def __init__(self, path: Path):
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError("invalid task store")
        self.path = path
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY, rev INTEGER NOT NULL, data TEXT NOT NULL,
                    cancel_requested INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS active_intervals (
                    id TEXT PRIMARY KEY, task TEXT NOT NULL, seconds REAL NOT NULL, closed INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS pause_requests (task TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS quota_observations (
                    seq INTEGER PRIMARY KEY, provider TEXT NOT NULL, data TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    task TEXT NOT NULL REFERENCES tasks(id), seq INTEGER NOT NULL,
                    kind TEXT NOT NULL, timestamp REAL NOT NULL,
                    data TEXT NOT NULL, digest TEXT NOT NULL,
                    PRIMARY KEY (task, seq)
                );
            """)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("PRAGMA synchronous = FULL")
            with db:
                yield db
        finally:
            db.close()

    def active_usage(self, task_id: str) -> float:
        with self.connect() as db:
            return db.execute("SELECT COALESCE(SUM(seconds),0) FROM active_intervals WHERE task=?",
                              (task_id,)).fetchone()[0]

    def pause(self, task_id: str) -> dict:
        task = self.get(task_id)
        if task["state"] not in ACTIVE:
            raise ValueError("only a running task can be paused")
        with self.connect() as db:
            db.execute("INSERT OR IGNORE INTO pause_requests VALUES(?)", (task_id,))
        return {"task_id": task_id, "pause_requested": True}

    def paused(self, task_id: str) -> bool:
        with self.connect() as db:
            return db.execute("SELECT 1 FROM pause_requests WHERE task=?", (task_id,)).fetchone() is not None

    def clear_pause(self, task_id: str) -> None:
        with self.connect() as db:
            db.execute("DELETE FROM pause_requests WHERE task=?", (task_id,))

    def last_verified_inference(self, provider: str, role: str) -> dict | None:
        with self.connect() as db:
            rows = db.execute("SELECT data,timestamp,digest FROM events WHERE kind='raw_response' ORDER BY timestamp DESC").fetchall()
        for row in rows:
            data = json.loads(row["data"])
            if (data.get("provider") == provider and data.get("role") == role
                    and data.get("cli_version_verified") is True and data.get("output_complete") is True
                    and data.get("exit_code") == 0 and data.get("raw_sha") and row["digest"] == fingerprint(data)):
                return {"state": "AUTHENTICATED", "observed_at": row["timestamp"],
                        "source": "historical successful inference", "invocation_id": data["invocation_id"]}
        return None

    def provider_quota(self, provider: str):
        from .orchestration import Quota
        with self.connect() as db:
            row = db.execute("SELECT data FROM quota_observations WHERE provider=? ORDER BY seq DESC LIMIT 1",
                             (provider,)).fetchone()
        return Quota(**json.loads(row["data"])) if row else Quota()

    def record_quota(self, provider: str, observation) -> None:
        from dataclasses import asdict
        with self.connect() as db:
            db.execute("INSERT INTO quota_observations(provider,data) VALUES(?,?)",
                       (provider, canonical(asdict(observation))))

    def create(self, spec: dict, snapshot: dict) -> dict:
        now = time.time()
        task = {
            "id": uuid4().hex, "rev": 0, "spec": spec, "snapshot": snapshot,
            "policy_sha": fingerprint(snapshot), "state": State.CREATED,
            "candidate": None, "attempt": 0, "invocations": {"developer": 0, "reviewer": 0},
            "created_at": now, "updated_at": now, "started_at": None,
        }
        with self.connect() as db:
            db.execute("INSERT INTO tasks(id,rev,data) VALUES(?,?,?)",
                       (task["id"], 0, canonical(task)))
            self._event(db, task, "transition", {"from": None, "to": State.CREATED, "reason": "created"})
        return task

    def get(self, task_id: str) -> dict:
        with self.connect() as db:
            row = db.execute("SELECT data,cancel_requested FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise ValueError("unknown task")
        return {**json.loads(row["data"]), "cancel_requested": bool(row["cancel_requested"])}

    def history(self, task_id: str) -> list[dict]:
        with self.connect() as db:
            rows = db.execute("SELECT seq,kind,timestamp,data,digest FROM events WHERE task=? ORDER BY seq",
                              (task_id,)).fetchall()
        return [{**dict(row), "data": json.loads(row["data"])} for row in rows]

    def _event(self, db, task: dict, kind: str, data: dict) -> None:
        db.execute("INSERT INTO events VALUES(?,?,?,?,?,?)",
                   (task["id"], task["rev"], kind, time.time(), canonical(data), fingerprint(data)))

    def save(self, task: dict, kind: str, event: dict, *, recovery=False, **changes) -> dict:
        new = {**task, **changes, "rev": task["rev"] + 1, "updated_at": time.time()}
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not recovery:
                used = db.execute("SELECT COALESCE(SUM(length(data)),0) FROM events WHERE task=?",
                                  (task["id"],)).fetchone()[0]
                if used + len(canonical(event)) > task["spec"]["budget"]["evidence_bytes"]:
                    raise EvidenceLimit("evidence budget exhausted")
            if changes.get("state") == State.ACCEPTED:
                row = db.execute("SELECT cancel_requested FROM tasks WHERE id=?", (task["id"],)).fetchone()
                if row is not None and row["cancel_requested"]:
                    raise Cancelled("operator requested cancellation")
            cursor = db.execute("UPDATE tasks SET rev=?,data=? WHERE id=? AND rev=?",
                                (new["rev"], canonical(new), task["id"], task["rev"]))
            if cursor.rowcount != 1:
                raise RuntimeError("concurrent task update")
            self._event(db, new, kind, event)
        return new

    def transition(self, task: dict, target: State, reason: str, **changes) -> dict:
        previous = State(task["state"])
        if previous == State.PREFLIGHT and target == State.DEVELOPED and not (
            task["spec"].get("fixed_candidate") and task.get("candidate") == task["spec"]["fixed_candidate"]
            and task["invocations"]["developer"] == 0
        ):
            raise ValueError("only a bound fixed candidate may skip development")
        allowed = TRANSITIONS.get(previous, set())
        if target not in allowed and not (previous in ACTIVE and target in STOPS):
            raise ValueError(f"illegal transition {previous} → {target}")
        return self.save(task, "transition", {"from": previous, "to": target, "reason": reason},
                         recovery=target in STOPS, state=target, **changes)

    def completed_invalid_review(self, task: dict) -> bool:
        if (
            task["state"] != State.BLOCKED or task.get("resume_state") != State.REVIEWING
            or task.get("pending") != "reviewer" or task.get("stop_reason") != "provider result: invalid_response"
            or not task.get("candidate") or not task.get("rules") or not task.get("tests")
            or task.get("cancel_requested")
        ):
            return False
        recent = [item for item in self.history(task["id"])
                  if item["kind"] in {"invocation", "provider_result"}]
        if len(recent) < 2:
            return False
        invocation, response = recent[-2:]
        a, b = invocation["data"], response["data"]
        return (
            invocation["kind"] == "invocation" and response["kind"] == "provider_result"
            and all(row["digest"] == fingerprint(row["data"]) for row in (invocation, response))
            and a.get("role") == b.get("role") == "reviewer"
            and a.get("provider") == b.get("provider") == task["spec"]["reviewer"]
            and a.get("number") == task["invocations"]["reviewer"] and b.get("status") == "succeeded"
            and a.get("invocation_id") == b.get("invocation_id")
        )

    def invocation_limit(self, task: dict, role: str) -> int:
        original = task["spec"]["budget"][role]
        record = task.get("reviewer_budget_extension") if role == "reviewer" else None
        if record is None:
            return original
        if (
            record["task_id"] != task["id"] or record["original_reviewer"] != original
            or record["new_reviewer"] != original + 1 or record["candidate"] != task["candidate"]
            or record["policy_sha"] != task["policy_sha"] or task["spec"]["reviewer"] != "copilot"
            or not any(e["kind"] == "reviewer_budget_extension" and e["data"] == record
                       and e["digest"] == fingerprint(record) for e in self.history(task["id"]))
        ):
            raise ValueError("reviewer budget extension does not match task evidence")
        return record["new_reviewer"]

    def extend_reviewer_budget(self, task: dict, reason: str, *, authorized: bool) -> dict:
        if authorized is not True:
            raise ValueError("explicit operator authorization is required")
        if not reason.strip() or len(reason) > 400:
            raise ValueError("a bounded authorization reason is required")
        original = task["spec"]["budget"]["reviewer"]
        if (
            task.get("reviewer_budget_extension") or task["spec"]["reviewer"] != "copilot"
            or task["invocations"]["reviewer"] != original or not self.completed_invalid_review(task)
        ):
            raise ValueError("additional reviewer call requires an exhausted Copilot review with a completed response")
        record = {
            "task_id": task["id"], "candidate": task["candidate"], "policy_sha": task["policy_sha"],
            "original_reviewer": original, "new_reviewer": original + 1,
            "original_developer": task["spec"]["budget"]["developer"],
            "new_developer": task["spec"]["budget"]["developer"],
            "authorization_reason": reason, "authorized_at": time.time(),
            "invocations_used": task["invocations"],
        }
        return self.save(task, "reviewer_budget_extension", record, reviewer_budget_extension=record)

    def effective_deadline(self, task: dict) -> float:
        original = task["started_at"] + task["spec"]["budget"]["wall_seconds"]
        extension = task.get("deadline_extension")
        if extension is None:
            return original
        if extension["task_id"] != task["id"] or extension["original_deadline"] != original:
            raise ValueError("deadline extension does not match the task")
        if not any(
            event["kind"] == "deadline_extension" and event["data"] == extension
            and event["digest"] == fingerprint(extension)
            for event in self.history(task["id"])
        ):
            raise ValueError("deadline extension has no matching audit event")
        return extension["new_deadline"]

    def extend_deadline(self, task: dict, seconds: int, reason: str, *, authorized: bool) -> dict:
        if authorized is not True:
            raise ValueError("explicit operator authorization is required")
        if type(seconds) is not int or not 1 <= seconds <= 3600:
            raise ValueError("extension must be between 1 and 3600 seconds")
        if not reason.strip() or len(reason) > 400:
            raise ValueError("a bounded authorization reason is required")
        bounded_review_retry = (
            task.get("reviewer_budget_extension") and self.completed_invalid_review(task)
            and self.invocation_limit(task, "reviewer") > task["invocations"]["reviewer"]
        )
        deadline_blocked = (
            task["state"] == State.BLOCKED and task.get("stop_reason") == "task wall time exhausted"
            and not task.get("pending") and not task.get("cancel_requested") and task.get("resume_state") in ACTIVE
        )
        if not (deadline_blocked or bounded_review_retry):
            raise ValueError("only a deadline-blocked task with a safe checkpoint or authorized review retry can be extended")
        now = time.time()
        previous = self.effective_deadline(task)
        if previous > now and not bounded_review_retry:
            raise ValueError("the task already has an active deadline")
        if now + seconds <= previous:
            raise ValueError("the new deadline must extend the previous deadline")
        history = self.history(task["id"])
        prior = next((e for e in reversed(history) if e["kind"] == "transition"), {})
        if (
            not prior or prior["data"].get("to") != State.BLOCKED
            or prior["data"].get("reason") != task["stop_reason"]
            or prior["digest"] != fingerprint(prior["data"])
        ):
            raise ValueError("missing deadline-stop transition evidence")
        extension = {
            "task_id": task["id"], "original_deadline": task["started_at"] + task["spec"]["budget"]["wall_seconds"],
            "previous_deadline": previous, "new_deadline": now + seconds, "duration_seconds": seconds,
            "authorized_at": now, "authorization_reason": reason, "invocations_used": task["invocations"],
            "attempt": task["attempt"], "elapsed_wall_seconds": now - task["started_at"],
            "evidence_bytes_used": sum(len(canonical(event["data"])) for event in history),
            "candidate": task["candidate"], "policy_sha": task["policy_sha"],
            "budget": task["spec"]["budget"], "blocked_transition_sha": prior["digest"],
            "resume_state": task["resume_state"],
        }
        return self.save(task, "deadline_extension", extension, deadline_extension=extension)

    def request_cancel(self, task_id: str) -> dict:
        task = self.get(task_id)
        if State(task["state"]) == State.CREATED:
            return self.transition(task, State.CANCELLED, "operator cancelled")
        if State(task["state"]) in ACTIVE | {State.INTERRUPTED}:
            with self.connect() as db:
                db.execute("UPDATE tasks SET cancel_requested=1 WHERE id=?", (task_id,))
            return self.get(task_id)
        return task
