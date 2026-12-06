import io
import json
import os
import socket
import signal
import time
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiprojectsupervisor.settings import Settings
from aiprojectsupervisor.supervision.broker import Broker, PolicyViolation, serve
from aiprojectsupervisor.supervision.broker_ipc import reconcile_journal
from aiprojectsupervisor.supervision.tasks import fingerprint
from aiprojectsupervisor.supervision.tools import cmake_distribution

ROOT = Path(__file__).resolve().parents[1]
CONFIG = Settings.load(ROOT / "supervisor.toml", ROOT)


class BrokerTests(unittest.TestCase):
    def setUp(self):
        CONFIG.verify_execution_storage()
        fixture = tempfile.TemporaryDirectory(dir=CONFIG.private_directory(CONFIG.runtime / "workspaces"))
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        self.workspace = self.root / "candidate"
        self.workspace.mkdir(mode=0o700)
        self.evidence = self.root / "evidence" / "tools.jsonl"
        self.policy = {"allowed_paths": ["a.cpp", "a.hpp"], "forbidden_paths": ["required.cpp"],
                       "allowed_operations": ["modify"], "forbidden_operations": []}

    def broker(self):
        return Broker(settings=CONFIG, task_id="fixture-task", invocation_id="fixture-invocation",
                      policy_sha=fingerprint(self.policy), policy=self.policy, workspace=self.workspace,
                      scratch=self.root / "scratch", evidence=self.evidence, guard=CONFIG.verify_execution_storage)

    @staticmethod
    def request(method, identifier=None, **params):
        return {"jsonrpc": "2.0", "method": method, "params": params,
                **({} if identifier is None else {"id": identifier})}

    def exchange(self, broker, *requests):
        wire = io.BytesIO(b"".join(json.dumps(msg).encode() + b"\n" for msg in requests))
        output = io.BytesIO()
        serve(broker, wire, output)
        return [json.loads(line) for line in output.getvalue().splitlines()]

    def test_stdio_authorization_and_replay(self):
        (self.workspace / "a.cpp").write_text("int a;\n")
        (self.workspace / "required.cpp").write_text("int b;\n")
        broker = self.broker()
        msgs = self.exchange(broker, self.request("initialize", 1),
                             self.request("notifications/initialized"),
                             self.request("tools/list", 2),
                             self.request("tools/call", 3, name="workspace_write",
                                          arguments={"path": "required.cpp", "text": "overwrite"}),
                             self.request("tools/call", 4, name="workspace_read",
                                          arguments={"path": "../required.cpp", "invocation": "forged"}),
                             self.request("tools/call", 5, name="workspace_read",
                                          arguments={"path": "a.cpp"}),
                             self.request("tools/call", 5, name="workspace_write",
                                          arguments={"path": "a.cpp", "text": "replay"}))
        self.assertEqual(len(msgs[1]["result"]["tools"]), 11)
        self.assertIn("error", msgs[2])
        self.assertIn("error", msgs[3])
        self.assertEqual(msgs[4]["result"]["structuredContent"]["data"]["text"], "int a;\n")
        self.assertEqual((self.workspace / "a.cpp").read_text(), "int a;\n")
        records = [json.loads(line) for line in self.evidence.read_text().splitlines()]
        self.assertTrue(all(fingerprint(item["record"]) == item["sha256"] for item in records))
        self.assertTrue(all(item["record"]["binding"]["invocation"] == "fixture-invocation" for item in records))
        self.assertNotIn("overwrite", self.evidence.read_text())

    def test_unexpected_workspace_change_and_invalid_patch_fail_closed(self):
        target = self.workspace / "a.cpp"
        target.write_text("unchanged")
        session = self.broker()
        with self.assertRaises(PolicyViolation):
            session.call(1, "workspace_apply_patch", {"path": "a.cpp", "old": "wrong", "new": "changed"})
        self.assertEqual(target.read_text(), "unchanged")
        target.write_text("out-of-band")
        with self.assertRaisesRegex(PolicyViolation, "outside this broker"):
            session.call(2, "workspace_write", {"path": "a.cpp", "text": "should not overwrite"})
        self.assertEqual(target.read_text(), "out-of-band")
        self.assertTrue(session.failed)

    def test_crash_after_authorization_and_during_atomic_update(self):
        for phase in ("before_replace", "after_replace", "after_evidence"):
            with self.subTest(phase=phase):
                root = self.root / phase
                root.mkdir(mode=0o700)
                workspace = root / "candidate"
                workspace.mkdir(mode=0o700)
                first, second = workspace / "a.cpp", workspace / "a.hpp"
                first.write_text("first baseline")
                second.write_text("second baseline")
                evidence = root / "evidence" / "tools.jsonl"
                session = Broker(settings=CONFIG, task_id="crash", invocation_id=phase,
                                 policy_sha=fingerprint(self.policy), policy=self.policy, workspace=workspace,
                                 scratch=root / "scratch", evidence=evidence, guard=CONFIG.verify_execution_storage)
                original = os.replace

                def interrupted_replace(source, target):
                    if Path(target) == second and phase == "before_replace":
                        os.kill(os.getpid(), signal.SIGKILL)
                    original(source, target)
                    if Path(target) == second and phase == "after_replace":
                        os.kill(os.getpid(), signal.SIGKILL)

                pid = os.fork()
                if pid == 0:
                    try:
                        with patch("aiprojectsupervisor.supervision.broker.os.replace", interrupted_replace):
                            session.call(1, "workspace_write", {"path": "a.cpp", "text": "first update"})
                            session.call(2, "workspace_apply_patch",
                                         {"path": "a.hpp", "old": "baseline", "new": "update"})
                            os.kill(os.getpid(), signal.SIGKILL)
                    finally:
                        os._exit(99)
                _, status = os.waitpid(pid, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), -signal.SIGKILL)
                self.assertEqual(first.read_text(), "first update")
                self.assertEqual(second.read_text(), "second baseline" if phase == "before_replace" else "second update")
                self.assertEqual(reconcile_journal(evidence, session.binding), "INTERRUPTED")
                records = [json.loads(line)["record"] for line in evidence.read_text().splitlines()]
                self.assertTrue(any(r.get("result_id") == "2" and r["phase"] == "started" for r in records))
                self.assertEqual(any(r.get("result_id") == "2" and r["phase"] == "finished" for r in records),
                                 phase == "after_evidence")
                with self.assertRaises(FileExistsError):
                    Broker(settings=CONFIG, task_id="crash", invocation_id=phase,
                           policy_sha=fingerprint(self.policy), policy=self.policy, workspace=workspace,
                           scratch=root / "scratch", evidence=evidence, guard=CONFIG.verify_execution_storage)

    def test_process_loss_during_worker_execution_leaves_incomplete_evidence(self):
        if cmake_distribution(CONFIG.runtime) is None:
            self.skipTest("CMake unavailable")
        (self.workspace / "CMakeLists.txt").write_text(
            "cmake_minimum_required(VERSION 3.20)\nproject(hold NONE)\n"
            "execute_process(COMMAND /usr/bin/python3 /workspace/hold.py)\n")
        (self.workspace / "hold.py").write_text(
            "from pathlib import Path\nimport time\n"
            "Path('/tmp/worker-started').touch()\ntime.sleep(3)\nPath('/tmp/worker-survived').touch()\n")
        session = self.broker()
        pid = os.fork()
        if pid == 0:
            try:
                session.call(1, "cmake_configure", {})
            finally:
                os._exit(99)
        try:
            end = time.monotonic() + 4
            while not (session.scratch / "worker-started").exists() and time.monotonic() < end:
                time.sleep(0.02)
            self.assertTrue((session.scratch / "worker-started").exists())
        finally:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        time.sleep(3.1)
        self.assertFalse((session.scratch / "worker-survived").exists())
        self.assertEqual(reconcile_journal(session.evidence, session.binding), "INTERRUPTED")

    def test_links_and_git_metadata_are_denied(self):
        outside = self.root / "external"
        outside.write_text("synthetic")
        target = self.workspace / "a.cpp"
        for link in (lambda: target.symlink_to(outside), lambda: os.link(outside, target)):
            link()
            with self.assertRaises(PolicyViolation):
                self.broker()
            target.unlink()
        (self.workspace / ".git").write_text("gitdir: ../external")
        with self.assertRaises(PolicyViolation):
            self.broker()

    def test_cmake_worker_and_result_feedback(self):
        if cmake_distribution(CONFIG.runtime) is None:
            self.skipTest("verified Volume-local CMake is unavailable")
        listener = socket.socket()
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        files = {
            "CMakeLists.txt": """cmake_minimum_required(VERSION 3.20)
project(broker_fixture LANGUAGES CXX)
enable_testing()
add_executable(check a.cpp required.cpp)
add_custom_target(boundary ALL COMMAND /usr/bin/python3 /workspace/probe.py VERBATIM)
add_test(NAME answer COMMAND check)
""",
            "a.cpp": '#include "a.hpp"\nint answer(){return value - 1;}\n',
            "a.hpp": "constexpr int value = 40;\nint answer();\n",
            "required.cpp": '#include "a.hpp"\nint main(){return answer() == 42 ? 0 : 1;}\n',
            "probe.py": "from pathlib import Path\nimport os, socket\n"
                        f"assert not Path({str(self.root / 'fake-auth')!r}).exists()\n"
                        f"assert not Path({str(self.root / 'other-role-auth')!r}).exists()\n"
                        "assert 'SYNTHETIC_PROVIDER_ENV' not in os.environ\n"
                        f"try:\n    socket.create_connection(('127.0.0.1', {port}), 1).close()\n"
                        "except OSError:\n    pass\n"
                        "else:\n    raise AssertionError('host network reachable')\n"
                        "assert not Path('/workspace/.git').exists()\n"
                        "try:\n    Path('/workspace/required.cpp').touch()\n"
                        "except OSError:\n    pass\n"
                        "else:\n    raise AssertionError('workspace writable')\n",
        }
        (self.root / "fake-auth").write_text("synthetic")
        (self.root / "other-role-auth").write_text("synthetic")
        for name, contents in files.items():
            (self.workspace / name).write_text(contents)
        broker = self.broker()
        calls = [
            ("workspace_list", {}), ("workspace_read", {"path": "a.cpp"}),
            ("cmake_configure", {}), ("cmake_build", {}), ("ctest_run", {}),
            ("tool_result_read", {"result_id": "5"}),
            ("workspace_apply_patch", {"path": "a.cpp", "old": " - ", "new": " + "}),
            ("workspace_write", {"path": "a.hpp", "text": files["a.hpp"].replace("40", "41")}),
            ("cmake_build", {}), ("ctest_run", {}), ("workspace_diff", {}),
        ]
        with patch.dict(os.environ, {"SYNTHETIC_PROVIDER_ENV": "fixture"}):
            msgs = self.exchange(broker, self.request("initialize", 1),
                                 self.request("notifications/initialized"),
                                 *(self.request("tools/call", i, name=name, arguments=args)
                                   for i, (name, args) in enumerate(calls, 2)))
        self.assertTrue(all("result" in msg for msg in msgs), msgs)
        values = [msg["result"]["structuredContent"]["data"] for msg in msgs[1:]]
        self.assertEqual([values[i]["exit_code"] for i in (2, 3, 4, 5, 8, 9)], [0, 0, 8, 8, 0, 0])
        self.assertEqual([change["path"] for change in values[10]["changes"]], ["a.cpp", "a.hpp"])
        self.assertEqual((self.workspace / "required.cpp").read_text(), files["required.cpp"])

    def test_fixed_baseline_offline_candidate_and_gate(self):
        from aiprojectsupervisor.process import Runner
        from aiprojectsupervisor.supervision.sandbox import gate
        from aiprojectsupervisor.supervision.tools import run_plan, tool_plan
        from aiprojectsupervisor.supervision.worktrees import check_diff, edits_apply, git

        source = CONFIG.runtime / "workspaces/v03-cmake-acceptance-913ii3_z/synthetic"
        baseline = "9e2c50a64a65bf93a7f82388611af770fc2f4597"
        if not source.exists() or cmake_distribution(CONFIG.runtime) is None:
            self.skipTest("local acceptance baseline or CMake unavailable")
        self.assertEqual(git(source, "rev-parse", "HEAD").decode().strip(), baseline)
        self.assertEqual(git(source, "status", "--porcelain"), b"")
        names = git(source, "ls-tree", "-r", "--name-only", baseline).decode().splitlines()
        for path in names:
            (self.workspace / path).write_bytes(git(source, "show", f"{baseline}:{path}"))
        self.policy["allowed_paths"] = ["aggregate.cpp", "adjustment.cpp"]
        self.policy["forbidden_paths"] = ["required_test.cpp", "CMakeLists.txt"]
        broker = self.broker()
        calls = [
            ("workspace_list", {}), ("workspace_read", {"path": "aggregate.cpp"}),
            ("cmake_configure", {}), ("cmake_build", {}), ("ctest_run", {}),
            ("tool_result_read", {"result_id": "5"}),
            ("workspace_apply_patch", {"path": "aggregate.cpp", "old": " - ", "new": " + "}),
            ("workspace_apply_patch", {"path": "adjustment.cpp", "old": "return 1", "new": "return 2"}),
            ("cmake_build", {}), ("ctest_run", {}), ("workspace_diff", {}),
        ]
        msgs = self.exchange(broker, self.request("initialize", 1),
                             self.request("notifications/initialized"),
                             *(self.request("tools/call", i, name=name, arguments=args)
                               for i, (name, args) in enumerate(calls, 2)))
        self.assertTrue(all("result" in msg for msg in msgs), msgs)
        values = [msg["result"]["structuredContent"]["data"] for msg in msgs[1:]]
        self.assertEqual([values[i]["exit_code"] for i in (2, 3, 4, 5, 8, 9)], [0, 0, 8, 8, 0, 0])

        independent = self.root / "independent"
        independent.mkdir()
        git(independent, "init", "--template=", "-q")
        git(independent, "fetch", "--no-tags", str(source), baseline)
        git(independent, "checkout", "--detach", baseline)
        changed = [item["path"] for item in values[-1]["changes"]]
        self.assertEqual(changed, ["adjustment.cpp", "aggregate.cpp"])
        edits_apply(independent, [{"path": name, "content": (self.workspace / name).read_text()}
                                 for name in changed], self.policy, CONFIG.verify_volume)
        required = "required_test.cpp"
        self.assertEqual((independent / required).read_bytes(), git(source, "show", f"{baseline}:{required}"))
        git(independent, "add", ".")
        files = check_diff(independent, baseline, self.policy)
        self.assertEqual(len(files), 2)
        git(independent, "commit", "-qm", "Offline broker candidate")
        candidate = git(independent, "rev-parse", "HEAD").decode().strip()
        self.assertNotEqual(candidate, baseline)
        temporary = CONFIG.private_directory(self.root / "independent-tmp")
        from aiprojectsupervisor.supervision.broker import BUILD
        plan = tool_plan([{"argv": argv} for argv in BUILD.values()])
        independent_results = run_plan(plan, independent, Runner(temporary, 16384),
                                       CONFIG.verify_execution_storage, runtime=CONFIG.runtime)
        self.assertEqual([item["exit_code"] for item in independent_results], [0, 0, 0])
        decision = gate({"spec": {"tests": plan, "allow_medium": False, "manual_rules": [],
                                   "baseline": baseline}, "candidate": candidate,
                         "policy_sha": fingerprint(self.policy)},
                        {"passed": True, "changes": files},
                        [{**item, "required": True} for item in independent_results],
                        {"verdict": "APPROVE", "findings": []})
        self.assertEqual(decision["verdict"], "ACCEPT")
        self.assertEqual(git(source, "status", "--porcelain"), b"")

    def test_replayed_mutation_with_fresh_rpc_id_is_denied(self):
        target = self.workspace / "a.cpp"
        target.write_text("return 1;")
        broker = self.broker()
        args = {"path": "a.cpp", "old": "return 1", "new": "return 1 + 1"}
        replies = self.exchange(broker, self.request("initialize", 1),
                                self.request("notifications/initialized"),
                                self.request("tools/call", 2, name="workspace_apply_patch", arguments=args),
                                self.request("tools/call", 3, name="workspace_apply_patch", arguments=args))
        self.assertIn("result", replies[1])
        self.assertIn("error", replies[2])
        self.assertTrue(broker.failed)
        self.assertEqual(target.read_text(), "return 1 + 1;")

    def test_tool_budget_cannot_reset_inside_session(self):
        self.policy["tool_call_limit"] = 1
        target = self.workspace / "a.cpp"
        target.write_text("before")
        broker = self.broker()
        broker.call(1, "workspace_list", {})
        with self.assertRaisesRegex(PolicyViolation, "budget exhausted"):
            broker.call(2, "workspace_write", {"path": "a.cpp", "text": "after"})
        self.assertEqual(broker.sequence, 1)
        self.assertEqual(target.read_text(), "before")
