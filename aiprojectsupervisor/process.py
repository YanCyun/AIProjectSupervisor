import os
import selectors
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .agent import Status


@dataclass(frozen=True)
class ProcessResult:
    status: Status
    elapsed: float
    code: int | None = None
    stdout: bytes = b""
    stderr: bytes = b""


@dataclass(frozen=True)
class Runner:
    temporary: Path
    output_limit: int
    check_resources: Callable[[], None] | None = None

    def run(
        self, argv: list[str], cwd: Path, env: dict[str, str], timeout: float,
        stdin: bytes = b"",
    ) -> ProcessResult:
        if self.check_resources is not None:
            self.check_resources()
        start = time.monotonic()
        deadline = start + timeout
        output = [bytearray(), bytearray()]
        with tempfile.TemporaryFile(dir=self.temporary) as prompt:
            prompt.write(stdin)
            prompt.seek(0)
            try:
                process = subprocess.Popen(
                    argv, cwd=cwd, env=env, stdin=prompt, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, start_new_session=True,
                )
            except OSError:
                return ProcessResult(Status.UNAVAILABLE, time.monotonic() - start)

            status = Status.SUCCEEDED
            with process.stdout, process.stderr, selectors.DefaultSelector() as selector:
                try:
                    selector.register(process.stdout, selectors.EVENT_READ, 0)
                    selector.register(process.stderr, selectors.EVENT_READ, 1)
                    next_check = start + 1

                    def check_if_due() -> None:
                        nonlocal next_check
                        now = time.monotonic()
                        if self.check_resources is not None and now >= next_check:
                            self.check_resources()
                            next_check = now + 1

                    while selector.get_map():
                        check_if_due()
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            status = Status.TIMED_OUT
                            break
                        wait = remaining
                        if self.check_resources is not None:
                            wait = min(wait, max(0, next_check - time.monotonic()))
                        for key, _ in selector.select(wait):
                            chunk = os.read(key.fd, 65536)
                            if not chunk:
                                selector.unregister(key.fileobj)
                                continue
                            target = output[key.data]
                            if sum(map(len, output)) + len(chunk) > self.output_limit:
                                status = Status.OUTPUT_LIMIT
                                break
                            target.extend(chunk)
                        if status != Status.SUCCEEDED:
                            break

                    # Observe exit without reaping: the group ID cannot be reused
                    # before cleanup, even if a descendant outlives the leader.
                    if status == Status.SUCCEEDED:
                        while os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None:
                            check_if_due()
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                status = Status.TIMED_OUT
                                break
                            time.sleep(min(remaining, 0.01))
                finally:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait()

        if self.check_resources is not None:
            self.check_resources()
        if status == Status.SUCCEEDED and process.returncode:
            status = Status.FAILED
        return ProcessResult(
            status, time.monotonic() - start, process.returncode,
            bytes(output[0]), bytes(output[1]),
        )
