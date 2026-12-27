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
    ("next-to-you", "NTY_EVENT_IMAGE_GENERATION_OAUTH_CLIENT_ID"),
    ("next-to-you", "NTY_EVENT_IMAGE_GENERATION_OAUTH_CLIENT_SECRET"),
    ("next-to-you", "NTY_AI_CHAT_HISTORY_SUMMARY_OAUTH_CLIENT_ID"),
    ("next-to-you", "NTY_AI_CHAT_HISTORY_SUMMARY_OAUTH_CLIENT_SECRET"),
    ("event-ai", "NTY_MCP_OAUTH_CLIENT_ID"),
    ("event-ai", "NTY_MCP_OAUTH_CLIENT_SECRET"),
    ("event-ai", "NTY_INGESTION_OAUTH_CLIENT_ID"),
    ("event-ai", "NTY_INGESTION_OAUTH_CLIENT_SECRET"),
    ("event-ai", "VOYAGE_API_KEY"),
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
            if not key.startswith(("EVENT_MAP_AI_MODE", "EVENT_MAP_EMBEDDINGS_CACHE_MODE", "EVENT_AI_MODEL_CACHE_VOLUME",
                                   "LLM_", "COMPOSE_FILE", "NTY_AI_CHAT_HISTORY_SUMMARY"))
        }
        self.env.update(
            EVENT_MAP_SECRETS_DIR=str(self.secrets),
            EVENT_MAP_STACK_LOCK_DIR=str(self.lock),
            XDG_CACHE_HOME=str(self.root / "cache"),
            EVENT_MAP_ENV_FILE=str(self.env_file),
            # Compose sam czyta .env z katalogu repo: bez tego wynik zależałby od prywatnych ustawień checkoutu.
            COMPOSE_DISABLE_ENV_FILE="1",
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

    def test_off_mode_skips_provider_with_reason(self):
        result = self.check({"EVENT_MAP_AI_MODE": "off"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("MISSING", result.stdout)
        self.assertIn("SKIP ai-provider", result.stdout)
        self.assertIn("EVENT_MAP_AI_MODE=off", result.stdout)
        self.assertIn("nie dowodzi niczego o AI", result.stdout)

    def test_off_mode_keeps_oauth_requirements(self):
        (self.secrets / "event-ai" / "NTY_MCP_OAUTH_CLIENT_SECRET").unlink()
        result = self.check({"EVENT_MAP_AI_MODE": "off"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("MISSING event-ai/NTY_MCP_OAUTH_CLIENT_SECRET", result.stdout)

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
        self.assertIn("deterministic, off albo puste", result.stderr)

    def drop_voyage_key(self):
        (self.secrets / "event-ai" / "VOYAGE_API_KEY").unlink()

    def test_cache_only_with_deterministic_does_not_require_voyage_key(self):
        self.drop_voyage_key()
        result = self.check({"EVENT_MAP_AI_MODE": "deterministic", "EVENT_MAP_EMBEDDINGS_CACHE_MODE": "cache-only"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("MISSING", result.stdout)
        self.assertIn("SKIP embeddings-key", result.stdout)

    def test_cache_only_mode_from_env_file(self):
        self.drop_voyage_key()
        self.env_file.write_text("EVENT_MAP_AI_MODE=deterministic\nEVENT_MAP_EMBEDDINGS_CACHE_MODE=cache-only\n")  # pragma: allowlist secret -- synthetic env-file content, not a credential
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("SKIP embeddings-key", result.stdout)

    def test_voyage_key_stays_required_outside_cache_only(self):
        self.drop_voyage_key()
        for extra in ({"EVENT_MAP_AI_MODE": "deterministic"},
                      {"EVENT_MAP_AI_MODE": "deterministic", "EVENT_MAP_EMBEDDINGS_CACHE_MODE": "off"},
                      {"EVENT_MAP_AI_MODE": "deterministic", "EVENT_MAP_EMBEDDINGS_CACHE_MODE": ""}):
            with self.subTest(extra=extra):
                result = self.check(extra)
                self.assertEqual(result.returncode, 1)
                self.assertIn("MISSING event-ai/VOYAGE_API_KEY", result.stdout)

    def test_cache_only_is_ignored_without_deterministic_mode_with_a_warning(self):
        self.drop_voyage_key()
        (self.secrets / "event-ai" / "LLM_API_KEY").write_text("synthetic")
        for mode in (None, "off"):
            with self.subTest(mode=mode):
                extra = {"EVENT_MAP_EMBEDDINGS_CACHE_MODE": "cache-only"}
                if mode:
                    extra["EVENT_MAP_AI_MODE"] = mode
                result = self.check(extra)
                self.assertEqual(result.returncode, 1)
                self.assertIn("MISSING event-ai/VOYAGE_API_KEY", result.stdout)
                self.assertIn("WARN: EVENT_MAP_EMBEDDINGS_CACHE_MODE=cache-only", result.stderr)

    def test_cache_only_keeps_the_other_requirements(self):
        self.drop_voyage_key()
        (self.secrets / "event-ai" / "NTY_MCP_OAUTH_CLIENT_SECRET").unlink()
        result = self.check({"EVENT_MAP_AI_MODE": "deterministic", "EVENT_MAP_EMBEDDINGS_CACHE_MODE": "cache-only"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("MISSING event-ai/NTY_MCP_OAUTH_CLIENT_SECRET", result.stdout)
        self.assertNotIn("MISSING event-ai/VOYAGE_API_KEY", result.stdout)

    def test_unknown_cache_mode_is_rejected(self):
        result = self.check({"EVENT_MAP_AI_MODE": "deterministic", "EVENT_MAP_EMBEDDINGS_CACHE_MODE": "cache"})
        self.assertEqual(result.returncode, 2)
        self.assertIn("off albo cache-only", result.stderr)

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
        self.no_ai_overlay = str(REPO / "compose.no-ai.yaml")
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

    def test_off_mode_adds_base_and_no_ai_overlay_last(self):
        result, lines = self.args("up", "-d", extra_env={"EVENT_MAP_AI_MODE": "off"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(lines, ["compose", "-f", self.base, "-f", self.no_ai_overlay, "up", "-d"])

    def test_off_mode_from_env_file_places_overlay_after_explicit_files(self):
        self.env_file.write_text("EVENT_MAP_AI_MODE=off\n")
        result, lines = self.args("-p", "isolated", "-f", self.base, "ps")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(lines, ["compose", "-p", "isolated", "-f", self.base, "-f", self.no_ai_overlay, "ps"])

    def test_off_mode_with_oci_overlay_is_rejected(self):
        oci = str(REPO / "compose.oci.yaml")
        result, lines = self.args("-f", self.base, "-f", oci, "config", extra_env={"EVENT_MAP_AI_MODE": "off"})
        self.assertEqual(result.returncode, 2)
        self.assertEqual(lines, [])
        self.assertIn("EVENT_MAP_AI_MODE=off", result.stderr)

    def test_off_mode_does_not_require_script_file(self):
        result, lines = self.args("config", extra_env={"EVENT_MAP_AI_MODE": "off", "LLM_SCRIPT_FILE": ""})
        self.assertEqual(result.returncode, 0, result.stderr)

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

    @staticmethod
    def next_to_you_block(rendered):
        start = rendered.index("\n  next-to-you:\n")
        return rendered[start:rendered.index("\n  next-to-you-ui:\n", start)]

    def test_evi_ui_actions_and_legal_drafts_gate_are_on_together_by_default(self):
        rendered = self.render()
        self.assertIn('NTY_AI_UI_ACTIONS_ENABLED: "true"', self.next_to_you_block(rendered))
        self.assertIn('EVI_LEGAL_DRAFTS_VISIBLE: "true"', self.event_ai_block(rendered))

    def test_one_legal_drafts_switch_drives_the_gate_of_evi_and_the_ui(self):
        rendered = self.render({"LEGAL_DRAFTS_VISIBLE": "false"})
        self.assertIn('EVI_LEGAL_DRAFTS_VISIBLE: "false"', self.event_ai_block(rendered))
        ui = rendered[rendered.index("\n  next-to-you-ui:\n"):]
        self.assertIn('LEGAL_DRAFTS_VISIBLE: "false"', ui)

    def test_evi_ui_actions_can_be_switched_off_for_rollback(self):
        rendered = self.render({"NTY_AI_UI_ACTIONS_ENABLED": "false"})
        self.assertIn('NTY_AI_UI_ACTIONS_ENABLED: "false"', self.next_to_you_block(rendered))

    def test_image_generation_is_off_and_provider_untouched_by_default(self):
        rendered = self.render()
        nty = self.next_to_you_block(rendered)
        self.assertIn('NTY_EVENT_IMAGE_GENERATION_ENABLED: "false"', nty)
        self.assertIn("NTY_EVENT_IMAGE_GENERATION_BASE_URL: http://event-ai:8000", nty)
        self.assertIn("NTY_EVENT_IMAGE_GENERATION_OAUTH_TOKEN_URL: http://oauth-local:9400/oauth/token", nty)
        self.assertIn("NTY_EVENT_IMAGE_GENERATION_OAUTH_AUDIENCE: https://event-map-ai/api", nty)
        self.assertIn("NTY_EVENT_IMAGE_GENERATION_OAUTH_SCOPE: event-image.generate", nty)
        block = self.event_ai_block(rendered)
        self.assertIn("EVENT_AI_AUTH_EVENT_IMAGE_SCOPE: event-image.generate", block)
        self.assertNotIn("IMAGE_PROVIDER", block)
        # Poświadczenia klienta idą wyłącznie plikami z katalogu sekretów, nigdy zmienną Compose.
        self.assertNotIn("NTY_EVENT_IMAGE_GENERATION_OAUTH_CLIENT", rendered)

    def test_image_generation_flag_ignores_process_environment_without_switch(self):
        nty = self.next_to_you_block(self.render({"NTY_EVENT_IMAGE_GENERATION_ENABLED": "true", "IMAGE_PROVIDER": "openai"}))
        self.assertIn('NTY_EVENT_IMAGE_GENERATION_ENABLED: "false"', nty)

    def test_deterministic_mode_enables_image_generation_with_scripted_provider(self):
        rendered = self.render({"EVENT_MAP_AI_MODE": "deterministic"})
        self.assertIn('NTY_EVENT_IMAGE_GENERATION_ENABLED: "true"', self.next_to_you_block(rendered))
        block = self.event_ai_block(rendered)
        self.assertIn("IMAGE_PROVIDER: scripted", block)
        self.assertIn("EVENT_AI_ENVIRONMENT: local", block)
        self.assertIn("EVENT_AI_AUTH_EVENT_IMAGE_SCOPE: event-image.generate", block)
        self.assertNotIn("IMAGE_API_KEY", rendered)

    def test_deterministic_mode_mounts_scripted_image_fixture_read_only(self):
        block = self.event_ai_block(self.render({"EVENT_MAP_AI_MODE": "deterministic"}))
        self.assertIn("IMAGE_SCRIPTED_FIXTURE_PATH: /run/image-fixtures/botanical-garden.jpg", block)
        mount = self.mount_block(block, "/run/image-fixtures/botanical-garden.jpg")
        self.assertIn("read_only: true", mount)
        self.assertIn(f"source: {REPO / 'fixtures/images/botanical-garden.jpg'}", mount)
        self.assertTrue((REPO / "fixtures/images/botanical-garden.jpg").is_file())

    def test_default_render_has_no_image_fixture_mount(self):
        block = self.event_ai_block(self.render())
        self.assertNotIn("image-fixtures", block)
        self.assertNotIn("IMAGE_SCRIPTED_FIXTURE_PATH", block)

    def test_chat_summary_client_is_configured_without_enable_flag(self):
        rendered = self.render()
        nty = self.next_to_you_block(rendered)
        self.assertNotIn("NTY_AI_CHAT_HISTORY_SUMMARY_ENABLED", rendered)
        self.assertIn("NTY_AI_CHAT_HISTORY_SUMMARY_BASE_URL: http://event-ai:8000", nty)
        self.assertIn("NTY_AI_CHAT_HISTORY_SUMMARY_OAUTH_TOKEN_URL: http://oauth-local:9400/oauth/token", nty)
        self.assertIn("NTY_AI_CHAT_HISTORY_SUMMARY_OAUTH_AUDIENCE: https://event-map-ai/api", nty)
        self.assertIn("NTY_AI_CHAT_HISTORY_SUMMARY_OAUTH_SCOPE: ai-chat.summarize", nty)
        self.assertIn('NTY_AI_CHAT_HISTORY_SUMMARY_THRESHOLD_MESSAGES: "100"', nty)
        self.assertIn('NTY_AI_CHAT_HISTORY_SUMMARY_BATCH_MESSAGES: "50"', nty)
        self.assertIn("EVENT_AI_AUTH_AI_CHAT_SUMMARY_SCOPE: ai-chat.summarize", self.event_ai_block(rendered))
        # Poświadczenia klienta idą wyłącznie plikami z katalogu sekretów, nigdy zmienną Compose.
        self.assertNotIn("NTY_AI_CHAT_HISTORY_SUMMARY_OAUTH_CLIENT", rendered)

    def test_chat_summary_thresholds_follow_process_environment(self):
        nty = self.next_to_you_block(self.render({
            "NTY_AI_CHAT_HISTORY_SUMMARY_THRESHOLD_MESSAGES": "6",
            "NTY_AI_CHAT_HISTORY_SUMMARY_BATCH_MESSAGES": "4",
        }))
        self.assertIn('NTY_AI_CHAT_HISTORY_SUMMARY_THRESHOLD_MESSAGES: "6"', nty)
        self.assertIn('NTY_AI_CHAT_HISTORY_SUMMARY_BATCH_MESSAGES: "4"', nty)

    def test_off_mode_keeps_image_generation_disabled(self):
        nty = self.next_to_you_block(self.render({"EVENT_MAP_AI_MODE": "off"}))
        self.assertIn('NTY_EVENT_IMAGE_GENERATION_ENABLED: "false"', nty)

    def test_off_mode_renders_stack_without_event_ai_and_qdrant(self):
        services = self.run_tool([str(REPO / "bin/compose"), "config", "--services"], {"EVENT_MAP_AI_MODE": "off"})
        self.assertEqual(services.returncode, 0, services.stderr)
        names = services.stdout.split()
        for expected in ("postgres", "redis", "mailhog", "oauth-local", "next-to-you", "reference-seed", "next-to-you-ui"):
            self.assertIn(expected, names)
        for absent in ("event-ai", "qdrant"):
            self.assertNotIn(absent, names)

    def test_off_mode_disables_ai_search_and_makes_event_ai_dependency_optional(self):
        rendered = self.render({"EVENT_MAP_AI_MODE": "off"})
        start = rendered.index("\n  next-to-you:\n")
        block = rendered[start:rendered.index("\n  next-to-you-ui:\n", start)]
        self.assertIn('AI_SEARCH_ENABLED: "false"', block)
        depends = block[block.index("    depends_on:"):]
        event_ai = depends[depends.index("      event-ai:"):]
        self.assertIn("required: false", event_ai.split("      mailhog:")[0])

    @staticmethod
    def mount_block(block, target):
        start = block.rindex("- type: bind", 0, block.index(f"target: {target}"))
        return block[start:block.index("\n      - ", block.index(f"target: {target}"))] \
            if "\n      - " in block[block.index(f"target: {target}"):] else block[start:]

    def test_cache_directory_is_mounted_read_only_in_every_mode(self):
        for extra in (None, {"EVENT_MAP_AI_MODE": "deterministic"}):
            with self.subTest(extra=extra):
                block = self.event_ai_block(self.render(extra))
                self.assertIn("EMBEDDINGS_CACHE_DIR: /run/embeddings-cache", block)
                mount = self.mount_block(block, "/run/embeddings-cache")
                self.assertIn("read_only: true", mount)
                self.assertIn(f"source: {REPO / 'fixtures/embeddings-cache'}", mount)

    def test_cache_mode_is_off_by_default_and_cache_only_only_on_explicit_flag(self):
        self.assertNotIn("EMBEDDINGS_CACHE_MODE", self.event_ai_block(self.render()))
        self.assertNotIn("EMBEDDINGS_CACHE_MODE", self.event_ai_block(self.render({"EVENT_MAP_EMBEDDINGS_CACHE_MODE": "cache-only"})))
        deterministic = {"EVENT_MAP_AI_MODE": "deterministic"}
        self.assertIn('EMBEDDINGS_CACHE_MODE: "off"', self.event_ai_block(self.render(deterministic)))
        self.assertIn('EMBEDDINGS_CACHE_MODE: "off"', self.event_ai_block(
            self.render(dict(deterministic, EVENT_MAP_EMBEDDINGS_CACHE_MODE=""))))
        block = self.event_ai_block(self.render(dict(deterministic, EVENT_MAP_EMBEDDINGS_CACHE_MODE="cache-only")))
        self.assertIn("EMBEDDINGS_CACHE_MODE: cache-only", block)
        self.assertIn("LLM_PROVIDER: scripted", block)

    def test_default_render_keeps_event_ai_and_qdrant(self):
        services = self.run_tool([str(REPO / "bin/compose"), "config", "--services"])
        self.assertEqual(services.returncode, 0, services.stderr)
        self.assertIn("event-ai", services.stdout.split())
        self.assertIn("qdrant", services.stdout.split())

    def test_switch_requires_script_file_name(self):
        env = {k: v for k, v in self.env.items() if k != "LLM_SCRIPT_FILE"}
        result = subprocess.run([str(REPO / "bin/compose"), "config"], env={**env, "EVENT_MAP_AI_MODE": "deterministic"},
                                capture_output=True, text=True, cwd=REPO)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("LLM_SCRIPT_FILE", result.stderr)


class LocalUpPreflightTest(IsolatedEnv):
    """`bin/local-up` zatrzymuje błędną konfigurację AI przed jakąkolwiek komendą silnika kontenerów."""

    def setUp(self):
        super().setUp()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.marker = self.root / "engine-called"
        stub = self.bin / "docker"
        stub.write_text(f'#!/bin/sh\necho "$@" >> "{self.marker}"\n')
        stub.chmod(0o700)
        self.env["PATH"] = f"{self.bin}:{self.env['PATH']}"
        self.scripts = self.root / "scripts"
        self.scripts.mkdir()
        self.up = str(REPO / "bin/local-up")

    def run_up(self, extra_env):
        return self.run_tool([self.up], extra_env)

    def assert_blocked(self, result, *fragments):
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("BLOCKED", result.stderr)
        self.assertIn("Stack nie został uruchomiony", result.stderr)
        for fragment in fragments:
            self.assertIn(fragment, result.stderr)
        self.assertFalse(self.marker.exists(), "silnik kontenerów nie może zostać wywołany")

    def test_deterministic_without_script_file_is_blocked_with_both_remedies(self):
        result = self.run_up({"EVENT_MAP_AI_MODE": "deterministic", "LLM_SCRIPTS_DIR": str(self.scripts)})
        self.assert_blocked(result, "LLM_SCRIPT_FILE", "EVENT_MAP_AI_MODE=off", str(self.scripts))

    def test_deterministic_with_missing_script_file_is_blocked(self):
        result = self.run_up({"EVENT_MAP_AI_MODE": "deterministic", "LLM_SCRIPTS_DIR": str(self.scripts),
                              "LLM_SCRIPT_FILE": "missing.json"})
        self.assert_blocked(result, "brak pliku skryptu missing.json", "EVENT_MAP_AI_MODE=off")

    def test_deterministic_with_path_in_script_file_is_blocked(self):
        for value in ("../outside.json", "dir/script.json", ".hidden.json"):
            with self.subTest(value=value):
                result = self.run_up({"EVENT_MAP_AI_MODE": "deterministic", "LLM_SCRIPTS_DIR": str(self.scripts),
                                      "LLM_SCRIPT_FILE": value})
                self.assert_blocked(result, "nazwą pliku bez ścieżki")

    def test_empty_process_variable_wins_over_env_file_like_compose(self):
        (self.scripts / "from-env.json").write_text("{}")
        self.env_file.write_text("EVENT_MAP_AI_MODE=deterministic\nLLM_SCRIPT_FILE=from-env.json\n")
        result = self.run_up({"LLM_SCRIPTS_DIR": str(self.scripts), "LLM_SCRIPT_FILE": ""})
        self.assert_blocked(result, "wymaga LLM_SCRIPT_FILE")

    def test_script_file_from_stack_env_file_is_checked_too(self):
        self.env_file.write_text("EVENT_MAP_AI_MODE=deterministic\nLLM_SCRIPT_FILE=from-env.json\n")
        result = self.run_up({"LLM_SCRIPTS_DIR": str(self.scripts)})
        self.assert_blocked(result, "brak pliku skryptu from-env.json")

    def test_unknown_mode_is_blocked_before_engine(self):
        result = self.run_up({"EVENT_MAP_AI_MODE": "scripted"})
        self.assert_blocked(result, "deterministic, off albo puste")

    def test_existing_script_passes_preflight(self):
        (self.scripts / "ok.json").write_text("{}")
        result = self.run_up({"EVENT_MAP_AI_MODE": "deterministic", "LLM_SCRIPTS_DIR": str(self.scripts),
                              "LLM_SCRIPT_FILE": "ok.json", "CONFIG_SOURCE": "local"})
        # Dalszy przebieg zatrzymuje brak sekretów w prywatnym katalogu testu, nie preflight.
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotIn("brak pliku skryptu", result.stderr)
        self.assertIn("brak wymaganych sekretów", result.stderr)

    def test_off_mode_needs_no_script_and_reaches_secrets_check_with_both_remedies_named(self):
        result = self.run_up({"EVENT_MAP_AI_MODE": "off", "CONFIG_SOURCE": "local"})
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotIn("LLM_SCRIPT_FILE", result.stderr)
        self.assertIn("EVENT_MAP_AI_MODE=off", result.stderr)
        self.assertIn("EVENT_MAP_AI_MODE=deterministic", result.stderr)


if __name__ == "__main__":
    unittest.main()
