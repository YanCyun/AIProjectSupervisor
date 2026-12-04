"""A policy-authorized local tool plan over the Developer worktree."""
import hashlib
import tempfile
from pathlib import Path

from ..agent import Status
from .arena import check_provider_window
from .policy import PolicyViolation
from .sandbox import sandbox_argv

EXECUTABLES = {
    "python3": "/usr/bin/python3", "c++": "/usr/bin/c++", "cmake": "/usr/bin/cmake",
    "artifact": "/tmp/program",
}


def tool_plan(raw) -> list:
    from .policy import test_spec
    if not isinstance(raw, list) or len(raw) > 8:
        raise ValueError("tool plan must contain at most eight commands")
    plan = []
    for action in raw:
        test = test_spec(action)
        program = test["argv"][0]
        if program not in EXECUTABLES:
            raise PolicyViolation("developer tool is outside the approved executable list")
        plan.append({**test, "argv": [EXECUTABLES[program], *test["argv"][1:]]})
    return plan


def run_plan(plan: list, workspace: Path, runner, guard) -> list[dict]:
    check_provider_window()
    output = []
    with tempfile.TemporaryDirectory(dir=runner.temporary) as work:
        for action in plan:
            guard()
            exe = Path(action["argv"][0])
            if not exe.is_relative_to("/tmp"):
                if not exe.is_file() or not exe.resolve().is_relative_to("/usr"):
                    raise PolicyViolation(f"required developer tool unavailable: {exe.name}")
                # /etc/alternatives is intentionally not exposed to the sandbox.
                binary = str(exe.resolve())
            else:
                binary = str(exe)
            argv = sandbox_argv(workspace, Path(work), action["cwd"])
            # Limits are per child; the PID namespace and parent-death cleanup
            # also bound descendant lifetimes.
            command = [*argv, "/usr/bin/prlimit", "--as=536870912", "--fsize=16777216",
                       "--cpu=30", "--nofile=64", "--", binary, *action["argv"][1:]]
            env = {"PATH": "/usr/bin:/bin", "HOME": "/tmp", "TMPDIR": "/tmp", "PYTHONDONTWRITEBYTECODE": "1",
                   **action["environment"]}
            result = runner.run(command, workspace, env, action["timeout"])
            passed = (result.status in {Status.SUCCEEDED, Status.FAILED}
                      and result.code == action["exit_code"] and not result.stderr.startswith(b"bwrap:")
                      and (not action["evidence"] or action["evidence"].encode() in result.stdout))
            output.append({"executable": exe.name, "exit_code": result.code, "status": result.status,
                           "passed": passed, "elapsed_seconds": result.elapsed,
                           "stdout_sha": hashlib.sha256(result.stdout).hexdigest(),
                           "stderr_sha": hashlib.sha256(result.stderr).hexdigest()})
            if not passed and action["required"]:
                break
    return output
