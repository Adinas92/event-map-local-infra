"""Stack jak DEV: dostęp beta, nakładka Compose i bramka w kontach testowych (bez działającego stacku)."""
import contextlib
import io
import json
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'lib'))
sys.path.insert(0, str(REPO / 'tests'))
import beta_access
import local_accounts as ta
from test_ai_mode import IsolatedEnv
from test_test_accounts import PROJECT, FakeHttp, FakeTarget

FAKE_HASH = '$2y$10$' + 'a' * 53  # pragma: allowlist secret -- synthetic BCrypt-shaped fixture
FLAGS = ('NTY_AI_CALENDAR_ENABLED', 'NTY_AI_UI_ACTIONS_ENABLED', 'NTY_AI_CHAT_HISTORY_ENABLED',
         'NTY_EVI_DAILY_ENABLED', 'NTY_EVENT_DATA_AUTHORIZATION_ENABLED', 'BETA_FEEDBACK_ENABLED',
         'BETA_ACCESS_ENABLED')


class BetaAccessFilesTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / 'accounts'
        self.hashed = []

    def hasher(self, password):
        self.hashed.append(password)
        return FAKE_HASH

    def test_private_files_with_0600_and_stable_hash(self):
        directory = beta_access.ensure(PROJECT, self.root, self.hasher)
        again = beta_access.ensure(PROJECT, self.root, self.hasher)
        self.assertEqual(directory, again)
        self.assertEqual(len(self.hashed), 1, 'hash liczony raz, więc konfiguracja backendu się nie zmienia')
        tree = directory / beta_access.CONFIGTREE
        for path in (directory / ta.BETA_FILE, tree / beta_access.HASH_FILE, tree / beta_access.SECRET_FILE):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        for path in (directory, tree):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)
        data = json.loads((directory / ta.BETA_FILE).read_text())
        self.assertEqual(data['password'], self.hashed[0])
        self.assertEqual((tree / beta_access.HASH_FILE).read_text(), FAKE_HASH)
        self.assertGreaterEqual(len((tree / beta_access.SECRET_FILE).read_bytes()), 32)

    def test_same_key_gives_the_same_password_after_removal(self):
        directory = beta_access.ensure(PROJECT, self.root, self.hasher)
        shutil.rmtree(directory)
        beta_access.ensure(PROJECT, self.root, self.hasher)
        self.assertEqual(self.hashed[0], self.hashed[1])

    def test_output_contains_only_the_path(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict('os.environ', {'EVENT_MAP_TEST_ACCOUNTS_DIR': str(self.root)}), \
                mock.patch.object(beta_access.ensure, '__defaults__', (None, self.hasher)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(beta_access.main(['ensure', '--project', PROJECT]), 0)
        printed = out.getvalue() + err.getvalue()
        secret = (self.root.resolve() / PROJECT / beta_access.CONFIGTREE / beta_access.SECRET_FILE).read_text()
        for value in (self.hashed[0], FAKE_HASH, secret):
            self.assertNotIn(value, printed)
        self.assertEqual(out.getvalue().strip(), str(self.root.resolve() / PROJECT / beta_access.CONFIGTREE))

    def test_open_permissions_are_rejected(self):
        directory = beta_access.ensure(PROJECT, self.root, self.hasher)
        (directory / ta.BETA_FILE).chmod(0o644)
        with self.assertRaisesRegex(ta.AccountsError, 'BETA_FILE_INVALID'):
            beta_access.ensure(PROJECT, self.root, self.hasher)

    def test_invalid_project_is_rejected(self):
        with self.assertRaisesRegex(ta.AccountsError, 'PROJECT_INVALID'):
            beta_access.ensure('../x', self.root, self.hasher)

    @unittest.skipUnless(shutil.which('htpasswd'), 'brak htpasswd')
    def test_htpasswd_hash_has_the_backend_shape(self):
        value = beta_access.default_hasher('synthetic-password')
        self.assertRegex(value, beta_access.BCRYPT_HASH)


class GatedHttp(FakeHttp):
    """Stack z bramką: /ui/v1/** bez ciasteczka beta daje 401."""

    password = None

    def request(self, method, url, body=None, cookie=None):
        headers = Message()
        if url.endswith('/ui/beta/session'):
            return 200, headers, b'{"betaEnabled": true, "granted": false}'
        if url.endswith('/ui/beta/access'):
            if body['password'] != self.password:
                return 401, headers, b''
            headers['Set-Cookie'] = 'nty_beta_access=grant; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=600'
            return 200, headers, b'{}'
        if '/ui/v1/' in url and 'nty_beta_access=grant' not in (cookie or ''):
            return 401, headers, b''
        return super().request(method, url, body=body, cookie=cookie)


class AccountsBehindGateTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = beta_access.ensure(PROJECT, directory.name, lambda password: FAKE_HASH)
        self.target = FakeTarget()
        self.http = GatedHttp(self.target)
        self.http.password = json.loads((self.directory / ta.BETA_FILE).read_text())['password']

    def grant(self, args):
        self.target.users[args.email] = (self.target.users[args.email][0], True)

    def test_accounts_pass_the_gate_and_keep_only_the_cookie(self):
        gate = ta.pass_beta_gate(self.http, self.target.ui, self.directory, PROJECT)
        result = ta.Accounts(self.target, self.directory, http=self.http, sleep=lambda _: None, grant=self.grant,
                             gate_cookies=gate).ensure_all()
        self.assertEqual([a['moderationStatus'] for a in result], [403, 200])
        for role in ('user', 'admin'):
            state = (self.directory / f'{role}.storage-state.json').read_text()
            self.assertIn('nty_beta_access', state)
            self.assertNotIn(self.http.password, state)
        self.assertNotIn(self.http.password, json.dumps(result))
        self.assertNotIn('grant;', json.dumps(result))

    def test_wrong_password_and_missing_file_stop_without_values(self):
        self.http.password = 'another' # pragma: allowlist secret -- synthetic wrong value
        with self.assertRaisesRegex(ta.AccountsError, '^BETA_ACCESS_FAILED$'):
            ta.pass_beta_gate(self.http, self.target.ui, self.directory, PROJECT)
        (self.directory / ta.BETA_FILE).unlink()
        with self.assertRaisesRegex(ta.AccountsError, '^BETA_CREDENTIALS_MISSING$'):
            ta.pass_beta_gate(self.http, self.target.ui, self.directory, PROJECT)

    def test_stack_without_gate_needs_no_file(self):
        class Open:
            def request(self, method, url, body=None, cookie=None):
                return 200, Message(), b'{"betaEnabled": false}'

        self.assertEqual(ta.pass_beta_gate(Open(), 'http://ui', Path('/nonexistent'), PROJECT), [])


class DevLikeWrapperTest(IsolatedEnv):
    """Wrapper z atrapami docker i htpasswd: argumenty, ścieżki i BLOCKED przed Compose."""

    def setUp(self):
        super().setUp()
        self.env = {key: value for key, value in self.env.items()
                    if not key.startswith(('EVENT_MAP_DEV_LIKE', 'NTY_IMAGE_STORAGE', 'E2E_REPO', 'COMPOSE_',
                                           'EVENT_MAP_NOMINATIM', 'EVENT_MAP_BETA'))}
        tools = self.root / 'bin'
        tools.mkdir()
        for name, body in (('docker', 'printf "%s\\n" "$@"\nprintf "BETA=%s\\n" "$EVENT_MAP_BETA_CONFIGTREE" >&2\n'),
                           ('htpasswd', f"printf 'beta:%s\\n' '{FAKE_HASH}'\n")):
            (tools / name).write_text('#!/bin/sh\n' + body)
            (tools / name).chmod(0o700)
        self.stub = self.root / 'e2e/config/nominatim-stub/nginx.conf'
        self.stub.parent.mkdir(parents=True)
        self.stub.write_text('server {}\n')
        (self.secrets / 'next-to-you').mkdir(parents=True)
        (self.secrets / 'next-to-you/oci_config').write_text('synthetic')
        self.env.update(PATH=f"{tools}:{self.env['PATH']}", EVENT_MAP_DEV_LIKE='1',
                        E2E_REPO_PATH=str(self.root / 'e2e'), EVENT_MAP_TEST_ACCOUNTS_DIR=str(self.root / 'accounts'),
                        NTY_IMAGE_STORAGE_OCI_NAMESPACE='synthetic-ns', NTY_IMAGE_STORAGE_OCI_BUCKET='synthetic-bucket',
                        COMPOSE_PROJECT_NAME=PROJECT)
        self.base = str(REPO / 'compose.yaml')
        self.dev = str(REPO / 'compose.dev-like.yaml')
        self.live = str(REPO / 'compose.dev-like-live.yaml')
        self.deterministic = str(REPO / 'compose.deterministic-ai.yaml')

    def compose(self, *arguments, extra_env=None):
        result = self.run_tool([str(REPO / 'bin/compose'), *arguments], extra_env)
        return result, result.stdout.splitlines()

    def test_overlay_is_added_after_base(self):
        result, lines = self.compose('up', '-d')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(lines, ['compose', '-f', self.base, '-f', self.dev, '-f', self.live, 'up', '-d'])
        self.assertIn(f'BETA={(self.root / "accounts").resolve() / PROJECT / "beta-configtree"}', result.stderr)

    def test_ai_overlay_stays_last(self):
        result, lines = self.compose('-p', PROJECT, '-f', self.base, 'up',
                                     extra_env={'EVENT_MAP_AI_MODE': 'deterministic'})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(lines, ['compose', '-p', PROJECT, '-f', self.base, '-f', self.dev,
                                 '-f', self.deterministic, 'up'])

    def test_project_from_argument_selects_the_private_directory(self):
        result, _ = self.compose('-p', 'event-map-other', 'up')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.root / 'accounts/event-map-other/beta-access.json').is_file())

    def test_output_never_contains_password_or_hash(self):
        result, _ = self.compose('up')
        data = json.loads((self.root / 'accounts' / PROJECT / 'beta-access.json').read_text())
        for value in (data['password'], data['passwordHash']):
            self.assertNotIn(value, result.stdout + result.stderr)

    def test_switch_off_keeps_arguments(self):
        for value in ('', '0'):
            result, lines = self.compose('up', extra_env={'EVENT_MAP_DEV_LIKE': value})
            self.assertEqual(lines, ['compose', 'up'], result.stderr)

    def test_switch_from_env_file_and_unknown_value(self):
        del self.env['EVENT_MAP_DEV_LIKE']
        self.env_file.write_text('EVENT_MAP_DEV_LIKE=1\n')
        _, lines = self.compose('up')
        self.assertIn(self.dev, lines)
        result, lines = self.compose('up', extra_env={'EVENT_MAP_DEV_LIKE': 'yes'})
        self.assertEqual((result.returncode, lines), (2, []))

    def test_blocked_without_oci_values_before_compose(self):
        for name in ('NTY_IMAGE_STORAGE_OCI_NAMESPACE', 'NTY_IMAGE_STORAGE_OCI_BUCKET'):
            with self.subTest(name=name):
                result, lines = self.compose('up', extra_env={name: ''})
                self.assertEqual((result.returncode, lines), (2, []))
                self.assertIn('BLOCKED', result.stderr)
                self.assertIn(name, result.stderr)

    def test_oci_values_from_bundle_files_need_no_env(self):
        for name in ('NTY_IMAGE_STORAGE_OCI_NAMESPACE', 'NTY_IMAGE_STORAGE_OCI_BUCKET'):
            del self.env[name]
        result, lines = self.compose('up')
        self.assertEqual((result.returncode, lines), (2, []))
        self.assertIn('make config-sync', result.stderr)
        for name in ('NTY_IMAGE_STORAGE_OCI_NAMESPACE', 'NTY_IMAGE_STORAGE_OCI_BUCKET'):
            (self.secrets / 'next-to-you' / name).write_text('synthetic')
        result, lines = self.compose('up')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('up', lines)

    def test_blank_env_line_that_hides_the_bundle_is_blocked(self):
        for name in ('NTY_IMAGE_STORAGE_OCI_NAMESPACE', 'NTY_IMAGE_STORAGE_OCI_REGION'):
            with self.subTest(name=name):
                self.env.pop(name, None)
                (self.secrets / 'next-to-you' / name).write_text('synthetic')
                self.env_file.write_text(f'{name}=\n')
                result, lines = self.compose('up')
                self.assertEqual((result.returncode, lines), (2, []))
                self.assertIn(f'{name} jest ustawione jako puste', result.stderr)

    def test_blocked_without_oci_config_file(self):
        (self.secrets / 'next-to-you/oci_config').unlink()
        result, lines = self.compose('up')
        self.assertEqual((result.returncode, lines), (2, []))
        self.assertIn('oci_config', result.stderr)

    def test_explicit_oci_opt_out_warns(self):
        result, _ = self.compose('up', extra_env={'NTY_IMAGE_STORAGE_OCI_ENABLED': 'false',
                                                  'NTY_IMAGE_STORAGE_OCI_NAMESPACE': ''})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('WARN', result.stderr)

    def test_live_mode_warns_about_the_cost(self):
        live, _ = self.compose('up')
        self.assertIn('prawdziwym LLM', live.stderr)
        scripted, _ = self.compose('up', extra_env={'EVENT_MAP_AI_MODE': 'deterministic'})
        self.assertNotIn('prawdziwym LLM', scripted.stderr)

    def test_read_commands_need_no_oci_and_create_nothing(self):
        result, lines = self.compose('down', extra_env={'NTY_IMAGE_STORAGE_OCI_BUCKET': ''})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('down', lines)
        self.assertFalse((self.root / 'accounts').exists())

    def test_blocked_without_stub_file_with_off_mode_and_with_oci_overlay(self):
        for arguments, extra in ((('up',), {'E2E_REPO_PATH': str(self.root / 'absent')}),
                                 (('up',), {'EVENT_MAP_AI_MODE': 'off'}),
                                 (('-f', str(REPO / 'compose.oci.yaml'), 'up'), {})):
            with self.subTest(arguments=arguments, extra=extra):
                result, lines = self.compose(*arguments, extra_env=extra)
                self.assertEqual((result.returncode, lines), (2, []))
                self.assertIn('BLOCKED', result.stderr)


@unittest.skipUnless(shutil.which('docker') and subprocess.run(
    ['docker', 'compose', 'version'], capture_output=True).returncode == 0, 'brak docker compose')
class DevLikeRenderTest(unittest.TestCase):
    """Render `docker compose config` z syntetycznymi ścieżkami (bez silnika i bez wartości sekretów)."""

    def render(self, *overlays, env=None, env_file=''):
        with tempfile.TemporaryDirectory() as directory:
            empty = Path(directory) / 'empty.env'
            empty.write_text(env_file)
            command = ['docker', 'compose', '--env-file', str(empty), '-f', str(REPO / 'compose.yaml')]
            for overlay in overlays:
                command += ['-f', str(REPO / overlay)]
            import os
            clean = {key: value for key, value in os.environ.items()
                     if not key.startswith(('NTY_', 'AI_', 'BETA_', 'COMPOSE_', 'LLM_', 'NEXT_TO_YOU'))}
            clean.update(EVENT_MAP_SECRETS_DIR=directory, EVENT_MAP_NOMINATIM_STUB_CONF=str(empty),
                         EVENT_MAP_BETA_CONFIGTREE=directory, LLM_SCRIPT_FILE='x.json', **(env or {}))
            result = subprocess.run(command + ['config', '--format', 'json'], cwd=REPO, env=clean,
                                    capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)['services']

    def test_oci_image_settings_are_passed_only_when_set(self):
        names = [f'NTY_IMAGE_STORAGE_OCI_{part}' for part in ('NAMESPACE', 'BUCKET', 'REGION')]
        environment = self.render()['next-to-you']['environment']
        for name in names:
            self.assertIsNone(environment.get(name), name)
        for source in ({'env': {name: 'synthetic' for name in names}},
                       {'env_file': ''.join(f'{name}=synthetic\n' for name in names)}):
            environment = self.render(**source)['next-to-you']['environment']
            for name in names:
                self.assertEqual(environment[name], 'synthetic', source)

    def test_flags_limits_and_gate(self):
        services = self.render('compose.dev-like.yaml', env={'NEXT_TO_YOU_UI_PORT': '4576'})
        environment = services['next-to-you']['environment']
        for flag in FLAGS:
            self.assertEqual(environment[flag], 'true', flag)
        self.assertEqual(environment['NTY_EVENT_IMAGE_GENERATION_ENABLED'], 'false', 'prawdziwy dostawca: wyłączone')
        self.assertEqual(environment['NTY_IMAGE_STORAGE_OCI_ENABLED'], 'true')
        self.assertEqual(environment['NTY_AI_CREDITS_WINDOW'], 'DAILY')
        self.assertEqual(environment['NTY_AI_CREDITS_LIMIT'], '10000')
        self.assertEqual(environment['APP_OAUTH2_AUTHORIZED_REDIRECT_URI_PRIMARY'], 'http://localhost:4576/')
        self.assertNotIn('BETA_ACCESS_PASSWORDHASH', environment)
        self.assertNotIn('BETA_ACCESS_COOKIESECRET', environment)
        self.assertIn('configtree:/run/beta-access/', environment['SPRING_CONFIG_IMPORT'])
        self.assertEqual(services['event-ai']['environment']['AI_SEARCH_QDRANT_PRICE_RANGE_PREFILTER_ENABLED'], 'true')
        self.assertEqual(services['event-ai']['environment']['EVI_LEGAL_DRAFTS_VISIBLE'], 'true')
        self.assertIn('nominatim-stub', services['next-to-you']['depends_on'])
        self.assertEqual(services['next-to-you']['labels']['com.event-map.dev-like'], 'true')
        self.assertEqual(services['next-to-you']['labels']['com.event-map.e2e.beta'], 'true', 'stack jak DEV nie może udawać stacku bez bramki')

    def test_scripted_provider_enables_image_generation(self):
        services = self.render('compose.dev-like.yaml', 'compose.deterministic-ai.yaml')
        self.assertEqual(services['next-to-you']['environment']['NTY_EVENT_IMAGE_GENERATION_ENABLED'], 'true')
        self.assertEqual(services['next-to-you']['environment']['NTY_EVI_DAILY_ENABLED'], 'true')
        # Okno przeglądu dziennego trwa całą dobę: minuta okna plus 1439 minut zapasu.
        self.assertEqual({key: services['next-to-you']['environment'][f'NTY_EVI_DAILY_{key}'] for key in ('WINDOW_START', 'WINDOW_END', 'WINDOW_GRACE_MINUTES')},
                         {'WINDOW_START': '00:00', 'WINDOW_END': '00:01', 'WINDOW_GRACE_MINUTES': '1439'})

    def test_live_model_keeps_the_scripted_image_and_a_short_summary_threshold(self):
        services = self.render('compose.dev-like.yaml', 'compose.dev-like-live.yaml')
        event_ai, backend = services['event-ai'], services['next-to-you']['environment']
        self.assertEqual({key: event_ai['environment'][key] for key in ('IMAGE_PROVIDER', 'EVENT_AI_ENVIRONMENT')},
                         {'IMAGE_PROVIDER': 'scripted', 'EVENT_AI_ENVIRONMENT': 'local'})
        self.assertNotEqual(event_ai['environment'].get('LLM_PROVIDER'), 'scripted')
        self.assertEqual(event_ai['environment']['INDEX_ENRICHMENT_ENABLED'], 'false', 'seed nie może wołać płatnego modelu dla każdego wydarzenia')
        self.assertNotIn('com.event-map.ai-mode', event_ai.get('labels', {}), 'runner rozpoznaje prawdziwy model po braku etykiety')
        self.assertIn(event_ai['environment']['IMAGE_SCRIPTED_FIXTURE_PATH'], [volume['target'] for volume in event_ai['volumes']])
        self.assertEqual(backend['NTY_EVENT_IMAGE_GENERATION_ENABLED'], 'true')
        self.assertEqual((backend['NTY_AI_CHAT_HISTORY_SUMMARY_THRESHOLD_MESSAGES'], backend['NTY_AI_CHAT_HISTORY_SUMMARY_BATCH_MESSAGES']), ('6', '4'))

    def test_default_stack_has_no_gate(self):
        services = self.render()
        self.assertEqual(services['next-to-you']['labels'], {'com.event-map.e2e.search-requests': '60', 'com.event-map.e2e.search-window': '60'})
        self.assertNotIn('BETA_ACCESS_ENABLED', services['next-to-you']['environment'])
        self.assertNotIn('nominatim-stub', services)
        self.assertNotIn('com.event-map.dev-like', services['next-to-you'].get('labels', {}))


if __name__ == '__main__':
    unittest.main()
