"""Exercise the production reviewer transport against a synthetic TLS/SSE service."""
import base64
import datetime
import json
import tempfile
import unittest
from uuid import uuid4
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from aiprojectsupervisor.agent import Request, Status
from aiprojectsupervisor.process import Runner
from aiprojectsupervisor.supervision import providers, runtime_ca
from aiprojectsupervisor.supervision.codex_runtime import EXECUTABLE_SHA256, PACKAGE_SHA256, VERSION
from aiprojectsupervisor.supervision.evidence import Vault, analyze, from_raw, sha
from aiprojectsupervisor.supervision.tasks import Store
from aiprojectsupervisor.supervision.worktrees import git
from test_broker import CONFIG
from test_broker_task import controlled_fixture
from fixture_authorization import FixtureAuthorization


def fake_auth(label):
    def pack(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    token = pack({"alg": "HS256"}) + "." + pack({
        "email": f"{label}@example.invalid",
        "https://api.openai.com/auth": {"chatgpt_account_id": label, "chatgpt_plan_type": "plus"},
    }) + ".Zml4dHVyZQ"
    return {"auth_mode": "chatgpt", "last_refresh": datetime.datetime.now(datetime.UTC).isoformat(),
            "tokens": {"id_token": token, "access_token": f"{label}-synthetic-access",
                       "refresh_token": f"{label}-synthetic-refresh", "account_id": label}}


class PinnedReviewerTests(unittest.TestCase):
    def test_controlled_reviewer_role_uses_pinned_cli_and_own_session(self):
        CONFIG.verify_execution_storage()
        with tempfile.TemporaryDirectory(dir=CONFIG.runtime) as name:
            root = Path(name)
            settings = replace(CONFIG, runtime=root)
            settings.private_directory(root / "role-auth")
            for role in ("developer", "reviewer"):
                auth = providers.role_auth_file(settings, "codex", role)
                settings.private_directory(auth.parent.parent)
                settings.private_directory(auth.parent)
                auth.write_text(json.dumps(fake_auth(role)))
                auth.chmod(0o600)
            candidate = root / "candidate"
            candidate.mkdir()
            marker = candidate / "candidate.txt"
            marker.write_text("unchanged candidate")
            runner = Runner(settings.private_directory(root / "runner"), settings.output_limit,
                            settings.verify_execution_storage)
            git(candidate, "init", "--template=", "-q")
            git(candidate, "add", "candidate.txt")
            git(candidate, "commit", "-qm", "Synthetic reviewer candidate")
            revision = git(candidate, "rev-parse", "HEAD").decode().strip()
            request = Request(json.dumps({"candidate": revision, "candidate_diff": "synthetic independent diff"}), candidate, 30)
            store = Store(root / "reviewer-evidence.sqlite")
            task = store.create({"baseline": revision, "reviewer": "codex",
                                 "budget": {"evidence_bytes": 1 << 20}}, {"synthetic": True})
            FixtureAuthorization(self, settings).grant(task, "provider")
            role = providers.ProviderRole(settings, "codex", "reviewer",
                                          settings.private_directory(root / "reviewer"), runner,
                                          task_scope=(task["id"], task["policy_sha"]))
            binding = {"task_id": task["id"], "invocation_id": uuid4().hex, "role": "reviewer",
                       "provider": "codex", "baseline": revision, "candidate": revision,
                       "policy_sha": task["policy_sha"], "wire_format": "codex", "cli_version": VERSION,
                       "prompt_sha": sha(providers.provider_prompt("codex", "reviewer", request).encode()),
                       "runtime": {"executable_sha256": EXECUTABLE_SHA256, "package_sha256": PACKAGE_SHA256}}
            task = store.save(task, "invocation", binding, candidate=revision)
            vault = Vault(settings, store, root / "raw-evidence")
            original_endpoint = providers.egress_endpoint
            original_sandbox = providers.sandbox_argv
            original_run = providers.Transport.run
            captures = []

            def capture(raw, known):
                nonlocal task
                captures.append(raw)
                task, _ = vault.capture(task, binding, raw, known)

            with controlled_fixture(root) as (destination, _, server):
                server.calls = []
                server.final = {"verdict": "APPROVE", "findings": []}
                config = ('{name="fixture",base_url="https://fixture.invalid/v1",env_key="FIXTURE_AUTH",'
                          'wire_api="responses",request_max_retries=0,stream_max_retries=0}')

                def endpoint(settings, directory, policy):
                    return original_endpoint(settings, directory, policy, fixture=destination)

                def sandbox(workspace, temporary, cwd, *, network=False):
                    self.assertFalse(network)
                    argv = original_sandbox(workspace, temporary, cwd, network=network)
                    return argv

                def run(transport, argv, cwd, env, timeout, stdin=b""):
                    if stdin:
                        self.assertEqual(transport.auth, providers.role_auth_file(settings, "codex", "reviewer"))
                        self.assertNotEqual(transport.workspace, candidate)
                        # Probe the same namespaces immediately before exec with synthetic credentials only.
                        probe = """
import errno, json, os, socket, sys
assert {name for _, name in socket.if_nameindex()} == {'lo'}
assert not os.path.exists('/broker.sock')
try:
    fd = os.open('/agent/vendor/auth.json', os.O_WRONLY)
except OSError as exc:
    assert exc.errno == errno.EROFS
else:
    os.close(fd)
    raise AssertionError('role credential mount is writable')
with open('/agent/vendor/auth.json') as credential:
    assert json.load(credential)['tokens']['account_id'] == 'reviewer'
assert not os.listdir('/workspace')
os.execv(sys.argv[1], sys.argv[1:])
"""
                        argv = ["/usr/bin/python3", "-c", probe, *argv[:-1],
                                "-c", 'model_provider="fixture"', "-c", 'model="gpt-5.4"',
                                "-c", f"model_providers.fixture={config}", "-"]
                        env = {**env, "FIXTURE_AUTH": "synthetic-fixture"}
                    return original_run(transport, argv, cwd, env, timeout, stdin)

                ca = root / "test-ca.pem"
                with patch.object(runtime_ca, "CA_SOURCE", ca), \
                        patch.object(runtime_ca, "CA_SHA256", sha(ca.read_bytes())), \
                        patch.object(providers, "egress_endpoint", endpoint), \
                        patch.object(providers, "sandbox_argv", sandbox), \
                        patch.object(providers.Transport, "run", run):
                    result = role.run(request, capture, controlled_binding=binding)

                self.assertEqual(result.status, Status.SUCCEEDED, (result.error, captures[0].stderr if captures else None))
                _, value = analyze("reviewer", result, settings.output_limit)
                self.assertEqual(value["verdict"], "APPROVE")
                self.assertEqual(len(server.observations), 1)
                self.assertEqual(server.observations[0]["schema"], "json_schema")
            self.assertEqual(len(captures), 1)
            self.assertEqual(captures[0].code, 0)
            self.assertEqual(role.egress_evidence["policy"]["role"], "reviewer")
            self.assertEqual(role.egress_evidence["policy"]["invocation"], binding["invocation_id"])
            persisted, replay = vault.load(task, binding["invocation_id"])
            self.assertEqual(persisted["runtime"], binding["runtime"])
            recaptured, _ = from_raw("codex", "codex", replay)
            self.assertEqual(recaptured, result)
            self.assertFalse((role.root / "egress/egress.sock").exists())
            self.assertEqual(marker.read_text(), "unchanged candidate")
