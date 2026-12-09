import os
import resource
import shutil
import sqlite3
import subprocess
import tempfile
import time
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Callable
from uuid import uuid4

from ..agent import Status
from ..process import ProcessResult, Runner
from ..settings import ResourceBlocked, Settings
from .arena import check_provider_window
from .budget import ActiveBudgetExhausted, Meter, Paused, wait_usage
from .credentials import observe
from .orchestration import REGISTRY, Availability, FailureKind, Quota, classify, fallback_allowed, route
from .policy import (
    BROKERED_AGENT_BLOCK, NATIVE_AGENT_BLOCK, PolicyViolation, allow_path, content_check, policy_snapshot, validate_spec,
)
from .evidence import Vault, analyze, from_raw, sha
from .broker_task import PIPELINE, independent_pipeline, prepare, recovery_snapshot, verified_changes
from .codex_runtime import EXECUTABLE_SHA256, PACKAGE_SHA256
from .final_gate import RETRY_POLICY, require_gate
from .providers import ADAPTERS, ProviderRole, auth_reason, provider_prompt, role_auth_file
from .responses import DECODER_VERSION, PROMPT_VERSION, SCHEMA_VERSION, Failure, ResponseError
from .roles import FixtureRole, Role, RoleFailure, request_for
from .runtime_ca import runtime_ca_manifest
from .sandbox import SandboxUnavailable, gate, run_test, sandbox_probe
from .tools import run_plan
from .tasks import ACTIVE, Cancelled, EvidenceLimit, State, Store, canonical, fingerprint
from .worktrees import (
    assert_worktree, check_diff, clean, developer_tree, documents, edits_apply, git,
    file_blob, repo_identity, repo_prepare, review_diff, reviewer_tree, tree, worktree_in_use,
)


class BudgetExhausted(ValueError):
    """The task has no remaining authorized execution budget."""


RoleFactory = Callable[[dict, str, int], Role]


class Supervisor:
    def __init__(self, settings: Settings, factories: dict[str, RoleFactory] | None = None, *, synthetic_broker=None, synthetic_egress=None):
        self.settings = settings
        if synthetic_egress is not None and synthetic_broker is None:
            raise ValueError("synthetic egress requires the trusted test transport")
        self.synthetic_broker = synthetic_broker
        self.synthetic_egress = synthetic_egress
        self.global_policy = Path.home() / ".codex/AGENTS.md"
        self.settings.verify_volume(settings.root)
        settings.private_directory(settings.runtime)
        self.base = settings.private_directory(settings.runtime / "tasks")
        self.store = Store(self.base / "tasks.sqlite3")
        self.factories = {"mock": self.fixture, **(factories or {})}
        self.meter = None

    @staticmethod
    def fixture(task: dict, role: str, attempt: int) -> Role:
        return FixtureRole(task["spec"].get("fixtures", {}).get(role, []), attempt)

    def source(self, spec: dict) -> Path:
        return self.settings.workspace(Path(spec["repository"]))

    def snapshot(self, spec: dict) -> dict:
        src = self.source(spec)
        return policy_snapshot(spec, documents(src, spec["baseline"], self.global_policy))

    def create(self, raw: dict) -> dict:
        self.settings.verify_storage()
        spec = validate_spec(raw)
        source = self.source(spec)
        spec["repository"] = str(source)
        spec["repository_identity"] = repo_identity(source, spec["baseline"])
        snapshot = self.snapshot(spec)
        data = canonical(snapshot)
        if len(data) > 160 * 1024 or len(data) > spec["budget"]["evidence_bytes"]:
            raise PolicyViolation("task policy exceeds the snapshot budget")
        content_check(data)
        return self.store.create(spec, snapshot)

    def create_compatibility(self, source_id: str, candidate: str) -> dict:
        self.settings.verify_storage()
        source = self.store.get(source_id)
        self.validate(source)
        decision = source.get("decision") or {}
        if (
            source["state"] != State.ACCEPTED or candidate != source["candidate"]
            or decision.get("candidate") != candidate or decision.get("verdict") != "ACCEPT"
            or not any(e["kind"] == "acceptance" and e["data"] == decision
                       and e["digest"] == fingerprint(decision) for e in self.store.history(source_id))
        ):
            raise PolicyViolation("fixed candidate source evidence does not match")
        baseline = source["spec"]["baseline"]
        old_repo = self.base / source_id / "repository"
        self.settings.verify_volume(old_repo)
        if git(old_repo, "rev-parse", "refs/heads/task-candidate").decode().strip() != candidate:
            raise PolicyViolation("fixed candidate ref does not match the authorized source")
        root = self.settings.private_directory(self.settings.runtime / "workspaces")
        fixture = Path(tempfile.mkdtemp(prefix="review-compat-", dir=root))
        git(fixture, "init", "--template=", "-q", f"--object-format={'sha1' if len(candidate)==40 else 'sha256'}")
        git(fixture, "fetch", "--no-tags", "--no-recurse-submodules", str(old_repo), candidate)
        git(fixture, "update-ref", "refs/heads/fixed-candidate", candidate)
        allowed = ("requirements", "acceptance_criteria", "allowed_paths", "forbidden_paths",
                   "allowed_operations", "forbidden_operations", "tests", "semantic_rules", "manual_rules", "allow_medium")
        spec = {key: source["spec"][key] for key in allowed}
        return self.create({**spec, "project_id": "codex-reviewer-compatibility",
                            "title": "Independent review of a fixed synthetic candidate",
                            "repository": str(fixture), "baseline": baseline, "fixed_candidate": candidate,
                            "origin_task": source_id, "developer": "codex", "reviewer": "codex",
                            "budget": {"developer": 0, "reviewer": 1, "fix_rounds": 0}})

    def validate(self, task: dict) -> Path:
        spec = task["spec"]
        source = self.source(spec)
        if repo_identity(source, spec["baseline"]) != spec["repository_identity"]:
            raise PolicyViolation("source repository identity changed")
        if fingerprint(self.snapshot(spec)) != task["policy_sha"] or fingerprint(task["snapshot"]) != task["policy_sha"]:
            raise PolicyViolation("task policy fingerprint changed")
        return source

    def status(self, task_id: str) -> dict:
        task = self.store.get(task_id)
        if State(task["state"]) == State.ACCEPTED:
            try:
                self.validate(task)
                repo = self.base / task["id"] / "repository"
                decision = task["decision"]
                _, diff_sha = review_diff(repo, task["spec"]["baseline"], task["candidate"])
                if (
                    git(repo, "rev-parse", "refs/heads/task-candidate").decode().strip() != task["candidate"]
                    or decision["rules"]["diff_sha"] != diff_sha
                    or decision["candidate"] != task["candidate"]
                    or decision["policy_sha"] != task["policy_sha"]
                    or decision["verdict"] != "ACCEPT"
                ):
                    raise PolicyViolation("candidate or acceptance evidence changed")
                if not any(
                    e["kind"] == "acceptance" and e["digest"] == fingerprint(decision)
                    and e["data"] == decision for e in self.store.history(task_id)
                ):
                    raise PolicyViolation("acceptance event does not match stored decision")
            except (ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
                return self.store.transition(task, State.BLOCKED, str(error), acceptance_invalid=True)
        return task

    def guard(self, task_id: str, deadline: float) -> None:
        self.settings.verify_execution_storage()
        self.settings.verify_volume(self.base / task_id)
        task = self.store.get(task_id)
        check_provider_window(self.settings, task_id, "heavy", task["policy_sha"])
        if self.meter is not None:
            self.meter.check()
        if self.store.paused(task_id):
            raise Paused("operator requested pause")
        if task["cancel_requested"]:
            raise Cancelled("operator requested cancellation")
        if time.time() >= deadline:
            raise BudgetExhausted("task wall time exhausted")

    @staticmethod
    def snapshot_usage(settings: Settings) -> dict:
        fields = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, _, content = line.partition(":")
            if key in {"MemAvailable", "SwapTotal", "SwapFree"}:
                fields[key] = int(content.split()[0])
        return {
            "root_free": shutil.disk_usage("/").free, "volume_free": shutil.disk_usage(settings.volume).free,
            "available_ram_kib": fields.get("MemAvailable"),
            "swap_used_kib": fields.get("SwapTotal", 0) - fields.get("SwapFree", 0),
            "cpu_load": list(os.getloadavg()), "child_peak_rss_kib": resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss,
        }

    def routing_decision(self, task: dict, role: str, plan: dict) -> dict:
        observations = {}
        for provider in plan["providers"]:
            if provider in self.factories or (self.synthetic_broker is not None and role == "developer"
                    and provider == "codex" and task["spec"].get("developer_mode") == "BROKERED_AGENT"):
                observations[provider] = Availability(True)
            elif provider in ADAPTERS:
                reason = auth_reason(self.settings, provider, role)
                failure = FailureKind.AUTH_REQUIRED if reason else None
                if not reason and role_auth_file(self.settings, provider, role).exists():
                    failure = observe(self.settings, provider, role)["failure"]
                observations[provider] = Availability(True, failure, self.store.provider_quota(provider))
            else:
                observations[provider] = Availability(False)
        decision = route(role, plan, observations, registry=REGISTRY,
                         remaining=self.store.invocation_limit(task, role) - task["invocations"][role])
        decision["task_policy_sha"] = task["policy_sha"]
        return decision

    def unavailable(self, task: dict) -> list:
        if task["spec"].get("developer_mode") == "NATIVE_AGENT":
            return [NATIVE_AGENT_BLOCK]
        if task["spec"].get("developer_mode") == "BROKERED_AGENT":
            spec = task["spec"]
            if self.synthetic_broker is None:
                try:
                    require_gate(self.settings, task)
                except SandboxUnavailable as exc:
                    return [str(exc)]
            elif (spec["reviewer"] != "mock" or spec["routing"]["reviewer"]["providers"] != ["mock"]
                    or spec["budget"]["fix_rounds"] != 0
                    or any(spec["budget"][role] != 1 for role in ("developer", "reviewer"))
                    or len(spec["tests"]) != 1 or any(spec["tests"][0].get(k) != v for k, v in PIPELINE.items())):
                return ["synthetic broker requires a mock reviewer, fixed one-use budgets and an independent pipeline"]
        reasons = []
        roles = ("reviewer",) if task["spec"].get("fixed_candidate") else ("developer", "reviewer")
        for role in roles:
            provider = task["spec"][role]
            plan = task["spec"].get("routing", {}).get(role)
            if plan:
                decision = self.routing_decision(task, role, plan)
                if decision["selected_provider"]:
                    continue
                rejects = decision["rejected"]
                classification = rejects[-1]["reason"] if rejects else FailureKind.UNKNOWN
                reasons.append(f"{classification}: {role}/{provider} is not eligible")
                continue
            if provider in self.factories:
                continue
            if provider not in ADAPTERS:
                reasons.append(f"UNSUPPORTED: {role}/{provider}")
                continue
            reason = auth_reason(self.settings, provider, role)
            if reason:
                reasons.append(reason)
        return reasons

    def preflight(self, task: dict) -> dict:
        self.settings.verify_execution_storage()
        check_provider_window(self.settings, task["id"], "heavy", task["policy_sha"])
        source = self.validate(task)
        sandbox = self.settings.private_directory(self.base / "preflight")
        runner = Runner(sandbox, self.settings.output_limit, self.settings.verify_execution_storage)
        sandbox_probe(source, sandbox, runner)
        self.settings.verify_execution_storage()
        unsupported = self.unavailable(task)
        result = {"baseline": task["spec"]["baseline"], "policy_sha": task["policy_sha"],
                  "unsupported_providers": unsupported, "namespace": "bubblewrap",
                  **self.snapshot_usage(self.settings)}
        if not unsupported and self.synthetic_broker is None and task["spec"].get("developer_mode") == "BROKERED_AGENT":
            result["runtime_dependencies"] = runtime_ca_manifest()
        return result

    def vault(self, task_id: str) -> Vault:
        return Vault(self.settings, self.store, self.base / task_id / "response-evidence")

    def invoke(self, task: dict, role: str, path: Path, context: dict, deadline: float) -> tuple[dict, dict]:
        if task["spec"].get("developer_mode") == "NATIVE_AGENT":
            raise SandboxUnavailable(NATIVE_AGENT_BLOCK)
        plan = task["spec"].get("routing", {}).get(role)
        if not plan:
            return self.invoke_selected(task, role, task["spec"][role], path, context, deadline)
        used = sum(e["kind"] == "provider_fallback" and e["data"].get("role") == role
                   for e in self.store.history(task["id"]))
        decision = self.routing_decision(task, role, plan)
        provider = decision["selected_provider"]
        task = self.store.save(task, "provider_routing", {"role": role, **decision})
        if provider is None:
            raise SandboxUnavailable("provider routing has no authorized eligible result")
        if provider != plan["providers"][0]:
            if used >= plan["max_fallback"]:
                raise BudgetExhausted("fallback budget exhausted")
            task = self.store.save(task, "provider_fallback", {
                "role": role, "from": plan["providers"][0], "to": provider,
                "reason": decision["rejected"][0]["reason"], "policy_sha": task["policy_sha"],
            })
            used += 1
        try:
            return self.invoke_selected(task, role, provider, path, context, deadline)
        except RoleFailure as error:
            task = self.store.get(task["id"])
            history = self.store.history(task["id"])
            last = next((e for e in reversed(history) if e["kind"] == "provider_result"), None)
            remaining = self.store.invocation_limit(task, role) - task["invocations"][role]
            failure = classify(error.status, error.detail)
            alternatives = [name for name in plan["providers"] if name != provider]
            if (
                not alternatives or not last or last["data"].get("role") != role
                or last["data"].get("provider") != provider
                or not fallback_allowed(plan, failure, used, remaining)
            ):
                raise
            next_plan = {**plan, "providers": alternatives, "max_fallback": 0}
            decision = self.routing_decision(task, role, next_plan)
            replacement = decision["selected_provider"]
            task = self.store.save(task, "provider_routing", {"role": role, **decision})
            if replacement is None:
                raise
            task = self.store.save(task, "provider_fallback", {
                "role": role, "from": provider, "to": replacement,
                "reason": failure, "policy_sha": task["policy_sha"],
            }, pending=None)
            return self.invoke_selected(task, role, replacement, path, context, deadline)

    def invoke_selected(self, task: dict, role: str, provider: str, path: Path, context: dict,
                        deadline: float) -> tuple[dict, dict]:
        spec = task["spec"]
        invocation = task["invocations"][role] + 1
        if invocation > self.store.invocation_limit(task, role):
            raise BudgetExhausted(f"{role} invocation budget exhausted")
        timeout = min(spec["budget"]["provider_timeout"], deadline - time.time())
        if plan := spec.get("execution_budget"):
            used = sum(e["data"].get("elapsed_seconds", 0) for e in self.store.history(task["id"])
                       if e["kind"] == "provider_result")
            timeout = min(timeout, plan["provider_seconds"] - used)
            if timeout <= 0:
                raise BudgetExhausted("provider execution time exhausted")
        request = request_for(role, task, path, timeout, context)
        factory = self.factories.get(provider)
        brokered_mode = spec.get("developer_mode") == "BROKERED_AGENT"
        gate_sha = None
        if brokered_mode and self.synthetic_broker is None:
            if factory is not None or provider != "codex" or role not in {"developer", "reviewer"}:
                raise SandboxUnavailable(BROKERED_AGENT_BLOCK)
            gate_sha = require_gate(self.settings, task)
        authorization = None
        if factory is None:
            authorization = check_provider_window(self.settings, task["id"], "provider", task["policy_sha"])
        brokered = role == "developer" and brokered_mode
        prompt = request.prompt if factory else provider_prompt(provider, role, request, brokered=brokered)
        wire = "mock" if factory else provider
        if brokered_mode and factory is None:
            wire = "codex-brokered" if brokered else "codex-controlled"
        binding = {
            "task_id": task["id"], "invocation_id": uuid4().hex,
            "role": role, "number": invocation, "provider": provider,
            "cli_version": None if factory else ADAPTERS[provider],
            "baseline": spec["baseline"], "candidate": task["candidate"], "policy_sha": task["policy_sha"],
            "context_sha": fingerprint(request.prompt), "prompt_sha": sha(prompt.encode()), "workspace": path.name,
            "wire_format": wire, "started_at": time.time(),
            "prompt_version": PROMPT_VERSION, "schema_version": SCHEMA_VERSION,
            "decoder_version": DECODER_VERSION,
        }
        if factory is None and provider == "codex":
            binding["runtime"] = {"executable_sha256": EXECUTABLE_SHA256, "package_sha256": PACKAGE_SHA256}
        if authorization is not None:
            binding["execution_authorization"] = authorization
        if gate_sha is not None:
            binding["runtime_dependencies"] = runtime_ca_manifest()
            binding["offline_gate_sha"] = gate_sha
            binding["retry_policy"] = RETRY_POLICY
        task = self.store.save(task, "invocation", binding, pending=role,
                               invocations={**task["invocations"], role: invocation})
        self.guard(task["id"], deadline)
        vault = self.vault(task["id"])
        captured = False

        def capture(raw, known=()):
            nonlocal task, captured
            captured = True
            task, event = vault.capture(task, binding, raw, known)
            if event.get("reason") == "suspected_secret":
                raise PolicyViolation("credential pattern detected; response evidence withheld")
            if event.get("reason") == "evidence_budget":
                raise EvidenceLimit("raw response exceeds remaining evidence budget")

        model = None
        session = None
        try:
            if factory is None:
                root = self.settings.private_directory(self.base / task["id"] / f"{role}-invocation-{invocation}")
                tmp = self.settings.private_directory(root / "runner")
                def provider_guard():
                    self.guard(task["id"], deadline)
                    current = check_provider_window(self.settings, task["id"], "provider", task["policy_sha"])
                    if current != authorization:
                        raise ResourceBlocked("provider authorization binding changed during execution")

                local_runner = Runner(tmp, self.settings.output_limit, provider_guard)
                port = ProviderRole(self.settings, provider, role, root, local_runner,
                                    task_scope=(task["id"], task["policy_sha"]))
                if brokered:
                    session = prepare(self.settings, task, binding, path, root,
                                      partial(self.guard, task["id"], deadline))
                    result = port.run_brokered(request, capture, session, synthetic=self.synthetic_broker,
                                               synthetic_egress=self.synthetic_egress)
                else:
                    controlled = (binding if role == "reviewer" and spec.get("developer_mode") == "BROKERED_AGENT"
                                  else None)
                    result = port.run(request, capture, controlled_binding=controlled) if controlled else port.run(request, capture)
                if port.egress_evidence is not None:
                    task = self.store.save(task, "egress", {"invocation_id": binding["invocation_id"],
                                                            **port.egress_evidence})
                model = port.model
            else:
                result = factory(task, role, invocation).run(request)
                if result.response is not None:
                    data = result.response.encode()
                    status = result.status if len(data) <= self.settings.output_limit else Status.OUTPUT_LIMIT
                    if status == Status.OUTPUT_LIMIT:
                        capture(ProcessResult(status, result.elapsed_seconds, result.exit_code))
                        raise RoleFailure(status, Failure.OUTPUT_TRUNCATED)
                    capture(ProcessResult(status, result.elapsed_seconds, result.exit_code or 0, data))
        finally:
            if not captured:
                capture(None)
        self.guard(task["id"], deadline)
        task = self.store.save(task, "provider_result", {
            "role": role, "provider": provider, "status": result.status,
            "invocation_id": binding["invocation_id"], "model": model,
            "exit_code": result.exit_code, "elapsed_seconds": result.elapsed_seconds,
        })
        bound_copilot = False
        if factory is None and provider == "copilot" and role == "reviewer" and result.status == Status.SUCCEEDED:
            try:
                raw_binding, raw = vault.load(task, binding["invocation_id"])
                recaptured, _ = from_raw(provider, raw_binding["wire_format"], raw)
                bound_copilot = recaptured == result
            except ResponseError:
                pass
            if not bound_copilot:
                result = replace(result, status=Status.INVALID_RESPONSE, response=None,
                                 error=Failure.EVIDENCE_INCOMPLETE)
        analysis, value = analyze(role, result, self.settings.output_limit, bound_copilot=bound_copilot)
        task = self.store.save(task, "response_analysis", {
            **analysis, "invocation_id": binding["invocation_id"], "model": model,
            "candidate": binding["candidate"], "role": role,
        })
        if result.status != Status.SUCCEEDED or value is None:
            raise RoleFailure(result.status if result.status != Status.SUCCEEDED else Status.INVALID_RESPONSE,
                              analysis.get("failure_detail"))
        if session is not None:
            if value["edits"] or not value.get("completion_claim"):
                raise PolicyViolation("brokered result must declare completion without proposing edits")
            raw_binding, raw = vault.load(task, binding["invocation_id"])
            if raw_binding["wire_format"] != "codex-brokered":
                raise PolicyViolation("brokered evidence wire format differs")
            edits, provenance = verified_changes(session, task, binding, path, raw.stdout)
            task = self.store.save(task, "verified_import", {**provenance, "invocation": binding["invocation_id"],
                                                              "synthetic": self.synthetic_broker is not None})
            value = {**value, "edits": edits}
        return task, value

    def usage(self, task_id: str) -> dict:
        task = self.store.get(task_id)
        events = self.store.history(task_id)
        return {
            "active_seconds": self.store.active_usage(task_id),
            "wall_seconds": max(0, time.time() - (task["started_at"] or time.time())),
            "provider_seconds": sum(e["data"].get("elapsed_seconds", 0) for e in events if e["kind"] == "provider_result"),
            "wait_seconds": wait_usage(events, time.time()), "invocations": task["invocations"],
            "fallbacks": sum(e["kind"] == "provider_fallback" for e in events),
            "retry_count": sum(e["kind"] == "transition" and e["data"].get("reason") ==
                               "completed reviewer response rejected; retry within budget" for e in events),
            "paid_cents": 0, "limits": task["spec"].get("execution_budget"),
        }

    def run(self, task_id: str, *, resume=False) -> dict:
        task = self.store.get(task_id)
        plan = task["spec"].get("execution_budget")
        if not plan or task["state"] in {State.ACCEPTED, State.REJECTED, State.FAILED, State.CANCELLED}:
            return self._run(task_id, resume=resume)
        if resume:
            self.store.clear_pause(task_id)
        self.meter = Meter(self.store, task_id, plan["active_seconds"])
        try:
            return self._run(task_id, resume=resume)
        finally:
            self.meter.close()
            self.meter = None

    def _run(self, task_id: str, *, resume=False) -> dict:
        task = self.status(task_id)
        state = State(task["state"])
        if resume and task["spec"].get("developer_mode") == "BROKERED_AGENT" and task.get("pending"):
            if state in ACTIVE:
                active = next((e["data"] for e in reversed(self.store.history(task_id))
                               if e["kind"] == "invocation" and e["data"].get("role") == task["pending"]), None)
                if active:
                    interrupted = recovery_snapshot(self.settings, self.base / task_id, task, active)
                    task = self.store.save(task, "broker_recovery", interrupted)
                return self.store.transition(task, State.INTERRUPTED,
                                             "brokered invocation requires manual evidence reconciliation",
                                             resume_state=state)
            if state == State.INTERRUPTED:
                return task
        retry_review = resume and state == State.BLOCKED and self.can_retry_review(task)
        deadline_recovery = (
            state == State.BLOCKED and resume and task.get("deadline_extension")
            and task.get("stop_reason") == "task wall time exhausted"
            and self.store.effective_deadline(task) > time.time()
        )
        recoverable = retry_review or deadline_recovery or (
            state == State.BLOCKED and resume and not task.get("pending")
            and task.get("resume_state") in ACTIVE
            and (task.get("stop_reason") or "").startswith(("AUTH_REQUIRED:", "RESOURCE_BLOCKED:"))
        )
        if not recoverable and state not in ACTIVE | {State.CREATED, State.INTERRUPTED}:
            return task
        if state != State.CREATED and not resume:
            raise ValueError("use resume for an already started task")
        if retry_review and task["spec"].get("execution_budget"):
            if self.usage(task_id)["retry_count"] >= task["spec"]["execution_budget"]["retry_count"]:
                return task
        if recoverable:
            reason = "operator requested blocked-task recovery"
            if retry_review:
                reason = "completed reviewer response rejected; retry within budget"
            elif deadline_recovery:
                reason = "operator authorized additional execution time"
            task = self.store.transition(task, State.INTERRUPTED, reason,
                                         pending=None if retry_review else task.get("pending"))
            state = State.INTERRUPTED
        try:
            if task["cancel_requested"]:
                raise Cancelled("operator requested cancellation")
            if state == State.CREATED:
                task = self.store.transition(task, State.PREFLIGHT, "execution started", started_at=time.time())
            elif state in ACTIVE:
                task = self.store.transition(task, State.INTERRUPTED, "recovered an unfinished execution",
                                             resume_state=state)
            if task.get("pending"):
                raise PolicyViolation("in-flight provider or candidate update needs manual reconciliation")
            self.validate(task)
            if State(task["state"]) == State.INTERRUPTED:
                task = self.store.transition(task, State(task["resume_state"]), "resume after checkpoint verification",
                                             stop_reason=None)
            if task["started_at"] is not None and time.time() >= self.store.effective_deadline(task):
                raise BudgetExhausted("task wall time exhausted")
            if plan := task["spec"].get("execution_budget"):
                waited = wait_usage(self.store.history(task_id), time.time())
                if any(waited[name] >= plan[key] for name, key in (
                    ("human", "human_wait_seconds"), ("resource", "resource_wait_seconds"),
                    ("availability", "availability_wait_seconds"),
                )):
                    raise BudgetExhausted("task waiting budget exhausted")
            if State(task["state"]) == State.PREFLIGHT:
                preflight = self.preflight(task)
                task = self.store.save(task, "preflight", preflight)
                if preflight["unsupported_providers"]:
                    raise SandboxUnavailable(", ".join(preflight["unsupported_providers"]))
            folder = self.settings.private_directory(self.base / task_id)
            temporary = self.settings.private_directory(folder / "tmp")
            baseline = task["spec"]["baseline"]
            deadline = self.store.effective_deadline(task)
            watchdog = partial(self.guard, task_id, deadline)
            runner = Runner(temporary, self.settings.output_limit, watchdog)
            watchdog()
            repo = repo_prepare(folder, self.source(task["spec"]), baseline)
            self.settings.verify_volume(repo)
            fixed = task["spec"].get("fixed_candidate")
            developer = None
            if fixed:
                if State(task["state"]) == State.PREFLIGHT:
                    git(repo, "fetch", "--no-tags", "--no-recurse-submodules", str(self.source(task["spec"])), fixed)
                    git(repo, "merge-base", "--is-ancestor", baseline, fixed)
                    git(repo, "update-ref", "refs/heads/task-candidate", fixed)
                    task = self.store.save(task, "fixed_candidate", {
                        "candidate": fixed, "baseline": baseline, "policy_sha": task["policy_sha"],
                    }, candidate=fixed, attempt=1)
                    task = self.store.transition(task, State.DEVELOPED, "fixed candidate bound for independent review")
                if task["candidate"] != fixed or git(repo, "rev-parse", "refs/heads/task-candidate").decode().strip() != fixed:
                    raise PolicyViolation("fixed candidate changed")
            else:
                developer = developer_tree(folder, repo, baseline)
                self.settings.verify_volume(developer)
                if assert_worktree(developer, repo) != (task["candidate"] or baseline) or not clean(developer):
                    raise PolicyViolation("developer worktree differs from the last checkpoint")
            return self.execute(task, folder, repo, developer, runner, deadline)
        except (Cancelled, KeyboardInterrupt, Paused, ActiveBudgetExhausted, PolicyViolation, ResourceBlocked, SandboxUnavailable,
                EvidenceLimit, BudgetExhausted, RoleFailure, OSError, ValueError, sqlite3.Error,
                subprocess.SubprocessError) as error:
            task = self.store.get(task_id)
            state = State(task["state"])
            if isinstance(error, Cancelled):
                target, reason = State.CANCELLED, str(error)
            elif isinstance(error, (KeyboardInterrupt, Paused)):
                target, reason = State.INTERRUPTED, "keyboard interrupt" if isinstance(error, KeyboardInterrupt) else str(error)
            elif isinstance(error, ResourceBlocked):
                target, reason = State.BLOCKED, "RESOURCE_BLOCKED: " + str(error)
            elif isinstance(error, (PolicyViolation, SandboxUnavailable, EvidenceLimit, BudgetExhausted, ActiveBudgetExhausted)):
                target, reason = State.BLOCKED, str(error)
            elif isinstance(error, RoleFailure):
                target, reason = State.BLOCKED, f"provider result: {error.status.value}"
            else:
                target, reason = State.FAILED, type(error).__name__
            return self.store.transition(task, target, reason, resume_state=state, stop_reason=reason)

    def can_retry_review(self, task: dict) -> bool:
        return (
            task["spec"].get("developer_mode") != "BROKERED_AGENT"
            and self.store.completed_invalid_review(task)
            and task["invocations"]["reviewer"] < self.store.invocation_limit(task, "reviewer")
        )

    def execute(self, task: dict, folder: Path, repo: Path, developer: Path | None, runner: Runner, deadline: float) -> dict:
        spec = task["spec"]
        baseline = spec["baseline"]
        while State(task["state"]) in ACTIVE:
            self.guard(task["id"], deadline)
            state = State(task["state"])
            if state == State.PREFLIGHT:
                task = self.store.transition(task, State.DEVELOPING, "developer worktree created")
            elif state in {State.DEVELOPING, State.FIXING}:
                if task.get("candidate_ready"):
                    task = self.store.transition(task, State.DEVELOPED, "recovered candidate checkpoint", candidate_ready=False)
                else:
                    if developer is None:
                        raise PolicyViolation("fixed candidate cannot invoke a developer")
                    task = self.develop(task, developer, deadline, runner)
            elif state == State.DEVELOPED:
                task = self.store.transition(task, State.VALIDATING, "candidate persisted")
            elif state == State.VALIDATING:
                reviewer = reviewer_tree(folder, repo, task["candidate"], task["attempt"])
                self.settings.verify_volume(reviewer)
                task = self.validate_candidate(task, reviewer, runner, deadline)
            elif state == State.REVIEWING:
                reviewer = reviewer_tree(folder, repo, task["candidate"], task["attempt"])
                self.settings.verify_volume(reviewer)
                task = self.review(task, reviewer, repo, deadline)
            elif state == State.CHANGES_REQUESTED:
                if task["attempt"] - 1 >= spec["budget"]["fix_rounds"]:
                    task = self.store.transition(task, State.REJECTED, "fix round budget exhausted")
                else:
                    for role in ("developer", "reviewer"):
                        if task["invocations"][role] >= self.store.invocation_limit(task, role):
                            raise BudgetExhausted(f"{role} invocation budget exhausted")
                    task = self.store.transition(task, State.FIXING, "new candidate requested")
        return task

    @staticmethod
    def development_context(task: dict, path: Path) -> dict:
        revision = task["candidate"] or task["spec"]["baseline"]
        files = {}
        for name, (mode, _, _) in tree(path, revision).items():
            try:
                allow_path(name, task["spec"])
            except PolicyViolation:
                continue
            if mode not in {"100644", "100755"}:
                continue
            data = file_blob(path, revision, name)
            if content_check(data) == "text":
                files[name] = data.decode()
        if len(canonical(files)) > 96 * 1024:
            raise PolicyViolation("development context exceeds size limit")
        return files

    def develop(self, task: dict, path: Path, deadline: float, runner: Runner) -> dict:
        baseline = task["spec"]["baseline"]
        context = {"candidate": task["candidate"], "previous_acceptance": task.get("decision") or task.get("previous_decision")}
        brokered = task["spec"].get("developer_mode") == "BROKERED_AGENT"
        if not brokered and task["spec"]["developer"] not in self.factories:
            context["files"] = self.development_context(task, path)
        task, response = self.invoke(task, "developer", path, context, deadline)
        if not clean(path):
            raise PolicyViolation("developer wrote directly to its worktree")
        try:
            edits_apply(path, response["edits"], task["spec"], self.settings.verify_volume)
            if git(path, "ls-files", "--others", "--ignored", "--exclude-standard", "-z"):
                raise PolicyViolation("unexpected ignored files in developer worktree")
            git(path, "add", "-A", "--", ".")
            changes = check_diff(path, baseline, task["spec"])
        except PolicyViolation as error:
            self.store.save(task, "rule_failure", {"passed": False, "reason": str(error)})
            raise
        if not changes or not git(path, "diff", "--cached", "--name-only", "-z"):
            raise PolicyViolation("developer did not produce a new candidate")
        if plan := task["spec"].get("developer_tools"):
            self.settings.verify_volume(path)
            outputs = run_plan(plan, path, runner, partial(self.guard, task["id"], deadline),
                               runtime=self.settings.runtime)
            task = self.store.save(task, "developer_tools", {"results": outputs,
                                                             "plan_sha": fingerprint(plan)})
            if any(not result["passed"] and action["required"] for result, action in zip(outputs, plan)):
                raise PolicyViolation("required developer tool failed; worktree retained")
        if brokered:
            outcome = independent_pipeline(task, path, runner, partial(self.guard, task["id"], deadline),
                                           self.settings.runtime, deadline)
            task = self.store.save(task, "independent_pipeline", outcome)
            if not outcome["passed"]:
                raise PolicyViolation("independent CMake pipeline failed")
        self.guard(task["id"], deadline)
        attempt = task["attempt"] + 1
        git(path, "commit", "-q", "--no-gpg-sign", "-m", f"Task {task['id']} candidate {attempt}")
        candidate = git(path, "rev-parse", "HEAD").decode().strip()
        decision = task.get("decision")
        task = self.store.save(task, "candidate", {
            "attempt": attempt, "candidate": candidate, "changes": changes,
            "claim": response["completion_claim"], "summary": response["implementation_summary"],
            "developer_report": {k: v for k, v in response.items() if k != "edits"},
        }, candidate=candidate, attempt=attempt, pending=None, rules=None, tests=None, decision=None,
           previous_decision=decision, candidate_ready=True)
        return self.store.transition(task, State.DEVELOPED, "supervisor recorded candidate", candidate_ready=False)

    def validate_candidate(self, task: dict, reviewer: Path, runner: Runner, deadline: float) -> dict:
        spec = task["spec"]
        try:
            changes = check_diff(reviewer, spec["baseline"], spec, task["candidate"])
            _, diff_sha = review_diff(reviewer, spec["baseline"], task["candidate"])
        except PolicyViolation as error:
            self.store.save(task, "rule_failure", {"passed": False, "reason": str(error)})
            raise
        rules = {"passed": bool(changes), "changes": changes, "diff_sha": diff_sha}
        tests = []
        if spec.get("developer_mode") == "BROKERED_AGENT":
            commit_tree = git(reviewer, "rev-parse", "HEAD^{tree}").decode().strip()
            pipeline = next((e["data"] for e in reversed(self.store.history(task["id"]))
                             if e["kind"] == "independent_pipeline" and e["digest"] == fingerprint(e["data"])), None)
            if not pipeline or not pipeline["passed"] or pipeline["candidate_tree"] != commit_tree:
                raise PolicyViolation("independent pipeline does not match the candidate tree")
            tests.append(pipeline)
        for definition in (() if tests else spec["tests"]):
            self.guard(task["id"], deadline)
            result = run_test(definition, reviewer, runner.temporary, runner, deadline - time.time())
            tests.append(result)
            task = self.store.save(task, "test_result", {**result, "test_sha": fingerprint(definition),
                                                         "candidate": task["candidate"]})
        task = self.store.save(task, "validation", {"rules": rules, "tests": tests,
                                                   "candidate": task["candidate"]},
                               rules=rules, tests=tests)
        if not clean(reviewer):
            raise PolicyViolation("tests left modifications in the reviewer worktree")
        return self.store.transition(task, State.REVIEWING, "deterministic validation finished")

    def review(self, task: dict, reviewer: Path, repo: Path, deadline: float) -> dict:
        spec = task["spec"]
        baseline = spec["baseline"]
        evidence = {"rules": task.get("rules"), "tests": task.get("tests"),
                    "candidate": task["candidate"]}
        if not any(
            e["kind"] == "validation" and e["digest"] == fingerprint(evidence) and e["data"] == evidence
            for e in self.store.history(task["id"])
        ):
            raise PolicyViolation("review has no matching validation checkpoint")
        diff, diff_sha = review_diff(reviewer, baseline, task["candidate"])
        if diff_sha != task["rules"]["diff_sha"]:
            raise PolicyViolation("review diff no longer matches validation evidence")
        if task.get("decision") is None:
            task, review = self.invoke(task, "reviewer", reviewer, {
                "candidate": task["candidate"], "diff": diff, "test_evidence": task["tests"],
                "hard_rules": task["rules"],
            }, deadline)
            assert_worktree(reviewer, repo, task["candidate"])
            if not clean(reviewer):
                raise PolicyViolation("reviewer changed its worktree")
            decision = gate(task, task["rules"], task["tests"], review)
            if spec.get("developer_mode") == "BROKERED_AGENT":
                decision["synthetic"] = self.synthetic_broker is not None
            decision["evidence_refs"] = [e["digest"] for e in self.store.history(task["id"])
                                         if e["kind"] in {"candidate", "validation", "raw_response", "response_analysis"} and e["data"].get("candidate") == task["candidate"]]
            decision["accepted_at"] = time.time() if decision["verdict"] == "ACCEPT" else None
            decision["resources"] = self.snapshot_usage(self.settings)
            task = self.store.save(task, "acceptance", decision, decision=decision, pending=None)
        self.validate(task)
        self.guard(task["id"], deadline)
        decision = task["decision"]
        if not any(
            e["kind"] == "acceptance" and e["digest"] == fingerprint(decision) and e["data"] == decision
            for e in self.store.history(task["id"])
        ):
            raise PolicyViolation("acceptance checkpoint does not match audit evidence")
        if decision["verdict"] == "ACCEPT":
            return self.store.transition(task, State.ACCEPTED, "independent gate passed")
        if task.get("reviewer_budget_extension") and decision["review"]["verdict"] == "REQUEST_CHANGES":
            return self.store.transition(task, State.BLOCKED, "final reviewer requested changes; no authorized follow-up")
        if decision["review"]["verdict"] in {"BLOCKED", "INCONCLUSIVE"} or spec["manual_rules"]:
            return self.store.transition(task, State.BLOCKED, "review or manual confirmation unresolved")
        return self.store.transition(task, State.CHANGES_REQUESTED, "independent gate requested fixes")

    def cleanup(self, task_id: str) -> dict:
        task = self.status(task_id)
        if State(task["state"]) not in {State.ACCEPTED, State.REJECTED, State.CANCELLED}:
            raise ValueError("cleanup requires a finished task")
        folder = self.base / task_id
        if not folder.exists():
            return task
        self.validate(task)
        self.settings.verify_volume(folder)
        repo = folder / "repository"
        paths = []
        for path in [folder / "developer", *(folder / f"review-{n}" for n in range(1, task["attempt"] + 1))]:
            if not path.exists():
                continue
            self.settings.verify_volume(path)
            assert_worktree(path, repo)
            if not clean(path) or worktree_in_use(path):
                raise PolicyViolation("worktree has active users or unsaved data")
            paths.append(path)
        task = self.store.save(task, "cleanup_started", {"worktrees": [p.name for p in paths]}, recovery=True)
        for path in paths:
            git(repo, "worktree", "remove", str(path))
        return self.store.save(task, "cleanup", {"worktrees": [p.name for p in paths]}, recovery=True)
