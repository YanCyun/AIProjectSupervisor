"""Offline stdio MCP broker. Only a Supervisor-owned process may construct a session."""
import hashlib
import json
import os
import stat
import tempfile
import time
from pathlib import Path

from ..process import Runner
from .arena import check_provider_window
from .policy import PolicyViolation, allow_operation, allow_path, content_check, relative_path
from .tasks import canonical, fingerprint
from .tools import cmake_distribution, run_action, tool_plan

MAX_FRAME = 65536
MAX_TEXT = 16384
PROTOCOL = "2024-11-05"
ARGUMENTS = {
    "workspace_list": (), "workspace_read": ("path",), "workspace_search": ("needle",),
    "workspace_write": ("path", "text"), "workspace_apply_patch": ("path", "old", "new"),
    "workspace_diff": (), "cmake_configure": (), "cmake_build": (), "ctest_run": (),
    "tool_result_read": ("result_id",), "task_status": (),
}
BUILD = {
    "cmake_configure": ["cmake", "-S", "/workspace", "-B", "/tmp/build",
                        "-G", "Unix Makefiles", "-DCMAKE_CXX_COMPILER=/usr/bin/g++"],
    "cmake_build": ["cmake", "--build", "/tmp/build", "--parallel", "1"],
    "ctest_run": ["ctest", "--test-dir", "/tmp/build", "--output-on-failure"],
}


def catalog():
    return [{
        "name": name, "description": name.replace("_", " "),
        "inputSchema": {"type": "object", "additionalProperties": False, "required": list(fields),
                        "properties": {field: {"type": "string", "maxLength": MAX_TEXT} for field in fields}},
        "outputSchema": {"type": "object", "required": ["result_id", "data"], "additionalProperties": False,
                         "properties": {"result_id": {"type": "string"}, "data": {"type": "object"}}},
    } for name, fields in ARGUMENTS.items()]


class Broker:
    def __init__(self, *, settings, task_id, invocation_id, policy_sha, policy, workspace, scratch,
                 evidence, guard):
        self.guard = guard
        self.settings = settings
        self.workspace = settings.private_directory(settings.workspace(workspace))
        self.scratch = settings.private_directory(scratch)
        settings.verify_execution_storage()
        evidence_parent = settings.private_directory(evidence.parent)
        paths = (self.workspace, self.scratch, evidence_parent)
        if any(a.is_relative_to(b) for a in paths for b in paths if a != b) or len(set(paths)) != 3:
            raise PolicyViolation("broker directories must be disjoint")
        if any(path.stat().st_mode & 0o077 for path in paths):
            raise PolicyViolation("broker directories must be private")
        info = self.workspace.stat()
        self.workspace_id = [info.st_dev, info.st_ino]
        self.binding = {"task": task_id, "invocation": invocation_id, "policy_sha": policy_sha,
                        "workspace_identity": self.workspace_id}
        self.policy = json.loads(canonical(policy))
        self.limit = self.policy.get("tool_call_limit", 40)
        if type(self.limit) is not int or not 1 <= self.limit <= 40:
            raise PolicyViolation("invalid broker call limit")
        if any(self.scratch.iterdir()):
            raise PolicyViolation("worker scratch must start empty")
        self.guard()
        check_provider_window()
        self.baseline = self.snapshot()
        self.expected_workspace = self.baseline
        self.results = {}
        self.sequence = 0
        self.ready = 0
        self.request_ids = set()
        self.side_effect_requests = set()
        self.failed = False
        self.endpoint_used = False
        self.evidence = evidence
        fd = os.open(evidence, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600)
        os.close(fd)
        self.record({"phase": "session", "baseline_sha": fingerprint(self.baseline),
                     "policy_payload_sha": fingerprint(self.policy)})

    def verify(self):
        self.guard()
        check_provider_window()
        for path in (self.workspace, self.scratch, self.evidence.parent):
            if path.resolve() != path or path.stat().st_mode & 0o077:
                raise PolicyViolation("broker directory no longer private")
            self.settings.verify_volume(path)
        info = self.workspace.stat()
        if self.workspace.resolve() != self.workspace or [info.st_dev, info.st_ino] != self.workspace_id:
            raise PolicyViolation("workspace identity changed")

    def snapshot(self):
        files = {}
        for directory, dirs, names in os.walk(self.workspace):
            for name in sorted(dirs + names):
                path = Path(directory) / name
                rel = path.relative_to(self.workspace).as_posix()
                relative_path(rel)
                info = path.lstat()
                if ".git" in path.relative_to(self.workspace).parts or (
                    not stat.S_ISDIR(info.st_mode) and
                    (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1)
                ):
                    raise PolicyViolation("unsupported workspace entry")
                if info.st_dev != self.workspace_id[0]:
                    raise PolicyViolation("workspace device changed")
                if stat.S_ISREG(info.st_mode):
                    if len(rel.encode()) > 512 or info.st_size > MAX_TEXT or len(files) >= 128:
                        raise PolicyViolation("workspace exceeds fixture limits")
                    content = path.read_bytes()
                    if content_check(content) != "text":
                        raise PolicyViolation("workspace requires UTF-8 files")
                    files[rel] = fingerprint(content.decode())
        return files

    def record(self, payload):
        record = {"binding": self.binding, **payload}
        fd = os.open(self.evidence, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW)
        with os.fdopen(fd, "ab") as log:
            log.write(canonical({"record": record, "sha256": fingerprint(record)}) + b"\n")
            log.flush()
            os.fsync(log.fileno())

    def call(self, request_id, name, args):
        if self.failed or self.sequence >= self.limit:
            self.failed = True
            raise PolicyViolation("broker unavailable or call budget exhausted")
        self.sequence += 1
        identifier = str(self.sequence)
        start = time.time()
        self.verify()
        before = self.snapshot()
        if before != self.expected_workspace:
            self.failed = True
            raise PolicyViolation("workspace changed outside this broker session")
        self.record({"phase": "started", "request_id": request_id, "result_id": identifier,
                     "tool": name if name in ARGUMENTS else "unknown", "start": start,
                     "arguments_sha": fingerprint(args)})
        try:
            if name not in ARGUMENTS or not isinstance(args, dict) or set(args) != set(ARGUMENTS[name]):
                raise PolicyViolation("tool or argument schema denied")
            for value in args.values():
                if not isinstance(value, str) or not value or len(value.encode()) > MAX_TEXT:
                    raise PolicyViolation("invalid argument size")
                content_check(value.encode())
            if name in BUILD or name in {"workspace_write", "workspace_apply_patch"}:
                # A reissued model tool call can have a fresh MCP RPC ID. Edits
                # are never repeated verbatim. Builds may run on a new tree.
                operation = fingerprint([name, args, before if name in BUILD else None])
                if operation in self.side_effect_requests:
                    self.failed = True
                    raise PolicyViolation("ambiguous replay of a side-effecting tool")
                self.side_effect_requests.add(operation)
            data = self.execute(name, args, before)
            after = self.snapshot()
            if len(canonical(data)) > MAX_FRAME // 2:
                raise PolicyViolation("tool response exceeds output budget")
        except PolicyViolation:
            self.record({"phase": "denied", "result_id": identifier, "end": time.time()})
            raise
        except BaseException:
            self.failed = True
            raise
        metadata = {k: v for k, v in data.items() if k not in {"stdout", "stderr"}} if name in BUILD else {}
        self.record({"phase": "finished", "result_id": identifier, "output_sha": fingerprint(data),
                     "end": time.time(), "execution": metadata,
                     "changes": {key: after.get(key) for key in before.keys() | after.keys()
                                 if before.get(key) != after.get(key)}})
        self.expected_workspace = after
        self.results[identifier] = data
        return {"result_id": identifier, "data": data}

    def execute(self, name, args, before):
        if name == "task_status":
            return {"remaining_calls": self.limit - self.sequence}
        if name == "tool_result_read":
            if args["result_id"] not in self.results:
                raise PolicyViolation("unknown prior tool result")
            return self.results[args["result_id"]]
        if name == "workspace_list":
            return {"paths": sorted(before)}
        if name == "workspace_diff":
            return {"changes": [{"path": p, "before_sha": self.baseline.get(p), "after_sha": before.get(p)}
                                for p in sorted(before.keys() | self.baseline.keys())
                                if self.baseline.get(p) != before.get(p)]}
        if name == "workspace_search":
            return {"paths": [p for p in sorted(before)
                              if args["needle"] in (self.workspace / p).read_text()]}
        if name in BUILD:
            if cmake_distribution(self.settings.runtime) is None:
                raise PolicyViolation("Volume-local CMake is required")
            action = tool_plan([{"argv": BUILD[name]}])[0]
            runner = Runner(self.scratch, MAX_TEXT // 2, self.verify)
            binary, result = run_action(action, self.workspace, self.scratch, runner, self.settings.runtime)
            content_check(result.stdout)
            content_check(result.stderr)
            return {"argv": [binary, *action["argv"][1:]], "worker": "bubblewrap",
                    "status": result.status, "exit_code": result.code, "elapsed": result.elapsed,
                    "stdout_sha": hashlib.sha256(result.stdout).hexdigest(),
                    "stderr_sha": hashlib.sha256(result.stderr).hexdigest(),
                    "stdout": result.stdout.decode(errors="replace"), "stderr": result.stderr.decode(errors="replace")}
        path = relative_path(args["path"])
        if path not in before:
            raise PolicyViolation("only existing ordinary workspace files are supported")
        target = self.workspace / path
        original = target.read_text()
        if name == "workspace_read":
            return {"text": original}
        allow_path(path, self.policy)
        allow_operation("modify", self.policy)
        text = args.get("text")
        if name == "workspace_apply_patch":
            if original.count(args["old"]) != 1:
                raise PolicyViolation("patch context must match exactly once")
            text = original.replace(args["old"], args["new"], 1)
        if len(text.encode()) > MAX_TEXT or content_check(text.encode()) != "text":
            raise PolicyViolation("invalid updated file")
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as pending:
            temp = Path(pending.name)
            try:
                pending.write(text.encode())
                pending.flush()
                os.fchmod(pending.fileno(), target.stat().st_mode & 0o777)
                os.fsync(pending.fileno())
                os.replace(temp, target)
                directory = os.open(target.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            finally:
                temp.unlink(missing_ok=True)
        return {"path": path, "sha": fingerprint(text)}


def strict_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise PolicyViolation("duplicate JSON object field")
        result[key] = value
    return result


def serve(session: Broker, incoming, outgoing):
    """Serve a single caller on inherited pipes. The caller cannot select its session."""
    while (line := incoming.readline(MAX_FRAME + 1)):
        if len(line) > MAX_FRAME or not line.endswith(b"\n"):
            return
        identifier = None
        try:
            request = json.loads(line, object_pairs_hook=strict_object)
            if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
                return
            if set(request) - {"jsonrpc", "id", "method", "params"}:
                return
            method = request.get("method")
            raw_id = request.get("id")
            params = request.get("params", {})
            if not isinstance(params, dict):
                raise PolicyViolation("invalid protocol parameters")
            # MCP transports may attach progress metadata; it never enters authorization.
            params = {key: value for key, value in params.items() if key != "_meta"}
            if raw_id is None:
                if method == "notifications/initialized" and session.ready == 1 and not params:
                    session.ready = 2
                    continue
                return
            if type(raw_id) is not int or not 0 <= raw_id < 2**53:
                return
            identifier = raw_id
            if identifier in session.request_ids:
                session.failed = True
                return
            if len(session.request_ids) >= session.limit + 8:
                return
            session.request_ids.add(identifier)
            if method == "server/discover":
                response = {"error": {"code": -32601, "message": "method not found"}}
                outgoing.write(canonical({"jsonrpc": "2.0", "id": identifier, **response}) + b"\n")
                outgoing.flush()
                continue
            if method == "initialize" and session.ready == 0:
                session.ready = 1
                result = {"protocolVersion": PROTOCOL, "capabilities": {"tools": {}},
                          "serverInfo": {"name": "aiprojectsupervisor", "version": "0.3"}}
            elif method == "tools/list" and session.ready == 2 and not params:
                result = {"tools": catalog()}
            elif method == "tools/call" and session.ready == 2 and isinstance(params, dict) and set(params) == {"name", "arguments"} and isinstance(params["name"], str):
                payload = session.call(identifier, params["name"], params["arguments"])
                result = {"structuredContent": payload,
                          "content": [{"type": "text", "text": canonical(payload).decode()}]}
            else:
                raise PolicyViolation("unsupported request")
            response = {"result": result}
        except (ValueError, TypeError):
            response = {"error": {"code": -32602, "message": "request denied"}}
        outgoing.write(canonical({"jsonrpc": "2.0", "id": identifier, **response}) + b"\n")
        outgoing.flush()
