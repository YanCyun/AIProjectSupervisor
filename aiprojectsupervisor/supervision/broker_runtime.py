"""Mount layout for the brokered Codex transport."""
import os
import stat
from pathlib import Path

from .policy import PolicyViolation
from .sandbox import sandbox_argv

BRIDGE = Path(__file__).with_name("broker_bridge.py").resolve()


def broker_provider_argv(settings, empty: Path, private_tmp: Path, endpoint: Path, *,
                         inference_network: bool, auth: Path | None = None) -> list[str]:
    """Give Codex one socket, an empty workspace and at most one role auth file."""
    for directory in (empty, private_tmp, endpoint.parent):
        settings.verify_volume(directory)
        if directory.resolve() != directory or directory.stat().st_mode & 0o077:
            raise PolicyViolation("brokered provider directory is not private")
    if len({empty, private_tmp, endpoint.parent}) != 3 or any(
        x.is_relative_to(y) for x in (empty, private_tmp, endpoint.parent)
        for y in (empty, private_tmp, endpoint.parent) if x != y
    ):
        raise PolicyViolation("brokered provider directories overlap")
    if any(empty.iterdir()):
        raise PolicyViolation("brokered provider workspace must be empty")
    info = endpoint.lstat()
    if not stat.S_ISSOCK(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.getuid():
        raise PolicyViolation("invalid broker endpoint")
    argv = sandbox_argv(empty, private_tmp, ".", network=inference_network)
    argv[-1:-1] = ["--ro-bind", str(endpoint), "/broker.sock",
                    "--ro-bind", str(BRIDGE), "/broker-bridge.py"]
    if auth is not None:
        settings.verify_volume(auth)
        info = auth.lstat()
        if (auth.resolve() != auth or auth.name != "auth.json" or not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid() or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600 or auth.parent.stat().st_mode & 0o077):
            raise PolicyViolation("invalid single-role credential mount")
        argv[-1:-1] = ["--ro-bind", str(auth), "/agent/vendor/auth.json"]
    return argv


def with_egress(settings, wrapper, command, path):
    from .egress import MOUNT

    settings.verify_volume(path)
    info = path.lstat()
    if (path.resolve() != path or not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or path.parent.stat().st_mode & 0o077
            or "--share-net" in wrapper):
        raise PolicyViolation("invalid isolated egress mount")
    relay = Path(__file__).with_name("egress_relay.py").resolve()
    stream = relay.with_name("transport_stream.py")
    return ([*wrapper[:-1], "--ro-bind", str(path), MOUNT, "--ro-bind", str(relay), "/egress-relay.py",
             "--ro-bind", str(stream), "/transport_stream.py", "--"],
            ["/usr/bin/python3", "/egress-relay.py", *command])
