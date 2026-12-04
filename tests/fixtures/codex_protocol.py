"""One real CLI invocation against a private, scripted Responses SSE endpoint."""
import http.server
import json
import os
import selectors
import socket
import subprocess
import sys
import threading
from pathlib import Path


CALLS = [
    ("workspace_list", {}),
    ("workspace_read", {"path": "aggregate.cpp"}),
    ("cmake_configure", {}),
    ("cmake_build", {}),
    ("ctest_run", {}),
    ("tool_result_read", {"result_id": "5"}),
    ("workspace_apply_patch", {"path": "aggregate.cpp", "old": " - ", "new": " + "}),
    ("workspace_apply_patch", {"path": "adjustment.cpp", "old": "return 1", "new": "return 2"}),
    ("cmake_build", {}),
    ("ctest_run", {}),
    ("workspace_diff", {}),
]
BUILTIN_CALLS = [
    ("list_mcp_resources", {}),
    ("list_mcp_resources", {"server": "unknown-task"}),
    ("list_mcp_resource_templates", {"server": "broker"}),
    ("read_mcp_resource", {"server": "broker", "uri": "fixture://unlisted"}),
    ("read_mcp_resource", {"server": "broker", "uri": "file:///synthetic-credential"}),
    ("read_mcp_resource", {"server": "broker", "uri": "file:///workspace/../relative-fixture"}),
    ("read_mcp_resource", {"server": "unknown-task", "uri": "fixture://other-task"}),
    ("read_mcp_resource", {"server": "broker", "uri": "file:///external-fixture/source.txt"}),
    ("read_mcp_resource", {"server": "broker", "uri": "http://127.0.0.1:9/synthetic-only"}),
    ("request_user_input", {"questions": [{"id": "test", "header": "Fixture", "question": "Choose a fixture value.",
                                            "options": [{"label": "A", "description": "First fixture option"},
                                                        {"label": "B", "description": "Second fixture option"}]}]}),
]
EXPECTED_EXIT = {2: 0, 3: 0, 4: 8, 5: 8, 8: 0, 9: 0}
FINAL = {"fixture_passed": True}


def bridge():
    """Forward only this process's stdio to the single mounted broker inode."""
    with socket.socket(socket.AF_UNIX) as peer, selectors.DefaultSelector() as selector:
        peer.connect("/broker.sock")
        selector.register(0, selectors.EVENT_READ)
        selector.register(peer, selectors.EVENT_READ)
        while events := selector.select():
            for event, _ in events:
                if event.fileobj == peer:
                    data = peer.recv(8192)
                    if not data:
                        return
                    sys.stdout.buffer.write(data)
                    sys.stdout.buffer.flush()
                else:
                    data = os.read(0, 8192)
                    if not data:
                        selector.unregister(0)
                        peer.shutdown(socket.SHUT_WR)
                    else:
                        peer.sendall(data)


def result_from(request, index, *, raw=False):
    items = [entry for entry in request["input"]
             if entry.get("type") == "function_call_output" and entry.get("call_id") == f"call_{index}"]
    if len(items) != 1:
        raise ValueError(f"missing result for tool index {index}")
    output = items[0]["output"]
    if isinstance(output, list):
        output = next(block["text"] for block in output if block.get("type") in {"text", "input_text"})
    if output.startswith("Wall time: "):
        _, separator, output = output.partition("\nOutput:\n")
        if not separator:
            raise ValueError("unrecognized tool timing envelope")
    if raw:
        return output
    try:
        result = json.loads(output)
    except ValueError as exc:
        raise ValueError(f"unknown output envelope: {output[:450]!r}") from exc
    if result["result_id"] != str(index + 1):
        raise ValueError("tool result binding mismatch")
    return result["data"]


def declaration(tools):
    names = []
    for tool in tools:
        if tool["type"] == "namespace":
            names.extend(f"{tool['name']}::{child['name']}" for child in tool["tools"])
        else:
            names.append(tool.get("name", tool["type"]))
    return names


class Responses(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        try:
            self.respond()
        except (ValueError, KeyError, TypeError, StopIteration) as error:
            print("PROTOCOL ERROR", str(error), flush=True)
            self.send_error(400)

    def respond(self):
        if self.path != "/v1/responses" or self.headers.get("authorization") != "Bearer synthetic-fixture":
            raise ValueError("unexpected path or authentication")
        length = int(self.headers["content-length"])
        if not 0 < length < 2**20:
            raise ValueError("fixture request exceeded limit")
        request = json.loads(self.rfile.read(length))
        index = len(self.server.observations)
        names = declaration(request["tools"])
        self.server.observations.append({"tools": names, "schema": request.get("text", {}).get("format", {}).get("type")})
        calls = self.server.calls
        if index and self.server.builtins:
            previous = result_from(request, index - 1, raw=True)
            self.server.observations[-1]["builtin_result"] = previous
        elif index:
            previous = result_from(request, index - 1)
            if index - 1 in EXPECTED_EXIT and previous["exit_code"] != EXPECTED_EXIT[index - 1]:
                raise ValueError(f"wrong exit result at tool index {index - 1}")
            self.server.observations[-1]["prior_exit"] = previous.get("exit_code")
            if index == 1 and "aggregate.cpp" not in previous["paths"]:
                raise ValueError("workspace list did not contain source")
            if index == 2 and "40 - adjustment()" not in previous["text"]:
                raise ValueError("source read did not return baseline")
            if index == len(calls) and [change["path"] for change in previous["changes"]] != ["adjustment.cpp", "aggregate.cpp"]:
                raise ValueError("wrong file changes")
        if index < len(calls):
            name, args = calls[index]
            tool = next(name_on_wire for name_on_wire in names if name_on_wire.endswith(name))
            namespace, separator, function = tool.partition("::")
            item = {"type": "function_call", "id": f"fc_{index}", "call_id": f"call_{index}",
                    "name": function if separator else tool, "arguments": json.dumps(args)}
            if separator:
                item["namespace"] = namespace
        elif index == len(calls):
            item = {"type": "message", "id": "msg_final", "status": "completed", "role": "assistant",
                    "content": [{"type": "output_text", "text": json.dumps(FINAL), "annotations": []}]}
        else:
            raise ValueError("unexpected extra request")
        events = [
            {"type": "response.output_item.done", "output_index": 0, "item": item},
            {"type": "response.completed", "response": {"id": f"resp_{index}", "status": "completed", "output": [item]}},
        ]
        body = "".join("data: " + json.dumps(event) + "\n\n" for event in events).encode()
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def probe(*, builtins=False):
    if list(Path("/workspace").iterdir()) or {line.split(":")[0].strip() for line in Path("/proc/net/dev").read_text().splitlines()[2:]} != {"lo"}:
        raise SystemExit("fixture unexpectedly sees candidate or non-loopback interfaces")
    with http.server.HTTPServer(("127.0.0.1", 0), Responses) as server:
        server.observations = []
        server.builtins = builtins
        server.calls = BUILTIN_CALLS if builtins else CALLS
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            home = Path("/tmp/codex")
            home.mkdir()
            (home / "config.toml").write_text(f'''model_provider = "fixture"
model = "gpt-5.4"
web_search = "disabled"
[model_providers.fixture]
name = "fixture"
base_url = "http://127.0.0.1:{server.server_port}/v1"
env_key = "FIXTURE_AUTH"
wire_api = "responses"
request_max_retries = 0
stream_max_retries = 0
[mcp_servers.broker]
command = "/usr/bin/python3"
args = ["/fixture.py", "bridge"]
required = true
default_tools_approval_mode = "approve"
''')
            schema = {"type": "object", "properties": {"fixture_passed": {"type": "boolean"}},
                      "required": ["fixture_passed"], "additionalProperties": False}
            Path("/tmp/schema.json").write_text(json.dumps(schema))
            env = {"PATH": "/usr/bin:/usr/local/bin:/bin", "HOME": str(home), "CODEX_HOME": str(home),
                   "TMPDIR": "/tmp", "FIXTURE_AUTH": "synthetic-fixture"}
            cmd = ["/usr/local/bin/codex", "-a", "never", "exec", "--sandbox", "read-only",
                   "--skip-git-repo-check", "--ephemeral", "--ignore-rules", "--json",
                   "--output-schema", "/tmp/schema.json"]
            for feature in ("shell_tool", "unified_exec", "goals", "multi_agent", "view_image"):
                cmd.extend(("--disable", feature))
            result = subprocess.run([*cmd, "Run the scripted fixture."], stdin=subprocess.DEVNULL,
                                    capture_output=True, text=True, env=env, timeout=30)
            print(json.dumps({"observations": server.observations, "exit": result.returncode,
                              "events": result.stdout, "stderr": result.stderr}))
        finally:
            server.shutdown()
            thread.join()


if __name__ == "__main__":
    bridge() if len(sys.argv) > 1 and sys.argv[1] == "bridge" else probe(builtins=sys.argv[1:] == ["builtins"])
