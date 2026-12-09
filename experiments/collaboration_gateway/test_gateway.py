import json
import os
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from gateway import ARGUMENTS, Gateway, MAX_FRAME, RATE_PER_MINUTE, canonical, signature


HERE = Path(__file__).resolve().parent
RUNTIME = HERE.parents[1] / ".runtime"


class GatewayTest(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory(dir=RUNTIME)
        self.addCleanup(root.cleanup)
        self.directory = Path(root.name)
        self.db = self.directory / "gateway.sqlite3"
        self.keys = {"demo-both": secrets.token_bytes(32), "demo-supervisor": secrets.token_bytes(32)}
        grants = frozenset(ARGUMENTS) - {"ping"}
        self.grants = {"demo-both": (self.keys["demo-both"], dict.fromkeys(("supervisor-demo", "arena-demo"), grants)),
                       "demo-supervisor": (self.keys["demo-supervisor"], {"supervisor-demo": grants})}
        self.gateway = Gateway(self.db, self.grants, clock=lambda: 1000)

    def wire(self, tool, args, principal="demo-both", *, now=1000):
        message = {"principal": principal, "tool": tool, "arguments": args, "nonce": uuid.uuid4().hex,
                   "timestamp": now}
        return canonical({"message": message, "signature": signature(self.keys[principal], message)})

    def call(self, tool, args, principal="demo-both"):
        return self.gateway.handle(self.wire(tool, args, principal))

    def submit(self, project, description="Synthetic A", key="same-key"):
        return self.call("submit_test_task", {"project_id": project, "description": description,
                                             "idempotency_key": key})

    def test_stdio_two_projects_persistent_restarted_readback(self):
        env = {"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1",
               "COLLAB_P0_BOTH_KEY": self.keys["demo-both"].hex(),
               "COLLAB_P0_SUPERVISOR_KEY": self.keys["demo-supervisor"].hex()}
        self.db.chmod(0o600)
        def run(*calls):
            payload = b"\n".join(self.wire(tool, args, now=int(time.time())) for tool, args in calls) + b"\n"
            output = subprocess.run([sys.executable, str(HERE / "local_stdio.py"), str(self.directory)],
                                    input=payload, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    env=env, timeout=4, check=True)
            self.assertEqual(output.stderr, b"")
            return [json.loads(row) for row in output.stdout.splitlines()]
        ping, *results = run(("ping", {}), *[
            (tool, {"project_id": project, **args})
            for project in ("supervisor-demo", "arena-demo")
            for tool, args in (("project_status", {}), ("submit_test_task", {
                "description": f"Fixture for {project}", "idempotency_key": "test-key"}))
        ])
        self.assertEqual(ping["result"]["service_status"], "ready")
        self.assertEqual([row["result"]["project_id"] for row in results],
                         ["supervisor-demo", "supervisor-demo", "arena-demo", "arena-demo"])
        self.assertEqual(results[0]["result"]["synthetic_status"], "ready")
        left, right = [row["result"]["test_task_id"] for row in results[1::2]]
        self.assertNotEqual(left, right)
        a, b, denied = run(*[("test_task_status", {"project_id": project, "test_task_id": task}) for project, task
                             in (("supervisor-demo", left), ("arena-demo", right), ("arena-demo", left))])
        self.assertEqual(a["result"]["description"], "Fixture for supervisor-demo")
        self.assertEqual(b["result"]["description"], "Fixture for arena-demo")
        self.assertEqual(denied["error"], "TASK_NOT_FOUND")
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM task").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM audit").fetchone()[0], 8)

    def test_truncated_frame_never_submits(self):
        env = {"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1",
               "COLLAB_P0_BOTH_KEY": self.keys["demo-both"].hex(),
               "COLLAB_P0_SUPERVISOR_KEY": self.keys["demo-supervisor"].hex()}
        self.db.chmod(0o600)
        frame = self.wire("submit_test_task", {"project_id": "arena-demo", "description": "Fixture",
                                               "idempotency_key": "test-key"}, now=int(time.time()))
        output = subprocess.run([sys.executable, str(HERE / "local_stdio.py"), str(self.directory)],
                                input=frame, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=4)
        self.assertEqual(output.returncode, 1)
        self.assertEqual(json.loads(output.stdout)["error"], "INCOMPLETE_FRAME")
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM task").fetchone()[0], 0)

    def test_plugin_schema_matches_local_tool_inputs(self):
        tools = json.loads((HERE / "plugin-tools.json").read_bytes())["tools"]
        self.assertEqual({tool["name"] for tool in tools}, set(ARGUMENTS))
        for tool in tools:
            schema = tool["inputSchema"]
            self.assertEqual(set(schema["required"]), set(ARGUMENTS[tool["name"]]))
            self.assertEqual(set(schema["properties"]), set(schema["required"]))
            self.assertFalse(schema["additionalProperties"])
            self.assertEqual(tool["annotations"]["readOnlyHint"], tool["name"] != "submit_test_task")

    def test_auth_schema_and_project_denials(self):
        raw = json.loads(self.wire("ping", {}))
        raw["signature"] = "0" * 64
        duplicate = b'{"signature":"x","signature":"y","message":{}}'
        for frame, expected in ((b"{}", "AUTH_REQUIRED"), (canonical(raw), "AUTH_DENIED"),
                                (duplicate, "INVALID_SCHEMA"), (b"x" * (MAX_FRAME + 1), "REQUEST_TOO_LARGE"),
                                (self.wire("ping", {}, now=900), "STALE_REQUEST")):
            self.assertEqual(self.gateway.handle(frame)["error"], expected)
        for project, expected in (("arena-demo", "PROJECT_DENIED"), ("unknown", "PROJECT_DENIED"),
                                  ("../arena-demo", "INVALID_SCHEMA")):
            self.assertEqual(self.call("project_status", {"project_id": project}, "demo-supervisor")["error"],
                             expected)
        self.assertEqual(self.call("project_status", {"project_id": "supervisor-demo", "workspace": "/root"})["error"],
                         "INVALID_SCHEMA")
        self.assertEqual(self.call("shell", {})["error"], "INVALID_SCHEMA")

    def test_replay_idempotency_audit_and_principal_isolation(self):
        args = {"project_id": "supervisor-demo", "description": "Synthetic A", "idempotency_key": "same-key"}
        frame = self.wire("submit_test_task", args)
        first = self.gateway.handle(frame)
        self.gateway = Gateway(self.db, self.grants, clock=lambda: 1000)
        self.assertEqual(self.gateway.handle(frame)["error"], "REPLAY")
        repeated = self.submit("supervisor-demo")
        self.assertEqual(first["result"], repeated["result"])
        self.assertNotEqual(first["request_id"], repeated["request_id"])
        self.assertEqual(self.submit("supervisor-demo", "Different")["error"], "IDEMPOTENCY_CONFLICT")
        query = {"project_id": "supervisor-demo", "test_task_id": first["result"]["test_task_id"]}
        self.assertEqual(self.call("test_task_status", query, "demo-supervisor")["error"], "TASK_NOT_FOUND")
        with sqlite3.connect(self.db) as db:
            rows = db.execute("SELECT request_id, principal, project, tool, outcome FROM audit ORDER BY rowid").fetchall()
            self.assertEqual([r[-1] for r in rows], ["OK", "REPLAY", "OK", "IDEMPOTENCY_CONFLICT", "TASK_NOT_FOUND"])
            self.assertEqual(len({r[0] for r in rows}), 5)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM task").fetchone()[0], 1)
        for value in (self.keys["demo-both"].hex().encode(), json.loads(frame)["signature"].encode()):
            self.assertNotIn(value, self.db.read_bytes())
        self.assertNotIn(b"Synthetic A", str(rows).encode())

    def test_rate_limit_and_capacity(self):
        with patch("gateway.MAX_ROWS", 2):
            for _ in range(2):
                self.assertIn("result", self.call("ping", {}))
            self.assertEqual(self.call("ping", {})["error"], "RESOURCE_LIMIT")
        for _ in range(RATE_PER_MINUTE - 2):
            self.assertIn("result", self.call("ping", {}))
        self.gateway = Gateway(self.db, self.grants, clock=lambda: 1000)
        self.assertEqual(self.call("ping", {})["error"], "RATE_LIMITED")

    def test_deadline_storage_failure_and_no_partial_write(self):
        with sqlite3.connect(self.db) as lock:
            lock.execute("BEGIN EXCLUSIVE")
            self.assertEqual(self.submit("supervisor-demo")["error"], "STORAGE_UNAVAILABLE")
        ticks = iter([0.0, 1.0])
        self.gateway.monotonic = lambda: next(ticks, 1.0)
        self.assertEqual(self.submit("supervisor-demo")["error"], "DEADLINE_EXCEEDED")
        self.gateway.monotonic = time.monotonic
        with sqlite3.connect(self.db) as db:
            db.execute("CREATE TRIGGER reject_audit BEFORE INSERT ON audit BEGIN SELECT RAISE(FAIL,'blocked'); END")
        self.assertEqual(self.submit("supervisor-demo")["error"], "STORAGE_UNAVAILABLE")
        with sqlite3.connect(self.db) as db:
            for table in ("task", "nonce", "audit"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)
