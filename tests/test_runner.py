"""Adapter contracts only; these tests do not prove product or runtime readiness."""
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import sys
import contextlib
import io
import unittest
from unittest.mock import patch

loader = importlib.machinery.SourceFileLoader('adapter', str(Path(__file__).resolve().parents[1] / 'bin/test-ui'))
spec = importlib.util.spec_from_loader(loader.name, loader)
adapter = importlib.util.module_from_spec(spec)
loader.exec_module(adapter)
# Loading bin/test-ui put bin/ on sys.path; the adapter and these tests share one stack_lock module.
import stack_lock as stack_lock_module  # noqa: E402
import embeddings_cache  # noqa: E402
import support_embeddings  # noqa: E402


def cache_entry(text, input_type):
    key = embeddings_cache.cache_key(embeddings_cache.MODEL, embeddings_cache.DIMENSION, input_type, text)
    return {'k': key, 'm': embeddings_cache.MODEL, 'd': embeddings_cache.DIMENSION, 't': input_type,
            'f': embeddings_cache.FORMAT_VERSION, 'v': embeddings_cache.encode_vector(support_embeddings.fake_vector(text))}


BASE = 'http://127.0.0.1:4200'
# Skrót config/test-files.json z event-map-e2e dla plików obsługiwanych przez adapter.
FILE_CONFIG = {
    'entry.spec.ts': {'suite': 'dev', 'ai': 'none', 'needs': [], 'timeoutMs': 120_000},
    'local-baseline.spec.ts': {'suite': 'dev', 'ai': 'none', 'needs': ['fixture'], 'timeoutMs': 240_000},
    'discovery-flows.spec.ts': {'suite': 'dev', 'ai': 'none', 'needs': ['fixture', 'searchIndex'], 'timeoutMs': 1_200_000, 'needsEventAi': True},
    'discovery-map.spec.ts': {'suite': 'dev', 'ai': 'none', 'needs': ['fixture', 'searchIndex'], 'timeoutMs': 1_200_000, 'needsEventAi': True},
}


def scenario_id(file):
    return 'UI-' + file.split('.')[0].upper()


def successful_run(files=('entry.spec.ts',), base_url=BASE):
    """Raport zbiorczy i raporty plików w kształcie runnera E2E."""
    reports, results = {}, []
    for index, file in enumerate(files):
        ids = [scenario_id(file)]
        reports[f'run-{index}'] = {
            'status': 'PASS', 'scope': 'application-ui-smoke', 'profile': 'local', 'target': base_url + '/',
            'suiteSelection': 'dev', 'file': file, 'requiredScenarioIds': ids, 'execution': {'discovered': ids},
            'counts': {'executed': 1, 'passed': 1}}
        results.append({'file': file, 'status': 'PASS', 'reasons': [], 'notPassed': [],
                        'report': f'/workspace/reports/run-{index}/report.json',
                        'scenarios': {'planned': 1, 'passed': 1, 'failed': 0, 'notRun': 0}})
    summary = {'status': 'PASS', 'scope': 'suite-narrowed', 'profile': 'local', 'target': base_url + '/',
               'suiteSelection': 'dev', 'selection': {'grep': None}, 'paidTestsSkipped': [], 'filteredOutByGrep': [],
               'counts': {'planned': len(files), 'passed': len(files), 'failed': 0, 'notRun': 0}, 'results': results}
    return summary, reports


def expected_for(*files):
    return {file: {scenario_id(file)} for file in files}


_LOCK_TMP = None
_SAVED_LOCK_ENV = {}


def setUpModule():
    # Every test in this module, including adapter invocations, uses a private lock directory.
    # The host lock may be held by another checkout running Compose; tests must not contend with it.
    global _LOCK_TMP
    _LOCK_TMP = tempfile.TemporaryDirectory(prefix='event-map-test-lock-')
    for key in (stack_lock_module.DIR_KEY, stack_lock_module.KEY, 'XDG_CACHE_HOME', 'DOCKER_CONFIG',
                'EVENT_MAP_STACK_MIN_FREE_MEMORY_GIB', 'EVENT_MAP_STACK_MAX_FULL'):
        _SAVED_LOCK_ENV[key] = os.environ.pop(key, None)
    # The adapter tests do not measure the host engine: both resource checks of a stack start are off.
    os.environ['EVENT_MAP_STACK_MIN_FREE_MEMORY_GIB'] = '0'
    os.environ['EVENT_MAP_STACK_MAX_FULL'] = '0'
    os.environ[stack_lock_module.DIR_KEY] = str(Path(_LOCK_TMP.name) / 'stack-lock')
    # bin/compose prepares the stack Docker config under XDG_CACHE_HOME; keep it out of the real home.
    os.environ['XDG_CACHE_HOME'] = str(Path(_LOCK_TMP.name) / 'cache')


def tearDownModule():
    for key, value in _SAVED_LOCK_ENV.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    _LOCK_TMP.cleanup()


class StackLockTests(unittest.TestCase):
    def isolated_env(self, **extra):
        return {'PATH': '/usr/bin:/bin', stack_lock_module.DIR_KEY: os.environ[stack_lock_module.DIR_KEY], **extra}

    def test_tests_use_isolated_lock_not_host_lock(self):
        path = stack_lock_module.lock_path()
        host = stack_lock_module.default_lock_dir() / 'stack.lock'
        self.assertNotEqual(path, host)
        self.assertNotEqual(path.parent, stack_lock_module.default_lock_dir())
        self.assertTrue(path.is_relative_to(Path(_LOCK_TMP.name)))
        self.assertEqual(adapter.stack_lock.__module__, 'stack_lock')
        self.assertEqual(sys.modules['stack_lock'].lock_path(), path)

    def test_default_lock_path_is_host_lock_without_override(self):
        with patch.dict(os.environ):
            os.environ.pop(stack_lock_module.DIR_KEY)
            self.assertEqual(stack_lock_module.lock_dir(), stack_lock_module.default_lock_dir())

    def test_relative_override_is_rejected(self):
        with patch.dict(os.environ, {stack_lock_module.DIR_KEY: 'relative/lock'}):
            with self.assertRaises(ValueError):
                stack_lock_module.lock_path()

    def test_override_directory_with_wrong_mode_is_rejected(self):
        loose = Path(_LOCK_TMP.name) / 'loose'
        loose.mkdir(mode=0o755)
        loose.chmod(0o755)
        with patch.dict(os.environ, {stack_lock_module.DIR_KEY: str(loose)}):
            with self.assertRaises(ValueError):
                stack_lock_module.lock_path()

    def test_override_symlink_to_private_directory_is_rejected(self):
        target = Path(_LOCK_TMP.name) / 'target'
        target.mkdir(mode=0o700)
        target.chmod(0o700)
        link = Path(_LOCK_TMP.name) / 'link'
        link.symlink_to(target, target_is_directory=True)
        with patch.dict(os.environ, {stack_lock_module.DIR_KEY: str(target)}):
            # Control: the same directory is accepted directly, so only the symlink is rejected.
            self.assertEqual(stack_lock_module.lock_path(), target / 'stack.lock')
        with patch.dict(os.environ, {stack_lock_module.DIR_KEY: str(link)}):
            with self.assertRaises(ValueError):
                stack_lock_module.lock_path()

    def test_wrapper_warns_when_override_is_set(self):
        helper = str(Path(__file__).resolve().parents[1] / 'bin/stack_lock.py')
        result = subprocess.run([sys.executable, helper, sys.executable, '-c', 'pass'],
                                env=self.isolated_env(), capture_output=True, text=True)
        self.assertEqual(result.returncode, 0)
        self.assertIn(stack_lock_module.DIR_KEY, result.stderr)

    def test_second_process_is_blocked_but_holder_token_can_reenter(self):
        from stack_lock import stack_lock, KEY
        helper = str(Path(__file__).resolve().parents[1] / 'bin/stack_lock.py')
        with stack_lock():
            # No token: this is an independent stack operation.
            independent = subprocess.run([sys.executable, helper, sys.executable, '-c', 'pass'],
                                         env=self.isolated_env(), capture_output=True)
            self.assertEqual(independent.returncode, 2)
            forged = subprocess.run([sys.executable, helper, sys.executable, '-c', 'pass'],
                                    env=self.isolated_env(**{KEY: 'not-the-holder-token'}), capture_output=True)
            self.assertEqual(forged.returncode, 2)
            nested = subprocess.run([sys.executable, helper, sys.executable, '-c', 'pass'],
                                    env=self.isolated_env(**{KEY: os.environ[KEY]}), capture_output=True)
            self.assertEqual(nested.returncode, 0)
        after = subprocess.run([sys.executable, helper, sys.executable, '-c', 'pass'],
                               env=self.isolated_env(), capture_output=True)
        self.assertEqual(after.returncode, 0)


class OutcomeTests(unittest.TestCase):
    TWO = ('entry.spec.ts', 'local-baseline.spec.ts')

    def assess(self, summary, reports, code=0, files=TWO, mode=None):
        return adapter.assess(summary, reports, code, expected_for(*files), BASE, mode)

    def assert_blocked(self, summary, reports, **kwargs):
        self.assertEqual(self.assess(summary, reports, **kwargs), ('BLOCKED', 2))

    def test_complete_reports_and_zero_code(self):
        self.assertEqual(self.assess(*successful_run(self.TWO)), ('PASS', 0))

    def test_fail_and_blocked_preserved(self):
        for status, code in [('FAIL', 1), ('BLOCKED', 2)]:
            self.assertEqual(self.assess({'status': status}, {}, code=code), (status, code))

    def test_no_false_pass_from_the_summary(self):
        zero = {'planned': 0, 'passed': 0, 'failed': 0, 'notRun': 0}
        changes = [{'status': 'NOT RUN'}, {'profile': 'dev'}, {'scope': 'suite-full'}, {'scope': 'suite-not-started'},
                   {'target': 'http://unapproved/'}, {'suiteSelection': 'local'}, {'selection': {'grep': '(filter omitted)'}},
                   {'paidTestsSkipped': ['entry.spec.ts']}, {'filteredOutByGrep': ['entry.spec.ts']},
                   {'results': []}, {'counts': zero},
                   {'counts': {'planned': 2, 'passed': 2, 'failed': 1}}, {'counts': {'planned': 2, 'passed': 2, 'notRun': 1}}]
        for change in changes:
            summary, reports = successful_run(self.TWO)
            summary.update(change)
            with self.subTest(change=change):
                self.assert_blocked(summary, reports)
        for change in ({'status': 'NOT RUN'}, {'file': 'discovery-map.spec.ts'}, {'file': 'entry.spec.ts'}, {'report': None},
                       {'notPassed': ['FAIL x']}, {'scenarios': {'planned': 2, 'passed': 1}}):
            summary, reports = successful_run(self.TWO)
            summary['results'][1].update(change)
            with self.subTest(result=change):
                self.assert_blocked(summary, reports)
        self.assert_blocked(*successful_run(self.TWO), code=1)
        self.assert_blocked({}, {})

    def test_no_false_pass_from_a_file_report(self):
        changes = [{'status': 'FAIL'}, {'profile': 'dev'}, {'scope': 'runner-contract-only'}, {'requiredScenarioIds': []},
                   {'execution': {'discovered': []}}, {'execution': None}, {'target': 'http://unapproved/'},
                   {'file': 'entry.spec.ts'}, {'counts': {'executed': 0, 'passed': 0}}]
        for key in ('failed', 'skipped', 'retries', 'flaky', 'notRun', 'expectedFailures'):
            changes.append({'counts': {'executed': 1, 'passed': 1, key: 1}})
        for change in changes:
            summary, reports = successful_run(self.TWO)
            reports['run-1'].update(change)
            with self.subTest(change=change):
                self.assert_blocked(summary, reports)

    def test_missing_extra_or_swapped_reports_block(self):
        summary, reports = successful_run(self.TWO)
        self.assert_blocked(summary, {'run-0': reports['run-0']})
        self.assert_blocked(summary, {**reports, 'run-2': reports['run-0']})
        self.assert_blocked(summary, {'run-0': reports['run-1'], 'run-1': reports['run-0']})
        self.assert_blocked(summary, reports, files=('entry.spec.ts',))
        self.assert_blocked(*successful_run(('entry.spec.ts',)))
        self.assertEqual(adapter.assess(*successful_run(()), 0, {}, BASE), ('BLOCKED', 2))


class InvocationBase(unittest.TestCase):
    """Atrapy silnika i runnera wspólne dla testów wywołania adaptera."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / 'source'
        (self.source / 'config').mkdir(parents=True)
        (self.source / 'config/llm-scripts').mkdir()
        (self.source / 'config/llm-scripts/main.json').write_text('{}')
        (self.source / 'package.json').write_text(json.dumps({'devDependencies': {'@playwright/test': '1.60.0'}}))
        self.calls = []
        self.file_config = json.loads(json.dumps(FILE_CONFIG))
        self.tamper = None
        self.active_contract = "fixture-index-slot-v1"
        self.test_code = 0
        self.no_report = False
        self.interrupt = False
        self.not_ready = False
        self.runtime_drift = False
        self.runner_completed = False
        self.ai_label = 'deterministic'
        self.ai_running = []
        self.ai_started_during_run = []
        self.old_e2e = False
        self.up_env = []
        self.args = type('Args', (), dict(engine='docker', project='isolated', files='entry.spec.ts',
              e2e_repo=str(self.source), stack_mode='existing', fixture=None, base_url='http://127.0.0.1:4200', lock_dir=str(self.root / 'locks'),
              readiness_timeout=1, test_timeout=1, start_timeout=1, ai_mode='deterministic'))()
        self.addCleanup(patch.stopall)
        patch.dict(os.environ).start()
        patch.object(adapter.sys, 'stdout', new_callable=io.StringIO).start()
        patch.object(adapter.platform, 'platform', return_value='test-platform').start()
        patch.object(adapter, 'ROOT', self.root).start()
        patch.object(adapter, 'SYNTHETIC_DIR', self.root / '.synthetic-seed').start()
        patch.object(adapter.shutil, 'which', return_value='/engine').start()
        patch.object(adapter, 'command', side_effect=self.command).start()
        patch.object(adapter.subprocess, 'Popen', side_effect=self.popen).start()
        patch.object(adapter, 'git', side_effect=lambda repo, *a: '' if a[0] == 'status' else 'abc123').start()
        # Izolacja od .env i od cache w repozytorium: testy dostają mały, wypełniony cache i brak pliku .env operatora.
        os.environ.pop('EVENT_MAP_ENV_FILE', None)
        os.environ.pop(adapter.EMBEDDINGS_CACHE_MODE_KEY, None)
        self.cache = self.root / 'embeddings-cache'
        self.cache.mkdir()
        (self.cache / 'manifest.json').write_text(embeddings_cache.manifest_text(embeddings_cache.empty_manifest()))
        embeddings_cache.merge(self.cache, [cache_entry('Test', 'document'), cache_entry('jazz', 'query')],
                               lock=self.root / 'cache.lock')
        patch.object(adapter.embeddings_cache, 'CACHE_DIR', self.cache).start()

    def command(self, args, **kwargs):
        self.calls.append(args)
        output = ''
        if 'version' in args:
            output = '5.1.4\n'
        if 'clone' in args:
            dest = Path(args[-1]); (dest / 'config').mkdir(parents=True)
            if self.file_config is not None:
                (dest / 'config/test-files.json').write_text(json.dumps(self.file_config))
            if self.active_contract is not None:
                (dest / 'config/dependencies.json').write_text(json.dumps({'activeAttestationContract': self.active_contract}))
            (dest / 'config/scenarios.json').write_text(json.dumps({'scenarios': [
                {'id': scenario_id(file), 'required': True, 'profiles': ['local'], 'file': file} for file in FILE_CONFIG]}))
        if 'up' in args:
            self.up_env.append(dict(os.environ))
        if 'ps' in args:
            output = ('d' if self.runtime_drift and self.runner_completed else 'a') * 64
        if args[1:2] == ['ps'] and '--filter' in args:
            # Kontenery usług AI projektu wg etykiet Compose (tryb off mierzy ich brak).
            service = args[-1].rsplit('=', 1)[1]
            self.assertIn('-aq', args)
            self.assertIn('label=com.docker.compose.project=' + self.args.project, args)
            output = 'e' * 64 if service in self.ai_running or (self.runner_completed and service in self.ai_started_during_run) else ''
        if args[:3] == [self.args.engine, 'image', 'inspect']:
            output = 'b' * 40
        elif 'inspect' in args and 'com.event-map.ai-mode' in args[3]:
            # Tryb AI wolno czytać tylko z etykiety, nigdy z Config.Env.
            self.assertNotIn('Config.Env', args[3])
            output = self.ai_label
        elif 'inspect' in args and args[3] == '{{.Image}}':
            output = 'sha256:' + 'c' * 64
        elif 'inspect' in args:
            # Health-less services must not access an optional missing map key.
            self.assertNotIn('if .State.Health', args[3])
            self.assertIn(args[3], ['{{.State.Status}}', '{{.State.Status}} {{.State.Health.Status}}'])
            output = ('running healthy' if not self.not_ready else 'running starting') if '.State.Health.Status' in args[3] else 'running'
        return subprocess.CompletedProcess(args, 0, output)

    def popen(self, invocation, **kwargs):
        self.calls.append(invocation)
        outer = self
        class Child:
            def wait(self, timeout):
                if outer.interrupt:
                    raise InterruptedError(signal.SIGTERM)
                if not outer.no_report:
                    workspace = next(x.split('src=')[1].split(',dst=')[0] for x in invocation if 'dst=/workspace' in x)
                    files = invocation[invocation.index('--file') + 1].split(',')
                    summary, reports = successful_run(files, outer.args.base_url)
                    if any(arg == 'E2E_AI_MODE=off' for arg in invocation) and not outer.old_e2e:
                        for report in reports.values():
                            report['aiMode'] = {'requested': 'off', 'suite': 'none', 'observed': 'not-probed', 'maxTurns': None}
                    if outer.test_code:
                        summary['status'] = 'FAIL'
                    reports['summary'] = summary
                    for report in reports.values():
                        report['suite'] = {'sha': 'abc123', 'dirty': False}
                    if outer.tamper:
                        outer.tamper(reports)
                    for name, report in reports.items():
                        report_dir = Path(workspace) / 'reports' / name
                        report_dir.mkdir(parents=True)
                        (report_dir / 'report.json').write_text(json.dumps(report))
                outer.runner_completed = True
                return outer.test_code
            def poll(self): return 0
        return Child()

    def result(self):
        files = list((self.root / 'reports').glob('*/orchestration.json'))
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].stat().st_mode & 0o777, 0o600)
        self.assertEqual(files[0].parent.stat().st_mode & 0o777, 0o700)
        return json.loads(files[0].read_text())


class InvocationTests(InvocationBase):
    def test_runtime_recreation_during_suite_cannot_claim_pass(self):
        self.runtime_drift = True
        self.assertEqual(adapter.run(self.args), 2)
        self.assertEqual(self.result()['status'], 'BLOCKED')
        self.assertEqual(self.result()['reason'], 'RUNTIME_CHANGED_DURING_RUN')

    def test_stack_busy_cannot_start_runner(self):
        with patch.object(adapter, 'stack_lock', side_effect=BlockingIOError):
            self.assertEqual(adapter.run(self.args), 2)
        self.assertFalse(any(call[:2] == ['docker', 'run'] for call in self.calls))

    def test_existing_pass_and_scoped_cleanup(self):
        self.assertEqual(adapter.run(self.args), 0)
        self.assertEqual(self.result()['status'], 'PASS')
        self.assertEqual(self.result()['services']['ui']['imageId'], 'sha256:' + 'c' * 64)
        self.assertEqual(self.result()['services']['backend']['sourceSHA'], 'b' * 40)
        self.assertFalse(any('up' in call or 'down' in call or '--volumes' in call or 'secrets' in call for call in self.calls))
        invocation = next(c for c in self.calls if c[:2] == ['docker', 'run'])
        self.assertIn('isolated_event-map', invocation)
        self.assertIn('--user', invocation)
        self.assertFalse(any('/run/secrets' in arg for arg in invocation))
        self.assertIn('rm', self.calls[-1])


    def test_runtime_without_source_label_reports_null_not_checkout_sha(self):
        self.assertEqual(adapter.run(self.args), 0)
        calls = lambda args, **kwargs: subprocess.CompletedProcess(args, 0, 'sha256:'+'a'*64 if args[1] == 'inspect' else '<no value>')
        with patch.object(adapter, 'command', side_effect=calls):
            version = adapter.runtime_version('docker', 'd'*64)
        self.assertIsNone(version['sourceSHA'])
        self.assertEqual(version['imageId'], 'sha256:'+'a'*64)

    def test_missing_runtime_image_id_blocks(self):
        with patch.object(adapter, 'command', return_value=subprocess.CompletedProcess([], 0, 'unknown')):
            with self.assertRaisesRegex(adapter.Blocked, 'RUNTIME_IMAGE_ID_UNAVAILABLE'):
                adapter.runtime_version('docker', 'd'*64)

    def test_podman_keep_id(self):
        self.args.engine = 'podman'
        self.assertEqual(adapter.run(self.args), 0)
        self.assertIn('--userns=keep-id', next(c for c in self.calls if c[:2] == ['podman', 'run']))

    def test_unavailable_engine_not_run(self):
        with patch.object(adapter.shutil, 'which', return_value=None):
            self.assertEqual(adapter.run(self.args), 2)
        self.assertIn('NOT_RUN', self.result()['reason'])
        self.assertEqual(self.calls, [])

    def test_container_budget_exceeds_full_suite_budget(self):
        self.file_config['entry.spec.ts']['timeoutMs'] = 900_000
        self.args.test_timeout = None
        self.assertEqual(adapter.run(self.args), 0)
        self.assertEqual(self.result()['testTimeoutSeconds'], 1530)

    def private_fixture(self, index=True):
        fixture = self.root / 'fixture.json'; fixture.write_text('secret-canary'); fixture.chmod(0o600)
        self.args.fixture = str(fixture)
        if index:
            (self.root / 'index-state').mkdir(mode=0o700)
            (self.root / 'index-state/datasets').mkdir(mode=0o700)
        return fixture

    def test_all_files_run_in_one_invocation_with_summed_budget(self):
        self.private_fixture()
        self.args.files = ','.join(FILE_CONFIG)
        self.args.test_timeout = None
        self.assertEqual(adapter.run(self.args), 0)
        report = self.result()
        self.assertEqual(report['testTimeoutSeconds'], 120 + 240 + 1200 + 1200 + 4 * 30 + 600)
        self.assertEqual(sorted(report['fileReports']), sorted(FILE_CONFIG))
        self.assertTrue((next((self.root / 'reports').iterdir()) / report['suiteReport']).is_file())
        invocation = next(c for c in self.calls if c[:2] == ['docker', 'run'])
        start = invocation.index('/opt/event-map/run-ui-container')
        self.assertEqual(invocation[start + 1:], [BASE, 'dev', '--file', self.args.files, '--fixture', '/run/e2e-fixture.json'])

    def test_unsupported_files_block_before_any_engine_call(self):
        for files in ('', 'auth.spec.ts', 'entry.spec.ts,', 'entry.spec.ts,entry.spec.ts', 'tests/entry.spec.ts',
                      'entry.spec.ts,ai-evi.spec.ts'):
            with self.subTest(files=files):
                self.args.files = files; self.args.stack_mode = 'start'
                shutil.rmtree(self.root / 'reports', ignore_errors=True)
                self.assertEqual(adapter.run(self.args), 2)
                self.assertEqual(self.result()['reason'], 'FILES_NOT_SUPPORTED')
                self.assertEqual(self.calls, [])

    def test_file_configuration_must_describe_a_dev_file(self):
        self.args.stack_mode = 'start'
        for config, reason in ((None, 'SUITE_CONFIG_UNAVAILABLE'), ({}, 'SUITE_CONFIG_UNAVAILABLE'),
                               ({'entry.spec.ts': {**FILE_CONFIG['entry.spec.ts'], 'suite': 'local'}}, 'SUITE_CONFIG_UNAVAILABLE'),
                               ({'entry.spec.ts': {**FILE_CONFIG['entry.spec.ts'], 'timeoutMs': 0}}, 'SUITE_TIMEOUT_INVALID')):
            with self.subTest(config=config):
                self.file_config = config
                shutil.rmtree(self.root / 'reports', ignore_errors=True)
                self.assertEqual(adapter.run(self.args), 2)
                self.assertEqual(self.result()['reason'], reason)
                self.assertFalse(any('up' in c or 'run' in c for c in self.calls))

    def test_local_baseline_needs_fixture_but_no_index_attestation(self):
        self.args.files = 'local-baseline.spec.ts'
        self.active_contract = None
        fixture = self.private_fixture(index=False)
        self.assertEqual(adapter.run(self.args), 0)
        invocation = next(c for c in self.calls if c[:2] == ['docker', 'run'])
        self.assertIn(f'type=bind,src={fixture},dst=/run/e2e-fixture.json,readonly', invocation)
        self.assertFalse(any('/run/index-state' in arg for arg in invocation))

    def test_incomplete_or_extra_reports_block(self):
        self.private_fixture(index=False)
        self.args.files = 'entry.spec.ts,local-baseline.spec.ts'

        def extra(reports):
            reports['stray'] = dict(reports['run-0'])

        def stale(reports):
            reports['run-1']['suite'] = {'sha': 'other', 'dirty': False}

        def dirty(reports):
            reports['summary']['suite'] = {'sha': 'abc123', 'dirty': True}

        for tamper, reason in ((lambda r: r.pop('run-1'), 'RUNNER_REPORT_UNAVAILABLE'),
                               (lambda r: r.pop('summary'), 'RUNNER_REPORT_UNAVAILABLE'),
                               (extra, 'RUNNER_REPORT_UNAVAILABLE'), (stale, 'SUITE_VERSION_MISMATCH'),
                               (dirty, 'SUITE_VERSION_MISMATCH')):
            with self.subTest(reason=reason):
                self.tamper = tamper
                shutil.rmtree(self.root / 'reports', ignore_errors=True)
                self.assertEqual(adapter.run(self.args), 2)
                self.assertEqual((self.result()['status'], self.result()['reason']), ('BLOCKED', reason))

    def test_podman_uses_its_own_version_template(self):
        self.args.engine = 'podman'
        adapter.run(self.args)
        self.assertIn(['podman', 'info', '--format', '{{.Version.Version}}'], self.calls)

    def test_provider_version_uses_same_wrapper_as_runtime_operations(self):
        self.args.engine = 'podman'
        for provider in (None, '/explicit/provider'):
            self.calls.clear()
            if provider is None:
                os.environ.pop('PODMAN_COMPOSE_PROVIDER', None)
            else:
                os.environ['PODMAN_COMPOSE_PROVIDER'] = provider
            adapter.run(self.args)
            wrapper = str(self.root / 'bin/compose')
            self.assertIn([wrapper, '-p', 'isolated', '-f', str(self.root / 'compose.yaml'), 'version', '--short'], self.calls)
            self.assertFalse(any(c[:3] == ['podman', 'compose', 'version'] for c in self.calls))
            report = max((self.root / 'reports').glob('*/orchestration.json'), key=lambda p: p.stat().st_mtime_ns)
            self.assertEqual(json.loads(report.read_text())['composeProviderVersion'], '5.1.4')
            self.assertTrue(any(c[0] == wrapper and 'ps' in c for c in self.calls))
            if provider is not None:
                self.assertEqual(os.environ['PODMAN_COMPOSE_PROVIDER'], provider)

    def test_shared_lock_mount_and_explicit_origin(self):
        self.args.base_url = 'http://localhost:4200'
        adapter.run(self.args)
        invocation = next(c for c in self.calls if c[:2] == ['docker', 'run'])
        self.assertIn('E2E_LOCK_DIR=/run/e2e-locks', invocation)
        self.assertIn(f'type=bind,src={self.root / "locks"},dst=/run/e2e-locks', invocation)
        self.assertIn('http://localhost:4200', invocation)
        self.assertEqual((self.root / 'locks').stat().st_mode & 0o777, 0o700)

    def test_bad_lock_permissions_block_before_start(self):
        locks = self.root / 'locks'; locks.mkdir(); locks.chmod(0o755)
        self.args.stack_mode = 'start'
        self.assertEqual(adapter.run(self.args), 2)
        self.assertEqual(self.result()['reason'], 'LOCK_DIRECTORY_INVALID')
        self.assertFalse(any('up' in c for c in self.calls))

    def test_dirty_checkout_is_not_silently_cloned(self):
        with patch.object(adapter, 'git', return_value=' M tracked-file'):
            self.assertEqual(adapter.run(self.args), 2)
        self.assertEqual(self.result()['reason'], 'E2E_CHECKOUT_DIRTY')
        self.assertFalse(any('clone' in c for c in self.calls))

    def test_runner_timeout_is_blocked_and_cleanup_runs(self):
        class TimeoutChild:
            def wait(self, timeout): raise subprocess.TimeoutExpired('engine', timeout)
            def poll(self): return 0
        with patch.object(adapter.subprocess, 'Popen', return_value=TimeoutChild()):
            self.assertEqual(adapter.run(self.args), 2)
        self.assertEqual(self.result()['reason'], 'RUNNER_TIMEOUT')
        self.assertEqual(self.calls[-1][:3], ['docker', 'rm', '-f'])

    def test_test_failure_is_nonzero(self):
        self.test_code = 1
        self.assertEqual(adapter.run(self.args), 1)
        self.assertEqual(self.result()['status'], 'FAIL')

    def test_missing_report_blocks(self):
        self.no_report = True
        self.assertEqual(adapter.run(self.args), 2)
        self.assertEqual(self.result()['reason'], 'RUNNER_REPORT_UNAVAILABLE')

    def test_signal_keeps_diagnostics_and_removes_only_runner(self):
        self.interrupt = True
        self.assertEqual(adapter.run(self.args), 143)
        self.assertEqual(self.result()['reason'], 'INTERRUPTED')
        self.assertEqual(self.calls[-1][:3], ['docker', 'rm', '-f'])

    def test_readiness_timeout_does_not_start_runner(self):
        self.not_ready = True
        with patch.object(adapter.time, 'monotonic', side_effect=[0, 2]):
            self.assertEqual(adapter.run(self.args), 2)
        self.assertEqual(self.result()['reason'], 'STACK_READINESS_TIMEOUT')
        self.assertFalse(any('run' in c for c in self.calls))

    def test_start_is_explicit_and_never_resets(self):
        self.args.stack_mode = 'start'
        self.assertEqual(adapter.run(self.args), 0)
        starts = [c for c in self.calls if 'up' in c]
        self.assertEqual(len(starts), 1)
        self.assertIn('--build', starts[0])
        self.assertFalse(any('down' in c or '--volumes' in c for c in self.calls))

    def test_fixture_required_before_stack_start(self):
        self.args.files = 'discovery-flows.spec.ts'; self.args.stack_mode = 'start'
        self.assertEqual(adapter.run(self.args), 2)
        self.assertEqual(self.result()['reason'], 'FIXTURE_FILE_REQUIRED')
        self.assertFalse(any('up' in c for c in self.calls))

    def test_fixture_is_readonly_and_no_content_read(self):
        self.args.files = 'discovery-flows.spec.ts'
        fixture = self.root / 'fixture.json'; fixture.write_text('secret-canary'); fixture.chmod(0o600)
        self.args.fixture = str(fixture)
        (self.root / 'index-state').mkdir(mode=0o700)
        (self.root / 'index-state/datasets').mkdir(mode=0o700)
        adapter.run(self.args)
        invocation = next(c for c in self.calls if c[:2] == ['docker', 'run'])
        self.assertIn(f'type=bind,src={fixture},dst=/run/e2e-fixture.json,readonly', invocation)
        self.assertIn(f'type=bind,src={self.root / "index-state/datasets"},dst=/run/index-state/datasets,readonly', invocation)
        self.assertNotIn(f'type=bind,src={fixture.parent},', ' '.join(invocation))
        self.assertNotIn('secret-canary', json.dumps(self.result()))


    def test_active_attestation_mount_is_directory_only_for_both_engines(self):
        self.args.engine = 'podman'
        self.args.files = 'discovery-map.spec.ts'
        fixture = self.root / 'fixture.json'; fixture.write_text('unreadable-as-json-canary'); fixture.chmod(0o600)
        self.args.fixture = str(fixture)
        state = self.root / 'index-state'; state.mkdir(mode=0o700)
        datasets = state / 'datasets'; datasets.mkdir(mode=0o700)
        adapter.run(self.args)
        invocation = next(c for c in self.calls if c[:2] == ['podman', 'run'])
        self.assertIn(f'type=bind,src={datasets},dst=/run/index-state/datasets,readonly', invocation)
        self.assertFalse(any('-attestation.json' in arg for arg in invocation))
        self.assertIn('/run/e2e-fixture.json', invocation)

    def test_synthetic_catalog_directory_is_optional_and_mounted_read_only(self):
        adapter.run(self.args)
        invocation = next(c for c in self.calls if c[:2] == ['docker', 'run'])
        self.assertFalse(any('synthetic-seed' in arg for arg in invocation))
        self.calls.clear()
        catalog = self.root / '.synthetic-seed'; catalog.mkdir()
        adapter.run(self.args)
        invocation = next(c for c in self.calls if c[:2] == ['docker', 'run'])
        self.assertIn(f'type=bind,src={catalog},dst=/run/synthetic-seed,readonly', invocation)
        self.assertIn('E2E_SYNTHETIC_CATALOG=/run/synthetic-seed/catalog.json', invocation)
        self.calls.clear()
        catalog.rmdir(); catalog.symlink_to(self.root, target_is_directory=True)
        self.assertEqual(adapter.run(self.args), 2)
        self.assertFalse(any(c[:2] == ['docker', 'run'] for c in self.calls))

    def test_missing_private_slot_directory_blocks_before_stack_mutation(self):
        self.args.files = 'discovery-flows.spec.ts'; self.args.stack_mode = 'start'
        fixture = self.root / 'fixture.json'; fixture.write_text('secret-canary'); fixture.chmod(0o600)
        self.args.fixture = str(fixture)
        self.assertEqual(adapter.run(self.args), 2)
        self.assertEqual(self.result()['reason'], 'INDEX_ATTESTATION_DIRECTORY_INVALID')
        self.assertFalse(any('up' in c or 'run' in c for c in self.calls))

    def test_slot_ancestors_permissions_owner_and_symlinks_fail_closed(self):
        self.args.files = 'discovery-flows.spec.ts'
        fixture = self.root / 'fixture.json'; fixture.write_text('secret-canary'); fixture.chmod(0o600)
        self.args.fixture = str(fixture)
        state = self.root / 'index-state'; state.mkdir(mode=0o700)
        datasets = state / 'datasets'; datasets.mkdir(mode=0o700)
        for directory in (state, datasets):
            directory.chmod(0o755)
            with self.subTest(mode=directory.name):
                self.assertEqual(adapter.run(self.args), 2)
            directory.chmod(0o700)
        datasets.rmdir(); datasets.symlink_to(self.root, target_is_directory=True)
        self.assertEqual(adapter.run(self.args), 2)
        datasets.unlink(); state.rmdir(); state.symlink_to(self.root, target_is_directory=True)
        self.assertEqual(adapter.run(self.args), 2)
        self.assertFalse(any('run' in c for c in self.calls))

    def test_foreign_owned_slot_directory_is_rejected_before_runner(self):
        self.args.files = 'discovery-flows.spec.ts'
        fixture = self.root / 'fixture.json'; fixture.write_text('secret-canary'); fixture.chmod(0o600)
        self.args.fixture = str(fixture)
        (self.root / 'index-state').mkdir(mode=0o700)
        (self.root / 'index-state/datasets').mkdir(mode=0o700)
        with patch.object(adapter.os, 'getuid', return_value=999999):
            self.assertEqual(adapter.run(self.args), 2)
        self.assertEqual(self.result()['reason'], 'INDEX_ATTESTATION_DIRECTORY_INVALID')
        self.assertFalse(any('run' in c for c in self.calls))

    def test_old_or_unknown_e2e_contract_blocks_before_stack_start(self):
        self.args.files = 'discovery-flows.spec.ts'; self.args.stack_mode = 'start'
        fixture = self.root / 'fixture.json'; fixture.write_text('secret-canary'); fixture.chmod(0o600)
        self.args.fixture = str(fixture)
        self.active_contract = None
        self.assertEqual(adapter.run(self.args), 2)
        self.assertEqual(self.result()['reason'], 'INDEX_ATTESTATION_CONTRACT_UNSUPPORTED')
        self.assertFalse(any('up' in c or 'run' in c for c in self.calls))

    def test_wrong_e2e_contract_blocks_discovery_before_runner(self):
        self.args.files = 'discovery-map.spec.ts'
        fixture = self.root / 'fixture.json'; fixture.write_text('secret-canary'); fixture.chmod(0o600)
        self.args.fixture = str(fixture)
        self.active_contract = 'future-unknown-slot'
        self.assertEqual(adapter.run(self.args), 2)
        self.assertEqual(self.result()['reason'], 'INDEX_ATTESTATION_CONTRACT_UNSUPPORTED')
        self.assertFalse(any('run' in c for c in self.calls))

    def test_entry_does_not_mount_or_require_index_attestation(self):
        (self.root / 'index-state').mkdir(mode=0o755)
        self.active_contract = None
        self.assertEqual(adapter.run(self.args), 0)
        invocation = next(c for c in self.calls if c[:2] == ['docker', 'run'])
        self.assertFalse(any('/run/index-state' in arg for arg in invocation))
        # Direct docker calls (Playwright image) use the private stack Docker config, as bin/compose does.
        self.assertEqual(os.environ['DOCKER_CONFIG'],
                         str(Path(os.environ['XDG_CACHE_HOME']) / 'event-map' / 'docker-config'))


class AiModeTests(InvocationBase):
    """Przełącznik trybu AI: domyślnie deterministic, live tylko na żądanie, potwierdzenie etykietą."""

    def run_adapter(self, **changes):
        for key, value in changes.items():
            setattr(self.args, key, value)
        return adapter.run(self.args), self.result()

    def runner_started(self):
        return any(c[:2] == ['docker', 'run'] for c in self.calls)

    def test_start_defaults_to_deterministic_stack_env(self):
        code, report = self.run_adapter(stack_mode='start')
        self.assertEqual(code, 0)
        env = self.up_env[0]
        self.assertEqual(env['EVENT_MAP_AI_MODE'], 'deterministic')
        self.assertEqual(env['LLM_SCRIPT_FILE'], 'main.json')
        self.assertEqual(env['LLM_SCRIPTS_DIR'], str(self.source.resolve() / 'config/llm-scripts'))
        self.assertNotIn('/reports/', env['LLM_SCRIPTS_DIR'])
        self.assertEqual(report['aiMode'], {'requested': 'deterministic', 'observed': 'deterministic'})

    def test_start_sets_e2e_search_limit_unless_operator_set_it(self):
        key = adapter.SEARCH_LIMIT_KEY
        for preset, expected in ((None, adapter.E2E_SEARCH_REQUESTS_PER_WINDOW), ('', adapter.E2E_SEARCH_REQUESTS_PER_WINDOW), ('7', '7')):
            with self.subTest(preset=preset), patch.dict(os.environ):
                os.environ.pop(key, None)
                if preset is not None:
                    os.environ[key] = preset
                self.up_env.clear()
                shutil.rmtree(self.root / 'reports', ignore_errors=True)
                code, _report = self.run_adapter(stack_mode='start')
                self.assertEqual(code, 0)
                self.assertEqual(self.up_env[0][key], expected)

    def test_start_sets_cache_only_embeddings_unless_operator_set_a_mode(self):
        key = adapter.EMBEDDINGS_CACHE_MODE_KEY
        for preset, expected in ((None, 'cache-only'), ('', 'cache-only'), ('off', 'off')):
            with self.subTest(preset=preset), patch.dict(os.environ):
                os.environ.pop(key, None)
                if preset is not None:
                    os.environ[key] = preset
                self.up_env.clear()
                shutil.rmtree(self.root / 'reports', ignore_errors=True)
                code, _report = self.run_adapter(stack_mode='start')
                self.assertEqual(code, 0)
                self.assertEqual(self.up_env[0][key], expected)

    def test_start_with_a_broken_embeddings_cache_is_blocked_before_the_stack(self):
        broken = self.root / 'broken-cache'
        broken.mkdir()
        (broken / 'manifest.json').write_text('{}')
        with patch.dict(os.environ), patch.object(adapter.embeddings_cache, 'CACHE_DIR', broken):
            os.environ.pop(adapter.EMBEDDINGS_CACHE_MODE_KEY, None)
            code, report = self.run_adapter(stack_mode='start')
        self.assertEqual((code, report['reason']), (2, 'EMBEDDINGS_CACHE_INVALID'))
        self.assertEqual(self.up_env, [])

    def empty_cache(self, queries_only=False):
        empty = self.root / 'empty-cache'
        shutil.rmtree(empty, ignore_errors=True)
        empty.mkdir()
        (empty / 'manifest.json').write_text(embeddings_cache.manifest_text(embeddings_cache.empty_manifest()))
        if queries_only:
            embeddings_cache.merge(empty, [cache_entry('jazz', 'query')], lock=self.root / 'empty.lock')
        return empty

    def test_start_with_an_empty_embeddings_cache_is_blocked_with_a_hint(self):
        for queries_only in (False, True):
            with self.subTest(queries_only=queries_only), patch.dict(os.environ), \
                    patch.object(adapter.embeddings_cache, 'CACHE_DIR', self.empty_cache(queries_only)), \
                    patch.object(adapter.sys, 'stderr', new_callable=io.StringIO) as stderr:
                shutil.rmtree(self.root / 'reports', ignore_errors=True)
                os.environ.pop(adapter.EMBEDDINGS_CACHE_MODE_KEY, None)
                code, report = self.run_adapter(stack_mode='start')
            self.assertEqual((code, report['reason']), (2, 'EMBEDDINGS_CACHE_EMPTY'))
            self.assertEqual(self.up_env, [])
            self.assertIn('make embeddings-cache-fill', stderr.getvalue())
            self.assertIn('EVENT_MAP_EMBEDDINGS_CACHE_MODE=off make test-e2e', stderr.getvalue())

    def test_operator_off_skips_the_cache_preflight_for_an_empty_cache(self):
        with patch.dict(os.environ), patch.object(adapter.embeddings_cache, 'CACHE_DIR', self.empty_cache()):
            os.environ[adapter.EMBEDDINGS_CACHE_MODE_KEY] = 'off'
            code, _ = self.run_adapter(stack_mode='start')
        self.assertEqual(code, 0)
        self.assertEqual(self.up_env[0][adapter.EMBEDDINGS_CACHE_MODE_KEY], 'off')

    def test_mode_from_env_file_is_not_overridden_and_skips_the_preflight(self):
        env_file = self.root / 'operator.env'
        env_file.write_text('# komentarz\nEVENT_MAP_EMBEDDINGS_CACHE_MODE="off" # operator\n')
        with patch.dict(os.environ), patch.object(adapter.embeddings_cache, 'CACHE_DIR', self.empty_cache()):
            os.environ['EVENT_MAP_ENV_FILE'] = str(env_file)
            code, _ = self.run_adapter(stack_mode='start')
            self.assertEqual(code, 0)
            self.assertNotIn(adapter.EMBEDDINGS_CACHE_MODE_KEY, self.up_env[0])

    def test_cache_only_from_env_file_gets_the_preflight(self):
        env_file = self.root / 'operator.env'
        env_file.write_text('EVENT_MAP_EMBEDDINGS_CACHE_MODE=cache-only\n')
        with patch.dict(os.environ), patch.object(adapter.embeddings_cache, 'CACHE_DIR', self.empty_cache()):
            os.environ['EVENT_MAP_ENV_FILE'] = str(env_file)
            code, report = self.run_adapter(stack_mode='start')
        self.assertEqual((code, report['reason']), (2, 'EMBEDDINGS_CACHE_EMPTY'))

    def test_dotenv_setting_follows_the_shell_reader(self):
        env_file = self.root / 'x.env'
        env_file.write_text("A=1\n  EVENT_MAP_EMBEDDINGS_CACHE_MODE = 'off'\nEVENT_MAP_EMBEDDINGS_CACHE_MODE=cache-only # c\n")
        self.assertEqual(adapter.dotenv_setting('EVENT_MAP_EMBEDDINGS_CACHE_MODE', env_file), 'cache-only')
        self.assertEqual(adapter.dotenv_setting('MISSING', env_file), '')
        self.assertEqual(adapter.dotenv_setting('A', self.root / 'absent.env'), '')
        self.assertEqual(adapter.e2e_embeddings_cache_env({}, env_file), {})
        self.assertEqual(adapter.e2e_embeddings_cache_env({}, self.root / 'absent.env'),
                         {adapter.EMBEDDINGS_CACHE_MODE_KEY: 'cache-only'})
        self.assertEqual(adapter.e2e_embeddings_cache_env({adapter.EMBEDDINGS_CACHE_MODE_KEY: '  '}, self.root / 'absent.env'),
                         {adapter.EMBEDDINGS_CACHE_MODE_KEY: 'cache-only'})

    def test_existing_stack_and_live_mode_do_not_set_the_embeddings_mode(self):
        key = adapter.EMBEDDINGS_CACHE_MODE_KEY
        with patch.dict(os.environ):
            os.environ.pop(key, None)
            self.run_adapter(stack_mode='existing')
            self.assertNotIn(key, os.environ)
            self.ai_label = ''
            shutil.rmtree(self.root / 'reports', ignore_errors=True)
            self.run_adapter(stack_mode='start', ai_mode='live')
            self.assertNotIn(key, os.environ)

    def test_existing_stack_keeps_the_operator_search_limit(self):
        key = adapter.SEARCH_LIMIT_KEY
        with patch.dict(os.environ):
            os.environ.pop(key, None)
            code, _report = self.run_adapter(stack_mode='existing')
            self.assertEqual(code, 0)
            self.assertNotIn(key, os.environ)

    def test_e2e_search_limit_value_is_a_positive_integer(self):
        self.assertGreater(int(adapter.E2E_SEARCH_REQUESTS_PER_WINDOW), 60)

    def test_missing_or_other_label_blocks_before_runner(self):
        for label in ('', 'other', '<no value>'):
            with self.subTest(label=label):
                self.calls.clear()
                self.ai_label = label
                shutil.rmtree(self.root / 'reports', ignore_errors=True)
                code, report = self.run_adapter()
                self.assertEqual((code, report['reason']), (2, 'AI_MODE_UNCONFIRMED'))
                self.assertFalse(self.runner_started())

    def test_deterministic_label_allows_suite_and_reports_mode(self):
        code, report = self.run_adapter()
        self.assertEqual((code, report['status']), (0, 'PASS'))
        self.assertEqual(report['aiMode'], {'requested': 'deterministic', 'observed': 'deterministic'})
        self.assertTrue(self.runner_started())

    def test_live_with_deterministic_label_is_mismatch(self):
        code, report = self.run_adapter(ai_mode='live')
        self.assertEqual((code, report['reason']), (2, 'AI_MODE_MISMATCH'))
        self.assertEqual(report['aiMode'], {'requested': 'live', 'observed': 'deterministic'})
        self.assertFalse(self.runner_started())

    def test_live_without_label_runs_and_does_not_force_mode(self):
        self.ai_label = ''
        with patch.dict(os.environ):
            for key in ('EVENT_MAP_AI_MODE', 'LLM_SCRIPTS_DIR', 'LLM_SCRIPT_FILE'):
                os.environ.pop(key, None)
            code, report = self.run_adapter(ai_mode='live', stack_mode='start')
        self.assertEqual(code, 0)
        for key in ('EVENT_MAP_AI_MODE', 'LLM_SCRIPTS_DIR', 'LLM_SCRIPT_FILE'):
            self.assertNotIn(key, self.up_env[0])
        self.assertEqual(report['aiMode'], {'requested': 'live', 'observed': 'live'})

    def test_invalid_mode_blocks_before_any_engine_call(self):
        code, report = self.run_adapter(ai_mode='mock')
        self.assertEqual((code, report['reason']), (2, 'AI_MODE_INVALID'))
        self.assertEqual(self.calls, [])

    def parse_ai_mode(self, env):
        loader = importlib.machinery.SourceFileLoader('adapter_env', str(Path(adapter.__file__)))
        module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        with patch.dict(os.environ, env):
            os.environ.pop('E2E_AI_MODE', None) if 'E2E_AI_MODE' not in env else None
            loader.exec_module(module)
            with patch.object(module, 'run', side_effect=lambda a: a.ai_mode), \
                    patch.object(module.sys, 'argv', ['test-ui', '--engine', 'docker', '--e2e-repo', '/x']):
                return module.main()

    def test_cli_default_comes_from_env_or_is_deterministic(self):
        self.assertEqual(self.parse_ai_mode({}), 'deterministic')
        self.assertEqual(self.parse_ai_mode({'E2E_AI_MODE': ''}), 'deterministic')
        self.assertEqual(self.parse_ai_mode({'E2E_AI_MODE': 'live'}), 'live')
        # Zła wartość dociera do run(), który zwraca BLOCKED AI_MODE_INVALID.
        self.assertEqual(self.parse_ai_mode({'E2E_AI_MODE': 'bad'}), 'bad')

    def test_off_start_runs_without_ai_services_and_reports_measured_mode(self):
        with patch.dict(os.environ):
            os.environ.pop('EVENT_MAP_AI_MODE', None)
            code, report = self.run_adapter(ai_mode='off', stack_mode='start')
        self.assertEqual((code, report['status'], report['reason']), (0, 'PASS', 'SUITE_PASS'))
        self.assertEqual(self.up_env[0]['EVENT_MAP_AI_MODE'], 'off')
        self.assertNotIn('LLM_SCRIPT_FILE', self.up_env[0])
        up = next(c for c in self.calls if 'up' in c and 'ps' not in c)
        self.assertEqual(up[up.index('--build') + 1:], ['postgres', 'redis', 'mailhog', 'oauth-local', 'next-to-you', 'next-to-you-ui'])
        self.assertEqual(report['aiMode'], {'requested': 'off', 'observed': 'off', 'absentServices': ['event-ai', 'qdrant'], 'presentServices': []})
        self.assertEqual(report['services']['ai'], 'not deployed (ai-mode off)')
        self.assertNotIn('event-ai', report['runtimeServices'])
        self.assertNotIn('qdrant', report['stackServices'])
        invocation = next(c for c in self.calls if c[:2] == ['docker', 'run'])
        self.assertIn('E2E_AI_MODE=off', invocation)
        # Brak kontenera event-ai: nie czytamy etykiety trybu providera ani nie pytamy Compose o event-ai.
        self.assertFalse(any('com.event-map.ai-mode' in str(c) for c in self.calls))
        self.assertFalse(any(c[-1:] == ['event-ai'] for c in self.calls))
        self.assertIn('ai-mode off: no AI evidence', adapter.sys.stdout.getvalue())

    def test_off_with_existing_stack_sets_view_env_and_measures(self):
        with patch.dict(os.environ):
            os.environ.pop('EVENT_MAP_AI_MODE', None)
            code, report = self.run_adapter(ai_mode='off')
            self.assertEqual(os.environ['EVENT_MAP_AI_MODE'], 'off')
        self.assertEqual((code, report['aiMode']['observed']), (0, 'off'))
        self.assertFalse(any('up' in c and 'ps' not in c for c in self.calls))

    def test_off_blocks_suite_with_ai_before_stack_and_runner(self):
        for ai in ('scripted', 'gated', 'live'):
            with self.subTest(ai=ai):
                self.calls.clear(); self.up_env.clear()
                shutil.rmtree(self.root / 'reports', ignore_errors=True)
                self.file_config['entry.spec.ts']['ai'] = ai
                code, report = self.run_adapter(ai_mode='off', stack_mode='start')
                self.assertEqual((code, report['status'], report['reason']), (2, 'BLOCKED', 'AI_OFF_SUITE_REQUIRES_AI'))
                self.assertEqual(self.up_env, [])
                self.assertFalse(self.runner_started())

    def test_off_blocks_suite_that_needs_event_ai_despite_ai_none(self):
        self.file_config['entry.spec.ts']['needsEventAi'] = True
        code, report = self.run_adapter(ai_mode='off', stack_mode='start')
        self.assertEqual((code, report['reason']), (2, 'AI_OFF_SUITE_REQUIRES_EVENT_AI'))
        self.assertEqual(self.up_env, [])
        self.assertFalse(self.runner_started())

    def test_off_blocks_discovery_files_from_the_real_configuration(self):
        fixture = self.root / 'fixture.json'; fixture.write_text('secret-canary'); fixture.chmod(0o600)
        self.args.fixture = str(fixture)
        code, report = self.run_adapter(ai_mode='off', stack_mode='start', files='entry.spec.ts,discovery-map.spec.ts')
        self.assertEqual((code, report['reason']), (2, 'AI_OFF_SUITE_REQUIRES_EVENT_AI'))
        self.assertEqual(self.up_env, [])
        self.assertFalse(self.runner_started())

    def test_off_with_running_ai_service_is_mismatch_not_pass(self):
        for running in (['event-ai'], ['qdrant'], ['event-ai', 'qdrant']):
            with self.subTest(running=running):
                self.calls.clear()
                shutil.rmtree(self.root / 'reports', ignore_errors=True)
                self.ai_running = running
                code, report = self.run_adapter(ai_mode='off')
                self.assertEqual((code, report['reason']), (2, 'AI_MODE_MISMATCH'))
                self.assertEqual(report['aiMode']['observed'], 'ai-services-present')
                self.assertEqual(report['aiMode']['presentServices'], running)
                self.assertFalse(self.runner_started())

    def test_off_detects_ai_service_created_during_the_run(self):
        self.ai_started_during_run = ['event-ai']
        code, report = self.run_adapter(ai_mode='off')
        self.assertEqual((code, report['reason']), (2, 'RUNTIME_CHANGED_DURING_RUN'))

    def test_off_counts_stopped_ai_containers_as_present(self):
        self.ai_running = ['qdrant']
        code, report = self.run_adapter(ai_mode='off')
        self.assertEqual((code, report['reason']), (2, 'AI_MODE_MISMATCH'))
        self.assertTrue(any('-aq' in c for c in self.calls if c[1:2] == ['ps']))

    def test_off_with_older_e2e_without_off_support_cannot_pass(self):
        self.old_e2e = True
        code, report = self.run_adapter(ai_mode='off')
        self.assertEqual((code, report['status']), (2, 'BLOCKED'))
        self.assertTrue(self.runner_started())

    def test_assess_requires_off_in_every_file_report_only_for_off(self):
        summary, reports = successful_run(('entry.spec.ts', 'local-baseline.spec.ts'))
        check = lambda mode=None: adapter.assess(summary, reports, 0, expected_for('entry.spec.ts', 'local-baseline.spec.ts'), BASE, mode)
        self.assertEqual(check(), ('PASS', 0))
        self.assertEqual(check('live'), ('PASS', 0))
        self.assertEqual(check('off'), ('BLOCKED', 2))
        reports['run-0']['aiMode'] = {'requested': 'off'}
        self.assertEqual(check('off'), ('BLOCKED', 2))
        reports['run-1']['aiMode'] = {'requested': 'deterministic'}
        self.assertEqual(check('off'), ('BLOCKED', 2))
        reports['run-1']['aiMode'] = {'requested': 'off'}
        self.assertEqual(check('off'), ('PASS', 0))

    def test_default_and_live_runs_keep_all_services_and_do_not_measure_off(self):
        for mode in ('deterministic', 'live'):
            with self.subTest(mode=mode):
                self.calls.clear()
                shutil.rmtree(self.root / 'reports', ignore_errors=True)
                self.ai_label = '' if mode == 'live' else 'deterministic'
                code, report = self.run_adapter(ai_mode=mode, stack_mode='start')
                self.assertEqual(code, 0)
                up = next(c for c in self.calls if 'up' in c and 'ps' not in c)
                self.assertIn('event-ai', up)
                self.assertIn('qdrant', up)
                self.assertEqual(report['services']['ai']['imageId'], 'sha256:' + 'c' * 64)
                self.assertNotIn('absentServices', report['aiMode'])
                self.assertFalse(any('--filter' in c for c in self.calls))
                self.assertNotIn('E2E_AI_MODE=off', next(c for c in self.calls if c[:2] == ['docker', 'run']))

    def test_cli_accepts_off(self):
        self.assertEqual(self.parse_ai_mode({'E2E_AI_MODE': 'off'}), 'off')

    def test_missing_script_blocks_start(self):
        self.args.stack_mode = 'start'
        (self.source / 'config/llm-scripts/main.json').unlink()
        code, report = self.run_adapter()
        self.assertEqual((code, report['reason']), (2, 'AI_SCRIPT_MISSING'))


class MakefileTests(unittest.TestCase):
    def test_test_e2e_forwards_explicit_project_only(self):
        make = shutil.which('make')
        if not make:
            self.skipTest('make unavailable')
        repo = Path(adapter.__file__).resolve().parents[1]
        base = [make, '-n', '-C', str(repo), 'test-e2e', 'E2E_AI_MODE=off']
        with_project = subprocess.run(base + ['PROJECT=isolated'], capture_output=True, text=True)
        without = subprocess.run(base, capture_output=True, text=True)
        self.assertIn('--ai-mode "off" --project "isolated"', with_project.stdout)
        self.assertNotIn('--project', without.stdout)
        self.assertIn('--files "entry.spec.ts"', without.stdout)
        chosen = subprocess.run(base + ['FILES=entry.spec.ts,local-baseline.spec.ts'], capture_output=True, text=True)
        self.assertIn('--files "entry.spec.ts,local-baseline.spec.ts"', chosen.stdout)
        # Stary parametr nie może po cichu uruchomić domyślnego pliku.
        old = subprocess.run(base + ['SUITE=any'], capture_output=True, text=True)
        self.assertNotEqual(old.returncode, 0)
        self.assertNotIn('bin/test-ui', old.stdout)


class WrapperTests(unittest.TestCase):
    def test_compose_defaults_to_docker_and_selects_podman_provider(self):
        script = Path(__file__).resolve().parents[1] / 'bin/compose'
        with tempfile.TemporaryDirectory() as directory:
            stub = Path(directory) / 'docker'
            stub.write_text('#!/bin/sh\nprintf "%s\\n" "$PODMAN_COMPOSE_PROVIDER" "$@"\n')
            stub.chmod(0o700)
            env = dict(os.environ, PATH=directory + ':' + os.environ['PATH'], EVENT_MAP_ENV_FILE=str(Path(directory) / 'none.env'))
            env.pop('CONTAINER_ENGINE', None); env.pop('PODMAN_COMPOSE_PROVIDER', None)
            result = subprocess.run([str(script), 'version'], env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.stdout.splitlines(), ['', 'compose', 'version'])
            stub.rename(Path(directory) / 'podman')
            env['CONTAINER_ENGINE'] = 'podman'
            result = subprocess.run([str(script), 'version'], env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.stdout.splitlines(), ['podman-compose', 'compose', 'version'])
            env['PODMAN_COMPOSE_PROVIDER'] = '/custom/provider'
            result = subprocess.run([str(script), 'version'], env=env, capture_output=True, text=True)
            self.assertEqual(result.stdout.splitlines()[0], '/custom/provider')

    def test_compose_selects_exact_engine_and_preserves_status(self):
        script = Path(__file__).resolve().parents[1] / 'bin/compose'
        with tempfile.TemporaryDirectory() as directory:
            for engine in ('docker', 'podman'):
                stub = Path(directory) / engine
                stub.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\nexit 7\n')
                stub.chmod(0o700)
                env = dict(os.environ, PATH=directory + ':' + os.environ['PATH'], CONTAINER_ENGINE=engine,
                           EVENT_MAP_ENV_FILE=str(Path(directory) / 'none.env'))
                result = subprocess.run([str(script), 'ps', '-q', 'service'], env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 7)
                self.assertEqual(result.stdout.splitlines(), ['compose', 'ps', '-q', 'service'])
            env['CONTAINER_ENGINE'] = 'automatic-fallback'
            result = subprocess.run([str(script), 'ps'], env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, '')


if __name__ == '__main__':
    unittest.main()
