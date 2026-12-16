import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest


REPO = Path(__file__).resolve().parents[1]


class OciSecretImportTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / "fixture"
        self.source.write_bytes(b"synthetic first line\nsynthetic second line\n")
        self.secrets = self.root / "secrets"

    def import_file(self, service, name):
        return subprocess.run(
            [str(REPO / "bin/secrets"), "set-file", service, name, str(self.source)],
            env={**os.environ, "EVENT_MAP_SECRETS_DIR": str(self.secrets)},
            capture_output=True,
        )

    def test_import_preserves_bytes_and_permissions_without_printing_value(self):
        for name in ("oci_config", "oci_api_key.pem"):
            with self.subTest(name=name):
                result = self.import_file("next-to-you", name)
                self.assertEqual(result.returncode, 0, result.stderr)
                target = self.secrets / "next-to-you" / name
                self.assertEqual(target.read_bytes(), self.source.read_bytes())
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
                self.assertNotIn(b"synthetic", result.stdout + result.stderr)

    def test_import_rejects_empty_input_and_other_secrets(self):
        self.assertNotEqual(self.import_file("next-to-you", "APP_AUTH_TOKEN_SECRET").returncode, 0)
        self.assertNotEqual(self.import_file("event-ai", "oci_config").returncode, 0)
        self.source.write_bytes(b"")
        self.assertNotEqual(self.import_file("next-to-you", "oci_config").returncode, 0)
        self.assertFalse(self.secrets.exists())

    def test_import_rejects_directory_as_destination(self):
        target = self.secrets / "next-to-you" / "oci_config"
        target.mkdir(parents=True)
        result = self.import_file("next-to-you", "oci_config")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(list(target.iterdir()), [])


class EventImageClientSecretsTest(unittest.TestCase):
    NAMES = ("NTY_EVENT_IMAGE_GENERATION_OAUTH_CLIENT_ID", "NTY_EVENT_IMAGE_GENERATION_OAUTH_CLIENT_SECRET")

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.secrets = Path(directory.name) / "secrets"
        self.env = {**os.environ, "EVENT_MAP_SECRETS_DIR": str(self.secrets),
                    "EVENT_MAP_ENV_FILE": str(Path(directory.name) / "none.env")}

    def run_secrets(self, *arguments):
        return subprocess.run([str(REPO / "bin/secrets"), *arguments], env=self.env, capture_output=True, text=True)

    def test_manifest_requires_event_image_client_for_full_ai_only(self):
        rows = [line.split("\t") for line in (REPO / "config/secrets-manifest.tsv").read_text().splitlines()]
        for name in self.NAMES:
            with self.subTest(name=name):
                self.assertEqual([row[:3] for row in rows if row[1] == name], [["next-to-you", name, "full-ai"]])

    def test_check_names_missing_client_and_init_generates_it_without_printing_values(self):
        before = self.run_secrets("check", "full-ai")
        for name in self.NAMES:
            self.assertIn(f"MISSING next-to-you/{name}", before.stdout)
        init = self.run_secrets("init")
        self.assertEqual(init.returncode, 0, init.stderr)
        for name in self.NAMES:
            value = (self.secrets / "next-to-you" / name).read_text()
            self.assertTrue(value)
            self.assertNotIn(value, init.stdout + init.stderr)
        after = self.run_secrets("check", "full-ai")
        self.assertNotIn("NTY_EVENT_IMAGE_GENERATION", after.stdout)

    def test_remove_points_to_init_for_event_image_client(self):
        self.assertEqual(self.run_secrets("init").returncode, 0)
        result = self.run_secrets("remove", "next-to-you", self.NAMES[1])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("make secrets-init", result.stdout)
        self.assertFalse((self.secrets / "next-to-you" / self.NAMES[1]).exists())

    def test_repo_files_hold_no_client_credential_values(self):
        for name in self.NAMES:
            with self.subTest(name=name):
                for path in ("compose.yaml", "compose.deterministic-ai.yaml"):
                    for line in (REPO / path).read_text().splitlines():
                        if name in line and not line.lstrip().startswith("#"):
                            self.fail(f"{path} ustawia {name} wartością: {line.strip()}")
                self.assertFalse(list((REPO / "config/next-to-you/local-defaults").glob(name)))


class ChatSummaryClientSecretsTest(unittest.TestCase):
    NAMES = ("NTY_AI_CHAT_HISTORY_SUMMARY_OAUTH_CLIENT_ID", "NTY_AI_CHAT_HISTORY_SUMMARY_OAUTH_CLIENT_SECRET")

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.secrets = Path(directory.name) / "secrets"
        self.env = {**os.environ, "EVENT_MAP_SECRETS_DIR": str(self.secrets),
                    "EVENT_MAP_ENV_FILE": str(Path(directory.name) / "none.env")}

    def run_secrets(self, *arguments):
        return subprocess.run([str(REPO / "bin/secrets"), *arguments], env=self.env, capture_output=True, text=True)

    def test_manifest_requires_chat_summary_client_for_full_ai_only(self):
        rows = [line.split("\t") for line in (REPO / "config/secrets-manifest.tsv").read_text().splitlines()]
        for name in self.NAMES:
            with self.subTest(name=name):
                self.assertEqual([row[:3] for row in rows if row[1] == name], [["next-to-you", name, "full-ai"]])

    def test_check_names_missing_client_and_init_generates_it_without_printing_values(self):
        before = self.run_secrets("check", "full-ai")
        for name in self.NAMES:
            self.assertIn(f"MISSING next-to-you/{name}", before.stdout)
        init = self.run_secrets("init")
        self.assertEqual(init.returncode, 0, init.stderr)
        for name in self.NAMES:
            value = (self.secrets / "next-to-you" / name).read_text()
            self.assertTrue(value)
            self.assertNotIn(value, init.stdout + init.stderr)
        after = self.run_secrets("check", "full-ai")
        self.assertNotIn("NTY_AI_CHAT_HISTORY_SUMMARY", after.stdout)

    def test_remove_points_to_init_for_chat_summary_client(self):
        self.assertEqual(self.run_secrets("init").returncode, 0)
        result = self.run_secrets("remove", "next-to-you", self.NAMES[1])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("make secrets-init", result.stdout)
        self.assertFalse((self.secrets / "next-to-you" / self.NAMES[1]).exists())

    def test_repo_files_hold_no_client_credential_values(self):
        for name in self.NAMES:
            with self.subTest(name=name):
                for path in ("compose.yaml", "compose.deterministic-ai.yaml"):
                    for line in (REPO / path).read_text().splitlines():
                        if name in line and not line.lstrip().startswith("#"):
                            self.fail(f"{path} ustawia {name} wartością: {line.strip()}")
                self.assertFalse(list((REPO / "config/next-to-you/local-defaults").glob(name)))
