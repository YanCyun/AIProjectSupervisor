"""Versioned read-only runtime for supervised Codex roles."""
import hashlib
import json
import os
import platform
import stat
from pathlib import Path

from .sandbox import SandboxUnavailable

VERSION = "0.173.0"
RELATIVE_ROOT = Path(".runtime/tools/codex") / VERSION
EXECUTABLE = Path("vendor/x86_64-unknown-linux-musl/bin/codex")
SANDBOX_EXECUTABLE = str(Path("/provider") / EXECUTABLE)
EXECUTABLE_SHA256 = "fd23df981d9e8453e0ce40dd40017ea0d171bc46d78e47dde3ce793ee31d9d63"
PACKAGE_SHA256 = "1f410f8205a109684ef418a30ae1a33082108b9455340a379933adee30a52bdc"


def file_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def package_digest(root: Path) -> str:
    entries = []
    for path in [root, *sorted(root.rglob("*"))]:
        info = path.lstat()
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise SandboxUnavailable("Codex runtime entries must be privately owned")
        if stat.S_ISDIR(info.st_mode):
            kind, digest = "directory", None
        elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            kind, digest = "file", file_digest(path)
        else:
            raise SandboxUnavailable("Codex runtime contains a link or unsupported file")
        entries.append([path.relative_to(root).as_posix(), kind, stat.S_IMODE(info.st_mode), digest])
    return hashlib.sha256(json.dumps(entries, separators=(",", ":")).encode()).hexdigest()


def pinned_install(settings) -> Path:
    install = settings.root / RELATIVE_ROOT
    if platform.system() != "Linux" or platform.machine() != "x86_64":
        raise SandboxUnavailable("locked Codex runtime requires Linux x86_64")
    try:
        if install.resolve(strict=True) != install or not install.is_dir():
            raise SandboxUnavailable("Codex runtime path differs from the lock")
        settings.verify_volume(install)
        executable = install / EXECUTABLE
        if executable.resolve(strict=True) != executable or not executable.is_file():
            raise SandboxUnavailable("Codex executable path differs from the lock")
        if not os.access(executable, os.X_OK) or file_digest(executable) != EXECUTABLE_SHA256:
            raise SandboxUnavailable("Codex executable fingerprint differs from the lock")
        if package_digest(install) != PACKAGE_SHA256:
            raise SandboxUnavailable("Codex package fingerprint differs from the lock")
    except (OSError, RuntimeError) as exc:
        raise SandboxUnavailable("pinned Codex runtime unavailable") from exc
    return install
