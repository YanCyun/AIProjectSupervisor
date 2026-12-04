import json
import time
from pathlib import Path

from ..settings import Settings
from .engine import Supervisor
from .credentials import observe
from .orchestration import REGISTRY, Quota
from dataclasses import asdict
from .providers import login_role
from .responses import ResponseError

ACTIONS = ("preflight", "run", "status", "history", "findings", "acceptance", "resume", "cancel", "pause", "usage", "cleanup", "report")
EXCLUSIVE = frozenset({"run", "resume", "cleanup", "extend-deadline", "extend-reviewer-budget", "reprocess", "compatibility-create"})


def arguments(commands) -> None:
    task = commands.add_parser("task", help="manage V0.2 supervised tasks")
    task.add_argument("--json", action="store_true", help="emit compact JSON")
    actions = task.add_subparsers(dest="action", required=True)
    actions.add_parser("capabilities")
    credential = actions.add_parser("credential-status")
    credential.add_argument("role", choices=["developer", "reviewer"])
    credential.add_argument("provider", choices=["codex", "copilot"])
    quota = actions.add_parser("quota-status")
    quota.add_argument("provider", choices=list(REGISTRY))
    quota_in = actions.add_parser("quota-observe")
    quota_in.add_argument("provider", choices=["codex", "copilot"])
    quota_in.add_argument("--source", required=True, choices=["official-cli", "official-api"])
    quota_in.add_argument("--remaining", type=int, required=True)
    quota_in.add_argument("--used", type=int, required=True)
    quota_in.add_argument("--freshness", type=int, default=300)
    quota_in.add_argument("--reset-at", type=int)
    quota_in.add_argument("--cooldown-until", type=int)
    quota_in.add_argument("--reserved", type=int, default=0)
    quota_in.add_argument("--authorize", action="store_true")
    login = actions.add_parser("login-role")
    login.add_argument("role", choices=["developer", "reviewer"])
    login.add_argument("provider", choices=["codex", "copilot"])
    extension = actions.add_parser("extend-deadline")
    extension.add_argument("task_id")
    extension.add_argument("--seconds", type=int, required=True)
    extension.add_argument("--reason", required=True)
    extension.add_argument("--authorize", action="store_true", help="confirm explicit operator authorization")
    budget = actions.add_parser("extend-reviewer-budget")
    budget.add_argument("task_id")
    budget.add_argument("--reason", required=True)
    budget.add_argument("--authorize", action="store_true", help="confirm explicit operator authorization")
    reprocess = actions.add_parser("reprocess")
    reprocess.add_argument("task_id")
    reprocess.add_argument("invocation_id")
    compat = actions.add_parser("compatibility-create")
    compat.add_argument("task_id")
    compat.add_argument("candidate")
    create = actions.add_parser("create")
    create.add_argument("--policy", type=Path, required=True)
    for action in ACTIONS:
        command = actions.add_parser(action)
        command.add_argument("task_id")


def selection(supervisor: Supervisor, args):
    if args.action == "create":
        with args.policy.open("rb") as stream:
            spec = json.loads(stream.read(161 * 1024))
        return supervisor.create(spec)

    if args.action == "capabilities":
        return {key: asdict(value) for key, value in REGISTRY.items()}
    if args.action == "credential-status":
        status = observe(supervisor.settings, args.provider, args.role)
        status["last_recorded_inference"] = supervisor.store.last_verified_inference(args.provider, args.role)
        return status
    if args.action == "quota-status":
        return asdict(supervisor.store.provider_quota(args.provider))
    if args.action == "quota-observe":
        if not args.authorize or min(args.used, args.remaining, args.reserved) < 0 or not 1 <= args.freshness <= 3600:
            raise ValueError("quota observation requires explicit authorization and bounded valid measurements")
        observation = Quota(source=args.source, used=args.used, remaining=args.remaining,
                            reset_at=args.reset_at, observed_at=time.time(), freshness=args.freshness,
                            confidence="VERIFIED", cooldown_until=args.cooldown_until, reserved=args.reserved)
        supervisor.store.record_quota(args.provider, observation)
        return asdict(observation)
    task_id = args.task_id
    if args.action == "compatibility-create":
        return supervisor.create_compatibility(task_id, args.candidate)
    if args.action == "extend-reviewer-budget":
        task = supervisor.store.get(task_id)
        supervisor.validate(task)
        updated = supervisor.store.extend_reviewer_budget(task, args.reason, authorized=args.authorize)
        return updated["reviewer_budget_extension"]
    if args.action == "extend-deadline":
        task = supervisor.store.get(task_id)
        supervisor.validate(task)
        updated = supervisor.store.extend_deadline(task, args.seconds, args.reason, authorized=args.authorize)
        return updated["deadline_extension"]
    if args.action == "reprocess":
        task = supervisor.store.get(task_id)
        supervisor.validate(task)
        return supervisor.vault(task_id).reprocess(task, args.invocation_id)
    if args.action == "pause":
        return supervisor.store.pause(task_id)
    if args.action == "usage":
        return supervisor.usage(task_id)
    if args.action == "cancel":
        return supervisor.store.request_cancel(task_id)
    if args.action in {"run", "resume"}:
        return supervisor.run(task_id, resume=args.action == "resume")
    if args.action == "cleanup":
        return supervisor.cleanup(task_id)

    task = supervisor.status(task_id)
    if args.action == "preflight":
        return supervisor.preflight(task)
    if args.action == "history":
        return supervisor.store.history(task_id)
    decision = task.get("decision")
    if args.action == "findings":
        return decision["review"]["findings"] if decision else []
    if args.action == "acceptance":
        return {"state": task["state"], "valid": task["state"] == "ACCEPTED", "decision": decision}
    if args.action == "report":
        return {"task": task, "audit": supervisor.store.history(task_id)}
    return {key: value for key, value in task.items() if key not in {"snapshot", "spec"}}


def run(args, settings: Settings) -> int:
    if args.action == "login-role":
        with settings.execution():
            return login_role(settings, args.provider, args.role)
    if args.action in EXCLUSIVE:
        with settings.execution():
            try:
                result = selection(Supervisor(settings), args)
            except ResponseError as error:
                print(json.dumps({"status": error.detail}))
                return 1
    else:
        result = selection(Supervisor(settings), args)
    print(json.dumps(result, ensure_ascii=False, indent=None if args.json else 2))
    if args.action == "reprocess" and result["validation_result"] != "passed":
        return 1
    if isinstance(result, dict):
        if result.get("state") in {"FAILED", "REJECTED", "BLOCKED", "INTERRUPTED"}:
            return 1
        if result.get("unsupported_providers"):
            return 1
    return 0
