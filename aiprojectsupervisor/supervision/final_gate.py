"""Authorization check for the single, locked V0.3 live acceptance profile."""
import hashlib
import json
import os
import re
import stat
from datetime import datetime, timezone
from pathlib import Path

from ..settings import ResourceBlocked
from .arena import check_provider_window
from .broker_task import PIPELINE
from .codex_runtime import EXECUTABLE_SHA256, PACKAGE_SHA256, VERSION, pinned_install
from .policy import BROKERED_AGENT_BLOCK
from .runtime_ca import runtime_ca_manifest
from .sandbox import SandboxUnavailable
from .worktrees import git

BASELINE = "9e2c50a64a65bf93a7f82388611af770fc2f4597"
REQUIRED_TEST = "92b139d743b9464ebe5fd442f002039b4926465d15661e2e183843654e70d7b2"
CLEANUP_SECONDS = 300
RUNTIME = {"executable_sha256": EXECUTABLE_SHA256, "package_sha256": PACKAGE_SHA256}
RETRY_POLICY = {"supervisor_retry": "disabled", "provider_transport_retry": "provider_managed_bounded",
                "provider_fallback": "disabled", "operation_replay": "disabled"}
REQUIRED_RESULTS = (
    "test_controlled_egress_via_actual_codex_task", "test_actual_codex_crash_revokes_egress_and_preserves_usage",
    "test_worker_build_crash_with_active_egress", "test_independent_build_crash_after_egress_closed",
    "test_import_crash_before_writes", "test_import_crash_after_first_write", "test_import_crash_after_last_write",
    "test_controlled_reviewer_role_uses_pinned_cli_and_own_session",
    "test_isolated_peer_can_only_use_its_mounted_session", "test_parallel_handlers_cannot_exceed_concurrency_budget",
    "test_isolated_proxy_enforces_authorized_connection_and_entry_budgets",
    "test_isolated_proxy_denies_public_and_host_bypass_and_revokes",
    "test_production_dns_answers_validate_as_a_set_and_dial_numeric_once",
    "test_session_expiration_refuses_later_entries", "test_reservation_fsync_failure_prevents_upstream_dial",
    "test_supervisor_crash_after_reservation_before_connect", "test_supervisor_crash_after_connect_before_outcome",
    "test_supervisor_crash_before_outcome_close_is_persisted",
    "test_actual_runtime_is_read_only_inside_sandbox", "test_pinned_runtime_ignores_path_and_global_drift",
    "test_resource_and_volume_guard", "test_transport_recovers_inside_one_cli_invocation",
    "test_transport_timeout_does_not_restart_cli", "test_replayed_mutation_with_fresh_rpc_id_is_denied",
    "test_tool_budget_cannot_reset_inside_session",
    "test_pinned_cli_ca_differential", "test_ca_preflight_negative_cases",
    "test_ca_mount_is_read_only_and_isolated",
    "test_valid_authorization_window",
    "test_window_not_yet_open",
    "test_expired_window",
    "test_revoked_authorization",
    "test_scope_mismatch",
    "test_missing_authorization",
    "test_policy_fingerprint_mismatch",
    "test_freeze_blocks_heavy_work",
    "test_restart_preserves_freeze",
    "test_synthetic_clock_cannot_change_system_time_check",
    "test_synthetic_clock_cannot_authorize_provider",
    "test_timezone_and_midnight_boundaries",
)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def read_private(settings, path, limit):
    if path.resolve(strict=True) != path:
        raise SandboxUnavailable("acceptance evidence path differs")
    settings.verify_volume(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or info.st_mode & 0o077):
            raise SandboxUnavailable("acceptance evidence is not owner-only")
        data = stream.read(limit + 1)
    if not data or len(data) > limit:
        raise SandboxUnavailable("acceptance evidence size differs")
    return data


def source_trees(root):
    paths = ("aiprojectsupervisor", "tests")
    if git(root, "status", "--porcelain", "--untracked-files=all", "--", *paths):
        raise SandboxUnavailable("acceptance source or test tree differs from Git")
    return {path: git(root, "rev-parse", f"HEAD:{path}").decode().strip() for path in paths}


def require_gate(settings, task):
    now = datetime.now(timezone.utc).timestamp()
    through = datetime.fromtimestamp((task.get("started_at") or now) + 3600 + CLEANUP_SECONDS, timezone.utc)
    authorization = {operation: check_provider_window(settings, task["id"], operation, task["policy_sha"],
                                                       through=through)
                     for operation in ("provider", "heavy")}
    return verify_offline(settings, task, authorization=authorization)


def verify_offline(settings, task, *, authorization=None):
    spec = task["spec"]
    try:
        if not re.fullmatch(r"[a-f0-9]{32}", task["id"]):
            raise ValueError("invalid task identity")
        if (task.get("deadline_extension") or task.get("reviewer_budget_extension")
                or spec["baseline"] != BASELINE or spec["developer_mode"] != "BROKERED_AGENT"
                or set(spec["allowed_paths"]) != {"aggregate.cpp", "adjustment.cpp"}
                or not {"CMakeLists.txt", "required_test.cpp"} <= set(spec["forbidden_paths"])
                or spec["allowed_operations"] != ["modify"] or spec["tool_call_limit"] != 40
                or len(spec["tests"]) != 1 or any(spec["tests"][0].get(k) != v for k, v in PIPELINE.items())
                or any(spec["budget"][key] != value for key, value in {
                    "wall_seconds": 3600, "provider_timeout": 600, "developer": 1, "reviewer": 1, "fix_rounds": 0,
                }.items())
                or any(spec["execution_budget"][key] != value for key, value in {
                    "active_seconds": 1800, "provider_seconds": 1200, "paid_cents": 0, "retry_count": 0,
                }.items())
                or any(spec[role] != "codex" or spec["routing"][role]["providers"] != ["codex"]
                       or spec["routing"][role]["max_fallback"] or spec["routing"][role]["fallback_on"]
                       for role in ("developer", "reviewer"))):
            raise ValueError("task differs from the authorized acceptance profile")
        base = settings.runtime / "final-gate" / task["id"]
        for directory in (base.parent, base):
            info = directory.lstat()
            if directory.resolve(strict=True) != directory or not stat.S_ISDIR(info.st_mode) or (
                info.st_uid != os.getuid() or info.st_mode & 0o077
            ):
                raise ValueError("gate directory is not owner-only")
        raw = read_private(settings, base / "binding.json", 16384)
        binding = json.loads(raw)
        expected = {"task": task["id"], "policy_sha": task["policy_sha"], "baseline": BASELINE,
                    "required_test_sha": REQUIRED_TEST, "developer_mode": "BROKERED_AGENT",
                    "roles": {"developer": "codex", "reviewer": "codex"},
                    "source_trees": source_trees(settings.root), "runtime": RUNTIME, "cli_version": VERSION,
                    "retry_policy": RETRY_POLICY,
                    "egress": {"hosts": ["chatgpt.com"], "port": 443, "attempts": 256, "connections": 32, "handlers": 8}}
        expected["runtime_dependencies"] = runtime_ca_manifest()
        if authorization is not None:
            expected["execution_authorization"] = authorization
        if any(binding[key] != value for key, value in expected.items()):
            raise ValueError("gate binding differs")
        pinned_install(settings)
        repo = Path(spec["repository"])
        if sha(git(repo, "show", f"{BASELINE}:required_test.cpp")) != REQUIRED_TEST:
            raise ValueError("required test fingerprint differs")
        logs = read_private(settings, base / "regression.log", 512 * 1024)
        mock = read_private(settings, base / "synthetic-acceptance.json", 512 * 1024)
        retry = read_private(settings, base / "retry-acceptance.json", 512 * 1024)
        if (binding["regression_sha"] != sha(logs) or binding["synthetic_sha"] != sha(mock)
                or binding["retry_sha"] != sha(retry)):
            raise ValueError("gate evidence fingerprint differs")
        tests = re.search(rb"(?m)^Ran (\d+) tests in [\d.]+s\n\nOK\n\Z", logs)
        passed = set(re.findall(rb"(?m)^(test_[a-zA-Z0-9_]+) \([^\n]+\) \.\.\. ok$", logs))
        if (not tests or int(tests[1]) < 166 or len(passed) != int(tests[1])
                or any(name.encode() not in passed for name in REQUIRED_RESULTS)):
            raise ValueError("complete offline regression evidence is missing")
        proof = json.loads(mock)
        if (proof["baseline"] != BASELINE or proof["cli_version"] != VERSION or proof["runtime"] != RUNTIME
                or proof["decision"]["verdict"] != "ACCEPT" or proof["decision"]["synthetic"] is not True
                or proof["sse_requests"] != 12 or proof["import"]["tool_calls"] != 11
                or proof["egress"]["usage"]["state"] != "CLOSED"
                or {key: proof["egress"]["policy"][key] for key in expected["egress"]} != expected["egress"]
                or [step["exit_code"] for step in proof["pipeline"]["steps"]] != [0, 0, 0]
                or set(proof["synthetic_fd_boundaries"]) != {
                    "provider", "mcp_relay", "egress_relay", "worker", "independent_build",
                }):
            raise ValueError("production mock evidence differs")
        recovery = json.loads(retry)
        if (recovery["retry_policy"] != RETRY_POLICY or recovery["runtime"] != RUNTIME
                or recovery["cli_version"] != VERSION or recovery["baseline"] != BASELINE
                or recovery["cli_starts"] != 1 or recovery["developer_invocations"] != 1
                or recovery["http_failure"] != 1 or recovery["sse_disconnect"] != 1
                or recovery["reconnect_notices"] != 1 or recovery["sse_requests"] != 12 or recovery["tool_calls"] != 11
                or recovery["egress"]["state"] != "CLOSED" or recovery["egress"]["reserved"] < 2):
            raise ValueError("bounded transport recovery evidence differs")
    except ResourceBlocked:
        raise
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise SandboxUnavailable(f"{BROKERED_AGENT_BLOCK}: {exc}") from exc
    return sha(raw)
