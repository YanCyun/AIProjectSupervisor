"""Synthetic reviewer event fixtures. All Provider transports are mocked."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiprojectsupervisor.agent import Result, Status
from aiprojectsupervisor.process import ProcessResult
from aiprojectsupervisor.settings import Settings
from aiprojectsupervisor.supervision.evidence import Vault, analyze, from_raw
from aiprojectsupervisor.supervision.engine import Supervisor
from aiprojectsupervisor.supervision.providers import ProposalCodex, ProposalCopilot, ProviderRole, role_auth_file
from aiprojectsupervisor.supervision.responses import Failure, ResponseError, copilot_envelope, decode, normalize
from aiprojectsupervisor.supervision.roles import RoleFailure, review_response
from aiprojectsupervisor.supervision.sandbox import gate
from aiprojectsupervisor.supervision.tasks import State
from aiprojectsupervisor.supervision.worktrees import git
from fixture_authorization import FixtureAuthorization

ROOT = Path(__file__).resolve().parents[1]
CONFIG = Settings.load(ROOT / "supervisor.toml", ROOT)
APPROVE = '{"verdict":"APPROVE","findings":[]}'
CHANGES = '{"verdict":"REQUEST_CHANGES","findings":[]}'


def event(kind, **data):
    return {"type": kind, "data": data}


def stream(*items):
    return ("\n".join(json.dumps(item) for item in items) + "\n").encode()


START = event("assistant.turn_start", turnId="turn")
END = event("assistant.turn_end", turnId="turn")


def completion(text):
    return stream(START, event("assistant.message", turnId="turn", messageId="m", content=text,
                               model="claude-fixture"), END)


class DecoderTests(unittest.TestCase):
    def assert_decode_error(self, wire, data, detail):
        with self.assertRaises(ResponseError) as exc:
            decode(wire, data)
        self.assertEqual(exc.exception.detail, detail)

    def test_native_schema_and_event_mode_capabilities(self):
        codex = ProposalCodex("codex", None, ROOT, {})
        copilot = ProposalCopilot("copilot", None, ROOT, {})
        self.assertIn("--output-schema", codex.invocation())
        self.assertIn("--json", codex.invocation())
        self.assertIn("--output-format=json", copilot.invocation())
        self.assertNotIn("--silent", copilot.invocation())

    def test_codex_envelope(self):
        payload = stream(
            {"type": "turn.started"},
            {"type": "item.completed", "item": {"id": "m", "type": "agent_message", "text": APPROVE}},
            {"type": "turn.completed"},
        )
        self.assertEqual(decode("codex", payload).text, APPROVE)
        self.assert_decode_error("codex", payload.splitlines()[0], Failure.INCOMPLETE_STREAM)

    def test_copilot_envelope_and_model(self):
        decoded = decode("copilot", completion(APPROVE))
        self.assertEqual(decoded.text, APPROVE)
        self.assertEqual(decoded.model, "claude-fixture")

    def test_delta_assembly_requires_bound_final_message(self):
        a = event("assistant.message_delta", messageId="m", deltaContent=APPROVE[:9])
        b = event("assistant.message_delta", messageId="m", deltaContent=APPROVE[9:])
        final = event("assistant.message", messageId="m", turnId="turn")
        self.assertEqual(decode("copilot", stream(START, a, b, final, END)).text, APPROVE)
        self.assert_decode_error("copilot", stream(START, a, b, END), Failure.INCOMPLETE_STREAM)

    def test_conflicting_deltas_are_ambiguous(self):
        delta = event("assistant.message_delta", messageId="m", deltaContent="else")
        final = event("assistant.message", messageId="m", content=APPROVE)
        self.assert_decode_error("copilot", stream(START, delta, final, END), Failure.AMBIGUOUS_RESPONSE)

    def test_duplicate_event_identity(self):
        msg = {**event("assistant.message", messageId="m", content=APPROVE), "id": "event"}
        self.assertEqual(decode("copilot", stream(START, msg, msg, END)).text, APPROVE)
        conflict = {**event("assistant.message", messageId="m", content=CHANGES), "id": "event"}
        self.assert_decode_error("copilot", stream(START, msg, conflict, END), Failure.AMBIGUOUS_RESPONSE)

    def test_multiple_final_messages_are_ambiguous(self):
        self.assert_decode_error("copilot", stream(
            START, event("assistant.message", messageId="m1", content=APPROVE),
            event("assistant.message", messageId="m2", content=CHANGES), END,
        ), Failure.AMBIGUOUS_RESPONSE)

    def test_incomplete_stream_and_missing_message(self):
        self.assert_decode_error("copilot", stream(START, END), Failure.FINAL_MESSAGE_MISSING)
        self.assert_decode_error("copilot", completion(APPROVE)[:-12], Failure.INCOMPLETE_STREAM)
        self.assert_decode_error("copilot", stream(START, event("session.idle", aborted=True)), Failure.INCOMPLETE_STREAM)

    def test_copilot_result_failure_vetoes_completed_turn(self):
        for terminal in ({"type": "result", "exitCode": 1}, event("result", exitCode=1),
                         event("session.task_complete", success=False)):
            self.assert_decode_error("copilot", completion(APPROVE) + stream(terminal),
                                     Failure.INCOMPLETE_STREAM)

    def test_provider_truncation_and_tool_events(self):
        self.assert_decode_error("copilot", stream(
            START, event("assistant.usage", finishReason="length"), END), Failure.OUTPUT_TRUNCATED)
        self.assert_decode_error("copilot", stream(
            START, event("tool.execution_start"), END), Failure.SEMANTIC_VALIDATION_FAILED)

    def test_fence_bom_and_crlf(self):
        text = "\ufeff \x60\x60\x60json\r\n" + APPROVE + "\r\n\x60\x60\x60 \r\n"
        self.assertEqual(normalize(text), {"verdict": "APPROVE", "findings": []})

    def test_multiple_json_duplicate_keys_and_incomplete_body(self):
        cases = [(APPROVE + CHANGES, Failure.AMBIGUOUS_RESPONSE),
                 ('{"verdict":"APPROVE","verdict":"BLOCKED","findings":[]}', Failure.AMBIGUOUS_RESPONSE),
                 (APPROVE[:-1], Failure.INVALID_JSON),
                 ("\x60\x60\x60json\n" + APPROVE + "\n\x60\x60\x60\nSynthetic prose", Failure.INVALID_JSON)]
        for text, detail in cases:
            with self.subTest(detail=detail), self.assertRaises(ResponseError) as exc:
                normalize(text)
            self.assertEqual(exc.exception.detail, detail)

    def test_missing_fields_and_invalid_enum(self):
        for text in ('{"findings":[]}', '{"verdict":"APPROVE"}', '{"verdict":"GREAT","findings":[]}',
                     '{"verdict":"APPROVE","findings":[{"severity":"FAKE"}]}'):
            with self.subTest(text=text), self.assertRaises(RoleFailure) as exc:
                review_response(Result("fixture", Status.SUCCEEDED, response=text), 4096)
            self.assertEqual(exc.exception.detail, Failure.SCHEMA_VALIDATION_FAILED)

    def test_semantically_invalid_finding_is_distinct(self):
        value = {"verdict": "APPROVE", "findings": [dict(
            id="F", category="correctness", file="../outside", description="synthetic", evidence="synthetic",
            expected="synthetic", fix="synthetic", requirement_id="R", severity="HIGH",
        )]}
        with self.assertRaises(RoleFailure) as exc:
            review_response(Result("fixture", Status.SUCCEEDED, response=json.dumps(value)), 4096)
        self.assertEqual(exc.exception.detail, Failure.SEMANTIC_VALIDATION_FAILED)


class EnvelopeCompatibilityTests(unittest.TestCase):
    @staticmethod
    def fenced(payload=APPROVE):
        return "```json\n" + payload + "\n```"

    def test_only_neutral_framing_can_be_ignored(self):
        message = "Here is the structured review:\n" + self.fenced() + "\nEnd of structured response."
        self.assertEqual(copilot_envelope(message)["verdict"], "APPROVE")
        with self.assertRaises(ResponseError):
            normalize(message)
        for text in ("Verdict: REQUEST_CHANGES.", "One additional high severity finding.", "Needs an extra test."):
            with self.subTest(text=text):
                with self.assertRaisesRegex(ResponseError, "AMBIGUOUS_RESPONSE"):
                    copilot_envelope(self.fenced() + "\n" + text)

    def test_sanitized_historical_evaluative_prose_stays_rejected(self):
        fixtures = json.loads((ROOT / "tests/fixtures/copilot_reviews_sanitized.json").read_text())
        self.assertEqual([x["historical_invocation"] for x in fixtures], [1, 2])
        for item in fixtures:
            with self.subTest(invocation=item["historical_invocation"]):
                with self.assertRaisesRegex(ResponseError, "AMBIGUOUS_RESPONSE"):
                    copilot_envelope(item["response"])

    def test_competing_json_and_incomplete_fences_rejected(self):
        for text in (self.fenced() + "\n" + self.fenced(CHANGES),
                     self.fenced() + "\n" + CHANGES):
            with self.subTest(text=text), self.assertRaisesRegex(ResponseError, "AMBIGUOUS_RESPONSE"):
                copilot_envelope(text)
        with self.assertRaisesRegex(ResponseError, "INVALID_JSON"):
            copilot_envelope(self.fenced()[:-3])

    def test_compatibility_does_not_override_invalid_schema_or_truncation(self):
        wrapped = "Here is the structured review:\n" + self.fenced('{"verdict":"APPROVE"}')
        result = Result("copilot", Status.SUCCEEDED, response=wrapped)
        meta, value = analyze("reviewer", result, 4096, bound_copilot=True)
        self.assertIsNone(value)
        self.assertEqual(meta["failure_detail"], Failure.SCHEMA_VALIDATION_FAILED)
        result = Result("copilot", Status.OUTPUT_LIMIT, response=self.fenced(), error=Failure.OUTPUT_TRUNCATED)
        meta, value = analyze("reviewer", result, 4096, bound_copilot=True)
        self.assertIsNone(value)
        self.assertEqual(meta["failure_detail"], Failure.OUTPUT_TRUNCATED)

    def test_codex_reviewer_role_storage_separate_from_developer(self):
        reviewer = role_auth_file(CONFIG, "codex", "reviewer")
        developer = role_auth_file(CONFIG, "codex", "developer")
        self.assertNotEqual(reviewer.parent, developer.parent)
        argv = ProposalCodex("codex", None, ROOT, {}).invocation()
        self.assertIn("read-only", argv)
        self.assertIn("--output-schema", argv)
        self.assertIn("--ephemeral", argv)


class ProviderCompatibilityE2E(unittest.TestCase):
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
        self.spec = {
            "project_id": "synthetic", "title": "reviewer event compatibility",
            "repository": str(self.src), "baseline": git(self.src, "rev-parse", "HEAD").decode().strip(),
            "requirements": ["R1: print 2"], "acceptance_criteria": ["Print 2"],
            "allowed_paths": ["demo.py"], "developer": "mock", "reviewer": "copilot",
            "tests": [{"argv": ["python3", "demo.py"], "evidence": "2"}], "budget": {"fix_rounds": 0},
            "fixtures": {"developer": [{
                "implementation_summary": "fixture", "changed_files": ["demo.py"], "tests_executed": [],
                "test_results": [], "known_limitations": [], "unresolved_issues": [], "candidate_commit": None,
                "completion_claim": True, "edits": [{"path": "demo.py", "content": "print(2)\n"}],
            }]},
        }

    def run_fixture(self, data, status=Status.SUCCEEDED, code=0, *, old_decoder=False):
        task = self.supervisor.create(self.spec)
        self.authorization.grant(task, "provider")

        def fake_provider(port, request, capture):
            raw = ProcessResult(status, .01, code, data)
            capture(raw)
            if old_decoder:
                return Result("copilot", Status.INVALID_RESPONSE, error=Failure.INVALID_JSON)
            result, port.model = from_raw("copilot", "copilot", raw)
            return result

        with (
            patch("aiprojectsupervisor.supervision.engine.auth_reason", return_value=None),
            patch.object(ProviderRole, "run", fake_provider),
        ):
            final = self.supervisor.run(task["id"])
        self.assertEqual(final["invocations"], {"developer": 1, "reviewer": 1})
        capture = next(e["data"] for e in self.supervisor.store.history(task["id"])
                       if e["kind"] == "raw_response" and e["data"]["role"] == "reviewer")
        return final, capture

    def test_a_approve_gate_uses_bound_output(self):
        task, capture = self.run_fixture(completion(APPROVE))
        self.assertEqual(task["state"], State.ACCEPTED, task.get("stop_reason"))
        self.assertEqual(capture["candidate"], task["candidate"])
        self.assertEqual(capture["policy_sha"], task["policy_sha"])
        self.assertEqual(capture["task_id"], task["id"])
        self.assertTrue(capture["raw_sha"])
        events = self.supervisor.store.history(task["id"])
        raw = next(e for e in events if e["data"] == capture)
        analysis = next(e for e in events if e["kind"] == "response_analysis" and e["data"]["role"] == "reviewer")
        self.assertLess(raw["seq"], analysis["seq"])
        self.assertIn(raw["digest"], task["decision"]["evidence_refs"])
        self.assertEqual(analysis["data"]["validation_result"], "passed")

    def test_b_request_changes(self):
        task, _ = self.run_fixture(completion(CHANGES))
        self.assertEqual(task["state"], State.REJECTED)
        self.assertEqual(task["decision"]["review"]["verdict"], "REQUEST_CHANGES")

    def test_c_markdown_fence(self):
        task, _ = self.run_fixture(completion("\x60\x60\x60json\n" + APPROVE + "\n\x60\x60\x60"))
        self.assertEqual(task["state"], State.ACCEPTED)

    def test_d_streaming_delta(self):
        raw = stream(START, event("assistant.message_delta", messageId="m", deltaContent=APPROVE[:7]),
                     event("assistant.message_delta", messageId="m", deltaContent=APPROVE[7:]),
                     event("assistant.message", messageId="m"), END)
        task, _ = self.run_fixture(raw)
        self.assertEqual(task["state"], State.ACCEPTED)

    def test_e_zero_exit_is_not_valid_json(self):
        task, _ = self.run_fixture(completion("Synthetic prose"))
        self.assertEqual(task["state"], State.BLOCKED)
        self.assertFalse(task.get("decision"))

    def test_f_truncation_and_h_incomplete_evidence(self):
        task, captured = self.run_fixture(completion(APPROVE)[:-6], Status.OUTPUT_LIMIT, -9)
        self.assertEqual(task["state"], State.BLOCKED)
        self.assertEqual(captured["truncation_status"], "output_limit")
        self.assertFalse(captured["output_complete"])
        with self.assertRaisesRegex(ResponseError, "EVIDENCE_INCOMPLETE"):
            self.supervisor.vault(task["id"]).reprocess(task, captured["invocation_id"])

    def test_g_reprocessing_and_i_budget_conservation(self):
        task, capture = self.run_fixture(completion(APPROVE), old_decoder=True)
        self.assertEqual(task["state"], State.BLOCKED)
        vault = self.supervisor.vault(task["id"])
        path = vault.folder / capture["file"]
        original = path.read_bytes()
        different = self.supervisor.create(self.spec)
        with self.assertRaisesRegex(ResponseError, "EVIDENCE_INCOMPLETE"):
            vault.reprocess(different, capture["invocation_id"])
        historical = self.supervisor.store.history(task["id"])
        event = vault.reprocess(task, capture["invocation_id"])
        self.assertEqual(event["verdict"], "APPROVE")
        self.assertEqual(len(event["original_analysis"]), 1)
        self.assertEqual(self.supervisor.store.get(task["id"])["state"], State.BLOCKED)
        self.assertEqual(self.supervisor.store.get(task["id"])["invocations"], task["invocations"])
        self.assertEqual(self.supervisor.store.history(task["id"])[:-1], historical)
        self.assertEqual(path.read_bytes(), original)
        path.write_bytes(original + b"\n")
        with self.assertRaisesRegex(ResponseError, "EVIDENCE_INCOMPLETE"):
            vault.reprocess(self.supervisor.store.get(task["id"]), capture["invocation_id"])

    def test_j_ambiguous_review(self):
        task, _ = self.run_fixture(completion(APPROVE + CHANGES))
        self.assertEqual(task["state"], State.BLOCKED)
        self.assertFalse(task.get("decision"))

    def test_k_approve_cannot_override_hard_rule(self):
        task, _ = self.run_fixture(completion(APPROVE))
        decision = gate(task, {"passed": False}, task["tests"], task["decision"]["review"])
        self.assertEqual(decision["verdict"], "REJECT")

    def test_compatible_framing_requires_matching_persisted_fingerprint(self):
        message = "Here is the structured review:\n" + EnvelopeCompatibilityTests.fenced()
        task, record = self.run_fixture(completion(message))
        self.assertEqual(task["state"], State.ACCEPTED, task.get("stop_reason"))
        loaded = self.supervisor.vault(task["id"])
        target = loaded.folder / record["file"]
        target.write_bytes(target.read_bytes() + b"\n")
        with self.assertRaisesRegex(ResponseError, "EVIDENCE_INCOMPLETE"):
            loaded.reprocess(task, record["invocation_id"])

        with patch.object(Vault, "load", side_effect=ResponseError(Failure.EVIDENCE_INCOMPLETE)):
            task, _ = self.run_fixture(completion(message))
        self.assertEqual(task["state"], State.BLOCKED)
        self.assertIsNone(task.get("decision"))

    def test_budget_and_deadline_extension_preserve_history_and_candidate(self):
        self.spec["budget"] = {"reviewer": 1, "fix_rounds": 1}
        task, _ = self.run_fixture(completion("invalid synthetic response"))
        self.assertEqual(task["state"], State.BLOCKED)
        store = self.supervisor.store
        history = store.history(task["id"])
        with self.assertRaisesRegex(ValueError, "explicit operator"):
            store.extend_reviewer_budget(task, "fixture", authorized=False)
        updated = store.extend_reviewer_budget(task, "fixture", authorized=True)
        self.assertEqual(updated["invocations"], task["invocations"])
        self.assertEqual(updated["spec"]["budget"], task["spec"]["budget"])
        self.assertEqual(store.invocation_limit(updated, "reviewer"), 2)
        self.assertEqual(store.invocation_limit(updated, "developer"), task["spec"]["budget"]["developer"])
        self.assertEqual(store.history(task["id"])[:-1], history)
        with self.assertRaisesRegex(ValueError, "additional reviewer call"):
            store.extend_reviewer_budget(updated, "fixture", authorized=True)
        updated = store.extend_deadline(updated, 3600, "fixture", authorized=True)
        self.assertEqual(updated["deadline_extension"]["previous_deadline"],
                         task["started_at"] + task["spec"]["budget"]["wall_seconds"])

        def fake_provider(port, request, capture):
            raw = ProcessResult(Status.SUCCEEDED, .01, 0, completion(CHANGES))
            capture(raw)
            result, port.model = from_raw("copilot", "copilot", raw)
            return result

        with (
            patch("aiprojectsupervisor.supervision.engine.auth_reason", return_value=None),
            patch.object(ProviderRole, "run", fake_provider),
        ):
            final = self.supervisor.run(task["id"], resume=True)
        self.assertEqual(final["state"], State.BLOCKED)
        self.assertEqual(final["decision"]["review"]["verdict"], "REQUEST_CHANGES")
        self.assertEqual(final["candidate"], task["candidate"])
        self.assertEqual(final["invocations"], {"developer": 1, "reviewer": 2})
        unchanged = self.supervisor.run(task["id"], resume=True)
        self.assertEqual(unchanged["invocations"], final["invocations"])

    def test_secret_is_not_written_or_disclosed(self):
        secret = "gh" + "o_" + "Z" * 36
        task, capture = self.run_fixture(completion(secret))
        self.assertEqual(capture["reason"], "suspected_secret")
        self.assertIsNone(capture["raw_sha"])
        self.assertIsNone(capture["file"])
        self.assertNotIn(secret, repr(self.supervisor.store.history(task["id"])))
        self.assertEqual(len(list(self.supervisor.vault(task["id"]).folder.iterdir())), 1)
