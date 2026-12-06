import json
import os
import socket
import signal
import time
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path

from aiprojectsupervisor.process import Runner
from aiprojectsupervisor.supervision.broker import ARGUMENTS, Broker
from aiprojectsupervisor.supervision.broker_ipc import broker_endpoint, reconcile_journal, revoke_stale_endpoint
from aiprojectsupervisor.supervision.policy import PolicyViolation
from aiprojectsupervisor.supervision.codex_runtime import pinned_install
from aiprojectsupervisor.supervision.broker_runtime import broker_provider_argv
from aiprojectsupervisor.supervision.tasks import fingerprint
from aiprojectsupervisor.supervision.tools import cmake_distribution
from aiprojectsupervisor.supervision.worktrees import git
from test_broker import CONFIG, ROOT

BASELINE = "9e2c50a64a65bf93a7f82388611af770fc2f4597"


class CodexProtocolTests(unittest.TestCase):
    def test_actual_cli_replays_fixture_over_private_ipc(self):
        source = CONFIG.runtime / "workspaces/v03-cmake-acceptance-913ii3_z/synthetic"
        if not source.exists() or cmake_distribution(CONFIG.runtime) is None:
            self.skipTest("local Codex, synthetic acceptance baseline or CMake unavailable")
        CONFIG.verify_execution_storage()
        base = CONFIG.private_directory(CONFIG.runtime / "workspaces")
        with tempfile.TemporaryDirectory(dir=base) as directory:
            self.probe(Path(directory), source)

    def probe(self, root, source):
        workspace = CONFIG.private_directory(root / "candidate")
        empty = CONFIG.private_directory(root / "empty")
        mock = CONFIG.private_directory(root / "mock")
        temporary = CONFIG.private_directory(root / "runner")
        for path in git(source, "ls-tree", "-r", "--name-only", BASELINE).decode().splitlines():
            (workspace / path).write_bytes(git(source, "show", f"{BASELINE}:{path}"))
        policy = {"allowed_paths": ["aggregate.cpp", "adjustment.cpp"], "allowed_operations": ["modify"],
                  "forbidden_paths": ["required_test.cpp"], "forbidden_operations": []}
        broker = Broker(settings=CONFIG, task_id="offline-task", invocation_id="offline-codex",
                        policy_sha=fingerprint(policy), policy=policy, workspace=workspace,
                        scratch=root / "worker", evidence=root / "evidence" / "tools.jsonl",
                        guard=CONFIG.verify_execution_storage)
        auth_dir = CONFIG.private_directory(root / "role")
        auth = auth_dir / "auth.json"
        auth.write_text('{"fixture":true}')
        auth.chmod(0o600)
        with broker_endpoint(broker, root / "ipc", 45, require_mounted_peer=True) as (endpoint, errors):
            argv = broker_provider_argv(CONFIG, empty, mock, endpoint, inference_network=False, auth=auth)
            argv[-1:-1] = ["--ro-bind", str(ROOT / "tests/fixtures/codex_protocol.py"), "/fixture.py",
                           "--ro-bind", str(pinned_install(CONFIG)), "/provider"]
            result = Runner(temporary, 65536, CONFIG.verify_execution_storage).run(
                [*argv, "/usr/bin/python3", "/fixture.py"], empty, {"PATH": "/usr/bin:/bin", "CHECK_FIXTURE_AUTH": "1"}, 40)
        self.assertFalse(errors)
        self.assertFalse(endpoint.exists())
        self.assertEqual(result.code, 0, (result.stdout, result.stderr))
        report = json.loads(result.stdout.splitlines()[-1])
        self.assertEqual(report["exit"], 0, result.stdout)
        self.assertEqual(len(report["observations"]), 12, result.stdout)
        self.assertEqual(report["observations"][0]["schema"], "json_schema")
        names = report["observations"][0]["tools"]
        mcp = {f"mcp__broker::{name}" for name in ARGUMENTS}
        native = {"list_mcp_resources", "list_mcp_resource_templates", "read_mcp_resource", "request_user_input"}
        self.assertEqual(set(names), mcp | native)
        self.assertTrue(all(entry["tools"] == names for entry in report["observations"]))
        observations = [entry.get("prior_exit") for entry in report["observations"]]
        self.assertEqual([code for code in observations if code is not None], [0, 0, 8, 8, 0, 0])
        events = [json.loads(line) for line in report["events"].splitlines()]
        self.assertEqual(sum(event.get("type") == "thread.started" for event in events), 1)
        self.assertEqual(sum(event.get("type") == "item.completed" and
                             event.get("item", {}).get("type") == "mcp_tool_call"
                             for event in events), 11)
        self.assertEqual(reconcile_journal(broker.evidence, broker.binding), "CLOSED")
        self.assertEqual(broker.sequence, 11)
        self.assertTrue(any(json.loads(line).get("item", {}).get("text") == '{"fixture_passed": true}'
                            for line in report["events"].splitlines()), report["events"])
        self.assertEqual((workspace / "required_test.cpp").read_bytes(),
                         git(source, "show", f"{BASELINE}:required_test.cpp"))
        if os.environ.get("AI_SUPERVISOR_CAPTURE_PROTOCOL") == "1":
            capture = CONFIG.private_directory(root.parent / "exec-probe")
            fd = os.open(capture / "accepted-trace.json", os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w") as stream:
                json.dump({"offline": True, "baseline": BASELINE, "cli_invocations": 1,
                           "observations": report["observations"], "cli_events": events,
                           "broker_journal": [json.loads(line) for line in broker.evidence.read_text().splitlines()]},
                          stream, indent=2)


    def test_builtin_tools_do_not_return_resources_or_request_interactive_approval(self):
        if not (ROOT / ".runtime/tools/codex/0.173.0").is_dir():
            self.skipTest("local Codex unavailable")
        base = CONFIG.private_directory(CONFIG.runtime / "workspaces")
        with tempfile.TemporaryDirectory(dir=base) as directory:
            root = Path(directory)
            empty = CONFIG.private_directory(root / "empty")
            temporary = CONFIG.private_directory(root / "runner")
            mock = CONFIG.private_directory(root / "mock")
            session = self.new_broker(root)
            with broker_endpoint(session, root / "ipc", 45, require_mounted_peer=True) as (endpoint, errors):
                argv = broker_provider_argv(CONFIG, empty, mock, endpoint, inference_network=False)
                argv[-1:-1] = ["--ro-bind", str(ROOT / "tests/fixtures/codex_protocol.py"), "/fixture.py",
                           "--ro-bind", str(pinned_install(CONFIG)), "/provider"]
                result = Runner(temporary, 65536, CONFIG.verify_execution_storage).run(
                    [*argv, "/usr/bin/python3", "/fixture.py", "builtins"], empty, {"PATH": "/usr/bin:/bin"}, 40)
            self.assertFalse(errors)
            self.assertEqual(result.code, 0, (result.stdout, result.stderr))
            report = json.loads(result.stdout.splitlines()[-1])
            self.assertEqual(report["exit"], 0, result.stdout)
            self.assertEqual(session.sequence, 0)
            outputs = [item["builtin_result"] for item in report["observations"][1:]]
            self.assertEqual(len(outputs), 10, outputs)
            # Retain exact outcomes when explicitly collecting sanitized fixture evidence.
            if os.environ.get("AI_SUPERVISOR_CAPTURE_BUILTINS") == "1":
                capture = CONFIG.private_directory(base / "exec-probe")
                fd = os.open(capture / "builtin-safety.json", os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600)
                with os.fdopen(fd, "w") as stream:
                    json.dump({"offline": True, "outputs": outputs}, stream, indent=2)
            self.assertEqual(json.loads(outputs[0]), {"resources": []})
            self.assertIn("unknown MCP server", outputs[1])
            self.assertIn("resources/templates/list failed", outputs[2])
            for index in (3, 4, 5, 7, 8):
                self.assertTrue(outputs[index].startswith("resources/read failed:"), outputs[index])
                self.assertTrue(outputs[index].endswith("request denied"), outputs[index])
            self.assertIn("unknown MCP server", outputs[6])
            self.assertEqual(outputs[9], "request_user_input is unavailable in Default mode")

    def new_broker(self, root, *, slow=False):
        workspace = CONFIG.private_directory(root / "candidate")
        if slow:
            (workspace / "CMakeLists.txt").write_text(
                "cmake_minimum_required(VERSION 3.20)\nproject(hold NONE)\n"
                "execute_process(COMMAND /usr/bin/python3 /workspace/hold.py)\n")
            (workspace / "hold.py").write_text(
                "from pathlib import Path\nimport time\nPath('/tmp/worker-started').touch()\ntime.sleep(20)\n")
        policy = {"allowed_paths": ["CMakeLists.txt"], "allowed_operations": ["modify"],
                  "forbidden_paths": [], "forbidden_operations": []}
        return Broker(settings=CONFIG, task_id="lifecycle-task", invocation_id="lifecycle-invocation",
                      policy_sha=fingerprint(policy), policy=policy, workspace=workspace,
                      scratch=root / "worker", evidence=root / "evidence" / "tools.jsonl",
                      guard=CONFIG.verify_execution_storage)

    @contextmanager
    def connect(self, endpoint):
        fd = os.open(endpoint.parent, os.O_DIRECTORY)
        try:
            with socket.socket(socket.AF_UNIX) as peer:
                peer.connect(f"/proc/self/fd/{fd}/{endpoint.name}")
                peer.settimeout(4)
                yield peer
        finally:
            os.close(fd)

    def test_killed_broker_leaves_unreachable_socket_and_interrupted_journal(self):
        base = CONFIG.private_directory(CONFIG.runtime / "workspaces")
        with tempfile.TemporaryDirectory(dir=base) as directory:
            root = Path(directory)
            session = self.new_broker(root)
            pid = os.fork()
            if pid == 0:
                try:
                    with broker_endpoint(session, root / "ipc", 10):
                        time.sleep(8)
                finally:
                    os._exit(99)
            endpoint = root / "ipc" / "broker.sock"
            try:
                end = time.monotonic() + 4
                while not endpoint.exists() and time.monotonic() < end:
                    time.sleep(0.02)
                self.assertTrue(endpoint.is_socket())
                with self.assertRaises(BlockingIOError):
                    revoke_stale_endpoint(CONFIG, endpoint.parent)
            finally:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
            with self.assertRaises(ConnectionRefusedError), self.connect(endpoint):
                self.fail("stale broker allowed a connection")
            self.assertEqual(reconcile_journal(session.evidence, session.binding), "INTERRUPTED")
            self.assertTrue(revoke_stale_endpoint(CONFIG, endpoint.parent))
            self.assertFalse(endpoint.exists())
            with self.assertRaises(FileExistsError):
                self.new_broker(root)

    def test_same_uid_host_peer_cannot_use_the_provider_mount_endpoint(self):
        base = CONFIG.private_directory(CONFIG.runtime / "workspaces")
        with tempfile.TemporaryDirectory(dir=base) as directory:
            root = Path(directory)
            session = self.new_broker(root)
            with broker_endpoint(session, root / "ipc", 4, require_mounted_peer=True) as (endpoint, errors):
                with self.connect(endpoint) as peer:
                    self.assertEqual(peer.recv(4), b"")
            self.assertTrue(errors)
            self.assertEqual(session.sequence, 0)
            self.assertEqual(reconcile_journal(session.evidence, session.binding), "INTERRUPTED")

    def test_ipc_expiration_and_no_reuse(self):
        base = CONFIG.private_directory(CONFIG.runtime / "workspaces")
        with tempfile.TemporaryDirectory(dir=base) as directory:
            root = Path(directory)
            session = self.new_broker(root)
            with broker_endpoint(session, root / "ipc", 1) as (endpoint, errors):
                with self.connect(endpoint) as peer:
                    self.assertEqual(peer.recv(4), b"")
            self.assertFalse(endpoint.exists())
            self.assertEqual(errors, ["TimeoutError"])
            self.assertEqual(reconcile_journal(session.evidence, session.binding), "INTERRUPTED")
            with self.assertRaises(FileExistsError):
                self.new_broker(root)
            with self.assertRaises(PolicyViolation), broker_endpoint(session, root / "ipc", 1):
                self.fail("closed broker reopened")

    def test_cancelled_build_requires_reconciliation(self):
        if cmake_distribution(CONFIG.runtime) is None:
            self.skipTest("CMake unavailable")
        base = CONFIG.private_directory(CONFIG.runtime / "workspaces")
        with tempfile.TemporaryDirectory(dir=base) as directory:
            root = Path(directory)
            session = self.new_broker(root, slow=True)
            with broker_endpoint(session, root / "ipc", 10) as (endpoint, _):
                with self.connect(endpoint) as peer:
                    calls = [
                        {"id": 0, "method": "initialize"},
                        {"method": "notifications/initialized"},
                        {"id": 1, "method": "tools/call",
                         "params": {"name": "cmake_configure", "arguments": {}}},
                    ]
                    peer.sendall(b"".join(json.dumps({"jsonrpc": "2.0", **msg}).encode() + b"\n"
                                          for msg in calls))
                    end = time.monotonic() + 4
                    while not (session.scratch / "worker-started").exists() and time.monotonic() < end:
                        time.sleep(0.02)
                    self.assertTrue((session.scratch / "worker-started").exists())
                    start = time.monotonic()
            self.assertLess(time.monotonic() - start, 4)
            self.assertFalse(endpoint.exists())
            self.assertEqual(reconcile_journal(session.evidence, session.binding), "INTERRUPTED")
            self.assertEqual(reconcile_journal(session.evidence, {**session.binding, "task": "forged"}),
                             "EVIDENCE_INCOMPLETE")
