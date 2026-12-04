"""Experimental, injected-transport Claude adapter. No executable runner."""
import json
from typing import Callable

from ..agent import Availability, Capability, Request, Result, Status

class ClaudeFixtureAdapter:
    name = "claude"
    capability = Capability()

    def __init__(self, transport: Callable[[Request], bytes]):
        self.transport = transport

    def availability(self) -> Availability:
        return Availability(False, reason="experimental; injected offline transport only")

    def run(self, request: Request) -> Result:
        try:
            event = json.loads(self.transport(request))
        except (ValueError, TypeError):
            return Result(self.name, Status.INVALID_RESPONSE)
        if not isinstance(event, dict) or event.get("type") != "result":
            return Result(self.name, Status.INVALID_RESPONSE)
        if event.get("is_error") is not False or event.get("subtype") != "success":
            return Result(self.name, Status.FAILED)
        if not isinstance(event.get("structured_output"), dict):
            return Result(self.name, Status.INVALID_RESPONSE)
        return Result(self.name, Status.SUCCEEDED, response=json.dumps(event["structured_output"]))
