from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol


class Status(StrEnum):
    SUCCEEDED = "succeeded"
    UNAVAILABLE = "unavailable"
    AUTH_REQUIRED = "auth_required"
    LIMIT_REACHED = "limit_reached"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    OUTPUT_LIMIT = "output_limit"
    INVALID_RESPONSE = "invalid_response"


@dataclass(frozen=True)
class Capability:
    non_interactive: bool = True
    structured_result: bool = True
    workspace_write: bool = False


@dataclass(frozen=True)
class Availability:
    installed: bool
    compatible: bool = False
    authenticated: bool | None = None
    version: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class Request:
    prompt: str
    workspace: Path
    timeout: float


@dataclass(frozen=True)
class Result:
    agent: str
    status: Status
    elapsed_seconds: float = 0.0
    exit_code: int | None = None
    response: str | None = None
    error: str | None = None


class Agent(Protocol):
    name: str
    capability: Capability

    def availability(self) -> Availability: ...

    def run(self, request: Request) -> Result: ...


@dataclass
class MockAgent:
    response: str = "MOCK_OK"
    status: Status = Status.SUCCEEDED
    name = "mock"
    capability = Capability()

    def availability(self) -> Availability:
        return Availability(installed=True, compatible=True, version="mock")

    def run(self, request: Request) -> Result:
        if self.status == Status.SUCCEEDED:
            return Result(self.name, self.status, response=self.response)
        return Result(self.name, self.status, error="injected mock failure")
