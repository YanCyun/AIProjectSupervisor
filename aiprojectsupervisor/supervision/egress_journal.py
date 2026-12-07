"""Bounded, invocation-scoped CONNECT accounting. Recovery never reopens a session."""
import hashlib
import ipaddress
import json
import os
import stat
import threading
import time
from uuid import uuid4

from .codex_runtime import EXECUTABLE_SHA256, PACKAGE_SHA256, VERSION
from .policy import PolicyViolation
from .tasks import canonical, fingerprint

JOURNAL = "usage.jsonl"
MAX_BYTES = 2 * 1024 * 1024


class ConnectionBudgetExhausted(PolicyViolation):
    """The durable connection reservation limit is already reached."""


class Usage:
    def __init__(self, policy):
        self.policy = policy
        self.attempts = {}
        self.reserved = 0
        self.established = 0
        self.started = self.closed = False

    def apply(self, kind, attempt, destination):
        if self.closed or (not self.started and kind != "session_started"):
            raise PolicyViolation("invalid egress lifecycle")
        if kind == "session_started" and not self.started and attempt is None:
            self.started = True
        elif kind == "session_closed" and attempt is None and not self.pending():
            self.closed = True
        elif kind == "attempt_reserved" and type(attempt) is int and attempt == len(self.attempts) + 1:
            if attempt > self.policy["attempts"]:
                raise PolicyViolation("egress entry attempt budget exhausted")
            self.attempts[attempt] = ("pending", None)
        elif type(attempt) is int and attempt in self.attempts:
            state, target = self.attempts[attempt]
            if kind == "policy_rejected" and state == "pending":
                self.attempts[attempt] = ("rejected", None)
            elif kind == "connection_reserved" and state == "pending":
                if self.reserved >= self.policy["connections"]:
                    raise ConnectionBudgetExhausted("authorized connection budget exhausted")
                if not isinstance(destination, dict) or set(destination) != {"host", "port", "ip"}:
                    raise PolicyViolation("invalid egress destination binding")
                if not isinstance(destination["host"], str) or destination["port"] != self.policy["port"]:
                    raise PolicyViolation("invalid egress authority binding")
                ipaddress.ip_address(destination["ip"])
                self.reserved += 1
                self.attempts[attempt] = ("reserved", destination)
            elif kind == "connection_established" and state == "reserved" and destination == target:
                self.established += 1
                self.attempts[attempt] = ("established", target)
            elif destination == target and (kind, state) in {
                ("connection_failed", "reserved"), ("connection_closed", "established"),
                ("connection_interrupted", "established"), ("connection_interrupted", "reserved"),
            }:
                self.attempts[attempt] = (kind.removeprefix("connection_"), target)
            else:
                raise PolicyViolation("invalid egress attempt transition")
        else:
            raise PolicyViolation("invalid egress event identity")

    def pending(self):
        return {key: state for key, (state, _) in self.attempts.items() if state in {"pending", "reserved", "established"}}

    def budget(self):
        return {"attempts": len(self.attempts), "reserved": self.reserved}

    def summary(self):
        outcomes = [state for state, _ in self.attempts.values()]
        return {**self.budget(), "established": self.established,
                "rejected": outcomes.count("rejected"), "completed": outcomes.count("closed"),
                "interrupted": outcomes.count("interrupted") + outcomes.count("established"),
                "unknown": outcomes.count("reserved") + outcomes.count("pending"),
                "failed": outcomes.count("failed"),
                "remaining_attempts": self.policy["attempts"] - len(outcomes),
                "remaining_connections": self.policy["connections"] - self.reserved}


class Journal:
    def __init__(self, stream, policy):
        self.stream = stream
        self.usage = Usage(policy)
        self.binding = {"session": uuid4().hex, "policy": policy, "policy_sha": fingerprint(policy)}
        self.lock = threading.Lock()
        self.previous = None
        self.sequence = 0
        self.failed = False

    def record(self, kind, attempt=None, destination=None, *, transport=None):
        with self.lock:
            if self.failed:
                raise OSError("egress journal unavailable")
            if kind == "attempt_reserved":
                attempt = len(self.usage.attempts) + 1
            self.usage.apply(kind, attempt, destination)
            record = {"binding": self.binding, "sequence": self.sequence + 1, "previous": self.previous,
                      "time": time.time(), "kind": kind, "attempt": attempt, "destination": destination,
                      "budget": self.usage.budget()}
            if transport is not None:
                record["transport"] = transport
            digest = fingerprint(record)
            try:
                self.stream.write(canonical({"record": record, "sha256": digest}) + b"\n")
                self.stream.flush()
                os.fsync(self.stream.fileno())
            except OSError:
                self.failed = True
                raise
            self.sequence += 1
            self.previous = digest
            return attempt


def recover(settings, path, *, task, invocation, role, task_policy_sha, expected_policy=None):
    try:
        if path.resolve(strict=True) != path:
            raise PolicyViolation("unexpected egress journal path")
        settings.verify_volume(path)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_uid != os.getuid() or info.st_mode & 0o077):
                raise PolicyViolation("unsafe egress journal")
            raw = stream.read(MAX_BYTES + 1)
        if not raw or len(raw) > MAX_BYTES or not raw.endswith(b"\n"):
            raise PolicyViolation("incomplete egress journal")
        usage = binding = previous = None
        for seq, line in enumerate(raw.splitlines(), 1):
            entry = json.loads(line)
            record, digest = entry["record"], entry["sha256"]
            if seq == 1:
                binding = record["binding"]
                policy = binding["policy"]
                if ((policy["task"], policy["invocation"], policy["role"], policy["task_policy_sha"])
                        != (task, invocation, role, task_policy_sha)
                        or binding["policy_sha"] != fingerprint(policy)
                        or (expected_policy is not None and policy != expected_policy)
                        or policy["provider"] != "codex"
                        or policy["runtime"] != {"version": VERSION, "executable_sha256": EXECUTABLE_SHA256,
                                                  "package_sha256": PACKAGE_SHA256}
                        or policy["hosts"] != ["chatgpt.com"] or policy["port"] != 443 or policy["handlers"] != 8
                        or not 1 <= policy["connections"] <= 64
                        or policy["attempts"] != policy["connections"] * 8):
                    raise PolicyViolation("egress policy binding differs")
                usage = Usage(policy)
            if (record["sequence"] != seq or record["previous"] != previous
                    or record["binding"] != binding or fingerprint(record) != digest):
                raise PolicyViolation("egress journal chain differs")
            usage.apply(record["kind"], record["attempt"], record["destination"])
            if record["budget"] != usage.budget():
                raise PolicyViolation("egress budget differs")
            previous = digest
        return {"state": "CLOSED" if usage.closed else "INTERRUPTED",
                "sha256": hashlib.sha256(raw).hexdigest(),
                "session": binding["session"], "policy_sha": binding["policy_sha"],
                "incomplete_transport_attempts": sorted(usage.pending()), **usage.summary()}
    except (OSError, ValueError, KeyError, TypeError):
        return {"state": "EVIDENCE_INCOMPLETE"}
