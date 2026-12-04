import hashlib
import shutil
import tempfile
from pathlib import Path

from ..agent import Status
from ..process import Runner
from .policy import PolicyViolation
from .arena import check_provider_window


class SandboxUnavailable(ValueError):
    """The host cannot establish the required test boundary."""


def sandbox_argv(workspace: Path, temporary: Path, cwd: str, *, network: bool = False) -> list[str]:
    bwrap = shutil.which("bwrap", path="/usr/bin:/bin")
    if not bwrap:
        raise SandboxUnavailable("Bubblewrap executable is unavailable")
    path = workspace if cwd == "." else workspace / cwd
    if path.resolve() != path or not path.is_dir():
        raise PolicyViolation("test cwd is not an ordinary directory inside its worktree")
    argv = [bwrap, "--unshare-all", "--die-with-parent", "--new-session", "--cap-drop", "ALL",
            "--ro-bind", "/usr", "/usr", "--proc", "/proc", "--dev", "/dev"]
    for entry in ("bin", "sbin", "lib", "lib64"):
        host = Path("/") / entry
        if host.is_symlink():
            argv += ["--symlink", str(host.readlink()), str(host)]
        elif host.is_dir():
            argv += ["--ro-bind", str(host), str(host)]
    if network:
        argv.append("--share-net")
        for host in ("/etc/resolv.conf", "/etc/hosts", "/etc/ssl/certs"):
            if Path(host).exists():
                argv.extend(("--ro-bind", host, host))
    return [*argv, "--ro-bind", str(workspace), "/workspace", "--bind", str(temporary), "/tmp",
            "--chdir", "/workspace" if cwd == "." else f"/workspace/{cwd}", "--"]


def sandbox_probe(workspace: Path, temporary: Path, runner: Runner) -> None:
    with tempfile.TemporaryDirectory(dir=temporary) as tmp:
        result = runner.run([*sandbox_argv(workspace, Path(tmp), "."), "/usr/bin/true"],
                            workspace, {}, 5)
    if result.status != Status.SUCCEEDED:
        raise SandboxUnavailable("Bubblewrap isolated process probe failed")


def run_test(test: dict, workspace: Path, temporary: Path, runner: Runner, timeout: float) -> dict:
    check_provider_window()
    env = {"PATH": "/usr/bin:/bin", "HOME": "/tmp", "TMPDIR": "/tmp", "TMP": "/tmp",
           "TEMP": "/tmp", "PYTHONDONTWRITEBYTECODE": "1", **test["environment"]}
    with tempfile.TemporaryDirectory(dir=temporary) as tmp:
        result = runner.run([*sandbox_argv(workspace, Path(tmp), test["cwd"]), *test["argv"]],
                            workspace, env, min(timeout, test["timeout"]))
    evidence = test["evidence"]
    marker = evidence is None or evidence.encode() in result.stdout
    # Bubblewrap returns 1 for setup errors. A controlled test wrapper gives
    # positive evidence that exec occurred even when a nonzero exit is expected.
    launched = result.status in {Status.SUCCEEDED, Status.FAILED} and not result.stderr.startswith(b"bwrap:")
    passed = launched and result.code == test["exit_code"] and marker
    return {"required": test["required"], "passed": passed, "status": result.status,
            "exit_code": result.code, "elapsed_seconds": result.elapsed, "evidence_found": marker,
            "stdout_sha": hashlib.sha256(result.stdout).hexdigest(),
            "stderr_sha": hashlib.sha256(result.stderr).hexdigest()}


def gate(task: dict, rules: dict, tests: list, review: dict) -> dict:
    unresolved = []
    if not rules["passed"]:
        unresolved.append("hard rule failed")
    required = [test for test in tests if test["required"]]
    expected = [entry["required"] for entry in task["spec"]["tests"]]
    if (
        [test["required"] for test in tests] != expected
        or not required or not all(test["passed"] for test in required)
    ):
        unresolved.append("required test failed or missing")
    if review["verdict"] != "APPROVE":
        unresolved.append("review not approved")
    blocking = {"CRITICAL", "HIGH"}
    if not task["spec"]["allow_medium"]:
        blocking.add("MEDIUM")
    unresolved.extend(finding["id"] for finding in review["findings"] if finding["severity"] in blocking)
    unresolved.extend(task["spec"]["manual_rules"])
    return {"verdict": "REJECT" if unresolved else "ACCEPT", "rules": rules, "tests": tests,
            "review": review, "unresolved": unresolved, "candidate": task["candidate"],
            "baseline": task["spec"]["baseline"], "policy_sha": task["policy_sha"]}
