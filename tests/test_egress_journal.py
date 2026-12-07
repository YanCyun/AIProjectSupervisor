import os
import select
import signal
import socket
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from aiprojectsupervisor.supervision.broker_ipc import revoke_stale_endpoint
from aiprojectsupervisor.supervision.egress import CodexEgressPolicy, endpoint
from aiprojectsupervisor.supervision.egress_journal import JOURNAL, Journal, recover
from aiprojectsupervisor.supervision.sandbox import sandbox_argv
from test_broker import CONFIG


def recover_fixture(folder, policy, **binding):
    values = {"task": policy.task, "invocation": policy.invocation, "role": policy.role,
              "task_policy_sha": policy.task_policy_sha}
    return recover(CONFIG, folder / JOURNAL, **(values | binding))


class DurableEgressTests(unittest.TestCase):
    def setUp(self):
        CONFIG.verify_execution_storage()
        scratch = tempfile.TemporaryDirectory(dir=CONFIG.runtime)
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.folder = self.root / "eg"
        self.policy = CodexEgressPolicy("fixture", "invocation", "developer", 15, task_policy_sha="fixture-policy")

    def test_hash_chain_rejects_duplicate_partial_and_incorrect_binding(self):
        with endpoint(CONFIG, self.folder, self.policy):
            pass
        self.assertEqual(recover_fixture(self.folder, self.policy)["state"], "CLOSED")
        for field in ("task", "invocation", "role", "task_policy_sha"):
            with self.subTest(field=field):
                self.assertEqual(recover_fixture(self.folder, self.policy, **{field: "different"})["state"],
                                 "EVIDENCE_INCOMPLETE")
        path = self.folder / JOURNAL
        contents = path.read_bytes()
        first, last = contents.splitlines(keepends=True)
        for wrong in (first + first + last, contents[:-1], contents.replace(b'"reserved":0', b'"reserved":5', 1)):
            path.write_bytes(wrong)
            self.assertEqual(recover_fixture(self.folder, self.policy)["state"], "EVIDENCE_INCOMPLETE")

    def test_reservation_fsync_failure_prevents_upstream_dial(self):
        with socket.socket() as upstream:
            upstream.bind(("127.0.0.1", 0))
            upstream.listen(1)
            address = upstream.getsockname()
            original = Journal.record

            def fail(journal, kind, attempt=None, destination=None, **kwargs):
                if kind == "connection_reserved":
                    with patch("aiprojectsupervisor.supervision.egress_journal.os.fsync", side_effect=OSError):
                        return original(journal, kind, attempt, destination, **kwargs)
                return original(journal, kind, attempt, destination, **kwargs)

            with patch.object(Journal, "record", fail), self.assertRaisesRegex(ValueError, "persistence failed"):
                with endpoint(CONFIG, self.folder, self.policy, fixture=lambda *_: address) as (path, _, _):
                    with self.client(path) as child:
                        out, _ = child.communicate(timeout=10)
                        self.assertIn(b"403 Forbidden", out)
            self.assertFalse(select.select([upstream], [], [], 0)[0])
            self.assertFalse(path.exists())

    def client(self, path, authority="fixture.invalid"):
        empty = CONFIG.private_directory(self.root / "empty")
        scratch = CONFIG.private_directory(self.root / "tmp")
        argv = sandbox_argv(empty, scratch, ".")
        argv[-1:-1] = ["--ro-bind", str(path), "/egress.sock"]
        script = """
import socket, sys
with socket.socket(socket.AF_UNIX) as sock:
    sock.settimeout(8)
    sock.connect('/egress.sock')
    sock.sendall(f'CONNECT {sys.argv[1]}:443 HTTP/1.1\\r\\n\\r\\n'.encode())
    sock.shutdown(socket.SHUT_WR)
    while response := sock.recv(4096):
        sys.stdout.buffer.write(response)
        sys.stdout.buffer.flush()
"""
        return subprocess.Popen([*argv, "/usr/bin/python3", "-c", script, authority],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env={"PATH": "/usr/bin:/bin"})

    def test_supervisor_crash_after_reservation_before_connect(self):
        self.crash_at("connection_reserved", expected_established=0, expected_unknown=1)

    def test_supervisor_crash_after_connect_before_outcome(self):
        self.crash_at("connection_established", expected_established=0, expected_unknown=1)

    def test_supervisor_crash_before_outcome_close_is_persisted(self):
        self.crash_at("connection_closed", expected_established=1, expected_unknown=0)

    def crash_at(self, cut, *, expected_established, expected_unknown):
        with socket.socket() as upstream:
            upstream.bind(("127.0.0.1", 0))
            upstream.listen(1)
            address = upstream.getsockname()
            reader, writer = os.pipe()
            pid = os.fork()
            if pid == 0:
                os.close(reader)
                upstream.close()
                original = Journal.record

                def barrier(journal, kind, attempt=None, destination=None, **kwargs):
                    if kind == cut and cut != "connection_reserved":
                        os.write(writer, b"C")
                        threading.Event().wait()
                    result = original(journal, kind, attempt, destination, **kwargs)
                    if kind == cut:
                        os.write(writer, b"C")
                        threading.Event().wait()
                    return result

                try:
                    with patch.object(Journal, "record", barrier):
                        with endpoint(CONFIG, self.folder, self.policy, fixture=lambda *_: address):
                            os.write(writer, b"R")
                            threading.Event().wait()
                finally:
                    os._exit(99)
            os.close(writer)
            child = None
            try:
                self.assertTrue(select.select([reader], [], [], 8)[0])
                self.assertEqual(os.read(reader, 1), b"R")
                path = self.folder / "egress.sock"
                child = self.client(path)
                if cut != "connection_reserved":
                    self.assertTrue(select.select([upstream], [], [], 8)[0])
                    peer, _ = upstream.accept()
                    peer.close()
                self.assertTrue(select.select([reader], [], [], 8)[0])
                self.assertEqual(os.read(reader, 1), b"C")
                if cut == "connection_reserved":
                    self.assertFalse(select.select([upstream], [], [], 0)[0])
            finally:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
                os.close(reader)
                if child is not None:
                    try:
                        child.communicate(timeout=5)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.communicate()
            state = recover_fixture(self.folder, self.policy)
            self.assertEqual(state["state"], "INTERRUPTED")
            self.assertEqual((state["attempts"], state["reserved"], state["completed"]), (1, 1, 0))
            self.assertEqual((state["established"], state["unknown"]), (expected_established, expected_unknown))
            self.assertEqual(state["remaining_connections"], 31)
            if state["state"] == "INTERRUPTED":
                self.assertEqual(state["incomplete_transport_attempts"], [1])
            self.assertTrue(revoke_stale_endpoint(CONFIG, self.folder, socket_name="egress.sock"))
            self.assertFalse(path.exists())
            with self.assertRaises(FileExistsError):
                with endpoint(CONFIG, self.folder, self.policy):
                    pass

    def test_isolated_peer_can_only_use_its_mounted_session(self):
        for role, task, invocation in (
            ("developer", "different-task", self.policy.invocation),
            ("developer", self.policy.task, "different-invocation"),
            ("reviewer", self.policy.task, self.policy.invocation),
        ):
            with self.subTest(role=role, task=task, invocation=invocation), socket.socket() as upstream:
                index = len(list(self.root.glob("origin-*")))
                mine = self.root / f"origin-{index}"
                other = self.root / f"other-{index}"
                upstream.bind(("127.0.0.1", 0))
                upstream.listen(2)
                address = upstream.getsockname()
                remote_policy = CodexEgressPolicy(task, invocation, role, 10)
                with endpoint(CONFIG, mine, self.policy, fixture=lambda *_: address) as (own, _, _), \
                        endpoint(CONFIG, other, remote_policy, fixture=lambda *_: address) as (alien, _, _):
                    cwd = CONFIG.private_directory(self.root / "empty")
                    tmp = CONFIG.private_directory(self.root / "tmp")
                    argv = sandbox_argv(cwd, tmp, ".")
                    argv[-1:-1] = ["--ro-bind", str(own), "/egress.sock",
                                   "--ro-bind", str(alien), "/other.sock"]
                    script = """
import socket
for path in ('/other.sock', '/egress.sock'):
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(4)
        sock.connect(path)
        sock.sendall(b'CONNECT fixture.invalid:443 HTTP/1.1\\r\\n\\r\\n')
        print(sock.recv(128).split()[1].decode())
"""
                    result = subprocess.run([*argv, "/usr/bin/python3", "-c", script],
                                            env={"PATH": "/usr/bin:/bin"}, capture_output=True, timeout=8)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.splitlines(), [b"403", b"200"])
                    self.assertTrue(select.select([upstream], [], [], 2)[0])
                    peer, _ = upstream.accept()
                    peer.close()
                self.assertEqual(recover_fixture(other, remote_policy)["reserved"], 0)
                self.assertEqual(recover_fixture(other, remote_policy)["rejected"], 1)

    def test_session_expiration_refuses_later_entries(self):
        policy = CodexEgressPolicy("fixture", "expiry", "reviewer", 0.1)
        with endpoint(CONFIG, self.folder, policy) as (path, _, _):
            # The listener is closed by the deadline, even while the lease is still held.
            import time
            until = time.monotonic() + 2
            while time.monotonic() < until:
                with socket.socket(socket.AF_UNIX) as peer:
                    try:
                        peer.connect(str(path))
                        peer.sendall(b"CONNECT fixture.invalid:443 HTTP/1.1\r\n\r\n")
                        peer.recv(128)
                    except (ConnectionRefusedError, FileNotFoundError):
                        break
                    except BrokenPipeError:
                        continue
                time.sleep(0.02)
            else:
                self.fail("expired endpoint still accepting entries")
        self.assertFalse(path.exists())
        self.assertEqual(recover_fixture(self.folder, policy)["reserved"], 0)

    def test_parallel_handlers_cannot_exceed_concurrency_budget(self):
        with socket.socket() as upstream:
            upstream.bind(("127.0.0.1", 0))
            upstream.listen(16)
            address = upstream.getsockname()
            with endpoint(CONFIG, self.folder, self.policy, fixture=lambda *_: address) as (path, _, _):
                cwd = CONFIG.private_directory(self.root / "empty")
                tmp = CONFIG.private_directory(self.root / "tmp")
                argv = sandbox_argv(cwd, tmp, ".")
                argv[-1:-1] = ["--ro-bind", str(path), "/egress.sock"]
                script = """
import socket
sockets = []
try:
    for _ in range(9):
        sock = socket.socket(socket.AF_UNIX)
        sockets.append(sock)
        sock.settimeout(3)
        try:
            sock.connect('/egress.sock')
            sock.sendall(b'CONNECT fixture.invalid:443 HTTP/1.1\\r\\n\\r\\n')
            print(sock.recv(128).decode().split()[1])
        except (BrokenPipeError, ConnectionResetError, IndexError):
            print('closed')
finally:
    for sock in sockets:
        sock.close()
"""
                result = subprocess.run([*argv, "/usr/bin/python3", "-c", script],
                                        env={"PATH": "/usr/bin:/bin"}, capture_output=True, timeout=8)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines(), [b"200"] * 8 + [b"closed"])
            use = recover_fixture(self.folder, self.policy)
            self.assertEqual((use["attempts"], use["reserved"], use["rejected"]), (9, 8, 1))

    def test_provider_process_exit_closes_ephemeral_endpoint_without_refund(self):
        with socket.socket() as upstream:
            upstream.bind(("127.0.0.1", 0))
            upstream.listen(1)
            address = upstream.getsockname()
            with endpoint(CONFIG, self.folder, self.policy, fixture=lambda *_: address) as (path, _, _):
                with self.client(path) as child:
                    try:
                        self.assertTrue(select.select([upstream], [], [], 5)[0])
                        peer, _ = upstream.accept()
                        with peer:
                            self.assertTrue(select.select([child.stdout], [], [], 5)[0])
                            self.assertIn(b"200 Connection Established", child.stdout.readline())
                            child.kill()
                            child.communicate(timeout=5)
                    finally:
                        if child.poll() is None:
                            child.kill()
                            child.communicate()
            state = recover_fixture(self.folder, self.policy)
            self.assertEqual(state["state"], "CLOSED")
            self.assertEqual((state["reserved"], state["established"], state["remaining_connections"]), (1, 1, 31))
            self.assertFalse(path.exists())

    def test_production_dns_answers_validate_as_a_set_and_dial_numeric_once(self):
        for answers, expect_dial in ((["8.8.8.8", "127.0.0.1"], []), (["8.8.8.8"], [("8.8.8.8", 443)])):
            folder = self.root / str(len(answers))
            dialed = []

            def intercept(_socket, address):
                dialed.append(address)
                raise OSError("fixture intercepts dial before any outbound traffic")

            with patch("aiprojectsupervisor.supervision.egress.resolve", return_value=answers) as lookup, \
                    patch.object(socket.socket, "connect", intercept):
                with endpoint(CONFIG, folder, self.policy) as (path, _, _), self.client(path, "chatgpt.com") as child:
                    out, _ = child.communicate(timeout=10)
                    self.assertIn(b"403 Forbidden", out)
            lookup.assert_called_once_with("chatgpt.com")
            self.assertEqual(dialed, expect_dial)
            usage = recover_fixture(folder, self.policy)
            self.assertEqual(usage["reserved"], len(expect_dial))
            self.assertEqual(usage["established"], 0)
