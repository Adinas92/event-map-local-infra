"""The stack nginx config must keep the revalidation rule for UI translation files."""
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

    def test_translation_rule_precedes_the_immutable_static_rule(self):
        conf = NGINX_CONF.read_text(encoding='utf-8')
        self.assertLess(conf.index('location ^~ /assets/i18n/'), conf.index('max-age=31536000, immutable'))


if __name__ == '__main__':
    unittest.main()
