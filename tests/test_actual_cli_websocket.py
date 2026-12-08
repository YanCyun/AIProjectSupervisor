"""Actual pinned CLI WSS synthetic validation, without external networking."""
import base64
import contextlib
import hashlib
import io
import json
import os
import struct
import unittest
from pathlib import Path
from unittest.mock import patch

import test_broker_task as broker_task
from test_broker import CONFIG


class Buffer:
    def __init__(self, server, message, authorization):
        self.server = server
        self.path = "/v1/responses"
        request = json.dumps(message).encode()
        self.headers = {"authorization": authorization, "content-length": str(len(request))}
        self.rfile = io.BytesIO(request)
        self.wfile = io.BytesIO()

    def send_response(self, code):
        if code != 200:
            raise ValueError(f"fixture response {code}")

    def send_header(self, *_):
        pass

    def end_headers(self):
        pass


def read_frame(stream):
    prefix = stream.read(2)
    if len(prefix) != 2:
        raise EOFError
    opcode, spec = prefix
    length = spec & 127
    if length in (126, 127):
        length = int.from_bytes(stream.read(2 if length == 126 else 8), "big")
    if length > 2**20 or not spec & 128:
        raise ValueError("invalid synthetic client frame")
    mask = stream.read(4)
    data = stream.read(length)
    if len(data) != length:
        raise EOFError
    return opcode & 15, bytes(value ^ mask[n % 4] for n, value in enumerate(data))


def write_frame(stream, data, opcode=1):
    if len(data) < 126:
        header = bytes((128 | opcode, len(data)))
    elif len(data) < 65536:
        header = bytes((128 | opcode, 126)) + struct.pack("!H", len(data))
    else:
        header = bytes((128 | opcode, 127)) + struct.pack("!Q", len(data))
    stream.write(header + data)
    stream.flush()


class WebSocketSuccess(unittest.TestCase):
    def test_pinned_cli_completes_tools_over_wss(self):
        original = broker_task.controlled_fixture
        upgrades, turns, errors = [], [], []

        @contextlib.contextmanager
        def controlled(root, fault=None):
            with original(root, fault) as (destination, transport, server):
                respond = server.RequestHandlerClass.__mro__[1].respond

                def websocket(handler):
                    if handler.path != "/v1/responses" or handler.headers.get("Upgrade", "").lower() != "websocket":
                        return handler.send_error(400)
                    key = handler.headers["Sec-WebSocket-Key"]
                    challenge = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest())
                    handler.send_response(101)
                    handler.send_header("Upgrade", "websocket")
                    handler.send_header("Connection", "Upgrade")
                    handler.send_header("Sec-WebSocket-Accept", challenge.decode())
                    handler.end_headers()
                    handler.close_connection = True
                    handler.connection.settimeout(30)
                    upgrades.append(True)
                    history = []
                    try:
                        while True:
                            opcode, data = read_frame(handler.rfile)
                            if opcode == 8:
                                write_frame(handler.wfile, data, 8)
                                return
                            if opcode == 9:
                                write_frame(handler.wfile, data, 10)
                                continue
                            if opcode != 1:
                                raise ValueError(f"unexpected opcode {opcode}")
                            message = json.loads(data)
                            kind = message.pop("type", None)
                            if kind == "response.processed":
                                continue
                            if kind != "response.create":
                                raise ValueError(f"unexpected message kind {kind}")
                            if message.get("generate") is False:
                                write_frame(handler.wfile, json.dumps({"type": "response.completed",
                                    "response": {"id": "warmup", "status": "completed", "output": []}}).encode())
                                continue
                            if message.get("previous_response_id") and history:
                                message["input"] = history + message.get("input", [])
                            history = message.get("input", [])
                            adapter = Buffer(server, message, handler.headers.get("Authorization"))
                            respond(adapter)
                            for line in adapter.wfile.getvalue().splitlines():
                                if line.startswith(b"data: "):
                                    write_frame(handler.wfile, line[6:])
                            turns.append(True)
                    except (EOFError, BrokenPipeError, ConnectionResetError):
                        pass
                    except Exception as error:
                        errors.append((type(error).__name__, str(error)[:200]))

                def select_transport(wrapped, command, env):
                    wrapper, args, environment = transport(wrapped, command, env)
                    args = [arg.replace('wire_api="responses",', 'wire_api="responses",supports_websockets=true,')
                            if arg.startswith("model_providers.fixture=") else arg for arg in args]
                    return wrapper, [*args[:-1], "--enable", "responses_websockets_v2", args[-1]], environment

                with patch.object(server.RequestHandlerClass, "do_GET", websocket):
                    yield destination, select_transport, server
                self.assertEqual(len(server.observations), 12)

        with patch.object(broker_task, "controlled_fixture", controlled), \
                patch.dict(os.environ, {"AI_SUPERVISOR_OFFLINE_CAPTURE_DIR": ""}):
            broker_task.BrokerTaskTests("test_controlled_egress_via_actual_codex_task").debug()
        self.assertTrue(upgrades)
        self.assertEqual(len(turns), 12)
        self.assertFalse(errors)
        if requested := os.environ.get("AI_SUPERVISOR_OFFLINE_CAPTURE_DIR"):
            directory = CONFIG.private_directory(Path(requested))
            with (directory / "synthetic-websocket-success.json").open("x") as stream:
                os.fchmod(stream.fileno(), 0o600)
                json.dump({"upgrade_attempts": len(upgrades), "websocket_responses": len(turns),
                           "https_responses": 0, "test": self.id()}, stream)
