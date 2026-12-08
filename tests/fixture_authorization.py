"""Private per-test task grants. The production Freeze is still checked."""
import json
from pathlib import Path
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from aiprojectsupervisor.supervision import arena
from aiprojectsupervisor.supervision.engine import Supervisor
from aiprojectsupervisor.supervision.tasks import fingerprint


class FixtureAuthorization:
    def __init__(self, case, settings):
        runtime_base = settings.root / ".runtime"
        if settings.runtime == runtime_base or not settings.runtime.is_relative_to(runtime_base):
            raise ValueError("fixture authorization requires a private test runtime")
        self.settings = settings
        self.test_id = case.id()
        self.fixture_settings = replace(settings, root=settings.runtime)
        base = settings.private_directory(settings.runtime / ".runtime")
        self.directory = settings.private_directory(base / "execution-control")
        read = arena._read
        create = Supervisor.create

        def read_fixture(config, name):
            if config == settings and name != "freeze.json":
                return read(self.fixture_settings, name)
            return read(config, name)

        def create_fixture(supervisor, raw):
            task = create(supervisor, raw)
            if supervisor.settings == settings:
                self.grant(task, "heavy")
            return task

        case.enterContext(patch.object(arena, "_read", read_fixture))
        case.enterContext(patch.object(Supervisor, "create", create_fixture))

    def grant(self, task, operation):
        if operation not in {"heavy", "provider", "provider_login"}:
            raise ValueError("unsupported fixture operation")
        if operation != "heavy" and Path("/proc/self/ns/net").stat() == Path("/proc/1/ns/net").stat():
            raise ValueError("synthetic Provider grants require a separate network namespace")
        now = datetime.now(timezone.utc)
        record = {"authorization_id": self.test_id, "task_scope": task["id"],
                  "operation": operation, "policy_sha": task["policy_sha"],
                  "status": "AUTHORIZED", "revoked": False, "timezone": "UTC",
                  "valid_from": now.isoformat(), "valid_until": (now + timedelta(minutes=70)).isoformat(),
                  "classification": "SYNTHETIC_OFFLINE_FIXTURE"}
        path = self.directory / arena.authorization_filename(task["id"], operation)
        path.touch(mode=0o600, exist_ok=False)
        path.write_text(json.dumps({**record, "evidence_binding": fingerprint(record)}))
