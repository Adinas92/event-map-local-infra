"""Testy seeda danych referencyjnych (miasta, role) i komendy nadania roli ADMIN."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'lib'))
import grant_admin as ga
import synthetic_events as se

SQL = (REPO / 'docker/reference-seed/reference-data.sql').read_text(encoding='utf-8')


class ReferenceSqlTest(unittest.TestCase):
    def test_cities_come_from_synthetic_dataset_only(self):
        self.assertIn(r"\set dataset `cat /reference/synthetic-events.json`", SQL)
        self.assertIn("(:'dataset')::jsonb -> 'cities'", SQL)
        dataset = se.load_dataset()
        self.assertIn('warsaw', dataset['cities'])
        for slug, city in dataset['cities'].items():
            # Ten sam warunek co kontrola REFERENCE_SEED_DATASET_INVALID w SQL.
            self.assertRegex(slug, r'^[a-z]+$')
            self.assertTrue(city['pl'] and city['en'])
        for slug in dataset['cities']:
            self.assertNotIn(f"'{slug}'", SQL, 'lista miast nie może być powielona w SQL')

    def test_roles_use_backend_sequence_and_no_accounts_are_created(self):
        self.assertIn("nextval('role_id_sequence')", SQL)
        self.assertNotRegex(SQL, r'max\(id\)\s*\+\s*1')
        self.assertNotRegex(SQL, r'(?i)insert\s+into\s+(users|user_role)\b')
        self.assertIn("('ROLE_USER'), ('ROLE_ADMIN')", SQL)

    def test_seed_only_inserts_missing_rows_in_one_transaction(self):
        self.assertNotRegex(SQL, r'(?i)\b(update|delete|truncate|drop\s+table)\b')
        self.assertEqual(SQL.count('BEGIN;'), 1)
        self.assertEqual(SQL.count('COMMIT;'), 1)
        self.assertIn('REFERENCE_SEED_SCHEMA_MISSING', SQL)
        self.assertEqual(len(re.findall(r'(?i)insert\s+into', SQL)), 3)
        self.assertEqual(len(re.findall(r'WHERE NOT EXISTS', SQL)), 3)


@unittest.skipUnless(shutil.which('docker'), 'wymaga Docker CLI tylko do `docker compose config` (bez kontenerów)')
class ComposeReferenceSeedTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as secrets:
            for service in ('event-ai', 'next-to-you', 'playwright'):
                os.mkdir(os.path.join(secrets, service))
            env = {k: v for k, v in os.environ.items() if not k.startswith(('COMPOSE_', 'EVENT_MAP_'))}
            env.update(EVENT_MAP_SECRETS_DIR=secrets, COMPOSE_DISABLE_ENV_FILE='1')
            result = subprocess.run(['docker', 'compose', '-f', str(REPO / 'compose.yaml'), 'config', '--format', 'json'],
                                    env=env, cwd=REPO, capture_output=True, text=True, check=False)
        if result.returncode:
            raise AssertionError(result.stderr)
        cls.services = json.loads(result.stdout)['services']

    def test_seed_runs_once_after_backend_schema_without_ai_services(self):
        seed = self.services['reference-seed']
        self.assertEqual(seed['image'], self.services['postgres']['image'])
        self.assertEqual(seed['pull_policy'], 'never')
        self.assertEqual(seed['restart'], 'no')
        self.assertEqual(seed['depends_on'], {'next-to-you': {'condition': 'service_healthy', 'required': True}})
        self.assertNotIn('ports', seed)
        self.assertTrue(all(volume['read_only'] for volume in seed['volumes']))
        self.assertEqual({volume['target'] for volume in seed['volumes']},
                         {'/reference/reference-data.sql', '/reference/synthetic-events.json'})

    def test_ui_waits_for_successful_seed_so_up_wait_accepts_it(self):
        dependency = self.services['next-to-you-ui']['depends_on']['reference-seed']
        self.assertEqual(dependency['condition'], 'service_completed_successfully')


class GrantAdminTest(unittest.TestCase):
    def args(self, **overrides):
        return Namespace(**{'engine': 'docker', 'project': 'event-map-em246', 'email': 'admin-smoke@example.com',
                            **overrides})

    def test_rejects_foreign_project_and_malformed_email(self):
        for overrides, reason in (({'project': 'prod'}, 'PROJECT_INVALID'),
                                  ({'project': 'event-map-x;rm'}, 'PROJECT_INVALID'),
                                  ({'email': "x'@example.com"}, 'EMAIL_INVALID'),
                                  ({'email': 'no-at-sign'}, 'EMAIL_INVALID')):
            with self.subTest(overrides=overrides), self.assertRaises(ga.GrantError) as caught:
                ga.validate(self.args(**overrides))
            self.assertEqual(str(caught.exception), reason)

    def run_grant(self, returncode=0, stdout='1\n', stderr=''):
        calls = []

        def fake_run(command, **kwargs):
            calls.append((command, kwargs))
            return subprocess.CompletedProcess(command, returncode, stdout, stderr)

        with mock.patch.object(ga.seed, 'container', return_value='a' * 12):
            result = ga.grant(self.args(), run=fake_run)
        return result, calls

    def test_email_is_a_psql_variable_not_sql_text(self):
        result, calls = self.run_grant()
        self.assertEqual(result['status'], 'GRANTED')
        command, kwargs = calls[0]
        self.assertIn('email=admin-smoke@example.com', command)
        self.assertIn('--single-transaction', command)
        self.assertNotIn('admin-smoke', kwargs['input'])
        self.assertIn("nextval('role_id_sequence')", kwargs['input'])
        self.assertIn('ON CONFLICT DO NOTHING', kwargs['input'])

    def test_known_database_errors_map_to_safe_codes(self):
        for stderr, reason in (('ERROR:  GRANT_ADMIN_USER_NOT_FOUND\nCONTEXT: x', 'USER_NOT_FOUND'),
                               ('ERROR:  GRANT_ADMIN_USER_AMBIGUOUS', 'USER_AMBIGUOUS'),
                               ('psql: error: secret detail', 'GRANT_FAILED')):
            with self.subTest(reason=reason), self.assertRaises(ga.GrantError) as caught:
                self.run_grant(returncode=3, stdout='', stderr=stderr)
            self.assertEqual(str(caught.exception), reason)

    def test_missing_role_after_commit_is_not_reported_as_granted(self):
        with self.assertRaises(ga.GrantError) as caught:
            self.run_grant(stdout='0\n')
        self.assertEqual(str(caught.exception), 'GRANT_NOT_VERIFIED')


if __name__ == '__main__':
    unittest.main()
