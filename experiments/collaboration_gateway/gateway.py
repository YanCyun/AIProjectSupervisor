"""Synthetic collaboration gateway with a local, newline-delimited transport."""

import hashlib
import hmac
import json
import re
import sqlite3
import time
import uuid
from contextlib import closing
from datetime import datetime, timezone


MAX_FRAME = 4096
MAX_ROWS = 1024
RATE_PER_MINUTE = 30
DEADLINE = 0.25
SKEW = 30
IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,64}")
SIGNATURE = re.compile(r"[0-9a-f]{64}")
PROJECTS = {
    "supervisor-demo": ("AIProjectSupervisor Demo", "ready", "synthetic-0.1", "2026-12-10T00:00:00Z"),
    "arena-demo": ("AI Trading Arena Demo", "ready", "synthetic-0.1", "2026-12-10T00:00:00Z"),
}
ARGUMENTS = {
    "ping": {},
    "project_status": {"project_id": "id"},
    "submit_test_task": {"project_id": "id", "description": "text", "idempotency_key": "id"},
    "test_task_status": {"project_id": "id", "test_task_id": "id"},
}


class Rejected(Exception):
    pass


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def timestamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def unique_object(entries):
    obj = dict(entries)
    if len(obj) != len(entries):
        raise ValueError("duplicate key")
    return obj


def invalid_constant(_):
    raise ValueError("invalid JSON constant")


def signature(key, message):
    return hmac.digest(key, b"collaboration-p0/v1\0" + canonical(message), "sha256").hex()


def identifier(value):
    return isinstance(value, str) and IDENTIFIER.fullmatch(value) is not None


class Gateway:
    def __init__(self, path, principals, *, clock=time.time, monotonic=time.monotonic):
        self.path = path
        self.principals = principals
        self.clock = clock
        self.monotonic = monotonic
        with closing(self.connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS task (
                    principal TEXT, project TEXT, key TEXT, id TEXT UNIQUE,
                    description TEXT, created TEXT, PRIMARY KEY (principal, project, key)
                );
                CREATE TABLE IF NOT EXISTS nonce (
                    principal TEXT, nonce TEXT, expiry INTEGER, PRIMARY KEY (principal, nonce)
                );
                CREATE TABLE IF NOT EXISTS audit (
                    request_id TEXT PRIMARY KEY, principal TEXT, project TEXT,
                    tool TEXT, at INTEGER, outcome TEXT
                );
                CREATE INDEX IF NOT EXISTS audit_rate ON audit(principal, at);
            """)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=0.05)
        db.execute("PRAGMA max_page_count=2048")
        return db

    def handle(self, raw):
        request_id = uuid.uuid4().hex
        deadline = self.monotonic() + DEADLINE
        try:
            if len(raw) > MAX_FRAME:
                raise Rejected("REQUEST_TOO_LARGE")
            envelope = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object, parse_constant=invalid_constant)
            if not isinstance(envelope, dict) or set(envelope) != {"message", "signature"}:
                raise Rejected("AUTH_REQUIRED")
            msg, mac = envelope["message"], envelope["signature"]
            if (not isinstance(msg, dict) or set(msg) != {"principal", "timestamp", "nonce", "tool", "arguments"}
                    or not all(identifier(msg[name]) for name in ("principal", "nonce", "tool"))
                    or not isinstance(mac, str) or not SIGNATURE.fullmatch(mac)):
                raise Rejected("INVALID_SCHEMA")
            principal = self.principals.get(msg["principal"])
            if principal is None or not hmac.compare_digest(mac, signature(principal[0], msg)):
                raise Rejected("AUTH_DENIED")
            now = int(self.clock())
            if type(msg["timestamp"]) is not int or abs(now - msg["timestamp"]) > SKEW:
                raise Rejected("STALE_REQUEST")
            result = self.transact(msg, principal[1], now, deadline, request_id)
            return {"request_id": request_id, **result}
        except (ValueError, RecursionError):
            error = "INVALID_SCHEMA"
        except Rejected as exc:
            error = str(exc)
        except sqlite3.Error:
            error = "DEADLINE_EXCEEDED" if self.monotonic() >= deadline else "STORAGE_UNAVAILABLE"
        return {"request_id": request_id, "error": error}

    def transact(self, msg, grants, now, deadline, request_id):
        principal, tool, args = msg["principal"], msg["tool"], msg["arguments"]
        with closing(self.connect()) as db, db:
            db.set_progress_handler(lambda: int(self.monotonic() >= deadline), 100)
            db.execute("BEGIN IMMEDIATE")
            if self.monotonic() >= deadline:
                raise Rejected("DEADLINE_EXCEEDED")
            count = db.execute("SELECT COUNT(*) FROM audit WHERE principal=? AND at>?",
                               (principal, now - 60)).fetchone()[0]
            if count >= RATE_PER_MINUTE:
                raise Rejected("RATE_LIMITED")
            if db.execute("SELECT COUNT(*) FROM audit").fetchone()[0] >= MAX_ROWS:
                raise Rejected("RESOURCE_LIMIT")
            db.execute("DELETE FROM nonce WHERE expiry<?", (now,))
            inserted = db.execute("INSERT OR IGNORE INTO nonce VALUES (?,?,?)",
                                  (principal, msg["nonce"], msg["timestamp"] + SKEW)).rowcount
            audited_project = None
            try:
                if not inserted:
                    raise Rejected("REPLAY")
                spec = ARGUMENTS.get(tool)
                if spec is None or not isinstance(args, dict) or set(args) != set(spec):
                    raise Rejected("INVALID_SCHEMA")
                for name, kind in spec.items():
                    value = args[name]
                    if kind == "id" and not identifier(value):
                        raise Rejected("INVALID_SCHEMA")
                    if kind == "text" and (not isinstance(value, str) or not 1 <= len(value) <= 256
                                           or not value.isascii() or not value.isprintable()
                                           or not value.strip()):
                        raise Rejected("INVALID_SCHEMA")
                project = args.get("project_id")
                if project is not None:
                    if project not in PROJECTS or tool not in grants.get(project, frozenset()):
                        raise Rejected("PROJECT_DENIED")
                    audited_project = project
                result = {"result": self.dispatch(db, principal, project, tool, args, now)}
            except Rejected as exc:
                result = {"error": str(exc)}
            db.execute("INSERT INTO audit VALUES (?,?,?,?,?,?)",
                       (request_id, principal, audited_project, tool if tool in ARGUMENTS else None,
                        now, result.get("error", "OK")))
            if self.monotonic() >= deadline:
                raise Rejected("DEADLINE_EXCEEDED")
            return result

    @staticmethod
    def dispatch(db, principal, project, tool, args, now):
        if tool == "ping":
            return {"gateway_version": "0.1-p0", "server_timestamp": timestamp(now), "service_status": "ready"}
        if tool == "project_status":
            name, status, version, updated = PROJECTS[project]
            return {"project_id": project, "project_name": name, "synthetic_status": status,
                    "synthetic_version": version, "updated_timestamp": updated}
        if tool == "submit_test_task":
            key, description = args["idempotency_key"], args["description"]
            row = db.execute("SELECT id,description FROM task WHERE principal=? AND project=? AND key=?",
                             (principal, project, key)).fetchone()
            if row is not None and row[1] != description:
                raise Rejected("IDEMPOTENCY_CONFLICT")
            task = row[0] if row is not None else uuid.uuid4().hex
            if row is None:
                db.execute("INSERT INTO task VALUES (?,?,?,?,?,?)",
                           (principal, project, key, task, description, timestamp(now)))
            return {"project_id": project, "test_task_id": task, "task_status": "stored"}
        row = db.execute("SELECT description,created FROM task WHERE principal=? AND project=? AND id=?",
                         (principal, project, args["test_task_id"])).fetchone()
        if row is None:
            raise Rejected("TASK_NOT_FOUND")
        return {"project_id": project, "test_task_id": args["test_task_id"], "task_status": "stored",
                "description": row[0], "created_timestamp": row[1]}
