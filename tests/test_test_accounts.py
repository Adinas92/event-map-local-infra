"""Testy polecenia kont testowych USER i ADMIN (make test-accounts) bez działającego stacku."""
import contextlib
import io
import json
import os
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
import grant_admin as ga
import local_accounts as ta

PROJECT = 'event-map-em289'
MARKER = 'synthetic leak marker for the output test'


class FakeTarget:
    """Projekt z bazą w pamięci; konto pojawia się po signupie, weryfikacja po potwierdzeniu."""

    def __init__(self, roles=('ROLE_ADMIN', 'ROLE_USER'), users=None):
        self.engine, self.project = 'docker', PROJECT
        self.ui, self.mailhog = 'http://ui', 'http://mail'
        self.roles, self.users = set(roles), dict(users or {})

    def state(self):
        return set(self.roles), dict(self.users)


class FakeHttp:
    def __init__(self, target, moderation=None, mail_body=None, login_status=200, encoding='7bit'):
        self.target, self.calls = target, []
        self.encoding = encoding
        self.passwords = {}
        self.moderation = moderation or {}
        self.mail_body = mail_body
        self.login_status = login_status

    def request(self, method, url, body=None, cookie=None):
        self.calls.append((method, url.split('?')[0], body))
        headers = Message()
        if url.startswith('http://mail/api/v2/messages'):
            return 200, headers, b'{}'
        if url.startswith('http://mail/api/v2/search'):
            email = url.split('query=')[1].split('&')[0].replace('%40', '@')
            text = self.mail_body or f'Link: http://localhost:8100/ui/auth/confirm?token=tok-{email.split("@")[0]}'
            content = {'Body': text, 'Headers': {'Content-Transfer-Encoding': [self.encoding]}}
            return 200, headers, json.dumps({'items': [{'Content': content}]}).encode()
        if url.endswith('/ui/auth/signup'):
            self.passwords[body['email']] = body['password']
            self.target.users[body['email']] = (False, False)
            return 200, headers, b'{}'
        if '/ui/auth/confirm' in url:
            email = next(e for e in self.target.users if f'tok-{e.split("@")[0]}' in url)
            self.target.users[email] = (True, self.target.users[email][1])
            return 302, headers, b''
        if url.endswith('/ui/auth/login'):
            if self.login_status != 200:
                return self.login_status, headers, b''
            if body['email'] in self.passwords and self.passwords[body['email']] != body['password']:
                return 401, headers, b''
            role = 'ADMIN' if '.admin@' in body['email'] else 'USER'
            headers['Set-Cookie'] = f'nty_auth=session-{role}; Path=/; HttpOnly; SameSite=Lax; Max-Age=3600'
            return 200, headers, b'{}'
        if url.endswith('/ui/me'):
            admin = 'ADMIN' in cookie
            return 200, headers, json.dumps({'roles': ['ROLE_USER'] + (['ROLE_ADMIN'] if admin else [])}).encode()
        if url.endswith('/ui/v1/admin/moderation/reports'):
            role = 'ADMIN' if 'ADMIN' in cookie else 'USER'
            return self.moderation.get(role, 200 if role == 'ADMIN' else 403), headers, b'[]'
        raise AssertionError(url)


class AccountsCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.directory = ta.private_dir(self.tmp.name, PROJECT)
        self.target = FakeTarget()
        self.grants = []

    def tearDown(self):
        self.tmp.cleanup()

    def grant(self, args):
        self.grants.append(args.email)
        verified, _ = self.target.users[args.email]
        self.target.users[args.email] = (verified, True)
        return {'status': 'GRANTED'}

    def accounts(self, http=None):
        self.http = http or FakeHttp(self.target)
        return ta.Accounts(self.target, self.directory, http=self.http, sleep=lambda _: None, grant=self.grant)

    def creds(self, role):
        return json.loads((self.directory / f'{role}.json').read_text())


class FreshStackTest(AccountsCase):
    def test_creates_user_and_admin_with_private_files(self):
        result = self.accounts().ensure_all()
        self.assertEqual([(a['role'], a['state'], a['moderationStatus']) for a in result],
                         [('USER', 'created', 403), ('ADMIN', 'created', 200)])
        self.assertEqual(self.grants, [ta.account_email(PROJECT, 'ADMIN')])
        self.assertEqual(stat.S_IMODE(self.directory.stat().st_mode), 0o700)
        for role in ('user', 'admin'):
            for name in (f'{role}.json', f'{role}.storage-state.json'):
                self.assertEqual(stat.S_IMODE((self.directory / name).stat().st_mode), 0o600)
            self.assertEqual(self.creds(role)['password'], self.http.passwords[self.creds(role)['email']])
        state = json.loads((self.directory / 'admin.storage-state.json').read_text())
        self.assertEqual({c['domain'] for c in state['cookies']}, set(ta.COOKIE_HOSTS))
        self.assertTrue(all(c['httpOnly'] and c['sameSite'] == 'Lax' for c in state['cookies']))

    def test_emails_are_synthetic_and_shared_between_projects(self):
        self.assertEqual(ta.account_email(PROJECT, 'ADMIN'), 'event-map.admin@example.com')
        self.assertEqual(ta.account_email('event-map-other', 'ADMIN'), ta.account_email(PROJECT, 'ADMIN'))
        self.assertRegex(ta.account_email(PROJECT, 'USER'), ga.EMAIL_PATTERN)

    def test_password_is_derived_from_the_key_and_the_role(self):
        key = b'k' * 40
        self.assertEqual(ta.derive_password(key, 'USER'), ta.derive_password(key, 'USER'))
        self.assertNotEqual(ta.derive_password(key, 'USER'), ta.derive_password(key, 'ADMIN'))
        self.assertNotEqual(ta.derive_password(key, 'USER'), ta.derive_password(b'j' * 40, 'USER'))
        self.assertGreaterEqual(len(ta.derive_password(key, 'USER')), 20)

    def test_output_never_contains_password_or_cookie(self):
        accounts = self.accounts()
        result = accounts.ensure_all()
        printed = json.dumps(result)
        for role in ('USER', 'ADMIN'):
            self.assertNotIn(ta.derive_password(accounts.key, role), printed)
        self.assertNotIn(accounts.key.decode('utf-8'), printed)
        self.assertNotIn('session-', printed)
        self.assertEqual(set(result[0]), {'role', 'email', 'credentials', 'storageState', 'state', 'moderationStatus'})

    def test_quoted_printable_confirmation_link_is_decoded(self):
        email = ta.account_email(PROJECT, 'USER')
        body = f'<a href=3D"http://localhost:8100/ui/auth/confirm?token=3Dtok-{email.split("@")[0]}">x</a>'
        self.target.users[email] = (False, False)
        accounts = self.accounts(FakeHttp(self.target, mail_body=body, encoding='quoted-printable'))
        self.assertEqual(accounts.confirmation_token(email), f'tok-{email.split("@")[0]}')

    def test_seven_bit_link_with_hex_like_token_is_not_decoded(self):
        # Token zaczynający się od cyfr szesnastkowych nie może zostać zdekodowany jak quoted-printable.
        email = ta.account_email(PROJECT, 'USER')
        body = '<a href="http://localhost:8100/ui/auth/confirm?token=3fab12cd-0000-4000-8000-000000000000">x</a>'
        accounts = self.accounts(FakeHttp(self.target, mail_body=body))
        self.assertEqual(accounts.confirmation_token(email), '3fab12cd-0000-4000-8000-000000000000')


class RerunTest(AccountsCase):
    def test_second_run_reuses_accounts_without_changes(self):
        self.accounts().ensure_all()
        before = {role: self.creds(role) for role in ('user', 'admin')}
        result = self.accounts().ensure_all()
        self.assertEqual([a['state'] for a in result], ['existing', 'existing'])
        self.assertEqual({role: self.creds(role) for role in ('user', 'admin')}, before)
        self.assertEqual(len(self.grants), 1)
        self.assertFalse(any(url.endswith('/signup') for _, url, _ in self.http.calls))

    def test_after_volume_removal_accounts_are_created_again_with_the_same_password(self):
        self.accounts().ensure_all()
        old = self.creds('admin')['password']
        self.target.users.clear()
        result = self.accounts().ensure_all()
        self.assertEqual([a['state'] for a in result], ['created', 'created'])
        self.assertEqual(self.creds('admin')['password'], old)

    def test_removed_private_files_are_restored_from_the_key_for_existing_accounts(self):
        self.accounts().ensure_all()
        before = {role: self.creds(role) for role in ('user', 'admin')}
        for role in ('user', 'admin'):
            (self.directory / f'{role}.json').unlink()
        result = self.accounts().ensure_all()
        self.assertEqual([a['state'] for a in result], ['existing', 'existing'])
        self.assertEqual({role: self.creds(role) for role in ('user', 'admin')}, before)
        self.assertEqual(oct((self.directory / 'user.json').stat().st_mode & 0o777), '0o600')

    def test_legacy_per_project_credentials_file_is_replaced(self):
        self.accounts().ensure_all()
        legacy = {'schemaVersion': 1, 'project': PROJECT, 'role': 'USER',
                  'email': f'{PROJECT}.user@example.com', 'password': 'x' * 32}
        ta.write_private(self.directory / 'user.json', legacy)
        self.accounts().ensure_all()
        self.assertEqual(self.creds('user')['schemaVersion'], ta.SCHEMA_VERSION)
        self.assertEqual(self.creds('user')['email'], ta.account_email(PROJECT, 'USER'))

    def test_account_created_with_another_key_is_a_login_failure(self):
        self.accounts().ensure_all()
        before = self.creds('user')
        state_file = self.directory / 'user.storage-state.json'
        self.assertTrue(state_file.exists())
        other = ta.Accounts(self.target, self.directory, http=self.http, sleep=lambda _: None,
                            grant=self.grant, key=b'another-key-' * 4)
        with self.assertRaises(ta.AccountsError) as caught:
            other.ensure_all()
        self.assertEqual(str(caught.exception), 'LOGIN_FAILED')
        # Plik konta zostaje z hasłem, które działa; nieważny stan sesji znika.
        self.assertEqual(self.creds('user'), before)
        self.assertFalse(state_file.exists())

    def test_key_file_is_created_private_and_reused(self):
        root = Path(self.tmp.name)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ta.KEY_ENV, None)
            first = ta.account_key(root)
            self.assertEqual(oct((root / ta.KEY_FILE).stat().st_mode & 0o777), '0o600')
            self.assertEqual(ta.account_key(root), first)
            (root / ta.KEY_FILE).chmod(0o644)
            with self.assertRaises(ta.AccountsError) as caught:
                ta.account_key(root)
            self.assertEqual(str(caught.exception), 'KEY_INVALID')

    def test_key_from_environment_wins_over_the_file(self):
        root = Path(self.tmp.name)
        value = 'env-key-value-' * 3
        with mock.patch.dict(os.environ, {ta.KEY_ENV: value}):
            self.assertEqual(ta.account_key(root), value.encode('utf-8'))
        self.assertFalse((root / ta.KEY_FILE).exists())

    def test_short_key_from_environment_is_invalid(self):
        with mock.patch.dict(os.environ, {ta.KEY_ENV: 'a'}):
            with self.assertRaises(ta.AccountsError) as caught:
                ta.account_key(Path(self.tmp.name))
        self.assertEqual(str(caught.exception), 'KEY_INVALID')

    def test_short_or_linked_key_file_is_invalid(self):
        root = Path(self.tmp.name)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ta.KEY_ENV, None)
            ta.write_private(root / ta.KEY_FILE, 'too-short')
            (root / ta.KEY_FILE).write_text('too-short')
            with self.assertRaises(ta.AccountsError):
                ta.account_key(root)
            (root / ta.KEY_FILE).unlink()
            target = root / 'elsewhere'
            target.write_text('x' * 64)
            target.chmod(0o600)
            (root / ta.KEY_FILE).symlink_to(target)
            with self.assertRaises(ta.AccountsError) as caught:
                ta.account_key(root)
            self.assertEqual(str(caught.exception), 'KEY_INVALID')

    def test_key_created_by_a_parallel_run_is_not_overwritten(self):
        root = Path(self.tmp.name)
        path = root / ta.KEY_FILE
        path.write_text('w' * 64)
        path.chmod(0o600)
        ta.create_key_file(path)
        self.assertEqual(path.read_text(), 'w' * 64)

    def test_interrupted_admin_is_completed_on_rerun(self):
        email = ta.account_email(PROJECT, 'ADMIN')
        self.accounts().ensure_all()
        self.target.users[email] = (False, False)
        self.accounts().ensure_all()
        self.assertEqual(self.target.users[email], (True, True))

    def test_credentials_file_with_open_permissions_is_rejected(self):
        self.accounts().ensure_all()
        os.chmod(self.directory / 'user.json', 0o644)
        with self.assertRaises(ta.AccountsError) as caught:
            self.accounts().ensure_all()
        self.assertEqual(str(caught.exception), 'CREDENTIALS_INVALID')


class ErrorTest(AccountsCase):
    def assert_blocked(self, reason, call):
        with self.assertRaises(ta.AccountsError) as caught:
            call()
        self.assertEqual(str(caught.exception), reason)

    def test_missing_admin_role_stops_before_any_change(self):
        self.target.roles = {'ROLE_USER'}
        accounts = self.accounts()
        self.assert_blocked('ROLE_ADMIN_MISSING', accounts.ensure_all)
        self.assertEqual(self.http.calls, [])
        self.assertEqual(self.grants, [])
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_failed_grant_maps_to_safe_code(self):
        def failing(args):
            raise ga.GrantError('USER_NOT_FOUND')
        accounts = ta.Accounts(self.target, self.directory, http=FakeHttp(self.target), sleep=lambda _: None,
                               grant=failing)
        self.assert_blocked('GRANT_USER_NOT_FOUND', accounts.ensure_all)

    def test_default_grant_is_the_reused_grant_admin_function(self):
        # Jedna logika SQL nadania roli: ta sama funkcja co make grant-admin (transakcja w grant_admin).
        accounts = ta.Accounts(self.target, self.directory, http=FakeHttp(self.target))
        self.assertIs(accounts.grant, ga.grant)

    def test_existing_admin_without_file_is_restored_and_user_is_created(self):
        self.target.users[ta.account_email(PROJECT, 'ADMIN')] = (True, True)
        result = self.accounts().ensure_all()
        self.assertEqual([a['state'] for a in result], ['created', 'existing'])
        self.assertEqual(self.creds('admin')['password'], ta.derive_password(self.accounts().key, 'ADMIN'))

    def test_damaged_admin_file_stops_before_user_is_created(self):
        self.accounts().ensure_all()
        self.target.users.pop(ta.account_email(PROJECT, 'USER'))
        (self.directory / 'admin.json').write_text('{}')
        accounts = self.accounts()
        self.assert_blocked('CREDENTIALS_INVALID', accounts.ensure_all)
        self.assertEqual(self.http.calls, [])

    def test_user_with_admin_role_is_blocked(self):
        self.accounts().ensure_all()
        self.target.users[ta.account_email(PROJECT, 'USER')] = (True, True)
        self.assert_blocked('USER_HAS_ADMIN_ROLE', self.accounts().ensure_all)

    def test_unexpected_moderation_access_is_blocked(self):
        http = FakeHttp(self.target, moderation={'USER': 200})
        self.assert_blocked('MODERATION_ACCESS_UNEXPECTED', self.accounts(http).ensure_all)

    def test_non_object_me_response_is_a_role_check_failure(self):
        http = FakeHttp(self.target)
        original = http.request

        def request(method, url, body=None, cookie=None):
            if url.endswith('/ui/me'):
                return 200, Message(), b'[]'
            return original(method, url, body, cookie)
        http.request = request
        self.assert_blocked('ROLE_CHECK_FAILED', self.accounts(http).ensure_all)

    def test_login_rejection_is_blocked(self):
        self.assert_blocked('LOGIN_FAILED', self.accounts(FakeHttp(self.target, login_status=401)).ensure_all)

    def test_missing_confirmation_mail_times_out(self):
        http = FakeHttp(self.target, mail_body='no link here')
        self.assert_blocked('CONFIRMATION_MAIL_MISSING', self.accounts(http).ensure_all)

    def test_existing_project_dir_is_tightened_but_given_root_is_left_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o755)
            (Path(tmp) / PROJECT).mkdir(mode=0o755)
            target = ta.private_dir(tmp, PROJECT)
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(Path(tmp).stat().st_mode), 0o755)

    def test_second_run_on_locked_project_is_blocked(self):
        target = FakeTarget()
        target.discover = lambda: target
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(ta, 'Target', return_value=target):
            directory = ta.private_dir(tmp, PROJECT)
            with open(directory / '.lock', 'w') as held:
                ta.fcntl.flock(held, ta.fcntl.LOCK_EX)
                with self.assertRaises(ta.AccountsError) as caught:
                    ta.run(ta.parse(['--project', PROJECT, '--dir', tmp]), http=FakeHttp(target))
        self.assertEqual(str(caught.exception), 'LOCKED')

    def test_private_dir_inside_repo_is_refused(self):
        self.assert_blocked('PRIVATE_DIR_IN_REPO', lambda: ta.private_dir(REPO / '.private', PROJECT))


class TargetTest(unittest.TestCase):
    def discover(self, ps='', containers=None):
        containers = containers or {}

        def container(engine, project, service, health):
            if service not in containers:
                raise ta.seed.SeedError(f'{service.upper().replace("-", "_")}_CONTAINER_UNAVAILABLE')
            return containers[service]

        def tool(args, **kwargs):
            if args[1] == 'ps':
                return ps
            return json.dumps({'80/tcp': [{'HostIp': '0.0.0.0', 'HostPort': '4210'}],
                               '8025/tcp': [{'HostIp': '0.0.0.0', 'HostPort': '8035'}]})

        with mock.patch.object(ta.seed, 'container', side_effect=container), \
                mock.patch.object(ta.seed, 'tool', side_effect=tool):
            return ta.Target('docker', PROJECT).discover()

    def test_unknown_project_is_reported_as_not_running(self):
        with self.assertRaises(ta.AccountsError) as caught:
            self.discover(ps='')
        self.assertEqual(str(caught.exception), 'PROJECT_NOT_RUNNING')

    def test_invalid_project_name_is_rejected(self):
        with self.assertRaises(ta.AccountsError) as caught:
            ta.Target('docker', 'other-project').discover()
        self.assertEqual(str(caught.exception), 'PROJECT_INVALID')

    def test_missing_mailhog_container_is_reported(self):
        services = {name: 'a' * 12 for name in ('postgres', 'next-to-you', 'next-to-you-ui')}
        with self.assertRaises(ta.AccountsError) as caught:
            self.discover(ps='abc', containers=services)
        self.assertEqual(str(caught.exception), 'MAILHOG_CONTAINER_UNAVAILABLE')

    def test_published_ports_point_to_loopback(self):
        services = {name: 'a' * 12 for name in ('postgres', 'next-to-you', 'next-to-you-ui', 'mailhog')}
        target = self.discover(ps='abc', containers=services)
        self.assertEqual((target.ui, target.mailhog), ('http://127.0.0.1:4210', 'http://127.0.0.1:8035'))

    def test_state_passes_emails_as_psql_variables_and_parses_rows(self):
        calls = []

        def fake_run(command, **kwargs):
            calls.append((command, kwargs))
            return subprocess.CompletedProcess(command, 0, 'ROLE_ADMIN,ROLE_USER\n'
                                               f'{ta.account_email(PROJECT, "USER")}|true|false\n', '')
        target = ta.Target('docker', PROJECT, run=fake_run)
        target.postgres = 'a' * 12
        roles, users = target.state()
        self.assertEqual(roles, {'ROLE_ADMIN', 'ROLE_USER'})
        self.assertEqual(users, {ta.account_email(PROJECT, 'USER'): (True, False)})
        command, kwargs = calls[0]
        self.assertIn(f'user_email={ta.account_email(PROJECT, "USER")}', command)
        self.assertNotIn('example.com', kwargs['input'])

    def test_duplicate_rows_are_ambiguous(self):
        row = 'event-map-em289.user@example.com|true|false\n'
        target = ta.Target('docker', PROJECT, run=lambda c, **k: subprocess.CompletedProcess(c, 0, 'ROLE_ADMIN\n' + row * 2, ''))
        target.postgres = 'a' * 12
        with self.assertRaises(ta.AccountsError) as caught:
            target.state()
        self.assertEqual(str(caught.exception), 'ACCOUNT_AMBIGUOUS')


class HelpersTest(unittest.TestCase):
    def headers(self, *cookies):
        headers = Message()
        for cookie in cookies:
            headers['Set-Cookie'] = cookie
        return headers

    def test_session_cookie_keeps_live_cookies_and_drops_expired(self):
        cookies = ta.session_cookie(self.headers('XSRF-TOKEN=x1; Path=/', 'NTY_AUTH=s1; Path=/ui; HttpOnly; Max-Age=60',
                                                 'OLD=; Path=/; Max-Age=0', 'GONE=g; Max-Age=0'))
        self.assertEqual([name for name, _ in cookies], ['XSRF-TOKEN', 'NTY_AUTH'])
        state = ta.storage_state(cookies)
        auth = [c for c in state['cookies'] if c['name'] == 'NTY_AUTH']
        self.assertEqual({c['domain'] for c in auth}, set(ta.COOKIE_HOSTS))
        self.assertTrue(all(c['httpOnly'] and c['path'] == '/ui' and c['expires'] > 0 for c in auth))

    def test_missing_session_cookie_is_blocked(self):
        with self.assertRaises(ta.AccountsError) as caught:
            ta.session_cookie(self.headers())
        self.assertEqual(str(caught.exception), 'SESSION_COOKIE_MISSING')

    def test_mime_parts_replace_raw_body_and_are_decoded(self):
        import base64
        import quopri
        link = 'http://localhost:8100/ui/auth/confirm?token=3fab12cd-1'
        item = {'Content': {'Body': 'raw token=3D3fab12cd-1'},
                'MIME': {'Parts': [
                    {'Headers': {'Content-Transfer-Encoding': ['quoted-printable']},
                     'Body': quopri.encodestring(f'<a href="{link}">'.encode()).decode()},
                    {'Headers': {'Content-Transfer-Encoding': ['base64']}, 'Body': base64.b64encode(link.encode()).decode()}]}}
        texts = list(ta.mail_texts(item))
        self.assertEqual(len(texts), 2)
        self.assertTrue(all(ta.TOKEN_PATTERN.search(text).group(1) == '3fab12cd-1' for text in texts))

    def test_http_client_never_uses_environment_proxy(self):
        with mock.patch.dict(os.environ, {'HTTP_PROXY': 'http://proxy.invalid:3128', 'http_proxy': 'http://proxy.invalid:3128'}):
            client = ta.Http()
        # Domyślny ProxyHandler wziąłby proxy ze środowiska; żaden handler nie może mieć proxy.
        proxies = [h.proxies for h in client.opener.handlers if isinstance(h, ta.urllib.request.ProxyHandler)]
        self.assertFalse(any(proxies))
        with mock.patch.dict(os.environ, {'HTTP_PROXY': 'http://proxy.invalid:3128'}):
            default = ta.urllib.request.build_opener()
        self.assertTrue(any(h.proxies for h in default.handlers if isinstance(h, ta.urllib.request.ProxyHandler)))

    def test_port_lookup_engine_error_is_a_safe_code(self):
        with mock.patch.object(ta.seed, 'tool', side_effect=ta.seed.SeedError('ENGINE_OR_TOOL_NONZERO')):
            with self.assertRaises(ta.AccountsError) as caught:
                ta.published_port('docker', 'a' * 12, 80)
        self.assertEqual(str(caught.exception), 'ENGINE_OR_TOOL_NONZERO')


class MainTest(unittest.TestCase):
    def test_unexpected_error_is_blocked_without_traceback(self):
        out = io.StringIO()
        with mock.patch.object(ta, 'run', side_effect=OSError('detail with ' + MARKER)), contextlib.redirect_stdout(out):
            code = ta.main(['--project', PROJECT])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out.getvalue())['reason'], 'UNEXPECTED')
        self.assertNotIn(MARKER, out.getvalue())

    def test_blocked_result_has_code_message_and_exit_2(self):
        out = io.StringIO()
        with mock.patch.object(ta, 'run', side_effect=ta.AccountsError('MAILHOG_UNAVAILABLE')), \
                contextlib.redirect_stdout(out):
            code = ta.main(['--project', PROJECT])
        self.assertEqual(code, 2)
        printed = json.loads(out.getvalue())
        self.assertEqual(printed['reason'], 'MAILHOG_UNAVAILABLE')
        self.assertTrue(printed['message'])

    def test_mailhog_api_down_stops_before_database(self):
        target = FakeTarget()
        target.discover = lambda: target

        class DownHttp:
            def request(self, *args, **kwargs):
                raise ta.AccountsError('HTTP_UNAVAILABLE')
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(ta, 'Target', return_value=target), \
                mock.patch.object(FakeTarget, 'state', side_effect=AssertionError('database touched')):
            args = ta.parse(['--project', PROJECT, '--dir', tmp])
            with self.assertRaises(ta.AccountsError) as caught:
                ta.run(args, http=DownHttp())
        self.assertEqual(str(caught.exception), 'MAILHOG_UNAVAILABLE')

    def test_every_error_code_has_a_message(self):
        source = (REPO / 'lib/local_accounts.py').read_text()
        import re
        for code in set(re.findall(r"AccountsError\('([A-Z_]+)'\)", source)):
            self.assertIn(code, ta.MESSAGES)


if __name__ == '__main__':
    unittest.main()
