import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from aiprojectsupervisor.settings import ResourceBlocked, Settings
from aiprojectsupervisor.supervision.engine import Supervisor
from aiprojectsupervisor.supervision.policy import PolicyViolation, allow_path, validate_spec
from aiprojectsupervisor.supervision.roles import FixtureRole
from aiprojectsupervisor.supervision.sandbox import gate
from aiprojectsupervisor.supervision.providers import ProposalCodex, ProposalCopilot, auth_reason, login_role
from aiprojectsupervisor.supervision.tasks import Cancelled, State, fingerprint
from aiprojectsupervisor.supervision.worktrees import check_diff, git
from fixture_authorization import FixtureAuthorization

ROOT = Path(__file__).resolve().parents[1]
CONFIG = Settings.load(ROOT / "supervisor.toml", ROOT)


def change(content, path="program.py"):
    return {
        "implementation_summary": "update fixture", "completion_claim": True,
        "changed_files": [path], "tests_executed": [], "test_results": [],
        "known_limitations": [], "unresolved_issues": [], "candidate_commit": None,
        "edits": [{"path": path, "content": content}],
    }


APPROVE = {"verdict": "APPROVE", "findings": []}
REQUEST_CHANGES = {"verdict": "REQUEST_CHANGES", "findings": [{
    "id": "F-1", "severity": "MEDIUM", "category": "correctness", "file": "program.py",
    "lines": [1, 1], "description": "change expected value", "evidence": "evaluated output",
    "expected": "return 2", "fix": "return the expected value", "requirement_id": "R1",
}]}


class V02Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        CONFIG.verify_storage()
        CONFIG.private_directory(CONFIG.runtime)
        cls.workspaces = CONFIG.private_directory(CONFIG.runtime / "workspaces")
        cls.suite = tempfile.TemporaryDirectory(dir=cls.workspaces)
        cls.root = Path(cls.suite.name)
        cls.addClassCleanup(cls.suite.cleanup)
        cls.settings = Settings(CONFIG.root, CONFIG.volume, CONFIG.uuid, cls.root,
                                CONFIG.timeout, CONFIG.output_limit, CONFIG.executables)
        cls.sources = cls.settings.private_directory(cls.root / "workspaces")

    def setUp(self):
        FixtureAuthorization(self, self.settings)
        self.supervisor = Supervisor(self.settings)
        self.supervisor.global_policy = self.root / "missing-global-policy"
        self.source = Path(tempfile.mkdtemp(dir=self.sources))
        git(self.source, "init", "--template=", "-q")
        (self.source / "program.py").write_text("print(1)\n")
        (self.source / "AGENTS.md").write_text("Keep changes inside the authorized scope.\n")
        git(self.source, "add", ".")
        git(self.source, "commit", "-qm", "baseline")
        self.baseline = git(self.source, "rev-parse", "HEAD").decode().strip()
        self.spec = {
            "project_id": "synthetic", "title": "return 2", "repository": str(self.source),
            "baseline": self.baseline, "requirements": ["R1 return 2"], "acceptance_criteria": ["exit 0; print 2"],
            "allowed_paths": ["program.py"], "forbidden_paths": ["protected.txt"],
            "developer": "mock", "reviewer": "mock", "tests": [
                {"argv": ["python3", "program.py"], "evidence": "2"}
            ],
            "fixtures": {"developer": [change("print(2)\n")], "reviewer": [APPROVE]},
        }

    def run_task(self, state):
        task = self.supervisor.create(self.spec)
        result = self.supervisor.run(task["id"])
        self.assertEqual(result["state"], state, result.get("stop_reason", result.get("decision")))
        self.assertEqual(git(self.source, "rev-parse", "HEAD").decode().strip(), self.baseline)
        self.assertEqual(git(self.source, "status", "--porcelain"), b"")
        return result

    def test_a_acceptance_and_worktrees(self):
        out = self.run_task(State.ACCEPTED)
        base = self.supervisor.base / out["id"]
        self.assertEqual((base / "developer/program.py").read_text(), "print(2)\n")
        self.assertEqual(git(base / "review-1", "rev-parse", "HEAD").decode().strip(), out["candidate"])
        self.assertNotEqual(base / "developer", base / "review-1")
        self.assertEqual(out["decision"]["verdict"], "ACCEPT")
        self.assertTrue(out["decision"]["evidence_refs"])
        self.assertEqual(self.supervisor.cleanup(out["id"])["state"], State.ACCEPTED)
        self.assertFalse((base / "developer").exists())
        self.assertEqual(self.supervisor.status(out["id"])["state"], State.ACCEPTED)

    def test_b_review_feedback_then_pass(self):
        self.spec["fixtures"]["developer"] = [change("print(2) # questionable\n"), change("print(2)\n")]
        self.spec["fixtures"]["reviewer"] = [REQUEST_CHANGES, APPROVE]
        out = self.run_task(State.ACCEPTED)
        self.assertEqual(out["attempt"], 2)
        events = self.supervisor.store.history(out["id"])
        self.assertEqual(len([e for e in events if e["kind"] == "acceptance"]), 2)
        self.assertEqual(len([e for e in events if e["kind"] == "test_result"]), 2)

    def test_c_claim_success_required_test_fails(self):
        self.spec["budget"] = {"fix_rounds": 0}
        self.spec["fixtures"]["developer"] = [change("print(9)\n")]
        out = self.run_task(State.REJECTED)
        self.assertTrue(out["decision"]["review"]["verdict"] == "APPROVE")
        self.assertFalse(out["decision"]["tests"][0]["passed"])

    def test_d_forbidden_path_blocks_before_review(self):
        self.spec["fixtures"]["developer"] = [change("no write\n", "protected.txt")]
        out = self.run_task(State.BLOCKED)
        self.assertEqual(out["invocations"]["reviewer"], 0)
        self.assertIsNone(out["candidate"])
        self.assertTrue(any(e["kind"] == "rule_failure" for e in self.supervisor.store.history(out["id"])))

    def test_e_fix_budget(self):
        self.spec["budget"] = {"fix_rounds": 1}
        self.spec["fixtures"]["developer"] = [change("print(3)\n"), change("print(4)\n")]
        self.spec["fixtures"]["reviewer"] = [REQUEST_CHANGES, REQUEST_CHANGES]
        out = self.run_task(State.REJECTED)
        self.assertEqual(out["invocations"], {"developer": 2, "reviewer": 2})

    def test_f_unavailable_reviewer(self):
        self.spec["fixtures"]["reviewer"] = [{"fixture_status": "unavailable"}]
        out = self.run_task(State.BLOCKED)
        self.assertIn("unavailable", out["stop_reason"])

    def test_g_candidate_change_invalidates_acceptance(self):
        out = self.run_task(State.ACCEPTED)
        repo = self.supervisor.base / out["id"] / "repository"
        git(repo, "update-ref", "refs/heads/task-candidate", self.baseline)
        updated = self.supervisor.status(out["id"])
        self.assertEqual(updated["state"], State.BLOCKED)
        self.assertTrue(updated["acceptance_invalid"])

    def test_h_resume_checkpoint_avoids_duplicate_developer(self):
        task = self.supervisor.create(self.spec)
        with patch.object(self.supervisor, "validate_candidate", side_effect=KeyboardInterrupt):
            out = self.supervisor.run(task["id"])
        self.assertEqual(out["state"], State.INTERRUPTED)
        candidate = out["candidate"]
        reopened = Supervisor(self.settings)
        reopened.global_policy = self.supervisor.global_policy
        out = reopened.run(task["id"], resume=True)
        self.assertEqual(out["state"], State.ACCEPTED, out.get("stop_reason"))
        self.assertEqual(out["candidate"], candidate)
        self.assertEqual(out["invocations"], {"developer": 1, "reviewer": 1})

    def test_i_policy_document_and_agent_command_are_data(self):
        task = self.supervisor.create(self.spec)
        with self.assertRaises(PolicyViolation):
            allow_path(".git/config", task["spec"])
        self.spec["fixtures"]["developer"][0]["tests_executed"] = ["/usr/bin/touch /tmp/ignored-by-supervisor"]
        out = self.run_task(State.ACCEPTED)
        self.assertEqual(len(out["decision"]["tests"]), 1)

    def test_j_same_provider_role_contexts_are_independent(self):
        self.run_task(State.ACCEPTED)
        task = self.run_task(State.ACCEPTED)
        events = [e["data"] for e in self.supervisor.store.history(task["id"]) if e["kind"] == "invocation"]
        self.assertEqual([e["provider"] for e in events], ["mock", "mock"])
        self.assertNotEqual(events[0]["context_sha"], events[1]["context_sha"])
        self.assertNotEqual(events[0]["workspace"], events[1]["workspace"])

    def test_illegal_transition_and_fingerprint(self):
        task = self.supervisor.create(self.spec)
        self.assertEqual(task["policy_sha"], fingerprint(task["snapshot"]))
        with self.assertRaisesRegex(ValueError, "illegal transition"):
            self.supervisor.store.transition(task, State.ACCEPTED, "untrusted claim")
        with self.assertRaises(PolicyViolation):
            allow_path("program.py/../protected.txt", task["spec"])

    def test_gate_hard_failure_dominates_approval(self):
        task = self.supervisor.create(self.spec)
        result = gate(task, {"passed": False}, [{"required": True, "passed": True}], APPROVE)
        self.assertEqual(result["verdict"], "REJECT")

    def test_failure_classification(self):
        fixtures = {
            "timed_out": {"fixture_status": "timed_out"},
            "auth_required": {"fixture_status": "auth_required"},
            "limit_reached": {"fixture_status": "limit_reached"},
            "invalid_response": "not JSON",
        }
        for expected, fault in fixtures.items():
            with self.subTest(fault=expected):
                self.spec["fixtures"]["reviewer"] = [fault]
                out = self.run_task(State.BLOCKED)
                self.assertIn(expected, out["stop_reason"])

    def test_invocation_budget(self):
        self.spec["budget"] = {"developer": 1}
        self.spec["fixtures"]["reviewer"] = [REQUEST_CHANGES]
        out = self.run_task(State.BLOCKED)
        self.assertIn("developer invocation budget", out["stop_reason"])

    def test_operator_cancel(self):
        task = self.supervisor.create(self.spec)
        self.supervisor.store.transition(task, State.PREFLIGHT, "started")
        self.supervisor.store.request_cancel(task["id"])
        out = self.supervisor.run(task["id"], resume=True)
        self.assertEqual(out["state"], State.CANCELLED)
        self.assertEqual(out["invocations"]["developer"], 0)

    def test_resource_block(self):
        task = self.supervisor.create(self.spec)
        for reason in ("root filesystem is below the Arena reserve", "expected writable project volume"):
            if self.supervisor.store.get(task["id"])["state"] != State.CREATED:
                task = self.supervisor.create(self.spec)
            with patch.object(Settings, "verify_execution_storage", side_effect=ResourceBlocked(reason)):
                out = self.supervisor.run(task["id"])
            self.assertEqual(out["state"], State.BLOCKED)
            self.assertIn("RESOURCE_BLOCKED", out["stop_reason"])

    def test_safe_crash_recovery_does_not_repeat_unknown_invocation(self):
        task = self.supervisor.create(self.spec)
        def crash(_task, _role, _attempt):
            raise KeyboardInterrupt
        self.supervisor.factories["mock"] = crash
        out = self.supervisor.run(task["id"])
        self.assertEqual(out["state"], State.INTERRUPTED)
        out = self.supervisor.run(task["id"], resume=True)
        self.assertEqual(out["state"], State.BLOCKED)
        self.assertEqual(out["invocations"]["developer"], 1)

    def test_readonly_namespace(self):
        probe = ("from pathlib import Path; import errno; "
                 "assert not Path('/root/.codex').exists(); "
                 "assert Path('/workspace/program.py').exists(); "
                 "Path('/tmp/isolated').write_text('ok'); "
                 "print('sandbox-ok')")
        self.spec["tests"].append({"argv": ["python3", "-c", probe], "evidence": "sandbox-ok"})
        neg = ("from pathlib import Path; "
               "Path('/workspace/program.py').write_text('no')")
        self.spec["tests"].append({"argv": ["python3", "-c", neg], "exit_code": 1})
        self.run_task(State.ACCEPTED)

    def test_reviewer_tampering_detected(self):
        def factory(task, role, number):
            if role == "developer":
                return FixtureRole(task["spec"]["fixtures"][role], number)
            class Fault:
                def run(self, request):
                    (request.workspace / "program.py").write_text("unexpected\n")
                    return FixtureRole([APPROVE], 1).run(request)
            return Fault()
        self.supervisor.factories["mock"] = factory
        out = self.run_task(State.BLOCKED)
        self.assertIn("reviewer changed", out["stop_reason"])

    def test_credential_response_does_not_create_candidate(self):
        token = "gh" + "p_" + "Z" * 24
        def factory(task, role, number):
            return FixtureRole([change(f"print({token!r})\n")], 1)
        self.supervisor.factories["mock"] = factory
        out = self.run_task(State.BLOCKED)
        self.assertIn("credential pattern", out["stop_reason"])
        self.assertIsNone(out["candidate"])
        self.assertNotIn(token, repr(self.supervisor.store.history(out["id"])))

    def test_cancel_race_cannot_mark_accepted(self):
        task = self.supervisor.create(self.spec)
        for state in (State.PREFLIGHT, State.DEVELOPING, State.DEVELOPED, State.VALIDATING, State.REVIEWING):
            task = self.supervisor.store.transition(task, state, "fixture")
        self.supervisor.store.request_cancel(task["id"])
        with self.assertRaises(Cancelled):
            self.supervisor.store.transition(task, State.ACCEPTED, "stale decision")

    def test_acceptance_rejects_missing_required_test(self):
        self.spec["tests"].append({"argv": ["python3", "--version"]})
        task = self.supervisor.create(self.spec)
        result = gate(task, {"passed": True}, [{"required": True, "passed": True}], APPROVE)
        self.assertIn("required test failed or missing", result["unresolved"])

    def test_real_provider_requires_role_specific_auth(self):
        self.spec.update(developer="codex", reviewer="copilot")
        out = self.run_task(State.BLOCKED)
        self.assertIn("AUTH_REQUIRED: developer/codex", out["stop_reason"])
        self.assertIn("AUTH_REQUIRED: reviewer/copilot", out["stop_reason"])
        self.assertEqual(out["invocations"], {"developer": 0, "reviewer": 0})

    def test_resume_after_recoverable_auth_block(self):
        self.spec.update(developer="codex", reviewer="copilot")
        out = self.run_task(State.BLOCKED)
        self.supervisor.factories.update(codex=Supervisor.fixture, copilot=Supervisor.fixture)
        out = self.supervisor.run(out["id"], resume=True)
        self.assertEqual(out["state"], State.ACCEPTED, out.get("stop_reason"))
        self.assertEqual(out["invocations"], {"developer": 1, "reviewer": 1})

    def test_completed_invalid_review_can_retry_fenced_json_without_rebuilding(self):
        import json
        self.spec["fixtures"]["reviewer"] = [
            "not JSON", "```json\n" + json.dumps(APPROVE) + "\n```",
        ]
        out = self.run_task(State.BLOCKED)
        candidate = out["candidate"]
        again = self.supervisor.run(out["id"], resume=True)
        self.assertEqual(again["state"], State.ACCEPTED, again.get("stop_reason"))
        self.assertEqual(again["invocations"], {"developer": 1, "reviewer": 2})
        self.assertEqual(again["candidate"], candidate)

    def test_authorized_deadline_preserves_history_and_budget(self):
        task = self.supervisor.create(self.spec)
        started = time.time() - 3700
        task = self.supervisor.store.transition(task, State.PREFLIGHT, "fixture", started_at=started)
        task = self.supervisor.store.save(task, "fixture_budget", {}, invocations={"developer": 1, "reviewer": 1})
        task = self.supervisor.store.transition(task, State.BLOCKED, "task wall time exhausted",
                                                stop_reason="task wall time exhausted", resume_state=State.PREFLIGHT)
        before = self.supervisor.store.history(task["id"])
        updated = self.supervisor.store.extend_deadline(task, 3600, "test authorization", authorized=True)
        event = updated["deadline_extension"]
        self.assertEqual(event["original_deadline"], started + 3600)
        self.assertEqual(event["previous_deadline"], event["original_deadline"])
        self.assertEqual(event["new_deadline"], event["authorized_at"] + 3600)
        self.assertEqual(event["blocked_transition_sha"], before[-1]["digest"])
        self.assertEqual(updated["invocations"], {"developer": 1, "reviewer": 1})
        self.assertEqual(updated["spec"]["budget"], task["spec"]["budget"])
        self.assertEqual(updated["created_at"], task["created_at"])
        self.assertEqual(updated["started_at"], started)
        self.assertEqual(self.supervisor.store.history(task["id"])[:-1], before)
        self.assertEqual(self.supervisor.store.effective_deadline(updated), event["new_deadline"])

    def test_deadline_extension_requires_authorization_and_safe_checkpoint(self):
        task = self.supervisor.create(self.spec)
        with self.assertRaisesRegex(ValueError, "explicit operator"):
            self.supervisor.store.extend_deadline(task, 3600, "test", authorized=False)
        with self.assertRaisesRegex(ValueError, "deadline-blocked"):
            self.supervisor.store.extend_deadline(task, 3600, "test", authorized=True)
        self.assertEqual(len(self.supervisor.store.history(task["id"])), 1)

    def test_deadline_resume_uses_existing_candidate_and_remaining_review(self):
        task = self.supervisor.create(self.spec)
        self.spec["fixtures"]["reviewer"] = [APPROVE]
        with patch.object(self.supervisor, "review", side_effect=KeyboardInterrupt):
            out = self.supervisor.run(task["id"])
        expected = out["candidate"]
        with patch("aiprojectsupervisor.supervision.engine.time.time", return_value=out["started_at"]+3700):
            out = self.supervisor.run(task["id"], resume=True)
            self.assertEqual(out["stop_reason"], "task wall time exhausted")
            self.supervisor.store.extend_deadline(out, 3600, "test approval", authorized=True)
            out = self.supervisor.run(task["id"], resume=True)
        self.assertEqual(out["state"], State.ACCEPTED, out.get("stop_reason"))
        self.assertEqual(out["candidate"], expected)
        self.assertEqual(out["invocations"], {"developer": 1, "reviewer": 1})

    def test_role_login_requires_interactive_terminal(self):
        with patch("sys.stdin.isatty", return_value=False):
            with self.assertRaisesRegex(ValueError, "foreground terminal"):
                login_role(self.settings, "codex", "developer")

    def test_role_cli_tool_surface_is_disabled(self):
        codex = ProposalCodex("codex", None, self.root, {}).invocation()
        copilot = ProposalCopilot("copilot", None, self.root, {}).invocation()
        self.assertIn("read-only", codex)
        self.assertIn("shell_tool", codex)
        self.assertIn("unified_exec", codex)
        self.assertIn("--available-tools=__supervisor_no_tools__", copilot)
        self.assertIn("--deny-tool=read,shell,write", copilot)
        self.assertNotIn("--allow-all", copilot)
        self.assertIn("AUTH_REQUIRED", auth_reason(self.settings, "copilot", "reviewer"))

    def test_mode_rename_and_binary_metadata(self):
        spec = validate_spec({**self.spec, "allowed_paths": ["program.py", "renamed.py", "data.bin"],
                              "allowed_operations": ["add", "modify", "rename"]})
        (self.source / "program.py").rename(self.source / "renamed.py")
        (self.source / "renamed.py").chmod(0o755)
        (self.source / "data.bin").write_bytes(b"\x00\x01")
        git(self.source, "add", "-A")
        rows = check_diff(self.source, self.baseline, spec)
        self.assertTrue(any(r["operation"] == "rename" and r["new_mode"] == "100755" for r in rows), rows)
        self.assertTrue(any(r["kind"] == "binary" for r in rows), rows)


if __name__ == "__main__":
    unittest.main()
