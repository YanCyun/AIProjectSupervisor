"""Protected capture and audit-bound offline reprocessing of provider output."""
import base64
import hashlib
import json
import os
import re
import stat
import time
from dataclasses import replace
from pathlib import Path

from ..adapters import failure_status
from ..agent import Result, Status
from ..process import ProcessResult
from ..settings import Settings
from .policy import PolicyViolation, SECRET
from .responses import (COPILOT_ENVELOPE_VERSION, DECODER_VERSION, SCHEMA_VERSION, Failure, ResponseError,
                        copilot_envelope, decode, normalize)
from .roles import RoleFailure, developer_response, review_response
from .tasks import Store, canonical, fingerprint

EXTRA_SECRET = re.compile(
    rb"(?i)authorization[\s\"']*:[\s\"']*bearer\s+\S+|"
    rb"(?:refresh[_-]?token|client[_-]?secret|credential)\s*[:=]\s*[\"'][^\"'\r\n]{12,}"
)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def suspect_output(data: bytes, known: tuple[bytes, ...] = ()) -> bool:
    return bool(SECRET.search(data) or EXTRA_SECRET.search(data) or any(value in data for value in known))


def from_raw(provider: str, wire: str, raw: ProcessResult) -> tuple[Result, str | None]:
    if raw.status != Status.SUCCEEDED or raw.code != 0:
        status = raw.status
        if status in {Status.FAILED, Status.SUCCEEDED}:
            status = failure_status(raw.stdout + b"\n" + raw.stderr)
        diagnostics = raw.stderr + b"\n" + raw.stdout
        detail = {
            Status.OUTPUT_LIMIT: Failure.OUTPUT_TRUNCATED,
            Status.TIMED_OUT: Failure.INCOMPLETE_STREAM,
        }.get(status, Failure.TRANSPORT_ERROR)
        if status == Status.AUTH_REQUIRED and re.search(rb"token.{0,30}expir|credential.{0,30}expir", diagnostics, re.I):
            detail = "AUTH_EXPIRED"
        if status == Status.LIMIT_REACHED:
            detail = "QUOTA_EXHAUSTED" if re.search(rb"quota|usage limit|insufficient credits", diagnostics, re.I) else "RATE_LIMITED"
        return Result(provider, status, raw.elapsed, raw.code, error=detail), None
    try:
        message = decode(wire, raw.stdout)
    except ResponseError as error:
        return Result(provider, Status.INVALID_RESPONSE, raw.elapsed, raw.code, error=error.detail), None
    return Result(provider, Status.SUCCEEDED, raw.elapsed, raw.code, response=message.text), message.model


def analyze(role: str, result: Result, max_bytes: int, *, bound_copilot=False) -> tuple[dict, dict | None]:
    analysis = {"decoder_version": DECODER_VERSION, "normalized_sha": None,
                "stream_complete": result.status == Status.SUCCEEDED,
                "parsing_result": "not_completed", "validation_result": "not_run"}
    if result.status == Status.SUCCEEDED and isinstance(result.response, str):
        try:
            value = normalize(result.response)
            analysis["normalized_sha"] = fingerprint(value)
            analysis["parsing_result"] = "passed"
        except ResponseError as error:
            analysis["parsing_result"] = error.detail
            if bound_copilot and role == "reviewer" and result.agent == "copilot":
                try:
                    value = copilot_envelope(result.response)
                except ResponseError as compatibility_error:
                    if compatibility_error.detail != Failure.INVALID_JSON:
                        analysis["parsing_result"] = compatibility_error.detail
                        analysis["failure_detail"] = compatibility_error.detail
                        return analysis, None
                else:
                    analysis["normalized_sha"] = fingerprint(value)
                    analysis["parsing_result"] = "passed"
                    analysis["compatibility_envelope"] = COPILOT_ENVELOPE_VERSION
                    result = replace(result, response=canonical(value).decode())
    parse = review_response if role == "reviewer" else developer_response
    try:
        value = parse(result, max_bytes)
    except RoleFailure as error:
        analysis["failure_detail"] = error.detail or error.status
        if analysis["parsing_result"] == "passed":
            analysis["validation_result"] = "failed"
        return analysis, None
    except PolicyViolation:
        analysis["failure_detail"] = Failure.SEMANTIC_VALIDATION_FAILED
        analysis["validation_result"] = "failed"
        return analysis, None
    analysis["validation_result"] = "passed"
    return analysis, value


class Vault:
    def __init__(self, settings: Settings, store: Store, folder: Path):
        self.settings = settings
        self.store = store
        self.folder = folder

    @staticmethod
    def _filename(invocation_id: str) -> str:
        if not isinstance(invocation_id, str) or not re.fullmatch(r"[a-f0-9]{32}", invocation_id):
            raise ResponseError(Failure.EVIDENCE_INCOMPLETE)
        return f"{invocation_id}.json"

    def capture(self, task: dict, binding: dict, raw: ProcessResult | None,
                known: tuple[bytes, ...] = ()) -> tuple[dict, dict]:
        name = self._filename(binding["invocation_id"])
        event = {
            **binding, "ended_at": time.time(), "raw_sha": None, "file": None,
            "exit_code": raw.code if raw else None,
            "capture_status": raw.status if raw else "interrupted",
            "cli_version_verified": bool(raw and binding["cli_version"]),
            "output_complete": bool(raw and raw.status == Status.SUCCEEDED and raw.code == 0),
            "truncation_status": (
                "output_limit" if raw and raw.status == Status.OUTPUT_LIMIT
                else "none_observed" if raw and raw.status == Status.SUCCEEDED else "unknown"
            ),
        }
        if raw is None:
            event["reason"] = "interrupted_or_no_transport"
        elif suspect_output(raw.stdout, known) or suspect_output(raw.stderr, known):
            event["reason"] = "suspected_secret"
            event["output_complete"] = False
        else:
            folder = self.settings.private_directory(self.folder)
            if folder.stat().st_mode & 0o077:
                raise PolicyViolation("response evidence directory must be owner-only")
            data = canonical({
                "stdout": base64.b64encode(raw.stdout).decode("ascii"),
                "stderr": base64.b64encode(raw.stderr).decode("ascii"),
                "elapsed_seconds": raw.elapsed,
            })
            event.update(file=name, raw_sha=sha(data), stdout_sha=sha(raw.stdout), stderr_sha=sha(raw.stderr))
            used = sum(p.lstat().st_size for p in folder.iterdir())
            used += sum(len(canonical(x["data"])) for x in self.store.history(task["id"]))
            if used + len(data) + len(canonical(event)) > task["spec"]["budget"]["evidence_bytes"]:
                event.update(file=None, raw_sha=None, output_complete=False, reason="evidence_budget")
            else:
                descriptor = os.open(folder / name, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600)
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                descriptor = os.open(folder, os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
        if event["file"] is None:
            event["failure_detail"] = Failure.EVIDENCE_INCOMPLETE
        return self.store.save(task, "raw_response", event), event

    def load(self, task: dict, invocation_id: str) -> tuple[dict, ProcessResult]:
        name = self._filename(invocation_id)
        matches = {}
        for entry in self.store.history(task["id"]):
            if entry["kind"] not in {"invocation", "raw_response"}:
                continue
            if entry["data"].get("invocation_id") != invocation_id:
                continue
            if entry["kind"] in matches or entry["digest"] != fingerprint(entry["data"]):
                raise ResponseError(Failure.EVIDENCE_INCOMPLETE)
            matches[entry["kind"]] = entry
        if set(matches) != {"invocation", "raw_response"}:
            raise ResponseError(Failure.EVIDENCE_INCOMPLETE)
        invocation, capture = (matches[key] for key in ("invocation", "raw_response"))
        first, raw = invocation["data"], capture["data"]
        # The time and binding precede any provider execution or decoder step.
        if (
            invocation["seq"] >= capture["seq"]
            or any(raw.get(key) != value for key, value in first.items())
            or raw.get("task_id") != task["id"]
            or raw.get("policy_sha") != task["policy_sha"]
            or raw.get("baseline") != task["spec"]["baseline"]
            or raw.get("role") not in {"developer", "reviewer"}
            or raw.get("provider") not in task["spec"].get("routing", {}).get(raw["role"], {}).get(
                "providers", [task["spec"][raw["role"]]])
            or not raw.get("prompt_sha")
            or raw.get("file") != name or not raw.get("output_complete") or raw.get("exit_code") != 0
            or raw.get("truncation_status") != "none_observed"
        ):
            raise ResponseError(Failure.EVIDENCE_INCOMPLETE)
        if raw["provider"] != task["spec"][raw["role"]] and not any(
            an["kind"] == "provider_fallback" and an["seq"] < invocation["seq"]
            and an["data"].get("role") == raw["role"] and an["data"].get("to") == raw["provider"]
            and an["data"].get("policy_sha") == task["policy_sha"] and an["digest"] == fingerprint(an["data"])
            for an in self.store.history(task["id"])
        ):
            raise ResponseError(Failure.EVIDENCE_INCOMPLETE)
        if raw["role"] == "reviewer" and (not raw.get("candidate") or raw["candidate"] != task["candidate"]):
            raise ResponseError(Failure.EVIDENCE_INCOMPLETE)
        if self.folder.resolve() != self.folder:
            raise ResponseError(Failure.EVIDENCE_INCOMPLETE)
        try:
            self.settings.verify_volume(self.folder)
            if self.folder.stat().st_mode & 0o077:
                raise ResponseError(Failure.EVIDENCE_INCOMPLETE)
            fd = os.open(self.folder / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                        or info.st_nlink != 1 or info.st_mode & 0o077):
                    raise ResponseError(Failure.EVIDENCE_INCOMPLETE)
                limit = task["spec"]["budget"]["evidence_bytes"]
                data = stream.read(limit + 1)
            if len(data) > limit or sha(data) != raw["raw_sha"]:
                raise ResponseError(Failure.EVIDENCE_INCOMPLETE)
            payload = json.loads(data)
            stdout, stderr = (base64.b64decode(payload[key], validate=True) for key in ("stdout", "stderr"))
            if sha(stdout) != raw["stdout_sha"] or sha(stderr) != raw["stderr_sha"]:
                raise ResponseError(Failure.EVIDENCE_INCOMPLETE)
            if suspect_output(stdout) or suspect_output(stderr):
                raise ResponseError(Failure.EVIDENCE_INCOMPLETE)
            process = ProcessResult(Status.SUCCEEDED, payload["elapsed_seconds"], 0, stdout, stderr)
        except (OSError, KeyError, TypeError, ValueError) as error:
            raise ResponseError(Failure.EVIDENCE_INCOMPLETE) from error
        return raw, process

    def reprocess(self, task: dict, invocation_id: str) -> dict:
        raw, process = self.load(task, invocation_id)
        result, model = from_raw(raw["provider"], raw["wire_format"], process)
        analysis, value = analyze(raw["role"], result, self.settings.output_limit,
                                  bound_copilot=raw["wire_format"] == "copilot")
        prior_analyses = [
            event for event in self.store.history(task["id"])
            if event["kind"] == "response_analysis" and event["data"].get("invocation_id") == invocation_id
        ]
        if any(event["digest"] != fingerprint(event["data"]) or event["data"].get("failure_detail") in {
            Failure.OUTPUT_TRUNCATED, Failure.INCOMPLETE_STREAM,
        } for event in prior_analyses):
            raise ResponseError(Failure.EVIDENCE_INCOMPLETE)
        previous = [event["digest"] for event in prior_analyses]
        event = {
            **analysis, "invocation_id": invocation_id, "raw_sha": raw["raw_sha"],
            "original_decoder_version": raw["decoder_version"], "original_analysis": previous,
            "schema_version": SCHEMA_VERSION,
            "reprocessed_at": time.time(), "model": model,
            "verdict": value.get("verdict") if value is not None else None,
        }
        self.store.save(task, "response_reprocessed", event)
        return event
