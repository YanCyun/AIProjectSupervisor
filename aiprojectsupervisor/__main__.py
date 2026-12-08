import argparse
import json
import os
import stat
import subprocess
import sys
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from .adapters import CodexAdapter, CopilotAdapter
from .agent import Agent, MockAgent, Request, Result, Status
from .process import Runner
from .settings import ResourceBlocked, Settings
from .supervision import cli as task_cli
from .supervision.arena import check_provider_window
from .supervision.tasks import fingerprint


def build_agent(name: str, settings: Settings, runner: Runner) -> Agent:
    if name == "mock":
        return MockAgent()
    env = {
        key: os.environ[key]
        for key in ("PATH", "LANG", "LC_ALL", "SSL_CERT_FILE", "SSL_CERT_DIR")
        if key in os.environ
    }
    # Even children that fall back to HOME use project-owned storage.
    provider_root = settings.private_directory(settings.runtime / name)
    home = settings.private_directory(provider_root / "home")
    env["HOME"] = str(home)
    for suffix in ("CACHE", "CONFIG", "DATA", "STATE"):
        env[f"XDG_{suffix}_HOME"] = str(settings.private_directory(provider_root / suffix.lower()))
    for key in ("TMPDIR", "TMP", "TEMP"):
        env[key] = str(runner.temporary)
    if name == "codex":
        env["CODEX_HOME"] = str(settings.private_directory(home / ".codex"))
        env["CODEX_SQLITE_HOME"] = str(settings.private_directory(provider_root / "sqlite"))
        return CodexAdapter(settings.executable(name), runner, settings.runtime, env)
    if provider_root.stat().st_mode & 0o077:
        raise ValueError("Copilot credential directory must be owner-only")
    verify_copilot_config(provider_root)
    env["COPILOT_HOME"] = str(provider_root)
    return CopilotAdapter(settings.executable(name), runner, settings.runtime, env)


def verify_copilot_config(directory: Path) -> None:
    path = directory / "config.json"
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if (
        not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
        or info.st_uid != os.getuid() or info.st_mode & 0o077
    ):
        raise ValueError("Copilot credential config must be an owner-only regular file")


def copilot_login(settings: Settings, runner: Runner) -> int:
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError("run Copilot login in a foreground terminal")
    os.umask(0o077)
    agent = build_agent("copilot", settings, runner)
    directory = settings.runtime / "copilot"
    settings.verify_execution_storage()
    result = subprocess.run(
        [settings.executable("copilot"), "--no-auto-update", "--log-level=none", "login", "--device-code"],
        cwd=settings.runtime, env=agent.environment, timeout=300,
    )
    settings.verify_execution_storage()
    verify_copilot_config(directory)
    return result.returncode


def record(path: Path, result: Result) -> None:
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as log:
        info = os.fstat(log.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o077:
            raise ValueError("expected private regular execution log")
        entry = {
            "time": datetime.now(timezone.utc).isoformat(),
            "agent": result.agent, "status": result.status,
            "elapsed_seconds": round(result.elapsed_seconds, 3), "exit_code": result.exit_code,
        }
        log.write(json.dumps(entry) + "\n")


def main(argv: list[str] | None = None) -> int:
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(prog="python -m aiprojectsupervisor")
    parser.add_argument("--config", type=Path, default=root / "supervisor.toml")
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("probe", "run"):
        sub = commands.add_parser(command)
        sub.add_argument("agent", choices=["codex", "copilot", "mock"])
        if command == "run":
            sub.add_argument("--workspace", type=Path, required=True)
    commands.add_parser("copilot-login")
    task_cli.arguments(commands)
    args = parser.parse_args(argv)
    try:
        settings = Settings.load(args.config, root)
        if args.command == "task":
            return task_cli.run(args, settings)
        with settings.execution():
            temporary = settings.private_directory(settings.runtime / "tmp")
            runner = Runner(temporary, settings.output_limit, settings.verify_execution_storage)
            if args.command == "copilot-login":
                scope = "login:copilot:legacy"
                check_provider_window(settings, scope, "provider_login", fingerprint({"scope": scope}))
                return copilot_login(settings, runner)
            agent = build_agent(args.agent, settings, runner)
            if args.command == "probe":
                availability = agent.availability()
                print(json.dumps({
                    "agent": agent.name, "capability": asdict(agent.capability),
                    "availability": asdict(availability),
                }, ensure_ascii=False))
                return 0 if availability.compatible and availability.authenticated is not False else 1

            workspace = settings.workspace(args.workspace)
            if sys.stdin.isatty():
                raise ValueError("pass a prompt via stdin")
            data = sys.stdin.buffer.read(65537)
            if len(data) > 65536 or not data.strip():
                raise ValueError("prompt must contain between 1 and 65536 UTF-8 bytes")
            if args.agent in {"codex", "copilot"}:
                scope = f"legacy:{args.agent}:{workspace}"
                check_provider_window(settings, scope, "provider",
                                      fingerprint({"scope": scope, "timeout": settings.timeout}))
            result = agent.run(Request(data.decode("utf-8"), workspace, settings.timeout))
            settings.verify_execution_storage()
            record(settings.runtime / "runs.jsonl", result)
            print(json.dumps(asdict(result), ensure_ascii=False))
            return 0 if result.status == Status.SUCCEEDED else 1
    except KeyboardInterrupt:
        print(json.dumps({"status": "cancelled"}))
        return 130
    except ResourceBlocked as error:
        print(json.dumps({"status": "resource_blocked", "error": str(error)}, ensure_ascii=False))
        return 2
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print(json.dumps({"status": "configuration_error", "error": str(error)}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
