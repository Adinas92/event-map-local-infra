"""Konta testowe USER i ADMIN dla lokalnego projektu Compose (tylko local).

Jedno polecenie zakłada przez API konto zwykłe i konto administratora, potwierdza
adresy linkiem z MailHog tego projektu, nadaje rolę ADMIN tą samą funkcją co
`make grant-admin`, loguje oba konta przez port UI i sprawdza dostęp do moderacji
(ADMIN 200, USER 403). Hasła i stan sesji Playwright trafiają wyłącznie do
prywatnego katalogu poza repo (katalog 0700, pliki 0600). Wydruk zawiera tylko
rolę, adres e-mail, ścieżki plików i stan, nigdy hasła ani ciasteczka.

Konta są wspólne dla wszystkich projektów: adres zależy tylko od roli, a hasło jest
wyliczane (HMAC-SHA256) z jednego klucza lokalnego, więc ten sam adres i hasło działają
w każdym stacku. Klucz leży w pliku `.key` (0600) w katalogu głównym kont albo pochodzi ze
zmiennej `EVENT_MAP_TEST_ACCOUNTS_KEY`. Po usunięciu katalogu plik prywatny konta jest
odtwarzany z klucza, a brak konta w bazie (świeży stack, usunięte wolumeny) oznacza
założenie konta z tym samym hasłem. Konto w bazie z hasłem z innego klucza kończy się
`LOGIN_FAILED`. Kontrole celu (projekt, MailHog, role w bazie) poprzedzają każdą zmianę.
"""
import argparse
import base64
import fcntl
import hashlib
import hmac
import json
import os
import quopri
import re
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from http.cookies import SimpleCookie
from pathlib import Path

import grant_admin
import synthetic_seed as seed

ROOT = seed.ROOT
ROLES = ('USER', 'ADMIN')
SCHEMA_VERSION = 2
# Plik prywatny dostępu beta stacku jak DEV (zapisuje go lib/beta_access.py).
BETA_FILE = 'beta-access.json'
BETA_SCHEMA_VERSION = 1
LEGACY_SCHEMA_VERSIONS = (1,)
KEY_ENV = 'EVENT_MAP_TEST_ACCOUNTS_KEY'
KEY_FILE = '.key'
KEY_MIN_LENGTH = 32
PASSWORD_LABEL = b'event-map-test-account/v1/'
PASSWORD_LENGTH = 32
COOKIE_HOSTS = ('localhost', '127.0.0.1')
MAIL_WAIT_SECONDS = 30
TOKEN_PATTERN = re.compile(r'/ui/auth/confirm\?token=([A-Za-z0-9._~%-]{8,512})')

# Stałe komunikaty błędów: bez surowych odpowiedzi, stderr i danych kont.
MESSAGES = {
    'PROJECT_INVALID': 'Nazwa projektu musi mieć postać event-map-<nazwa>.',
    'PROJECT_NOT_RUNNING': 'Projekt Compose nie działa; uruchom make up z tym projektem.',
    'ENGINE_OR_TOOL_UNAVAILABLE': 'Silnik kontenerów albo narzędzie nie odpowiada.',
    'ENGINE_OR_TOOL_NONZERO': 'Silnik kontenerów zwrócił błąd.',
    'POSTGRES_CONTAINER_UNAVAILABLE': 'Brak jednego kontenera postgres projektu (brak serwisu albo kilka replik).',
    'POSTGRES_NOT_READY': 'Postgres projektu nie jest gotowy.',
    'NEXT_TO_YOU_CONTAINER_UNAVAILABLE': 'Brak kontenera next-to-you projektu.',
    'NEXT_TO_YOU_NOT_READY': 'next-to-you projektu nie jest gotowy.',
    'NEXT_TO_YOU_UI_CONTAINER_UNAVAILABLE': 'Brak kontenera next-to-you-ui projektu.',
    'NEXT_TO_YOU_UI_NOT_READY': 'next-to-you-ui projektu nie jest gotowy.',
    'MAILHOG_CONTAINER_UNAVAILABLE': 'Brak kontenera MailHog projektu.',
    'MAILHOG_NOT_READY': 'MailHog projektu nie działa.',
    'MAILHOG_UNAVAILABLE': 'API MailHog projektu nie odpowiada.',
    'PORT_NOT_PUBLISHED': 'Usługa projektu nie publikuje portu na hoście.',
    'ROLE_ADMIN_MISSING': 'W bazie brak roli ROLE_ADMIN; uruchom make seed-reference dla projektu.',
    'ROLE_USER_MISSING': 'W bazie brak roli ROLE_USER; uruchom make seed-reference dla projektu.',
    'DATABASE_QUERY_FAILED': 'Odczyt kont z bazy projektu nie powiódł się.',
    'ACCOUNT_AMBIGUOUS': 'W bazie jest kilka kont z adresem konta testowego.',
    'CREDENTIALS_INVALID': 'Plik prywatny konta jest uszkodzony albo ma uprawnienia inne niż 0600.',
    'PRIVATE_DIR_IN_REPO': 'Katalog kont testowych nie może leżeć w repozytorium.',
    'PRIVATE_DIR_UNAVAILABLE': 'Nie można przygotować prywatnego katalogu kont testowych.',
    'LOCKED': 'Inne uruchomienie dla tego projektu trwa.',
    'SIGNUP_FAILED': 'Rejestracja konta testowego została odrzucona.',
    'CONFIRMATION_MAIL_MISSING': 'MailHog nie dostarczył linku potwierdzenia w czasie oczekiwania.',
    'CONFIRMATION_FAILED': 'Potwierdzenie adresu konta testowego zostało odrzucone.',
    'LOGIN_FAILED': 'Logowanie konta testowego nie powiodło się; hasło konta w bazie może pochodzić z innego klucza (usuń konto albo wolumeny projektu).',
    'KEY_INVALID': 'Klucz kont testowych jest pusty, ma uprawnienia inne niż 0600 albo jest uszkodzony.',
    'SESSION_COOKIE_MISSING': 'Logowanie nie zwróciło ciasteczka sesji.',
    'BETA_CREDENTIALS_MISSING': 'Stack ma bramkę beta, a w prywatnym katalogu projektu brak beta-access.json (uruchom make up z EVENT_MAP_DEV_LIKE=1).',
    'BETA_FILE_INVALID': 'Plik prywatny dostępu beta jest uszkodzony albo ma uprawnienia inne niż 0600.',
    'BETA_ACCESS_FAILED': 'Bramka beta odrzuciła prywatne hasło projektu.',
    'USER_HAS_ADMIN_ROLE': 'Konto USER ma rolę ADMIN; usuń wolumeny projektu.',
    'ROLE_CHECK_FAILED': 'Sesja konta nie ma oczekiwanych ról.',
    'MODERATION_ACCESS_UNEXPECTED': 'Dostęp do moderacji różni się od oczekiwanego (ADMIN 200, USER 403).',
    'HTTP_UNAVAILABLE': 'Usługa HTTP projektu nie odpowiada.',
    'UNEXPECTED': 'Nieoczekiwany błąd polecenia; szczegóły pominięte, bo mogą zawierać dane kont.',
}

STATE_SQL = r"""
SELECT string_agg(name, ',' ORDER BY name) FROM role WHERE name IN ('ROLE_USER', 'ROLE_ADMIN');
SELECT lower(u.email) || '|' || coalesce(u.email_verified, false)::text || '|' ||
       EXISTS (SELECT 1 FROM user_role ur JOIN role r ON r.id = ur.role_id
               WHERE ur.user_id = u.id AND r.name = 'ROLE_ADMIN')::text
FROM users u WHERE lower(u.email) IN (lower(:'user_email'), lower(:'admin_email'));
"""


class AccountsError(Exception):
    """Bezpieczny kod błędu z MESSAGES."""


def parse(argv):
    parser = argparse.ArgumentParser(description='Zakłada konta testowe USER i ADMIN w lokalnym projekcie Compose.')
    parser.add_argument('--engine', choices=['docker', 'podman'], default=os.environ.get('CONTAINER_ENGINE', 'docker'))
    parser.add_argument('--project', default=os.environ.get('COMPOSE_PROJECT_NAME', 'event-map-local'))
    parser.add_argument('--dir', default=None, help='katalog prywatny (domyślnie EVENT_MAP_TEST_ACCOUNTS_DIR)')
    return parser.parse_args(argv)


def default_root():
    configured = os.environ.get('EVENT_MAP_TEST_ACCOUNTS_DIR')
    if configured:
        return Path(configured).expanduser()
    base = os.environ.get('XDG_CONFIG_HOME') or str(Path.home() / '.config')
    return Path(base) / 'event-map' / 'test-accounts'


def account_email(project, role):
    """Adres wspólny dla wszystkich projektów; parametr project zostaje dla zgodności wywołań."""
    return f'event-map.{role.lower()}@example.com'


def account_key(root):
    """Klucz z EVENT_MAP_TEST_ACCOUNTS_KEY albo z pliku .key (tworzony przy pierwszym użyciu, 0600)."""
    configured = os.environ.get(KEY_ENV, '').strip()
    if configured:
        if len(configured) < KEY_MIN_LENGTH:
            raise AccountsError('KEY_INVALID')
        return configured.encode('utf-8')
    path = Path(root).expanduser() / KEY_FILE
    try:
        if not path.exists() and not path.is_symlink():
            Path(root).expanduser().mkdir(parents=True, exist_ok=True, mode=0o700)
            create_key_file(path)
        if path.is_symlink() or (path.stat().st_mode & 0o777) != 0o600:
            raise ValueError
        value = path.read_text(encoding='utf-8').strip()
        if len(value) < KEY_MIN_LENGTH:
            raise ValueError
    except (OSError, ValueError):
        raise AccountsError('KEY_INVALID') from None
    return value.encode('utf-8')


def create_key_file(path):
    """Tworzy klucz atomowo i bez nadpisywania: równoległy przebieg zostawia klucz zwycięzcy."""
    temporary = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    temporary.unlink(missing_ok=True)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as handle:
            handle.write(secrets.token_hex(32))
        try:
            os.link(temporary, path)
        except FileExistsError:
            pass
    finally:
        temporary.unlink(missing_ok=True)


def derive_password(key, role):
    digest = hmac.new(key, PASSWORD_LABEL + role.encode('ascii'), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode('ascii').rstrip('=')[:PASSWORD_LENGTH]


def private_dir(root, project):
    root = Path(root).expanduser().resolve()
    if root == ROOT or ROOT in root.parents:
        raise AccountsError('PRIVATE_DIR_IN_REPO')
    target = root / project
    try:
        root_created = not root.exists()
        target.mkdir(parents=True, exist_ok=True, mode=0o700)
        if root_created:
            os.chmod(root, 0o700)
        os.chmod(target, 0o700)
    except OSError:
        raise AccountsError('PRIVATE_DIR_UNAVAILABLE') from None
    return target


def write_private(path, payload):
    """Zapis atomowy z trybem 0600 od utworzenia pliku tymczasowego."""
    temporary = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    temporary.unlink(missing_ok=True)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as handle:
            json.dump(payload, handle, ensure_ascii=False)
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def read_credentials(path, project, role):
    if not path.exists():
        return None
    try:
        if path.is_symlink() or (path.stat().st_mode & 0o777) != 0o600:
            raise ValueError
        data = json.loads(path.read_text(encoding='utf-8'))
        if data.get('schemaVersion') in LEGACY_SCHEMA_VERSIONS:
            return None  # plik z hasłem losowanym per projekt: zastępowany hasłem wyliczanym z klucza
        if (data.get('schemaVersion') != SCHEMA_VERSION or data.get('project') != project
                or data.get('role') != role or data.get('email') != account_email(project, role)
                or not isinstance(data.get('password'), str) or len(data['password']) < 20):
            raise ValueError
    except (OSError, ValueError):
        raise AccountsError('CREDENTIALS_INVALID') from None
    return data


def read_beta_access(directory, project):
    """Zawartość beta-access.json albo None, gdy pliku nie ma."""
    path = Path(directory) / BETA_FILE
    if not path.exists() and not path.is_symlink():
        return None
    try:
        if path.is_symlink() or (path.stat().st_mode & 0o777) != 0o600:
            raise ValueError
        data = json.loads(path.read_text(encoding='utf-8'))
        if (data.get('schemaVersion') != BETA_SCHEMA_VERSION or data.get('project') != project
                or not isinstance(data.get('password'), str) or not isinstance(data.get('passwordHash'), str)):
            raise ValueError
    except (OSError, ValueError, AttributeError):
        raise AccountsError('BETA_FILE_INVALID') from None
    return data


def published_port(engine, ident, container_port):
    try:
        raw = seed.tool([engine, 'inspect', '--format', '{{json .NetworkSettings.Ports}}', ident])
    except seed.SeedError as error:
        raise AccountsError(str(error)) from None
    try:
        bindings = json.loads(raw or 'null') or {}
        port = str(bindings[f'{container_port}/tcp'][0]['HostPort'])
    except (ValueError, KeyError, IndexError, TypeError):
        raise AccountsError('PORT_NOT_PUBLISHED') from None
    if not re.fullmatch(r'\d{2,5}', port):
        raise AccountsError('PORT_NOT_PUBLISHED')
    return int(port)


class Http:
    """Minimalny klient HTTP bez podążania za przekierowaniami."""

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    def __init__(self):
        # Pusty ProxyHandler: hasła i ciasteczka idą wyłącznie na 127.0.0.1, nigdy przez proxy z otoczenia.
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), self._NoRedirect)

    def request(self, method, url, body=None, cookie=None):
        headers = {'Accept': 'application/json'}
        data = None
        if body is not None:
            data = json.dumps(body).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        if cookie:
            headers['Cookie'] = cookie
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self.opener.open(request, timeout=30) as response:
                return response.status, response.headers, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.headers, b''
        except (urllib.error.URLError, OSError):
            raise AccountsError('HTTP_UNAVAILABLE') from None


class Target:
    """Działający projekt Compose: kontenery, porty i odczyty bazy."""

    def __init__(self, engine, project, run=subprocess.run):
        self.engine, self.project, self.run = engine, project, run

    def discover(self):
        if not re.fullmatch(seed.PROJECT_PATTERN, self.project):
            raise AccountsError('PROJECT_INVALID')
        try:
            running = seed.tool([self.engine, 'ps', '-q', '--filter', f'label=com.docker.compose.project={self.project}'])
            if not running:
                raise AccountsError('PROJECT_NOT_RUNNING')
            self.postgres = seed.container(self.engine, self.project, 'postgres', True)
            seed.container(self.engine, self.project, 'next-to-you', True)
            ui = seed.container(self.engine, self.project, 'next-to-you-ui', True)
            mailhog = seed.container(self.engine, self.project, 'mailhog', False)
        except seed.SeedError as error:
            raise AccountsError(str(error) if str(error) in MESSAGES else 'PROJECT_NOT_RUNNING') from None
        self.ui = f'http://127.0.0.1:{published_port(self.engine, ui, 80)}'
        self.mailhog = f'http://127.0.0.1:{published_port(self.engine, mailhog, 8025)}'
        return self

    def state(self):
        """Zwraca (role w bazie, {email: (zweryfikowany, admin)})."""
        command = [self.engine, 'exec', '-i', self.postgres, 'psql', '-U', 'postgres', '-d', 'next_to_you', '-X', '-q',
                   '-A', '-t', '-v', 'ON_ERROR_STOP=1',
                   '-v', f'user_email={account_email(self.project, "USER")}',
                   '-v', f'admin_email={account_email(self.project, "ADMIN")}', '-f', '-']
        try:
            result = self.run(command, input=STATE_SQL, text=True, capture_output=True, timeout=60, check=False)
        except (OSError, subprocess.TimeoutExpired):
            raise AccountsError('DATABASE_QUERY_FAILED') from None
        if result.returncode:
            raise AccountsError('DATABASE_QUERY_FAILED')
        lines = result.stdout.strip().splitlines()
        roles = set(filter(None, (lines[0] if lines else '').split(',')))
        users = {}
        for line in lines[1:]:
            fields = line.split('|')
            if len(fields) != 3:
                raise AccountsError('DATABASE_QUERY_FAILED')
            email, verified, admin = fields
            if email in users:
                raise AccountsError('ACCOUNT_AMBIGUOUS')
            users[email] = (verified == 'true', admin == 'true')
        return roles, users


def mail_texts(item):
    """Treść wiadomości MailHog i jej części MIME; quoted-printable tylko według nagłówka."""
    parts = list((item.get('MIME') or {}).get('Parts') or []) or [item.get('Content') or {}]
    for part in parts:
        body = part.get('Body') or ''
        encoding = ' '.join((part.get('Headers') or {}).get('Content-Transfer-Encoding') or []).lower()
        if 'quoted-printable' in encoding:
            body = quopri.decodestring(body.encode('utf-8')).decode('utf-8', 'replace')
        elif 'base64' in encoding:
            try:
                body = base64.b64decode(body).decode('utf-8', 'replace')
            except ValueError:
                continue
        yield body


def session_cookie(headers):
    cookies = []
    for raw in headers.get_all('Set-Cookie') or []:
        jar = SimpleCookie()
        jar.load(raw)
        for name, morsel in jar.items():
            if morsel.value and morsel['max-age'] != '0':
                cookies.append((name, morsel))
    if not cookies:
        raise AccountsError('SESSION_COOKIE_MISSING')
    return cookies


def storage_state(cookies):
    """Stan sesji w formacie Playwright `storageState` dla obu nazw hosta lokalnego."""
    entries = []
    for name, morsel in cookies:
        same_site = (morsel['samesite'] or 'Lax').capitalize()
        expires = time.time() + int(morsel['max-age']) if morsel['max-age'] else -1
        for host in COOKIE_HOSTS:
            entries.append({'name': name, 'value': morsel.value, 'domain': host, 'path': morsel['path'] or '/',
                            'expires': expires, 'httpOnly': bool(morsel['httponly']), 'secure': bool(morsel['secure']),
                            'sameSite': same_site if same_site in ('Lax', 'Strict', 'None') else 'Lax'})
    return {'cookies': entries, 'origins': []}


def pass_beta_gate(http, ui, directory, project):
    """Ciasteczka bramki beta albo pusta lista, gdy stack jej nie ma. Hasło nie opuszcza tej funkcji."""
    status, _, body = http.request('GET', f'{ui}/ui/beta/session')
    if status != 200 or json.loads(body or b'{}').get('betaEnabled') is not True:
        return []
    data = read_beta_access(directory, project)
    if data is None:
        raise AccountsError('BETA_CREDENTIALS_MISSING')
    status, headers, _ = http.request('POST', f'{ui}/ui/beta/access', body={'password': data['password']})
    if status != 200:
        raise AccountsError('BETA_ACCESS_FAILED')
    return session_cookie(headers)


def cookie_header(cookies):
    return '; '.join(f'{name}={morsel.value}' for name, morsel in cookies)


class Accounts:
    def __init__(self, target, directory, http=None, sleep=time.sleep, grant=grant_admin.grant, key=None,
                 gate_cookies=()):
        self.target, self.directory = target, directory
        self.gate_cookies = list(gate_cookies)
        # Klucz kont leży w katalogu głównym, nad katalogiem projektu.
        self.key = key if key is not None else account_key(Path(directory).parent)
        self.http, self.sleep, self.grant = http or Http(), sleep, grant

    def confirmation_token(self, email):
        query = urllib.parse.urlencode({'kind': 'to', 'query': email, 'limit': 50})
        deadline = MAIL_WAIT_SECONDS
        while True:
            status, _, body = self.http.request('GET', f'{self.target.mailhog}/api/v2/search?{query}')
            if status != 200:
                raise AccountsError('MAILHOG_UNAVAILABLE')
            for item in json.loads(body or b'{}').get('items') or []:
                for text in mail_texts(item):
                    match = TOKEN_PATTERN.search(text.replace('&amp;', '&'))
                    if match:
                        return match.group(1)
            if deadline <= 0:
                raise AccountsError('CONFIRMATION_MAIL_MISSING')
            self.sleep(2)
            deadline -= 2

    def confirm(self, email):
        token = self.confirmation_token(email)
        status, _, _ = self.http.request('GET', f'{self.target.ui}/ui/auth/confirm?token={token}')
        if status not in (200, 302, 303):
            raise AccountsError('CONFIRMATION_FAILED')

    def signup(self, role, email, password):
        status, _, _ = self.http.request('POST', f'{self.target.ui}/ui/auth/signup', body={
            'firstName': 'Test', 'lastName': role.capitalize(), 'email': email,
            'password': password, 'matchingPassword': password})
        if status != 200:
            raise AccountsError('SIGNUP_FAILED')

    def login(self, email, password):
        status, headers, _ = self.http.request('POST', f'{self.target.ui}/ui/auth/login',
                                               body={'email': email, 'password': password})
        if status != 200:
            raise AccountsError('LOGIN_FAILED')
        return session_cookie(headers)

    def verify(self, role, cookies):
        header = cookie_header(list(cookies) + self.gate_cookies)
        status, _, body = self.http.request('GET', f'{self.target.ui}/ui/me', cookie=header)
        me = json.loads(body or b'{}') if status == 200 else None
        roles = me.get('roles') if isinstance(me, dict) else None
        if not isinstance(roles, list) or ('ROLE_ADMIN' in roles) != (role == 'ADMIN'):
            raise AccountsError('ROLE_CHECK_FAILED')
        status, _, _ = self.http.request('GET', f'{self.target.ui}/ui/v1/admin/moderation/reports', cookie=header)
        if status != (200 if role == 'ADMIN' else 403):
            raise AccountsError('MODERATION_ACCESS_UNEXPECTED')
        return status

    def classify(self, role, users):
        """Stan konta i pliku bez zmian; błąd dowolnej roli zatrzymuje polecenie przed mutacją."""
        email = account_email(self.target.project, role)
        credentials = read_credentials(self.directory / f'{role.lower()}.json', self.target.project, role)
        account = users.get(email)
        if role == 'USER' and account is not None and account[1]:
            raise AccountsError('USER_HAS_ADMIN_ROLE')
        return credentials, account

    def ensure(self, role, credentials, account):
        email = account_email(self.target.project, role)
        credentials_path = self.directory / f'{role.lower()}.json'
        state_path = self.directory / f'{role.lower()}.storage-state.json'
        password = derive_password(self.key, role)
        rewrite = credentials is None or credentials['password'] != password
        if rewrite:
            # Plik prywatny odtwarzany z klucza (usunięty katalog, plik sprzed wspólnych kont albo inny klucz).
            credentials = {'schemaVersion': SCHEMA_VERSION, 'project': self.target.project, 'role': role,
                           'email': email, 'password': password}
        if account is None:
            # Brak konta (świeży stack albo usunięte wolumeny): to samo hasło, stary stan sesji jest nieważny.
            if rewrite:
                write_private(credentials_path, credentials)
            state_path.unlink(missing_ok=True)
            self.signup(role, email, credentials['password'])
            verified, admin, outcome = False, False, 'created'
        else:
            verified, admin = account
            outcome = 'existing'
        if not verified:
            self.confirm(email)
        if role == 'ADMIN' and not admin:
            try:
                self.grant(argparse.Namespace(engine=self.target.engine, project=self.target.project, email=email))
            except grant_admin.GrantError as error:
                raise AccountsError(f'GRANT_{error}') from None
        try:
            cookies = self.login(email, credentials['password'])
        except AccountsError as error:
            if outcome == 'existing' and str(error) == 'LOGIN_FAILED':
                # Konto w bazie ma hasło z innego klucza: plik konta zostaje, nieważny stan sesji znika.
                state_path.unlink(missing_ok=True)
            raise
        if rewrite and outcome == 'existing':
            write_private(credentials_path, credentials)
        moderation = self.verify(role, cookies)
        write_private(state_path, storage_state(cookies + self.gate_cookies))
        return {'role': role, 'email': email, 'credentials': str(credentials_path), 'storageState': str(state_path),
                'state': outcome, 'moderationStatus': moderation}

    def ensure_all(self):
        roles, users = self.target.state()
        for role in ('ROLE_ADMIN', 'ROLE_USER'):
            if role not in roles:
                raise AccountsError(f'{role}_MISSING')
        planned = {role: self.classify(role, users) for role in ROLES}
        return [self.ensure(role, *planned[role]) for role in ROLES]


def run(args, run_process=subprocess.run, http=None):
    target = Target(args.engine, args.project, run=run_process).discover()
    directory = private_dir(args.dir or default_root(), args.project)
    # Sprawdzenie dostępności API MailHog przed jakąkolwiek zmianą w bazie.
    client = http or Http()
    try:
        status, _, _ = client.request('GET', f'{target.mailhog}/api/v2/messages?limit=1')
    except AccountsError:
        status = None
    if status != 200:
        raise AccountsError('MAILHOG_UNAVAILABLE')
    with open(directory / '.lock', 'w', encoding='utf-8') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise AccountsError('LOCKED') from None
        gate = pass_beta_gate(client, target.ui, directory, args.project)
        accounts = Accounts(target, directory, http=client, gate_cookies=gate).ensure_all()
    return {'status': 'READY', 'project': args.project, 'directory': str(directory), 'accounts': accounts}


def message(code):
    if code.startswith('GRANT_'):
        return 'Nadanie roli ADMIN nie powiodło się; rola nie została nadana częściowo.'
    return MESSAGES.get(code, 'Nieznany błąd.')


def blocked(code):
    print(json.dumps({'status': 'BLOCKED', 'reason': code, 'message': message(code)}, ensure_ascii=False))
    return 2


def main(argv=None):
    args = parse(argv)
    try:
        result = run(args)
    except AccountsError as error:
        return blocked(str(error))
    except (seed.SeedError, ValueError, OSError):
        # Nieprzewidziany błąd: stały kod bez tracebacku i bez danych wejściowych.
        return blocked('UNEXPECTED')
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main())
