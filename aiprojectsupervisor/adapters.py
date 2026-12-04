import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar

from .agent import Availability, Capability, Request, Result, Status
from .process import ProcessResult, Runner


@dataclass(frozen=True)
class CLIAdapter:
    executable: str
    runner: Runner
    cwd: Path
    environment: dict[str, str]

    name: ClassVar[str]
    capability: ClassVar[Capability] = Capability()
    version_pattern: ClassVar[bytes]
    probe_args: ClassVar[tuple[str, ...]]
    required_flags: ClassVar[tuple[bytes, ...]]

    def availability(self) -> Availability:
        version = self._probe("--version")
        match = re.search(self.version_pattern, version.stdout)
        if version.status != Status.SUCCEEDED or match is None:
            return Availability(
                installed=version.status != Status.UNAVAILABLE,
                reason="cannot obtain a supported CLI version",
            )
        version_number = match[1].decode("ascii")
        help_text = self._probe(*self.probe_args)
        compatible = help_text.status == Status.SUCCEEDED and all(
            flag in help_text.stdout for flag in self.required_flags
        )
        return Availability(
            True, compatible, self.authenticated() if compatible else None, version_number,
            None if compatible else "required non-interactive CLI options are missing",
        )

    def authenticated(self) -> bool | None:
        return None

    def _probe(self, *args: str) -> ProcessResult:
        return self.runner.run([self.executable, *args], self.cwd, self.environment, 12)

    def invocation(self) -> list[str]:
        raise NotImplementedError

    def parse(self, output: bytes) -> str:
        raise NotImplementedError

    def run(self, request: Request) -> Result:
        raw = self.runner.run(
            [self.executable, *self.invocation()], request.workspace, self.environment,
            request.timeout, request.prompt.encode("utf-8"),
        )
        if raw.status != Status.SUCCEEDED:
            status = raw.status
            if status == Status.FAILED:
                status = failure_status(raw.stdout + b"\n" + raw.stderr)
            return Result(self.name, status, raw.elapsed, raw.code, error=status.value)
        try:
            response = self.parse(raw.stdout)
            if not response.strip():
                raise ValueError("empty response")
        except (ValueError, TypeError):
            status = failure_status(raw.stderr)
            if status == Status.FAILED:
                status = Status.INVALID_RESPONSE
            return Result(self.name, status, raw.elapsed, raw.code, error=status.value)
        return Result(self.name, Status.SUCCEEDED, raw.elapsed, raw.code, response=response)


def failure_status(diagnostics: bytes) -> Status:
    if re.search(rb"not (?:logged in|authenticated)|(?:please |to )?(?:log in|sign in) to|authentication (?:failed|required)|no authentication information found|unauthorized|\b401\b", diagnostics, re.I):
        return Status.AUTH_REQUIRED
    if re.search(rb"rate.limit|quota|usage limit|insufficient credits|\b429\b", diagnostics, re.I):
        return Status.LIMIT_REACHED
    return Status.FAILED


class CodexAdapter(CLIAdapter):
    name = "codex"
    version_pattern = rb"(?m)^codex-cli (\d+\.\d+\.\d+\S*)\s*$"
    probe_args = ("exec", "--help")
    required_flags = (b"--json", b"--ephemeral", b"--sandbox", b"--ignore-user-config")

    def authenticated(self) -> bool | None:
        auth = self._probe("login", "status")
        text = auth.stdout + auth.stderr
        if auth.status == Status.SUCCEEDED and b"Logged in" in text:
            return True
        if b"not logged in" in text.lower():
            return False
        return None

    def invocation(self) -> list[str]:
        return [
            "exec", "--json", "--ephemeral", "--ignore-user-config", "--ignore-rules",
            "--sandbox", "read-only", "--disable", "hooks",
            "-c", 'approval_policy="never"', "-c", 'web_search="disabled"',
            "-c", 'shell_environment_policy.inherit="none"', "-",
        ]

    def parse(self, output: bytes) -> str:
        response = ""
        completed = False
        for line in output.splitlines():
            if not line.strip():
                continue
            event = json.loads(line)
            if not isinstance(event, dict):
                raise ValueError("invalid event")
            event_type = event.get("type")
            if event_type == "turn.failed":
                raise ValueError("turn failed")
            if event_type == "turn.completed":
                completed = True
            item = event.get("item")
            if event_type == "item.completed" and isinstance(item, dict):
                if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                    response = item["text"]
        if not completed:
            raise ValueError("missing turn completion")
        return response


class CopilotAdapter(CLIAdapter):
    name = "copilot"
    version_pattern = rb"(?m)^GitHub Copilot CLI (\d+\.\d+\.\d+[^.\s]*)\.?\s*$"
    probe_args = ("--help",)
    required_flags = (
        b"--prompt", b"--available-tools", b"--deny-tool", b"--no-ask-user",
        b"--sync-session", b"--sandbox",
    )

    def invocation(self) -> list[str]:
        # A non-TTY stdin supplies the prompt without putting it in the argv.
        return [
            "--silent", "--no-color", "--no-ask-user", "--no-auto-update",
            "--sync-session=off", "--disable-builtin-mcps", "--disable-mcp-server=computer-use",
            "--available-tools=read", "--deny-tool=shell,write", "--sandbox",
            "--no-custom-instructions", "--log-level=none",
        ]

    def parse(self, output: bytes) -> str:
        return output.decode("utf-8").strip()
