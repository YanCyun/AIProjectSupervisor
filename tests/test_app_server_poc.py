"""Exploratory synthetic App Server protocol and model-facing capability capture."""
import copy
import hashlib
import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from aiprojectsupervisor.process import Runner
from aiprojectsupervisor.supervision import runtime_ca
from aiprojectsupervisor.supervision.broker import Broker
from aiprojectsupervisor.supervision.broker_ipc import broker_endpoint, reconcile_journal
from aiprojectsupervisor.supervision.broker_runtime import broker_provider_argv, with_egress
from aiprojectsupervisor.supervision.codex_runtime import SANDBOX_EXECUTABLE, pinned_install
from aiprojectsupervisor.supervision.egress import CodexEgressPolicy, endpoint
from aiprojectsupervisor.supervision.responses import JSON
from aiprojectsupervisor.supervision.tasks import fingerprint
from test_broker import CONFIG, ROOT
from test_broker_task import controlled_fixture


def respond(handler):
    from codex_protocol import declaration, result_from

    if (handler.path != "/v1/responses"
            or handler.headers.get("Authorization") != "Bearer synthetic-fixture"):
        raise ValueError("unexpected synthetic path")
    length = int(handler.headers["Content-Length"])
    if not 0 < length < 2**20:
        raise ValueError("unexpected synthetic request size")
    request = json.loads(handler.rfile.read(length))
    names = declaration(request["tools"])
    index = len(handler.server.observations)
    handler.server.observations.append({"tools": names, "schema": request.get("text", {}).get("format")})
    if index == 0:
        tool = next(name for name in names if name.endswith("workspace_list"))
        namespace, separator, name = tool.partition("::")
        call = {"type": "function_call", "id": "fc_0", "call_id": "call_0",
                "name": name if separator else tool, "arguments": "{}"}
        if separator:
            call["namespace"] = namespace
        items = [message("commentary", "Checking the synthetic workspace."), call]
    elif index == 1:
        if "fixture.txt" not in result_from(request, 0)["paths"]:
            raise ValueError("MCP feedback mismatch")
        items = [message("final_answer", '{"ok":true}')]
        if handler.server.omit_phase:
            items[0].pop("phase")
    else:
        raise ValueError("unexpected extra request")
    events = [{"type": "response.output_item.done", "output_index": i, "item": item}
              for i, item in enumerate(items)]
    events.append({"type": "response.completed",
                   "response": {"id": f"resp_{index}", "status": "completed", "output": items}})
    body = "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def message(phase, content):
    return {"type": "message", "id": f"message_{phase}", "status": "completed", "role": "assistant", "phase": phase,
            "content": [{"type": "output_text", "text": content, "annotations": []}]}


def fixture_result(events, *, exit_code, raw_sha, expected_sha):
    """Check only the observed synthetic contract. This is not a production decoder."""
    if exit_code or raw_sha != expected_sha:
        raise ValueError("exit status or raw evidence mismatch")
    responses = {event["id"]: event["result"] for event in events if "id" in event}
    thread = responses[2]["thread"]["id"]
    turn = responses[3]["turn"]["id"]
    active = {}
    finished = set()
    started = completed = False
    finals = []
    for event in events:
        method = event.get("method")
        if method not in {"turn/started", "turn/completed", "item/started", "item/completed"}:
            continue
        data = event["params"]
        if completed or data["threadId"] != thread:
            raise ValueError("thread or terminal ordering mismatch")
        if method.startswith("turn/"):
            if data["turn"]["id"] != turn:
                raise ValueError("turn mismatch")
            if method == "turn/started" and not started and data["turn"]["status"] == "inProgress":
                started = True
            elif method == "turn/completed" and started and not active and data["turn"]["status"] == "completed":
                completed = True
            else:
                raise ValueError("invalid turn lifecycle")
            continue
        if not started or data["turnId"] != turn:
            raise ValueError("item outside matching turn")
        item = data["item"]
        key = item["id"]
        identity = (item["type"], item.get("phase"))
        if key in finished:
            raise ValueError("duplicate final or item")
        if method == "item/started":
            if key in active:
                raise ValueError("duplicate item start")
            active[key] = identity
            continue
        if active.pop(key, None) != identity:
            raise ValueError("item identity conflict")
        finished.add(key)
        if item["type"] == "agentMessage":
            if item.get("phase") not in {"commentary", "partial_answer", "final_answer"}:
                raise ValueError("missing or unsupported phase")
            if item["phase"] == "final_answer":
                finals.append(item["text"])
    if not completed or len(finals) != 1:
        raise ValueError("missing terminal turn or unique final")
    result = JSON.decode(finals[0])
    if not isinstance(result, dict) or set(result) != {"ok"} or result["ok"] is not True:
        raise ValueError("synthetic schema mismatch")
    return result


def event_digest(events):
    return hashlib.sha256(json.dumps(events).encode()).hexdigest()


class AppServerProtocolPoC(unittest.TestCase):
    def test_pinned_cli_phase_and_mcp_feedback(self):
        self.run_probe(omit_phase=False)

    def test_pinned_cli_missing_phase_refused(self):
        self.run_probe(omit_phase=True)

    def run_probe(self, *, omit_phase):
        CONFIG.verify_execution_storage()
        base = CONFIG.private_directory(CONFIG.runtime / "workspaces")
        with tempfile.TemporaryDirectory(dir=base) as directory:
            self.probe(Path(directory), omit_phase=omit_phase)

    def probe(self, root, *, omit_phase):
        workspace = CONFIG.private_directory(root / "candidate")
        empty = CONFIG.private_directory(root / "empty")
        tmp = CONFIG.private_directory(root / "tmp")
        runner = CONFIG.private_directory(root / "runner")
        (workspace / "fixture.txt").write_text("synthetic\n")
        (tmp / "home").mkdir()
        (tmp / "codex").mkdir()
        policy = {"allowed_paths": ["fixture.txt"], "allowed_operations": ["modify"],
                  "forbidden_paths": [], "forbidden_operations": []}
        broker = Broker(settings=CONFIG, task_id="app-server-synthetic", invocation_id="poc",
                        policy_sha=fingerprint(policy), policy=policy, workspace=workspace,
                        scratch=root / "worker", evidence=root / "evidence" / "tools.jsonl",
                        guard=CONFIG.verify_execution_storage)
        install = pinned_install(CONFIG)
        with ExitStack() as stack:
            destination, _, server = stack.enter_context(controlled_fixture(root))
            server.omit_phase = omit_phase
            stack.enter_context(patch.object(server.RequestHandlerClass, "respond", respond))
            sock, errors = stack.enter_context(broker_endpoint(broker, root / "ipc", 30, require_mounted_peer=True))
            wrapper = broker_provider_argv(CONFIG, empty, tmp, sock, inference_network=False)
            wrapper[-1:-1] = ["--ro-bind", str(install), "/provider", "--ro-bind",
                              str(ROOT / "tests/fixtures/app_server_driver.py"), "/driver.py"]
            ca = root / "test-ca.pem"
            env = {**runtime_ca.DEVELOPER_ENV, "CODEX_HOME": "/tmp/codex", "FIXTURE_AUTH": "synthetic-fixture"}
            with patch.object(runtime_ca, "CA_SOURCE", ca), \
                    patch.object(runtime_ca, "CA_SHA256", hashlib.sha256(ca.read_bytes()).hexdigest()):
                wrapper, env = runtime_ca.mount_runtime_ca(wrapper, env)
            egress, _, _ = stack.enter_context(endpoint(CONFIG, root / "egress",
                CodexEgressPolicy("app-server-synthetic", "poc", "developer", 30, task_policy_sha=fingerprint(policy)),
                fixture=destination))
            cli = [SANDBOX_EXECUTABLE, "app-server", "--listen", "stdio://"]
            for name in ("shell_tool", "unified_exec", "goals", "multi_agent", "view_image"):
                cli.extend(["--disable", name])
            for setting in (
                'model_provider="fixture"', 'model="gpt-5.4"', 'web_search="disabled"',
                'model_providers.fixture={name="fixture",base_url="https://fixture.invalid/v1",'
                'env_key="FIXTURE_AUTH",wire_api="responses",request_max_retries=0,stream_max_retries=0}',
                'mcp_servers={broker={command="/usr/bin/python3",args=["/broker-bridge.py"],required=true,'
                'default_tools_approval_mode="approve",enabled_tools=["workspace_list"]}}',
            ):
                cli.extend(["-c", setting])
            wrapper, command = with_egress(CONFIG, wrapper, ["/usr/bin/python3", "/driver.py", *cli], egress)
            result = Runner(runner, 256 * 1024, CONFIG.verify_execution_storage).run(
                [*wrapper, *command], empty, env, 25)
        if os.getenv("CAPTURE_APP_SERVER_POC"):
            capture = CONFIG.private_directory(root.parent / ("app-server-poc-unphased" if omit_phase
                                                               else "app-server-poc"))
            for name, data in (("app-server.jsonl", result.stdout), ("stderr.log", result.stderr),
                               ("tools.json", json.dumps(server.observations).encode()),
                               ("broker.jsonl", broker.evidence.read_bytes() if broker.evidence.exists() else b"")):
                with (capture / name).open("wb") as stream:
                    os.fchmod(stream.fileno(), 0o600)
                    stream.write(data)
        self.assertEqual(result.code, 0, (result.stderr, result.stdout[-3500:]))
        self.assertFalse(errors)
        self.assertFalse(sock.exists())
        self.assertFalse(egress.exists())
        self.assertEqual(reconcile_journal(broker.evidence, broker.binding), "CLOSED")
        self.assertEqual(broker.sequence, 1)
        self.assertEqual(len(server.observations), 2)
        expected_tools = {"mcp__broker::workspace_list", "list_mcp_resources", "list_mcp_resource_templates",
                          "read_mcp_resource", "request_user_input"}
        for observation in server.observations:
            self.assertEqual(observation["schema"]["type"], "json_schema")
            self.assertTrue(observation["schema"]["strict"])
            self.assertEqual(set(observation["tools"]), expected_tools)
        events = [json.loads(line) for line in result.stdout.splitlines()]
        items = [event["params"]["item"] for event in events if event.get("method") == "item/completed"]
        messages = [(item.get("phase"), item["text"]) for item in items if item["type"] == "agentMessage"]
        final_phase = None if omit_phase else "final_answer"
        self.assertEqual(messages, [("commentary", "Checking the synthetic workspace."), (final_phase, '{"ok":true}')])
        self.assertEqual(sum(item["type"] == "mcpToolCall" for item in items), 1)

        if omit_phase:
            digest = hashlib.sha256(result.stdout).hexdigest()
            with self.assertRaisesRegex(ValueError, "missing or unsupported phase"):
                fixture_result(events, exit_code=0, raw_sha=digest, expected_sha=digest)
        else:
            self.exercise_acceptance_matrix(events, result.stdout)

    def exercise_acceptance_matrix(self, events, raw):
        raw_sha = hashlib.sha256(raw).hexdigest()
        self.assertEqual(fixture_result(events, exit_code=0, raw_sha=raw_sha, expected_sha=raw_sha), {"ok": True})
        for exit_code, expected in ((1, raw_sha), (0, "0" * 64)):
            with self.assertRaises(ValueError):
                fixture_result(events, exit_code=exit_code, raw_sha=raw_sha, expected_sha=expected)
        with self.assertRaises(ValueError):
            json.loads((raw.rstrip()[:-1]).splitlines()[-1])
        final_indices = [i for i, event in enumerate(events)
                         if event.get("params", {}).get("item", {}).get("phase") == "final_answer"]
        first, last = final_indices
        terminal = next(i for i, event in enumerate(events) if event.get("method") == "turn/completed")

        for mode in ("missing phase", "multiple finals", "invalid schema", "duplicate final",
                     "item conflict", "missing terminal", "wrong turn", "failed", "interrupted"):
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                trial = copy.deepcopy(events)
                item = trial[last]["params"]["item"]
                if mode == "missing phase":
                    trial[first]["params"]["item"].pop("phase")
                    item.pop("phase")
                elif mode == "multiple finals":
                    other = copy.deepcopy(trial[first:last + 1])
                    for event in other:
                        event["params"]["item"]["id"] += "_other"
                    trial[last + 1:last + 1] = other
                elif mode == "invalid schema":
                    item["text"] = '{"ok": "true"}'
                elif mode == "duplicate final":
                    trial.insert(last, trial[last])
                elif mode == "item conflict":
                    item["id"] = "unpaired-item"
                elif mode == "missing terminal":
                    del trial[terminal]
                elif mode == "wrong turn":
                    trial[terminal]["params"]["turn"]["id"] = "wrong-turn"
                else:
                    trial[terminal]["params"]["turn"]["status"] = mode
                digest = event_digest(trial)
                fixture_result(trial, exit_code=0, raw_sha=digest, expected_sha=digest)

        trial = copy.deepcopy(events)
        extra = copy.deepcopy(trial[first:last + 1])
        for event in extra:
            item = event["params"]["item"]
            item.update(phase="commentary", id="a-second-comment", text="Second commentary.")
        trial[first:first] = extra
        digest = event_digest(trial)
        self.assertEqual(fixture_result(trial, exit_code=0, raw_sha=digest, expected_sha=digest), {"ok": True})
