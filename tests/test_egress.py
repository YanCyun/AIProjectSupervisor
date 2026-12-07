import unittest

from aiprojectsupervisor.supervision.egress import CodexEgressPolicy, addresses, authority
from aiprojectsupervisor.supervision.policy import PolicyViolation


class EgressTests(unittest.TestCase):
    def test_strict_connect_authority_rejects_alternate_destinations(self):
        self.assertEqual(authority(b"CONNECT ChatGPT.COM:443 HTTP/1.1\r\n\r\n"), ("chatgpt.com", 443))
        for value in ("127.0.0.1:443", "[::1]:443", "127.1:443", "chatgpt.com:444", "chatgpt.com.:443",
                      "chatgpt.com@localhost:443", "0x7f000001:443", "chatgpt.com:0443"):
            with self.subTest(value=value), self.assertRaises(PolicyViolation):
                authority(f"CONNECT {value} HTTP/1.1\r\n\r\n".encode())
        with self.assertRaises(PolicyViolation):
            authority(b"GET http://chatgpt.com/ HTTP/1.1\r\n\r\n")

    def test_pins_only_safe_numeric_dns_answers(self):
        for blocked in ("127.0.0.1", "10.0.0.1", "100.100.100.100", "169.254.169.254", "224.1.1.1",
                        "0.0.0.0", "::", "::1", "fc00::1", "fe80::1", "::ffff:8.8.8.8",
                        "64:ff9b::a9fe:a9fe", "2002:7f00:1::1"):
            with self.subTest(blocked=blocked), self.assertRaises(PolicyViolation):
                addresses(["8.8.8.8", blocked])
        self.assertEqual(tuple(map(str, addresses(["8.8.8.8", "8.8.8.8"]))), ("8.8.8.8",))

    def test_production_policy_has_no_fixture_or_wildcard(self):
        policy = CodexEgressPolicy("task", "invocation", "developer", 60).snapshot()
        self.assertEqual(policy["hosts"], ["chatgpt.com"])
        self.assertEqual(policy["port"], 443)
        self.assertEqual(policy["task"], "task")
        with self.assertRaises(PolicyViolation):
            CodexEgressPolicy("task", "invocation", "developer", 601)

    def test_isolated_proxy_denies_public_and_host_bypass_and_revokes(self):
        import json
        import os
        import socket
        import tempfile
        from pathlib import Path

        from aiprojectsupervisor.process import Runner
        from aiprojectsupervisor.supervision.broker_runtime import with_egress
        from aiprojectsupervisor.supervision.egress import endpoint
        from aiprojectsupervisor.supervision.sandbox import sandbox_argv
        from test_broker import CONFIG

        CONFIG.verify_execution_storage()
        base = CONFIG.private_directory(CONFIG.runtime / "workspaces")
        with tempfile.TemporaryDirectory(dir=base) as directory, socket.socket() as host:
            host.bind(("127.0.0.1", 0))
            host.listen()
            host_port = host.getsockname()[1]
            root = Path(directory)
            empty = CONFIG.private_directory(root / "empty")
            scratch = CONFIG.private_directory(root / "tmp")
            policy = CodexEgressPolicy("fixture", "fixture", "developer", 6)
            with endpoint(CONFIG, root / "egress", policy) as (path, _, observations), \
                    (root / "private-marker").open("xb") as private, socket.socket() as host_fd:
                for fd in (private.fileno(), host_fd.fileno()):
                    os.set_inheritable(fd, True)
                with socket.socket(socket.AF_UNIX) as same_uid:
                    same_uid.settimeout(1)
                    same_uid.connect(str(path))
                    same_uid.sendall(b"CONNECT chatgpt.com:443\r\n\r\n")
                    self.assertIn(b"403 Forbidden", same_uid.recv(128))
                disallowed = [os.readlink(f"/proc/self/fd/{fd}") for fd in (private.fileno(), host_fd.fileno())]
                script = f"""
import json, os, socket, urllib.parse
for entry in os.listdir('/proc/self/fd'):
    try:
        assert os.readlink('/proc/self/fd/' + entry) not in {disallowed!r}
    except FileNotFoundError:
        pass
proxy = urllib.parse.urlsplit(os.environ['HTTPS_PROXY'])
try:
    with socket.create_connection(('127.0.0.1', {host_port}), 0.3):
        raise SystemExit('direct host loopback was reachable')
except OSError:
    pass
statuses = []
for target in ('unauthorized.invalid:443', '127.0.0.1:443', 'chatgpt.com:444'):
    with socket.create_connection(('127.0.0.1', proxy.port), 1) as peer:
        peer.settimeout(1)
        peer.sendall(('CONNECT ' + target + ' HTTP/1.1\\r\\n\\r\\n').encode())
        statuses.append(peer.recv(80).split()[1].decode())
print(json.dumps(statuses))
"""
                argv, command = with_egress(CONFIG, sandbox_argv(empty, scratch, "."), ["/usr/bin/python3", "-c", script], path)
                result = Runner(scratch, 8192, CONFIG.verify_execution_storage).run(
                    [*argv, *command], empty, {"PATH": "/usr/bin:/bin"}, 5)
                self.assertEqual(result.code, 0, (result.stdout, result.stderr))
                self.assertEqual(json.loads(result.stdout), ["403", "403", "403"])
            self.assertFalse(path.exists())
            self.assertEqual([x["status"] for x in observations], ["denied_or_interrupted"] * 4)
            raw = (root / "egress/usage.jsonl").read_bytes()
            self.assertNotIn(b"unauthorized.invalid", raw)
            denied = [record["transport"] for line in raw.splitlines() if
                      (record := json.loads(line)["record"])["kind"] == "policy_rejected"]
            self.assertEqual([event["policy_denial_reason"] for event in denied],
                             ["PEER_VALIDATION", "DESTINATION_POLICY", "CONNECT_HEADER", "CONNECT_HEADER"])

    def test_isolated_proxy_enforces_authorized_connection_and_entry_budgets(self):
        import json
        import socket
        import tempfile
        from pathlib import Path

        from aiprojectsupervisor.process import Runner
        from aiprojectsupervisor.supervision.broker_runtime import with_egress
        from aiprojectsupervisor.supervision.egress import endpoint
        from aiprojectsupervisor.supervision.sandbox import sandbox_argv
        from test_broker import CONFIG

        CONFIG.verify_execution_storage()
        base = CONFIG.private_directory(CONFIG.runtime / "workspaces")
        with tempfile.TemporaryDirectory(dir=base) as directory, socket.socket() as upstream:
            upstream.bind(("127.0.0.1", 0))
            upstream.listen(1)
            root = Path(directory)
            empty = CONFIG.private_directory(root / "empty")
            scratch = CONFIG.private_directory(root / "tmp")
            policy = CodexEgressPolicy("fixture", "budget", "developer", 6, connections=1)
            destination = ("127.0.0.1", upstream.getsockname()[1])

            def fixture(host, port):
                self.assertEqual((host, port), ("fixture.invalid", 443))
                return destination

            script = """
import json, os, socket, urllib.parse
proxy = urllib.parse.urlsplit(os.environ['HTTPS_PROXY'])
statuses = []
for _ in range(9):
    try:
        with socket.create_connection(('127.0.0.1', proxy.port), 1) as peer:
            peer.settimeout(1)
            peer.sendall(b'CONNECT fixture.invalid:443 HTTP/1.1\\r\\n\\r\\n')
            response = peer.recv(128).split()
            statuses.append(response[1].decode() if response else 'closed')
    except OSError:
        statuses.append('closed')
print(json.dumps(statuses))
"""
            with endpoint(CONFIG, root / "egress", policy, fixture=fixture) as (path, _, observations):
                argv, command = with_egress(CONFIG, sandbox_argv(empty, scratch, "."),
                                            ["/usr/bin/python3", "-c", script], path)
                result = Runner(scratch, 8192, CONFIG.verify_execution_storage).run(
                    [*argv, *command], empty, {"PATH": "/usr/bin:/bin"}, 5)
                self.assertEqual(result.code, 0, (result.stdout, result.stderr))
                self.assertEqual(json.loads(result.stdout), ["200", *(["403"] * 7), "closed"])
            self.assertEqual(len(observations), 8)
            self.assertEqual(sum(event["status"] == "tunneled" for event in observations), 1)
