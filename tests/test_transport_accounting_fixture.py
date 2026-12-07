"""Offline-only cases prepared for the next authorized transport validation."""
import socket
import threading
import time
import unittest

from aiprojectsupervisor.supervision.transport_stream import BUFFER_LIMIT, forward


class TerminalAccountingFixtureTests(unittest.TestCase):
    def assert_direction(self, counters, *, complete):
        read = counters["bytes_read"]
        written = counters["bytes_written"]
        buffered = counters["bytes_buffered_at_stop"]
        unforwarded = counters["bytes_unforwarded"]
        self.assertEqual(read, written + unforwarded)
        self.assertEqual(buffered, unforwarded)
        self.assertLessEqual(buffered, BUFFER_LIMIT)
        if complete:
            self.assertEqual((buffered, unforwarded), (0, 0))

    def sockets(self):
        pair = socket.socketpair()
        for member in pair:
            member.settimeout(2)
            self.addCleanup(member.close)
        return pair

    def relay(self, left, right, deadline):
        result, cancelled = [], threading.Event()
        worker = threading.Thread(target=lambda: result.append(forward(left, right, deadline, cancelled)), daemon=True)
        worker.start()
        self.addCleanup(worker.join, 3)
        self.addCleanup(cancelled.set)
        return worker, result

    def test_completed_terminal_evidence_accounts_for_both_half_closed_directions(self):
        client, left = self.sockets()
        right, server = self.sockets()
        worker, result = self.relay(left, right, time.monotonic() + 2)
        for sender, payload in ((client, b"client-fixture"), (server, b"server-fixture")):
            sender.sendall(payload)
            sender.shutdown(socket.SHUT_WR)
        for receiver, expected in ((server, b"client-fixture"), (client, b"server-fixture")):
            with receiver.makefile("rb") as stream:
                self.assertEqual(stream.read(64), expected)
        worker.join(2)
        self.assertFalse(worker.is_alive())
        terminal, = result
        self.assertEqual(terminal["close_reason"], "BIDIRECTIONAL_EOF")
        for direction in ("client_to_server", "server_to_client"):
            self.assert_direction(terminal[direction], complete=True)
            self.assertEqual(terminal[direction]["bytes_read"], 14)

    def test_deadline_terminal_evidence_does_not_double_count_backpressured_bytes(self):
        client, left = self.sockets()
        right, _ = self.sockets()
        right.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        client.sendall(b"x" * BUFFER_LIMIT)
        worker, result = self.relay(left, right, time.monotonic() + 0.6)
        worker.join(2)
        self.assertFalse(worker.is_alive())
        terminal, = result
        self.assertEqual(terminal["close_reason"], "INVOCATION_DEADLINE")
        self.assert_direction(terminal["client_to_server"], complete=False)
        self.assertGreater(terminal["client_to_server"]["bytes_buffered_at_stop"], 0)
        self.assert_direction(terminal["server_to_client"], complete=False)
