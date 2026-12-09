"""Approved public TLS trust dependency for the isolated Codex runtime."""
import hashlib
import json
import os
import ssl
import stat
from pathlib import Path

from .codex_runtime import EXECUTABLE_SHA256, PACKAGE_SHA256, VERSION
from .sandbox import SandboxUnavailable

CA_SOURCE = Path("/etc/ssl/certs/ca-certificates.crt")
CA_SHA256 = "8bdca9389f256c65e5364eda272cca7ae7a57d9034a252a1fa6a5c20d861582d"
CA_TARGET = "/runtime-ca.pem"
CA_ENV = "CODEX_CA_CERTIFICATE"
DEVELOPER_ENV = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/tmp/home", "TMPDIR": "/tmp",
                 "CODEX_HOME": "/agent/vendor", "CODEX_SQLITE_HOME": "/tmp/home", "XDG_CACHE_HOME": "/tmp/home"}
REVIEWER_ENV = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/agent", "TMPDIR": "/tmp", "TMP": "/tmp",
                "TEMP": "/tmp", "XDG_CACHE_HOME": "/agent/cache", "XDG_CONFIG_HOME": "/agent/config",
                "XDG_DATA_HOME": "/agent/data", "XDG_STATE_HOME": "/agent/state",
                "CODEX_HOME": "/agent/vendor", "CODEX_SQLITE_HOME": "/agent/sqlite"}


def runtime_ca_manifest() -> dict:
    try:
        if CA_SOURCE.resolve(strict=True) != CA_SOURCE:
            raise ValueError("unexpected CA source")
        fd = os.open(CA_SOURCE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                    or info.st_mode & 0o022 or not 0 < info.st_size <= 1024**2):
                raise ValueError("unsafe CA bundle metadata")
            pem = stream.read(1024**2 + 1)
        if hashlib.sha256(pem).hexdigest() != CA_SHA256:
            raise ValueError("CA bundle fingerprint differs")
        verifier = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        verifier.load_verify_locations(cadata=pem.decode("ascii"))
        if verifier.cert_store_stats()["x509_ca"] == 0:
            raise ValueError("bundle has no CA certificates")
    except (OSError, ValueError, RuntimeError) as error:
        raise SandboxUnavailable(f"Codex runtime CA preflight failed: {error}") from error
    manifest = {
        "runtime": {"version": VERSION, "executable_sha256": EXECUTABLE_SHA256, "package_sha256": PACKAGE_SHA256},
        "trust_store": {"source": str(CA_SOURCE), "sha256": CA_SHA256},
        "mount": {"target": CA_TARGET, "mode": "read-only", "scope": "controlled-codex-inference"},
        "environment": {CA_ENV: CA_TARGET, "SSL_CERT_FILE": None, "SSL_CERT_DIR": None},
        "role_environment": {"developer": DEVELOPER_ENV.copy(), "reviewer": REVIEWER_ENV.copy()},
        "preflight": "PASS",
    }
    manifest["dependency_sha256"] = hashlib.sha256(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return manifest


def mount_runtime_ca(wrapper: list[str], env: dict[str, str]) -> tuple[list[str], dict[str, str]]:
    if (wrapper[-1:] != ["--"] or "--share-net" in wrapper or CA_TARGET in wrapper
            or any(key in env for key in (CA_ENV, "SSL_CERT_FILE", "SSL_CERT_DIR"))):
        raise SandboxUnavailable("Codex runtime CA requires the isolated mount and environment policy")
    manifest = runtime_ca_manifest()
    source = manifest["trust_store"]["source"]
    return ([*wrapper[:-1], "--ro-bind", source, CA_TARGET, "--"], {**env, CA_ENV: CA_TARGET})
