import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiprojectsupervisor.settings import Settings
from aiprojectsupervisor.supervision.providers import (
    CredentialState,
    auth_reason,
    inspect_role_auth,
    login_role,
    read_config,
    role_auth_file,
)

from aiprojectsupervisor.supervision.tasks import fingerprint
from fixture_authorization import FixtureAuthorization

ROOT = Path(__file__).resolve().parents[1]
CONFIG = Settings.load(ROOT / "supervisor.toml", ROOT)
COPILOT_CONFIG = b'// CLI-managed file\n/* local account */\n{"loggedInUsers":[{"fixture":true}]}\n'


class RoleAuthTests(unittest.TestCase):
    def setUp(self):
        CONFIG.verify_execution_storage()
        fixture = tempfile.TemporaryDirectory(dir=CONFIG.private_directory(CONFIG.runtime / "tmp"))
        self.addCleanup(fixture.cleanup)
        runtime = Path(fixture.name)
        self.settings = Settings(CONFIG.root, CONFIG.volume, CONFIG.uuid, runtime,
                                 CONFIG.timeout, CONFIG.output_limit, CONFIG.executables)
        self.auth = role_auth_file(self.settings, "copilot", "reviewer")
        self.auth.parent.mkdir(mode=0o700, parents=True)

    def write(self, data, mode=0o600):
        self.auth.write_bytes(data)
        self.auth.chmod(mode)

    def inspect(self):
        return inspect_role_auth(self.settings, "copilot", "reviewer")

    def test_empty_credential_file(self):
        self.write(b"")
        self.assertEqual(self.inspect().state, CredentialState.METADATA_INVALID)

    def test_malformed_json_with_comments(self):
        self.write(b'// hdr\n{"x": }')
        self.assertEqual(self.inspect().state, CredentialState.METADATA_INVALID)

    def test_unsupported_credential_formats(self):
        for raw in (b'[]', b'plain text', b'\xff', b'{}', b'{"loggedInUsers":[]}',
                    b'{"loggedInUsers":[{}],"loggedInUsers":[{}]}'):
            with self.subTest(raw=raw):
                self.write(raw)
                self.assertEqual(self.inspect().state, CredentialState.METADATA_INVALID)

    def test_comments_preserve_literal_strings(self):
        data = r'{"url":"https://sample/*ok*/","quoted":"a\"//z","n":1/* note */}'
        result = read_config(data.encode(), "copilot")
        self.assertEqual(result["url"], "https://sample/*ok*/")
        self.assertEqual(result["quoted"], 'a"//z')
        with self.assertRaises(ValueError):
            read_config(COPILOT_CONFIG, "codex")

    def test_cli_managed_config_is_locally_valid_not_authenticated(self):
        self.write(COPILOT_CONFIG)
        self.assertEqual(self.inspect().state, CredentialState.AUTHENTICATION_UNVERIFIED)
        self.assertIsNone(auth_reason(self.settings, "copilot", "reviewer"))

    def test_role_path_mismatch_is_not_reused(self):
        wrong = role_auth_file(self.settings, "copilot", "developer")
        wrong.parent.mkdir(mode=0o700, parents=True)
        wrong.write_bytes(COPILOT_CONFIG)
        wrong.chmod(0o600)
        self.assertEqual(self.inspect().state, CredentialState.ABSENT)
        self.auth.symlink_to(wrong)
        self.assertEqual(self.inspect().state, CredentialState.METADATA_INVALID)
        self.assertEqual(wrong.read_bytes(), COPILOT_CONFIG)

    def test_credential_permission_failure(self):
        self.write(COPILOT_CONFIG, mode=0o644)
        self.assertIn("storage is not private", self.inspect().reason)

    def test_billing_overrides_are_rejected_after_comment_handling(self):
        self.write(b'// cli\n{"loggedInUsers":[{}], "byok":{}}')
        self.assertIn("exclude provider overrides", self.inspect().reason)

    def test_recovery_rechecks_without_touching_other_role(self):
        codex = role_auth_file(self.settings, "codex", "developer")
        codex.parent.mkdir(mode=0o700, parents=True)
        source = b'{"auth_mode":"chatgpt"}'
        codex.write_bytes(source)
        codex.chmod(0o600)
        self.write(b"bad format")
        self.assertIsNotNone(self.inspect().reason)
        self.write(COPILOT_CONFIG)
        self.assertIsNone(self.inspect().reason)
        self.assertEqual(codex.read_bytes(), source)

    def test_error_does_not_expose_credential_data(self):
        marker = "fixture-secret-string-must-not-leak"
        self.write(marker.encode())
        self.assertNotIn(marker, repr(self.inspect()))

    def test_interrupted_login_never_verifies_success(self):
        self.write(COPILOT_CONFIG)
        scope = "login:copilot:reviewer"
        FixtureAuthorization(self, self.settings).grant(
            {"id": scope, "policy_sha": fingerprint({"scope": scope})}, "provider_login")
        with (
            patch("sys.stdin.isatty", return_value=True),
            patch("sys.stdout.isatty", return_value=True),
            patch("aiprojectsupervisor.supervision.providers.executable_for", return_value=("/cli", None)),
            patch.object(Settings, "verify_execution_storage"),
            patch.object(Settings, "verify_volume"),
            patch("aiprojectsupervisor.supervision.providers.subprocess.run",
                  return_value=subprocess.CompletedProcess(["/cli"], 130)),
        ):
            self.assertEqual(login_role(self.settings, "copilot", "reviewer"), 130)
        self.assertEqual(self.inspect().state, CredentialState.AUTHENTICATION_UNVERIFIED)
        self.assertEqual(self.auth.read_bytes(), COPILOT_CONFIG)
