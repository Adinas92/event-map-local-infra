"""Nadanie roli ADMIN istniejącemu kontu w bazie lokalnego projektu Compose.

Konto zakłada UI albo API (hasło nie trafia do repo); ta komenda tylko dopisuje rolę
`ROLE_ADMIN` w bazie `next_to_you` wskazanego projektu `event-map-*`. Brak konta albo
niejednoznaczny adres kończy się kodem błędu bez zmian w bazie. Ponowne wywołanie
nie zmienia stanu. Po nadaniu roli zaloguj się ponownie, żeby sesja miała nową rolę.
"""
import argparse
import json
import os
import re
import subprocess
import sys

import synthetic_seed as seed

EMAIL_PATTERN = r'[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,24}'
KNOWN_ERRORS = ('USER_NOT_FOUND', 'USER_AMBIGUOUS', 'UNEXPECTED_DATABASE', 'SCHEMA_MISSING')

# Adres trafia do SQL wyłącznie jako zmienna psql (:'email'), nigdy przez sklejanie tekstu.
GRANT_SQL = r"""
SELECT set_config('event_map.grant_admin_email', :'email', true) \g /dev/null
DO $$
DECLARE
    target text := lower(current_setting('event_map.grant_admin_email'));
    found integer;
BEGIN
    IF current_database() <> 'next_to_you' THEN
        RAISE EXCEPTION 'GRANT_ADMIN_UNEXPECTED_DATABASE';
    END IF;
    IF to_regclass('public.users') IS NULL OR to_regclass('public.role') IS NULL
            OR to_regclass('public.user_role') IS NULL OR to_regclass('public.role_id_sequence') IS NULL THEN
        RAISE EXCEPTION 'GRANT_ADMIN_SCHEMA_MISSING';
    END IF;
    SELECT count(*) INTO found FROM users WHERE lower(email) = target;
    IF found = 0 THEN
        RAISE EXCEPTION 'GRANT_ADMIN_USER_NOT_FOUND';
    ELSIF found > 1 THEN
        RAISE EXCEPTION 'GRANT_ADMIN_USER_AMBIGUOUS';
    END IF;
    LOCK TABLE role IN SHARE ROW EXCLUSIVE MODE;
    -- Rola zwykle istnieje dzięki reference-seed; brakującą tworzy z sekwencji backendu,
    -- wyrównanej jak w seedzie, gdy jest za najwyższym role.id (np. po ręcznym MAX(id)+1).
    IF (SELECT max(id) FROM role) >= (SELECT CASE WHEN is_called THEN last_value + 1 ELSE last_value END
                                      FROM role_id_sequence) THEN
        PERFORM setval('role_id_sequence', (SELECT max(id) FROM role));
    END IF;
    INSERT INTO role (id, name)
    SELECT nextval('role_id_sequence'), 'ROLE_ADMIN'
    WHERE NOT EXISTS (SELECT 1 FROM role WHERE name = 'ROLE_ADMIN');
    INSERT INTO user_role (user_id, role_id)
    SELECT u.id, r.id FROM users u, role r
    WHERE lower(u.email) = target AND r.name = 'ROLE_ADMIN'
    ON CONFLICT DO NOTHING;
END $$;
SELECT count(*) FROM user_role ur JOIN users u ON u.id = ur.user_id JOIN role r ON r.id = ur.role_id
WHERE lower(u.email) = lower(:'email') AND r.name = 'ROLE_ADMIN';
"""


class GrantError(Exception):
    """Bezpieczny kod błędu; bez surowego stderr narzędzi."""


def parse(argv):
    parser = argparse.ArgumentParser(description='Nadaje rolę ADMIN istniejącemu kontu w lokalnym projekcie Compose.')
    parser.add_argument('--engine', choices=['docker', 'podman'], default=os.environ.get('CONTAINER_ENGINE', 'docker'))
    parser.add_argument('--project', default=os.environ.get('COMPOSE_PROJECT_NAME', 'event-map-local'))
    parser.add_argument('--email', required=True)
    return parser.parse_args(argv)


def validate(args):
    if not re.fullmatch(seed.PROJECT_PATTERN, args.project):
        raise GrantError('PROJECT_INVALID')
    if not re.fullmatch(EMAIL_PATTERN, args.email):
        raise GrantError('EMAIL_INVALID')


def error_code(stderr):
    for code in KNOWN_ERRORS:
        if f'GRANT_ADMIN_{code}' in stderr:
            return code
    return 'GRANT_FAILED'


def grant(args, run=subprocess.run):
    validate(args)
    try:
        postgres = seed.container(args.engine, args.project, 'postgres', True)
    except seed.SeedError as error:
        raise GrantError(str(error)) from None
    command = [args.engine, 'exec', '-i', postgres, 'psql', '-U', 'postgres', '-d', 'next_to_you', '-X', '-q', '-A',
               '-t', '-v', 'ON_ERROR_STOP=1', '-v', f'email={args.email}', '--single-transaction', '-f', '-']
    try:
        result = run(command, input=GRANT_SQL, text=True, capture_output=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise GrantError('ENGINE_OR_TOOL_UNAVAILABLE') from None
    if result.returncode:
        raise GrantError(error_code(result.stderr or ''))
    if result.stdout.strip().splitlines()[-1:] != ['1']:
        raise GrantError('GRANT_NOT_VERIFIED')
    return {'status': 'GRANTED', 'project': args.project, 'role': 'ROLE_ADMIN',
            'next': 'zaloguj się ponownie, żeby sesja miała rolę ADMIN'}


def main(argv=None):
    args = parse(argv)
    try:
        result = grant(args)
    except GrantError as error:
        print(json.dumps({'status': 'BLOCKED', 'reason': str(error)}))
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
