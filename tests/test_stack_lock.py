"""Stack lock: no inheritance by children, orphaned credential helper release, stack Docker config."""
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'bin'))
import docker_config  # noqa: E402
import stack_lock as stack_lock_module  # noqa: E402

HELPER = str(REPO / 'bin/stack_lock.py')
UNLOCK = str(REPO / 'bin/stack-unlock')
FAKE_HELPER_NAME = 'docker-credential-em184test'


def process_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    state = subprocess.run(['ps', '-o', 'stat=', '-p', str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith('Z')


class LockedTestCase(unittest.TestCase):
    """Private lock directory and a fake credential helper binary named like Docker's."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='event-map-test-lock-')
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.lock_dir = self.root / 'lock'
        self.lock_dir.mkdir(mode=0o700)
        self.env = {'PATH': os.environ['PATH'], stack_lock_module.DIR_KEY: str(self.lock_dir)}
        saved = {key: os.environ.get(key) for key in (stack_lock_module.DIR_KEY, stack_lock_module.KEY)}
        self.addCleanup(self.restore_env, saved)
        os.environ.pop(stack_lock_module.KEY, None)
        os.environ[stack_lock_module.DIR_KEY] = str(self.lock_dir)
        # A symlink to sleep: ps reports the process under the credential helper name.
        self.fake_helper = self.root / FAKE_HELPER_NAME
        self.fake_helper.symlink_to(shutil.which('sleep'))
        self.pid_file = self.root / 'detached.pid'
        self.spawned = []
        self.addCleanup(self.kill_spawned)

    @staticmethod
    def restore_env(saved):
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def kill_spawned(self):
        pids = list(self.spawned)
        if self.pid_file.exists():
            pids.append(int(self.pid_file.read_text()))
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def lock_is_free(self):
        fd = os.open(self.lock_dir / 'stack.lock', os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
        finally:
            os.close(fd)

    def detached_helper_script(self, extra_fd=None):
        """Python code that starts the fake helper in its own session, keeping inheritable fds, and exits."""
        pass_fds = f'pass_fds=({extra_fd},), ' if extra_fd is not None else ''
        return (
            'import subprocess, pathlib\n'
            f'p = subprocess.Popen([{str(self.fake_helper)!r}, "60"], close_fds=False, {pass_fds}'
            'start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n'
            f'pathlib.Path({str(self.pid_file)!r}).write_text(str(p.pid))\n'
        )


class NoInheritanceTests(LockedTestCase):
    def test_hung_detached_helper_does_not_keep_lock(self):
        # AC-1/AC-4: the operation starts a helper that outlives it (as a hung credential helper does).
        result = subprocess.run([sys.executable, HELPER, sys.executable, '-c', self.detached_helper_script()],
                                env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        helper_pid = int(self.pid_file.read_text())
        self.assertTrue(process_alive(helper_pid), 'the simulated hung helper must still be running')
        self.assertTrue(self.lock_is_free())
        holders = [holder['pid'] for holder in stack_lock_module.lock_holders()]
        self.assertNotIn(helper_pid, holders)
        # The next stack operation is not BLOCKED.
        again = subprocess.run([sys.executable, HELPER, sys.executable, '-c', 'pass'],
                               env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(again.returncode, 0, again.stderr)

    def test_child_has_no_lock_descriptor_while_operation_runs(self):
        probe = (
            'import os, sys\n'
            f'target = os.stat({str(self.lock_dir / "stack.lock")!r})\n'
            'for fd in range(3, 256):\n'
            '    try:\n'
            '        info = os.fstat(fd)\n'
            '    except OSError:\n'
            '        continue\n'
            '    if (info.st_dev, info.st_ino) == (target.st_dev, target.st_ino):\n'
            '        sys.exit(9)\n'
        )
        result = subprocess.run([sys.executable, HELPER, sys.executable, '-c', probe],
                                env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, 'child inherited the stack lock descriptor')

    def test_lock_is_held_for_the_whole_operation(self):
        holder = subprocess.Popen([sys.executable, HELPER, sys.executable, '-c', 'import time; time.sleep(3)'],
                                  env=self.env, stderr=subprocess.DEVNULL)
        self.spawned.append(holder.pid)
        time.sleep(1)
        self.assertFalse(self.lock_is_free())
        busy = subprocess.run([sys.executable, HELPER, sys.executable, '-c', 'pass'],
                              env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(busy.returncode, 2)
        self.assertIn('BLOCKED: local stack is busy', busy.stderr)
        self.assertIn(f'holder: PID {holder.pid}', busy.stderr)
        self.assertEqual(holder.wait(timeout=30), 0)
        self.assertTrue(self.lock_is_free())

    def test_nested_operation_rejoins_and_stale_token_is_ignored(self):
        nested = f'import subprocess, sys; sys.exit(subprocess.run([sys.executable, {HELPER!r}, "true"]).returncode)'
        result = subprocess.run([sys.executable, HELPER, sys.executable, '-c', nested],
                                env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        # A token left in the environment after the holder ended does not count as holding the lock.
        stale = subprocess.run([sys.executable, HELPER, 'true'], env={**self.env, stack_lock_module.KEY: 'stale'},
                               capture_output=True, text=True, timeout=30)
        self.assertEqual(stale.returncode, 0, stale.stderr)

    def test_wait_acquires_after_holder_finishes(self):
        holder = subprocess.Popen([sys.executable, HELPER, sys.executable, '-c', 'import time; time.sleep(2)'],
                                  env=self.env, stderr=subprocess.DEVNULL)
        self.spawned.append(holder.pid)
        time.sleep(0.5)
        waited = subprocess.run([sys.executable, HELPER, 'true'], env={**self.env, stack_lock_module.WAIT_KEY: '20'},
                                capture_output=True, text=True, timeout=40)
        self.assertEqual(waited.returncode, 0, waited.stderr)
        invalid = subprocess.run([sys.executable, HELPER, 'true'], env={**self.env, stack_lock_module.WAIT_KEY: 'soon'},
                                 capture_output=True, text=True, timeout=30)
        self.assertEqual(invalid.returncode, 2)

    def test_terminating_supervisor_stops_operation(self):
        holder = subprocess.Popen([sys.executable, HELPER, sys.executable, '-c', 'import time; time.sleep(60)'],
                                  env=self.env, stderr=subprocess.DEVNULL)
        self.spawned.append(holder.pid)
        time.sleep(1)
        holder.terminate()
        self.assertNotEqual(holder.wait(timeout=30), 0)
        self.assertTrue(self.lock_is_free())


class OrphanSelectionTests(unittest.TestCase):
    def test_only_orphaned_helper_of_current_user_is_selected(self):
        uid = os.getuid()
        cases = [
            ({'pid': 10, 'ppid': 1, 'uid': uid, 'name': 'docker-credential-desktop'}, True),
            ({'pid': 11, 'ppid': 1, 'uid': uid, 'name': 'docker-credential-osxkeychain'}, True),
            ({'pid': 12, 'ppid': 500, 'uid': uid, 'name': 'docker-credential-desktop'}, False),
            ({'pid': 13, 'ppid': 1, 'uid': uid + 1, 'name': 'docker-credential-desktop'}, False),
            ({'pid': 14, 'ppid': 1, 'uid': uid, 'name': 'docker-buildx'}, False),
            ({'pid': 15, 'ppid': 1, 'uid': uid, 'name': 'Python'}, False),
        ]
        for holder, expected in cases:
            self.assertEqual(stack_lock_module.is_orphaned_helper(holder, uid), expected, holder)


class ProcessNameTests(unittest.TestCase):
    def test_program_name_comes_from_args_not_truncated_comm(self):
        # Linux comm would be "docker-credenti" (15 characters); args keeps the full program path.
        line = '    1   501 /usr/local/bin/docker-credential-secretservice get\n'
        self.assertEqual(stack_lock_module.parse_ps_line(line), (1, 501, 'docker-credential-secretservice'))
        self.assertEqual(stack_lock_module.parse_ps_line(' 1 501 docker-credential-desktop\n')[2],
                         'docker-credential-desktop')
        self.assertIsNone(stack_lock_module.parse_ps_line(''))
        self.assertIsNone(stack_lock_module.parse_ps_line('x 501 docker-credential-desktop'))


class StackUnlockTests(LockedTestCase):
    def hold_lock_in_orphaned_helper(self):
        # Simulates the old failure: an orphaned helper keeps an inherited lock descriptor.
        fd = os.open(self.lock_dir / 'stack.lock', os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            subprocess.run([sys.executable, '-c', self.detached_helper_script(fd)], pass_fds=(fd,), check=True, timeout=30)
        finally:
            os.close(fd)
        pid = int(self.pid_file.read_text())
        for _ in range(50):
            info = stack_lock_module._process_info(pid)
            if info and info[0] == 1:
                return pid
            time.sleep(0.1)
        self.skipTest('orphaned processes are not reparented to PID 1 here (subreaper)')

    def test_stops_only_orphaned_helper_and_leaves_other_holders(self):
        helper_pid = self.hold_lock_in_orphaned_helper()
        # Another holder that is not an orphaned helper: a running stack operation.
        fd = os.open(self.lock_dir / 'stack.lock', os.O_RDWR)
        bystander = subprocess.Popen(['sleep', '60'], close_fds=True, pass_fds=(fd,))
        os.close(fd)
        self.spawned.append(bystander.pid)
        unrelated = subprocess.Popen([str(self.fake_helper), '60'])
        self.spawned.append(unrelated.pid)
        self.assertFalse(self.lock_is_free())

        dry = subprocess.run([UNLOCK, '--dry-run'], env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(dry.returncode, 1)
        self.assertIn(f'WOULD STOP: PID {helper_pid}', dry.stdout)
        self.assertTrue(process_alive(helper_pid))

        result = subprocess.run([UNLOCK], env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f'STOPPED: PID {helper_pid} ({FAKE_HELPER_NAME})', result.stdout)
        self.assertIn(f'LEFT RUNNING: PID {bystander.pid}', result.stdout)
        self.assertFalse(process_alive(helper_pid))
        self.assertIsNone(bystander.poll())
        self.assertIsNone(unrelated.poll(), 'a helper that does not hold the lock must not be touched')

        bystander.kill()
        bystander.wait(timeout=30)
        self.assertTrue(self.lock_is_free())
        free = subprocess.run([UNLOCK], env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(free.returncode, 0, free.stdout + free.stderr)
        self.assertIn('nothing to stop', free.stdout)

    def test_rejects_unknown_arguments(self):
        result = subprocess.run([UNLOCK, '--all'], env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 2)


class DockerConfigTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.user = self.root / 'user-docker'
        (self.user / 'contexts' / 'meta').mkdir(parents=True)
        (self.user / 'buildx').mkdir()
        (self.user / 'cli-plugins').mkdir()
        (self.user / 'config.json').write_text(json.dumps({
            'credsStore': 'desktop', 'credHelpers': {'registry.example': 'secretservice'},
            'auths': {'registry.example': {'auth': 'c3ludGhldGljOnN5bnRoZXRpYw=='}},
            'currentContext': 'desktop-linux', 'proxies': {'default': {'noProxy': 'localhost'}},
            'plugins': {'ai': {'hooks': 'build'}}, 'features': {'hooks': 'true'},
            'cliPluginsExtraDirs': ['/opt/extra-plugins'],
        }))
        self.cache = self.root / 'cache'

    def env(self, **extra):
        return {'PATH': os.environ['PATH'], 'HOME': str(self.root), 'DOCKER_CONFIG': str(self.user),
                'XDG_CACHE_HOME': str(self.cache), **extra}

    def run_tool(self, **extra):
        return subprocess.run([sys.executable, str(REPO / 'bin/docker_config.py')], env=self.env(**extra),
                              capture_output=True, text=True, timeout=30)

    def test_stack_config_has_no_credential_store_and_keeps_context(self):
        result = self.run_tool()
        self.assertEqual(result.returncode, 0, result.stderr)
        target = Path(result.stdout.strip())
        self.assertEqual(target, self.cache / 'event-map' / 'docker-config')
        config = json.loads((target / 'config.json').read_text())
        self.assertEqual(config, {
            'currentContext': 'desktop-linux', 'proxies': {'default': {'noProxy': 'localhost'}},
            'cliPluginsExtraDirs': [str(self.user / 'cli-plugins'), '/opt/extra-plugins'],
        })
        self.assertEqual(os.readlink(target / 'contexts'), str(self.user / 'contexts'))
        self.assertEqual(os.readlink(target / 'buildx'), str(self.user / 'buildx'))
        self.assertEqual(target.stat().st_mode & 0o777, 0o700)
        self.assertNotIn('c3ludGhldGlj', (target / 'config.json').read_text())
        # Repeated and nested calls keep the same directory.
        self.assertEqual(self.run_tool().stdout.strip(), str(target))
        self.assertEqual(self.run_tool(DOCKER_CONFIG=str(target)).stdout.strip(), str(target))

    def test_proxies_with_credentials_are_not_copied(self):
        config = json.loads((self.user / 'config.json').read_text())
        # Built from parts so the repository holds no literal user:password URL.
        url = 'http://' + ':'.join(['synthetic'] * 2) + '@proxy.example:3128'
        config['proxies'] = {'default': {'httpProxy': url}}
        (self.user / 'config.json').write_text(json.dumps(config))
        result = self.run_tool()
        self.assertEqual(result.returncode, 0, result.stderr)
        stored = (Path(result.stdout.strip()) / 'config.json').read_text()
        self.assertNotIn('proxies', stored)
        self.assertNotIn('synthetic', stored)

    def test_user_mode_keeps_user_config_and_unknown_mode_blocks(self):
        user = self.run_tool(EVENT_MAP_DOCKER_CREDENTIALS='user')
        self.assertEqual(user.returncode, 0)
        self.assertEqual(user.stdout.strip(), str(self.user))
        self.assertFalse(self.cache.exists())
        invalid = self.run_tool(EVENT_MAP_DOCKER_CREDENTIALS='keychain')
        self.assertEqual(invalid.returncode, 2)
        self.assertIn('BLOCKED', invalid.stderr)

    def test_compose_wrapper_exports_stack_config_for_docker_only(self):
        stubs = self.root / 'stubs'
        stubs.mkdir()
        for engine in ('docker', 'podman'):
            stub = stubs / engine
            stub.write_text('#!/bin/sh\nprintf "%s\\n" "${DOCKER_CONFIG:-unset}"\n')
            stub.chmod(0o700)
        lock = self.root / 'lock'
        lock.mkdir(mode=0o700)
        base = self.env(PATH=f'{stubs}:{os.environ["PATH"]}', EVENT_MAP_STACK_LOCK_DIR=str(lock),
                        EVENT_MAP_SECRETS_DIR=str(self.root / 'secrets'), EVENT_MAP_ENV_FILE=str(self.root / 'none.env'))
        compose = str(REPO / 'bin/compose')
        docker = subprocess.run([compose, 'version'], env={**base, 'CONTAINER_ENGINE': 'docker'},
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(docker.returncode, 0, docker.stderr)
        self.assertEqual(docker.stdout.strip(), str(self.cache / 'event-map' / 'docker-config'))
        user = subprocess.run([compose, 'version'], env={**base, 'CONTAINER_ENGINE': 'docker',
                                                         'EVENT_MAP_DOCKER_CREDENTIALS': 'user'},
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(user.stdout.strip(), str(self.user))
        podman = subprocess.run([compose, 'version'], env={**base, 'CONTAINER_ENGINE': 'podman'},
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(podman.stdout.strip(), str(self.user))


if __name__ == '__main__':
    unittest.main()
