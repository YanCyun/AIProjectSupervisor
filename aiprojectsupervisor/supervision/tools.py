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
    "ctest": "/usr/bin/ctest", "artifact": "/tmp/program",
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


def cmake_distribution(runtime: Path | None) -> Path | None:
    if runtime is None:
        return None
    distribution = runtime / "tools/cmake/cmake-4.5.1-linux-x86_64"
    if not distribution.exists():
        return None
    if distribution.resolve() != distribution or any(
        not (binary := distribution / "bin" / name).is_file()
        or binary.resolve() != binary
        for name in ("cmake", "ctest")
    ):
        raise PolicyViolation("invalid Volume-local CMake distribution")
    return distribution


def run_action(action: dict, workspace: Path, scratch: Path, runner, runtime: Path | None):
    exe = Path(action["argv"][0])
    distribution = cmake_distribution(runtime) if exe.name in {"cmake", "ctest"} else None
    argv = sandbox_argv(workspace, scratch, action["cwd"])
    if distribution:
        argv[-1:-1] = ["--ro-bind", str(distribution), "/cmake"]
        binary = f"/cmake/bin/{exe.name}"
    elif not exe.is_relative_to("/tmp"):
        if not exe.is_file() or not exe.resolve().is_relative_to("/usr"):
            raise PolicyViolation(f"required developer tool unavailable: {exe.name}")
        # /etc/alternatives is intentionally not exposed to the sandbox.
        binary = str(exe.resolve())
    else:
        binary = str(exe)
    # Limits are per child; the PID namespace and parent-death cleanup
    # also bound descendant lifetimes.
    command = [*argv, "/usr/bin/prlimit", "--as=536870912", "--fsize=16777216",
               "--cpu=30", "--nofile=64", "--", binary, *action["argv"][1:]]
    env = {"PATH": "/usr/bin:/bin", "HOME": "/tmp", "TMPDIR": "/tmp", "PYTHONDONTWRITEBYTECODE": "1",
           **action["environment"]}
    result = runner.run(command, workspace, env, action["timeout"])
    return binary, result


def run_plan(plan: list, workspace: Path, runner, guard, *, runtime: Path | None = None) -> list[dict]:
    check_provider_window()
    output = []
    with tempfile.TemporaryDirectory(dir=runner.temporary) as work:
        for action in plan:
            guard()
            binary, result = run_action(action, workspace, Path(work), runner, runtime)
            exe = Path(action["argv"][0])
            passed = (result.status in {Status.SUCCEEDED, Status.FAILED}
                      and result.code == action["exit_code"] and not result.stderr.startswith(b"bwrap:")
                      and (not action["evidence"] or action["evidence"].encode() in result.stdout))
            output.append({"executable": exe.name, "argv": [binary, *action["argv"][1:]], "exit_code": result.code, "status": result.status,
                           "passed": passed, "elapsed_seconds": result.elapsed,
                           "stdout_sha": hashlib.sha256(result.stdout).hexdigest(),
                           "stderr_sha": hashlib.sha256(result.stderr).hexdigest()})
            if not passed and action["required"]:
                break
    return output
