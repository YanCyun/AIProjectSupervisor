import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from aiprojectsupervisor.agent import Status
from aiprojectsupervisor.process import Runner
from aiprojectsupervisor.settings import ResourceBlocked
from aiprojectsupervisor.supervision import final_gate as gate
from aiprojectsupervisor.supervision.broker_task import PIPELINE
from aiprojectsupervisor.supervision.codex_runtime import SANDBOX_EXECUTABLE, pinned_install
from aiprojectsupervisor.supervision.sandbox import SandboxUnavailable, sandbox_argv
from test_broker import CONFIG


class FinalGateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=CONFIG.runtime)
        self.addCleanup(tmp.cleanup)
        self.settings = replace(CONFIG, runtime=Path(tmp.name))
        self.task = {"id": "a" * 32, "policy_sha": "task-policy", "spec": {
            "baseline": gate.BASELINE,
            "repository": tmp.name,
            "developer_mode": "BROKERED_AGENT",
            "developer": "codex",
            "reviewer": "codex",
            "allowed_paths": ["aggregate.cpp", "adjustment.cpp"],
            "forbidden_paths": ["CMakeLists.txt", "required_test.cpp"],
            "allowed_operations": ["modify"],
            "tool_call_limit": 40,
            "tests": [PIPELINE],
            "budget": {"wall_seconds": 3600, "provider_timeout": 600, "developer": 1, "reviewer": 1, "fix_rounds": 0},
            "execution_budget": {"active_seconds": 1800, "provider_seconds": 1200, "paid_cents": 0, "retry_count": 0},
            "routing": {role: {"providers": ["codex"], "max_fallback": 0, "fallback_on": []}
                        for role in ("developer", "reviewer")},
        }}

    def test_missing_manifest_and_authorization_fail_closed(self):
        with self.assertRaises(SandboxUnavailable):
            gate.verify_offline(self.settings, self.task)
        with patch.object(gate, "check_provider_window", side_effect=ResourceBlocked("active freeze")):
            with self.assertRaises(ResourceBlocked):
                gate.require_gate(self.settings, self.task)

    def test_bound_revised_policy_authorizes_only_matching_evidence(self):
        base = self.settings.runtime / "final-gate" / self.task["id"]
        base.parent.mkdir(mode=0o700)
        base.mkdir(mode=0o700)
        tests = [*gate.REQUIRED_RESULTS, *(f"test_fixture_{n}" for n in range(166 - len(gate.REQUIRED_RESULTS)))]
        logs = ("".join(f"{name} (Synthetic.dummy) ... ok\n" for name in tests)
                + "\nRan 166 tests in 0.100s\n\nOK\n").encode()
        egress = {"hosts": ["chatgpt.com"], "port": 443, "attempts": 256, "connections": 32, "handlers": 8}
        proof = {"baseline": gate.BASELINE, "cli_version": gate.VERSION, "runtime": gate.RUNTIME,
                 "decision": {"verdict": "ACCEPT", "synthetic": True}, "sse_requests": 12,
                 "import": {"tool_calls": 11},
                 "egress": {"usage": {"state": "CLOSED"}, "policy": egress},
                 "pipeline": {"steps": [{"exit_code": 0}] * 3},
                 "synthetic_fd_boundaries": ["provider", "mcp_relay", "egress_relay", "worker", "independent_build"]}
        evidence = json.dumps(proof).encode()
        retry = json.dumps({"retry_policy": gate.RETRY_POLICY, "runtime": gate.RUNTIME,
                            "cli_version": gate.VERSION, "baseline": gate.BASELINE,
                            "cli_starts": 1, "developer_invocations": 1, "http_failure": 1,
                            "sse_disconnect": 1, "sse_requests": 12, "reconnect_notices": 1, "tool_calls": 11,
                            "egress": {"state": "CLOSED", "reserved": 3}}).encode()
        auth = {"classification": "SYSTEM_CLOCK", "evidence_binding": "fixture"}
        manifest = {"runtime_dependencies": gate.runtime_ca_manifest(),
                    "execution_authorization": dict.fromkeys(("provider", "heavy"), auth),"task": self.task["id"], "policy_sha": self.task["policy_sha"], "baseline": gate.BASELINE,
                    "required_test_sha": gate.REQUIRED_TEST, "developer_mode": "BROKERED_AGENT",
                    "roles": {"developer": "codex", "reviewer": "codex"}, "source_trees": {"fixture": "tree"},
                    "runtime": gate.RUNTIME, "cli_version": gate.VERSION, "egress": egress,
                    "retry_policy": gate.RETRY_POLICY, "retry_sha": gate.sha(retry),
                    "regression_sha": gate.sha(logs), "synthetic_sha": gate.sha(evidence)}
        (base / "binding.json").write_text(json.dumps(manifest))
        (base / "regression.log").write_bytes(logs)
        (base / "synthetic-acceptance.json").write_bytes(evidence)
        (base / "retry-acceptance.json").write_bytes(retry)
        for path in base.iterdir():
            path.chmod(0o600)
        with patch.object(gate, "source_trees", return_value={"fixture": "tree"}), \
                patch.object(gate, "pinned_install"), patch.object(gate, "git", return_value=b"fixture"), \
                patch.object(gate, "REQUIRED_TEST", gate.sha(b"fixture")), \
                patch.object(gate, "check_provider_window", return_value=auth):
            manifest["required_test_sha"] = gate.REQUIRED_TEST
            (base / "binding.json").write_text(json.dumps(manifest))
            self.assertEqual(len(gate.verify_offline(self.settings, self.task)), 64)
            self.assertEqual(len(gate.require_gate(self.settings, self.task)), 64)
            (base / "binding.json").write_text(json.dumps({**manifest, "runtime_dependencies": {}}))
            with self.assertRaisesRegex(SandboxUnavailable, "binding differs"):
                gate.require_gate(self.settings, self.task)
            (base / "binding.json").write_text(json.dumps({**manifest, "retry_policy": "unbounded"}))
            with self.assertRaisesRegex(SandboxUnavailable, "binding differs"):
                gate.require_gate(self.settings, self.task)
            (base / "binding.json").write_text(json.dumps(manifest))
            with self.assertRaisesRegex(SandboxUnavailable, "binding differs"):
                gate.verify_offline(self.settings, {**self.task, "policy_sha": "other"})
            (base / "regression.log").write_bytes(logs + b"\n")
            with self.assertRaisesRegex(SandboxUnavailable, "fingerprint differs"):
                gate.verify_offline(self.settings, self.task)

    def test_pinned_cli_rejects_retry_controls_on_built_in_openai(self):
        install = pinned_install(CONFIG)
        tmp = CONFIG.private_directory(self.settings.runtime / "tmp")
        (tmp / "home").mkdir(mode=0o700)
        empty = CONFIG.private_directory(self.settings.runtime / "empty")
        argv = sandbox_argv(empty, tmp, ".")
        argv[-1:-1] = ["--ro-bind", str(install), "/provider"]
        self.assertNotIn("--share-net", argv)
        for key in ("request_max_retries", "stream_max_retries"):
            with self.subTest(key=key):
                command = [SANDBOX_EXECUTABLE, "-c", f"model_providers.openai.{key}=0", "exec",
                           "--ignore-user-config", "--ephemeral", "--skip-git-repo-check",
                           "--sandbox", "read-only", "offline configuration validation"]
                result = Runner(tmp, 32768, CONFIG.verify_execution_storage).run(
                    [*argv, *command], empty, {"PATH": "/usr/bin:/bin", "HOME": "/tmp", "CODEX_HOME": "/tmp/home"},
                    10,
                )
                self.assertEqual(result.status, Status.FAILED)
                self.assertIn(b"reserved built-in provider IDs: `openai`", result.stderr)
                self.assertIn(b"Built-in providers cannot be overridden", result.stderr)

    def test_controlled_reconnect_notice_requires_a_successful_terminal_turn(self):
        from aiprojectsupervisor.supervision.responses import ResponseError, decode

        notice = {"type": "error", "message": "Reconnecting... 1/2 (stream disconnected before completion: "
                                             "Transport error: network error: error decoding response body)"}
        message = {"type": "item.completed", "item": {"id": "a", "type": "agent_message", "text": "{}"}}
        completed = {"type": "turn.completed"}

        def stream(*events):
            return b"\n".join(json.dumps(event).encode() for event in ({"type": "turn.started"}, *events)) + b"\n"

        for wire in ("codex-controlled", "codex-brokered"):
            self.assertEqual(decode(wire, stream(notice, message, completed)).text, "{}")
            for invalid in (
                stream(notice, message),
                stream(notice, {"type": "turn.failed"}, message, completed),
                stream({"type": "error", "message": "authorization failed"}, message, completed),
                stream(message, completed, notice),
            ):
                with self.assertRaises(ResponseError):
                    decode(wire, invalid)
        with self.assertRaises(ResponseError):
            decode("codex", stream(notice, message, completed))
