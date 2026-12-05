#!/usr/bin/env python3
"""Serialize local stack operations and test runs across workspace checkouts.

Operations that start or build a stack wait in a FIFO queue and take the stack lock one at a time.
Each waiter owns a ticket file in the queue directory next to the lock; the ticket's flock marks it
alive, so a killed waiter leaves no stale place. Only the head of the queue tries the lock (and the
resource gate from stack_gate.py), so the longest-waiting operation enters first. Operations that
only read or release resources (`compose stop|down|ps|logs`) skip the queue.

Only the supervising process (this module's holder) keeps the flock descriptor.
Children never inherit it: a hung or orphaned grandchild, e.g. a Docker
credential helper started by buildkit, cannot keep the stack locked after the
operation ends. Nested operations started by the holder's descendants rejoin
the lock through a random token kept in the environment and in the lock file.
"""
from contextlib import contextmanager
import errno
import fcntl
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import time

import stack_gate

KEY = 'EVENT_MAP_STACK_LOCK_TOKEN'
# Tests point this at a private directory so they never contend with the host lock held by other checkouts.
DIR_KEY = 'EVENT_MAP_STACK_LOCK_DIR'
# Optional wait for a busy lock, in whole seconds; 0 (default) fails at once with BLOCKED.
WAIT_KEY = 'EVENT_MAP_STACK_LOCK_WAIT'
HELPER_PREFIX = 'docker-credential-'
QUEUE_DIR = 'queue'
SEQ_FILE = 'queue.seq'
TICKET_PATTERN = re.compile(r'[0-9]{16}-[0-9]+')
# Content of a ticket whose start is waiting for memory or a free place among the running stacks.
GATED = b'gated'
OPEN = b'open '
BUSY = 'local stack is busy.'
POLL_SECONDS = 1.0
# The resource gate runs docker commands, so the head of the queue re-evaluates it at most this often.
GATE_SECONDS = 5.0
REPORT_SECONDS = 60.0
# Bound at import: waiting here must not depend on tests that replace time.monotonic for other code.
monotonic = time.monotonic


class UsageError(ValueError):
    """Invalid command line or setting; the message is safe to print."""


class StackBusy(BlockingIOError):
    """The stack is not available; `reason` says why and `busy` whether another operation holds the lock."""

    def __init__(self, reason=BUSY, busy=True):
        super().__init__(reason)
        self.reason = reason
        self.busy = busy


def default_lock_dir():
    return Path('/tmp').resolve() / ('event-map-stack-lock-' + str(os.getuid()))


def lock_dir():
    override = os.environ.get(DIR_KEY)
    if override is None:
        return default_lock_dir()
    if not os.path.isabs(override):
        raise ValueError('stack lock directory override must be absolute')
    return Path(override)


def _private_dir(path):
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError('invalid stack lock directory')
    return path


def lock_path():
    return _private_dir(lock_dir()) / 'stack.lock'


def _open_private_file(path, flags=os.O_CREAT | os.O_RDWR):
    # os.open descriptors are non-inheritable (PEP 446); nothing below makes them inheritable.
    fd = os.open(path, flags | os.O_NOFOLLOW, 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
        os.close(fd)
        raise ValueError('invalid stack lock file')
    return fd


def _open_lock():
    return _open_private_file(lock_path())


def _try_lock(fd):
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError as error:
        if error.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
            return False
        raise


def held_by_ancestor():
    """True when the environment token names the live holder of this lock.

    The token is random, lives only in the holder's descendants' environment and
    in the 0600 lock file, and counts only while the lock is actually held.
    """
    token = os.environ.get(KEY)
    if not token:
        return False
    fd = _open_lock()
    try:
        if _try_lock(fd):
            # Nobody holds the lock: the token is stale. Drop the probe lock at once.
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        return secrets.compare_digest(os.pread(fd, 256, 0).decode('ascii', 'replace').strip(), token)
    finally:
        os.close(fd)


@contextmanager
def _queue_guard():
    """Short exclusive section around the ticket counter and the queue scan; closing releases it."""
    fd = _open_private_file(lock_path().parent / SEQ_FILE)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield fd
    finally:
        os.close(fd)


def _queue_path():
    return _private_dir(lock_path().parent / QUEUE_DIR)


def _enqueue():
    """Take the next place in the queue: (ticket name, descriptor whose flock keeps the ticket alive)."""
    queue = _queue_path()
    with _queue_guard() as guard:
        raw = os.pread(guard, 32, 0).decode('ascii', 'replace').strip()
        number = int(raw) + 1 if raw.isdigit() else 1
        os.ftruncate(guard, 0)
        os.pwrite(guard, str(number).encode('ascii'), 0)
        name = f'{number:016d}-{os.getpid()}'
        fd = _open_private_file(queue / name, os.O_CREAT | os.O_EXCL | os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            (queue / name).unlink(missing_ok=True)
            raise
    return name, fd


def _ticket_state(path):
    """None for a dead ticket, else its content (GATED while its start waits for resources)."""
    try:
        fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        if _try_lock(fd):
            return None
        return os.pread(fd, 16, 0)
    finally:
        os.close(fd)


def _tickets_ahead(name):
    """States of the live tickets before `name`; tickets of dead waiters are removed on the way."""
    queue = _queue_path()
    ahead = []
    with _queue_guard():
        for entry in sorted(item for item in os.listdir(queue) if TICKET_PATTERN.fullmatch(item)):
            if entry == name:
                return ahead
            state = _ticket_state(queue / entry)
            if state is None:
                (queue / entry).unlink(missing_ok=True)
            else:
                ahead.append(state)
    raise ValueError('stack queue ticket is missing')


def _mark_ticket(fd, gated):
    # Fixed width, written in place: a reader never sees a half-written mark.
    os.pwrite(fd, GATED if gated else OPEN, 0)


def _leave_queue(ticket):
    name, fd = ticket
    try:
        (_queue_path() / name).unlink(missing_ok=True)
    except (OSError, ValueError):
        pass
    os.close(fd)


def _wait_for_turn(fd, ticket, wait, gate):
    """Return holding the stack lock once this ticket is first, the lock is free and the gate admits the start.

    The head measures the gate without holding the stack lock, so a start that waits for resources never keeps
    the lock from operations that need none. It marks its ticket: operations behind it that need no resources,
    or whose project already runs, do not wait for it. A pass measured before the lock was free is measured again
    once the lock is taken.
    """
    name, ticket_fd = ticket
    deadline = monotonic() + wait if wait > 0 else None
    next_gate = 0.0
    passed_at = None
    reason = BUSY
    busy = True
    reported = None
    reported_at = 0.0
    exempt = None
    while True:
        now = monotonic()
        states = _tickets_ahead(name)
        if GATED in states and gate is not None:
            if exempt is None or now >= exempt[1]:
                exempt = (gate.exempt(), now + GATE_SECONDS)
            skip_gated = exempt[0]
        else:
            skip_gated = gate is None
        ahead = len([state for state in states if not (skip_gated and state == GATED)])
        check_gate = gate is not None and not skip_gated
        if ahead:
            reason, busy = f'local stack is busy ({ahead} operation(s) queued ahead).', True
        else:
            measured = False
            if check_gate and passed_at is None and now >= next_gate:
                reason = gate()
                next_gate = monotonic() + GATE_SECONDS
                passed_at = monotonic() if reason is None else None
                measured = passed_at is not None
                _mark_ticket(ticket_fd, reason is not None)
                busy = False
            if check_gate and passed_at is None:
                pass  # waiting for resources: keep the last reason until the next measurement
            elif _try_lock(fd):
                # A pass measured in an earlier iteration may predate the start of the operation that held the lock.
                reason = gate() if gate is not None and not (check_gate and measured) else None
                if reason is None:
                    return
                busy = False
                passed_at = None
                next_gate = monotonic() + GATE_SECONDS
                if check_gate:
                    _mark_ticket(ticket_fd, True)
                fcntl.flock(fd, fcntl.LOCK_UN)
            else:
                reason, busy = BUSY, True
        if deadline is None or now >= deadline:
            raise StackBusy(reason, busy)
        if reason != reported or now - reported_at >= REPORT_SECONDS:
            reported, reported_at = reason, now
            print(f'Waiting for the local stack: {reason}', file=sys.stderr, flush=True)
        time.sleep(POLL_SECONDS)


@contextmanager
def stack_lock(wait=0, gate=None):
    """Hold the stack lock after waiting in the FIFO queue; `gate()` returns None to admit or a reason to wait."""
    if held_by_ancestor():
        yield None
        return
    previous = os.environ.get(KEY)
    fd = _open_lock()
    ticket = None
    acquired = False
    try:
        ticket = _enqueue()
        _wait_for_turn(fd, ticket, wait, gate)
        acquired = True
        _leave_queue(ticket)
        ticket = None
        token = secrets.token_hex(16)
        os.ftruncate(fd, 0)
        os.pwrite(fd, token.encode('ascii'), 0)
        os.environ[KEY] = token
        yield fd
    finally:
        if previous is None:
            os.environ.pop(KEY, None)
        else:
            os.environ[KEY] = previous
        if ticket is not None:
            _leave_queue(ticket)
        if acquired:
            # Clear the token so a leftover descendant cannot rejoin the next holder's lock.
            os.ftruncate(fd, 0)
        os.close(fd)


def parse_ps_line(line):
    """(ppid, uid, program basename) from a `ps -o ppid=,uid=,args=` line.

    The program name comes from the first word of args, not from comm: Linux
    truncates comm to 15 characters, which would hide the docker-credential- prefix.
    Only that first word is kept; the remaining arguments are never used or printed.
    """
    parts = line.strip().split(None, 2)
    if len(parts) != 3 or not parts[0].isdigit() or not parts[1].isdigit():
        return None
    return int(parts[0]), int(parts[1]), os.path.basename(parts[2].split()[0])


def _process_info(pid):
    """(ppid, uid, program basename), or None when the process is gone."""
    result = subprocess.run(['ps', '-o', 'ppid=,uid=,args=', '-p', str(pid)],
                            capture_output=True, text=True, check=False)
    return None if result.returncode else parse_ps_line(result.stdout)


def _holder_pids(path):
    if shutil.which('lsof'):
        result = subprocess.run(['lsof', '-t', '--', str(path)], capture_output=True, text=True, check=False)
        return sorted({int(line) for line in result.stdout.split() if line.isdigit()})
    pids = set()
    if not os.path.exists(path):
        return []
    target = os.stat(path)
    for fd_dir in Path('/proc').glob('[0-9]*/fd'):
        try:
            for entry in fd_dir.iterdir():
                info = os.stat(entry)
                if (info.st_dev, info.st_ino) == (target.st_dev, target.st_ino):
                    pids.add(int(fd_dir.parent.name))
        except OSError:
            continue
    return sorted(pids)


def lock_holders(path=None):
    """Processes with an open descriptor on the lock file: dicts with pid, ppid, uid, name."""
    path = path or lock_path()
    holders = []
    for pid in _holder_pids(path):
        if pid == os.getpid():
            continue
        info = _process_info(pid)
        if info is not None:
            holders.append({'pid': pid, 'ppid': info[0], 'uid': info[1], 'name': info[2]})
    return holders


def is_orphaned_helper(holder, uid=None):
    """Only an orphaned (PPID 1) Docker credential helper of this user is safe to stop."""
    return (holder['name'].startswith(HELPER_PREFIX) and holder['ppid'] == 1
            and holder['uid'] == (os.getuid() if uid is None else uid))


def describe_holders():
    try:
        holders = lock_holders()
    except (OSError, ValueError):
        return
    for holder in holders:
        print(f"  holder: PID {holder['pid']} ({holder['name']}, PPID {holder['ppid']})", file=sys.stderr)
    if any(is_orphaned_helper(holder) for holder in holders):
        print('  An orphaned Docker credential helper holds the lock; release it with ./bin/stack-unlock.',
              file=sys.stderr)


def wait_seconds():
    value = os.environ.get(WAIT_KEY, '0')
    if not value.isdigit():
        raise UsageError(f'{WAIT_KEY} must be a whole number of seconds')
    return int(value)


def run_supervised(argv):
    """Run argv while this process alone holds the lock; forward termination signals.

    SIGINT is ignored, not forwarded: Ctrl+C from a terminal already reaches the child
    in the same foreground process group, and a second SIGINT makes `docker compose up`
    force-kill containers. The supervisor keeps the lock until the child exits.
    """
    child = subprocess.Popen(argv)
    previous = {sig: signal.signal(sig, lambda sig, _frame: child.send_signal(sig))
                for sig in (signal.SIGTERM, signal.SIGHUP)}
    previous[signal.SIGINT] = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        code = child.wait()
        # Shell convention for a child stopped by a signal.
        return 128 - code if code < 0 else code
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


USAGE = ('usage: stack_lock.py [--policy serialize|start|compose] [--engine ENGINE] [--project NAME] '
         '[--ai-mode live|deterministic|off] [--prepare EXECUTABLE] COMMAND [ARG...]')


def parse_options(argv):
    """({option: value}, command) for the supervisor options in front of the command."""
    options = {}
    index = 0
    while index < len(argv) and argv[index].startswith('--'):
        name = argv[index][2:]
        if name == '':
            index += 1
            break
        if name not in ('policy', 'engine', 'project', 'ai-mode', 'prepare') or index + 1 >= len(argv):
            raise UsageError(USAGE)
        options[name] = argv[index + 1]
        index += 2
    if not argv[index:]:
        raise UsageError(USAGE)
    return options, argv[index:]


def plan_operation(options, command, env=None):
    """('free'|'queue'|'start', gate or None): how the operation takes part in the queue.

    `serialize` (default): queue only. `start`: queue and resource gate. `compose`: by Compose subcommand.
    """
    env = os.environ if env is None else env
    policy = options.get('policy', 'serialize')
    if policy not in ('serialize', 'start', 'compose'):
        raise UsageError(USAGE)
    project = options.get('project')
    if policy == 'compose':
        kind, compose_project = stack_gate.compose_kind(command)
        project = project or compose_project
    else:
        kind = 'start' if policy == 'start' else 'queue'
    if kind != 'start':
        return kind, None
    engine = options.get('engine') or (command[0] if policy == 'compose' else env.get('CONTAINER_ENGINE', 'docker'))
    gate = stack_gate.StartGate(os.path.basename(engine), project or stack_gate.default_project(env),
                                options.get('ai-mode', 'live'), env)
    return kind, gate


def main():
    if os.environ.get(DIR_KEY) is not None:
        print(f'WARNING: {DIR_KEY} is set; stack lock is not shared with other checkouts.', file=sys.stderr)
    try:
        options, command = parse_options(sys.argv[1:])
        kind, gate = plan_operation(options, command)
        if kind == 'free':
            return run_supervised(command)
        with stack_lock(wait_seconds(), gate):
            # Przygotowanie (np. wspólny wolumen) po wejściu z kolejki, więc czekająca operacja nie dotyka silnika.
            if 'prepare' in options:
                try:
                    prepared = run_supervised([options['prepare'], *command])
                except OSError:
                    print('BLOCKED: the prepare step cannot be started.', file=sys.stderr)
                    return 2
                if prepared != 0:
                    return prepared
            return run_supervised(command)
    except StackBusy as busy:
        print(f'BLOCKED: {busy.reason}', file=sys.stderr)
        if busy.busy:
            describe_holders()
        return 2
    except (UsageError, stack_gate.GateConfigError) as error:
        print(f'BLOCKED: {error}', file=sys.stderr)
        return 2
    except (OSError, ValueError):
        print('BLOCKED: local stack lock is invalid.', file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
