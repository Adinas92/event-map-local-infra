#!/usr/bin/env python3
"""Admission rules for local stack starts: free engine memory and the number of running stacks.

The gate is evaluated by the head of the stack queue (see stack_lock.py) while it holds the
stack lock. It reads only Compose labels and memory counters from the container engine; it never
reads container environments, mounts or secrets. Only the docker engine is measured. For another
engine, or when the engine cannot be read, the check is skipped with a message instead of blocking.
"""
import os
from pathlib import Path
import re
import subprocess
import sys

MIN_FREE_KEY = 'EVENT_MAP_STACK_MIN_FREE_MEMORY_GIB'
MAX_FULL_KEY = 'EVENT_MAP_STACK_MAX_FULL'
DEFAULT_MIN_FREE_GIB = '3'
DEFAULT_MAX_FULL = '3'
GIB = 1024 ** 3
PROJECT_LABEL = 'com.docker.compose.project'
SERVICE_LABEL = 'com.docker.compose.service'
# A stack is a Compose project that runs the backend or the AI service; infrastructure-only projects do not count.
STACK_SERVICES = frozenset({'next-to-you', 'event-ai'})
FULL_WEIGHT = 1.0
NO_AI_WEIGHT = 0.5
QUERY_TIMEOUT_SECONDS = 30
DEFAULT_PROJECT = 'event-map-local'
UNITS = {'B': 1, 'kB': 1000, 'KB': 1000, 'MB': 1000 ** 2, 'GB': 1000 ** 3, 'TB': 1000 ** 4,
         'KiB': 1024, 'MiB': 1024 ** 2, 'GiB': 1024 ** 3, 'TiB': 1024 ** 4}

# Compose subcommands that only read state or release resources never wait in the queue.
FREE_SUBCOMMANDS = frozenset({'stop', 'down', 'kill', 'rm', 'ps', 'ls', 'logs', 'top', 'images', 'port', 'stats',
                              'config', 'version', 'events', 'pause', 'unpause', 'wait', 'attach'})
# Subcommands that start containers or build images also need free memory.
START_SUBCOMMANDS = frozenset({'up', 'build', 'run', 'start', 'restart', 'create', 'watch', 'scale'})
# Global Compose options that take a separate value (as in bin/compose).
OPTIONS_WITH_VALUE = frozenset({'-f', '--file', '-p', '--project-name', '--profile', '--env-file',
                                '--project-directory', '--parallel', '--progress', '--ansi'})


class GateConfigError(ValueError):
    """An invalid threshold or limit setting."""


class EngineUnreadable(Exception):
    """The container engine did not answer a read-only query."""


def parse_size(text):
    """Bytes from an engine size such as '512MiB', '1.5GiB' or '0B'."""
    match = re.fullmatch(r'\s*([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]+)\s*', text)
    if not match or match.group(2) not in UNITS:
        raise ValueError('unrecognized size')
    return int(float(match.group(1)) * UNITS[match.group(2)])


def settings(env):
    """(minimum free bytes, maximum full stacks); 0 disables the matching check."""
    min_free = env.get(MIN_FREE_KEY, DEFAULT_MIN_FREE_GIB).strip()
    max_full = env.get(MAX_FULL_KEY, DEFAULT_MAX_FULL).strip()
    if not re.fullmatch(r'[0-9]+(\.[0-9]+)?', min_free):
        raise GateConfigError(f'{MIN_FREE_KEY} must be a number of GiB')
    if not re.fullmatch(r'[0-9]+', max_full):
        raise GateConfigError(f'{MAX_FULL_KEY} must be a whole number')
    return int(float(min_free) * GIB), int(max_full)


def parse_compose(args):
    """(subcommand or None, project or None) from the arguments after `compose`."""
    project = None
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in OPTIONS_WITH_VALUE:
            if arg in ('-p', '--project-name') and index + 1 < len(args):
                project = args[index + 1]
            index += 2
        elif arg.startswith('--project-name='):
            project = arg.split('=', 1)[1]
            index += 1
        elif arg.startswith('-p') and not arg.startswith('--') and len(arg) > 2:
            project = arg[2:]
            index += 1
        elif arg.startswith('-'):
            index += 1
        else:
            return arg, project
    return None, project


def compose_kind(command):
    """('free'|'start'|'queue', project or None) for `<engine> compose <args>`."""
    if len(command) < 2 or command[1] != 'compose':
        return 'queue', None
    subcommand, project = parse_compose(command[2:])
    if subcommand is None or subcommand in FREE_SUBCOMMANDS:
        return 'free', project
    return ('start' if subcommand in START_SUBCOMMANDS else 'queue'), project


def default_project(env=None, repo_dir=None):
    """Project name as bin/local-up resolves it: COMPOSE_PROJECT_NAME in the process, then .env, then the default."""
    env = os.environ if env is None else env
    if env.get('COMPOSE_PROJECT_NAME'):
        return env['COMPOSE_PROJECT_NAME']
    env_file = Path(env.get('EVENT_MAP_ENV_FILE') or (repo_dir or Path(__file__).resolve().parent.parent) / '.env')
    try:
        lines = [line for line in env_file.read_text().splitlines() if line.startswith('COMPOSE_PROJECT_NAME=')]
    except OSError:
        lines = []
    # Same rule as bin/local-up: the last line, quotes removed.
    value = lines[-1].split('=', 1)[1].replace('"', '').replace("'", '') if lines else ''
    if value:
        return value
    return DEFAULT_PROJECT


def engine_query(argv):
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=QUERY_TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.SubprocessError):
        raise EngineUnreadable() from None
    if result.returncode:
        raise EngineUnreadable()
    return result.stdout


def free_memory(engine, query):
    """(free bytes, total bytes): engine MemTotal minus the use of all running containers."""
    try:
        total = int(query([engine, 'info', '--format', '{{.MemTotal}}']).strip())
        used = sum(parse_size(line.split('/')[0]) for line in
                   query([engine, 'stats', '--no-stream', '--format', '{{.MemUsage}}']).splitlines() if line.strip())
    except ValueError:
        raise EngineUnreadable() from None
    return total - used, total


def running_stacks(engine, query):
    """{project: set of running services} from Compose labels."""
    template = '{{.Label "' + PROJECT_LABEL + '"}}\t{{.Label "' + SERVICE_LABEL + '"}}'
    projects = {}
    for line in query([engine, 'ps', '--format', template]).splitlines():
        project, _, service = line.partition('\t')
        if project.strip():
            projects.setdefault(project.strip(), set()).add(service.strip())
    return projects


def stack_weight(services):
    """1 for a full stack (runs event-ai), 0.5 for a stack without it, None for a project that is no stack."""
    if 'event-ai' in services:
        return FULL_WEIGHT
    return NO_AI_WEIGHT if 'next-to-you' in services else None


def printable(name):
    return re.sub(r'[^A-Za-z0-9_.-]', '?', name)[:64]


class StartGate:
    """Callable returning None when a start is admitted, else the reason it has to wait."""

    def __init__(self, engine, project, ai_mode='live', env=None, query=engine_query, log=None):
        self.engine = engine
        self.project = project
        self.weight = NO_AI_WEIGHT if ai_mode == 'off' else FULL_WEIGHT
        self.min_free, self.max_full = settings(os.environ if env is None else env)
        self.query = query
        self.log = log or (lambda text: print(text, file=sys.stderr, flush=True))
        self.noted = False

    def skip(self, why):
        if not self.noted:
            self.noted = True
            self.log(f'Resource check skipped: {why}.')
        return None

    def exempt(self):
        """True when the start needs no resources: checks are off, or the project already runs as a stack."""
        if not self.min_free and not self.max_full:
            return True
        if self.engine != 'docker':
            return True
        try:
            return stack_weight(running_stacks(self.engine, self.query).get(self.project, ())) is not None
        except EngineUnreadable:
            return True

    def __call__(self):
        if not self.min_free and not self.max_full:
            return None
        if self.engine != 'docker':
            return self.skip(f'the {printable(self.engine)} engine is not measured, only docker')
        try:
            stacks = running_stacks(self.engine, self.query)
            if stack_weight(stacks.get(self.project, ())) is not None:
                # A restart or rebuild of a stack that already runs does not add a stack and its memory is in use.
                return None
            reason = self.limit_reason(stacks) if self.max_full else None
            if reason is None and self.min_free:
                free, total = free_memory(self.engine, self.query)
                if free < self.min_free:
                    reason = (f'not enough free engine memory: {free / GIB:.1f} GiB free of {total / GIB:.1f} GiB, '
                              f'{self.min_free / GIB:.1f} GiB required ({MIN_FREE_KEY})')
            return reason
        except EngineUnreadable:
            return self.skip('the container engine could not be read')

    def limit_reason(self, stacks):
        running = {name: stack_weight(services) for name, services in sorted(stacks.items())}
        running = {name: weight for name, weight in running.items() if weight is not None}
        if sum(running.values()) + self.weight <= self.max_full:
            return None
        listing = ', '.join(f'{printable(name)} ({"full" if weight == FULL_WEIGHT else "no event-ai"})'
                            for name, weight in running.items())
        return (f'stack limit reached: running {listing}; starting {printable(self.project)} would exceed '
                f'{MAX_FULL_KEY}={self.max_full} (full stack counts 1, stack without event-ai counts 0.5)')
