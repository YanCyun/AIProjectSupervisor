from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
import hashlib
import tempfile
import os
import signal
import select
import time
import shutil
import subprocess
import ssl
import threading
import http.server
import socket
import sys
from contextlib import ExitStack, contextmanager

from aiprojectsupervisor.settings import Settings
from aiprojectsupervisor.supervision import runtime_ca
from aiprojectsupervisor.supervision.broker_task import PIPELINE
from aiprojectsupervisor.supervision.engine import Supervisor
from aiprojectsupervisor.supervision.tasks import State
from aiprojectsupervisor.supervision.worktrees import git
from test_broker import CONFIG, ROOT
from fixture_authorization import FixtureAuthorization

BASELINE = "9e2c50a64a65bf93a7f82388611af770fc2f4597"


def synthetic_transport(wrapped, command, env):
    return ([*wrapped[:-1], "--ro-bind", str(ROOT / "tests/fixtures/codex_protocol.py"), "/fixture.py", "--"],
            ["/usr/bin/python3", "/fixture.py", "task", *command], env)


@contextmanager
def controlled_fixture(root, fault=None, *, mount_ca=True):
    sys.path.insert(0, str(ROOT / "tests/fixtures"))
    try:
        from codex_protocol import CALLS, Responses
    finally:
        sys.path.pop(0)
    cert, key = root / "test-server.pem", root / "test-key.pem"
    ca, ca_key = root / "test-ca.pem", root / "test-ca-key.pem"
    csr, extensions = root / "test.csr", root / "test.ext"
    extensions.write_text("basicConstraints=critical,CA:FALSE\n"
                          "extendedKeyUsage=serverAuth\nsubjectAltName=DNS:fixture.invalid\n")
    for args in (
        ["req", "-x509", "-nodes", "-newkey", "rsa:2048", "-days", "1",
         "-subj", "/CN=fixture-only-ca", "-keyout", str(ca_key), "-out", str(ca)],
        ["req", "-new", "-nodes", "-newkey", "rsa:2048", "-subj", "/CN=fixture.invalid",
         "-keyout", str(key), "-out", str(csr)],
        ["x509", "-req", "-days", "1", "-in", str(csr), "-CA", str(ca), "-CAkey", str(ca_key),
         "-set_serial", "1", "-extfile", str(extensions), "-out", str(cert)],
    ):
        subprocess.run(["/usr/bin/openssl", *args], env={"PATH": "/usr/bin:/bin"}, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, check=True, timeout=10)
    class PersistentResponses(Responses):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            if fault == "websocket_fallback":
                self.server.upgrades.append((self.path, self.headers.get("Upgrade", "").lower()))
                self.send_error(426, "synthetic websocket unavailable")
            else:
                self.send_error(405)

        def respond(self):
            index = len(self.server.observations)
            failure = {0: "http_failure", 7: "sse_disconnect"}.get(index) if fault == "recover" else fault
            if fault == "websocket_fallback":
                failure = None
            if failure and failure not in self.server.faults:
                self.rfile.read(int(self.headers["content-length"]))
                self.server.faults.append(failure)
                if failure == "timeout":
                    self.server.release.wait(15)
                    return
                self.close_connection = True
                self.send_response(503 if failure == "http_failure" else 200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", "0" if failure == "http_failure" else "128")
                self.end_headers()
                if failure == "sse_disconnect":
                    self.wfile.write(b'data: {"type":"fixture-incomplete')
                    self.wfile.flush()
                return
            if getattr(self.server, "response_barrier", None):
                arrived, release = self.server.response_barrier
                arrived.set()
                if not release.wait(10):
                    return
            return super().respond()

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), PersistentResponses) as server:
        server.observations = []
        server.faults = []
        server.upgrades = []
        server.release = threading.Event()
        server.builtins = False
        server.calls = CALLS
        server.final = {"implementation_summary": "Fixture updated two files through the broker",
                        "changed_files": ["aggregate.cpp", "adjustment.cpp"], "tests_executed": ["CTest"],
                        "test_results": ["passed"], "known_limitations": [], "unresolved_issues": [],
                        "candidate_commit": None, "completion_claim": True, "edits": []}
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        worker = threading.Thread(target=server.serve_forever)
        worker.start()

        def destination(host, port):
            if (host, port) != ("fixture.invalid", 443):
                raise ValueError("unauthorized test destination")
            return "127.0.0.1", server.server_port

        def transport(wrapped, command, env):
            retries = 2 if fault else 0
            config = ('{name="fixture",base_url="https://fixture.invalid/v1",env_key="FIXTURE_AUTH",'
                      f'wire_api="responses",request_max_retries={retries},stream_max_retries={retries}' + '}')
            features = []
            if fault == "websocket_fallback":
                config = config[:-1] + ",supports_websockets=true}"
                features = ["--enable", "responses_websockets_v2"]
            argv = [*command[:-1], "-c", 'model_provider="fixture"', "-c", 'model="gpt-5.4"',
                    "-c", f"model_providers.fixture={config}", *features, "-"]
            if mount_ca:
                with patch.object(runtime_ca, "CA_SOURCE", ca), \
                        patch.object(runtime_ca, "CA_SHA256", hashlib.sha256(ca.read_bytes()).hexdigest()):
                    wrapped, env = runtime_ca.mount_runtime_ca(wrapped, env)
            return wrapped, argv, {**env, "FIXTURE_AUTH": "synthetic-fixture"}
        try:
            yield destination, transport, server
        finally:
            server.release.set()
            server.shutdown()
            worker.join()


@contextmanager
def observe_inherited_descriptors(root, cli_starts=None):
    from aiprojectsupervisor.process import Runner

    with ExitStack() as stack:
        files = [stack.enter_context((root / name).open("xb")) for name in
                 ("private-fixture", "credential-fixture", "other-task-fixture", "database-fixture")]
        sockets = [stack.enter_context(socket.socket(family)) for family in
                   (socket.AF_UNIX, socket.AF_INET, socket.AF_UNIX)]
        for fd in [*files, *sockets]:
            os.set_inheritable(fd.fileno(), True)
        forbidden = [os.readlink(f"/proc/self/fd/{fd.fileno()}") for fd in [*files, *sockets]]
        original = Runner.run
        observed = set()
        probe = root / "fd-probe.py"
        probe.write_text("""
import os, sys
from pathlib import Path

for name in os.listdir('/proc/self/fd'):
    try:
        target = os.readlink('/proc/self/fd/' + name)
    except FileNotFoundError:
        continue
    if target in FORBIDDEN or int(name) > 2:
        raise SystemExit('unexpected inherited descriptor')
Path('/tmp/fd-probe-' + sys.argv[1]).touch()
os.execv(sys.argv[2], sys.argv[2:])
""".replace("FORBIDDEN", repr(forbidden)))

        def run(runner, argv, cwd, env, timeout, stdin=b""):
            provider = "/egress-relay.py" in argv
            if provider or "/cmake/bin/cmake" in argv or "/cmake/bin/ctest" in argv:
                boundary = argv.index("--")
                mounts = [*argv[:boundary], "--ro-bind", str(probe), "/fd-probe.py", "--"]
                command = argv[boundary + 1:]
                if provider:
                    if cli_starts is not None:
                        cli_starts.append(timeout)
                    index = command.index("/egress-relay.py") + 1
                    for offset, arg in enumerate(command):
                        if 'args=["/broker-bridge.py"]' in arg:
                            command[offset] = arg.replace(
                                'args=["/broker-bridge.py"]',
                                'args=["/fd-probe.py","mcp_relay","/usr/bin/python3","/broker-bridge.py"]',
                            )
                    command[index:index] = ["/usr/bin/python3", "/fd-probe.py", "provider"]
                    name = "egress_relay"
                else:
                    name = "independent_build" if cwd.name == "developer" else "worker"
                argv = [*mounts, "/usr/bin/python3", "/fd-probe.py", name, *command]
            return original(runner, argv, cwd, env, timeout, stdin)

        with patch.object(Runner, "run", run):
            yield observed
        observed.update(path.name.removeprefix("fd-probe-") for path in root.rglob("fd-probe-*"))


class BrokerTaskTests(TestCase):
    def test_synthetic_entrypoint_creates_valid_candidate_and_accepts(self):
        self.exercise(restart=False)

    def test_controlled_egress_via_actual_codex_task(self):
        self.exercise(restart=False, egress=True)

    def test_killed_supervisor_restarts_without_replay(self):
        self.exercise(restart=True)

    def test_import_crash_before_writes(self):
        self.exercise(restart=False, import_cut=0)

    def test_import_crash_after_first_write(self):
        self.exercise(restart=False, import_cut=1)

    def test_import_crash_after_last_write(self):
        self.exercise(restart=False, import_cut=2)

    def test_worker_build_crash_with_active_egress(self):
        self.exercise(restart=False, build_cut="worker")

    def test_independent_build_crash_after_egress_closed(self):
        self.exercise(restart=False, build_cut="independent")

    def test_actual_codex_crash_revokes_egress_and_preserves_usage(self):
        self.exercise(restart=False, provider_crash=True)

    def test_transport_recovers_inside_one_cli_invocation(self):
        self.exercise(restart=False, egress=True, fault="recover")

    def test_actual_cli_websocket_rejection_falls_back_to_https(self):
        self.exercise(restart=False, egress=True, fault="websocket_fallback")

    def test_transport_timeout_does_not_restart_cli(self):
        self.exercise(restart=False, egress=True, fault="timeout")

    def exercise(self, *, restart, egress=False, import_cut=None, build_cut=None, provider_crash=False, fault=None):
        CONFIG.verify_execution_storage()
        source = CONFIG.runtime / "workspaces/v03-cmake-acceptance-913ii3_z/synthetic"
        if not source.exists():
            self.skipTest("synthetic acceptance baseline unavailable")
        with tempfile.TemporaryDirectory(dir=CONFIG.private_directory(CONFIG.runtime / "workspaces")) as directory:
            runtime = Path(directory)
            settings = Settings(ROOT, CONFIG.volume, CONFIG.uuid, runtime, CONFIG.timeout,
                                CONFIG.output_limit, CONFIG.executables)
            workspaces = settings.private_directory(runtime / "workspaces")
            # Scope all Task runtime and evidence to the fixture. The approved
            # read-only CMake distribution is shared with the host runtime.
            tools = CONFIG.runtime / "tools/cmake/cmake-4.5.1-linux-x86_64"
            if not tools.exists():
                self.skipTest("verified CMake unavailable")
            local_tools = settings.private_directory(runtime / "tools")
            cmake = settings.private_directory(local_tools / "cmake")
            shutil.copytree(tools, cmake / tools.name, copy_function=os.link)
            repo = workspaces / "fixture"
            repo.mkdir()
            git(repo, "init", "--template=", "-q")
            git(repo, "fetch", "--no-tags", str(source), BASELINE)
            git(repo, "checkout", "--detach", BASELINE)
            authorization = FixtureAuthorization(self, settings)
            supervisor = Supervisor(settings, synthetic_broker=synthetic_transport)
            spec = {"project_id": "brokered-fixture", "title": "Synthetic C++ brokered acceptance",
                    "repository": str(repo), "baseline": BASELINE,
                    "requirements": ["Return 42 with adjustment 2"], "acceptance_criteria": ["CTest passes"],
                    "allowed_paths": ["adjustment.cpp", "aggregate.cpp"], "forbidden_paths": ["required_test.cpp", "CMakeLists.txt"],
                    "allowed_operations": ["modify"], "developer": "codex", "reviewer": "mock",
                    "developer_mode": "BROKERED_AGENT", "budget": {"fix_rounds": 0, "developer": 1, "reviewer": 1, "provider_timeout": 8 if fault == "timeout" else 150},
                    "tests": [PIPELINE], "fixtures": {"reviewer": [{"verdict": "APPROVE",
                                                                    "findings": []}]}}
            task = supervisor.create(spec)
            authorization.grant(task, "provider")
            if provider_crash:
                self.interrupt_provider(settings, task)
                return
            if build_cut is not None:
                self.interrupt_build(settings, task, build_cut)
                return
            if import_cut is not None:
                self.interrupt_import(settings, task, import_cut)
                return
            if restart:
                self.interrupt(settings, supervisor, task, runtime)
                return
            if egress:
                cli_starts = []
                with controlled_fixture(runtime, fault) as (destination, transport, server), \
                        observe_inherited_descriptors(runtime, cli_starts) as descriptors:
                    supervisor = Supervisor(settings, synthetic_broker=transport, synthetic_egress=destination)
                    task = supervisor.run(task["id"])
                    observed = len(server.observations)
                    faults = list(server.faults)
                    upgrades = list(server.upgrades)
                if fault == "websocket_fallback":
                    self.assertTrue(upgrades)
                    self.assertTrue(all(path == "/v1/responses" and protocol == "websocket"
                                        for path, protocol in upgrades), upgrades)
                    self.assertEqual(cli_starts, [150])
                    self.assertEqual(observed, 12)
                if fault == "timeout":
                    self.assertEqual(faults, ["timeout"])
                    self.assertEqual(cli_starts, [8])
                    self.assertEqual(task["state"], State.BLOCKED)
                    self.assertEqual(task["invocations"], {"developer": 1, "reviewer": 0})
                    captures = [event["data"] for event in supervisor.store.history(task["id"])
                                if event["kind"] == "raw_response"]
                    self.assertEqual([capture["capture_status"] for capture in captures], ["timed_out"])
                    self.assertFalse(any(runtime.glob("tasks/*/developer-invocation-1/egress/egress.sock")))
                    self.assertFalse(any(runtime.glob("tasks/*/developer-invocation-1/ipc/broker.sock")))
                    return
                if fault == "recover" and task["state"] != State.ACCEPTED:
                    import json
                    from base64 import b64decode

                    directory = runtime / "tasks" / task["id"] / "response-evidence"
                    diagnostics = []
                    for item in directory.glob("*.json"):
                        raw = json.loads(item.read_bytes())
                        output = [json.loads(line) for line in b64decode(raw["stdout"]).splitlines() if line]
                        diagnostics.extend(event for event in output if event["type"] in {"error", "turn.failed"})
                    self.fail((task.get("stop_reason"), observed, faults, diagnostics))
                self.assertEqual(descriptors, {"provider", "mcp_relay", "egress_relay", "worker", "independent_build"})
                self.assertEqual(observed, 12, task.get("stop_reason"))
                result = next(e["data"] for e in supervisor.store.history(task["id"]) if e["kind"] == "egress")
                tunneled = [c["host"] for c in result["connections"] if c["status"] == "tunneled"]
                self.assertTrue(tunneled)
                self.assertEqual(set(tunneled), {"fixture.invalid"})
                self.assertEqual(result["usage"]["state"], "CLOSED")
                self.assertGreater(result["usage"]["established"], 0)
                self.assertEqual(result["usage"]["unknown"], 0)
                self.assertFalse(any(runtime.glob("tasks/*/developer-invocation-1/egress/egress.sock")))
            else:
                task = supervisor.run(task["id"])
            history = supervisor.store.history(task["id"])
            self.assertEqual(task["state"], State.ACCEPTED, [(e["kind"], e["data"])
                                                             for e in history if e["kind"] not in {"raw_response"}][-9:])
            self.assertTrue(task["decision"]["synthetic"])
            self.assertEqual(task["decision"]["verdict"], "ACCEPT")
            self.assertEqual(task["invocations"], {"developer": 1, "reviewer": 1})
            self.assertEqual(git(repo, "status", "--porcelain"), b"")
            self.assertEqual(git(repo, "rev-parse", "HEAD").decode().strip(), BASELINE)
            pipeline = next(e["data"] for e in history if e["kind"] == "independent_pipeline")
            self.assertEqual([x["exit_code"] for x in pipeline["steps"]], [0, 0, 0])
            evidence = next(e["data"] for e in history if e["kind"] == "verified_import")
            self.assertEqual((evidence["tool_calls"], evidence["worker_runs"]), (11, 5))
            from aiprojectsupervisor.supervision.codex_runtime import EXECUTABLE_SHA256, PACKAGE_SHA256, VERSION

            raw = next(e["data"] for e in history if e["kind"] == "raw_response"
                       and e["data"]["role"] == "developer")
            self.assertEqual(raw["cli_version"], VERSION)
            self.assertEqual(raw["runtime"], {"executable_sha256": EXECUTABLE_SHA256,
                                              "package_sha256": PACKAGE_SHA256})
            requested_capture = os.environ.get("AI_SUPERVISOR_OFFLINE_CAPTURE_DIR")
            capture = CONFIG.private_directory(Path(requested_capture)) if requested_capture else None
            if capture and fault == "websocket_fallback":
                from aiprojectsupervisor.supervision.tasks import canonical

                with (capture / "synthetic-websocket-fallback.json").open("xb") as stream:
                    os.fchmod(stream.fileno(), 0o600)
                    stream.write(canonical({"cli_version": raw["cli_version"], "runtime": raw["runtime"],
                                            "cli_starts": len(cli_starts), "upgrade_attempts": len(upgrades),
                                            "https_requests": observed, "verdict": task["decision"]["verdict"]}))
            if fault == "recover":
                from aiprojectsupervisor.supervision.final_gate import RETRY_POLICY
                from aiprojectsupervisor.supervision.responses import codex_reconnect_notice, events
                from aiprojectsupervisor.supervision.tasks import canonical

                evidence_path = runtime / "tasks" / task["id"] / "response-evidence" / raw["file"]
                from base64 import b64decode
                import json
                notices = sum(event["type"] == "error" and codex_reconnect_notice(event)
                              for event in events(b64decode(json.loads(evidence_path.read_bytes())["stdout"])))
                self.assertEqual(notices, 1)
                self.assertEqual(faults, ["http_failure", "sse_disconnect"])
                self.assertEqual(cli_starts, [150])
                self.assertEqual(result["policy"]["seconds"], cli_starts[0])
                self.assertEqual(result["usage"]["remaining_connections"] + result["usage"]["reserved"], 32)
                self.assertEqual(result["usage"]["remaining_attempts"] + result["usage"]["attempts"], 256)
                self.assertEqual(sum(event["kind"] == "invocation" and event["data"]["role"] == "developer"
                                     for event in history), 1)
                if capture or os.environ.get("AI_SUPERVISOR_CAPTURE_RETRY") == "1":
                    output = capture or CONFIG.private_directory(CONFIG.runtime / "workspaces" / "vertical-slice")
                    with (output / "synthetic-transport-retry-acceptance.json").open("xb") as stream:
                        os.fchmod(stream.fileno(), 0o600)
                        stream.write(canonical({
                            "retry_policy": RETRY_POLICY, "baseline": BASELINE,
                            "runtime": raw["runtime"], "cli_version": raw["cli_version"],
                            "cli_starts": len(cli_starts), "developer_invocations": task["invocations"]["developer"],
                            "http_failure": faults.count("http_failure"),
                            "sse_disconnect": faults.count("sse_disconnect"), "sse_requests": observed,
                            "reconnect_notices": notices,
                            "tool_calls": evidence["tool_calls"], "egress": result["usage"],
                        }))
            if egress and fault is None and (capture or os.environ.get("AI_SUPERVISOR_CAPTURE_RETRY") == "1"):
                from aiprojectsupervisor.supervision.tasks import canonical

                output = capture or CONFIG.private_directory(CONFIG.runtime / "workspaces" / "vertical-slice")
                with (output / "synthetic-revised-policy-acceptance.json").open("xb") as stream:
                    os.fchmod(stream.fileno(), 0o600)
                    stream.write(canonical({
                        "synthetic": True, "baseline": BASELINE, "candidate": task["candidate"],
                        "decision": task["decision"], "pipeline": pipeline, "import": evidence,
                        "runtime": raw["runtime"], "cli_version": raw["cli_version"],
                        "policy_sha": raw["policy_sha"], "egress": result, "sse_requests": observed,
                        "synthetic_fd_boundaries": sorted(set(descriptors)),
                    }))
            if os.environ.get("AI_SUPERVISOR_CAPTURE_VERTICAL") == "1":
                from aiprojectsupervisor.supervision.tasks import canonical
                capture = CONFIG.private_directory(CONFIG.runtime / "workspaces" / "vertical-slice")
                name = "synthetic-egress-acceptance.json" if egress else "synthetic-acceptance.json"
                with (capture / name).open("xb") as stream:
                    os.fchmod(stream.fileno(), 0o600)
                    stream.write(canonical({"candidate": task["candidate"], "decision": task["decision"],
                                            "pipeline": pipeline, "import": evidence, "history": history}))



    def interrupt(self, settings, supervisor, task, runtime):
        task_id = task["id"]
        root = runtime / "tasks" / task_id / "developer-invocation-1"
        journal = root / "journal/tools.jsonl"
        pid = os.fork()
        if pid == 0:
            try:
                supervisor.run(task_id)
            finally:
                os._exit(99)
        try:
            end = time.monotonic() + 30
            while time.monotonic() < end:
                if journal.exists() and b'"phase":"started"' in journal.read_bytes():
                    break
                time.sleep(0.03)
            self.assertTrue(journal.exists() and b'"phase":"started"' in journal.read_bytes())
        finally:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        restored = Supervisor(settings, synthetic_broker=synthetic_transport)
        task = restored.run(task_id, resume=True)
        self.assertEqual(task["state"], State.INTERRUPTED)
        self.assertEqual(task["invocations"], {"developer": 1, "reviewer": 0})
        self.assertIsNone(task["candidate"])
        self.assertFalse((root / "ipc/broker.sock").exists())
        recovery = next(e["data"] for e in restored.store.history(task_id) if e["kind"] == "broker_recovery")
        self.assertEqual(recovery["journal_state"], "INTERRUPTED")
        self.assertGreaterEqual(recovery["tool_calls"], 1)
        self.assertTrue(recovery["endpoint_revoked"])
        self.assertEqual(restored.run(task_id, resume=True)["state"], State.INTERRUPTED)

    def interrupt_import(self, settings, task, cut):
        from aiprojectsupervisor.supervision import engine

        task_id = task["id"]
        task_root = settings.runtime / "tasks" / task_id
        worktree = task_root / "developer"
        read_fd, write_fd = os.pipe()
        pid = os.fork()
        if pid == 0:
            os.close(read_fd)
            original_write = Path.write_bytes
            changes = 0

            def stop_here():
                os.write(write_fd, b"ready")
                signal.pause()

            def observed_write(path, data):
                nonlocal changes
                result = original_write(path, data)
                if path.parent == worktree:
                    changes += 1
                    if changes == cut:
                        stop_here()
                return result

            def observed_import(path, edits, spec, verify_mount):
                self.assertEqual(len(edits), 2)
                if cut == 0:
                    stop_here()
                with patch.object(Path, "write_bytes", observed_write):
                    return original_import(path, edits, spec, verify_mount)

            original_import = engine.edits_apply
            try:
                with controlled_fixture(settings.runtime) as (destination, transport, _):
                    supervisor = Supervisor(settings, synthetic_broker=transport, synthetic_egress=destination)
                    with patch.object(engine, "edits_apply", observed_import):
                        supervisor.run(task_id)
            finally:
                os._exit(99)
        os.close(write_fd)
        try:
            self.assertTrue(select.select([read_fd], [], [], 90)[0], "import barrier was not reached")
            self.assertEqual(os.read(read_fd, 5), b"ready")
        finally:
            os.close(read_fd)
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        restored = Supervisor(settings, synthetic_broker=synthetic_transport)
        invocation_root = task_root / "developer-invocation-1"
        self.assertEqual(git(worktree, "rev-parse", "HEAD").decode().strip(), BASELINE)
        changed = git(worktree, "diff", "--name-only", BASELINE).decode().splitlines()
        self.assertEqual(changed, ["adjustment.cpp", "aggregate.cpp"][:cut])
        before = git(worktree, "diff", BASELINE)
        resumed = restored.run(task_id, resume=True)
        self.assertEqual(resumed["state"], State.INTERRUPTED)
        self.assertEqual(resumed["invocations"], {"developer": 1, "reviewer": 0})
        self.assertIsNone(resumed["candidate"])
        self.assertEqual(git(worktree, "diff", BASELINE), before)
        self.assertFalse((invocation_root / "ipc/broker.sock").exists())
        self.assertFalse((invocation_root / "egress/egress.sock").exists())
        history = restored.store.history(task_id)
        self.assertFalse(any(event["kind"] in {"candidate", "acceptance", "independent_pipeline"} for event in history))
        verified = next(event["data"] for event in history if event["kind"] == "verified_import")
        recovery = next(event["data"] for event in history if event["kind"] == "broker_recovery")
        self.assertEqual(recovery["sha256"], verified["journal_sha"])
        self.assertEqual(recovery["tool_calls"], verified["tool_calls"])

    def interrupt_build(self, settings, task, stage):
        from aiprojectsupervisor.supervision import broker, broker_task
        from aiprojectsupervisor.supervision.tools import run_action

        task_id = task["id"]
        task_root = settings.runtime / "tasks" / task_id
        root = task_root / "developer-invocation-1"
        target = broker if stage == "worker" else broker_task

        def pause_compiler(action, workspace, scratch, runner, runtime):
            if "-S" in action["argv"]:
                launcher = scratch / "fixture-launcher"
                launcher.write_text('#!/bin/sh\nprintf "%s\\n" "$$" > /tmp/active-build\nexec /usr/bin/sleep 120\n')
                launcher.chmod(0o700)
                action = {**action, "argv": [*action["argv"], "-DCMAKE_CXX_COMPILER_LAUNCHER=/tmp/fixture-launcher"]}
            return run_action(action, workspace, scratch, runner, runtime)

        pid = os.fork()
        if pid == 0:
            try:
                with controlled_fixture(settings.runtime) as (destination, transport, _):
                    supervisor = Supervisor(settings, synthetic_broker=transport, synthetic_egress=destination)
                    with patch.object(target, "run_action", pause_compiler):
                        supervisor.run(task_id)
            finally:
                os._exit(99)
        observed = []
        try:
            end = time.monotonic() + 90
            while time.monotonic() < end:
                marker = next(task_root.rglob("active-build"), None)
                if marker is not None and marker.read_text().strip().isdigit():
                    inner_pid = marker.read_text().strip()
                    tree = [pid]
                    for parent in tree:
                        for children in Path(f"/proc/{parent}/task").glob("*/children"):
                            try:
                                tree.extend(int(child) for child in children.read_text().split())
                            except (FileNotFoundError, ProcessLookupError):
                                pass
                    commands = {}
                    for child in tree[1:]:
                        proc = Path(f"/proc/{child}")
                        try:
                            argv = (proc / "cmdline").read_bytes().split(b"\0")
                            status = (proc / "status").read_text().splitlines()
                        except (FileNotFoundError, ProcessLookupError):
                            continue
                        namespace = next(line.split()[-1] for line in status if line.startswith("NSpid:"))
                        commands[child] = (argv, namespace)
                    build = {child for child, (argv, _) in commands.items()
                             if argv[0].endswith(b"/cmake") and b"--build" in argv}
                    launcher = {child for child, (argv, ns) in commands.items()
                                if ns == inner_pid and argv[0] == b"/usr/bin/sleep"}
                    if build and launcher:
                        observed = [os.pidfd_open(child) for child in build | launcher]
                        break
                time.sleep(0.03)
            self.assertTrue(observed, "CMake and its active compiler launcher were not observed")
            self.assertEqual((root / "egress/egress.sock").exists(), stage == "worker")
        finally:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
            for child in observed:
                try:
                    self.assertTrue(select.select([child], [], [], 5)[0], "active build child survived Supervisor")
                finally:
                    os.close(child)
        restored = Supervisor(settings, synthetic_broker=synthetic_transport)
        resumed = restored.run(task_id, resume=True)
        self.assertEqual(resumed["state"], State.INTERRUPTED)
        self.assertEqual(resumed["invocations"], {"developer": 1, "reviewer": 0})
        self.assertIsNone(resumed["candidate"])
        self.assertFalse((root / "ipc/broker.sock").exists())
        self.assertFalse((root / "egress/egress.sock").exists())
        history = restored.store.history(task_id)
        self.assertFalse(any(event["kind"] in {"candidate", "acceptance", "independent_pipeline"} for event in history))
        evidence = next(event["data"] for event in history if event["kind"] == "broker_recovery")
        self.assertGreater(evidence["tool_calls"], 0)
        self.assertEqual(evidence["journal_state"], "INTERRUPTED" if stage == "worker" else "CLOSED")
        usage = evidence["egress_usage"]
        self.assertEqual(usage["state"], "INTERRUPTED" if stage == "worker" else "CLOSED")
        self.assertGreater(usage["reserved"], 0)
        self.assertGreater(usage["established"], 0)
        self.assertEqual(usage["reserved"] + usage["remaining_connections"], 32)
        self.assertEqual(usage["attempts"] + usage["remaining_attempts"], 256)
        if stage == "worker":
            self.assertTrue(evidence["endpoint_revoked"])
            self.assertTrue(evidence["egress_revoked"])
        self.assertEqual(restored.run(task_id, resume=True)["state"], State.INTERRUPTED)

    def interrupt_provider(self, settings, task):
        from aiprojectsupervisor.supervision.codex_runtime import SANDBOX_EXECUTABLE

        task_id = task["id"]
        root = settings.runtime / "tasks" / task_id / "developer-invocation-1"
        with controlled_fixture(settings.runtime) as (destination, transport, server):
            arrived, release = threading.Event(), threading.Event()
            server.response_barrier = (arrived, release)
            result = []

            def run():
                try:
                    supervisor = Supervisor(settings, synthetic_broker=transport, synthetic_egress=destination)
                    result.append(supervisor.run(task_id))
                except BaseException as exc:
                    result.append(exc)

            thread = threading.Thread(target=run)
            thread.start()
            try:
                self.assertTrue(arrived.wait(15), "actual CLI did not reach the TLS/SSE fixture")
                identity = (root / "tmp").stat()
                targets = []
                for proc in Path("/proc").glob("[0-9]*"):
                    try:
                        executable = (proc / "cmdline").read_bytes().split(b"\0", 1)[0].decode()
                        if executable != SANDBOX_EXECUTABLE:
                            continue
                        private = (proc / "root/tmp").stat()
                        if (identity.st_dev, identity.st_ino) == (private.st_dev, private.st_ino):
                            targets.append(int(proc.name))
                    except (OSError, UnicodeError):
                        continue
                self.assertEqual(len(targets), 1)
                fd = os.pidfd_open(targets[0])
                try:
                    signal.pidfd_send_signal(fd, signal.SIGKILL)
                    self.assertTrue(select.select([fd], [], [], 5)[0])
                finally:
                    os.close(fd)
            finally:
                release.set()
                thread.join(35)
            self.assertFalse(thread.is_alive())
            self.assertEqual(len(result), 1)
            if isinstance(result[0], BaseException):
                raise result[0]
            self.assertNotEqual(result[0]["state"], State.ACCEPTED)
            self.assertEqual(result[0]["invocations"], {"developer": 1, "reviewer": 0})
            self.assertIsNone(result[0]["candidate"])
        supervisor = Supervisor(settings, synthetic_broker=synthetic_transport)
        evidence = supervisor.store.history(task_id)
        self.assertFalse(any(event["kind"] in {"candidate", "acceptance", "independent_pipeline"} for event in evidence))
        usage = next(event["data"]["usage"] for event in evidence if event["kind"] == "egress")
        self.assertEqual((usage["state"], usage["reserved"], usage["established"]), ("CLOSED", 1, 1))
        self.assertEqual(usage["remaining_connections"], 31)
        self.assertFalse((root / "ipc/broker.sock").exists())
        self.assertFalse((root / "egress/egress.sock").exists())
