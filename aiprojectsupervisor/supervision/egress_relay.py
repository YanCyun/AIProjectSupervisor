"""Loopback proxy relay. Runs only inside the Provider sandbox."""
import os
import selectors
import socket
import subprocess
import sys
import threading


def relay(client):
    with client, socket.socket(socket.AF_UNIX) as upstream, selectors.DefaultSelector() as selector:
        try:
            upstream.connect("/egress.sock")
            selector.register(client, selectors.EVENT_READ, upstream)
            selector.register(upstream, selectors.EVENT_READ, client)
            while selector.get_map():
                for event, _ in selector.select():
                    data = event.fileobj.recv(16384)
                    if data:
                        event.data.sendall(data)
                    else:
                        selector.unregister(event.fileobj)
                        event.data.shutdown(socket.SHUT_WR)
        except OSError:
            return


def main():
    if {name for _, name in socket.if_nameindex()} != {"lo"}:
        raise SystemExit("egress relay requires an isolated loopback namespace")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(4)
        listener.settimeout(0.1)
        proxy = f"http://127.0.0.1:{listener.getsockname()[1]}"
        env = {**os.environ, "HTTPS_PROXY": proxy, "HTTP_PROXY": proxy, "ALL_PROXY": proxy,
               "NO_PROXY": "", "https_proxy": proxy, "http_proxy": proxy, "all_proxy": proxy, "no_proxy": ""}
        with subprocess.Popen(sys.argv[1:], env=env, close_fds=True) as process:
            try:
                while process.poll() is None:
                    try:
                        client, _ = listener.accept()
                    except TimeoutError:
                        continue
                    threading.Thread(target=relay, args=(client,), daemon=True).start()
            finally:
                if process.poll() is None:
                    process.terminate()
            return process.returncode


if __name__ == "__main__":
    sys.exit(main())
