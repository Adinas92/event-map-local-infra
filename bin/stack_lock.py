#!/usr/bin/env python3
"""Serialize local stack operations and test runs across workspace checkouts.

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
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import time

KEY = 'EVENT_MAP_STACK_LOCK_TOKEN'
# Tests point this at a private directory so they never contend with the host lock held by other checkouts.
DIR_KEY = 'EVENT_MAP_STACK_LOCK_DIR'
# Optional wait for a busy lock, in whole seconds; 0 (default) fails at once with BLOCKED.
WAIT_KEY = 'EVENT_MAP_STACK_LOCK_WAIT'
HELPER_PREFIX = 'docker-credential-'


class StackBusy(BlockingIOError):
    pass


def default_lock_dir():
    return Path('/tmp').resolve() / ('event-map-stack-lock-' + str(os.getuid()))


def lock_dir():
    override = os.environ.get(DIR_KEY)
    if override is None:
        return default_lock_dir()
    if not os.path.isabs(override):
        raise ValueError('stack lock directory override must be absolute')
    return Path(override)


def lock_path():
    root = lock_dir()
    root.mkdir(mode=0o700, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError('invalid stack lock directory')
    return root / 'stack.lock'


def _open_lock():
    # os.open descriptors are non-inheritable (PEP 446); nothing below makes them inheritable.
    fd = os.open(lock_path(), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
        os.close(fd)
        raise ValueError('invalid stack lock file')
    return fd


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
def stack_lock(wait=0):
    if held_by_ancestor():
        yield None
        return
    previous = os.environ.get(KEY)
    fd = _open_lock()
    acquired = False
    try:
        deadline = time.monotonic() + wait if wait > 0 else None
        while not _try_lock(fd):
            if deadline is None or time.monotonic() >= deadline:
                raise StackBusy()
            time.sleep(1)
        acquired = True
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
        raise ValueError(f'{WAIT_KEY} must be a whole number of seconds')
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


def main():
    if os.environ.get(DIR_KEY) is not None:
        print(f'WARNING: {DIR_KEY} is set; stack lock is not shared with other checkouts.', file=sys.stderr)
    try:
        with stack_lock(wait_seconds()):
            return run_supervised(sys.argv[1:])
    except StackBusy:
        print('BLOCKED: local stack is busy.', file=sys.stderr)
        describe_holders()
        return 2
    except (OSError, ValueError):
        print('BLOCKED: local stack lock is invalid.', file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
