import json
import re
from pathlib import Path
from typing import Protocol

from ..agent import Request, Result, Status
from .policy import PolicyViolation, content_check, relative_path
from .tasks import canonical


class Role(Protocol):
    def run(self, request: Request) -> Result: ...


class RoleFailure(ValueError):
    def __init__(self, status: Status):
        self.status = status
        super().__init__(status.value)


class FixtureRole:
    """Trusted offline responses, selected by invocation number in task policy."""

    def __init__(self, answers: list, attempt: int):
        self.answers = answers
        self.attempt = attempt

    def run(self, request: Request) -> Result:
        try:
            answer = self.answers[self.attempt - 1]
        except IndexError:
            return Result("mock", Status.UNAVAILABLE)
        if isinstance(answer, dict) and "fixture_status" in answer:
            return Result("mock", Status(answer["fixture_status"]))
        if isinstance(answer, str):
            return Result("mock", Status.SUCCEEDED, response=answer)
        return Result("mock", Status.SUCCEEDED, response=canonical(answer).decode())


def body(result: Result, max_bytes: int, *, json_fence=False) -> dict:
    if result.status != Status.SUCCEEDED:
        raise RoleFailure(result.status)
    if not isinstance(result.response, str):
        raise RoleFailure(Status.INVALID_RESPONSE)
    data = result.response.encode()
    if len(data) > max_bytes:
        raise RoleFailure(Status.OUTPUT_LIMIT)
    content_check(data)
    if json_fence:
        # Accept a single complete JSON code block without any surrounding prose.
        fence = re.fullmatch(rb"```(?:json)?[ \t]*\r?\n(.+?)\r?\n```", data.strip(), re.DOTALL)
        if fence:
            data = fence[1]
    try:
        value = json.loads(data)
    except ValueError as exc:
        raise RoleFailure(Status.INVALID_RESPONSE) from exc
    if not isinstance(value, dict):
        raise RoleFailure(Status.INVALID_RESPONSE)
    return value


def developer_response(result: Result, max_bytes: int) -> dict:
    value = body(result, max_bytes)
    if (
        not isinstance(value.get("implementation_summary"), str)
        or type(value.get("completion_claim")) is not bool
        or not isinstance(value.get("edits"), list)
    ):
        raise RoleFailure(Status.INVALID_RESPONSE)
    for edit in value["edits"]:
        if not isinstance(edit, dict) or set(edit) != {"path", "content"} or not isinstance(edit["path"], str):
            raise RoleFailure(Status.INVALID_RESPONSE)
        relative_path(edit["path"])
        if edit["content"] is not None and not isinstance(edit["content"], str):
            raise RoleFailure(Status.INVALID_RESPONSE)
    for field in ("changed_files", "tests_executed", "test_results", "known_limitations", "unresolved_issues"):
        if not isinstance(value.get(field), list) or not all(isinstance(s, str) for s in value[field]):
            raise RoleFailure(Status.INVALID_RESPONSE)
    if value.get("candidate_commit") is not None:
        raise PolicyViolation("only the supervisor may create the candidate commit")
    return value


def review_response(result: Result, max_bytes: int) -> dict:
    value = body(result, max_bytes, json_fence=True)
    if value.get("verdict") not in {"APPROVE", "REQUEST_CHANGES", "BLOCKED", "INCONCLUSIVE"}:
        raise RoleFailure(Status.INVALID_RESPONSE)
    findings = value.get("findings")
    if not isinstance(findings, list):
        raise RoleFailure(Status.INVALID_RESPONSE)
    strings = {"id", "category", "file", "description", "evidence", "expected", "fix", "requirement_id"}
    ids = set()
    for finding in findings:
        if not isinstance(finding, dict) or any(
            not isinstance(finding.get(key), str) for key in strings
        ):
            raise RoleFailure(Status.INVALID_RESPONSE)
        if finding["id"] in ids or finding.get("severity") not in {"CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO"}:
            raise RoleFailure(Status.INVALID_RESPONSE)
        ids.add(finding["id"])
        if finding["file"]:
            relative_path(finding["file"])
        lines = finding.get("lines")
        if lines is not None and (
            not isinstance(lines, list) or len(lines) != 2 or any(type(n) is not int or n < 1 for n in lines)
            or lines[0] > lines[1]
        ):
            raise RoleFailure(Status.INVALID_RESPONSE)
    return {"verdict": value["verdict"], "findings": findings}


def request_for(role: str, task: dict, path: Path, timeout: float, context: dict) -> Request:
    spec = task["spec"]
    request = {
        "role": role, "requirements": spec["requirements"], "acceptance_criteria": spec["acceptance_criteria"],
        "allowed_paths": spec["allowed_paths"], "forbidden_paths": spec["forbidden_paths"],
        "allowed_operations": spec["allowed_operations"], "forbidden_operations": spec["forbidden_operations"],
        "baseline": spec["baseline"], "policy_sha": task["policy_sha"],
        "semantic_rules": spec["semantic_rules"], "policy_documents": task["snapshot"]["documents"], **context,
    }
    return Request(canonical(request).decode(), path, timeout)
