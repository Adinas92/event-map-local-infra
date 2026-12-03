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

    def test_emails_are_synthetic_and_per_project(self):
        self.assertEqual(ta.account_email(PROJECT, 'ADMIN'), 'event-map-em289.admin@example.com')
        self.assertRegex(ta.account_email(PROJECT, 'USER'), ga.EMAIL_PATTERN)

    def test_output_never_contains_password_or_cookie(self):
        with mock.patch.object(ta.secrets, 'token_urlsafe', return_value=MARKER):
            result = self.accounts().ensure_all()
        printed = json.dumps(result)
        self.assertNotIn(MARKER, printed)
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

    def test_after_volume_removal_accounts_are_created_again_with_new_password(self):
        self.accounts().ensure_all()
        old = self.creds('admin')['password']
        self.target.users.clear()
        result = self.accounts().ensure_all()
        self.assertEqual([a['state'] for a in result], ['created', 'created'])
        self.assertNotEqual(self.creds('admin')['password'], old)

    def test_interrupted_admin_is_completed_on_rerun(self):
        email = ta.account_email(PROJECT, 'ADMIN')
        self.accounts().ensure_all()
        self.target.users[email] = (False, False)
        self.accounts().ensure_all()
        self.assertEqual(self.target.users[email], (True, True))

    def test_account_without_private_file_is_blocked(self):
        self.target.users[ta.account_email(PROJECT, 'USER')] = (True, False)
        with self.assertRaises(ta.AccountsError) as caught:
            self.accounts().ensure_all()
        self.assertEqual(str(caught.exception), 'CREDENTIALS_MISSING')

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

    def test_failed_grant_is_reported_without_admin_role(self):
        def failing(args):
            raise ga.GrantError('USER_NOT_FOUND')
        accounts = ta.Accounts(self.target, self.directory, http=FakeHttp(self.target), sleep=lambda _: None,
                               grant=failing)
        self.assert_blocked('GRANT_USER_NOT_FOUND', accounts.ensure_all)
        self.assertFalse(self.target.users[ta.account_email(PROJECT, 'ADMIN')][1])

    def test_user_with_admin_role_is_blocked(self):
        self.accounts().ensure_all()
        self.target.users[ta.account_email(PROJECT, 'USER')] = (True, True)
        self.assert_blocked('USER_HAS_ADMIN_ROLE', self.accounts().ensure_all)

    def test_unexpected_moderation_access_is_blocked(self):
        http = FakeHttp(self.target, moderation={'USER': 200})
        self.assert_blocked('MODERATION_ACCESS_UNEXPECTED', self.accounts(http).ensure_all)

    def test_login_rejection_is_blocked(self):
        self.assert_blocked('LOGIN_FAILED', self.accounts(FakeHttp(self.target, login_status=401)).ensure_all)

    def test_missing_confirmation_mail_times_out(self):
        http = FakeHttp(self.target, mail_body='no link here')
        self.assert_blocked('CONFIRMATION_MAIL_MISSING', self.accounts(http).ensure_all)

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
                                               'event-map-em289.user@example.com|true|false\n', '')
        target = ta.Target('docker', PROJECT, run=fake_run)
        target.postgres = 'a' * 12
        roles, users = target.state()
        self.assertEqual(roles, {'ROLE_ADMIN', 'ROLE_USER'})
        self.assertEqual(users, {'event-map-em289.user@example.com': (True, False)})
        command, kwargs = calls[0]
        self.assertIn('user_email=event-map-em289.user@example.com', command)
        self.assertNotIn('example.com', kwargs['input'])

    def test_duplicate_rows_are_ambiguous(self):
        row = 'event-map-em289.user@example.com|true|false\n'
        target = ta.Target('docker', PROJECT, run=lambda c, **k: subprocess.CompletedProcess(c, 0, 'ROLE_ADMIN\n' + row * 2, ''))
        target.postgres = 'a' * 12
        with self.assertRaises(ta.AccountsError) as caught:
            target.state()
        self.assertEqual(str(caught.exception), 'ACCOUNT_AMBIGUOUS')


class MainTest(unittest.TestCase):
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
