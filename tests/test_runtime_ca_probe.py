"""Loopback-only CA differential with the actual pinned CLI and broker mounts."""
import socket
import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiprojectsupervisor.process import Runner
from aiprojectsupervisor.supervision import runtime_ca
from aiprojectsupervisor.supervision.broker import Broker
from aiprojectsupervisor.supervision.broker_ipc import broker_endpoint
from aiprojectsupervisor.supervision.broker_runtime import broker_provider_argv, with_egress
from aiprojectsupervisor.supervision.codex_runtime import SANDBOX_EXECUTABLE, pinned_install
from aiprojectsupervisor.supervision.egress import CodexEgressPolicy, endpoint
from aiprojectsupervisor.supervision.providers import BrokeredCodex
from test_broker import CONFIG
from test_broker_task import controlled_fixture


class RuntimeCAExperiment(unittest.TestCase):
    def test_pinned_cli_ca_differential(self):
        self.assertEqual({name for _, name in socket.if_nameindex()}, {"lo"})
        self.assertNotEqual(Path("/proc/self/ns/net").stat(), Path("/proc/1/ns/net").stat())
        CONFIG.verify_execution_storage()
        install = pinned_install(CONFIG)
        results = {}
        with tempfile.TemporaryDirectory(dir=CONFIG.private_directory(CONFIG.runtime / "workspaces")) as name:
            root = Path(name)
            other, key = root / "other.pem", root / "other-key.pem"
            subprocess.run(["openssl", "req", "-x509", "-nodes", "-newkey", "ec",
                            "-pkeyopt", "ec_paramgen_curve:prime256v1", "-days", "1",
                            "-subj", "/CN=unrelated.invalid", "-keyout", str(key), "-out", str(other)],
                           check=True, timeout=5, capture_output=True)
            with controlled_fixture(root, "websocket_fallback", mount_ca=False) as (destination, transport, server):
                server.calls = []
                server.final = {"ok": True}
                valid_ca = root / "test-ca.pem"
                for case, ca in (("A", None), ("B", valid_ca), ("C", other), ("D", valid_ca)):
                    with self.subTest(case=case):
                        server.observations.clear()
                        server.upgrades.clear()
                        # A single endpoint, with only the server certificate changed for D.
                        if case == "D":
                            server.socket.context.load_cert_chain(other, key)
                        base = CONFIG.private_directory(root / case)
                        empty, tmp, workspace, scratch, journal = (
                            CONFIG.private_directory(base / d)
                            for d in ("empty", "tmp", "work", "scratch", "journal"))
                        (tmp / "home").mkdir(mode=0o700)
                        (tmp / "broker-schema.json").write_text(
                            '{"type":"object","properties":{"ok":{"type":"boolean"}},"required":["ok"],'
                            '"additionalProperties":false}')
                        auth = base / "auth.json"
                        auth.write_text('{"fixture":true}')
                        auth.chmod(0o600)
                        guard = CONFIG.verify_execution_storage
                        runner = Runner(tmp, CONFIG.output_limit, guard)
                        env = runtime_ca.DEVELOPER_ENV.copy()
                        broker = Broker(settings=CONFIG, task_id="ca-probe", invocation_id=case, policy_sha="fixture",
                                        policy={}, workspace=workspace, scratch=scratch,
                                        evidence=journal / "tools.jsonl", guard=guard)
                        with broker_endpoint(broker, base / "ipc", 25, require_mounted_peer=True) as (ipc, errors), \
                                endpoint(CONFIG, base / "egress", CodexEgressPolicy("ca-probe", case, "developer", 25),
                                         fixture=destination) as (proxy, _, _):
                            wrapped = broker_provider_argv(CONFIG, empty, tmp, ipc, inference_network=False, auth=auth)
                            wrapped[-1:-1] = ["--ro-bind", str(install), "/provider"]
                            command = [SANDBOX_EXECUTABLE, *BrokeredCodex(SANDBOX_EXECUTABLE, runner, empty, env).invocation()]
                            _, command, env = transport(wrapped, command, env)
                            command = [arg.replace("request_max_retries=2", "request_max_retries=0")
                                       .replace("stream_max_retries=2", "stream_max_retries=0")
                                       if arg.startswith("model_providers.fixture=") else arg for arg in command]
                            if ca:
                                with patch.object(runtime_ca, "CA_SOURCE", ca), \
                                        patch.object(runtime_ca, "CA_SHA256", hashlib.sha256(ca.read_bytes()).hexdigest()):
                                    wrapped, env = runtime_ca.mount_runtime_ca(wrapped, env)
                            wrapped, command = with_egress(CONFIG, wrapped, command, proxy)
                            raw = runner.run([*wrapped, *command], empty, env, 20, b"Return the synthetic result.")
                        self.assertFalse(errors)
                        combined = (raw.stdout + raw.stderr).lower()
                        results[case] = {
                            "status": raw.status, "exit_code": raw.code,
                            "wss_upgrades": len(server.upgrades), "https_requests": len(server.observations),
                            "unknown_issuer": b"unknownissuer" in combined,
                            "invalid_leaf": b"causedasendentity" in combined,
                        }
                        if case == "B":
                            self.assertEqual(raw.code, 0)
                            self.assertEqual(len(server.upgrades), 1)
                            self.assertEqual(len(server.observations), 1)
                        else:
                            self.assertIn(raw.code, (1, -9))
                            self.assertIn(b"causedasendentity" if case == "D" else b"unknownissuer", combined)
                            self.assertEqual((len(server.upgrades), len(server.observations)), (0, 0))
        if requested := os.environ.get("AI_SUPERVISOR_OFFLINE_CAPTURE_DIR"):
            directory = CONFIG.private_directory(Path(requested))
            with (directory / "synthetic-ca-differential.json").open("x") as stream:
                os.fchmod(stream.fileno(), 0o600)
                json.dump(results, stream, sort_keys=True)
