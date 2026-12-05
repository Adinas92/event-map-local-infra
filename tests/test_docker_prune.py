"""Testy polecenia make docker-prune na atrapie silnika: bez prawdziwego Dockera."""
import contextlib
import io
import json
import os
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'lib'))
import docker_prune as dp

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
HOUR = timedelta(hours=1)
SHARED = ['localhost/event-map/postgis:16.15-3.5.7-alpine', 'localhost/event-map/oauth-local:1']


def stamp(hours_ago, fmt='iso'):
    moment = NOW - hours_ago * HOUR
    if fmt == 'go':
        return moment.strftime('%Y-%m-%d %H:%M:%S.000000000 +0000 UTC')
    return moment.strftime('%Y-%m-%dT%H:%M:%S.000000000Z')


def image(tags, project=None, service=None, age=48, tagged=None, size=1_000_000, ident=None):
    labels = {}
    if project:
        labels[dp.LABEL_PROJECT] = project
    if service:
        labels[dp.LABEL_SERVICE] = service
    ident = ident or 'sha256:' + format(abs(hash(tuple(tags))) % 16 ** 12, '012x') * 5
    return {'Id': ident, 'RepoTags': tags, 'Created': stamp(age),
            'Metadata': {'LastTagTime': stamp(tagged, 'go') if tagged is not None else '0001-01-01T00:00:00Z'},
            'Config': {'Labels': labels or None}, 'Size': size}


def project_image(project, service, **kwargs):
    return image([f'{project}-{service}:latest'], project, service, **kwargs)


def cache(last_used_hours, size='1GB', in_use='false', kind='regular'):
    return {'CacheType': kind, 'InUse': in_use, 'Size': size, 'LastUsedAt': stamp(last_used_hours, 'go')}


class FakeEngine:
    """Docker w pamięci: zapisuje każde wywołanie zmieniające stan i odrzuca nieznane polecenia."""

    def __init__(self, images=(), containers=(), build_cache=(), server_error=None):
        self.images, self.containers, self.build_cache = list(images), list(containers), list(build_cache)
        self.server_error = server_error
        self.vanished = set()
        self.calls, self.mutations = [], []

    def __call__(self, args):
        self.calls.append(args)
        assert args[0] == 'docker', args
        rest = args[1:]
        if rest[0] == 'version':
            return (1, '', 'Cannot connect to the Docker daemon') if self.server_error else (0, '29.5.3\n', '')
        if rest[:2] == ['image', 'ls']:
            return 0, ''.join(f"{item['Id']}\n" for item in self.images), ''
        if rest[:3] == ['image', 'inspect', '--format']:
            found = next((item for item in self.images if rest[4] in item['RepoTags'] or rest[4] == item['Id']), None)
            return (0, f"{found['Id']}\n", '') if found else (1, '', f'Error response from daemon: No such image: {rest[4]}')
        if rest[:2] == ['image', 'inspect']:
            if any(ident in self.vanished for ident in rest[2:]):
                return 1, '', f'Error response from daemon: No such image: {rest[2]}'
            return 0, json.dumps([item for item in self.images if item['Id'] in rest[2:]]), ''
        if rest[:3] == ['container', 'ls', '-a']:
            return 0, ''.join(f"c{n}\n" for n in range(len(self.containers))), ''
        if rest[:2] == ['container', 'inspect']:
            return 0, json.dumps([self.containers[int(cid[1:])] for cid in rest[2:]]), ''
        if rest[:3] == ['system', 'df', '-v']:
            return 0, json.dumps({'BuildCache': self.build_cache}), ''
        if rest[:2] == ['image', 'rm']:
            self.mutations.append(rest)
            return self.remove(rest[2:])
        if rest[:2] == ['builder', 'prune']:
            self.mutations.append(rest)
            return 0, 'Deleted build cache objects:\nabc\nTotal reclaimed space: 1.2GB\n', ''
        raise AssertionError(f'nieoczekiwane polecenie: {args}')

    def remove(self, tags):
        target = next((item for item in self.images if tags[0] in item['RepoTags'] or tags[0] == item['Id']), None)
        if target is None:
            return 1, '', 'Error: No such image'
        if any(c['Image'] == target['Id'] for c in self.containers):
            return 1, '', f'Error response from daemon: conflict: unable to delete {target["Id"][:12]} (cannot be forced) - image is being used by stopped container'
        self.images.remove(target)
        return 0, '', ''


def container(name, image_item, configured=None):
    return {'Name': f'/{name}', 'Image': image_item['Id'], 'Config': {'Image': configured or image_item['RepoTags'][0]}}


def invoke(engine, *argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stderr(err):
        code = dp.main(list(argv), runner=engine, now=NOW, out=lambda text='': out.write(f'{text}\n'))
    return code, out.getvalue(), err.getvalue()


class Scenario:
    """Typowy host: stare nieużywane obrazy projektów, współdzielone tagi i cudze zasoby."""

    def __init__(self):
        self.old_ai = project_image('event-map-em10', 'event-ai', age=100)
        self.old_api = project_image('event-map-em10', 'next-to-you', age=100)
        self.running = project_image('event-map-em11', 'event-ai', age=100)
        self.stopped = project_image('event-map-em12', 'event-ai', age=100)
        self.created_only = project_image('event-map-em13', 'next-to-you', age=100)
        self.young = project_image('event-map-em14', 'next-to-you', age=2)
        self.retagged = project_image('event-map-em15', 'next-to-you', age=500, tagged=3)
        self.shared_post = image([SHARED[0]], age=500, ident='sha256:' + 'a' * 64)
        self.shared_oauth = image([SHARED[1]], age=500, ident='sha256:' + 'b' * 64)
        self.dual = image(['event-map-em10-postgres:latest', SHARED[0]], 'event-map-em10', 'postgres', age=500, ident='sha256:' + 'c' * 64)
        self.foreign_label = image(['stranger-api:latest'], 'stranger', 'api', age=500)
        self.unlabeled = image(['event-map-manual-build:latest'], age=500)
        self.base = [image(['nginx:alpine'], age=900), image(['node:24-alpine'], age=900),
                     image(['mcr.microsoft.com/playwright:v1.60.0-noble'], age=900)]
        self.images = [self.old_ai, self.old_api, self.running, self.stopped, self.created_only, self.young,
                       self.retagged, self.shared_post, self.shared_oauth, self.dual, self.foreign_label,
                       self.unlabeled, *self.base]
        self.containers = [container('event-map-em11-event-ai-1', self.running),
                           container('event-map-em12-event-ai-1', self.stopped),
                           container('event-map-em13-next-to-you-1', self.shared_post, configured='event-map-em13-next-to-you')]
        self.created_only['RepoTags'] = ['event-map-em13-next-to-you:latest']
        self.containers[2]['Image'] = 'sha256:' + 'f' * 64  # kontener po starej wersji obrazu, odwołanie tylko po nazwie
        self.cache = [cache(30), cache(100, '2GB'), cache(100, '9GB', in_use='true'), cache(2, '5GB'),
                      cache(100, '4GB', kind='internal'), cache(200, '500MB', kind='source.local')]

    def engine(self):
        return FakeEngine(self.images, self.containers, self.cache)


class PreviewTests(unittest.TestCase):
    def test_preview_lists_candidates_and_removes_nothing(self):
        engine = Scenario().engine()
        code, out, _ = invoke(engine)
        self.assertEqual(code, 0)
        self.assertEqual(engine.mutations, [])
        self.assertIn('event-map-em10-event-ai:latest', out)
        self.assertIn('event-map-em10-next-to-you:latest', out)
        self.assertIn('Nic nie usunięto', out)
        self.assertIn('3 wpisów', out)  # 30 h, 100 h i 200 h; w użyciu, młodszy i internal pominięte
        self.assertNotIn('Usuwam', out)

    def test_without_confirm_flag_nothing_is_removed(self):
        engine = Scenario().engine()
        invoke(engine, '--min-age-hours', '24')
        self.assertEqual(engine.mutations, [])

    def test_skipped_images_are_reported_with_reason(self):
        _, out, _ = invoke(Scenario().engine())
        self.assertIn('event-map-em11-event-ai:latest: używany przez kontener', out)
        self.assertIn('event-map-em12-event-ai:latest: używany przez kontener', out)
        self.assertIn('event-map-em14-next-to-you:latest: młodszy niż próg (2 h)', out)
        self.assertIn('event-map-em15-next-to-you:latest: młodszy niż próg (3 h)', out)
        self.assertIn('ma tag spoza projektu (localhost/event-map/postgis', out)

    def test_nothing_outside_the_prefix_is_listed(self):
        _, out, _ = invoke(Scenario().engine())
        for name in ('nginx', 'node:24', 'playwright', 'stranger', 'manual-build', SHARED[1]):
            self.assertNotIn(name, out)


class ConfirmTests(unittest.TestCase):
    def test_confirm_removes_exactly_the_listed_images_and_old_cache(self):
        scenario = Scenario()
        engine = scenario.engine()
        code, out, _ = invoke(engine, '--confirm')
        self.assertEqual(code, 0)
        removed = [tuple(call[2:]) for call in engine.mutations if call[:2] == ['image', 'rm']]
        self.assertEqual(sorted(removed), sorted([(scenario.old_ai['Id'],), (scenario.old_api['Id'],)]))
        listed = [line.split('  ')[1] for line in out.split('Obrazy do usunięcia')[1].split('Pominięte')[0].splitlines() if line.startswith('  ')]
        self.assertEqual(sorted(listed), ['event-map-em10-event-ai:latest', 'event-map-em10-next-to-you:latest'])
        self.assertIn(['builder', 'prune', '--force', '--filter', 'until=24h'], engine.mutations)
        self.assertIn('Total reclaimed space: 1.2GB', out)

    def test_never_forces_and_never_names_shared_tags(self):
        scenario = Scenario()
        engine = scenario.engine()
        invoke(engine, '--confirm')
        for call in engine.mutations:
            if call[0] == 'image':
                self.assertEqual(call[:2], ['image', 'rm'])
                self.assertNotIn('-f', call)
                self.assertNotIn('--force', call)
            for arg in call:
                self.assertFalse(arg.startswith('localhost/'), arg)
        shared_ids = {scenario.shared_post['Id'], scenario.shared_oauth['Id'], scenario.dual['Id']}
        self.assertEqual({item['Id'] for item in engine.images} & shared_ids, shared_ids)

    def test_images_with_any_container_survive(self):
        scenario = Scenario()
        engine = scenario.engine()
        invoke(engine, '--confirm')
        survivors = {tag for item in engine.images for tag in item['RepoTags']}
        for item in (scenario.running, scenario.stopped, scenario.created_only, scenario.young, scenario.retagged):
            self.assertIn(item['RepoTags'][0], survivors)

    def test_failed_removal_is_reported_and_others_continue(self):
        scenario = Scenario()
        engine = scenario.engine()
        original = engine.remove

        def flaky(tags):
            return (1, '', 'Error: image is being used by running container') if scenario.old_ai['Id'] in tags else original(tags)

        engine.remove = flaky
        code, out, _ = invoke(engine, '--confirm')
        self.assertEqual(code, 1)
        self.assertIn('BŁĄD: event-map-em10-event-ai:latest', out)
        self.assertIn('usunięto: event-map-em10-next-to-you:latest', out)

    def test_cache_prune_skipped_when_preview_found_nothing(self):
        engine = Scenario().engine()
        engine.build_cache = [cache(2), cache(100, in_use='true')]
        code, _, _ = invoke(engine, '--confirm')
        self.assertEqual(code, 0)
        self.assertFalse([call for call in engine.mutations if call[0] == 'builder'])


class ThresholdTests(unittest.TestCase):
    def test_default_threshold_is_24_hours(self):
        self.assertEqual(dp.DEFAULT_MIN_AGE_HOURS, '24')
        _, out, _ = invoke(Scenario().engine())
        self.assertIn('starsze niż 24 h', out)

    def test_override_changes_which_images_qualify(self):
        scenario = Scenario()
        _, out_long, _ = invoke(scenario.engine(), '--min-age-hours', '200')
        self.assertIn('event-map-em10-event-ai:latest: młodszy niż próg (100 h)', out_long)
        _, out_short, _ = invoke(scenario.engine(), '--min-age-hours', '1')
        self.assertIn('event-map-em14-next-to-you:latest  ', out_short)  # 2 h > 1 h
        engine = scenario.engine()
        invoke(engine, '--min-age-hours', '72', '--confirm')
        self.assertIn(['builder', 'prune', '--force', '--filter', 'until=72h'], engine.mutations)

    def test_invalid_values_fail_before_any_engine_call(self):
        for value in ('0', '-1', 'abc', '1.5', '', ' ', '8761', '1e3', '24h', '99999999'):
            with self.subTest(value=value):
                engine = Scenario().engine()
                code, _, err = invoke(engine, '--confirm', '--min-age-hours', value)
                self.assertEqual(code, 2)
                self.assertIn('MIN_AGE_HOURS', err)
                self.assertEqual(engine.calls, [])


class ProjectCleanupTests(unittest.TestCase):
    """Komenda sprzątania projektu (finalize) usuwa tylko <projekt>-<usługa>, nigdy tagów współdzielonych."""

    def test_project_mode_removes_only_that_projects_images(self):
        scenario = Scenario()
        young_own = project_image('event-map-em20', 'next-to-you', age=1)
        old_own = project_image('event-map-em20', 'event-ai', age=300)
        used_own = project_image('event-map-em20', 'next-to-you-ui', age=1)
        engine = FakeEngine([*scenario.images, young_own, old_own, used_own],
                            [*scenario.containers, container('event-map-em20-next-to-you-ui-1', used_own)], scenario.cache)
        code, out, _ = invoke(engine, '--project', 'event-map-em20', '--confirm')
        self.assertEqual(code, 0)
        removed = sorted(tuple(call[2:]) for call in engine.mutations)
        self.assertEqual(removed, sorted([(old_own['Id'],), (young_own['Id'],)]))
        remaining = {tag for item in engine.images for tag in item['RepoTags']}
        self.assertTrue(set(SHARED) <= remaining)
        self.assertIn('event-map-em20-next-to-you-ui:latest', remaining)
        self.assertFalse([call for call in engine.calls if call[1:3] == ['builder', 'prune']])
        self.assertNotIn('Build cache', out)

    def test_project_mode_never_touches_shared_tag_even_on_own_image(self):
        scenario = Scenario()
        engine = scenario.engine()
        code, out, _ = invoke(engine, '--project', 'event-map-em10', '--confirm')
        self.assertEqual(code, 0)
        removed = sorted(tuple(call[2:]) for call in engine.mutations)
        self.assertEqual(removed, sorted([(scenario.old_ai['Id'],), (scenario.old_api['Id'],)]))
        self.assertIn('event-map-em10-postgres:latest', out)  # pominięty, bo ma też tag współdzielony
        self.assertIn(SHARED[0], {tag for item in engine.images for tag in item['RepoTags']})

    def test_project_mode_preview_removes_nothing(self):
        engine = Scenario().engine()
        code, out, _ = invoke(engine, '--project', 'event-map-em10')
        self.assertEqual((code, engine.mutations), (0, []))
        self.assertIn('bez progu wieku', out)

    def test_project_name_is_validated_before_engine_calls(self):
        for value in ('local', 'event-map-', 'Event-Map-X', 'event-map-a/b', 'other-em1', 'event-map-em1 --force'):
            with self.subTest(value=value):
                engine = Scenario().engine()
                code, _, err = invoke(engine, '--project', value, '--confirm')
                self.assertEqual(code, 2)
                self.assertIn('PROJECT', err)
                self.assertEqual(engine.calls, [])


class RaceTests(unittest.TestCase):
    """Przebudowa projektu w trakcie sprzątania nie może kosztować nowego obrazu."""

    def scenario(self):
        scenario = Scenario()
        tag = 'event-map-em10-event-ai:latest'
        newcomer = image([tag], 'event-map-em10', 'event-ai', age=0, ident='sha256:' + 'd' * 64)
        return scenario, scenario.engine(), newcomer, tag

    def test_tag_moved_before_removal_is_skipped(self):
        scenario, engine, newcomer, tag = self.scenario()
        runner_calls = []

        def once(args):  # przenosi tag dokładnie po planowaniu: przy pierwszym sprawdzeniu `--format`
            if args[1:4] == ['image', 'inspect', '--format'] and not runner_calls:
                runner_calls.append(args)
                old = next(item for item in engine.images if tag in item['RepoTags'])
                old['RepoTags'] = []
                engine.images.append(newcomer)
            return engine(args)

        out = io.StringIO()
        code = dp.main(['--confirm'], runner=once, now=NOW, out=lambda text='': out.write(f'{text}\n'))
        self.assertEqual(code, 0)
        self.assertIn('pominięto: event-map-em10-event-ai:latest', out.getvalue())
        self.assertIn(newcomer, engine.images)
        self.assertNotIn(newcomer['Id'], [arg for call in engine.mutations for arg in call])

    def test_tag_moved_after_check_removes_only_the_old_image(self):
        scenario, engine, newcomer, tag = self.scenario()

        def late(args):  # przenosi tag tuż przed `image rm`
            if args[1:3] == ['image', 'rm'] and scenario.old_ai['Id'] in args:
                old = next(item for item in engine.images if tag in item['RepoTags'])
                old['RepoTags'] = []
                engine.images.append(newcomer)
            return engine(args)

        code = dp.main(['--confirm'], runner=late, now=NOW, out=lambda text='': None)
        self.assertEqual(code, 0)
        self.assertIn(newcomer, engine.images)
        self.assertEqual(newcomer['RepoTags'], [tag])
        self.assertNotIn(scenario.old_ai, engine.images)

    def test_image_with_several_project_tags_is_removed_by_tags(self):
        scenario = Scenario()
        multi = image(['event-map-em30-event-ai:latest', 'event-map-em30-event-ai:v1'], 'event-map-em30', 'event-ai', age=100,
                      ident='sha256:' + 'e' * 64)
        engine = FakeEngine([*scenario.images, multi], scenario.containers, [])
        code, _, _ = invoke(engine, '--confirm')
        self.assertEqual(code, 0)
        self.assertIn(['image', 'rm', 'event-map-em30-event-ai:latest', 'event-map-em30-event-ai:v1'], engine.mutations)

    def test_object_vanishing_between_list_and_inspect_is_tolerated(self):
        scenario = Scenario()
        engine = scenario.engine()
        engine.vanished = {scenario.old_ai['Id']}
        code, out, _ = invoke(engine, '--confirm')
        self.assertEqual(code, 0)
        self.assertIn('event-map-em10-next-to-you:latest', out)
        self.assertNotIn('event-map-em10-event-ai:latest  ', out)


class ContainerReferenceTests(unittest.TestCase):
    def test_container_configured_with_image_id_protects_the_image(self):
        scenario = Scenario()
        short = scenario.old_ai['Id'].removeprefix('sha256:')[:12]
        for reference in (short, scenario.old_ai['Id'], scenario.old_ai['Id'].removeprefix('sha256:')):
            with self.subTest(reference=reference[:20]):
                holder = {'Name': '/holder', 'Image': 'sha256:' + '0' * 64, 'Config': {'Image': reference}}
                engine = FakeEngine(scenario.images, [holder], [])
                code, out, _ = invoke(engine, '--confirm')
                self.assertEqual(code, 0)
                self.assertNotIn(scenario.old_ai['Id'], [arg for call in engine.mutations for arg in call])
                self.assertIn('event-map-em10-event-ai:latest: używany przez kontener (holder)', out)

    def test_compose_labeled_image_with_only_a_shared_tag_is_untouched(self):
        postgis = image([SHARED[0]], 'event-map-em10', 'postgres', age=500, ident='sha256:' + '9' * 64)
        engine = FakeEngine([postgis, project_image('event-map-em10', 'event-ai', age=100)], [], [])
        for argv in (['--project', 'event-map-em10', '--confirm'], ['--confirm']):
            code, _, _ = invoke(engine, *argv)
            self.assertEqual(code, 0)
        self.assertIn(postgis, engine.images)
        self.assertNotIn(SHARED[0], [arg for call in engine.mutations for arg in call])


class CacheOnlyTests(unittest.TestCase):
    def test_cache_only_does_not_touch_images(self):
        engine = Scenario().engine()
        code, out, _ = invoke(engine, '--cache-only', '--confirm')
        self.assertEqual(code, 0)
        self.assertEqual(engine.mutations, [['builder', 'prune', '--force', '--filter', 'until=24h']])
        self.assertFalse([call for call in engine.calls if call[1] == 'image' or call[1] == 'container'])
        self.assertNotIn('Obrazy', out)

    def test_project_with_cache_only_is_rejected(self):
        engine = Scenario().engine()
        code, _, err = invoke(engine, '--project', 'event-map-em10', '--cache-only', '--confirm')
        self.assertEqual((code, engine.calls), (2, []))
        self.assertIn('wykluczają się', err)


class EngineTests(unittest.TestCase):
    def test_podman_is_blocked_without_calls(self):
        engine = Scenario().engine()
        code, _, err = invoke(engine, '--engine', 'podman', '--confirm')
        self.assertEqual((code, engine.calls), (2, []))
        self.assertIn('BLOCKED', err)

    def test_unreachable_engine_blocks_without_removal(self):
        engine = FakeEngine(server_error=True)
        code, _, err = invoke(engine, '--confirm')
        self.assertEqual(code, 2)
        self.assertEqual(engine.mutations, [])
        self.assertIn('Docker daemon', err)

    def test_malformed_engine_answer_blocks_without_removal(self):
        engine = Scenario().engine()
        engine.build_cache = 'not-a-list'
        code, _, err = invoke(engine, '--confirm')
        self.assertEqual((code, engine.mutations), (2, []))
        self.assertIn('BLOCKED', err)


class ParsingTests(unittest.TestCase):
    def test_time_formats(self):
        self.assertEqual(dp.parse_time('2026-12-05T08:03:28.859479377Z'), datetime(2026, 12, 5, 8, 3, 28, 859479, tzinfo=timezone.utc))
        self.assertEqual(dp.parse_time('2026-12-05 09:40:10.927721257 +0000 UTC'), datetime(2026, 12, 5, 9, 40, 10, 927721, tzinfo=timezone.utc))
        self.assertEqual(dp.parse_time('2026-12-05T10:00:00+01:00'), datetime(2026, 12, 5, 9, 0, tzinfo=timezone.utc))
        self.assertIsNone(dp.parse_time('0001-01-01T00:00:00Z'))
        self.assertIsNone(dp.parse_time(''))
        self.assertIsNone(dp.parse_time(None))

    def test_sizes(self):
        self.assertEqual(dp.parse_size('13.6MB'), 13_600_000)
        self.assertEqual(dp.parse_size('4.096kB'), 4096)
        self.assertEqual(dp.parse_size('445B'), 445)
        self.assertEqual(dp.parse_size(218402628), 218402628)
        self.assertEqual(dp.parse_size('?'), 0)
        self.assertEqual(dp.human_size(3_660_000_000), '3.66GB')


class WiringTests(unittest.TestCase):
    def make(self, *args):
        done = subprocess.run(['make', '-n', 'docker-prune', *args], cwd=REPO, capture_output=True, text=True, check=True)
        return done.stdout

    def test_make_target_previews_by_default(self):
        self.assertNotIn('--confirm', self.make())
        self.assertNotIn('--confirm', self.make('CONFIRM=no'))
        self.assertNotIn('--confirm', self.make('CONFIRM=YES'))
        self.assertIn('--min-age-hours "24"', self.make())

    def test_only_exact_yes_confirms(self):
        for value in ('no yes', 'yes no', 'yess', 'Yes', ''):
            with self.subTest(value=value):
                self.assertNotIn('--confirm', self.make(f'CONFIRM={value}'))
                self.assertNotIn('--cache-only', self.make(f'CACHE_ONLY={value}'))

    def test_project_from_shell_environment_is_ignored(self):
        env = {**os.environ, 'PROJECT': 'event-map-local'}
        done = subprocess.run(['make', '-n', 'docker-prune'], cwd=REPO, capture_output=True, text=True, check=True, env=env)
        self.assertIn('--project ""', done.stdout)
        explicit = subprocess.run(['make', '-n', 'docker-prune', 'PROJECT=event-map-em1'], cwd=REPO, capture_output=True,
                                  text=True, check=True, env=env)
        self.assertIn('--project "event-map-em1"', explicit.stdout)

    def test_make_target_passes_variables(self):
        command = self.make('CONFIRM=yes', 'MIN_AGE_HOURS=48', 'PROJECT=event-map-em1')
        self.assertIn('--confirm', command)
        self.assertIn('--min-age-hours "48"', command)
        self.assertIn('--project "event-map-em1"', command)
        self.assertIn('--cache-only', self.make('CACHE_ONLY=yes'))

    def test_script_rejects_invalid_threshold_before_touching_docker(self):
        done = subprocess.run([sys.executable, str(REPO / 'bin/docker-prune'), '--engine', '/nonexistent-engine', '--min-age-hours', '0', '--confirm'],
                              capture_output=True, text=True)
        self.assertEqual(done.returncode, 2)
        self.assertIn('MIN_AGE_HOURS', done.stderr)


if __name__ == '__main__':
    unittest.main()
