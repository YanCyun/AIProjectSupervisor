"""MCP stdio relay for the single socket mounted in the Provider namespace."""
import os
import selectors
import socket
import sys


def bridge():
    """Forward only this process's stdio to the single mounted broker inode."""
    with socket.socket(socket.AF_UNIX) as peer, selectors.DefaultSelector() as selector:
        peer.connect("/broker.sock")
        selector.register(0, selectors.EVENT_READ)
        selector.register(peer, selectors.EVENT_READ)
        while events := selector.select():
            for event, _ in events:
                if event.fileobj == peer:
                    data = peer.recv(8192)
                    if not data:
                        return
                    sys.stdout.buffer.write(data)
                    sys.stdout.buffer.flush()
                else:
                    data = os.read(0, 8192)
                    if not data:
                        selector.unregister(0)
                        peer.shutdown(socket.SHUT_WR)
                    else:
                        peer.sendall(data)


if __name__ == "__main__":
    bridge()
