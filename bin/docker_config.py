#!/usr/bin/env python3
"""Docker CLI configuration for stack operations without a credential helper.

Docker Desktop sets "credsStore": "desktop". Every image metadata lookup in a
build then starts docker-credential-desktop, which can hang (for example in a
session without access to the login keychain) and make the build fail with
DeadlineExceeded. The stack builds only from public images, so stack
operations use a private DOCKER_CONFIG that keeps the context, CLI plugins and
buildx state of the user's configuration but has no credsStore, credHelpers or
stored auths. Pulls are anonymous.

EVENT_MAP_DOCKER_CREDENTIALS=user keeps the user's own configuration, e.g. for
a private registry or when anonymous Docker Hub pull limits are reached.

Prints the directory to use as DOCKER_CONFIG. Never reads or prints secrets
beyond loading config.json, from which only non-credential keys are copied.
"""
import json
import os
from pathlib import Path
import stat
import sys
import tempfile

MODE_KEY = 'EVENT_MAP_DOCKER_CREDENTIALS'
MARKER = '.event-map-docker-config'
# Keys copied from the user's config.json. Everything else, notably credsStore,
# credHelpers, auths and CLI hooks, stays out.
KEPT_KEYS = ('currentContext', 'proxies')
# State shared with the user's configuration through symlinks.
SHARED_DIRS = ('contexts', 'buildx')


def user_config_dir():
    value = os.environ.get('DOCKER_CONFIG')
    return Path(value) if value else Path.home() / '.docker'


def stack_config_dir():
    cache = os.environ.get('XDG_CACHE_HOME') or str(Path.home() / '.cache')
    return Path(cache) / 'event-map' / 'docker-config'


def mode():
    value = os.environ.get(MODE_KEY, 'none')
    if value not in ('none', 'user'):
        raise ValueError(f'{MODE_KEY}: allowed values are none or user')
    return value


def stack_config(user_config, source):
    config = {key: user_config[key] for key in KEPT_KEYS if key in user_config}
    extra = [str(Path(path)) for path in user_config.get('cliPluginsExtraDirs', [])]
    config['cliPluginsExtraDirs'] = [str(source / 'cli-plugins'), *extra]
    return config


def ensure_private_dir(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError('invalid stack Docker config directory')
    os.chmod(path, 0o700)


def prepare(source, target):
    if (source / MARKER).exists():
        # Already the stack configuration (nested call); keep it.
        return source
    config_file = source / 'config.json'
    user_config = json.loads(config_file.read_text()) if config_file.is_file() else {}
    if not isinstance(user_config, dict):
        raise ValueError('invalid Docker config.json')
    ensure_private_dir(target)
    for name in SHARED_DIRS:
        link, real = target / name, source / name
        if link.is_symlink() and Path(os.readlink(link)) == real:
            continue
        if link.is_symlink() or link.exists():
            if not link.is_symlink():
                raise ValueError(f'unexpected {name} in stack Docker config directory')
            link.unlink()
        if real.exists():
            try:
                link.symlink_to(real)
            except FileExistsError:
                # A concurrent checkout created the same link first.
                if not (link.is_symlink() and Path(os.readlink(link)) == real):
                    raise
    (target / MARKER).write_text('managed by event-map-local-infra bin/docker_config.py\n')
    descriptor, temporary = tempfile.mkstemp(dir=target, prefix='.config-')
    with os.fdopen(descriptor, 'w') as handle:
        json.dump(stack_config(user_config, source), handle, indent=2)
    os.replace(temporary, target / 'config.json')
    return target


def main():
    try:
        if mode() == 'user':
            print(user_config_dir())
            return 0
        print(prepare(user_config_dir(), stack_config_dir()))
        return 0
    except (OSError, ValueError) as error:
        print(f'BLOCKED: stack Docker config: {error}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
