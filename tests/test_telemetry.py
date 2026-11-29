"""Static contract of the local Claude Code telemetry collector; no runtime or real sessions."""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = (ROOT / 'compose.telemetry.yaml').read_text()
CONFIG = (ROOT / 'config/otel-collector/claude-telemetry.yaml').read_text()
MAKEFILE = (ROOT / 'Makefile').read_text()


class TelemetryContractTests(unittest.TestCase):
    def test_image_is_pinned_by_digest(self):
        self.assertRegex(COMPOSE, r'image: otel/opentelemetry-collector-contrib:[0-9.]+@sha256:[0-9a-f]{64}')

    def test_port_is_bound_to_loopback_only(self):
        ports = re.findall(r'^\s+- "([^"]+)"$', COMPOSE, flags=re.MULTILINE)
        self.assertEqual(ports, ['127.0.0.1:${CLAUDE_OTEL_HTTP_PORT:-4318}:4318'])

    def test_data_directory_is_outside_repository(self):
        self.assertIn('${EVENT_MAP_TELEMETRY_DIR:-${HOME}/.local/share/event-map/telemetry}:/data', COMPOSE)
        self.assertIn('claude-telemetry.yaml:/etc/otelcol/claude-telemetry.yaml:ro', COMPOSE)

    def test_make_targets_use_separate_project(self):
        self.assertIn('compose -p event-map-telemetry -f compose.telemetry.yaml', MAKEFILE)
        self.assertIn('chmod 700 "$(EVENT_MAP_TELEMETRY_DIR)"', MAKEFILE)

    def test_only_usage_signals_pass(self):
        self.assertIn('name != "claude_code.token.usage" and name != "claude_code.cost.usage"', CONFIG)
        self.assertIn('attributes["event.name"] != "api_request"', CONFIG)
        self.assertNotIn('traces:', CONFIG)

    def test_attributes_are_allowlisted_and_body_cleared(self):
        allowlists = re.findall(r'keep_keys\(attributes, \[(.*?)\]\)', CONFIG)
        self.assertEqual(len(allowlists), 4)
        keys = {k.strip().strip('"') for line in allowlists for k in line.split(',')}
        for forbidden in ('user.email', 'user.account_uuid', 'user.id', 'organization.id', 'terminal.type', 'prompt', 'tool_name'):
            self.assertNotIn(forbidden, keys)
        self.assertIn('set(body, "")', CONFIG)
        for pipeline in ('metrics', 'logs'):
            block = re.search(rf'{pipeline}:\n\s+receivers: \[otlp\]\n\s+processors: \[(.*?)\]', CONFIG)
            self.assertEqual(block.group(1), 'filter/usage-only, transform/allowlist, batch')

    def test_no_remote_exporter(self):
        exporters = re.search(r'^exporters:\n((?:  .*\n)+)', CONFIG, flags=re.MULTILINE).group(1)
        self.assertEqual(re.findall(r'^  (\S+):', exporters, flags=re.MULTILINE), ['file/usage'])


if __name__ == '__main__':
    unittest.main()
