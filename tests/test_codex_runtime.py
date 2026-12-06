import os
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from aiprojectsupervisor.supervision import codex_runtime as runtime
from aiprojectsupervisor.supervision.providers import executable_for
from aiprojectsupervisor.supervision.sandbox import SandboxUnavailable, sandbox_argv
from test_broker import CONFIG


class CodexRuntimeTests(unittest.TestCase):
    def setUp(self):
        tree = tempfile.TemporaryDirectory(dir=CONFIG.runtime)
        self.addCleanup(tree.cleanup)
        self.settings = replace(CONFIG, root=Path(tree.name))
        self.install = self.settings.root / runtime.RELATIVE_ROOT
        self.executable = self.install / runtime.EXECUTABLE
        self.executable.parent.mkdir(parents=True, mode=0o700)
        for directory in self.executable.parents:
            if directory == self.install.parent:
                break
            directory.chmod(0o700)
        self.executable.write_text("#!/bin/sh\necho 'codex-cli 0.173.0'\n")
        self.executable.chmod(0o700)
        self.manifest = self.install / "package.json"
        self.manifest.write_text("{}")
        self.manifest.chmod(0o600)
        lock = patch.multiple(runtime, EXECUTABLE_SHA256=runtime.file_digest(self.executable),
                              PACKAGE_SHA256=runtime.package_digest(self.install))
        lock.start()
        self.addCleanup(lock.stop)

    def test_pinned_runtime_ignores_path_and_global_drift(self):
        drift = self.settings.root / "codex"
        drift.write_text("#!/bin/sh\necho 'codex-cli 0.174.0'\n")
        drift.chmod(0o700)
        settings = replace(self.settings, executables={**self.settings.executables, "codex": str(drift)})
        with patch.dict(os.environ, PATH=f"{drift.parent}:/usr/bin:/bin"):
            self.assertEqual(executable_for(settings, "codex"), (runtime.SANDBOX_EXECUTABLE, self.install))
            self.executable.unlink()
            with self.assertRaises(SandboxUnavailable):
                executable_for(settings, "codex")

    def test_rejects_wrong_binary_and_version(self):
        self.executable.write_text("#!/bin/sh\necho 'codex-cli 0.174.0'\n")
        with self.assertRaisesRegex(SandboxUnavailable, "executable fingerprint"):
            runtime.pinned_install(self.settings)

    def test_rejects_runtime_dependency_drift(self):
        self.manifest.write_text('{"unexpected":true}')
        with self.assertRaisesRegex(SandboxUnavailable, "package fingerprint"):
            runtime.pinned_install(self.settings)

    def test_rejects_symlink_outside_runtime(self):
        alternate = self.settings.root / "outside"
        self.install.rename(alternate)
        self.install.symlink_to(alternate, target_is_directory=True)
        with self.assertRaisesRegex(SandboxUnavailable, "path differs"):
            runtime.pinned_install(self.settings)

    def test_actual_runtime_is_read_only_inside_sandbox(self):
        install = Path(CONFIG.root / runtime.RELATIVE_ROOT)
        # setUp's miniature lock must not be used for the real installation.
        base = self.settings.root
        workspace, scratch = base / "empty", base / "tmp"
        workspace.mkdir()
        scratch.mkdir()
        sandbox = sandbox_argv(workspace, scratch, ".")
        sandbox[-1:-1] = ["--ro-bind", str(install), "/provider"]
        script = """
import errno, subprocess, sys
assert subprocess.check_output([sys.argv[1], '--version']).strip() == b'codex-cli 0.173.0'
for path, flags in [('/provider/package.json', 1), ('/provider/forbidden', 65)]:
    try:
        import os
        fd = os.open(path, flags)
    except OSError as exc:
        assert exc.errno == errno.EROFS, exc
    else:
        os.close(fd)
        raise AssertionError('runtime is writable')
"""
        result = subprocess.run([*sandbox, "/usr/bin/python3", "-c", script, runtime.SANDBOX_EXECUTABLE],
                                env={"PATH": "/usr/bin:/bin", "HOME": "/tmp"}, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
