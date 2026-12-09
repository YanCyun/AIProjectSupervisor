import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiprojectsupervisor.process import Runner
from aiprojectsupervisor.supervision import runtime_ca
from aiprojectsupervisor.supervision.providers import Transport
from aiprojectsupervisor.supervision.sandbox import SandboxUnavailable, sandbox_argv
from test_broker import CONFIG


class RuntimeDependencyTests(unittest.TestCase):
    def test_ca_preflight_negative_cases(self):
        CONFIG.verify_execution_storage()
        with tempfile.TemporaryDirectory(dir=CONFIG.runtime) as name:
            file = Path(name) / "bundle.pem"
            runner = Runner(Path(name), 4096, CONFIG.verify_execution_storage)
            runtime = Transport(runner, Path(name), Path(name), Path(name) / "auth.json",
                                Path(name), Path(name) / "egress.sock", CONFIG)
            with patch("aiprojectsupervisor.supervision.providers.sandbox_argv", return_value=["bwrap", "--"]), \
                    patch("aiprojectsupervisor.supervision.providers.with_egress") as connect, \
                    patch.object(runtime_ca, "CA_SOURCE", file):
                with self.assertRaisesRegex(SandboxUnavailable, "CA preflight failed"):
                    runtime.run(["codex", "exec"], Path(name), {}, 1)
                file.write_bytes(b"invalid PEM")
                with self.assertRaisesRegex(SandboxUnavailable, "fingerprint differs"):
                    runtime.run(["codex", "exec"], Path(name), {}, 1)
                with patch.object(runtime_ca, "CA_SHA256", hashlib.sha256(file.read_bytes()).hexdigest()):
                    with self.assertRaisesRegex(SandboxUnavailable, "CA preflight failed"):
                        runtime.run(["codex", "exec"], Path(name), {}, 1)
                connect.assert_not_called()

    def test_ca_mount_is_read_only_and_isolated(self):
        CONFIG.verify_execution_storage()
        with tempfile.TemporaryDirectory(dir=CONFIG.runtime) as name:
            root = Path(name)
            temporary = CONFIG.private_directory(root / "tmp")
            wrapper = sandbox_argv(root, temporary, ".")
            argv, env = runtime_ca.mount_runtime_ca(wrapper, {"PATH": "/usr/bin:/bin"})
            self.assertEqual(argv[-4:], ["--ro-bind", str(runtime_ca.CA_SOURCE), runtime_ca.CA_TARGET, "--"])
            self.assertNotIn("/etc", argv)
            self.assertNotIn("--share-net", argv)
            self.assertNotIn(runtime_ca.CA_TARGET, wrapper)
            probe = """
import errno, hashlib, os, socket
path = os.environ["CODEX_CA_CERTIFICATE"]
assert {n for _, n in socket.if_nameindex()} == {"lo"}
assert not os.path.exists("/etc/resolv.conf")
assert hashlib.file_digest(open(path, "rb"), "sha256").hexdigest() == %r
try:
    os.open(path, os.O_WRONLY)
except OSError as error:
    assert error.errno == errno.EROFS
else:
    raise AssertionError("CA mount is writable")
""" % runtime_ca.CA_SHA256
            result = Runner(temporary, 4096, CONFIG.verify_execution_storage).run(
                [*argv, "/usr/bin/python3", "-c", probe], root, env, 5)
            self.assertEqual(result.code, 0, result.stderr)
            for args, environment in ((["bwrap", "--share-net", "--"], {}),
                                      (wrapper, {"SSL_CERT_FILE": "/other"}),
                                      (wrapper, {"CODEX_CA_CERTIFICATE": "/other"})):
                with self.assertRaises(SandboxUnavailable):
                    runtime_ca.mount_runtime_ca(args, environment)
