import base64
import hashlib
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

from aiprojectsupervisor.supervision.egress import authority, read_header
from aiprojectsupervisor.supervision.policy import PolicyViolation
from aiprojectsupervisor.supervision.transport_stream import BUFFER_LIMIT, forward

VOLUME_RUNTIME = Path(__file__).resolve().parents[1] / ".runtime"


def read_exact(peer, length):
    data = bytearray()
    while len(data) < length:
        chunk = peer.recv(length - len(data))
        if not chunk:
            raise EOFError("fixture stream closed early")
        data.extend(chunk)
    return bytes(data)


def headers(peer):
    result = bytearray()
    while not result.endswith(b"\r\n\r\n") and len(result) < 4096:
        result.extend(read_exact(peer, 1))
    return bytes(result)


def frame(opcode, data, *, masked=False):
    key = b"\x01\x02\x03\x04" if masked else b""
    body = bytes(x ^ key[i % 4] for i, x in enumerate(data)) if masked else data
    return bytes([128 | opcode, (128 if masked else 0) | len(data)]) + key + body


class TransportStreamTests(unittest.TestCase):
    def pair(self):
        left, right = socket.socketpair()
        for peer in (left, right):
            self.addCleanup(peer.close)
            peer.settimeout(3)
        return left, right

    def start(self, left, right, seconds=4):
        cancel = threading.Event()
        results = []
        worker = threading.Thread(target=lambda: results.append(
            forward(left, right, time.monotonic() + seconds, cancel)), daemon=True)
        worker.start()
        self.addCleanup(worker.join, 5)
        self.addCleanup(cancel.set)
        return cancel, worker, results

    def test_fragmented_connect_preserves_buffered_bytes_and_rejects_malformed(self):
        left, right = self.pair()
        for part in (b"CONNECT chatgpt", b".com:443 HTTP/1.1\r\nH", b"ost: chatgpt.com\r\n\r\nfollowing"):
            left.sendall(part)
        self.assertEqual(authority(read_header(right, time.monotonic() + 2)), ("chatgpt.com", 443))
        self.assertEqual(read_exact(right, 9), b"following")
        for extra in (b"Host:a\r\nhost:b\r\n", b"NoColon\r\n", b"X:" + b"a"*8192 + b"\r\n"):
            left, right = self.pair()
            left.sendall(b"CONNECT chatgpt.com:443 HTTP/1.1\r\n" + extra + b"\r\n")
            with self.assertRaises(PolicyViolation):
                read_header(right, time.monotonic() + 2)

    def test_half_close_and_bidirectional_accounting(self):
        client, left = self.pair()
        right, server = self.pair()
        _, worker, results = self.start(left, right)
        client.sendall(b"request")
        client.shutdown(socket.SHUT_WR)
        self.assertEqual(read_exact(server, 7), b"request")
        self.assertEqual(server.recv(1), b"")
        server.sendall(b"late response")
        server.shutdown(socket.SHUT_WR)
        self.assertEqual(read_exact(client, 13), b"late response")
        self.assertEqual(client.recv(1), b"")
        worker.join(3)
        result, = results
        self.assertEqual(result["close_reason"], "BIDIRECTIONAL_EOF")
        self.assertEqual(result["close_initiator"], "CLIENT_EOF")
        for key, n in (("client_to_server", 7), ("server_to_client", 13)):
            stats = result[key]
            self.assertEqual((stats["bytes_read"], stats["bytes_written"], stats["bytes_unforwarded"]), (n, n, 0))
            self.assertIsNotNone(stats["write_shutdown"])
        self.assertNotIn("late response", str(result))

    def test_backpressure_keeps_reverse_direction_live_and_counts_unsent(self):
        client, left = self.pair()
        right, server = self.pair()
        right.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        cancel, worker, results = self.start(left, right)
        client.sendall(b"x" * BUFFER_LIMIT)
        server.sendall(b"reverse")
        self.assertEqual(read_exact(client, 7), b"reverse")
        cancel.set()
        worker.join(3)
        result, = results
        self.assertEqual(result["close_reason"], "SUPERVISOR_CANCELLED")
        stats = result["client_to_server"]
        self.assertGreater(stats["bytes_unforwarded"], 0)
        self.assertLessEqual(stats["bytes_buffered_at_stop"], BUFFER_LIMIT)
        self.assertEqual(stats["bytes_read"], stats["bytes_written"] + stats["bytes_unforwarded"])

    def test_local_tls_websocket_upgrade_ping_and_normal_close(self):
        with tempfile.TemporaryDirectory(dir=VOLUME_RUNTIME) as tmp:
            cert, key = Path(tmp)/"cert.pem", Path(tmp)/"key.pem"
            subprocess.run(["openssl", "req", "-x509", "-newkey", "ec",
                            "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "1",
                            "-subj", "/CN=fixture.invalid", "-addext", "subjectAltName=DNS:fixture.invalid",
                            "-keyout", str(key), "-out", str(cert)], check=True, timeout=4,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server_context.load_cert_chain(cert, key)
            client_context = ssl.create_default_context(cafile=str(cert))
            client, left = self.pair()
            right, server = self.pair()
            cancel, _, _ = self.start(left, right, seconds=8)
            errors = []
            ws_key = "dGhlIHNhbXBsZSBub25jZQ=="
            accept = base64.b64encode(hashlib.sha1((ws_key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest())

            def respond():
                try:
                    with server_context.wrap_socket(server, server_side=True) as secure:
                        self.assertIn(b"Upgrade: websocket", headers(secure))
                        secure.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                                       b"Connection: Upgrade\r\nSec-WebSocket-Accept: " + accept + b"\r\n\r\n")
                        self.assertEqual(read_exact(secure, 8), frame(9, b"hi", masked=True))
                        secure.sendall(frame(10, b"hi"))
                        self.assertEqual(read_exact(secure, 8), frame(8, b"\x03\xe8", masked=True))
                        secure.sendall(frame(8, b"\x03\xe8"))
                except Exception as exc:
                    errors.append(exc)

            thread = threading.Thread(target=respond, daemon=True)
            thread.start()
            try:
                with client_context.wrap_socket(client, server_hostname="fixture.invalid") as secure:
                    request = ("GET / HTTP/1.1\r\nHost: fixture.invalid\r\nUpgrade: websocket\r\n"
                               "Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
                               f"Sec-WebSocket-Key: {ws_key}\r\n\r\n").encode()
                    secure.sendall(request[:10])
                    secure.sendall(request[10:])
                    self.assertIn(b"Sec-WebSocket-Accept: " + accept, headers(secure))
                    time.sleep(0.05)
                    secure.sendall(frame(9, b"hi", masked=True))
                    self.assertEqual(read_exact(secure, 4), frame(10, b"hi"))
                    secure.sendall(frame(8, b"\x03\xe8", masked=True))
                    self.assertEqual(read_exact(secure, 4), frame(8, b"\x03\xe8"))
            finally:
                cancel.set()
                thread.join(4)
            self.assertFalse(thread.is_alive())
            self.assertFalse(errors, errors)

    def test_idle_uses_invocation_deadline_not_a_read_failure(self):
        _, left = self.pair()
        right, _ = self.pair()
        _, worker, results = self.start(left, right, seconds=0.15)
        worker.join(2)
        result, = results
        self.assertEqual(result["close_reason"], "INVOCATION_DEADLINE")
        self.assertEqual(result["close_initiator"], "UNKNOWN")
        self.assertIsNone(result["client_to_server"]["first_byte"])

    def test_controlled_connect_carries_verified_tls_and_websocket(self):
        import json
        from aiprojectsupervisor.process import Runner
        from aiprojectsupervisor.supervision.broker_runtime import with_egress
        from aiprojectsupervisor.supervision.egress import CodexEgressPolicy, endpoint
        from aiprojectsupervisor.supervision.sandbox import sandbox_argv
        from test_broker import CONFIG

        CONFIG.verify_execution_storage()
        with tempfile.TemporaryDirectory(dir=CONFIG.runtime) as name, socket.socket() as listener:
            root = Path(name)
            cert, key = root / "cert.pem", root / "key.pem"
            subprocess.run(["openssl", "req", "-x509", "-newkey", "ec",
                            "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "1",
                            "-subj", "/CN=fixture.invalid", "-addext", "subjectAltName=DNS:fixture.invalid",
                            "-keyout", str(key), "-out", str(cert)], check=True, timeout=4,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cert, key)
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(4)
            errors = []

            def serve_tls():
                try:
                    peer, _ = listener.accept()
                    with peer:
                        peer.settimeout(4)
                        with context.wrap_socket(peer, server_side=True) as tls:
                            request = headers(tls)
                            self.assertIn(b"Upgrade: websocket", request)
                            accept = base64.b64encode(hashlib.sha1(
                                b"dGhlIHNhbXBsZSBub25jZQ==258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
                            tls.sendall(b"HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\n"
                                        b"Upgrade: websocket\r\nSec-WebSocket-Accept: " + accept + b"\r\n\r\n")
                            self.assertEqual(read_exact(tls, 8), frame(9, b"hi", masked=True))
                            tls.sendall(frame(10, b"hi"))
                            self.assertEqual(read_exact(tls, 8), frame(8, b"\x03\xe8", masked=True))
                            tls.sendall(frame(8, b"\x03\xe8"))
                except Exception as exc:
                    errors.append(exc)

            script = r"""
import os, socket, ssl, urllib.parse
def exact(s, n):
    data = b""
    while len(data) < n:
        part = s.recv(n - len(data))
        if not part:
            raise EOFError()
        data += part
    return data
def header(s):
    data = b""
    while not data.endswith(b"\r\n\r\n") and len(data) < 4096:
        data += exact(s, 1)
    return data
proxy = urllib.parse.urlsplit(os.environ["HTTPS_PROXY"])
with socket.create_connection(("127.0.0.1", proxy.port), timeout=3) as sock:
    sock.sendall(b"CONNECT fixture.invalid:443 HTTP/1.1\r\n")
    sock.sendall(b"X-Private: SYNTHETIC-PRIVATE-MARKER\r\n\r\n")
    assert header(sock) == b"HTTP/1.1 200 Connection Established\r\n\r\n"
    ctx = ssl.create_default_context(cafile="/fixture-ca.pem")
    with ctx.wrap_socket(sock, server_hostname="fixture.invalid") as tls:
        tls.sendall(b"GET / HTTP/1.1\r\nHost: fixture.invalid\r\nUpgrade: websocket\r\n"
                    b"Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
                    b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n")
        response = header(tls)
        assert response.startswith(b"HTTP/1.1 101")
        assert b"Sec-WebSocket-Accept: s3pPLMBiTxaQ9kYGzzhZRbK+xOo=" in response
        tls.sendall(b"\x89\x82\x01\x02\x03\x04ik")
        assert exact(tls, 4) == b"\x8a\x02hi"
        tls.sendall(b"\x88\x82\x01\x02\x03\x04\x02\xea")
        assert exact(tls, 4) == b"\x88\x02\x03\xe8"
"""
            worker = threading.Thread(target=serve_tls, daemon=True)
            worker.start()
            empty = CONFIG.private_directory(root / "empty")
            scratch = CONFIG.private_directory(root / "tmp")
            address = listener.getsockname()
            policy = CodexEgressPolicy("fixture", "tls-websocket", "developer", 6)
            with endpoint(CONFIG, root / "egress", policy, fixture=lambda *_: address) as (path, _, _):
                wrapper = sandbox_argv(empty, scratch, ".")
                wrapper[-1:-1] = ["--ro-bind", str(cert), "/fixture-ca.pem"]
                argv, command = with_egress(CONFIG, wrapper, ["/usr/bin/python3", "-c", script], path)
                result = Runner(scratch, 8192, CONFIG.verify_execution_storage).run(
                    [*argv, *command], empty, {"PATH": "/usr/bin:/bin"}, 5)
            worker.join(5)
            self.assertEqual(result.code, 0, result.stderr)
            self.assertFalse(errors, errors)
            self.assertFalse(worker.is_alive())
            raw = (root / "egress/usage.jsonl").read_bytes()
            self.assertNotIn(b"SYNTHETIC-PRIVATE-MARKER", raw)
            records = [json.loads(line)["record"] for line in raw.splitlines()]
            terminal, = [r["transport"] for r in records if r["kind"] in {"connection_closed", "connection_interrupted"}]
            for direction in ("client_to_server", "server_to_client"):
                self.assertGreater(terminal[direction]["bytes_written"], 0)
                self.assertEqual(terminal[direction]["bytes_read"],
                                 terminal[direction]["bytes_written"] + terminal[direction]["bytes_unforwarded"])

    def test_upstream_tcp_reset_has_distinct_close_reason(self):
        import struct

        _, left = self.pair()
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(2)
            with socket.create_connection(listener.getsockname(), timeout=2) as right:
                server, _ = listener.accept()
                with server:
                    _, worker, results = self.start(left, right)
                    server.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                worker.join(3)
                result, = results
                self.assertEqual(result["close_reason"], "UPSTREAM_RESET")
                self.assertEqual(result["close_initiator"], "UNKNOWN")
