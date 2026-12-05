"""Wspólny cache modelu embeddingów: render Compose, wrapper z atrapą docker i cele make (bez kontenerów)."""
from pathlib import Path
import unittest

from test_ai_mode import IsolatedEnv, REPO

DEFAULT_VOLUME = "event-map-model-cache"

STUB = """#!/bin/sh
echo "$*" >> "$STUB_LOG"
if [ "$1" = volume ] && [ "$2" = inspect ]; then
  [ -f "$STUB_STATE" ] || exit 1
fi
if [ "$1" = volume ] && [ "$2" = create ]; then
  [ -n "$STUB_CREATE_FAILS" ] && exit 1
  touch "$STUB_STATE"
fi
exit 0
"""


class ModelCacheRenderTest(IsolatedEnv):
    def setUp(self):
        super().setUp()
        for service in ("event-ai", "next-to-you"):
            (self.secrets / service).mkdir(parents=True)
        self.env["LLM_SCRIPT_FILE"] = "synthetic-script.json"

    def render(self, *prefix, extra_env=None):
        # Pusty plik zmiennych: Compose nie czyta wtedy lokalnego .env repo (wynik niezależny od stanowiska).
        self.env_file.write_text("")
        result = self.run_tool([str(REPO / "bin/compose"), "--env-file", str(self.env_file), *prefix, "config"], extra_env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    @staticmethod
    def volume_block(rendered, name):
        start = rendered.index(f"\n  {name}:\n", rendered.index("\nvolumes:\n"))
        # blok kończy się przed następnym kluczem na tym samym poziomie wcięcia
        lines = []
        for line in rendered[start:].splitlines()[2:]:
            if line.startswith("    "):
                lines.append(line.strip())
            else:
                break
        return lines

    def test_cache_volume_is_external_with_fixed_name(self):
        block = self.volume_block(self.render(), "event-ai-model-cache")
        self.assertIn("external: true", block)
        self.assertIn(f"name: {DEFAULT_VOLUME}", block)

    def test_cache_volume_name_does_not_depend_on_project(self):
        first = self.volume_block(self.render("-p", "event-map-a"), "event-ai-model-cache")
        second = self.volume_block(self.render("-p", "event-map-b"), "event-ai-model-cache")
        self.assertEqual(first, second)
        self.assertIn(f"name: {DEFAULT_VOLUME}", first)

    def test_other_volumes_stay_per_project(self):
        rendered = self.render("-p", "event-map-a")
        for name in ("postgres-data", "qdrant-data"):
            block = self.volume_block(rendered, name)
            self.assertIn(f"name: event-map-a_{name}", block)
            self.assertNotIn("external: true", block)

    def test_volume_name_is_configurable(self):
        block = self.volume_block(
            self.render(extra_env={"EVENT_AI_MODEL_CACHE_VOLUME": "own-cache"}), "event-ai-model-cache")
        self.assertIn("name: own-cache", block)

    def test_deterministic_mode_keeps_the_shared_volume(self):
        block = self.volume_block(self.render(extra_env={"EVENT_MAP_AI_MODE": "deterministic"}), "event-ai-model-cache")
        self.assertIn(f"name: {DEFAULT_VOLUME}", block)

    def test_off_mode_does_not_use_the_cache(self):
        # event-ai jest wtedy poza profilem, więc Compose nie renderuje wolumenu, którego nic nie montuje.
        self.assertNotIn("event-ai-model-cache", self.render(extra_env={"EVENT_MAP_AI_MODE": "off"}))


class StubDockerEnv(IsolatedEnv):
    """Atrapa docker zapisuje wywołania; wolumen „istnieje” po pierwszym volume create."""

    def setUp(self):
        super().setUp()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        stub = self.bin / "docker"
        stub.write_text(STUB)
        stub.chmod(0o700)
        self.log = self.root / "docker.log"
        self.env.update(
            PATH=f"{self.bin}:{self.env['PATH']}",
            STUB_LOG=str(self.log),
            STUB_STATE=str(self.root / "volume-exists"),
        )
        self.compose = str(REPO / "bin/compose")

    def calls(self):
        # Bramka zasobów stack_lock też pyta silnik (ps, info); tu liczą się tylko wolumeny i sam Compose.
        lines = self.log.read_text().splitlines() if self.log.exists() else []
        return [line for line in lines if line.startswith(("volume ", "compose"))]

    def volume_calls(self):
        return [line for line in self.calls() if line.startswith("volume ")]


class ModelCacheWrapperTest(StubDockerEnv):
    def test_up_creates_missing_volume_before_compose(self):
        result = self.run_tool([self.compose, "up", "-d"])
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertEqual(calls[:2], [f"volume inspect {DEFAULT_VOLUME}", f"volume create {DEFAULT_VOLUME}"])
        self.assertEqual(calls[-1], "compose up -d")

    def test_existing_volume_is_not_created_again(self):
        self.run_tool([self.compose, "up", "-d"])
        self.log.unlink()
        self.run_tool([self.compose, "up", "-d"])
        self.assertEqual(self.volume_calls(), [f"volume inspect {DEFAULT_VOLUME}"])

    def test_global_flags_before_subcommand_are_skipped(self):
        self.run_tool([self.compose, "-p", "event-map-x", "--profile", "test", "-f", "a.yaml", "run", "--rm", "playwright"])
        self.assertIn(f"volume create {DEFAULT_VOLUME}", self.calls())

    def test_start_create_and_restart_ensure_the_volume(self):
        for subcommand in ("start", "create", "restart", "watch", "scale"):
            self.log.unlink(missing_ok=True)
            (self.root / "volume-exists").unlink(missing_ok=True)
            self.run_tool([self.compose, subcommand, "event-ai"])
            self.assertIn(f"volume create {DEFAULT_VOLUME}", self.calls(), subcommand)

    def test_read_only_and_down_commands_do_not_touch_volumes(self):
        for subcommand in ("config", "ps", "logs", "down", "build", "version"):
            self.run_tool([self.compose, subcommand])
        self.assertEqual(self.volume_calls(), [])

    def test_no_arguments_do_not_touch_volumes(self):
        self.run_tool([self.compose])
        self.assertEqual(self.volume_calls(), [])

    def test_name_from_process_variable(self):
        self.run_tool([self.compose, "up"], {"EVENT_AI_MODEL_CACHE_VOLUME": "own-cache"})
        self.assertIn("volume create own-cache", self.calls())
        self.assertNotIn(f"volume create {DEFAULT_VOLUME}", self.calls())

    def test_name_from_stack_env_file(self):
        self.env_file.write_text("EVENT_AI_MODEL_CACHE_VOLUME=\"env-cache\"\n")
        self.run_tool([self.compose, "up"])
        self.assertIn("volume create env-cache", self.calls())

    def test_env_file_value_with_comment_and_spaces_is_trimmed_like_compose(self):
        self.env_file.write_text("  EVENT_AI_MODEL_CACHE_VOLUME = env-cache  # proba\n")
        self.run_tool([self.compose, "up"])
        self.assertIn("volume create env-cache", self.calls())

    def test_off_mode_still_prepares_the_volume(self):
        self.run_tool([self.compose, "up"], {"EVENT_MAP_AI_MODE": "off"})
        self.assertIn(f"volume create {DEFAULT_VOLUME}", self.calls())

    def test_create_failure_blocks_before_compose(self):
        result = self.run_tool([self.compose, "up"], {"STUB_CREATE_FAILS": "1"})
        self.assertEqual(result.returncode, 2)
        self.assertIn("BLOCKED", result.stderr)
        self.assertFalse([line for line in self.calls() if line.startswith("compose")])

    def test_race_lost_to_other_project_is_not_an_error(self):
        # create zawodzi, bo drugi projekt zdążył go utworzyć: ponowny inspect przechodzi
        stub = self.bin / "docker"
        stub.write_text(STUB.replace(
            '  [ -n "$STUB_CREATE_FAILS" ] && exit 1\n  touch "$STUB_STATE"\n',
            '  touch "$STUB_STATE"\n  exit 1\n'))
        result = self.run_tool([self.compose, "up"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls()[-1], "compose up")


class ModelCacheMakeTargetsTest(StubDockerEnv):
    def make(self, *arguments, extra_env=None):
        return self.run_tool(["make", "--no-print-directory", *arguments], extra_env)

    def test_remove_refuses_without_confirmation(self):
        result = self.make("model-cache-remove")
        self.assertEqual(result.returncode, 2)
        self.assertIn("CONFIRM=yes", result.stdout + result.stderr)
        self.assertEqual(self.calls(), [])

    def test_remove_with_confirmation_removes_only_the_shared_volume(self):
        result = self.make("model-cache-remove", "CONFIRM=yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(), [f"volume rm {DEFAULT_VOLUME}"])

    def test_remove_uses_configured_name(self):
        self.make("model-cache-remove", "CONFIRM=yes", extra_env={"EVENT_AI_MODEL_CACHE_VOLUME": "own-cache"})
        self.assertEqual(self.calls(), ["volume rm own-cache"])

    def test_make_and_wrapper_share_the_name_from_the_env_file(self):
        self.env_file.write_text("EVENT_AI_MODEL_CACHE_VOLUME=env-cache # proba\n")
        self.make("model-cache-remove", "CONFIRM=yes")
        self.assertEqual(self.calls(), ["volume rm env-cache"])

    def test_status_reports_missing_and_existing_volume(self):
        missing = self.make("model-cache-status")
        self.assertEqual(missing.returncode, 0, missing.stderr)
        self.assertIn("nie istnieje", missing.stdout)
        (self.root / "volume-exists").touch()
        self.log.unlink(missing_ok=True)
        self.make("model-cache-status")
        self.assertEqual(self.calls(), [f"volume inspect {DEFAULT_VOLUME} --format Wolumen {{{{.Name}}}}: {{{{.Mountpoint}}}}"])

    def test_down_and_reset_never_remove_the_shared_volume(self):
        self.assertEqual(self.make("down").returncode, 0)
        self.assertEqual(self.make("reset", "CONFIRM=yes", extra_env={"COMPOSE_PROJECT_NAME": "event-map-a"}).returncode, 0)
        calls = self.calls()
        self.assertIn("compose down --remove-orphans", calls)
        self.assertIn("compose down --volumes --remove-orphans", calls)
        self.assertEqual(self.volume_calls(), [])
