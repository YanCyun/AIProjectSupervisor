import fcntl
import json
import math
import os
import shutil
import stat
import subprocess
import tomllib
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

ROOT_MINIMUM = 6_710_886_400  # Arena 6.125 GiB plus 128 MiB
VOLUME_MINIMUM = 128 * 1024**2


class ResourceBlocked(ValueError):
    """Host storage cannot safely support this run."""


def mounted_at(path: Path) -> dict:
    run = subprocess.run(
        ["findmnt", "--json", "--target", str(path), "--output", "TARGET,UUID,OPTIONS"],
        capture_output=True, check=True, timeout=5,
    )
    return json.loads(run.stdout)["filesystems"][0]


@dataclass(frozen=True)
class Settings:
    root: Path
    volume: Path
    uuid: str
    runtime: Path
    timeout: float
    output_limit: int
    executables: dict[str, str]

    @classmethod
    def load(cls, config: Path, root: Path) -> "Settings":
        config = tomllib.loads(config.read_text(encoding="utf-8"))
        storage, run = config["storage"], config["execution"]
        volume = Path(storage["volume"])
        runtime = root / storage["runtime"]
        if not volume.is_absolute() or volume == Path("/") or not root.is_relative_to(volume):
            raise ValueError("project must be on the configured non-root volume")
        if runtime.parent != root or runtime == root or runtime.name in {".", ".."}:
            raise ValueError("runtime must be a direct child of the project")
        timeout, limit = run["timeout_seconds"], run["output_limit_bytes"]
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 600:
            raise ValueError("timeout must be in (0, 600] seconds")
        if type(limit) is not int or not 4096 <= limit <= 4 * 1024**2:
            raise ValueError("output must be limited to 4096–4194304 bytes")
        executables = config["executables"]
        if any(not isinstance(executables[name], str) or not executables[name] for name in ("codex", "copilot")):
            raise ValueError("configured executable names must be nonempty strings")
        return cls(root, volume, storage["uuid"], runtime, timeout, limit, executables)

    def verify_volume(self, path: Path) -> None:
        mount = mounted_at(path)
        if (
            mount["target"] != str(self.volume) or mount["uuid"] != self.uuid
            or "rw" not in mount["options"].split(",")
            or path.stat().st_dev == Path("/").stat().st_dev
        ):
            raise ResourceBlocked(f"expected writable project volume is not mounted at {path}")

    def verify_storage(self) -> None:
        self.verify_volume(self.root)
        available = shutil.disk_usage("/").free
        if available < ROOT_MINIMUM:
            raise ResourceBlocked(
                f"root filesystem is below the Arena reserve ({available} B free; "
                f"{ROOT_MINIMUM} B required)"
            )
        if shutil.disk_usage(self.volume).free < VOLUME_MINIMUM:
            raise ResourceBlocked("project volume has insufficient free space")

    def verify_execution_storage(self) -> None:
        self.verify_storage()
        self.verify_volume(self.runtime)

    def private_directory(self, path: Path) -> Path:
        if not path.is_relative_to(self.runtime) or path.resolve() != path:
            raise ValueError("runtime directory must be within the project and free of symlinks")
        self.verify_volume(path.parent)
        path.mkdir(mode=0o700, exist_ok=True)
        info = path.lstat()
        if (
            not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or info.st_dev != self.root.stat().st_dev or path.resolve() != path
            or info.st_mode & 0o022
        ):
            raise ValueError("runtime directory must be owned and on the project volume")
        self.verify_volume(path)
        return path

    @contextmanager
    def execution(self):
        self.verify_storage()
        self.private_directory(self.runtime)
        fd = os.open(self.runtime / "run.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.verify_storage()
            yield
        finally:
            os.close(fd)

    def workspace(self, path: Path) -> Path:
        base = self.runtime / "workspaces"
        target = path.resolve(strict=True)
        if (
            not target.is_dir() or target == base or not target.is_relative_to(base)
            or base.resolve() != base or target.stat().st_dev != self.root.stat().st_dev
        ):
            raise ValueError("workspace must be within the isolated runtime workspaces directory")
        self.verify_volume(target)
        return target

    def executable(self, name: str) -> str:
        value = self.executables[name]
        return str(self.root / value) if "/" in value else value
