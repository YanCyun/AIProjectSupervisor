"""Invocation-scoped CONNECT egress. No host TCP listener."""
import ipaddress
import json
import os
import re
import selectors
import socket
import stat
import struct
import subprocess
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .broker_ipc import endpoint_lease
from .codex_runtime import EXECUTABLE_SHA256, PACKAGE_SHA256, VERSION
from .egress_journal import JOURNAL, Journal
from .policy import PolicyViolation
from .tasks import fingerprint

HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+\Z")
CGNAT = ipaddress.ip_network("100.64.0.0/10")
TUNNEL_RANGES = tuple(map(ipaddress.ip_network, ("64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "2001::/32")))
MOUNT = "/egress.sock"


@dataclass(frozen=True)
class CodexEgressPolicy:
    task: str
    invocation: str
    role: str
    seconds: float
    connections: int = 32
    task_policy_sha: str | None = None

    def __post_init__(self):
        if (not self.task or not self.invocation or self.role not in {"developer", "reviewer"}
                or not 0 < self.seconds <= 600 or not 1 <= self.connections <= 64):
            raise PolicyViolation("invalid Codex egress binding or budget")

    def snapshot(self):
        return {"provider": "codex", "hosts": ["chatgpt.com"], "port": 443, "protocol": "HTTP CONNECT",
                "dns": "resolve once, reject unsafe answers, dial validated numeric address",
                "connect_timeout": 4, "seconds": self.seconds, "connections": self.connections, "attempts": self.connections * 8,
                "task": self.task, "invocation": self.invocation, "role": self.role,
                "task_policy_sha": self.task_policy_sha, "handlers": 8,
                "runtime": {"version": VERSION, "executable_sha256": EXECUTABLE_SHA256,
                            "package_sha256": PACKAGE_SHA256}}


def authority(header: bytes) -> tuple[str, int]:
    if len(header) > 8192 or not header.endswith(b"\r\n\r\n"):
        raise PolicyViolation("invalid CONNECT header")
    try:
        method, target, version = header.split(b"\r\n", 1)[0].decode("ascii").split(" ")
        host, port = target.rsplit(":", 1)
    except (ValueError, UnicodeError) as exc:
        raise PolicyViolation("invalid CONNECT authority") from exc
    host = host.lower()
    if (method != "CONNECT" or version not in {"HTTP/1.0", "HTTP/1.1"}
            or port != "443" or len(host) > 253 or not HOST.fullmatch(host)
            or not host.rsplit(".", 1)[-1][0].isalpha()):
        raise PolicyViolation("unsupported CONNECT destination")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return host, 443
    raise PolicyViolation("IP literal is not authorized")


def addresses(records, local_networks=()):
    values = tuple(dict.fromkeys(ipaddress.ip_address(record) for record in records))
    if not values:
        raise PolicyViolation("no resolution result")
    for value in values:
        if (not value.is_global or value.is_multicast or value.is_reserved or value.is_unspecified
                or value.is_loopback or value.is_link_local
                or (value.version == 4 and value in CGNAT)
                or (value.version == 6 and (value.ipv4_mapped is not None
                                          or any(value in net for net in TUNNEL_RANGES)))
                or any(value in net for net in local_networks)):
            raise PolicyViolation("unsafe resolved address")
    return values


def host_networks():
    data = subprocess.check_output(["/usr/sbin/ip", "-j", "address", "show"], timeout=4, env={"PATH": "/usr/sbin:/usr/bin"})
    return tuple(ipaddress.ip_network(f"{info['local']}/{info['prefixlen']}", strict=False)
                 for link in json.loads(data) for info in link.get("addr_info", [])
                 if info.get("family") in {"inet", "inet6"})


def resolve(host):
    data = subprocess.check_output(["/usr/bin/getent", "ahosts", host], timeout=4, env={"PATH": "/usr/bin"})
    return [line.split()[0].decode("ascii") for line in data.splitlines() if line]


def read_header(peer, deadline):
    line = bytearray()
    trailing = b""
    recorded_line = False
    for _ in range(8192):
        if time.monotonic() >= deadline:
            raise TimeoutError("CONNECT deadline")
        chunk = peer.recv(1)
        if not chunk:
            raise PolicyViolation("incomplete CONNECT")
        trailing = (trailing + chunk)[-4:]
        if not recorded_line:
            line += chunk
            recorded_line = trailing.endswith(b"\r\n")
        if trailing == b"\r\n\r\n":
            # Other headers are discarded, never interpreted or recorded.
            return bytes(line) + b"\r\n"
    raise PolicyViolation("CONNECT header exceeds limit")


def peer_mounted(peer, path):
    pid, uid, _ = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    try:
        proc = Path("/proc") / str(pid)
        mounted, source = (proc / "root/egress.sock").stat(), path.stat()
        peer_net = (proc / "ns/net").stat().st_ino
        host_net = Path("/proc/self/ns/net").stat().st_ino
        return uid == os.getuid() and peer_net != host_net and (
            mounted.st_dev, mounted.st_ino) == (source.st_dev, source.st_ino)
    except OSError:
        return False


def tunnel(left, right, deadline, cancelled):
    with selectors.DefaultSelector() as selector:
        selector.register(left, selectors.EVENT_READ, right)
        selector.register(right, selectors.EVENT_READ, left)
        while selector.get_map() and not cancelled.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            for event, _ in selector.select(min(remaining, 0.1)):
                data = event.fileobj.recv(16384)
                if data:
                    event.data.sendall(data)
                else:
                    selector.unregister(event.fileobj)
                    try:
                        event.data.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass
        return not selector.get_map()


@contextmanager
def endpoint(settings, directory, policy, *, fixture=None):
    """Expose one private inode. Fixture overrides require trusted Python injection."""
    directory = settings.private_directory(directory)
    if directory.stat().st_mode & 0o077:
        raise PolicyViolation("egress directory must be private")
    path = directory / "egress.sock"
    snapshot = policy.snapshot()
    digest = fingerprint(snapshot)
    deadline = time.monotonic() + policy.seconds
    cancelled = threading.Event()
    observations = []
    workers = []
    local = host_networks()

    def record(kind, attempt=None, destination=None):
        try:
            return journal.record(kind, attempt, destination)
        except OSError:
            cancelled.set()
            raise

    def handle(peer, attempt):
        reserved = established = False
        target = None
        with peer:
            try:
                peer.settimeout(4)
                if not peer_mounted(peer, path):
                    raise PolicyViolation("unauthorized peer")
                host, port = authority(read_header(peer, min(deadline, time.monotonic() + 4)))
                if fixture is None:
                    if host not in snapshot["hosts"]:
                        raise PolicyViolation("destination not authorized")
                    destination = (str(addresses(resolve(host), local)[0]), port)
                else:
                    destination = fixture(host, port)
                remaining = deadline - time.monotonic()
                if remaining <= 0 or cancelled.is_set():
                    raise TimeoutError("session ended")
                target = {"host": host, "port": port, "ip": destination[0]}
                record("connection_reserved", attempt, target)
                reserved = True
                remaining = deadline - time.monotonic()
                if remaining <= 0 or cancelled.is_set():
                    raise TimeoutError("session ended")
                family = socket.AF_INET6 if ipaddress.ip_address(destination[0]).version == 6 else socket.AF_INET
                with socket.socket(family, socket.SOCK_STREAM) as upstream:
                    upstream.settimeout(min(remaining, 4))
                    upstream.connect(destination)
                    if upstream.getpeername()[0] != destination[0]:
                        raise PolicyViolation("dialed address differs")
                    record("connection_established", attempt, target)
                    established = True
                    peer.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                    observations.append({"host": host, "status": "tunneled", "policy_sha": digest})
                    completed = tunnel(peer, upstream, deadline, cancelled)
                record("connection_closed" if completed else "connection_interrupted", attempt, target)
            except (OSError, ValueError, subprocess.SubprocessError):
                if not journal.failed:
                    outcome = ("connection_interrupted" if established or (reserved and cancelled.is_set())
                               else "connection_failed" if reserved else "policy_rejected")
                    try:
                        record(outcome, attempt, target if reserved else None)
                    except OSError:
                        pass
                if not cancelled.is_set():
                    observations.append({"status": "denied_or_interrupted", "policy_sha": digest})
                if not established:
                    try:
                        peer.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                    except OSError:
                        pass

    def serve(listener):
        try:
            for _ in range(snapshot["attempts"]):
                while not cancelled.is_set() and time.monotonic() < deadline:
                    try:
                        peer, _ = listener.accept()
                    except TimeoutError:
                        continue
                    break
                else:
                    return
                try:
                    attempt = record("attempt_reserved")
                    workers[:] = [thread for thread in workers if thread.is_alive()]
                    if len(workers) >= snapshot["handlers"]:
                        record("policy_rejected", attempt)
                        peer.close()
                        continue
                    thread = threading.Thread(target=handle, args=(peer, attempt))
                    workers.append(thread)
                    thread.start()
                except OSError:
                    peer.close()
                    return
        finally:
            listener.close()

    with endpoint_lease(directory), os.fdopen(
        os.open(directory / JOURNAL, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600), "wb"
    ) as stream, socket.socket(socket.AF_UNIX) as listener:
        journal = Journal(stream, snapshot)
        record("session_started")
        fd = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
            listener.bind(f"/proc/self/fd/{fd}/egress.sock")
        finally:
            os.close(fd)
        try:
            path.chmod(0o600)
            if not stat.S_ISSOCK(path.lstat().st_mode):
                raise PolicyViolation("invalid egress socket")
            listener.listen(4)
            listener.settimeout(0.1)
            owner = threading.Thread(target=serve, args=(listener,))
            owner.start()
            try:
                yield path, snapshot, observations
            finally:
                cancelled.set()
                owner.join()
                for thread in workers:
                    thread.join()
                if journal.failed:
                    raise PolicyViolation("egress accounting persistence failed")
                record("session_closed")
        finally:
            path.unlink()
