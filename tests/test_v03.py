"""V0.3 tests use fixtures. No Provider inference or external compiler installation."""
import json
import shutil
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from aiprojectsupervisor.agent import Request, Result, Status
from aiprojectsupervisor.process import Runner
from aiprojectsupervisor.settings import ResourceBlocked, Settings
from aiprojectsupervisor.supervision.arena import check_provider_window
from aiprojectsupervisor.supervision.budget import ActiveBudgetExhausted, Meter, wait_usage
from aiprojectsupervisor.supervision.claude import ClaudeFixtureAdapter
from aiprojectsupervisor.supervision.credentials import Lifecycle, backup, observe
from aiprojectsupervisor.supervision.engine import Supervisor
from aiprojectsupervisor.supervision.orchestration import (
    REGISTRY, Availability, Capability, FailureKind, Quota, classify, fallback_allowed, route,
)
from aiprojectsupervisor.supervision.policy import PolicyViolation
from aiprojectsupervisor.supervision.providers import role_auth_file
from aiprojectsupervisor.supervision.roles import FixtureRole
from aiprojectsupervisor.supervision.tasks import State, Store, fingerprint
from aiprojectsupervisor.supervision.tools import run_plan, tool_plan
from aiprojectsupervisor.supervision.worktrees import edits_apply, git
from fixture_authorization import FixtureAuthorization

ROOT = Path(__file__).resolve().parents[1]
CONFIG = Settings.load(ROOT / "supervisor.toml", ROOT)
DEFAULT = {"providers": ["codex", "copilot"], "fallback_on": [], "max_fallback": 1}


class RoutingTests(unittest.TestCase):
    def test_codex_preferred_both_roles(self):
        for role in ("developer", "reviewer"):
            result = route(role, DEFAULT, {"codex": Availability(True)}, remaining=1)
            self.assertEqual(result["selected_provider"], "codex")
            self.assertEqual(result["effective_quota"]["confidence"], "UNKNOWN")

    def test_version_invalidation(self):
        known = REGISTRY["codex"]
        unknown = known.for_versions("future", known.adapter_version)
        self.assertEqual(known.capabilities["sandbox"].state, Capability.VERIFIED)
        self.assertEqual(unknown.capabilities["sandbox"].state, Capability.UNKNOWN)
        result = route("reviewer", DEFAULT, {"codex": Availability(True)}, remaining=1,
                       registry={**REGISTRY, "codex": unknown})
        self.assertEqual(result["rejected"][0]["reason"], FailureKind.UNSUPPORTED_CAPABILITY)

    def test_auth_and_quota_fallback_only_under_explicit_policy(self):
        for reason, observed in (
            (FailureKind.AUTH_REQUIRED, Availability(True, FailureKind.AUTH_REQUIRED)),
            (FailureKind.QUOTA_EXHAUSTED, Availability(True, quota=Quota(
                remaining=1, reserved=1, observed_at=4, freshness=30, confidence="VERIFIED"))),
        ):
            inputs = {"codex": observed, "copilot": Availability(True)}
            denied = route("reviewer", DEFAULT, inputs, remaining=2, now=5)
            self.assertIsNone(denied["selected_provider"])
            allowed = route("reviewer", {**DEFAULT, "fallback_on": [reason]}, inputs, remaining=2, now=5)
            self.assertEqual(allowed["selected_provider"], "copilot")

    def test_quota_reset_is_unknown_until_remeasured(self):
        quota = Quota(remaining=0, reset_at=8, observed_at=0, freshness=30, confidence="VERIFIED")
        self.assertEqual(quota.failure(7), FailureKind.QUOTA_EXHAUSTED)
        self.assertIsNone(quota.failure(8))
        self.assertEqual(Quota(cooldown_until=10).failure(5), FailureKind.RATE_LIMITED)

    def test_no_review_shopping_or_billing(self):
        plan = {**DEFAULT, "fallback_on": list(FailureKind)}
        for denied in (FailureKind.SECURITY_VIOLATION, FailureKind.RESOURCE_BLOCKED, FailureKind.UNKNOWN, "REQUEST_CHANGES"):
            self.assertFalse(fallback_allowed(plan, denied, 0, 1))
        self.assertFalse(fallback_allowed(plan, FailureKind.TIMEOUT, 1, 1))
        self.assertFalse(fallback_allowed(plan, FailureKind.TIMEOUT, 0, 0))
        self.assertEqual(classify(Status.INVALID_RESPONSE, "SEMANTIC_VALIDATION_FAILED"),
                         FailureKind.SECURITY_VIOLATION)
        result = route("reviewer", DEFAULT, {"codex": Availability(True, paid_api=True)}, remaining=1)
        self.assertIsNone(result["selected_provider"])

    def test_copilot_developer_and_claude_real_are_ineligible(self):
        for provider in ("copilot", "claude"):
            plan = {**DEFAULT, "providers": [provider]}
            self.assertIsNone(route("developer", plan, {provider: Availability(True)}, remaining=1)["selected_provider"])

    def test_claude_fixture_adapter(self):
        adapter = ClaudeFixtureAdapter(lambda _: b'{"type":"result","subtype":"success","is_error":false,"structured_output":{"verdict":"APPROVE","findings":[]}}')
        self.assertFalse(adapter.availability().installed)
        result = adapter.run(Request("synthetic", ROOT, 1))
        self.assertEqual(json.loads(result.response)["verdict"], "APPROVE")

    def test_arena_window_is_fail_closed(self):
        with tempfile.TemporaryDirectory(dir=CONFIG.runtime) as root:
            with self.assertRaises(ResourceBlocked):
                check_provider_window(replace(CONFIG, root=Path(root)), "unapproved", "provider", "a" * 64)


class VolumeTests(unittest.TestCase):
    def setUp(self):
        CONFIG.verify_execution_storage()
        base = CONFIG.private_directory(CONFIG.runtime / "workspaces")
        fixture = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(fixture.cleanup)
        home = Path(fixture.name)
        self.settings = Settings(ROOT, CONFIG.volume, CONFIG.uuid, home, CONFIG.timeout,
                                 CONFIG.output_limit, CONFIG.executables)
        self.src = home / "workspaces/demo"
        self.src.mkdir(parents=True)
        git(self.src, "init", "--template=", "-q")
        (self.src / "demo.py").write_text("print(1)\n")
        git(self.src, "add", ".")
        git(self.src, "commit", "-qm", "synthetic baseline")
        self.authorization = FixtureAuthorization(self, self.settings)
        self.supervisor = Supervisor(self.settings)
        self.supervisor.global_policy = home / "missing-policy"
        self.tmp = self.settings.private_directory(home / "tmp")

    def spec(self):
        return {
            "project_id": "v03-synthetic", "title": "return 2", "repository": str(self.src),
            "baseline": git(self.src, "rev-parse", "HEAD").decode().strip(),
            "requirements": ["print 2"], "acceptance_criteria": ["exit 0 and print 2"],
            "allowed_paths": ["demo.py"], "developer": "mock", "reviewer": "codex",
            "tests": [{"argv": ["python3", "demo.py"], "evidence": "2"}],
            "budget": {"fix_rounds": 0, "reviewer": 2},
            "fixtures": {"developer": [{
                "implementation_summary": "fixture", "changed_files": ["demo.py"], "tests_executed": [],
                "test_results": [], "known_limitations": [], "unresolved_issues": [], "candidate_commit": None,
                "completion_claim": True, "edits": [{"path": "demo.py", "content": "print(2)\n"}],
            }]},
        }

    def test_authorized_fallback_e2e_preserves_invocation_evidence(self):
        spec = self.spec()
        spec["routing"] = {"reviewer": {**DEFAULT, "fallback_on": ["PROVIDER_UNAVAILABLE"]}}
        self.supervisor.factories["codex"] = lambda *_: FixtureRole([{"fixture_status": "unavailable"}], 1)
        self.supervisor.factories["copilot"] = lambda *_: FixtureRole([{"verdict": "APPROVE", "findings": []}], 1)
        t = self.supervisor.create(spec)
        done = self.supervisor.run(t["id"])
        self.assertEqual(done["state"], State.ACCEPTED, done.get("stop_reason"))
        self.assertEqual(done["invocations"], {"developer": 1, "reviewer": 2})
        history = self.supervisor.store.history(t["id"])
        attempts = [e["data"]["provider"] for e in history if e["kind"] == "invocation"]
        self.assertEqual(attempts, ["mock", "codex", "copilot"])
        self.assertEqual(sum(e["kind"] == "provider_fallback" for e in history), 1)
        self.assertEqual(done["policy_sha"], t["policy_sha"])

    def test_valid_negative_review_cannot_trigger_fallback(self):
        spec = self.spec()
        spec["routing"] = {"reviewer": {**DEFAULT, "fallback_on": ["INVALID_RESPONSE"]}}
        self.supervisor.factories["codex"] = lambda *_: FixtureRole([{"verdict": "REQUEST_CHANGES", "findings": []}], 1)
        self.supervisor.factories["copilot"] = lambda *_: self.fail("fallback after valid negative evidence")
        t = self.supervisor.create(spec)
        out = self.supervisor.run(t["id"])
        self.assertEqual(out["state"], State.REJECTED)
        self.assertEqual(out["invocations"]["reviewer"], 1)

    def test_meter_survives_crash_and_normal_resume(self):
        clock = [0.0]
        store = self.supervisor.store
        a = Meter(store, "fixture", 4, clock=lambda: clock[0])
        a.check()
        self.assertEqual(store.active_usage("fixture"), 2)
        clock[0] = 15
        recovered = Meter(Store(store.path), "fixture", 4, clock=lambda: clock[0])
        recovered.check()
        self.assertEqual(store.active_usage("fixture"), 4)
        clock[0] = 16
        recovered.close()
        self.assertEqual(store.active_usage("fixture"), 3)
        terminal = Meter(store, "fixture", 3, clock=lambda: clock[0])
        with self.assertRaises(ActiveBudgetExhausted):
            terminal.check()

    def test_pause_resume_keeps_existing_candidate_and_no_duplicate_developer(self):
        spec = self.spec()
        self.supervisor.factories["codex"] = lambda *_: FixtureRole([{"verdict": "APPROVE", "findings": []}], 1)
        task = self.supervisor.create(spec)
        review = self.supervisor.review

        def pause(candidate, *args):
            self.supervisor.store.pause(candidate["id"])
            self.supervisor.guard(candidate["id"], args[-1])
            return review(candidate, *args)

        with patch.object(self.supervisor, "review", pause):
            paused = self.supervisor.run(task["id"])
        self.assertEqual(paused["state"], State.INTERRUPTED)
        self.assertEqual(paused["invocations"], {"developer": 1, "reviewer": 0})
        resumed = self.supervisor.run(task["id"], resume=True)
        self.assertEqual(resumed["state"], State.ACCEPTED, resumed.get("stop_reason"))
        self.assertEqual(resumed["candidate"], paused["candidate"])
        self.assertEqual(resumed["invocations"], {"developer": 1, "reviewer": 1})

    def test_wait_time_is_separate_and_clock_reversal_bounded(self):
        events = [
            {"kind": "transition", "timestamp": 4, "data": {"to": "BLOCKED", "reason": "RESOURCE_BLOCKED: fixture"}},
            {"kind": "transition", "timestamp": 7, "data": {"to": "PREFLIGHT", "reason": "resume"}},
            {"kind": "transition", "timestamp": 10, "data": {"to": "INTERRUPTED", "reason": "operator"}},
        ]
        self.assertEqual(wait_usage(events, 12), {"human": 2, "resource": 3, "availability": 0})
        self.assertEqual(wait_usage(events, 9)["human"], 0)

    def test_existing_role_credential_metadata_and_backup(self):
        reviewer = role_auth_file(self.settings, "codex", "reviewer")
        developer = role_auth_file(self.settings, "codex", "developer")
        reviewer.parent.mkdir(mode=0o700, parents=True)
        self.assertEqual(observe(self.settings, "codex", "reviewer")["local"], Lifecycle.NOT_CONFIGURED)
        reviewer.write_text('{"auth_mode":"chatgpt"}')
        reviewer.chmod(0o600)
        self.assertEqual(observe(self.settings, "codex", "reviewer", official=True)["remote"], Lifecycle.AUTH_UNVERIFIED)
        with self.assertRaises(ValueError):
            backup(self.settings, "codex", "reviewer")
        copy = backup(self.settings, "codex", "reviewer", authorized=True)
        self.assertEqual(copy.stat().st_mode & 0o777, 0o600)
        self.assertEqual(copy.read_bytes(), reviewer.read_bytes())
        self.assertFalse(developer.exists())

    def test_quota_append_only_history_and_unknown(self):
        db = self.supervisor.store
        self.assertEqual(db.provider_quota("codex").confidence, "UNKNOWN")
        db.record_quota("codex", Quota(source="official-cli", remaining=2, confidence="VERIFIED"))
        db.record_quota("codex", Quota(source="official-cli", remaining=1, confidence="VERIFIED"))
        self.assertEqual(db.provider_quota("codex").remaining, 1)
        with db.connect() as con:
            self.assertEqual(con.execute("select count(*) from quota_observations").fetchone()[0], 2)

    def test_native_agent_is_blocked_before_any_provider_invocation(self):
        spec = {**self.spec(), "developer": "codex", "developer_mode": "NATIVE_AGENT"}
        spec.pop("fixtures")
        spec["budget"] = {"fix_rounds": 0, "developer": 1, "reviewer": 1}
        for invalid in (
            {**spec, "developer": "mock"},
            {**spec, "developer_mode": "native"},
            {**spec, "developer_tools": [{"argv": ["python3", "-V"]}]},
            {**spec, "routing": {"developer": {"providers": ["codex", "copilot"], "max_fallback": 1}}},
        ):
            with self.assertRaises(ValueError):
                self.supervisor.create(invalid)
        task = self.supervisor.create(spec)
        self.assertEqual(task["spec"]["developer_mode"], "NATIVE_AGENT")
        with patch.object(self.supervisor, "invoke_selected", side_effect=AssertionError):
            result = self.supervisor.run(task["id"])
        self.assertEqual(result["state"], State.BLOCKED)
        self.assertIn("SECURITY_BLOCKED", result["stop_reason"])
        self.assertEqual(result["invocations"], {"developer": 0, "reviewer": 0})

    def test_brokered_agent_blocks_unverified_live_transport(self):
        spec = {**self.spec(), "developer": "codex", "developer_mode": "BROKERED_AGENT"}
        spec.pop("fixtures")
        for invalid_limit in (0, 41, True):
            with self.assertRaises(ValueError):
                self.supervisor.create({**spec, "tool_call_limit": invalid_limit})
        task = self.supervisor.create(spec)
        self.assertEqual(task["spec"]["tool_call_limit"], 40)
        self.authorization.grant(task, "provider")
        with patch.object(self.supervisor, "invoke_selected", side_effect=AssertionError):
            result = self.supervisor.run(task["id"])
        self.assertEqual(result["state"], State.BLOCKED)
        self.assertIn("CAPABILITY_BLOCKED", result["stop_reason"])
        self.assertEqual(result["invocations"], {"developer": 0, "reviewer": 0})

    def test_brokered_restart_preserves_pending_invocation_and_budget(self):
        spec = {**self.spec(), "developer": "codex", "developer_mode": "BROKERED_AGENT"}
        spec.pop("fixtures")
        spec["budget"] = {"fix_rounds": 0, "developer": 1, "reviewer": 1}
        task = self.supervisor.create(spec)
        store = self.supervisor.store
        task = store.transition(task, State.PREFLIGHT, "fixture preflight")
        task = store.transition(task, State.DEVELOPING, "fixture developer")
        task = store.save(task, "invocation", {"invocation_id": "simulated-process-loss"},
                          pending="developer", invocations={"developer": 1, "reviewer": 0})
        restarted = Supervisor(self.settings)
        with patch.object(restarted, "invoke_selected", side_effect=AssertionError):
            result = restarted.run(task["id"], resume=True)
            again = restarted.run(task["id"], resume=True)
        for record in (result, again):
            self.assertEqual(record["state"], State.INTERRUPTED)
            self.assertEqual(record["pending"], "developer")
            self.assertEqual(record["invocations"], {"developer": 1, "reviewer": 0})
        self.assertEqual(sum(event["kind"] == "invocation" for event in store.history(task["id"])), 1)

    def test_synthetic_tool_boundary_and_cleanup(self):
        runner = Runner(self.tmp, 4096)
        marker = self.tmp / "host-secret"
        marker.write_text("synthetic")
        probe = ("from pathlib import Path; "
                 f"assert not Path({str(marker)!r}).exists(); "
                 "assert Path('/workspace/demo.py').exists(); "
                 "Path('/tmp/result').write_text('ok')")
        outcomes = run_plan(tool_plan([
            {"argv": ["python3", "-c", probe]},
            {"argv": ["python3", "-c", "open('/workspace/demo.py','w')"], "exit_code": 1},
            {"argv": ["python3", "-c", "import time; time.sleep(4)"], "timeout": 1},
        ]), self.src, runner, lambda: None)
        self.assertEqual([x["passed"] for x in outcomes], [True, True, False])
        self.assertEqual(outcomes[-1]["status"], Status.TIMED_OUT)
        self.assertEqual(list(self.tmp.iterdir()), [marker])
        with self.assertRaises(PolicyViolation):
            tool_plan([{"argv": ["bash", "-c", "true"]}])

    def test_synthetic_cpp_compile_and_recovery(self):
        if not shutil.which("c++"):
            self.skipTest("system C++ compiler unavailable")
        runner = Runner(self.tmp, 8192)
        code = self.src / "main.cpp"
        code.write_text("deliberate compilation error\n")
        actions = tool_plan([
            {"argv": ["c++", "/workspace/main.cpp", "/workspace/answer.cpp", "-o", "/tmp/program"], "timeout": 20},
            {"argv": ["artifact"], "evidence": "42"},
        ])
        (self.src / "answer.cpp").write_text("int answer() { return 42; }\n")
        self.assertFalse(run_plan(actions, self.src, runner, lambda: None)[0]["passed"])
        edits_apply(self.src, [{"path": "main.cpp", "content": "#include <cstdio>\nint answer();\nint main(){ std::printf(\"%d\\n\", answer()); }\n"}],
                    {"allowed_paths": ["main.cpp"], "forbidden_paths": [], "allowed_operations": ["modify"], "forbidden_operations": []},
                    self.settings.verify_volume)
        result = run_plan(actions, self.src, runner, lambda: None)
        self.assertEqual([x["passed"] for x in result], [True, True])
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_volume_cmake_multifile_build_and_ctest(self):
        from aiprojectsupervisor.supervision.tools import cmake_distribution

        runtime = Path(__file__).resolve().parents[1] / ".runtime"
        if cmake_distribution(runtime) is None:
            self.skipTest("verified Volume-local CMake is unavailable")
        self.settings.verify_volume(runtime)
        runner = Runner(self.tmp, 32768)
        marker = self.tmp / "synthetic-credential"
        marker.write_text("fixture only")
        files = {
            "CMakeLists.txt": """cmake_minimum_required(VERSION 3.20)
project(fixture LANGUAGES CXX)
enable_testing()
add_executable(check main.cpp answer.cpp)
add_custom_target(boundary ALL
  COMMAND /usr/bin/python3 /workspace/probe.py VERBATIM)
add_test(NAME expected_answer COMMAND check)
""",
            "probe.py": "from pathlib import Path\n"
                        f"assert not Path({str(marker)!r}).exists()\n"
                        "assert not Path('/workspace/escape').exists()\n"
                        "try:\n"
                        "    Path('/workspace/unauthorized').touch()\n"
                        "except OSError:\n"
                        "    pass\n"
                        "else:\n"
                        "    raise AssertionError('worktree unexpectedly writable')\n",
            "answer.hpp": "int answer();\n",
            "main.cpp": '#include "answer.hpp"\nint main(){return answer() == 42 ? 0 : 1;}\n',
            "answer.cpp": '#include "answer.hpp"\nint answer(){return 40;}\n',
        }
        for name, content in files.items():
            (self.src / name).write_text(content)
        git(self.src, "add", ".")
        git(self.src, "commit", "-qm", "CMake fixture with reproducible CTest failure")
        baseline = git(self.src, "rev-parse", "HEAD")
        (self.src / "escape").symlink_to(marker)
        plan = tool_plan([
            {"argv": ["cmake", "-S", "/workspace", "-B", "/tmp/build",
                      "-DCMAKE_CXX_COMPILER=/usr/bin/g++"]},
            {"argv": ["cmake", "--build", "/tmp/build", "--parallel", "1"]},
            {"argv": ["ctest", "--test-dir", "/tmp/build", "--output-on-failure"]},
        ])
        result = run_plan(plan, self.src, runner, lambda: None, runtime=runtime)
        self.assertEqual([x["passed"] for x in result], [True, True, False], result)
        (self.src / "answer.hpp").write_text("constexpr int expected = 42;\nint answer();\n")
        (self.src / "answer.cpp").write_text('#include "answer.hpp"\nint answer(){return expected;}\n')
        result = run_plan(plan, self.src, runner, lambda: None, runtime=runtime)
        self.assertEqual([x["passed"] for x in result], [True, True, True], result)
        self.assertEqual(git(self.src, "rev-parse", "HEAD"), baseline)
        self.assertEqual(git(self.src, "diff", "--name-only").splitlines(), [b"answer.cpp", b"answer.hpp"])
        self.assertEqual((self.src / "main.cpp").read_text(), files["main.cpp"])
        self.assertEqual(marker.read_text(), "fixture only")
        self.assertFalse((self.src / "unauthorized").exists())

    def test_tool_symlink_escape_is_rejected(self):
        escaped = self.tmp / "external"
        escaped.write_text("synthetic")
        (self.src / "target").symlink_to(escaped)
        spec = {"allowed_paths": ["target"], "forbidden_paths": [], "allowed_operations": ["modify"], "forbidden_operations": []}
        with self.assertRaises(PolicyViolation):
            edits_apply(self.src, [{"path": "target", "content": "changed"}], spec, self.settings.verify_volume)
        self.assertEqual(escaped.read_text(), "synthetic")

    def test_resource_and_volume_guard(self):
        for sample in (ResourceBlocked("root filesystem"), ResourceBlocked("expected writable project volume")):
            with patch.object(Settings, "verify_storage", side_effect=sample), self.assertRaises(ResourceBlocked):
                self.supervisor.create(self.spec())
