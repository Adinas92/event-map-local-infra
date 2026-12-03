"""Przełącznik profilu deterministycznego AI: secrets-check, wrapper Compose i render (bez kontenerów)."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


REPO = Path(__file__).resolve().parents[1]
FULL_AI_OAUTH = (
    ("next-to-you", "NTY_EVENTMAP_AI_OAUTH_CLIENT_ID"),
    ("next-to-you", "NTY_EVENTMAP_AI_OAUTH_CLIENT_SECRET"),
    ("event-ai", "NTY_MCP_OAUTH_CLIENT_ID"),
    ("event-ai", "NTY_MCP_OAUTH_CLIENT_SECRET"),
)


class IsolatedEnv(unittest.TestCase):
    """Środowisko bez przełącznika, z prywatnym katalogiem sekretów, blokadą stacku i .env."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.secrets = self.root / "secrets"
        self.lock = self.root / "lock"
        self.lock.mkdir(mode=0o700)
        self.env_file = self.root / "stack.env"
        self.env = {
            key: value for key, value in os.environ.items()
            if not key.startswith(("EVENT_MAP_AI_MODE", "LLM_", "COMPOSE_FILE"))
        }
        self.env.update(
            EVENT_MAP_SECRETS_DIR=str(self.secrets),
            EVENT_MAP_STACK_LOCK_DIR=str(self.lock),
            XDG_CACHE_HOME=str(self.root / "cache"),
            EVENT_MAP_ENV_FILE=str(self.env_file),
            CONTAINER_ENGINE="docker",
        )

    def run_tool(self, command, extra_env=None):
        return subprocess.run(command, env={**self.env, **(extra_env or {})}, capture_output=True, text=True, cwd=REPO)


class SecretsCheckTest(IsolatedEnv):
    def setUp(self):
        super().setUp()
        for service, name in FULL_AI_OAUTH:
            path = self.secrets / service / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("synthetic")
        (self.secrets / "next-to-you" / "APP_AUTH_TOKEN_SECRET").write_text("synthetic")
        # Klucz i rejestr wystawcy OAuth LOCAL (ADR 0025), jak po make secrets-init.
        subprocess.run([sys.executable, str(REPO / "bin/oauth_local.py"), "sync", str(self.secrets)],
                       check=True, capture_output=True)

    def check(self, extra_env=None):
        return self.run_tool([str(REPO / "bin/secrets"), "check", "full-ai"], extra_env)

    def test_without_switch_missing_provider_fails(self):
        result = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("MISSING ai-provider", result.stdout)

    def test_switch_from_variable_skips_provider_with_reason(self):
        result = self.check({"EVENT_MAP_AI_MODE": "deterministic"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("MISSING", result.stdout)
        self.assertIn("SKIP ai-provider", result.stdout)
        self.assertIn("nie dowodzi integracji z Claude", result.stdout)

    def test_switch_from_stack_env_file(self):
        self.env_file.write_text('# komentarz\nEVENT_MAP_AI_MODE="Deterministic" # lokalnie\n')
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("SKIP ai-provider", result.stdout)

    def test_variable_wins_over_env_file(self):
        self.env_file.write_text("EVENT_MAP_AI_MODE=deterministic\n")
        result = self.check({"EVENT_MAP_AI_MODE": ""})
        self.assertEqual(result.returncode, 0)
        # Pusta zmienna nie przesłania .env; przełącznik z pliku nadal działa.
        self.assertIn("SKIP ai-provider", result.stdout)

    def test_other_full_ai_requirements_stay_with_switch(self):
        (self.secrets / "event-ai" / "NTY_MCP_OAUTH_CLIENT_SECRET").unlink()
        result = self.check({"EVENT_MAP_AI_MODE": "deterministic"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("MISSING event-ai/NTY_MCP_OAUTH_CLIENT_SECRET", result.stdout)
        self.assertNotIn("MISSING ai-provider", result.stdout)

    def test_provider_key_present_without_switch_passes(self):
        (self.secrets / "event-ai").mkdir(parents=True, exist_ok=True)
        (self.secrets / "event-ai" / "LLM_API_KEY").write_text("synthetic")
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("SKIP", result.stdout)

    def test_unknown_switch_value_is_rejected(self):
        result = self.check({"EVENT_MAP_AI_MODE": "scripted"})
        self.assertEqual(result.returncode, 2)
        self.assertIn("BLOCKED", result.stderr)

    def test_core_profile_ignores_switch(self):
        result = self.run_tool([str(REPO / "bin/secrets"), "check", "core"], {"EVENT_MAP_AI_MODE": "deterministic"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("SKIP", result.stdout)


class ComposeWrapperTest(IsolatedEnv):
    """Wrapper z atrapą docker: sprawdza tylko argumenty, nie uruchamia niczego."""

    def setUp(self):
        super().setUp()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        stub = self.bin / "docker"
        stub.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
        stub.chmod(0o700)
        self.env["PATH"] = f"{self.bin}:{self.env['PATH']}"
        self.compose = str(REPO / "bin/compose")
        self.overlay = str(REPO / "compose.deterministic-ai.yaml")
        self.base = str(REPO / "compose.yaml")

    def args(self, *arguments, extra_env=None):
        result = self.run_tool([self.compose, *arguments], extra_env)
        return result, result.stdout.splitlines()

    def test_without_switch_arguments_pass_through(self):
        result, lines = self.args("config", "--quiet")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(lines, ["compose", "config", "--quiet"])

    def test_switch_adds_base_and_overlay_last(self):
        result, lines = self.args("up", "-d", extra_env={"EVENT_MAP_AI_MODE": "deterministic"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(lines, ["compose", "-f", self.base, "-f", self.overlay, "up", "-d"])

    def test_no_arguments_in_both_modes_and_under_system_bash(self):
        for extra_env, expected in ((None, ["compose"]),
                                    ({"EVENT_MAP_AI_MODE": "deterministic"}, ["compose", "-f", self.base, "-f", self.overlay])):
            for command in ([self.compose], ["/bin/bash", self.compose]):
                with self.subTest(env=extra_env, command=command):
                    result = self.run_tool(command, extra_env)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.splitlines(), expected)

    def test_overlay_as_last_argument_before_empty_tail(self):
        result, lines = self.args("-f", self.base, extra_env={"EVENT_MAP_AI_MODE": "deterministic"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(lines, ["compose", "-f", self.base, "-f", self.overlay])

    def test_switch_places_overlay_after_explicit_files(self):
        self.env_file.write_text("EVENT_MAP_AI_MODE=deterministic\n")
        result, lines = self.args("-p", "isolated", "-f", self.base, "--profile", "test", "ps")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(lines, ["compose", "-p", "isolated", "-f", self.base, "-f", self.overlay,
                                 "--profile", "test", "ps"])

    def test_switch_with_oci_overlay_is_rejected(self):
        oci = str(REPO / "compose.oci.yaml")
        for arguments in (("-f", self.base, "-f", oci, "config"), ("--file", oci, "config"), (f"--file={oci}", "config")):
            with self.subTest(arguments=arguments):
                result, lines = self.args(*arguments, extra_env={"EVENT_MAP_AI_MODE": "deterministic"})
                self.assertEqual(result.returncode, 2)
                self.assertEqual(lines, [])
                self.assertIn("compose.oci.yaml", result.stderr)

    def test_oci_overlay_without_switch_is_allowed(self):
        oci = str(REPO / "compose.oci.yaml")
        result, lines = self.args("-f", self.base, "-f", oci, "config")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(lines, ["compose", "-f", self.base, "-f", oci, "config"])

    def test_unknown_switch_value_is_rejected(self):
        result, lines = self.args("config", extra_env={"EVENT_MAP_AI_MODE": "live"})
        self.assertEqual(result.returncode, 2)
        self.assertEqual(lines, [])


@unittest.skipUnless(shutil.which("docker"), "wymaga Docker CLI tylko do `docker compose config` (bez kontenerów)")
class ComposeRenderTest(IsolatedEnv):
    def setUp(self):
        super().setUp()
        for service in ("event-ai", "next-to-you"):
            (self.secrets / service).mkdir(parents=True)
        self.env["LLM_SCRIPT_FILE"] = "synthetic-script.json"

    def render(self, extra_env=None):
        result = self.run_tool([str(REPO / "bin/compose"), "config"], extra_env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    @staticmethod
    def event_ai_block(rendered):
        start = rendered.index("\n  event-ai:\n")
        end = rendered.index("\n  next-to-you:\n", start)
        return rendered[start:end]

    def test_default_render_keeps_anthropic_and_sets_local_environment(self):
        block = self.event_ai_block(self.render())
        self.assertIn("LLM_PROVIDER: anthropic", block)
        self.assertIn("AI_EVENT_SEARCH_LLM_PROVIDER: anthropic", block)
        self.assertIn("EVENT_AI_ENVIRONMENT: local", block)
        self.assertNotIn("LLM_SCRIPT_PATH", block)
        self.assertNotIn("/run/llm-scripts", block)

    def test_switch_render_uses_scripted_provider_and_read_only_scripts(self):
        block = self.event_ai_block(self.render({"EVENT_MAP_AI_MODE": "deterministic"}))
        self.assertIn("LLM_PROVIDER: scripted", block)
        self.assertIn("AI_EVENT_SEARCH_LLM_PROVIDER: scripted", block)
        self.assertIn("EVENT_AI_ENVIRONMENT: local", block)
        self.assertIn("LLM_SCRIPT_PATH: /run/llm-scripts/synthetic-script.json", block)
        self.assertIn(f"source: {REPO / 'fixtures/llm-scripts'}", block)
        mount_start = block.rindex("- type: bind", 0, block.index("target: /run/llm-scripts"))
        mount = block[mount_start:block.index("\n      - ", block.index("target: /run/llm-scripts"))] \
            if "\n      - " in block[block.index("target: /run/llm-scripts"):] else block[mount_start:]
        self.assertIn("read_only: true", mount)
        # Katalog sekretów nadal jest zamontowany osobno.
        self.assertIn("target: /run/secrets", block)

    def test_overlay_labels_event_ai_with_deterministic_mode(self):
        block = self.event_ai_block(self.render({"EVENT_MAP_AI_MODE": "deterministic"}))
        self.assertIn("com.event-map.ai-mode: deterministic", block)

    def test_default_render_has_no_mode_label(self):
        self.assertNotIn("com.event-map.ai-mode", self.event_ai_block(self.render()))

    def test_scripts_directory_is_configurable(self):
        custom = self.root / "scripts"
        custom.mkdir()
        block = self.event_ai_block(self.render({"EVENT_MAP_AI_MODE": "deterministic", "LLM_SCRIPTS_DIR": str(custom)}))
        self.assertIn(f"source: {custom}", block)

    def test_switch_requires_script_file_name(self):
        env = {k: v for k, v in self.env.items() if k != "LLM_SCRIPT_FILE"}
        result = subprocess.run([str(REPO / "bin/compose"), "config"], env={**env, "EVENT_MAP_AI_MODE": "deterministic"},
                                capture_output=True, text=True, cwd=REPO)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("LLM_SCRIPT_FILE", result.stderr)


if __name__ == "__main__":
    unittest.main()
