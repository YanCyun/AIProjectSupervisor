"""Private subprocess entry point. This program creates no network listener."""

import json
import os
import re
import stat
import sys
import uuid
from pathlib import Path

from gateway import ARGUMENTS, MAX_FRAME, PROJECTS, Gateway


def run():
    runtime = Path(__file__).resolve().parents[2] / ".runtime"
    supplied = Path(sys.argv[1])
    state = supplied.resolve(strict=True)
    metadata = state.stat()
    if (state != supplied or not state.is_relative_to(runtime) or state == runtime
            or not state.is_dir() or metadata.st_uid != os.getuid() or metadata.st_mode & 0o077):
        raise ValueError("state requires a private project Runtime directory")
    db = state / "gateway.sqlite3"
    if db.exists() or db.is_symlink():
        metadata = db.lstat()
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1
                or metadata.st_uid != os.getuid() or metadata.st_mode & 0o077):
            raise ValueError("invalid private state database")
    def key(name):
        encoded = os.environ.pop(name, "")
        if not re.fullmatch(r"[a-f0-9]{64}", encoded):
            raise ValueError("invalid gateway-only test secret")
        return bytes.fromhex(encoded)

    both, restricted = key("COLLAB_P0_BOTH_KEY"), key("COLLAB_P0_SUPERVISOR_KEY")
    if both == restricted:
        raise ValueError("gateway-only test secrets must differ")
    grants = frozenset(ARGUMENTS) - {"ping"}
    gateway = Gateway(db, {"demo-both": (both, dict.fromkeys(PROJECTS, grants)),
                           "demo-supervisor": (restricted, {"supervisor-demo": grants})})
    while frame := sys.stdin.buffer.readline(MAX_FRAME + 2):
        if not frame.endswith(b"\n"):
            error = "REQUEST_TOO_LARGE" if len(frame) > MAX_FRAME else "INCOMPLETE_FRAME"
            print(json.dumps({"request_id": uuid.uuid4().hex, "error": error}), flush=True)
            return 1
        print(json.dumps(gateway.handle(frame[:-1])), flush=True)
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    try:
        sys.exit(run())
    except (OSError, ValueError, IndexError):
        sys.exit("Gateway startup rejected")
