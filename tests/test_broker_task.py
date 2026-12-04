from pathlib import Path
from unittest import TestCase
import tempfile
import os
import signal
import time
import shutil

from aiprojectsupervisor.settings import Settings
from aiprojectsupervisor.supervision.broker_task import PIPELINE
from aiprojectsupervisor.supervision.engine import Supervisor
from aiprojectsupervisor.supervision.tasks import State
from aiprojectsupervisor.supervision.worktrees import git
from test_broker import CONFIG, ROOT

BASELINE = "9e2c50a64a65bf93a7f82388611af770fc2f4597"


def synthetic_transport(wrapped, command, env):
    return ([*wrapped[:-1], "--ro-bind", str(ROOT / "tests/fixtures/codex_protocol.py"), "/fixture.py", "--"],
            ["/usr/bin/python3", "/fixture.py", "task", *command], env)


class BrokerTaskTests(TestCase):
    def test_synthetic_entrypoint_creates_valid_candidate_and_accepts(self):
        self.exercise(restart=False)

    def test_killed_supervisor_restarts_without_replay(self):
        self.exercise(restart=True)

    def exercise(self, *, restart):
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
            supervisor = Supervisor(settings, synthetic_broker=synthetic_transport)
            spec = {"project_id": "brokered-fixture", "title": "Synthetic C++ brokered acceptance",
                    "repository": str(repo), "baseline": BASELINE,
                    "requirements": ["Return 42 with adjustment 2"], "acceptance_criteria": ["CTest passes"],
                    "allowed_paths": ["adjustment.cpp", "aggregate.cpp"], "forbidden_paths": ["required_test.cpp", "CMakeLists.txt"],
                    "allowed_operations": ["modify"], "developer": "codex", "reviewer": "mock",
                    "developer_mode": "BROKERED_AGENT", "budget": {"fix_rounds": 0, "developer": 1, "reviewer": 1},
                    "tests": [PIPELINE], "fixtures": {"reviewer": [{"verdict": "APPROVE",
                                                                    "findings": []}]}}
            task = supervisor.create(spec)
            if restart:
                self.interrupt(settings, supervisor, task, runtime)
                return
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
            if os.environ.get("AI_SUPERVISOR_CAPTURE_VERTICAL") == "1":
                from aiprojectsupervisor.supervision.tasks import canonical
                capture = CONFIG.private_directory(CONFIG.runtime / "workspaces" / "vertical-slice")
                with (capture / "synthetic-acceptance.json").open("xb") as stream:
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
