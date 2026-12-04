import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from aiprojectsupervisor.__main__ import build_agent, copilot_login, main, verify_copilot_config
from aiprojectsupervisor.adapters import CodexAdapter, CopilotAdapter
from aiprojectsupervisor.agent import MockAgent, Request, Status
from aiprojectsupervisor.process import Runner
from aiprojectsupervisor.settings import ROOT_MINIMUM, ResourceBlocked, Settings, mounted_at


PROJECT = Path(__file__).resolve().parents[1]
CONFIG = Settings.load(PROJECT / "supervisor.toml", PROJECT)


class SupervisorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        mount = mounted_at(PROJECT)
        if mount["target"] != str(CONFIG.volume) or mount["uuid"] != CONFIG.uuid:
            raise RuntimeError("run tests on the configured project volume")
        CONFIG.private_directory(CONFIG.runtime)
        cls.test_root = CONFIG.private_directory(CONFIG.runtime / "tests")

    def setUp(self):
        fixture = tempfile.TemporaryDirectory(dir=self.test_root)
        self.addCleanup(fixture.cleanup)
        self.path = Path(fixture.name)
        self.runner = Runner(self.path, 4096)
        self.request = Request("fixture input", self.path, 3)

    def cli_fixture(self, source: str) -> str:
        path = self.path / "provider-fixture"
        path.write_text(f"#!{sys.executable}\n" + source, encoding="utf-8")
        path.chmod(0o700)
        return str(path)

    def test_mock_success_and_failure(self):
        self.assertEqual(MockAgent().run(self.request).response, "MOCK_OK")
        self.assertEqual(MockAgent(status=Status.TIMED_OUT).run(self.request).status, Status.TIMED_OUT)

    def test_missing_executable(self):
        agent = CodexAdapter(str(self.path / "absent"), self.runner, self.path, {})
        self.assertFalse(agent.availability().installed)
        self.assertEqual(agent.run(self.request).status, Status.UNAVAILABLE)

    def test_capability_probe_does_not_infer_auth(self):
        executable = self.cli_fixture(
            'import sys\n'
            'if "--version" in sys.argv:\n'
            '    print("GitHub Copilot CLI 1.0.120.")\n'
            'else:\n'
            '    print("--prompt --available-tools --deny-tool --no-ask-user --sync-session --sandbox")\n'
        )
        result = CopilotAdapter(executable, self.runner, self.path, {}).availability()
        self.assertTrue(result.installed)
        self.assertTrue(result.compatible)
        self.assertIsNone(result.authenticated)
        self.assertEqual(result.version, "1.0.120")

    def test_incompatible_cli(self):
        executable = self.cli_fixture('print("codex-cli 0.173.0")\n')
        availability = CodexAdapter(executable, self.runner, self.path, {}).availability()
        self.assertTrue(availability.installed)
        self.assertFalse(availability.compatible)

    def test_codex_jsonl_and_prompt_via_stdin(self):
        executable = self.cli_fixture(
            'import json, sys\n'
            'assert "--sandbox" in sys.argv and "read-only" in sys.argv\n'
            'assert "fixture input" not in sys.argv\n'
            'item = {"type":"agent_message", "text":sys.stdin.read()}\n'
            'print(json.dumps({"type":"item.completed", "item":item}))\n'
            'print(json.dumps({"type":"turn.completed"}))\n'
        )
        result = CodexAdapter(executable, self.runner, self.path, {}).run(self.request)
        self.assertEqual((result.status, result.response), (Status.SUCCEEDED, self.request.prompt))

    def test_codex_rejects_incomplete_response(self):
        executable = self.cli_fixture(
            'print(\'{"type":"item.completed","item":{"type":"agent_message","text":"partial"}}\')\n'
        )
        result = CodexAdapter(executable, self.runner, self.path, {}).run(self.request)
        self.assertEqual(result.status, Status.INVALID_RESPONSE)
        self.assertIsNone(result.response)

    def test_copilot_command_and_stdout(self):
        executable = self.cli_fixture(
            'import sys\n'
            'assert "--sandbox" in sys.argv and "--deny-tool=shell,write" in sys.argv\n'
            'assert "--sync-session=off" in sys.argv and "--allow-all" not in sys.argv\n'
            'print(sys.stdin.read())\n'
        )
        result = CopilotAdapter(executable, self.runner, self.path, {}).run(self.request)
        self.assertEqual((result.status, result.response), (Status.SUCCEEDED, self.request.prompt))

    def test_provider_errors(self):
        for diagnostic, expected in [
            ("Please log in to continue", Status.AUTH_REQUIRED),
            ("Error: No authentication information found.", Status.AUTH_REQUIRED),
            ("429: rate limit", Status.LIMIT_REACHED),
            ("network error", Status.FAILED),
        ]:
            with self.subTest(diagnostic=diagnostic):
                executable = self.cli_fixture(
                    f"import sys\nprint({diagnostic!r}, file=sys.stderr)\nsys.exit(1)\n"
                )
                result = CopilotAdapter(executable, self.runner, self.path, {}).run(self.request)
                self.assertEqual((result.status, result.exit_code), (expected, 1))
                self.assertIsNone(result.response)
                self.assertEqual(result.error, expected.value)

    def test_output_limit_is_combined(self):
        executable = self.cli_fixture(
            'import sys\nprint("x" * 2500)\nprint("y" * 2500, file=sys.stderr)\n'
        )
        result = self.runner.run([executable], self.path, {}, 3)
        self.assertEqual(result.status, Status.OUTPUT_LIMIT)
        self.assertLessEqual(len(result.stdout) + len(result.stderr), 4096)

    def test_timeout_terminates_process_group(self):
        marker = self.path / "unexpected-write"
        child = f"import time; time.sleep(0.65); open({str(marker)!r}, 'w').close()"
        executable = self.cli_fixture(
            f"import subprocess, sys, time\nsubprocess.Popen([sys.executable, '-c', {child!r}])\n"
            "print('child started', flush=True)\ntime.sleep(10)\n"
        )
        result = self.runner.run([executable], self.path, {}, 0.3)
        self.assertEqual(result.status, Status.TIMED_OUT)
        self.assertIn(b"child started", result.stdout)
        time.sleep(0.65)
        self.assertFalse(marker.exists())

    def test_timeout_after_output_pipes_close(self):
        executable = self.cli_fixture("import os, time\nos.close(1)\nos.close(2)\ntime.sleep(10)\n")
        result = self.runner.run([executable], self.path, {}, 0.2)
        self.assertEqual(result.status, Status.TIMED_OUT)

    def test_policy_rejects_wrong_volume_before_writes(self):
        root = self.path / "project"
        root.mkdir()
        settings = Settings(root, self.path, "expected", root / ".runtime", 1, 4096, {})
        with patch("aiprojectsupervisor.settings.mounted_at", return_value={"target": "/", "uuid": "wrong"}):
            with self.assertRaisesRegex(ValueError, "not mounted"):
                with settings.execution():
                    self.fail("execution should be blocked")
        self.assertFalse(settings.runtime.exists())

    def test_policy_preserves_root_reserve(self):
        actual = mounted_at(PROJECT)
        with patch("aiprojectsupervisor.settings.mounted_at", return_value=actual):
            with patch("aiprojectsupervisor.settings.shutil.disk_usage", return_value=SimpleNamespace(free=6 * 1024**3)):
                with self.assertRaisesRegex(ValueError, "Arena reserve"):
                    CONFIG.verify_storage()

    def test_uuid_mismatch_on_expected_mount_is_blocked(self):
        actual = mounted_at(PROJECT)
        actual["uuid"] = "wrong"
        with patch("aiprojectsupervisor.settings.mounted_at", return_value=actual):
            with self.assertRaisesRegex(ResourceBlocked, "not mounted"):
                CONFIG.verify_storage()

    def test_policy_rejects_low_volume_space(self):
        with patch("aiprojectsupervisor.settings.shutil.disk_usage",
                   side_effect=[SimpleNamespace(free=ROOT_MINIMUM), SimpleNamespace(free=10)]):
            with self.assertRaisesRegex(ResourceBlocked, "volume has insufficient"):
                CONFIG.verify_storage()

    def test_low_space_during_run_kills_process_group(self):
        marker = self.path / "escaped-cleanup"
        child = f"import time; time.sleep(1.35); open({str(marker)!r}, 'w').close()"
        executable = self.cli_fixture(
            f"import subprocess, sys, time\nsubprocess.Popen([sys.executable, '-c', {child!r}])\n"
            "time.sleep(10)\n"
        )
        check = Mock(side_effect=[None, ResourceBlocked("simulated low space")])
        runner = Runner(self.path, 4096, check)
        with self.assertRaises(ResourceBlocked):
            runner.run([executable], self.path, {}, 5)
        time.sleep(0.45)
        self.assertFalse(marker.exists())

    def test_post_run_capacity_failure_overrides_cli_success(self):
        executable = self.cli_fixture("print('completed')\n")
        check = Mock(side_effect=[None, ResourceBlocked("post-run reserve breach")])
        with self.assertRaisesRegex(ResourceBlocked, "post-run"):
            Runner(self.path, 4096, check).run([executable], self.path, {}, 3)
        self.assertEqual(check.call_count, 2)

    def test_copilot_config_requires_private_regular_file(self):
        config = self.path / "config.json"
        config.touch(mode=0o600)
        verify_copilot_config(self.path)
        config.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "owner-only"):
            verify_copilot_config(self.path)
        config.unlink()
        config.symlink_to(self.path / "outside")
        with self.assertRaisesRegex(ValueError, "owner-only"):
            verify_copilot_config(self.path)

    def test_login_reuses_adapter_environment(self):
        runtime = self.path / "runtime"
        settings = Settings(self.path, CONFIG.volume, CONFIG.uuid, runtime, 1, 4096,
                            {"codex": "codex", "copilot": "copilot"})
        settings.private_directory(runtime)
        runner = Runner(settings.private_directory(runtime / "tmp"), 4096)
        expected = build_agent("copilot", settings, runner).environment
        real_run = subprocess.run
        with (
            patch("sys.stdin.isatty", return_value=True),
            patch("sys.stdout.isatty", return_value=True),
            patch("aiprojectsupervisor.__main__.os.umask") as umask,
            patch("aiprojectsupervisor.__main__.subprocess.run",
                  wraps=subprocess.run) as called,
        ):
            def substitute(argv, **kwargs):
                if argv[0] == "copilot":
                    return SimpleNamespace(returncode=0)
                return real_run(argv, **kwargs)
            called.side_effect = substitute
            self.assertEqual(copilot_login(settings, runner), 0)
        umask.assert_called_once_with(0o077)
        login = next(call for call in called.call_args_list if call.args[0][0] == "copilot")
        self.assertEqual(login.args[0][-2:], ["login", "--device-code"])
        self.assertEqual(login.kwargs["env"], expected)
        self.assertEqual(login.kwargs["cwd"], runtime)

    def test_workspace_rejects_external_symlink(self):
        runtime = self.path / "runtime"
        base = runtime / "workspaces"
        base.mkdir(parents=True)
        (base / "outside").symlink_to(self.path, target_is_directory=True)
        settings = Settings(self.path, CONFIG.volume, CONFIG.uuid, runtime, 1, 4096, {})
        with self.assertRaisesRegex(ValueError, "isolated runtime"):
            settings.workspace(base / "outside")

    def test_provider_homes_and_all_temp_variables_on_volume(self):
        runtime = self.path / "runtime"
        settings = Settings(self.path, CONFIG.volume, CONFIG.uuid, runtime, 1, 4096,
                            {"codex": "codex", "copilot": "copilot"})
        settings.private_directory(runtime)
        runner = Runner(settings.private_directory(runtime / "tmp"), 4096)
        with patch.dict(os.environ, {"HOME": "/shared", "CODEX_HOME": "/external"}):
            codex = build_agent("codex", settings, runner).environment
            copilot = build_agent("copilot", settings, runner).environment
        for env in (codex, copilot):
            for key, value in env.items():
                if key.endswith("_HOME") or key in {"HOME", "TMPDIR", "TMP", "TEMP"}:
                    self.assertTrue(Path(value).is_relative_to(runtime), key)
                    self.assertEqual(os.stat(value).st_dev, self.path.stat().st_dev)
        self.assertNotEqual(codex["HOME"], copilot["HOME"])

    def test_runtime_symlink_is_rejected_before_target_creation(self):
        target = self.path / "outside"
        target.mkdir()
        runtime = self.path / "runtime"
        runtime.symlink_to(target, target_is_directory=True)
        settings = Settings(self.path, CONFIG.volume, CONFIG.uuid, runtime, 1, 4096, {})
        with self.assertRaisesRegex(ValueError, "free of symlinks"):
            settings.private_directory(runtime / "tmp")
        self.assertFalse((target / "tmp").exists())

    def test_nested_mount_with_same_uuid_is_rejected(self):
        base = self.path / "runtime"
        base.mkdir()
        settings = Settings(self.path, CONFIG.volume, CONFIG.uuid, base, 1, 4096, {})
        with patch("aiprojectsupervisor.settings.mounted_at",
                   return_value={"target": str(base), "uuid": CONFIG.uuid, "options": "rw"}):
            with self.assertRaisesRegex(ValueError, "expected writable project volume"):
                settings.private_directory(base / "tmp")
        self.assertFalse((base / "tmp").exists())

    def test_mock_cli_structured_output_and_private_metadata_log(self):
        runtime = self.path / "runtime"
        fixture = runtime / "workspaces" / "fixture"
        fixture.mkdir(parents=True)
        settings = Settings(self.path, CONFIG.volume, CONFIG.uuid, runtime, 1, 4096, {})
        output = io.StringIO()
        with (
            patch("aiprojectsupervisor.__main__.Settings.load", return_value=settings),
            patch.object(Settings, "verify_storage"),
            patch("sys.stdin", io.TextIOWrapper(io.BytesIO(b"private fixture input"))),
            contextlib.redirect_stdout(output),
        ):
            self.assertEqual(main(["run", "mock", "--workspace", str(fixture)]), 0)
        self.assertEqual(json.loads(output.getvalue())["response"], "MOCK_OK")
        log = runtime / "runs.jsonl"
        entry = json.loads(log.read_text())
        self.assertEqual(entry["status"], "succeeded")
        self.assertEqual(log.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("private fixture input", log.read_text())
        self.assertNotIn("MOCK_OK", log.read_text())


if __name__ == "__main__":
    unittest.main()
