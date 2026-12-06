"""Brokered Task projection, evidence verification and independent build."""
import hashlib
import json
import resource
import shutil
import tempfile
import time
from pathlib import Path

from ..agent import Status
from .broker import BUILD, MAX_TEXT, Broker
from .egress_journal import JOURNAL, recover as recover_egress
from .broker_ipc import reconcile_journal, revoke_stale_endpoint
from .policy import PolicyViolation, allow_operation, allow_path, content_check
from .responses import events
from .tasks import fingerprint
from .tools import cmake_distribution, run_action, tool_plan
from .worktrees import clean, file_blob, git, tree

PIPELINE = {"argv": ["supervisor:cmake-pipeline"], "required": True}


def prepare(settings, task, binding, worktree, root, guard):
    spec = task["spec"]
    base = spec["baseline"]
    if task["candidate"] is not None or not clean(worktree) or git(worktree, "rev-parse", "HEAD").decode().strip() != base:
        raise PolicyViolation("brokered mode requires a clean baseline")
    # Keep git metadata and the actual candidate worktree outside the projection.
    projection_root = settings.private_directory(settings.runtime / "workspaces")
    projection = Path(tempfile.mkdtemp(prefix="broker-projection-", dir=projection_root))
    for path, (mode, _, _) in tree(worktree, base).items():
        if mode not in {"100644", "100755"} or ".git" in Path(path).parts:
            raise PolicyViolation("unsupported broker projection entry")
        data = file_blob(worktree, base, path)
        if len(data) > MAX_TEXT or content_check(data) != "text":
            raise PolicyViolation("broker projection requires bounded text files")
        target = projection / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        target.chmod(int(mode[-3:], 8))
    session = Broker(settings=settings, task_id=task["id"], invocation_id=binding["invocation_id"],
                     policy_sha=task["policy_sha"], policy=spec, workspace=projection,
                     scratch=root / "worker", evidence=root / "journal" / "tools.jsonl", guard=guard)
    return session


def verified_changes(session, task, binding, worktree, provider_output):
    """Return only changes attributable to a complete, verified tool journal."""
    spec = task["spec"]
    if (session.binding["task"], session.binding["invocation"], session.binding["policy_sha"]) != (
        task["id"], binding["invocation_id"], task["policy_sha"]
    ) or fingerprint(session.policy) != fingerprint(spec):
        raise PolicyViolation("broker binding changed")
    session.verify()
    if reconcile_journal(session.evidence, session.binding) != "CLOSED" or session.failed:
        raise PolicyViolation("broker journal is incomplete")
    raw = session.evidence.read_bytes()
    records = [json.loads(line)["record"] for line in raw.splitlines()]
    if records[0]["baseline_sha"] != fingerprint(session.baseline):
        raise PolicyViolation("projection baseline mismatch")
    expected = session.baseline.copy()
    starts = {}
    observed = {}
    for event in events(provider_output):
        item = event.get("item", {})
        if event["type"] == "item.completed" and item.get("type") == "mcp_tool_call":
            message = item.get("result", {}).get("structured_content")
            if not isinstance(message, dict) or message.get("result_id") in observed:
                raise PolicyViolation("ambiguous CLI tool result")
            observed[message["result_id"]] = (item["tool"], fingerprint(item["arguments"]),
                                               fingerprint(message["data"]))
    configured = False
    built = False
    tested = False
    for entry in records[1:]:
        phase = entry["phase"]
        if phase == "started":
            starts[entry["result_id"]] = (entry["tool"], entry["arguments_sha"])
        if phase != "finished":
            continue
        result_id = entry["result_id"]
        tool, arguments_sha = starts[result_id]
        if (result_id not in session.results or fingerprint(session.results[result_id]) != entry["output_sha"]
                or observed.pop(result_id, None) != (tool, arguments_sha, entry["output_sha"])):
            raise PolicyViolation("broker result does not match journal")
        changes = entry["changes"]
        if changes and tool not in {"workspace_write", "workspace_apply_patch"}:
            raise PolicyViolation("non-edit tool changed the projection")
        for path, digest in changes.items():
            allow_path(path, spec)
            allow_operation("modify", spec)
            if path not in expected or digest is None:
                raise PolicyViolation("unexpected brokered addition or deletion")
            expected[path] = digest
        if changes:
            built = tested = False
        execution = entry["execution"]
        if tool == "cmake_configure":
            configured = execution.get("status") == Status.SUCCEEDED and execution.get("exit_code") == 0
            built = tested = False
        elif tool == "cmake_build":
            built = configured and execution.get("status") == Status.SUCCEEDED and execution.get("exit_code") == 0
            tested = False
        elif tool == "ctest_run":
            tested = built and execution.get("status") == Status.SUCCEEDED and execution.get("exit_code") == 0
    if observed:
        raise PolicyViolation("CLI contains unbound tool calls")
    if not tested:
        raise PolicyViolation("missing successful brokered configure, build or test")
    base = spec["baseline"]
    if session.snapshot() != expected or not clean(worktree) or git(worktree, "rev-parse", "HEAD").decode().strip() != base:
        raise PolicyViolation("broker projection or candidate diverged")
    original = tree(worktree, base)
    edits = []
    for path, digest in sorted(expected.items()):
        source = session.workspace / path
        mode = original[path][0]
        if source.stat().st_mode & 0o777 != int(mode[-3:], 8):
            raise PolicyViolation("brokered file mode differs")
        if fingerprint(file_blob(worktree, base, path).decode()) != session.baseline[path]:
            raise PolicyViolation("baseline blob does not match the journal")
        if digest != session.baseline[path]:
            edits.append({"path": path, "content": source.read_bytes().decode()})
    return edits, {"journal_sha": hashlib.sha256(raw).hexdigest(),
                   "workspace_sha": fingerprint(expected), "baseline_tree": git(worktree, "rev-parse", f"{base}^{{tree}}").decode().strip(),
                   "tool_calls": len(starts), "worker_runs": sum(r.get("execution", {}).get("worker") == "bubblewrap" for r in records)}


def independent_pipeline(task, workspace, runner, guard, runtime, deadline):
    if cmake_distribution(runtime) is None:
        raise PolicyViolation("verified Volume-local CMake required")
    staged = git(workspace, "write-tree").decode().strip()
    pipeline = Path(tempfile.mkdtemp(prefix="independent-", dir=runner.temporary))
    identity = pipeline.stat()
    results = []
    for name, argv in BUILD.items():
        guard()
        window = min(30, deadline - time.time())
        if window <= 0:
            raise PolicyViolation("independent pipeline exceeded deadline")
        action = tool_plan([{"argv": argv}])[0]
        action["timeout"] = window
        started = time.time()
        before = resource.getrusage(resource.RUSAGE_CHILDREN)
        binary, raw = run_action(action, workspace, pipeline, runner, runtime)
        after = resource.getrusage(resource.RUSAGE_CHILDREN)
        item = {"task": task["id"], "candidate_tree": staged, "pipeline": pipeline.name,
                "step": name, "argv": [binary, *action["argv"][1:]], "cwd": "/workspace",
                "build_identity": [identity.st_dev, identity.st_ino], "start": started, "end": time.time(),
                "status": raw.status, "exit_code": raw.code, "elapsed": raw.elapsed, "timeout": window,
                "resources": {"child_user_seconds": after.ru_utime - before.ru_utime,
                              "child_system_seconds": after.ru_stime - before.ru_stime,
                              "child_peak_rss_kib": after.ru_maxrss,
                              "volume_free": shutil.disk_usage(runtime).free,
                              "root_free": shutil.disk_usage("/").free},
                "stdout_sha": hashlib.sha256(raw.stdout).hexdigest(), "stderr_sha": hashlib.sha256(raw.stderr).hexdigest()}
        results.append({**item, "digest": fingerprint(item)})
        if raw.status != Status.SUCCEEDED or raw.code != 0:
            break
    return {"required": True, "passed": len(results) == 3 and all(
        item["status"] == Status.SUCCEEDED and item["exit_code"] == 0 for item in results),
        "candidate_tree": staged, "steps": results}


def recovery_snapshot(settings, folder, task, invocation):
    """Observe durable recovery state without reopening or retrying the invocation."""
    role = invocation["role"]
    number = task["invocations"][role]
    root = folder / f"{role}-invocation-{number}"
    endpoint = root / "ipc"
    revoked = revoke_stale_endpoint(settings, endpoint) if (endpoint / "lease").exists() else False
    journal = root / "journal" / "tools.jsonl"
    egress = root / "egress"
    egress_revoked = (revoke_stale_endpoint(settings, egress, socket_name="egress.sock")
                      if (egress / "lease").exists() else False)
    evidence = {"invocation": invocation["invocation_id"], "endpoint_revoked": revoked,
                "egress_revoked": egress_revoked,
                "tool_calls": None, "journal_state": "EVIDENCE_INCOMPLETE"}
    if (egress / JOURNAL).exists():
        evidence["egress_usage"] = recover_egress(settings, egress / JOURNAL, task=task["id"],
                                                 invocation=invocation["invocation_id"], role=role,
                                                 task_policy_sha=task["policy_sha"])
    if journal.resolve() != journal or not journal.is_file() or journal.stat().st_size > 4 * 1024 * 1024:
        return evidence
    settings.verify_volume(journal)
    try:
        raw = journal.read_bytes()
        records = [json.loads(line)["record"] for line in raw.splitlines()]
        binding = records[0]["binding"]
        if (binding["task"], binding["invocation"], binding["policy_sha"]) != (
            task["id"], invocation["invocation_id"], task["policy_sha"]
        ):
            return evidence
        state = reconcile_journal(journal, binding)
        evidence.update(journal_state=state, sha256=hashlib.sha256(raw).hexdigest())
        if state != "EVIDENCE_INCOMPLETE":
            evidence["tool_calls"] = sum(record["phase"] == "started" for record in records)
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        pass
    return evidence
