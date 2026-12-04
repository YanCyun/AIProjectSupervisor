import re
from pathlib import PurePosixPath

from .tasks import fingerprint

BROKERED_AGENT_BLOCK = ("CAPABILITY_BLOCKED: the production Codex tool policy and brokered "
                         "session lifecycle have not been fully verified")

OPERATIONS = frozenset({"add", "modify", "delete", "rename"})
NATIVE_AGENT_BLOCK = ("SECURITY_BLOCKED: native developer tools require verified isolation "
                      "from provider credentials and provider network access")
from .orchestration import FALLBACK_ELIGIBLE, REGISTRY
from .budget import limits

PROVIDERS = frozenset(REGISTRY)
RESERVED = frozenset({".git", ".runtime", ".env", ".ssh", ".codex", ".copilot", ".netrc"})
SECRET = re.compile(
    rb"-----BEGIN [A-Z ]*PRIVATE KEY-----|"
    rb"(?:gh[pousr]_|github_pat_|sk-(?:proj-)?)[a-zA-Z0-9_-]{16,}|"
    rb"(?im:(?:api[_-]?key|access[_-]?token|password)\s*[:=]\s*['\"][^'\"\r\n]{12,}['\"])"
)
SHA = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})\Z")
BUDGET = {
    "fix_rounds": 3, "developer": 4, "reviewer": 4, "wall_seconds": 3600,
    "provider_timeout": 600, "evidence_bytes": 1_048_576,
}


class PolicyViolation(ValueError):
    """The operation crosses a hard policy boundary."""


def relative_path(value: str) -> str:
    if (
        not isinstance(value, str) or not value or value.startswith("/")
        or "\\" in value or any(ord(char) < 32 or ord(char) == 127 for char in value)
        or any(part in {"", ".", ".."} for part in value.split("/"))
    ):
        raise PolicyViolation("invalid repository-relative path")
    return value


def allow_path(path: str, spec: dict) -> None:
    relative_path(path)
    parts = PurePosixPath(path).parts
    reserved = any(part.lower() in RESERVED or part.lower().startswith(".env.") for part in parts)
    sensitive_extension = PurePosixPath(path).suffix.lower() in {".pem", ".key", ".p12", ".pfx"}
    contains = lambda entry: path == entry or path.startswith(entry + "/")
    if reserved or sensitive_extension or any(map(contains, spec["forbidden_paths"])):
        raise PolicyViolation(f"forbidden path: {path}")
    if not any(map(contains, spec["allowed_paths"])):
        raise PolicyViolation(f"path outside task allowlist: {path}")


def allow_operation(name: str, spec: dict) -> None:
    if name not in spec["allowed_operations"] or name in spec["forbidden_operations"]:
        raise PolicyViolation(f"unauthorized operation: {name}")


def nonempty_strings(values, field: str) -> list[str]:
    if not isinstance(values, list) or not values or any(not isinstance(v, str) or not v.strip() for v in values):
        raise ValueError(f"{field} must be a nonempty string list")
    return values


def validate_spec(raw: dict) -> dict:
    spec = {**raw}
    for key in ("project_id", "title"):
        if not isinstance(spec[key], str) or not spec[key].strip():
            raise ValueError(f"invalid {key}")
    for key in ("requirements", "acceptance_criteria", "allowed_paths"):
        nonempty_strings(spec[key], key)
    spec["forbidden_paths"] = raw.get("forbidden_paths", [])
    for p in spec["allowed_paths"] + spec["forbidden_paths"]:
        relative_path(p)
    spec["allowed_operations"] = raw.get("allowed_operations", ["add", "modify"])
    spec["forbidden_operations"] = raw.get("forbidden_operations", [])
    if set(spec["allowed_operations"] + spec["forbidden_operations"]) - OPERATIONS:
        raise ValueError("invalid filesystem operation")
    if not SHA.fullmatch(spec["baseline"]):
        raise ValueError("baseline must be a full lower-case commit SHA")
    for role, name in (("developer", "codex"), ("reviewer", "codex")):
        spec[role] = raw.get(role, name)
        if spec[role] not in PROVIDERS:
            raise ValueError(f"unsupported {role} provider")
    routing = raw.get("routing", {})
    if not isinstance(routing, dict) or set(routing) - {"developer", "reviewer"}:
        raise ValueError("invalid routing policy")
    spec["routing"] = {}
    for role in ("developer", "reviewer"):
        plan = {"providers": [spec[role]], "fallback_on": [], "required": [], "max_fallback": 0,
                **routing.get(role, {})}
        names = nonempty_strings(plan["providers"], "authorized providers")
        if (names[0] != spec[role] or len(names) != len(set(names)) or len(names) > 2
                or set(names) - PROVIDERS or type(plan["max_fallback"]) is not int
                or not 0 <= plan["max_fallback"] <= 1 or set(plan["fallback_on"]) - FALLBACK_ELIGIBLE):
            raise ValueError("invalid bounded routing authorization")
        if raw.get("fixed_candidate") and (len(names) != 1 or plan["max_fallback"]):
            raise ValueError("fixed candidate trial cannot fallback")
        spec["routing"][role] = plan
    mode = raw.get("developer_mode", "PROPOSAL")
    if mode not in ("PROPOSAL", "NATIVE_AGENT", "BROKERED_AGENT"):
        raise ValueError("invalid developer execution mode")
    if mode in {"NATIVE_AGENT", "BROKERED_AGENT"} and (
        spec["routing"]["developer"]["providers"] != ["codex"]
        or spec["routing"]["developer"]["max_fallback"]
        or spec["routing"]["developer"]["fallback_on"]
        or raw.get("fixed_candidate") is not None
        or "developer_tools" in raw
    ):
        raise ValueError("agent mode requires an exclusive Codex developer and no proposal tool plan")
    if mode == "BROKERED_AGENT":
        call_limit = raw.get("tool_call_limit", 40)
        if type(call_limit) is not int or not 1 <= call_limit <= 40:
            raise ValueError("invalid broker call limit")
        spec["tool_call_limit"] = call_limit
    spec["execution_budget"] = limits(raw.get("execution_budget", {}))
    budget = raw.get("budget", {})
    if set(budget) - BUDGET.keys():
        raise ValueError("unsupported budget field")
    spec["budget"] = {**BUDGET, **budget}
    fixed = spec.get("fixed_candidate")
    if fixed is not None and (
        not isinstance(fixed, str) or not SHA.fullmatch(fixed) or fixed == spec["baseline"]
        or spec["budget"]["developer"] != 0 or spec["budget"]["reviewer"] != 1
        or spec["budget"]["fix_rounds"] != 0
    ):
        raise ValueError("fixed candidate requires an exact SHA and a single review-only budget")
    for key, value in spec["budget"].items():
        if type(value) is not int or not (int(key != "fix_rounds" and not (key == "developer" and fixed is not None)) <= value <= BUDGET[key] * 4):
            raise ValueError(f"invalid {key} budget")
    if spec["budget"]["provider_timeout"] > 600:
        raise ValueError("provider timeout exceeds 600 seconds")
    spec["semantic_rules"] = raw.get("semantic_rules", [])
    spec["manual_rules"] = raw.get("manual_rules", [])
    spec["allow_medium"] = raw.get("allow_medium", False)
    if type(spec["allow_medium"]) is not bool:
        raise ValueError("allow_medium must be Boolean")
    if "developer_tools" in raw:
        from .tools import tool_plan
        if spec.get("fixed_candidate"):
            raise ValueError("fixed candidate review cannot execute developer tools")
        spec["developer_tools"] = tool_plan(raw["developer_tools"])
    spec["tests"] = [test_spec(entry) for entry in raw["tests"]]
    if not any(t["required"] for t in spec["tests"]):
        raise ValueError("at least one required test is needed")
    return spec


def test_spec(raw: dict) -> dict:
    test = {"cwd": ".", "timeout": 30, "exit_code": 0, "required": True,
            "evidence": None, "environment": {}, **raw}
    nonempty_strings(test["argv"], "test argv")
    if test["cwd"] != ".":
        relative_path(test["cwd"])
    if type(test["timeout"]) is not int or not 1 <= test["timeout"] <= 600:
        raise ValueError("invalid test timeout")
    if type(test["exit_code"]) is not int or not 0 <= test["exit_code"] <= 125:
        raise ValueError("invalid expected exit code")
    if type(test["required"]) is not bool:
        raise ValueError("test required flag must be Boolean")
    evidence = test["evidence"]
    if evidence is not None and (not isinstance(evidence, str) or not evidence or len(evidence) > 1024):
        raise ValueError("invalid expected evidence marker")
    for key, value in test["environment"].items():
        if key not in {"LANG", "LC_ALL", "PYTHONHASHSEED", "PYTHONUTF8", "TZ"} or not isinstance(value, str):
            raise ValueError("test environment variable is outside the allowlist")
    return test


def policy_snapshot(spec: dict, documents: dict) -> dict:
    return {"version": "0.2.0", "policy": spec, "documents": documents,
            "documents_sha": fingerprint(documents)}


def content_check(data: bytes) -> str:
    if SECRET.search(data):
        raise PolicyViolation("credential pattern detected")
    try:
        if b"\0" not in data:
            data.decode("utf-8")
            return "text"
    except UnicodeError:
        pass
    return "binary"
