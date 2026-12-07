"""Invocation-scoped CONNECT egress. No host TCP listener."""
import errno
import ipaddress
import json
import os
import re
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
from .egress_journal import JOURNAL, ConnectionBudgetExhausted, Journal
from .policy import PolicyViolation
from .tasks import fingerprint
from .transport_stream import forward, stamp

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
    header = bytearray()
    for _ in range(8192):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("CONNECT deadline")
        peer.settimeout(remaining)
        chunk = peer.recv(1)
        if not chunk:
            raise PolicyViolation("incomplete CONNECT")
        header.extend(chunk)
        if header.endswith(b"\r\n\r\n"):
            lines = header[:-4].split(b"\r\n")
            seen = set()
            for line in lines[1:]:
                name, separator, value = line.partition(b":")
                name = bytes(name.lower())
                if (not separator or not re.fullmatch(rb"[!#$%&'*+.^_`|~0-9a-z-]+", name)
                        or name in seen or any(byte < 32 and byte != 9 or byte == 127 for byte in value)):
                    raise PolicyViolation("invalid or duplicate CONNECT header")
                seen.add(name)
            return bytes(lines[0]) + b"\r\n\r\n"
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

    def record(kind, attempt=None, destination=None, transport=None):
        try:
            return (journal.record(kind, attempt, destination) if transport is None
                    else journal.record(kind, attempt, destination, transport=transport))
        except OSError:
            cancelled.set()
            raise

    def handle(peer, attempt):
        reserved = established = False
        target = None
        phase = "peer_validation"
        detail = {"schema": 1, "attempt_id": attempt, "reservation_id": None, "tunnel_id": None}
        with peer:
            try:
                peer.settimeout(4)
                if not peer_mounted(peer, path):
                    raise PolicyViolation("unauthorized peer")
                phase = "connect_header"
                host, port = authority(read_header(peer, min(deadline, time.monotonic() + 4)))
                phase = "destination_policy"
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
                phase = "reservation"
                record("connection_reserved", attempt, target)
                reserved = True
                detail.update(reservation_id=attempt, reservation_timestamp=stamp(), policy_decision="ALLOW")
                remaining = deadline - time.monotonic()
                if remaining <= 0 or cancelled.is_set():
                    raise TimeoutError("session ended")
                family = socket.AF_INET6 if ipaddress.ip_address(destination[0]).version == 6 else socket.AF_INET
                with socket.socket(family, socket.SOCK_STREAM) as upstream:
                    upstream.settimeout(min(remaining, 4))
                    phase = "tcp_connect"
                    detail["tcp_connect_start"] = stamp()
                    try:
                        upstream.connect(destination)
                    finally:
                        detail["tcp_connect_end"] = stamp()
                    phase = "peer_address_verification"
                    if upstream.getpeername()[0] != destination[0]:
                        raise PolicyViolation("dialed address differs")
                    record("connection_established", attempt, target)
                    established = True
                    detail["tunnel_id"] = attempt
                    phase = "connect_response"
                    peer.settimeout(max(0.001, min(4, deadline - time.monotonic())))
                    peer.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                    detail["connect_response_timestamp"] = stamp()
                    observations.append({"host": host, "status": "tunneled", "policy_sha": digest})
                    phase = "relay"
                    detail.update(forward(peer, upstream, deadline, cancelled))
                completed = detail["close_reason"] == "BIDIRECTIONAL_EOF"
                outcome = "connection_closed" if completed else "connection_interrupted"
                record(outcome, attempt, target, finalize(detail, outcome))
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                if not journal.failed:
                    outcome = ("connection_interrupted" if established or (reserved and cancelled.is_set())
                               else "connection_failed" if reserved else "policy_rejected")
                    try:
                        if cancelled.is_set():
                            reason = "SUPERVISOR_CANCELLED"
                        elif time.monotonic() >= deadline:
                            reason = "INVOCATION_DEADLINE"
                        elif isinstance(exc, TimeoutError):
                            reason = {"tcp_connect": "CONNECT_TIMEOUT", "connect_header": "READ_TIMEOUT",
                                      "connect_response": "WRITE_TIMEOUT"}.get(phase, "UNKNOWN")
                        elif isinstance(exc, OSError) and exc.errno == errno.ECONNRESET:
                            reason = "UPSTREAM_RESET" if phase == "tcp_connect" else "CLIENT_RESET"
                        elif isinstance(exc, OSError) and exc.errno == errno.EPIPE:
                            reason = "BROKEN_PIPE"
                        elif isinstance(exc, PolicyViolation):
                            reason = "POLICY_DENIED"
                        else:
                            reason = "RELAY_INTERNAL_ERROR"
                        detail.update(close_reason=reason, error_stage=phase,
                                      errno=exc.errno if isinstance(exc, OSError) else None)
                        if reason == "POLICY_DENIED":
                            detail["policy_denial_reason"] = (
                                "CONNECTION_BUDGET" if isinstance(exc, ConnectionBudgetExhausted) else phase.upper()
                            )
                        record(outcome, attempt, target if reserved else None, finalize(detail, outcome))
                    except OSError:
                        pass
                if not cancelled.is_set():
                    observations.append({"status": "denied_or_interrupted", "policy_sha": digest})
                if not established:
                    try:
                        peer.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                    except OSError:
                        pass

    def finalize(detail, outcome):
        end = stamp()
        connected = detail.get("tcp_connect_end") if detail.get("tunnel_id") else None
        return {**detail, "ended": end, "tunnel_lifetime_ns": (
                    end["monotonic_ns"] - connected["monotonic_ns"] if connected else None
                ), "accounting_status": outcome,
                "deadline_status": "EXPIRED" if time.monotonic() >= deadline else "ACTIVE",
                "lease_status": "HELD", "cancelled": cancelled.is_set(),
                "policy_decision": detail.get("policy_decision", "DENY" if outcome == "policy_rejected" else "UNKNOWN")}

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
                        record("policy_rejected", attempt, transport=finalize({
                            "schema": 1, "attempt_id": attempt, "close_reason": "POLICY_DENIED",
                            "policy_denial_reason": "HANDLER_BUDGET",
                        }, "policy_rejected"))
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
