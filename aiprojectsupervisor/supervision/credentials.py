"""Role-local credential observation and explicit recovery utilities."""
import base64
import json
import os
import time
from enum import StrEnum

from .orchestration import FailureKind
from .providers import CredentialState, inspect_role_auth, read_config, role_auth_file


class Lifecycle(StrEnum):
    NOT_CONFIGURED = "NOT_CONFIGURED"
    PRESENT = "PRESENT"
    METADATA_VALID = "METADATA_VALID"
    AUTH_UNVERIFIED = "AUTH_UNVERIFIED"
    AUTHENTICATED = "AUTHENTICATED"
    EXPIRED = "EXPIRED"
    AUTH_FAILED = "AUTH_FAILED"
    UNREADABLE = "UNREADABLE"
    REAUTH_REQUIRED = "REAUTH_REQUIRED"
    UNKNOWN = "UNKNOWN"


def observe(settings, provider, role, *, clock=time.time, official=None) -> dict:
    checked = inspect_role_auth(settings, provider, role)
    if checked.state == CredentialState.ABSENT:
        return {"local": Lifecycle.NOT_CONFIGURED, "remote": Lifecycle.UNKNOWN, "failure": FailureKind.AUTH_REQUIRED}
    if checked.reason:
        state = Lifecycle.UNREADABLE if "unreadable" in checked.reason else Lifecycle.REAUTH_REQUIRED
        return {"local": Lifecycle.PRESENT, "remote": state, "failure": FailureKind.AUTH_REQUIRED}
    expiry = None
    if provider == "codex":
        try:
            auth = read_config(role_auth_file(settings, provider, role).read_bytes(), provider)
            encoded = auth["tokens"]["access_token"].split(".")[1]
            claims = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
            value = claims.get("exp")
            if type(value) is int:
                expiry = value
        except (OSError, KeyError, TypeError, IndexError, ValueError):
            pass
    if expiry is not None and expiry <= clock():
        return {"local": Lifecycle.METADATA_VALID, "remote": Lifecycle.EXPIRED,
                "failure": FailureKind.AUTH_EXPIRED, "expiry_source": "unverified local token claim"}
    if official is True:
        return {"local": Lifecycle.METADATA_VALID, "remote": Lifecycle.AUTH_UNVERIFIED,
                "cli_login": True, "failure": None}
    if official is False:
        return {"local": Lifecycle.METADATA_VALID, "remote": Lifecycle.AUTH_FAILED, "failure": FailureKind.AUTH_REQUIRED}
    return {"local": Lifecycle.METADATA_VALID, "remote": Lifecycle.AUTH_UNVERIFIED, "failure": None}


def backup(settings, provider, role, *, authorized=False):
    if authorized is not True:
        raise ValueError("credential backup requires explicit operator authorization")
    observed = observe(settings, provider, role)
    if observed["local"] != Lifecycle.METADATA_VALID:
        raise ValueError("protected role credential is not valid for backup")
    path = role_auth_file(settings, provider, role)
    destination = path.with_name(path.name + ".backup-" + str(time.time_ns()))
    with os.fdopen(os.open(destination, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600), "wb") as file:
        file.write(path.read_bytes())
        file.flush()
        os.fsync(file.fileno())
    return destination
