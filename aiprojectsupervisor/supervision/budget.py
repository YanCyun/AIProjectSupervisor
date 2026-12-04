"""Monotonic observed execution and conservative restart reservations."""
import math
import time
from uuid import uuid4

LIMITS = {
    "active_seconds": 3600, "provider_seconds": 2400,
    "human_wait_seconds": 86400, "resource_wait_seconds": 86400,
    "availability_wait_seconds": 86400, "retry_count": 1, "paid_cents": 0,
}


class ActiveBudgetExhausted(ValueError):
    pass


class Paused(ValueError):
    pass


def limits(raw: dict) -> dict:
    if not isinstance(raw, dict) or set(raw) - LIMITS.keys():
        raise ValueError("invalid execution budget")
    values = {**LIMITS, **raw}
    for key, value in values.items():
        minimum = 0 if key in {"retry_count", "paid_cents"} else 1
        if type(value) is not int or not minimum <= value <= LIMITS[key]:
            raise ValueError(f"invalid execution budget {key}")
    return values


def wait_usage(events: list, now: float) -> dict:
    result = {"human": 0.0, "resource": 0.0, "availability": 0.0}
    pending = None
    for event in events:
        if event["kind"] != "transition":
            continue
        if pending:
            category, start = pending
            result[category] += max(0, event["timestamp"] - start)
            pending = None
        if event["data"].get("to") in {"BLOCKED", "INTERRUPTED"}:
            why = event["data"].get("reason", "")
            if why.startswith("RESOURCE_BLOCKED"):
                category = "resource"
            elif why.startswith(("AUTH_", "PROVIDER_UNAVAILABLE", "QUOTA_EXHAUSTED", "RATE_LIMITED")):
                category = "availability"
            else:
                category = "human"
            pending = (category, event["timestamp"])
    if pending:
        category, start = pending
        result[category] += max(0, now - start)
    return result


class Meter:
    """Reserve the next polling interval; a crash retains unused reservation."""

    def __init__(self, store, task: str, ceiling: int, *, clock=time.monotonic):
        self.store = store
        self.task = task
        self.ceiling = ceiling
        self.clock = clock
        self.id = uuid4().hex
        self.started = clock()
        self.reserved = 0

    def check(self) -> None:
        elapsed = max(0, self.clock() - self.started)
        if elapsed >= self.reserved:
            reserved = math.floor(elapsed) + 2
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                other = db.execute("SELECT COALESCE(SUM(seconds),0) FROM active_intervals WHERE task=? AND id<>?",
                                   (self.task, self.id)).fetchone()[0]
                reserved = min(reserved, self.ceiling - other)
                if elapsed >= reserved:
                    raise ActiveBudgetExhausted("active execution budget exhausted")
                db.execute(
                    "INSERT INTO active_intervals VALUES(?,?,?,0) ON CONFLICT(id) DO UPDATE SET seconds=excluded.seconds",
                    (self.id, self.task, reserved),
                )
            self.reserved = reserved

    def close(self) -> None:
        if self.reserved:
            actual = min(self.reserved, max(0, self.clock() - self.started))
            with self.store.connect() as db:
                db.execute("UPDATE active_intervals SET seconds=?,closed=1 WHERE id=?", (actual, self.id))
