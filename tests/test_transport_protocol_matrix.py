"""Loopback-free generic TLS and HTTP streaming across the production relay."""
import http.client
import queue
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

from aiprojectsupervisor.supervision.transport_stream import forward
from test_broker import CONFIG


class TLSStreamMatrixTests(unittest.TestCase):
    def setUp(self):
        CONFIG.verify_execution_storage()
        fixture = tempfile.TemporaryDirectory(dir=CONFIG.runtime)
        self.addCleanup(fixture.cleanup)
        self.cert, key = Path(fixture.name) / "cert.pem", Path(fixture.name) / "key.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec",
                        "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "1",
                        "-subj", "/CN=fixture.invalid", "-addext", "subjectAltName=DNS:fixture.invalid",
                        "-keyout", str(key), "-out", str(self.cert)], check=True, timeout=4,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.server_context.load_cert_chain(self.cert, key)
        self.cancel = threading.Event()
        self.errors = queue.Queue()

    def tunnel(self, serve):
        client, ingress = socket.socketpair()
        upstream, server = socket.socketpair()
        for peer in (client, ingress, upstream, server):
            peer.settimeout(4)
            self.addCleanup(peer.close)
        self.terminal = []
        def relay_bytes():
            with ingress, upstream:
                self.terminal.append(forward(ingress, upstream, time.monotonic() + 8, self.cancel))

        relay = threading.Thread(target=relay_bytes, daemon=True)

        def respond():
            try:
                with self.server_context.wrap_socket(server, server_side=True) as tls:
                    serve(tls)
            except Exception as exc:
                self.errors.put(exc)

        origin = threading.Thread(target=respond, daemon=True)
        for thread in (relay, origin):
            thread.start()
            self.addCleanup(thread.join, 5)
        self.addCleanup(self.cancel.set)
        return client, origin, relay

    def reject_certificate(self, hostname, *, trust):
        client, origin, _ = self.tunnel(lambda _: self.fail("TLS validation unexpectedly succeeded"))
        context = ssl.create_default_context(cafile=str(self.cert)) if trust else ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        with context.wrap_socket(client, server_hostname=hostname, do_handshake_on_connect=False) as tls:
            with self.assertRaises(ssl.SSLCertVerificationError) as error:
                tls.do_handshake()
        self.cancel.set()
        origin.join(5)
        self.assertFalse(origin.is_alive())
        self.assertIsInstance(self.errors.get_nowait(), ssl.SSLError)
        return error.exception.verify_code

    def test_tls_rejects_untrusted_certificate(self):
        self.assertEqual(self.reject_certificate("fixture.invalid", trust=False), 18)

    def test_tls_rejects_mismatched_hostname(self):
        self.assertEqual(self.reject_certificate("wrong.invalid", trust=True), 62)

    def test_chunked_sse_survives_idle_and_reuses_transport(self):
        first_chunk = b"data: first\n\n"
        last_chunk = b"data: second\n\n"
        paused = threading.Event()
        resume = threading.Event()
        self.addCleanup(resume.set)

        def serve(tls):
            with tls.makefile("rb") as stream:
                self.assertEqual(stream.readline(), b"GET /first HTTP/1.1\r\n")
                self.assertEqual(stream.readline(), b"\r\n")
                tls.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                            b"Transfer-Encoding: chunked\r\n\r\n")
                tls.sendall(f"{len(first_chunk):x}\r\n".encode() + first_chunk + b"\r\n")
                paused.set()
                if not resume.wait(3):
                    raise TimeoutError("SSE fixture did not resume")
                tls.sendall(f"{len(last_chunk):x}\r\n".encode() + last_chunk + b"\r\n0\r\n\r\n")
                self.assertEqual(stream.readline(), b"GET /second HTTP/1.1\r\n")
                self.assertEqual(stream.readline(), b"\r\n")
                tls.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                tls.unwrap().close()

        client, origin, relay = self.tunnel(serve)
        context = ssl.create_default_context(cafile=str(self.cert))
        with context.wrap_socket(client, server_hostname="fixture.invalid") as tls:
            tls.sendall(b"GET /first HTTP/1.1\r\n\r\n")
            response = http.client.HTTPResponse(tls)
            response.begin()
            self.assertEqual(response.getheader("content-type"), "text/event-stream")
            self.assertEqual(response.read(len(first_chunk)), first_chunk)
            self.assertTrue(paused.wait(2))
            time.sleep(0.25)
            self.assertTrue(relay.is_alive())
            resume.set()
            self.assertEqual(response.read(), last_chunk)
            tls.sendall(b"GET /second HTTP/1.1\r\n\r\n")
            response = http.client.HTTPResponse(tls)
            response.begin()
            self.assertEqual(response.read(), b"ok")
            tls.unwrap().close()
        origin.join(5)
        relay.join(5)
        self.assertFalse(origin.is_alive() or relay.is_alive())
        self.assertTrue(self.errors.empty())
        terminal, = self.terminal
        self.assertEqual(terminal["close_reason"], "BIDIRECTIONAL_EOF")
        for direction in ("client_to_server", "server_to_client"):
            usage = terminal[direction]
            self.assertGreater(usage["bytes_written"], 0)
            self.assertEqual(usage["bytes_read"], usage["bytes_written"])
            self.assertEqual(usage["bytes_unforwarded"], 0)
