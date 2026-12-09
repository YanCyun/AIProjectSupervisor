import json
import unittest

from aiprojectsupervisor.supervision.responses import ResponseError, decode


START = {"type": "turn.started"}
DONE = {"type": "turn.completed"}
MESSAGE = {"type": "item.completed", "item": {"id": "result", "type": "agent_message", "text": "{}"}}
TOOL = {"id": "tool", "type": "mcp_tool_call", "server": "broker", "tool": "workspace_list"}


def stream(*items):
    return b"\n".join(json.dumps(item).encode() for item in items) + b"\n"


class CodexLifecycleTests(unittest.TestCase):
    def test_extra_or_incomplete_turn_rejected(self):
        for wire in ("codex", "codex-controlled", "codex-brokered"):
            for items in (
                (START, START, MESSAGE, DONE),
                ({**START, "id": "turn-start"}, {**START, "id": "turn-start"}, MESSAGE, DONE),
                (MESSAGE, DONE),
                (START, MESSAGE, DONE, START),
                (START, MESSAGE, DONE, DONE),
                (START, MESSAGE),
                (START, MESSAGE, {"type": "turn.failed"}),
                (START, {"type": "turn.cancelled"}, MESSAGE, DONE),
            ):
                with self.subTest(wire=wire, items=items), self.assertRaises(ResponseError):
                    decode(wire, stream(*items))

    def test_item_pairing_and_identity(self):
        started = {"type": "item.started", "item": TOOL}
        finished = {"type": "item.completed", "item": {**TOOL, "status": "completed"}}
        self.assertEqual(decode("codex-brokered", stream(START, started, finished, MESSAGE, DONE)).text, "{}")
        for items in (
            (started, MESSAGE),
            (started, finished, {**finished, "item": {**finished["item"], "tool": "workspace_read"}}, MESSAGE),
            (started, {**finished, "item": {**finished["item"], "tool": "workspace_read"}}, MESSAGE),
            (finished, started, MESSAGE),
        ):
            with self.subTest(items=items), self.assertRaises(ResponseError):
                decode("codex-brokered", stream(START, *items, DONE))

    def test_supported_duplicates_and_strict_result(self):
        duplicate = {**MESSAGE, "id": "event"}
        self.assertEqual(decode("codex-controlled", stream(START, duplicate, duplicate, DONE)).text, "{}")
        self.assertEqual(decode("codex", stream(START, MESSAGE, MESSAGE, DONE)).text, "{}")
        commentary = {"type": "item.completed", "item": {"id": "comment", "type": "agent_message", "text": "progress"}}
        with self.assertRaises(ResponseError):
            decode("codex-brokered", stream(START, commentary, MESSAGE, DONE))
