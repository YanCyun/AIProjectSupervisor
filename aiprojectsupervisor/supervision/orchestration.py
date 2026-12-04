"""Provider metadata and deterministic, explicit routing decisions."""
from dataclasses import asdict, dataclass
from enum import StrEnum
import time

from ..agent import Status
from .tasks import fingerprint


class Capability(StrEnum):
    SUPPORTED = "SUPPORTED"
    UNSUPPORTED = "UNSUPPORTED"
    UNKNOWN = "UNKNOWN"
    EXPERIMENTAL = "EXPERIMENTAL"
    VERIFIED = "VERIFIED"


class FailureKind(StrEnum):
    AUTH_REQUIRED = "AUTH_REQUIRED"
    AUTH_EXPIRED = "AUTH_EXPIRED"
    QUOTA_EXHAUSTED = "QUOTA_EXHAUSTED"
    RATE_LIMITED = "RATE_LIMITED"
    PROVIDER_UNAVAILABLE = "PROVIDER_UNAVAILABLE"
    TIMEOUT = "TIMEOUT"
    TRANSPORT_ERROR = "TRANSPORT_ERROR"
    INVALID_RESPONSE = "INVALID_RESPONSE"
    UNSUPPORTED_CAPABILITY = "UNSUPPORTED_CAPABILITY"
    RESOURCE_BLOCKED = "RESOURCE_BLOCKED"
    SECURITY_VIOLATION = "SECURITY_VIOLATION"
    UNKNOWN = "UNKNOWN"


FALLBACK_ELIGIBLE = {
    FailureKind.AUTH_REQUIRED, FailureKind.AUTH_EXPIRED, FailureKind.QUOTA_EXHAUSTED,
    FailureKind.RATE_LIMITED, FailureKind.PROVIDER_UNAVAILABLE, FailureKind.TIMEOUT,
    FailureKind.TRANSPORT_ERROR, FailureKind.INVALID_RESPONSE, FailureKind.UNSUPPORTED_CAPABILITY,
}
ROLE_PREFERENCES = {"developer": ("codex",), "reviewer": ("codex", "copilot")}
SECURITY = ("read_only", "sandbox", "session_isolation", "evidence")


@dataclass(frozen=True)
class Evidence:
    state: Capability
    source: str
    method: str
    verified_at: str | None
    version: str | None


@dataclass(frozen=True)
class Descriptor:
    provider_id: str
    adapter_version: str
    cli_version: str | None
    available_models: tuple[str, ...] | None
    model_identity: str | None
    supported_roles: tuple[str, ...]
    authentication_method: str
    capabilities: dict[str, Evidence]

    def for_versions(self, cli_version: str | None, adapter_version: str) -> "Descriptor":
        if cli_version == self.cli_version and adapter_version == self.adapter_version:
            return self
        invalid = {name: Evidence(Capability.UNKNOWN, "version changed", "reverify", None, cli_version)
                   for name in self.capabilities}
        return Descriptor(self.provider_id, adapter_version, cli_version, None, None,
                          self.supported_roles, self.authentication_method, invalid)


def descriptor(provider, version, roles, auth, *, schema, experimental=False) -> Descriptor:
    supported = {"event_stream", "read_only", "sandbox", "session_isolation", "timeout",
                 "cancellation", "streaming", "evidence", "non_interactive"}
    basic = {*supported, "native_structured_output", "json_schema", "tool_calling", "writable",
             "model_identity", "available_models", "quota"}
    caps = {}
    for key in basic:
        state = Capability.UNKNOWN
        if key in supported:
            state = Capability.SUPPORTED
        if key in {"native_structured_output", "json_schema"}:
            state = Capability.SUPPORTED if schema else Capability.UNSUPPORTED
        if key in {"tool_calling", "writable"}:
            state = Capability.UNSUPPORTED  # proposal transport has tools disabled
        if experimental:
            state = Capability.EXPERIMENTAL
        source = "pinned CLI help and isolated acceptance" if version else "offline interface"
        method, stamp = "adapter contract", None
        if not experimental and provider in {"codex", "copilot"} and key in SECURITY:
            state = Capability.VERIFIED
            method, stamp = "observed isolated task transport", "2026-12-04"
        caps[key] = Evidence(state, source, method, stamp, version)
    return Descriptor(provider, "0.3-dev", version, None, None, roles, auth, caps)


REGISTRY = {
    "codex": descriptor("codex", "0.173.0", ("developer", "reviewer"), "ChatGPT device authorization", schema=True),
    "copilot": descriptor("copilot", "1.0.120", ("reviewer",), "GitHub device authorization", schema=False),
    "mock": descriptor("mock", None, ("developer", "reviewer"), "not required", schema=False),
    "claude": descriptor("claude", None, ("developer", "reviewer"), "Claude Code login", schema=True, experimental=True),
}


@dataclass(frozen=True)
class Quota:
    source: str = "unavailable"
    kind: str = "subscription"
    used: int | None = None
    remaining: int | None = None
    reset_at: float | None = None
    observed_at: float | None = None
    freshness: int = 0
    confidence: str = "UNKNOWN"
    cooldown_until: float | None = None
    reserved: int = 0

    def fresh(self, now: float) -> bool:
        return bool(
            self.confidence == "VERIFIED" and self.observed_at is not None
            and 0 <= now - self.observed_at <= self.freshness
            and (self.reset_at is None or now < self.reset_at)
        )

    def failure(self, now: float) -> FailureKind | None:
        if self.cooldown_until is not None and now < self.cooldown_until:
            return FailureKind.RATE_LIMITED
        if self.fresh(now) and self.remaining is not None and self.remaining <= self.reserved:
            return FailureKind.QUOTA_EXHAUSTED
        return None

    def summary(self, now: float) -> dict:
        return {**asdict(self), "effective_confidence": "VERIFIED" if self.fresh(now) else "UNKNOWN"}


@dataclass(frozen=True)
class Availability:
    available: bool
    auth_failure: FailureKind | None = None
    quota: Quota = Quota()
    healthy: bool = True
    paid_api: bool = False


def classify(status: Status, detail: str | None = None) -> FailureKind:
    if detail == "SEMANTIC_VALIDATION_FAILED":
        return FailureKind.SECURITY_VIOLATION
    if detail == "EVIDENCE_INCOMPLETE":
        return FailureKind.UNKNOWN
    if detail in {failure.value for failure in FailureKind}:
        return FailureKind(detail)
    return {
        Status.AUTH_REQUIRED: FailureKind.AUTH_REQUIRED,
        Status.LIMIT_REACHED: FailureKind.QUOTA_EXHAUSTED,
        Status.UNAVAILABLE: FailureKind.PROVIDER_UNAVAILABLE,
        Status.TIMED_OUT: FailureKind.TIMEOUT,
        Status.FAILED: FailureKind.TRANSPORT_ERROR,
        Status.INVALID_RESPONSE: FailureKind.INVALID_RESPONSE,
        Status.OUTPUT_LIMIT: FailureKind.INVALID_RESPONSE,
    }.get(status, FailureKind.UNKNOWN)


def route(role: str, policy: dict, observations: dict[str, Availability], *,
          registry=REGISTRY, remaining: int, resources_ok: bool = True, now=None) -> dict:
    now = time.time() if now is None else now
    ordered = policy["providers"]
    required = list(dict.fromkeys((*SECURITY, *policy.get("required", []))))
    rejects = []
    selected = None
    for index, name in enumerate(ordered):
        if index > policy.get("max_fallback", 0):
            break
        item = registry.get(name)
        observed = observations.get(name, Availability(False))
        failure = None
        if not resources_ok:
            failure = FailureKind.RESOURCE_BLOCKED
        elif not remaining or observed.paid_api:
            failure = FailureKind.SECURITY_VIOLATION
        elif not item or role not in item.supported_roles or any(
            key not in item.capabilities or item.capabilities[key].state not in {Capability.VERIFIED, Capability.SUPPORTED}
            for key in required
        ):
            failure = FailureKind.UNSUPPORTED_CAPABILITY
        elif not observed.available or not observed.healthy:
            failure = FailureKind.PROVIDER_UNAVAILABLE
        elif observed.auth_failure is not None:
            failure = observed.auth_failure
        else:
            failure = observed.quota.failure(now)
        if failure is None:
            selected = item
            break
        rejects.append({"provider": name, "reason": failure})
        if failure not in FALLBACK_ELIGIBLE or failure not in policy.get("fallback_on", []):
            break
    return {
        "selected_provider": selected.provider_id if selected else None,
        "selected_model": selected.model_identity if selected else None,
        "reason": "first authorized capable provider" if selected else "no authorized capable provider",
        "rejected": rejects, "required": required, "policy_sha": fingerprint(policy),
        "capability_evidence": {key: asdict(selected.capabilities[key]) for key in required} if selected else {},
        "effective_quota": observations[selected.provider_id].quota.summary(now) if selected else None,
    }


def fallback_allowed(policy: dict, failure: FailureKind, used: int, remaining: int) -> bool:
    return bool(remaining and used < policy.get("max_fallback", 0) <= 1
                and failure in FALLBACK_ELIGIBLE and failure in policy.get("fallback_on", []))
