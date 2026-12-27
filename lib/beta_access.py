"""Prywatny dostęp do bramki beta stacku jak DEV (tylko local).

Hasło i sekret cookie są wyliczane (HMAC-SHA256) z tego samego klucza lokalnego co konta
testowe (`local_accounts.account_key`), więc są powtarzalne. Backend wymaga hasha BCrypt;
liczy go `htpasswd` z pakietu Apache (hasło idzie przez stdin) i hash zostaje zapisany, więc
kolejne wywołania `bin/compose` nie zmieniają konfiguracji działającego backendu.

Pliki w `<katalog kont testowych>/<projekt>/` (katalogi 0700, pliki 0600):
  beta-access.json                        schemaVersion, project, password, passwordHash
  beta-configtree/beta.access.password-hash
  beta-configtree/beta.access.cookie-secret
Katalog `beta-configtree` Compose montuje w backendzie tylko do odczytu. Żadna wartość nie
trafia na stdout, do logów, `.env` ani repozytorium.
"""
import argparse
import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import local_accounts as accounts
import synthetic_seed as seed

CONFIGTREE = 'beta-configtree'
HASH_FILE = 'beta.access.password-hash'
SECRET_FILE = 'beta.access.cookie-secret' # pragma: allowlist secret -- property file name, not a value
PASSWORD_LABEL = b'event-map-beta-access/v1/password'
COOKIE_LABEL = b'event-map-beta-access/v1/cookie-secret'
# Ten sam kształt, którego wymaga BetaProperties w next-to-you.
BCRYPT_HASH = re.compile(r'\$2[aby]\$\d{2}\$[./A-Za-z0-9]{53}')

MESSAGES = {
    'HTPASSWD_UNAVAILABLE': 'Brak polecenia htpasswd (macOS ma je w systemie; Linux: pakiet apache2-utils albo httpd-tools).', # pragma: allowlist secret -- error message
    'HASH_FAILED': 'htpasswd nie zwrócił hasha BCrypt.',
}


def default_hasher(password):
    """Hash BCrypt hasła; hasło wyłącznie przez stdin, wyjście narzędzia nigdy nie jest wypisywane."""
    tool = shutil.which('htpasswd') or shutil.which('htpasswd', path='/usr/sbin:/usr/bin')
    if not tool:
        raise accounts.AccountsError('HTPASSWD_UNAVAILABLE')
    try:
        result = subprocess.run([tool, '-niBC', '10', 'beta'], input=password + '\n', text=True,
                                capture_output=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise accounts.AccountsError('HASH_FAILED') from None
    value = result.stdout.strip().partition(':')[2]
    if result.returncode or not BCRYPT_HASH.fullmatch(value):
        raise accounts.AccountsError('HASH_FAILED')
    return value


def derive(key, label):
    return hmac.new(key, label, hashlib.sha256).hexdigest()


def write_value(path, value):
    """Atomowy zapis 0600; niezmieniona wartość nie jest przepisywana."""
    if path.is_file() and not path.is_symlink() and path.read_text(encoding='utf-8') == value:
        os.chmod(path, 0o600)
        return
    temporary = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    temporary.unlink(missing_ok=True)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as handle:
            handle.write(value)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def project_dir(project, root=None):
    """Ścieżka katalogu projektu bez tworzenia czegokolwiek."""
    if not re.fullmatch(seed.PROJECT_PATTERN, project):
        raise accounts.AccountsError('PROJECT_INVALID')
    return Path(root or accounts.default_root()).expanduser().resolve() / project


def ensure(project, root=None, hasher=default_hasher):
    """Tworzy albo odtwarza pliki dostępu beta projektu; zwraca katalog projektu."""
    project_dir(project, root)
    root = root or accounts.default_root()
    directory = accounts.private_dir(root, project)
    key = accounts.account_key(directory.parent)
    password = derive(key, PASSWORD_LABEL)[:accounts.PASSWORD_LENGTH]
    data = accounts.read_beta_access(directory, project)
    if data is None or data['password'] != password or not BCRYPT_HASH.fullmatch(data['passwordHash']):
        data = {'schemaVersion': accounts.BETA_SCHEMA_VERSION, 'project': project, 'password': password,
                'passwordHash': hasher(password)}
        accounts.write_private(directory / accounts.BETA_FILE, data)
    tree = directory / CONFIGTREE
    tree.mkdir(exist_ok=True, mode=0o700)
    os.chmod(tree, 0o700)
    write_value(tree / HASH_FILE, data['passwordHash'])
    write_value(tree / SECRET_FILE, derive(key, COOKIE_LABEL))
    return directory


def main(argv=None):
    parser = argparse.ArgumentParser(description='Prywatny dostęp beta lokalnego stacku jak DEV.')
    parser.add_argument('action', choices=['ensure', 'path'],
                        help='ensure tworzy pliki; path tylko wypisuje katalog configtree')
    parser.add_argument('--project', default=os.environ.get('COMPOSE_PROJECT_NAME', 'event-map-local'))
    args = parser.parse_args(argv)
    try:
        directory = ensure(args.project) if args.action == 'ensure' else project_dir(args.project)
    except accounts.AccountsError as error:
        code = str(error)
        print(f'BLOCKED: dostęp beta: {code}: {MESSAGES.get(code) or accounts.MESSAGES.get(code, "")}', file=sys.stderr)
        return 2
    except OSError:
        print('BLOCKED: dostęp beta: nie można zapisać plików w prywatnym katalogu kont testowych.', file=sys.stderr)
        return 2
    print(directory / CONFIGTREE)
    return 0


if __name__ == '__main__':
    sys.exit(main())
