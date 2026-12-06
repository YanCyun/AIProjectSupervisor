"""Private, single-connection lifecycle for a Supervisor-owned broker."""
import os
import fcntl
import stat
import socket
import struct
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from .broker import serve
from .policy import PolicyViolation


@contextmanager
def broker_endpoint(session, directory, seconds, *, require_mounted_peer=False):
    """Expose one socket inode to an isolated caller, then revoke it.

    The caller receives the socket as a mount, not the host directory. The
    kernel UID check is additional to mount possession, not unique identity.
    """
    if not 0 < seconds <= 600:
        raise ValueError("invalid broker session lifetime")
    if session.endpoint_used:
        raise PolicyViolation("broker session already used")
    session.endpoint_used = True
    directory = session.settings.private_directory(directory)
    if directory.stat().st_mode & 0o077:
        raise PolicyViolation("broker socket directory must be private")
    endpoint = directory / "broker.sock"
    deadline = time.monotonic() + seconds
    cancelled = threading.Event()
    error = []
    connected = []
    original_guard = session.guard

    def guard():
        if cancelled.is_set() or time.monotonic() >= deadline:
            raise TimeoutError("broker session ended")
        original_guard()

    def loop(listener):
        try:
            with listener.accept()[0] as peer:
                connected.append(peer)
                pid, uid, _ = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                if uid != os.getuid():
                    raise PolicyViolation("broker peer owner differs")
                if require_mounted_peer:
                    root = Path("/proc") / str(pid)
                    try:
                        mounted = (root / "root/broker.sock").stat()
                        expected = endpoint.stat()
                        peer_namespace = (root / "ns/mnt").stat().st_ino
                        host_namespace = Path("/proc/self/ns/mnt").stat().st_ino
                    except OSError as exc:
                        raise PolicyViolation("broker peer mount is unavailable") from exc
                    if ((mounted.st_dev, mounted.st_ino) != (expected.st_dev, expected.st_ino)
                            or peer_namespace == host_namespace):
                        raise PolicyViolation("broker peer does not own the provider mount")
                if cancelled.is_set():
                    return
                peer.settimeout(max(0.001, deadline - time.monotonic()))
                with peer.makefile("rb") as incoming, peer.makefile("wb") as outgoing:
                    serve(session, incoming, outgoing)
        except PolicyViolation:
            error.append("PolicyViolation")
        except TimeoutError:
            error.append("TimeoutError")
        except (OSError, ValueError) as exc:
            if not cancelled.is_set():
                error.append(type(exc).__name__)
        except Exception as exc:
            error.append(type(exc).__name__)
        finally:
            try:
                session.record({"phase": "ipc_closed", "failed": bool(error) or session.failed, "calls": session.sequence})
            except OSError:
                error.append("EVIDENCE_INCOMPLETE")

    with endpoint_lease(directory), socket.socket(socket.AF_UNIX) as server:
        descriptor = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            server.bind(f"/proc/self/fd/{descriptor}/broker.sock")
        finally:
            os.close(descriptor)
        try:
            endpoint.chmod(0o600)
            server.listen(1)
            server.settimeout(seconds)
            session.guard = guard
            thread = threading.Thread(target=loop, args=(server,))
            thread.start()
            try:
                yield endpoint, error
            finally:
                cancelled.set()
                if not connected and thread.is_alive():
                    # Wake accept without waiting for the full lifetime.
                    with socket.socket(socket.AF_UNIX) as wake:
                        fd = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
                        try:
                            wake.connect(f"/proc/self/fd/{fd}/broker.sock")
                        except OSError:
                            pass
                        finally:
                            os.close(fd)
                for peer in connected:
                    try:
                        peer.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                thread.join()
                session.guard = original_guard
        finally:
            endpoint.unlink()



@contextmanager
def endpoint_lease(directory):
    fd = os.open(directory / "lease", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_mode & 0o077:
            raise PolicyViolation("invalid broker lease")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def revoke_stale_endpoint(settings, directory, *, socket_name="broker.sock"):
    """Revoke only a private socket managed by this lease protocol."""
    directory = settings.private_directory(directory)
    if socket_name not in {"broker.sock", "egress.sock"}:
        raise PolicyViolation("unsupported endpoint identity")
    lease = directory / "lease"
    endpoint = directory / socket_name
    if not lease.is_file() or directory.stat().st_mode & 0o077:
        raise PolicyViolation("broker endpoint has no verifiable lease")
    with endpoint_lease(directory):
        try:
            info = endpoint.lstat()
        except FileNotFoundError:
            return False
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise PolicyViolation("refusing to revoke an unexpected endpoint")
        endpoint.unlink()
        return True

def reconcile_journal(path, binding):
    """Report unknown operations after interruption. Never restore a session."""
    import json

    from .tasks import fingerprint

    pending = set()
    seen = set()
    closed = False
    started = False
    try:
        if path.stat().st_size > 4 * 1024 * 1024:
            raise ValueError("journal exceeds maximum size")
        with path.open("rb") as stream:
            for line in stream:
                item = json.loads(line)
                record = item["record"]
                if closed or not line.endswith(b"\n") or record["binding"] != binding or item["sha256"] != fingerprint(record):
                    raise ValueError("journal binding or digest differs")
                phase = record["phase"]
                if not started:
                    if phase != "session":
                        raise ValueError("missing session record")
                    started = True
                elif phase == "started":
                    identifier = record["result_id"]
                    if identifier in seen:
                        raise ValueError("duplicate result identifier")
                    seen.add(identifier)
                    pending.add(identifier)
                elif phase in {"finished", "denied"}:
                    pending.remove(record["result_id"])
                elif phase == "ipc_closed":
                    closed = not record["failed"]
                else:
                    raise ValueError("unknown journal phase")
    except (OSError, ValueError, TypeError, KeyError):
        return "EVIDENCE_INCOMPLETE"
    return "CLOSED" if started and closed and not pending else "INTERRUPTED"
