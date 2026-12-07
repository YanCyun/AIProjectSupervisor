"""Loopback proxy relay. Runs only inside the Provider sandbox."""
import os
import socket
import subprocess
import sys
import threading


if __package__:
    from .transport_stream import forward
else:
    sys.dont_write_bytecode = True
    from transport_stream import forward


def relay(client, cancelled):
    with client, socket.socket(socket.AF_UNIX) as upstream:
        try:
            upstream.settimeout(4)
            upstream.connect("/egress.sock")
            forward(client, upstream, None, cancelled)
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
            cancelled = threading.Event()
            try:
                while process.poll() is None:
                    try:
                        client, _ = listener.accept()
                    except TimeoutError:
                        continue
                    worker = threading.Thread(target=relay, args=(client, cancelled), daemon=True)
                    worker.start()
            finally:
                cancelled.set()
                if process.poll() is None:
                    process.terminate()
            return process.returncode


if __name__ == "__main__":
    sys.exit(main())
