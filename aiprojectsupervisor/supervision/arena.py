"""Owner-controlled execution windows and independently persisted resource hold."""
import json
import os
import re
import stat
from subprocess import SubprocessError
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from ..settings import ResourceBlocked
from .tasks import fingerprint

OPERATIONS = frozenset({"provider", "heavy", "provider_login"})


def _instant(value, zone):
    instant = datetime.fromisoformat(value)
    if instant.utcoffset() is None or instant.astimezone(zone).utcoffset() != instant.utcoffset():
        raise ValueError("offset does not match the authorization timezone")
    return instant.astimezone(timezone.utc)


def _evaluate(record, task, operation, policy_sha, now, *, through=None, synthetic=False):
    """Pure evaluation. Synthetic output is evidence only and cannot authorize execution."""
    payload = {key: value for key, value in record.items() if key != "evidence_binding"}
    if (not isinstance(record["authorization_id"], str) or not record["authorization_id"].strip()
            or record["task_scope"] != task or record["operation"] != operation
            or record["policy_sha"] != policy_sha or not re.fullmatch(r"[a-f0-9]{64}", policy_sha)
            or record["status"] != "AUTHORIZED" or record["revoked"] is not False
            or record["evidence_binding"] != fingerprint(payload)):
        raise ValueError("authorization scope, status or evidence differs")
    zone = ZoneInfo(record["timezone"])
    if now.utcoffset() is None:
        raise ValueError("clock has no timezone")
    start = _instant(record["valid_from"], zone)
    end = _instant(record["valid_until"], zone)
    if not start <= now < end or (through is not None and not now <= through <= end):
        raise ValueError("outside authorized execution window")
    return {"classification": "SYNTHETIC_CLOCK" if synthetic else "SYSTEM_CLOCK",
            "authorization_id": record["authorization_id"], "evidence_binding": record["evidence_binding"]}


def authorization_filename(task, operation):
    return fingerprint([task, operation]) + ".json"


def _read(settings, name):
    # Shared across Supervisor restarts and alternate Task runtime directories.
    folder = settings.root / ".runtime" / "execution-control"
    path = folder / name
    meta = folder.lstat()
    if (folder.resolve(strict=True) != folder or not stat.S_ISDIR(meta.st_mode)
            or meta.st_uid != os.getuid() or meta.st_mode & 0o077):
        raise ValueError("execution control directory is not owner-only")
    settings.verify_volume(folder)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or info.st_mode & 0o077):
            raise ValueError("execution control record is not owner-only")
        data = stream.read(16385)
    if len(data) > 16384:
        raise ValueError("execution control record exceeds its limit")

    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate execution control field")
        return result
    return json.loads(data, object_pairs_hook=unique)


def check_provider_window(settings, task, operation, policy_sha, *, through=None):
    """Production enforcement always uses the system clock and the durable hold."""
    try:
        if operation not in OPERATIONS:
            raise ValueError("unsupported operation")
        now = datetime.now(timezone.utc)
        hold = _read(settings, "freeze.json")
        identity = {key: hold[key] for key in ("freeze_id", "reason", "scope", "activated_at")}
        activated = datetime.fromisoformat(identity["activated_at"])
        if (not all(isinstance(value, str) and value for value in identity.values())
                or identity["scope"] != "all_execution" or activated.utcoffset() is None
                or activated > now or hold["state"] != "RELEASED"):
            raise ValueError("resource freeze is active or unconfirmed")
        release = _evaluate(hold["release_authorization"], identity["freeze_id"], "release_freeze",
                            fingerprint(identity), now, through=through)
        authorization = _evaluate(_read(settings, authorization_filename(task, operation)), task,
                                  operation, policy_sha, now, through=through)
        return {**authorization, "freeze_release_binding": release["evidence_binding"]}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError, SubprocessError) as exc:
        # Keep arbitrary file contents and paths out of the audit message.
        raise ResourceBlocked("execution blocked: resource freeze or scoped authorization not verified") from exc
