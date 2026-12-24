"""Konfiguracja nginx stacku UI: rewalidacja tłumaczeń, nagłówki bezpieczeństwa, kompresja i strumienie bez buforowania."""
from pathlib import Path
import re
import unittest

NGINX_CONF = Path(__file__).resolve().parents[1] / 'config/next-to-you-ui/nginx.conf'


class UiNginxCacheRules(unittest.TestCase):
    def test_translation_files_are_revalidated(self):
        conf = NGINX_CONF.read_text(encoding='utf-8')
        block = re.search(r'location \^~ /assets/i18n/ \{(?P<body>[^}]*)\}', conf)
        self.assertIsNotNone(block, 'missing location ^~ /assets/i18n/ rule')
        self.assertIn('add_header Cache-Control "no-cache";', block.group('body'))
        self.assertIn('try_files $uri =404;', block.group('body'))


def location_blocks(conf: str) -> dict[str, str]:
    """Zwraca ciała bloków `location` pierwszego poziomu (bez zagnieżdżeń) pod ich nagłówkiem."""
    blocks = {}
    for match in re.finditer(r'location\s+([^{]+?)\s*\{(?P<body>[^{}]*)\}', conf):
        blocks[match.group(1).strip()] = match.group('body')
    return blocks


SECURITY_HEADERS = (
    'X-Content-Type-Options "nosniff" always;',
    'Referrer-Policy "strict-origin-when-cross-origin" always;',
    'X-Frame-Options "SAMEORIGIN" always;',
    "Content-Security-Policy \"frame-ancestors 'self'; base-uri 'self'; object-src 'none'\" always;",
)


class UiNginxSecurityHeaders(unittest.TestCase):
    def setUp(self):
        self.conf = NGINX_CONF.read_text(encoding='utf-8')
        self.blocks = location_blocks(self.conf)

    def test_every_static_location_repeats_the_headers_for_all_responses(self):
        static = [name for name in self.blocks if not name.startswith('~ ^/(ui|oauth2')]
        self.assertGreaterEqual(len(static), 4)
        for name in static:
            for header in SECURITY_HEADERS:
                self.assertIn(f'add_header {header}', self.blocks[name], f'{name}: missing {header}')

    def test_permissions_policy_keeps_geolocation_used_by_the_app(self):
        for name, body in self.blocks.items():
            if name.startswith('~ ^/(ui|oauth2'):
                continue
            policy = re.search(r'add_header Permissions-Policy "([^"]+)" always;', body)
            self.assertIsNotNone(policy, f'{name}: missing Permissions-Policy')
            self.assertIn('geolocation=(self)', policy.group(1))
            self.assertIn('camera=()', policy.group(1))
            self.assertIn('microphone=()', policy.group(1))

    def test_csp_is_limited_to_framing_base_and_plugins(self):
        policies = re.findall(r'add_header Content-Security-Policy "([^"]+)" always;', self.conf)
        self.assertTrue(policies)
        for policy in policies:
            directives = {part.strip().split(' ')[0] for part in policy.split(';')}
            self.assertEqual(directives, {'frame-ancestors', 'base-uri', 'object-src'})

    def test_proxied_api_keeps_the_headers_of_the_backend(self):
        api = self.blocks['~ ^/(ui|oauth2|login/oauth2)/']
        self.assertNotIn('add_header', api)


class UiNginxCompression(unittest.TestCase):
    def setUp(self):
        self.conf = NGINX_CONF.read_text(encoding='utf-8')

    def test_text_assets_are_compressed(self):
        self.assertRegex(self.conf, r'(?m)^\s*gzip on;')
        types = re.search(r'gzip_types ([^;]+);', self.conf)
        self.assertIsNotNone(types)
        for mime in ('text/plain', 'text/css', 'text/javascript', 'application/javascript', 'application/json', 'image/svg+xml'):
            self.assertIn(mime, types.group(1).split())
        self.assertRegex(self.conf, r'(?m)^\s*gzip_vary on;')

    def test_ndjson_and_sse_streams_are_not_buffered_or_compressed(self):
        api = location_blocks(self.conf)['~ ^/(ui|oauth2|login/oauth2)/']
        self.assertIn('proxy_buffering off;', api)
        self.assertIn('gzip off;', api)
        for mime in re.search(r'gzip_types ([^;]+);', self.conf).group(1).split():
            self.assertNotIn('ndjson', mime)
            self.assertNotIn('event-stream', mime)


if __name__ == '__main__':
    unittest.main()
