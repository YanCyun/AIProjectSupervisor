import json
import signal
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from aiprojectsupervisor.settings import ResourceBlocked
from aiprojectsupervisor.supervision.arena import _evaluate, authorization_filename, check_provider_window
from aiprojectsupervisor.supervision.tasks import fingerprint
from test_broker import CONFIG


def timed_out(signum, frame):
    raise TimeoutError("authorization test timed out")


class ExecutionAuthorizationTests(unittest.TestCase):
    def setUp(self):
        previous = signal.signal(signal.SIGALRM, timed_out)
        self.addCleanup(signal.signal, signal.SIGALRM, previous)
        signal.setitimer(signal.ITIMER_REAL, 5)
        self.addCleanup(signal.setitimer, signal.ITIMER_REAL, 0)
        CONFIG.verify_execution_storage()
        fixture = tempfile.TemporaryDirectory(dir=CONFIG.runtime)
        self.addCleanup(fixture.cleanup)
        self.settings = replace(CONFIG, root=Path(fixture.name))
        self.directory = self.settings.root / ".runtime" / "execution-control"
        self.directory.parent.mkdir(mode=0o700)
        self.directory.mkdir(mode=0o700)
        self.now = datetime.now(timezone.utc)
        self.policy = fingerprint({"mode": "fixture"})
        self.hold = {"freeze_id": "test-freeze", "reason": "synthetic fixture",
                     "scope": "all_execution", "activated_at": (self.now - timedelta(days=1)).isoformat()}

    def write(self, name, record):
        path = self.directory / name
        path.touch(mode=0o600)
        path.write_text(json.dumps(record))

    def record(self, **overrides):
        payload = {"authorization_id": "synthetic-test-id", "task_scope": "task", "operation": "provider",
                   "policy_sha": self.policy, "status": "AUTHORIZED", "revoked": False, "timezone": "UTC",
                   "valid_from": (self.now - timedelta(minutes=2)).isoformat(),
                   "valid_until": (self.now + timedelta(minutes=2)).isoformat(), **overrides}
        return {**payload, "evidence_binding": fingerprint(payload)}

    def freeze(self, state="RELEASED"):
        release = self.record(task_scope=self.hold["freeze_id"], operation="release_freeze",
                              policy_sha=fingerprint(self.hold)) if state == "RELEASED" else None
        self.write("freeze.json", {**self.hold, "state": state, "release_authorization": release})

    def grant(self, *, operation="provider", **overrides):
        self.write(authorization_filename("task", operation), self.record(operation=operation, **overrides))

    def authorize(self, operation="provider", **options):
        return check_provider_window(self.settings, "task", operation, self.policy, **options)

    def test_valid_authorization_window(self):
        self.freeze()
        self.grant()
        result = self.authorize()
        self.assertEqual(result["classification"], "SYSTEM_CLOCK")
        self.assertEqual(len(result["freeze_release_binding"]), 64)

    def test_window_not_yet_open(self):
        self.freeze()
        self.grant(valid_from=(self.now + timedelta(minutes=1)).isoformat())
        with self.assertRaises(ResourceBlocked):
            self.authorize()

    def test_expired_window(self):
        self.freeze()
        self.grant(valid_until=(self.now - timedelta(minutes=1)).isoformat())
        with self.assertRaises(ResourceBlocked):
            self.authorize()

    def test_revoked_authorization(self):
        self.freeze()
        self.grant(revoked=True)
        with self.assertRaises(ResourceBlocked):
            self.authorize()

    def test_scope_mismatch(self):
        self.freeze()
        self.grant(task_scope="other-task")
        with self.assertRaises(ResourceBlocked):
            self.authorize()

    def test_missing_authorization(self):
        self.freeze()
        with self.assertRaises(ResourceBlocked):
            self.authorize()

    def test_policy_fingerprint_mismatch(self):
        self.freeze()
        self.grant(policy_sha=fingerprint({"mode": "different"}))
        with self.assertRaises(ResourceBlocked):
            self.authorize()

    def test_freeze_blocks_heavy_work(self):
        self.freeze("ACTIVE")
        self.grant(operation="heavy")
        with self.assertRaises(ResourceBlocked):
            self.authorize("heavy")

    def test_restart_preserves_freeze(self):
        self.freeze("ACTIVE")
        self.grant(operation="heavy")
        code = """
from dataclasses import replace
from pathlib import Path
import sys
from aiprojectsupervisor.settings import ResourceBlocked, Settings
from aiprojectsupervisor.supervision.arena import check_provider_window

root = Path.cwd()
location = Path(sys.argv[1])
settings = replace(Settings.load(root / 'supervisor.toml', root), root=location, runtime=location / 'new-runtime')
try:
    check_provider_window(settings, 'task', 'heavy', sys.argv[2])
except ResourceBlocked:
    print('BLOCKED')
"""
        result = subprocess.run([sys.executable, "-B", "-c", code, str(self.settings.root), self.policy],
                                timeout=3, capture_output=True, check=True, text=True)
        self.assertEqual(result.stdout.strip(), "BLOCKED")
        self.assertEqual(json.loads((self.directory / "freeze.json").read_text())["state"], "ACTIVE")

    def test_synthetic_clock_cannot_change_system_time_check(self):
        self.freeze()
        start = datetime(2000, 1, 1, tzinfo=timezone.utc)
        bounds = {"valid_from": start.isoformat(), "valid_until": (start + timedelta(hours=1)).isoformat()}
        self.grant(**bounds)
        result = _evaluate(self.record(**bounds), "task", "provider", self.policy, start, synthetic=True)
        self.assertEqual(result["classification"], "SYNTHETIC_CLOCK")
        with self.assertRaises(ResourceBlocked):
            self.authorize()

    def test_synthetic_clock_cannot_authorize_provider(self):
        self.freeze("ACTIVE")
        proof = _evaluate(self.record(), "task", "provider", self.policy, self.now, synthetic=True)
        self.assertEqual(proof["classification"], "SYNTHETIC_CLOCK")
        self.write(authorization_filename("task", "provider"), proof)
        with self.assertRaises(ResourceBlocked):
            self.authorize()
        self.freeze()
        with self.assertRaises(ResourceBlocked):
            self.authorize()

    def test_timezone_and_midnight_boundaries(self):
        zone = ZoneInfo("Asia/Taipei")
        start = datetime(2026, 12, 8, 23, 55, tzinfo=zone)
        end = start + timedelta(minutes=10)
        record = self.record(timezone=zone.key, valid_from=start.isoformat(), valid_until=end.isoformat())
        for instant in (start, start + timedelta(minutes=6)):
            _evaluate(record, "task", "provider", self.policy, instant.astimezone(timezone.utc), synthetic=True)
        for instant in (start - timedelta(seconds=1), end):
            with self.assertRaises(ValueError):
                _evaluate(record, "task", "provider", self.policy, instant, synthetic=True)
        with self.assertRaises(ValueError):
            _evaluate(record, "task", "provider", self.policy, start, through=end + timedelta(seconds=1),
                      synthetic=True)
