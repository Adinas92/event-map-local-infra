"""Stack queue: FIFO order, compose policies, memory and full-stack gate on engine fakes, non-docker engines."""
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'bin'))
import stack_gate  # noqa: E402
import stack_lock as stack_lock_module  # noqa: E402

HELPER = str(REPO / 'bin/stack_lock.py')
COMPOSE = str(REPO / 'bin/compose')
GIB = 1024 ** 3
STUB = """#!/bin/sh
d="$STUB_DIR"
case "$1" in
  info) cat "$d/memtotal" ;;
  stats) cat "$d/stats" 2>/dev/null ;;
  ps) cat "$d/ps" 2>/dev/null ;;
  *) echo "$*" >> "$d/calls" ;;
esac
"""


def fake_query(memtotal=8 * GIB, used=(), running=()):
    """Engine answers for the gate: `used` as MemUsage strings, `running` as (project, service) pairs."""
    calls = []

    def query(argv):
        calls.append(argv)
        if argv[1] == 'info':
            return f'{memtotal}\n'
        if argv[1] == 'stats':
            return ''.join(f'{value} / 7.6GiB\n' for value in used)
        return ''.join(f'{project}\t{service}\n' for project, service in running)
    query.calls = calls
    return query


def stack(project, ai=True):
    services = ['postgres', 'next-to-you'] + (['event-ai'] if ai else [])
    return [(project, service) for service in services]


class QueueCase(unittest.TestCase):
    """Private lock directory, engine stubs on PATH and bookkeeping of spawned processes."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='event-map-test-queue-')
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.lock_dir = self.root / 'lock'
        self.lock_dir.mkdir(mode=0o700)
        self.stub_dir = self.root / 'stub'
        self.stub_dir.mkdir()
        self.bin_dir = self.root / 'bin'
        self.bin_dir.mkdir()
        for engine in ('docker', 'podman'):
            stub = self.bin_dir / engine
            stub.write_text(STUB)
            stub.chmod(0o700)
        self.set_engine(memtotal=8 * GIB)
        self.env = {
            'PATH': f'{self.bin_dir}:{os.environ["PATH"]}', 'HOME': str(self.root), 'STUB_DIR': str(self.stub_dir),
            'XDG_CACHE_HOME': str(self.root / 'cache'), 'EVENT_MAP_DOCKER_CREDENTIALS': 'user',
            'EVENT_MAP_SECRETS_DIR': str(self.root / 'secrets'), 'EVENT_MAP_ENV_FILE': str(self.root / 'none.env'),
            stack_lock_module.DIR_KEY: str(self.lock_dir),
        }
        self.spawned = []
        self.addCleanup(self.kill_spawned)

    def kill_spawned(self):
        for process in self.spawned:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=30)

    def set_engine(self, memtotal=8 * GIB, used=(), running=()):
        (self.stub_dir / 'memtotal').write_text(f'{memtotal}\n')
        (self.stub_dir / 'stats').write_text(''.join(f'{value} / 7.6GiB\n' for value in used))
        (self.stub_dir / 'ps').write_text(''.join(f'{project}\t{service}\n' for project, service in running))

    def engine_calls(self):
        path = self.stub_dir / 'calls'
        return path.read_text().splitlines() if path.exists() else []

    def spawn(self, argv, **extra):
        process = subprocess.Popen(argv, env={**self.env, **extra}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.spawned.append(process)
        return process

    def run_cli(self, argv, timeout=60, **extra):
        return subprocess.run(argv, env={**self.env, **extra}, capture_output=True, text=True, timeout=timeout)

    def hold_lock(self, seconds):
        holder = self.spawn([sys.executable, HELPER, sys.executable, '-c', f'import time; time.sleep({seconds})'])
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if not self.lock_is_free():
                return holder
            time.sleep(0.05)
        self.fail('the holder never took the lock')

    def lock_is_free(self):
        import fcntl
        fd = os.open(self.lock_dir / 'stack.lock', os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
        finally:
            os.close(fd)

    def wait_for_tickets(self, count, timeout=10):
        deadline = time.monotonic() + timeout
        while len(self.tickets()) < count and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertGreaterEqual(len(self.tickets()), count, 'the waiter did not join the queue')

    def tickets(self):
        path = self.lock_dir / 'queue'
        return sorted(os.listdir(path)) if path.exists() else []


class FifoTests(QueueCase):
    def test_waiting_operations_enter_in_order_of_submission(self):
        # AC-1: three operations wait for a busy lock and then enter in the order they joined the queue.
        order = self.root / 'order.log'
        holder = self.hold_lock(4)
        waiters = []
        for name in ('first', 'second', 'third'):
            code = f'open({str(order)!r}, "a").write({name!r} + "\\n")'
            waiters.append(self.spawn([sys.executable, HELPER, sys.executable, '-c', code],
                                      **{stack_lock_module.WAIT_KEY: '60'}))
            deadline = time.monotonic() + 10
            while len(self.tickets()) < len(waiters) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertEqual(len(self.tickets()), len(waiters), 'the waiter did not join the queue')
        for process in waiters:
            process.communicate(timeout=60)
            self.assertEqual(process.returncode, 0)
        holder.communicate(timeout=30)
        self.assertEqual(holder.returncode, 0)
        self.assertEqual(order.read_text().split(), ['first', 'second', 'third'])
        self.assertEqual(self.tickets(), [])

    def test_waiter_reports_position_and_a_killed_waiter_leaves_no_place(self):
        holder = self.hold_lock(4)
        dead = self.spawn([sys.executable, HELPER, 'true'], **{stack_lock_module.WAIT_KEY: '60'})
        self.wait_for_tickets(1)
        live = self.spawn([sys.executable, HELPER, 'true'], **{stack_lock_module.WAIT_KEY: '60'})
        self.wait_for_tickets(2)
        dead.send_signal(signal.SIGKILL)
        dead.communicate(timeout=30)
        _, live_stderr = live.communicate(timeout=60)
        self.assertEqual(live.returncode, 0, live_stderr)
        self.assertIn('Waiting for the local stack: local stack is busy', live_stderr)
        holder.communicate(timeout=30)
        self.assertEqual(self.tickets(), [])

    def test_busy_lock_without_wait_still_blocks_at_once(self):
        self.hold_lock(3)
        result = self.run_cli([sys.executable, HELPER, 'true'])
        self.assertEqual(result.returncode, 2)
        self.assertIn('BLOCKED: local stack is busy', result.stderr)
        self.assertEqual(self.tickets(), [])


class BlockedStartTests(QueueCase):
    def blocked_head(self, *args):
        self.set_engine(memtotal=4 * GIB, used=['2GiB'])
        head = self.spawn([sys.executable, HELPER, '--policy', 'compose', '--ai-mode', 'live', 'docker', 'compose', *args],
                          **{stack_lock_module.WAIT_KEY: '120'})
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            tickets = self.tickets()
            if tickets and (self.lock_dir / 'queue' / tickets[0]).read_bytes() == b'gated':
                return head
            time.sleep(0.05)
        self.fail('the head never reported that it waits for resources')

    def test_operation_without_resource_need_passes_a_start_that_waits_for_memory(self):
        # A blocked start keeps its place but does not hold up a `down`, `exec` or a test run on an existing stack.
        head = self.blocked_head('-p', 'new', 'up', '-d')
        for command in (['docker', 'compose', 'exec', 'web', 'true'], ['true']):
            policy = ['--policy', 'compose'] if command[0] == 'docker' else []
            result = self.run_cli([sys.executable, HELPER, *policy, *command], timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.engine_calls(), ['compose exec web true'])
        self.assertIsNone(head.poll())
        self.assertEqual(len(self.tickets()), 1, 'the blocked start keeps its place')
        self.set_engine(memtotal=8 * GIB)
        _, stderr = head.communicate(timeout=60)
        self.assertEqual(head.returncode, 0, stderr)
        self.assertEqual(self.engine_calls(), ['compose exec web true', 'compose -p new up -d'])

    def test_a_start_waiting_for_resources_does_not_hold_the_stack_lock(self):
        self.blocked_head('-p', 'new', 'up', '-d')
        for _ in range(20):
            self.assertTrue(self.lock_is_free())
            time.sleep(0.25)

    def test_pass_measured_while_the_lock_was_busy_is_measured_again_under_the_lock(self):
        # Memory is enough while another operation holds the lock; it drops before that operation ends.
        self.set_engine(memtotal=8 * GIB)
        holder = self.hold_lock(6)
        head = self.spawn([sys.executable, HELPER, '--policy', 'compose', '--ai-mode', 'live', 'docker', 'compose', '-p', 'new', 'up', '-d'],
                          **{stack_lock_module.WAIT_KEY: '120'})
        self.wait_for_tickets(1)
        time.sleep(1.5)  # the head has measured and passed
        self.set_engine(memtotal=4 * GIB, used=['2GiB'])
        holder.communicate(timeout=30)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            tickets = self.tickets()
            if tickets and (self.lock_dir / 'queue' / tickets[0]).read_bytes() == b'gated':
                break
            time.sleep(0.1)
        else:
            self.fail('the head did not return to waiting for resources')
        self.assertEqual(self.engine_calls(), [])
        self.set_engine(memtotal=8 * GIB)
        _, stderr = head.communicate(timeout=60)
        self.assertEqual(head.returncode, 0, stderr)
        self.assertEqual(self.engine_calls(), ['compose -p new up -d'])

    def test_reload_of_a_running_stack_passes_a_start_that_waits_for_memory(self):
        head = self.blocked_head('-p', 'new', 'up', '-d')
        self.set_engine(memtotal=4 * GIB, used=['2GiB'], running=stack('mine'))
        result = self.run_cli([sys.executable, HELPER, '--policy', 'compose', '--ai-mode', 'live', 'docker', 'compose', '-p', 'mine', 'up', '-d'],
                              timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('compose -p mine up -d', self.engine_calls())
        self.assertIsNone(head.poll())

    def test_a_second_new_start_keeps_its_place_behind_the_blocked_start(self):
        self.blocked_head('-p', 'first', 'up', '-d')
        result = self.run_cli([sys.executable, HELPER, '--policy', 'compose', '--ai-mode', 'live', 'docker', 'compose', '-p', 'second', 'up', '-d'])
        self.assertEqual(result.returncode, 2)
        self.assertIn('BLOCKED: local stack is busy (1 operation(s) queued ahead)', result.stderr)


class PolicyTests(unittest.TestCase):
    def test_compose_subcommands_are_classified(self):
        cases = {
            'stop': 'free', 'down': 'free', 'ps': 'free', 'logs': 'free', 'config': 'free', 'rm': 'free',
            'up': 'start', 'build': 'start', 'run': 'start', 'restart': 'start',
            'scale': 'start', 'stats': 'free', 'wait': 'free', 'attach': 'free', 'exec': 'queue', 'pull': 'queue',
        }
        for subcommand, expected in cases.items():
            self.assertEqual(stack_gate.compose_kind(['docker', 'compose', subcommand])[0], expected, subcommand)
        self.assertEqual(stack_gate.compose_kind(['docker', 'compose'])[0], 'free')
        self.assertEqual(stack_gate.compose_kind(['docker', 'compose', '--version'])[0], 'free')
        self.assertEqual(stack_gate.compose_kind(['docker', 'other'])[0], 'queue')

    def test_global_options_before_the_subcommand_are_skipped(self):
        args = ['-f', 'compose.yaml', '--file=other.yaml', '--profile', 'test', '-p', 'demo', '--ansi', 'never', '--dry-run', 'down']
        self.assertEqual(stack_gate.parse_compose(args), ('down', 'demo'))
        self.assertEqual(stack_gate.parse_compose(['--project-name=alpha', 'up', '-d']), ('up', 'alpha'))
        self.assertEqual(stack_gate.parse_compose(['-pbeta', 'build']), ('build', 'beta'))
        self.assertEqual(stack_gate.parse_compose(['-f', 'a.yaml', 'up', '-p', 'late']), ('up', None))

    def test_project_resolution_follows_the_stack_scripts(self):
        with tempfile.TemporaryDirectory() as directory:
            env_file = Path(directory) / '.env'
            env_file.write_text('OTHER=1\nCOMPOSE_PROJECT_NAME=first\nCOMPOSE_PROJECT_NAME="from-file"\n')
            self.assertEqual(stack_gate.default_project({'EVENT_MAP_ENV_FILE': str(env_file)}), 'from-file')
            self.assertEqual(stack_gate.default_project({'EVENT_MAP_ENV_FILE': str(env_file), 'COMPOSE_PROJECT_NAME': 'proc'}), 'proc')
            self.assertEqual(stack_gate.default_project({'EVENT_MAP_ENV_FILE': str(Path(directory) / 'missing')}), 'event-map-local')

    def test_sizes_and_settings(self):
        self.assertEqual(stack_gate.parse_size('512MiB'), 512 * 1024 ** 2)
        self.assertEqual(stack_gate.parse_size('1.5GiB'), int(1.5 * GIB))
        self.assertEqual(stack_gate.parse_size('0B'), 0)
        with self.assertRaises(ValueError):
            stack_gate.parse_size('lots')
        self.assertEqual(stack_gate.settings({}), (3 * GIB, 3))
        self.assertEqual(stack_gate.settings({stack_gate.MIN_FREE_KEY: '2.5', stack_gate.MAX_FULL_KEY: '0'}), (int(2.5 * GIB), 0))
        for key, value in ((stack_gate.MIN_FREE_KEY, 'much'), (stack_gate.MAX_FULL_KEY, '1.5'), (stack_gate.MAX_FULL_KEY, '-1')):
            with self.assertRaises(stack_gate.GateConfigError):
                stack_gate.settings({key: value})


class GateTests(unittest.TestCase):
    def gate(self, query, project='new', ai_mode='live', engine='docker', **env):
        notes = []
        gate = stack_gate.StartGate(engine, project, ai_mode, env, query, notes.append)
        gate.notes = notes
        return gate

    def test_memory_threshold_admits_at_three_gib_and_blocks_below(self):
        # AC-3 on engine fakes: MemTotal minus container use against the threshold.
        enough = self.gate(fake_query(memtotal=8 * GIB, used=['1.5GiB', '512MiB', '1GiB']))
        self.assertIsNone(enough())  # 5 GiB free
        edge = self.gate(fake_query(memtotal=8 * GIB, used=['5GiB']))
        self.assertIsNone(edge())  # exactly 3 GiB free
        low = self.gate(fake_query(memtotal=8 * GIB, used=['4GiB', '1.5GiB']))
        reason = low()
        self.assertIn('not enough free engine memory: 2.5 GiB free of 8.0 GiB, 3.0 GiB required', reason)
        self.assertIn(stack_gate.MIN_FREE_KEY, reason)

    def test_memory_threshold_is_configurable_and_can_be_disabled(self):
        query = fake_query(memtotal=8 * GIB, used=['6GiB'])
        self.assertIsNone(self.gate(query, **{stack_gate.MIN_FREE_KEY: '1.5'})())
        self.assertIsNotNone(self.gate(query, **{stack_gate.MIN_FREE_KEY: '2.5'})())
        idle = fake_query(memtotal=1 * GIB)
        self.assertIsNone(self.gate(idle, **{stack_gate.MIN_FREE_KEY: '0', stack_gate.MAX_FULL_KEY: '0'})())
        self.assertEqual(idle.calls, [], 'with both checks disabled the engine is not queried')

    def test_full_stack_limit_lists_projects_and_counts_a_no_ai_stack_lighter(self):
        # AC-2: three full stacks fill the default limit; a fourth gets the list of running projects.
        three_full = fake_query(running=stack('alpha') + stack('beta') + stack('gamma'))
        reason = self.gate(three_full, 'delta')()
        self.assertIn('stack limit reached: running alpha (full), beta (full), gamma (full)', reason)
        self.assertIn('EVENT_MAP_STACK_MAX_FULL=3', reason)
        self.assertIn('delta', reason)
        # Two full stacks leave room for a third: only the memory check can still hold it back.
        two_full = fake_query(running=stack('alpha') + stack('beta'))
        self.assertIsNone(self.gate(two_full, 'gamma')())
        low_memory = fake_query(memtotal=8 * GIB, used=['5.5GiB'], running=stack('alpha') + stack('beta'))
        self.assertIn('not enough free engine memory', self.gate(low_memory, 'gamma')())
        # AC-3: a stack without event-ai counts half. It does not fit next to three full stacks, but fits next to two.
        self.assertIsNotNone(self.gate(three_full, 'delta', ai_mode='off')())
        self.assertIsNone(self.gate(two_full, 'gamma', ai_mode='off')())
        two_full_one_light = fake_query(running=stack('alpha') + stack('beta') + stack('gamma', ai=False))
        self.assertIsNone(self.gate(two_full_one_light, 'delta', ai_mode='off')())  # 2.5 + 0.5 = 3
        self.assertIsNotNone(self.gate(two_full_one_light, 'delta')())  # 2.5 + 1 > 3
        six_light = fake_query(running=sum((stack(name, ai=False) for name in 'abcdef'), []))
        self.assertIsNotNone(self.gate(six_light, 'g', ai_mode='off')())
        five_light = fake_query(running=sum((stack(name, ai=False) for name in 'abcde'), []))
        self.assertIsNone(self.gate(five_light, 'f', ai_mode='off')())

    def test_limit_is_configurable_and_ignores_projects_that_are_no_stack(self):
        running = stack('alpha') + stack('beta') + [('event-map-telemetry', 'otel-collector'), ('infra', 'postgres')]
        self.assertIsNone(self.gate(fake_query(running=running), 'gamma')())
        self.assertIsNotNone(self.gate(fake_query(running=running), 'gamma', **{stack_gate.MAX_FULL_KEY: '2'})())
        self.assertIsNone(self.gate(fake_query(running=running), 'gamma', **{stack_gate.MAX_FULL_KEY: '0'})())
        three_full = fake_query(running=stack('alpha') + stack('beta') + stack('gamma'))
        self.assertIsNone(self.gate(three_full, 'delta', **{stack_gate.MAX_FULL_KEY: '4'})())

    def test_stack_that_already_runs_is_not_gated(self):
        query = fake_query(memtotal=2 * GIB, used=['1.9GiB'], running=stack('alpha') + stack('beta') + stack('gamma'))
        self.assertIsNone(self.gate(query, 'alpha')())  # exempt from both the limit (3 + 1 > 3) and the memory check
        self.assertIn('stack limit reached', self.gate(query, 'delta')())
        no_limit = fake_query(memtotal=2 * GIB, used=['1.9GiB'], running=stack('alpha') + stack('beta') + stack('gamma'))
        self.assertIn('not enough free engine memory', self.gate(no_limit, 'delta', **{stack_gate.MAX_FULL_KEY: '0'})())

    def test_infrastructure_only_project_is_gated_like_a_new_stack(self):
        query = fake_query(memtotal=2 * GIB, used=['1GiB'], running=[('demo', 'postgres'), ('demo', 'redis')])
        gate = self.gate(query, 'demo')
        self.assertFalse(gate.exempt())
        self.assertIn('not enough free engine memory', gate())

    def test_non_docker_engine_skips_the_check_with_a_message(self):
        # AC-6: no query is made for Podman; the message appears once.
        query = fake_query(memtotal=1 * GIB, used=['1GiB'])
        gate = self.gate(query, engine='podman')
        self.assertIsNone(gate())
        self.assertIsNone(gate())
        self.assertEqual(query.calls, [])
        self.assertEqual(len(gate.notes), 1)
        self.assertIn('Resource check skipped: the podman engine is not measured', gate.notes[0])

    def test_unreadable_engine_skips_the_check_with_a_message(self):
        def broken(argv):
            raise stack_gate.EngineUnreadable()
        gate = self.gate(broken)
        self.assertIsNone(gate())
        self.assertIn('could not be read', gate.notes[0])

    def test_projects_are_printed_without_unsafe_characters(self):
        reason = self.gate(fake_query(running=stack('al\x1b[31mpha') + stack('beta') + stack('gamma')), 'delta')()
        self.assertNotIn('\x1b', reason)


class CliGateTests(QueueCase):
    def start(self, *args, **extra):
        return self.run_cli([sys.executable, HELPER, '--policy', 'compose', '--ai-mode', 'live', 'docker', 'compose', *args], **extra)

    def test_low_memory_blocks_a_start_without_wait_and_runs_nothing(self):
        # AC-3: BLOCKED with the reason and a non-zero exit code; the start never runs.
        self.set_engine(memtotal=4 * GIB, used=['2GiB'])
        result = self.start('-p', 'demo', 'up', '-d')
        self.assertEqual(result.returncode, 2)
        self.assertIn('BLOCKED: not enough free engine memory: 2.0 GiB free of 4.0 GiB, 3.0 GiB required', result.stderr)
        self.assertEqual(self.engine_calls(), [])
        self.assertEqual(self.tickets(), [])

    def test_enough_memory_starts(self):
        self.set_engine(memtotal=8 * GIB, used=['1GiB'])
        result = self.start('-p', 'demo', 'up', '-d')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.engine_calls(), ['compose -p demo up -d'])

    def test_waiting_start_enters_when_memory_is_freed(self):
        self.set_engine(memtotal=4 * GIB, used=['2GiB'])
        threading.Timer(2, self.set_engine, kwargs={'memtotal': 8 * GIB}).start()
        result = self.start('-p', 'demo', 'up', '-d', **{stack_lock_module.WAIT_KEY: '60'})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Waiting for the local stack: not enough free engine memory', result.stderr)
        self.assertEqual(self.engine_calls(), ['compose -p demo up -d'])

    def test_wait_limit_ends_with_blocked(self):
        self.set_engine(memtotal=4 * GIB, used=['2GiB'])
        started = time.monotonic()
        result = self.start('-p', 'demo', 'up', '-d', **{stack_lock_module.WAIT_KEY: '2'})
        self.assertEqual(result.returncode, 2)
        self.assertGreaterEqual(time.monotonic() - started, 2)
        self.assertIn('BLOCKED: not enough free engine memory', result.stderr)
        self.assertEqual(self.engine_calls(), [])

    def test_stack_limit_blocks_with_project_list_and_stops_nothing(self):
        # AC-2: the running stacks stay up; the call is blocked and lists them.
        self.set_engine(memtotal=16 * GIB, running=stack('alpha') + stack('beta') + stack('gamma'))
        result = self.start('-p', 'delta', 'up', '-d')
        self.assertEqual(result.returncode, 2)
        self.assertIn('BLOCKED: stack limit reached: running alpha (full), beta (full), gamma (full)', result.stderr)
        self.assertIn(f'{stack_gate.MAX_FULL_KEY}=3', result.stderr)
        self.assertEqual(self.engine_calls(), [])
        off = self.run_cli([sys.executable, HELPER, '--policy', 'compose', '--ai-mode', 'off', 'docker', 'compose', '-p', 'delta', 'up', '-d'])
        self.assertEqual(off.returncode, 2)
        self.set_engine(memtotal=16 * GIB, running=stack('alpha') + stack('beta'))
        third = self.start('-p', 'gamma', 'up', '-d')
        self.assertEqual(third.returncode, 0, third.stderr)
        self.set_engine(memtotal=16 * GIB, running=stack('alpha'))
        ok = self.run_cli([sys.executable, HELPER, '--policy', 'compose', '--ai-mode', 'off', 'docker', 'compose', '-p', 'gamma', 'up', '-d'])
        self.assertEqual(ok.returncode, 0, ok.stderr)

    def test_invalid_setting_blocks_before_the_command(self):
        result = self.start('up', **{stack_gate.MAX_FULL_KEY: 'many'})
        self.assertEqual(result.returncode, 2)
        self.assertIn(f'BLOCKED: {stack_gate.MAX_FULL_KEY} must be a whole number', result.stderr)
        self.assertEqual(self.engine_calls(), [])

    def test_unknown_option_is_a_usage_error(self):
        result = self.run_cli([sys.executable, HELPER, '--bogus', 'x', 'true'])
        self.assertEqual(result.returncode, 2)
        self.assertIn('usage: stack_lock.py', result.stderr)


class WrapperQueueTests(QueueCase):
    def compose(self, *args, timeout=30, **extra):
        return self.run_cli([COMPOSE, *args], timeout=timeout, **extra)

    def test_stop_down_ps_and_logs_do_not_wait_for_a_running_build(self):
        # AC-2: a long operation holds the lock; releasing and reading commands run at once.
        holder = self.hold_lock(20)
        for subcommand in (['stop'], ['down', '--remove-orphans'], ['ps'], ['logs', '--tail=5'], ['-p', 'demo', 'stop', 'web']):
            started = time.monotonic()
            result = self.compose(*subcommand)
            self.assertEqual(result.returncode, 0, (subcommand, result.stderr))
            self.assertLess(time.monotonic() - started, 10, subcommand)
        self.assertIsNone(holder.poll(), 'the running operation is not disturbed')
        self.assertEqual(self.engine_calls(), ['compose stop', 'compose down --remove-orphans', 'compose ps',
                                               'compose logs --tail=5', 'compose -p demo stop web'])
        self.assertEqual(self.tickets(), [])

    def test_up_and_build_wait_for_the_running_operation(self):
        holder = self.hold_lock(20)
        for subcommand in (['up', '-d'], ['build'], ['run', '--rm', 'job']):
            blocked = self.compose(*subcommand)
            self.assertEqual(blocked.returncode, 2, subcommand)
            self.assertIn('BLOCKED: local stack is busy', blocked.stderr)
        self.assertEqual(self.engine_calls(), [])
        waiting = self.spawn([COMPOSE, 'build'], **{stack_lock_module.WAIT_KEY: '60'})
        self.wait_for_tickets(1)
        self.assertIsNone(waiting.poll())
        holder.kill()
        _, waiting_stderr = waiting.communicate(timeout=60)
        self.assertEqual(waiting.returncode, 0, waiting_stderr)
        self.assertEqual(self.engine_calls(), ['compose build'])

    def test_wrapper_start_is_gated_for_docker_and_skipped_for_podman(self):
        # AC-3 and AC-6 through bin/compose: Docker checks memory, Podman skips the check with a message.
        self.set_engine(memtotal=2 * GIB)
        blocked = self.compose('up', '-d')
        self.assertEqual(blocked.returncode, 2)
        self.assertIn('BLOCKED: not enough free engine memory', blocked.stderr)
        self.assertEqual(self.engine_calls(), [])
        podman = self.compose('up', '-d', CONTAINER_ENGINE='podman')
        self.assertEqual(podman.returncode, 0, podman.stderr)
        self.assertIn('Resource check skipped: the podman engine is not measured', podman.stderr)
        # bin/model-cache-ensure sprawdza wspólny wolumen cache dopiero po wejściu z kolejki.
        self.assertEqual(self.engine_calls(), ['volume inspect event-map-model-cache', 'compose up -d'])

    def test_off_mode_from_the_environment_counts_as_a_lighter_stack(self):
        self.set_engine(memtotal=16 * GIB, running=stack('alpha') + stack('beta') + stack('gamma', ai=False))
        full = self.compose('-p', 'delta', 'up', '-d')
        self.assertEqual(full.returncode, 2)
        self.assertIn('stack limit reached', full.stderr)
        off = self.compose('-p', 'delta', 'up', '-d', EVENT_MAP_AI_MODE='off')
        self.assertEqual(off.returncode, 0, off.stderr)


if __name__ == '__main__':
    unittest.main()
