"""Bounded, opaque socket relay. Evidence contains only lifecycle metadata."""
import errno
import selectors
import socket
import time
from dataclasses import dataclass, field

BUFFER_LIMIT = 65536
WRITE_STALL = 4.0


def stamp():
    return {"unix_ns": time.time_ns(), "monotonic_ns": time.monotonic_ns()}


@dataclass
class Direction:
    name: str
    pending: bytearray = field(default_factory=bytearray)
    read: int = 0
    written: int = 0
    first: dict | None = None
    last: dict | None = None
    eof: dict | None = None
    shutdown: dict | None = None
    progress: float = 0

    def evidence(self):
        return {"bytes_read": self.read, "bytes_written": self.written,
                "bytes_buffered_at_stop": len(self.pending), "bytes_unforwarded": self.read - self.written,
                "first_byte": self.first, "last_byte": self.last, "read_eof": self.eof,
                "write_shutdown": self.shutdown}


def forward(client, upstream, deadline, cancelled):
    """Stop reading a full direction until its destination drains. Flush before FIN."""
    started = stamp()
    peers = (client, upstream)
    directions = (Direction("CLIENT"), Direction("UPSTREAM"))
    reason, stage, initiator, error_number = "BIDIRECTIONAL_EOF", None, "UNKNOWN", None
    side = 0
    operation = "setup"
    with selectors.DefaultSelector() as selector:
        try:
            for peer in peers:
                peer.setblocking(False)
            while True:
                now = time.monotonic()
                if cancelled.is_set():
                    reason = "SUPERVISOR_CANCELLED"
                    break
                if deadline is not None and now >= deadline:
                    reason = "INVOCATION_DEADLINE"
                    break
                stalled = next((d for d in directions if d.pending and now - d.progress >= WRITE_STALL), None)
                if stalled is not None:
                    reason, stage = "WRITE_TIMEOUT", stalled.name + "_TO_PEER"
                    break
                for side, peer in enumerate(peers):
                    outgoing, incoming = directions[side], directions[1 - side]
                    if incoming.eof and not incoming.pending and not incoming.shutdown:
                        operation = "write_shutdown"
                        peer.shutdown(socket.SHUT_WR)
                        incoming.shutdown = stamp()
                    events = 0
                    if not outgoing.eof and len(outgoing.pending) < BUFFER_LIMIT:
                        events |= selectors.EVENT_READ
                    if incoming.pending:
                        events |= selectors.EVENT_WRITE
                    registered = peer.fileno() in selector.get_map()
                    if events:
                        (selector.modify if registered else selector.register)(peer, events, side)
                    elif registered:
                        selector.unregister(peer)
                if not selector.get_map():
                    break
                delay = min(0.1, max(0, deadline - now)) if deadline is not None else 0.1
                for key, mask in selector.select(delay):
                    side, peer = key.data, key.fileobj
                    outgoing, incoming = directions[side], directions[1 - side]
                    if mask & selectors.EVENT_READ:
                        operation = "read"
                        try:
                            chunk = peer.recv(min(16384, BUFFER_LIMIT - len(outgoing.pending)))
                        except BlockingIOError:
                            chunk = None
                        if chunk:
                            outgoing.last = stamp()
                            outgoing.first = outgoing.first or outgoing.last
                            outgoing.read += len(chunk)
                            if not outgoing.pending:
                                outgoing.progress = time.monotonic()
                            outgoing.pending.extend(chunk)
                        elif chunk == b"":
                            outgoing.eof = stamp()
                            if initiator == "UNKNOWN":
                                initiator = outgoing.name + "_EOF"
                    if mask & selectors.EVENT_WRITE:
                        operation = "write"
                        try:
                            n = peer.send(incoming.pending)
                        except BlockingIOError:
                            continue
                        if n == 0:
                            raise BrokenPipeError(errno.EPIPE, "socket write returned zero")
                        del incoming.pending[:n]
                        incoming.written += n
                        incoming.progress = time.monotonic()
        except OSError as exc:
            stage, error_number = operation, exc.errno
            if exc.errno == errno.ECONNRESET:
                reason = directions[side].name + "_RESET"
            elif exc.errno == errno.EPIPE:
                reason = "BROKEN_PIPE"
            else:
                reason = "RELAY_INTERNAL_ERROR"
    return {"relay_start": started, "lifetime_ns": time.monotonic_ns() - started["monotonic_ns"],
            "close_initiator": initiator, "close_reason": reason, "error_stage": stage, "errno": error_number,
            "client_to_server": directions[0].evidence(), "server_to_client": directions[1].evidence()}
