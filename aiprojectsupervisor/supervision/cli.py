import json
from pathlib import Path

from ..settings import Settings
from .engine import Supervisor
from .providers import login_role
from .responses import ResponseError

ACTIONS = ("preflight", "run", "status", "history", "findings", "acceptance", "resume", "cancel", "cleanup", "report")
EXCLUSIVE = frozenset({"run", "resume", "cleanup", "extend-deadline", "extend-reviewer-budget", "reprocess", "compatibility-create"})


def arguments(commands) -> None:
    task = commands.add_parser("task", help="manage V0.2 supervised tasks")
    task.add_argument("--json", action="store_true", help="emit compact JSON")
    actions = task.add_subparsers(dest="action", required=True)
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
