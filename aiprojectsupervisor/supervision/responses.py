"""Provider completion and deterministic response normalization."""
import json
import re
from dataclasses import dataclass
from enum import StrEnum

DECODER_VERSION = "5"
SCHEMA_VERSION = "2"
PROMPT_VERSION = "3"
VERDICTS = ("APPROVE", "REQUEST_CHANGES", "BLOCKED", "INCONCLUSIVE")
SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO")
FINDING_STRINGS = ("id", "category", "file", "description", "evidence", "expected", "fix", "requirement_id")
DEVELOPER_LISTS = ("changed_files", "tests_executed", "test_results", "known_limitations", "unresolved_issues")


class Failure(StrEnum):
    TRANSPORT_ERROR = "TRANSPORT_ERROR"
    OUTPUT_TRUNCATED = "OUTPUT_TRUNCATED"
    INCOMPLETE_STREAM = "INCOMPLETE_STREAM"
    FINAL_MESSAGE_MISSING = "FINAL_MESSAGE_MISSING"
    INVALID_JSON = "INVALID_JSON"
    AMBIGUOUS_RESPONSE = "AMBIGUOUS_RESPONSE"
    SCHEMA_VALIDATION_FAILED = "SCHEMA_VALIDATION_FAILED"
    SEMANTIC_VALIDATION_FAILED = "SEMANTIC_VALIDATION_FAILED"
    EVIDENCE_INCOMPLETE = "EVIDENCE_INCOMPLETE"


class ResponseError(ValueError):
    def __init__(self, detail: Failure):
        super().__init__(detail.value)
        self.detail = detail


STRING = {"type": "string"}


def object_schema(properties: dict) -> dict:
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def array_schema(items: dict) -> dict:
    return {"type": "array", "items": items}


ROLE_SCHEMAS = {
    "developer": object_schema({
        "implementation_summary": STRING,
        **{key: array_schema(STRING) for key in DEVELOPER_LISTS},
        "candidate_commit": {"type": "null"},
        "completion_claim": {"type": "boolean"},
        "edits": array_schema(object_schema({"path": STRING, "content": {"type": ["string", "null"]}})),
    }),
    "reviewer": object_schema({
        "verdict": {"type": "string", "enum": list(VERDICTS)},
        "findings": array_schema(object_schema({
            **{key: STRING for key in FINDING_STRINGS},
            "severity": {"type": "string", "enum": list(SEVERITIES)},
            "lines": {"type": ["array", "null"], "items": {"type": "integer"}},
        })),
    }),
}

ROLE_EXAMPLES = {
    "developer": {"implementation_summary": "Describe verified edits", "changed_files": [],
                  "tests_executed": [], "test_results": [], "known_limitations": [],
                  "unresolved_issues": [], "candidate_commit": None, "completion_claim": False, "edits": []},
    "reviewer": {"verdict": "INCONCLUSIVE", "findings": []},
}


def unique(items: list) -> dict:
    result = {}
    for key, value in items:
        if key in result:
            raise ResponseError(Failure.AMBIGUOUS_RESPONSE)
        result[key] = value
    return result


def reject_constant(_value):
    raise ResponseError(Failure.INVALID_JSON)


JSON = json.JSONDecoder(object_pairs_hook=unique, parse_constant=reject_constant)
FENCE = re.compile(r"```(?:json)?[ \t]*\n(.+?)\n```", re.DOTALL)


def normalize(text: str) -> dict:
    text = text.removeprefix("\ufeff").replace("\r\n", "\n").strip()
    if fence := FENCE.fullmatch(text):
        if len(list(FENCE.finditer(text))) != 1:
            raise ResponseError(Failure.AMBIGUOUS_RESPONSE)
        text = fence[1].strip()
    elif len(list(FENCE.finditer(text))) > 1:
        raise ResponseError(Failure.AMBIGUOUS_RESPONSE)
    try:
        value, end = JSON.raw_decode(text)
    except (json.JSONDecodeError, RecursionError):
        raise ResponseError(Failure.INVALID_JSON) from None
    tail = text[end:].strip()
    if tail:
        try:
            JSON.raw_decode(tail)
        except (json.JSONDecodeError, RecursionError):
            raise ResponseError(Failure.INVALID_JSON) from None
        raise ResponseError(Failure.AMBIGUOUS_RESPONSE)
    if not isinstance(value, dict):
        raise ResponseError(Failure.SCHEMA_VALIDATION_FAILED)
    return value


COPILOT_ENVELOPE_VERSION = "copilot-json-fence/1"
NEUTRAL_PREFIXES = frozenset({"", "Here is the structured review:", "The structured review follows:"})
NEUTRAL_SUFFIXES = frozenset({"", "End of structured response.", "The JSON block contains the structured review."})


def copilot_envelope(text: str) -> dict:
    """Accept framing only from a small vocabulary without review assertions."""
    text = text.removeprefix("\ufeff").replace("\r\n", "\n").strip()
    candidates = list(FENCE.finditer(text))
    if len(candidates) != 1:
        raise ResponseError(Failure.AMBIGUOUS_RESPONSE if candidates else Failure.INVALID_JSON)
    candidate = candidates[0]
    if text[:candidate.start()].strip() not in NEUTRAL_PREFIXES or text[candidate.end():].strip() not in NEUTRAL_SUFFIXES:
        raise ResponseError(Failure.AMBIGUOUS_RESPONSE)
    return normalize(candidate[1])


@dataclass(frozen=True)
class Decoded:
    text: str
    model: str | None = None


def public_model(value) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"(?:gpt|o[134]|claude|gemini)[a-zA-Z0-9_.-]{1,70}", value):
        return value
    return None


def events(data: bytes):
    try:
        text = data.decode("utf-8-sig")
    except UnicodeError:
        raise ResponseError(Failure.INVALID_JSON) from None
    ids = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            event = JSON.decode(line)
        except (json.JSONDecodeError, RecursionError):
            raise ResponseError(Failure.INCOMPLETE_STREAM) from None
        if not isinstance(event, dict) or not isinstance(event.get("type"), str):
            raise ResponseError(Failure.INVALID_JSON)
        identity = event.get("id")
        if isinstance(identity, str):
            previous = ids.get(identity)
            if previous is not None:
                if previous != event or event["type"].startswith("turn."):
                    raise ResponseError(Failure.AMBIGUOUS_RESPONSE)
                continue
            ids[identity] = event
        yield event


def one_message(messages: dict) -> Decoded:
    if not messages:
        raise ResponseError(Failure.FINAL_MESSAGE_MISSING)
    if len(messages) != 1:
        raise ResponseError(Failure.AMBIGUOUS_RESPONSE)
    item = next(iter(messages.values()))
    if not item.text.strip():
        raise ResponseError(Failure.FINAL_MESSAGE_MISSING)
    return item


def codex_reconnect_notice(event: dict) -> bool:
    message = event.get("message")
    if set(event) != {"type", "message"} or not isinstance(message, str) or len(message) > 1024:
        return False
    match = re.fullmatch(r"Reconnecting\.\.\. ([1-5])/([1-5]) "
                         r"\(stream disconnected before completion: Transport error: [^\r\n]+\)", message)
    return bool(match and int(match[1]) <= int(match[2]))


def codex_events(data: bytes, *, brokered=False, controlled=False) -> Decoded:
    started = completed = False
    messages = {}
    open_items = {}
    finished_items = {}
    for event in events(data):
        kind = event["type"]
        if kind == "error" and controlled and not completed and codex_reconnect_notice(event):
            continue
        if completed:
            raise ResponseError(Failure.AMBIGUOUS_RESPONSE if kind.startswith("turn.") else Failure.INCOMPLETE_STREAM)
        if kind == "turn.started":
            if started:
                raise ResponseError(Failure.AMBIGUOUS_RESPONSE)
            started = True
        elif kind == "turn.completed":
            if not started or open_items:
                raise ResponseError(Failure.INCOMPLETE_STREAM)
            completed = True
        elif kind.startswith("turn.") or kind == "error":
            raise ResponseError(Failure.INCOMPLETE_STREAM)
        item = event.get("item")
        if kind in {"item.started", "item.updated", "item.completed"}:
            if not isinstance(item, dict):
                raise ResponseError(Failure.INCOMPLETE_STREAM)
            # Exec can emit a local warning as a completed error item before turn start.
            if not started and kind == "item.completed" and item.get("type") == "error":
                continue
            key, item_type = item.get("id"), item.get("type")
            if not started or not isinstance(key, str) or not key or not isinstance(item_type, str):
                raise ResponseError(Failure.INCOMPLETE_STREAM)
            identity = (item_type, item.get("server"), item.get("tool"))
            if key in finished_items:
                if kind != "item.completed" or item != finished_items[key]:
                    raise ResponseError(Failure.AMBIGUOUS_RESPONSE)
                continue
            if key in open_items and identity != open_items[key]:
                raise ResponseError(Failure.AMBIGUOUS_RESPONSE)
            if kind == "item.started":
                if key in open_items:
                    raise ResponseError(Failure.AMBIGUOUS_RESPONSE)
                open_items[key] = identity
            elif kind == "item.updated":
                if key not in open_items:
                    raise ResponseError(Failure.INCOMPLETE_STREAM)
            else:
                open_items.pop(key, None)
                finished_items[key] = item
            if brokered and item_type == "mcp_tool_call":
                from .broker import ARGUMENTS
                if item.get("server") != "broker" or item.get("tool") not in ARGUMENTS:
                    raise ResponseError(Failure.SEMANTIC_VALIDATION_FAILED)
                if kind == "item.completed" and (item.get("status") != "completed" or item.get("error")):
                    raise ResponseError(Failure.SEMANTIC_VALIDATION_FAILED)
                continue
            if item_type in {"command_execution", "file_change", "mcp_tool_call", "web_search"}:
                raise ResponseError(Failure.SEMANTIC_VALIDATION_FAILED)
            if kind == "item.completed" and item_type == "agent_message":
                if not isinstance(item.get("text"), str):
                    raise ResponseError(Failure.INCOMPLETE_STREAM)
                messages[key] = Decoded(item["text"], public_model(item.get("model")))
    if not completed:
        raise ResponseError(Failure.INCOMPLETE_STREAM)
    return one_message(messages)


def copilot_events(data: bytes) -> Decoded:
    turn = None
    completed = False
    messages = {}
    deltas = {}
    for event in events(data):
        kind = event["type"]
        payload = event.get("data", {})
        if not isinstance(payload, dict):
            raise ResponseError(Failure.INVALID_JSON)
        if kind in {"session.error", "abort"} or (kind == "session.idle" and payload.get("aborted")):
            raise ResponseError(Failure.INCOMPLETE_STREAM)
        if kind == "session.task_complete" and payload.get("success") is False:
            raise ResponseError(Failure.INCOMPLETE_STREAM)
        if kind == "result":
            codes = [obj["exitCode"] for obj in (event, payload) if "exitCode" in obj]
            if any(type(code) is not int or code != 0 for code in codes):
                raise ResponseError(Failure.INCOMPLETE_STREAM)
        if kind == "assistant.usage" and (
            payload.get("finishReason") in ("length", "content_filter")
            or payload.get("contentFilterTriggered") is True
        ):
            raise ResponseError(Failure.OUTPUT_TRUNCATED)
        if kind.startswith("tool.") or payload.get("toolRequests"):
            raise ResponseError(Failure.SEMANTIC_VALIDATION_FAILED)
        if kind == "assistant.turn_start":
            if turn is not None or not isinstance(payload.get("turnId"), str):
                raise ResponseError(Failure.AMBIGUOUS_RESPONSE)
            turn = payload["turnId"]
        if kind == "assistant.turn_end":
            if completed or turn is None or payload.get("turnId") != turn:
                raise ResponseError(Failure.INCOMPLETE_STREAM)
            completed = True
        if kind in {"assistant.message_delta", "assistant.message"}:
            key = payload.get("messageId")
            if completed or turn is None or payload.get("turnId", turn) != turn or not isinstance(key, str):
                raise ResponseError(Failure.INCOMPLETE_STREAM)
            if kind == "assistant.message_delta":
                fragment = payload.get("deltaContent")
                if key in messages or not isinstance(fragment, str):
                    raise ResponseError(Failure.INCOMPLETE_STREAM)
                deltas.setdefault(key, []).append(fragment)
                continue
            # A final envelope binds any collected fragments to the message id.
            assembled = "".join(deltas.get(key, ()))
            final = payload.get("content")
            if final is None and assembled:
                final = assembled
            if not isinstance(final, str):
                raise ResponseError(Failure.FINAL_MESSAGE_MISSING)
            if assembled and assembled != final:
                raise ResponseError(Failure.AMBIGUOUS_RESPONSE)
            message = Decoded(final, public_model(payload.get("model")))
            if key in messages and messages[key] != message:
                raise ResponseError(Failure.AMBIGUOUS_RESPONSE)
            messages[key] = message
    if not completed or deltas.keys() - messages.keys():
        raise ResponseError(Failure.INCOMPLETE_STREAM)
    return one_message(messages)


def decode(provider: str, data: bytes) -> Decoded:
    if provider == "codex":
        return codex_events(data)
    if provider == "codex-brokered":
        return codex_events(data, brokered=True, controlled=True)
    if provider == "codex-controlled":
        return codex_events(data, controlled=True)
    if provider == "copilot":
        return copilot_events(data)
    try:
        return Decoded(data.decode("utf-8-sig"))
    except UnicodeError:
        raise ResponseError(Failure.INVALID_JSON) from None
