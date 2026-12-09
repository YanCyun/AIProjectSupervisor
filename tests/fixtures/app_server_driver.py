"""One bounded stdio conversation, launched only inside the synthetic sandbox."""
import json
import subprocess
import sys


def main():
    child = subprocess.Popen(sys.argv[1:], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             text=True, encoding="utf-8")
    try:
        def send(method, params=None, request_id=None):
            message = {"jsonrpc": "2.0", "method": method}
            if params is not None:
                message["params"] = params
            if request_id is not None:
                message["id"] = request_id
            child.stdin.write(json.dumps(message) + "\n")
            child.stdin.flush()

        def wait(predicate):
            for line in child.stdout:
                print(line, end="", flush=True)
                event = json.loads(line)
                if "error" in event or ("method" in event and "id" in event):
                    raise ValueError("RPC error or unexpected server request")
                if predicate(event):
                    return event
            raise ValueError("unexpected App Server EOF")

        def request(key, method, params):
            send(method, params, key)
            return wait(lambda event: event.get("id") == key)["result"]

        request(1, "initialize", {"clientInfo": {"name": "supervisor_poc", "version": "0.1.0"}})
        send("initialized")
        thread = request(2, "thread/start", {
            "cwd": "/workspace", "approvalPolicy": "never", "sandbox": "read-only", "ephemeral": True,
        })["thread"]["id"]
        turn = request(3, "turn/start", {
            "threadId": thread, "input": [{"type": "text", "text": "Run the synthetic workspace check.",
                                          "text_elements": []}],
            "outputSchema": {"type": "object", "properties": {"ok": {"const": True}},
                             "required": ["ok"], "additionalProperties": False},
        })["turn"]["id"]
        complete = wait(lambda event: event.get("method") == "turn/completed")["params"]
        if (complete["threadId"], complete["turn"]["id"], complete["turn"]["status"]) != (thread, turn, "completed"):
            raise ValueError("unexpected terminal turn")
        child.stdin.close()
        for line in child.stdout:
            print(line, end="", flush=True)
        return child.wait(timeout=3)
    finally:
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=3)


if __name__ == "__main__":
    sys.exit(main())
