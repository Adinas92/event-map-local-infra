"""Seed z cache wektorów (worker z lib/ nad atrapami kontraktu event-ai): AC-1..AC-4, AC-6 i spójność dat Qdrant/Postgres."""
import copy
import json
import re
import sys
import tempfile
import unittest
from argparse import Namespace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

import support_embeddings as sup

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
import embeddings_cache as ec  # noqa: E402
import embeddings_cache_tool as tool  # noqa: E402
import synthetic_events as se  # noqa: E402
import synthetic_seed as seed  # noqa: E402

WARSAW = ZoneInfo('Europe/Warsaw')
DAY_A = datetime(2026, 12, 14, 8, 0, tzinfo=timezone.utc)   # poniedziałek
DAY_B = datetime(2026, 12, 18, 21, 30, tzinfo=timezone.utc)  # piątek 22:30 w Warszawie


class SeedCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cache = self.root / 'cache'
        self.cache.mkdir()
        (self.cache / ec.MANIFEST_NAME).write_text(ec.manifest_text(ec.empty_manifest()))
        for name, value in (('CACHE_DIR', self.cache), ('LOCK_PATH', self.root / 'lock'),
                            ('USED_PATH', self.root / 'used.json')):
            patch = mock.patch.object(ec, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.dataset = se.load_dataset()
        self.args = Namespace(project='event-map-test', engine='docker', dataset=str(se.DATASET_PATH),
                              catalog_out=str(self.root / 'catalog.json'), worker_timeout=600, dry_run=False)

    def stack(self, **options):
        return sup.Harness(self, **options)

    def seed(self, now=DAY_A, dataset=None):
        if dataset is None:
            return seed.seed(self.args, now=now)
        with mock.patch.object(se, 'load_dataset', return_value=dataset):
            return seed.seed(self.args, now=now)

    def cache_summary(self):
        return ec.check(self.cache)['entries']


class ColdSeedTest(SeedCase):
    def test_first_fill_then_seed_without_key_and_network_is_all_hits(self):
        """AC-1: seed bez klucza i bez dostępu do Voyage kończy się sukcesem z zerem wywołań dostawcy."""
        voyage = sup.RecordingVoyage()
        fill_stack = self.stack(voyage=voyage)
        result, _ = self.seed()
        events = len(self.dataset['events'])
        self.assertEqual(result['embeddingCache']['misses'], 2 * events)
        self.assertEqual(result['embeddingCache']['hits'], 0)
        self.assertEqual(result['embeddingCache']['appended'], 2 * events)
        self.assertEqual(result['embeddingCache']['voyageCalls'], events)
        self.assertEqual(self.cache_summary()['document'], 2 * events)
        self.assertEqual(len(fill_stack.qdrant.points), 2 * events)

        http = sup.ExplodingHttp()
        cold = self.stack(voyage=sup.HttpVoyage(http), cache_only=True)
        result, _ = self.seed()
        self.assertEqual(result['status'], 'SEEDED')
        self.assertEqual(result['embeddingCache'], {'hits': 2 * events, 'misses': 0, 'voyageCalls': 0, 'appended': 0})
        self.assertEqual(len(cold.qdrant.points), 2 * events)
        self.assertEqual(http.requests, 0)

    def test_full_cache_with_a_key_present_still_makes_no_provider_call(self):
        self.stack(voyage=sup.RecordingVoyage())
        self.seed()
        http = sup.ExplodingHttp()
        self.stack(voyage=sup.HttpVoyage(http))
        result, _ = self.seed()
        self.assertEqual(result['embeddingCache']['voyageCalls'], 0)
        self.assertEqual(http.requests, 0)

    def test_worker_uses_the_mounted_directory_and_records_only_without_enrichment(self):
        stack = self.stack(voyage=sup.RecordingVoyage())
        self.seed()
        self.assertEqual(stack.directory, '/run/embeddings-cache')
        self.assertTrue(stack.record_new)


class DatesTest(SeedCase):
    """AC-2: te same hasze w różne dni i te same daty w Qdrant i Postgres (now() + N dni)."""

    def expected_day(self, item, today):
        schedule = item['schedule']
        if 'dayOffset' in schedule:
            return today + timedelta(days=schedule['dayOffset'])
        return today + timedelta(days=(schedule['weekday'] - today.isoweekday()) % 7 or 7)

    def test_same_hashes_and_vectors_on_two_days_and_dates_follow_now(self):
        voyage = sup.RecordingVoyage()
        first = self.stack(voyage=voyage)
        self.seed(DAY_A)
        sql_a, points_a = first.events_sql_starts(), dict(first.qdrant.points)
        keys_a = ec.load_keys(self.cache)
        self.assertGreater(voyage.calls, 0)

        http = sup.ExplodingHttp()
        second = self.stack(voyage=sup.HttpVoyage(http), cache_only=True)
        result, _ = self.seed(DAY_B)
        self.assertEqual(ec.load_keys(self.cache), keys_a)
        self.assertEqual((result['embeddingCache']['misses'], result['embeddingCache']['appended']), (0, 0))
        self.assertEqual(http.requests, 0)
        for point_id, (vector, _) in points_a.items():
            self.assertEqual(second.qdrant.points[point_id][0], vector)

        by_id = {e['uuid']: e for e in se.build_plan(self.dataset, DAY_B)['events']}
        today_b = se.run_day(DAY_B, WARSAW)
        sql_b = second.events_sql_starts()
        self.assertNotEqual(sql_a, sql_b)
        self.assertEqual(len(sql_b), len(self.dataset['events']))
        for uuid, planned in by_id.items():
            self.assertEqual(sql_b[uuid][:10], self.expected_day(planned['source'], today_b).isoformat())

    def test_qdrant_event_date_equals_postgres_start_date_for_every_event(self):
        for now in (DAY_A, DAY_B, datetime(2027, 3, 26, 22, 30, tzinfo=timezone.utc)):
            with self.subTest(now=now.isoformat()):
                stack = self.stack(voyage=sup.RecordingVoyage())
                self.seed(now)
                starts = stack.events_sql_starts()
                today = se.run_day(now, WARSAW)
                self.assertEqual(len(starts), len(self.dataset['events']))
                by_id = {e['uuid']: e for e in se.build_plan(self.dataset, now)['events']}
                for uuid, start in starts.items():
                    payload = stack.qdrant.points[uuid][1]
                    self.assertEqual(sup.parse_iso_local(payload['event_date']), start)
                    self.assertEqual(datetime.fromisoformat(payload['event_date']).date(),
                                     self.expected_day(by_id[uuid]['source'], today))
                    self.assertEqual(stack.qdrant.points[f'{uuid}#1'][1]['event_date'], payload['event_date'])

    def test_index_request_differs_between_days_only_in_start(self):
        first = se.index_request(self.dataset, se.build_plan(self.dataset, DAY_A))
        second = se.index_request(self.dataset, se.build_plan(self.dataset, DAY_B))
        self.assertNotEqual([e['start'] for e in first['events']], [e['start'] for e in second['events']])
        strip = lambda request: [{k: v for k, v in e.items() if k != 'start'} for e in request['events']]
        self.assertEqual(strip(first), strip(second))


class MissTest(SeedCase):
    def changed_dataset(self, count=2):
        dataset = copy.deepcopy(self.dataset)
        for index in range(count):
            dataset['events'][index]['description']['pl'] = f'Zmieniony opis numer {index}.'
        return dataset

    def test_miss_with_key_calls_provider_only_for_missing_texts_and_appends(self):
        """AC-4: nowy tekst z kluczem woła Voyage tylko dla braków, wynik trafia do cache, kolejny seed ma trafienia."""
        self.stack(voyage=sup.RecordingVoyage())
        self.seed()
        before = self.cache_summary()['document']
        voyage = sup.RecordingVoyage()
        self.stack(voyage=voyage)
        result, _ = self.seed(dataset=self.changed_dataset())
        cache = result['embeddingCache']
        events = len(self.dataset['events'])
        self.assertEqual(cache['voyageCalls'], 2)
        # Zmiana opisu zmienia tekst głównego punktu; destylat (tytuł i miasto) zostaje w cache.
        self.assertEqual(len(voyage.texts), 2)
        self.assertTrue(all('Zmieniony opis numer' in t for t in voyage.texts))
        self.assertEqual((cache['misses'], cache['appended']), (2, 2))
        self.assertEqual(cache['hits'], 2 * events - 2)
        self.assertEqual(self.cache_summary()['document'], before + 2)
        again = self.stack(voyage=sup.RecordingVoyage(), cache_only=True)
        result, _ = self.seed(dataset=self.changed_dataset())
        self.assertEqual(result['embeddingCache'], {'hits': 2 * events, 'misses': 0, 'voyageCalls': 0, 'appended': 0})
        self.assertEqual(len(again.qdrant.points), 2 * events)

    def test_miss_without_key_fails_with_counts_and_leaves_no_partial_index(self):
        """AC-4: miss bez klucza to błąd z liczbą missów, bez cichego pominięcia i bez częściowego indeksu."""
        self.stack(voyage=sup.RecordingVoyage())
        self.seed()
        stack = self.stack(cache_only=True)
        with self.assertRaises(seed.SeedError) as caught:
            self.seed(dataset=self.changed_dataset(3))
        error = caught.exception
        self.assertEqual(str(error), 'EMBEDDING_CACHE_MISS')
        cache = error.details['embeddingCache']
        self.assertEqual((cache['misses'], cache['missedEvents'], cache['appended']), (3, 3, 0))
        self.assertEqual(stack.qdrant.points, {})
        self.assertEqual(stack.qdrant.upserts, 0)

    def test_miss_does_not_touch_an_existing_index(self):
        first = self.stack(voyage=sup.RecordingVoyage())
        self.seed()
        snapshot = copy.deepcopy(first.qdrant.points)
        first.cache_only, first.voyage = True, None
        with self.assertRaises(seed.SeedError):
            self.seed(dataset=self.changed_dataset(), now=DAY_B)
        self.assertEqual(first.qdrant.points, snapshot)

    def test_empty_cache_without_key_reports_every_event(self):
        stack = self.stack(cache_only=True)
        with self.assertRaises(seed.SeedError) as caught:
            self.seed()
        cache = caught.exception.details['embeddingCache']
        events = len(self.dataset['events'])
        self.assertEqual((cache['missedEvents'], cache['hits']), (events, 0))
        self.assertEqual(stack.qdrant.points, {})

    def test_provider_failure_keeps_entries_already_paid_for_and_no_partial_index(self):
        stack = self.stack(voyage=sup.RecordingVoyage(fail_on_call=4))
        with self.assertRaises(seed.SeedError) as caught:
            self.seed()
        self.assertEqual(str(caught.exception), 'INDEX_WORKER_FAILED')
        self.assertEqual(self.cache_summary()['document'], 6)
        self.assertEqual(stack.qdrant.points, {})
        rest = sup.RecordingVoyage()
        self.stack(voyage=rest)
        result, _ = self.seed()
        self.assertEqual(result['embeddingCache']['hits'], 6)
        self.assertEqual(len(rest.texts), 2 * len(self.dataset['events']) - 6)

    def test_reseed_does_not_duplicate_points(self):
        stack = self.stack(voyage=sup.RecordingVoyage())
        self.seed()
        count = len(stack.qdrant.points)
        self.seed(DAY_B)
        self.assertEqual(len(stack.qdrant.points), count)


class LogAndShapeTest(SeedCase):
    def test_result_and_log_line_have_counts_only(self):
        """AC-3 i AC-6: liczniki w wyniku i w logu, bez tekstów wydarzeń, wektorów i klucza."""
        self.stack(voyage=sup.RecordingVoyage())
        result, _ = self.seed()
        self.assertEqual(set(result['embeddingCache']), {'hits', 'misses', 'voyageCalls', 'appended'})
        dumped = json.dumps(result, ensure_ascii=False)
        line = ec.report_line(result['embeddingCache'])
        for event in self.dataset['events']:
            self.assertNotIn(event['title']['pl'], dumped + line)
        self.assertNotIn('"v"', dumped)
        self.assertRegex(line, r'^Cache embeddingów: trafienia=\d+ missy=\d+ wywołania Voyage=\d+ dopisane wpisy=\d+$')

    def test_files_written_by_the_seed_have_the_contract_shape_and_no_text(self):
        self.stack(voyage=sup.RecordingVoyage())
        self.seed()
        raw = ''.join(p.read_text() for p in self.cache.rglob('*.jsonl'))
        for event in self.dataset['events']:
            for text in ec.embedding_texts(event, self.dataset):
                self.assertNotIn(text, raw)
        for line in raw.splitlines():
            self.assertEqual(list(json.loads(line)), list(ec.ENTRY_FIELDS))

    def test_used_keys_are_recorded_for_prune(self):
        self.stack(voyage=sup.RecordingVoyage())
        self.seed()
        used = ec.read_used()['documents']
        self.assertEqual(set(used['keys']), ec.load_keys(self.cache)['document'])
        self.assertFalse(used['enrichmentEnabled'])


class NotRecordedWarningTest(SeedCase):
    """Seed z missami i bez dopisanych wpisów (wzbogacenie włączone) ostrzega kodem, bez tekstów."""

    def test_cache_warnings_rule(self):
        self.assertEqual(seed.cache_warnings({'hits': 0, 'misses': 4, 'voyageCalls': 2, 'appended': 0}),
                         ['EMBEDDING_CACHE_NOT_RECORDED'])
        for cache in ({'hits': 4, 'misses': 0, 'voyageCalls': 0, 'appended': 0},
                      {'hits': 0, 'misses': 4, 'voyageCalls': 2, 'appended': 4}, None):
            self.assertEqual(seed.cache_warnings(cache), [])

    def test_result_carries_the_warning_and_main_logs_it(self):
        self.stack(voyage=sup.RecordingVoyage())
        real = seed.index

        def not_recorded(*args, **kwargs):
            response = real(*args, **kwargs)
            return dict(response, cache={'hits': 0, 'misses': 7, 'voyageCalls': 3, 'appended': 0})
        with mock.patch.object(seed, 'index', not_recorded):
            result, _ = self.seed()
        self.assertEqual(result['warnings'], ['EMBEDDING_CACHE_NOT_RECORDED'])
        self.assertNotIn('Zmieniony', json.dumps(result))

    def test_normal_seed_has_no_warnings(self):
        self.stack(voyage=sup.RecordingVoyage())
        result, _ = self.seed()
        self.assertNotIn('warnings', result)


class LegacyWorkerTest(SeedCase):
    def test_event_ai_without_cache_module_seeds_without_cache_report(self):
        stack = self.stack()
        del sys.modules['app.adapters.embeddings.cached_embeddings']
        result, _ = self.seed()
        self.assertIsNone(result['embeddingCache'])
        self.assertEqual(len(stack.qdrant.points), 2 * len(self.dataset['events']))
        self.assertEqual(self.cache_summary(), {'document': 0, 'query': 0})


class FillQueriesTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cache = self.root / 'cache'
        self.cache.mkdir()
        (self.cache / ec.MANIFEST_NAME).write_text(ec.manifest_text(ec.empty_manifest()))
        for name, value in (('CACHE_DIR', self.cache), ('LOCK_PATH', self.root / 'lock'),
                            ('USED_PATH', self.root / 'used.json')):
            patch = mock.patch.object(ec, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.scripts = self.root / 'scripts'
        self.scripts.mkdir()
        (self.scripts / 'a.json').write_text(json.dumps({'entries': [
            {'json': {'input': {'semanticQuery': 'koncert jazzowy', 'filters': {}}}},
            {'json': {'input': {'semanticQuery': 'targ jedzenia'}}}, {'json': {'other': 'x'}},
            {'json': {'input': {'vectorQuery': 'concert music event'}}},
            {'json': {'plan': {'semanticPhrase': 'koncert jazzowy na żywo', 'other': 7}}}]}))
        (self.scripts / 'b.json').write_text(json.dumps({'entries': [{'json': {'input': {'semanticQuery': 'koncert jazzowy'}}}]}))
        (self.scripts / 'notes.txt').write_text('{"semanticQuery": "ignorowane"}')
        self.manifest = self.root / 'embedding-queries.json'
        self.manifest.write_text(json.dumps({'phrases': ['jazz', 'targ jedzenia']}))
        self.args = Namespace(engine='docker', project='event-map-test', scripts_dir=str(self.scripts),
                              e2e_repo=None, e2e_queries=str(self.manifest), worker_timeout=60, query_timeout=30)

    def reply(self, status='OK', code_entries=None, **extra):
        entries = [sup_entry for sup_entry in (code_entries if code_entries is not None else [
            {'k': ec.cache_key(ec.MODEL, ec.DIMENSION, 'query', p), 'm': ec.MODEL, 'd': ec.DIMENSION, 't': 'query',
             'f': 1, 'v': ec.encode_vector(sup.fake_vector(p))} for p in ('koncert jazzowy', 'targ jedzenia', 'jazz')])]
        return dict({'status': status, 'newEntries': entries,
                     'stats': {'hits': 0, 'misses': 3, 'innerCalls': 3, 'appended': 3, 'phrases': 3, 'skippedEmpty': 0},
                     'usedKeys': [e['k'] for e in entries]}, **extra)

    def run_fill(self, response):
        calls = []

        def fake_tool(args, **kwargs):
            calls.append((args, kwargs))
            return json.dumps(response)
        with mock.patch.object(seed, 'container', lambda *a: 'event-ai'), mock.patch.object(seed, 'tool', fake_tool):
            return tool.fill_queries(self.args), calls

    def test_phrases_come_from_scripts_and_e2e_manifest_without_duplicates(self):
        """Tura wyszukiwania embeduje semanticQuery, vectorQuery i semanticPhrase; wszystkie trafiają do cache."""
        phrases = tool.collect_phrases(self.scripts, self.manifest)
        self.assertEqual(phrases, ['koncert jazzowy', 'targ jedzenia', 'concert music event',
                                   'koncert jazzowy na żywo', 'jazz'])

    def test_phrases_of_converse_entries_are_the_query_arguments_of_the_embedding_tools(self):
        """Pętla Evi embeduje `query` narzędzi search_events i recall_past_events; inne napisy `query` to nie frazy."""
        steps = [{'tools': [{'name': 'search_events', 'input': {'query': 'warsztaty ceramiki', 'city': None}},
                            {'name': 'search_events', 'input': {'query': None}},
                            {'name': 'get_help', 'input': {'query': 'nie fraza'}}]},
                 {'tools': [{'name': 'recall_past_events', 'input': {'query': 'koncert z zeszłego tygodnia'}}]},
                 {'respond': {'text': 'x', 'query': 'też nie fraza'}}]
        (self.scripts / 'c.json').write_text(json.dumps({'entries': [{'call': 'converse', 'steps': steps}]}))
        self.assertEqual(tool.collect_phrases(self.scripts, None)[-2:],
                         ['warsztaty ceramiki', 'koncert z zeszłego tygodnia'])
        self.assertNotIn('nie fraza', tool.collect_phrases(self.scripts, None))
        self.assertNotIn('też nie fraza', tool.collect_phrases(self.scripts, None))

    def test_scripts_directory_defaults_to_the_e2e_repo_and_can_be_overridden(self):
        args = Namespace(scripts_dir=None, e2e_repo=str(self.root / 'e2e'))
        self.assertEqual(tool.resolve_scripts_dir(args), self.root / 'e2e' / 'config/llm-scripts')
        self.assertEqual(tool.resolve_scripts_dir(Namespace(scripts_dir='/x', e2e_repo='/y')), '/x')
        parsed = tool.parse(['fill-queries', '--e2e-repo', str(self.root / 'e2e')])
        self.assertEqual(tool.resolve_scripts_dir(parsed), self.root / 'e2e' / 'config/llm-scripts')
        with mock.patch.dict('os.environ', {'LLM_SCRIPTS_DIR': str(self.scripts)}):
            parsed = tool.parse(['fill-queries', '--e2e-repo', str(self.root / 'e2e')])
        self.assertEqual(tool.resolve_scripts_dir(parsed), str(self.scripts))

    def test_scripts_without_any_phrase_are_an_error_even_with_a_manifest(self):
        (self.scripts / 'a.json').write_text(json.dumps({'entries': [{'json': {'other': 'x'}}]}))
        (self.scripts / 'b.json').unlink()
        for manifest in (None, self.manifest):
            with self.assertRaises(tool.ToolError) as caught:
                tool.collect_phrases(self.scripts, manifest)
            self.assertEqual(str(caught.exception), 'NO_SCRIPT_PHRASES')
            self.assertNotIn('koncert', json.dumps(caught.exception.details))

    def test_e2e_repo_manifest_is_the_default_source(self):
        repo = self.root / 'e2e'
        (repo / 'config').mkdir(parents=True)
        (repo / 'config/embedding-queries.json').write_text(json.dumps({'phrases': ['nowa fraza']}))
        self.args.e2e_queries, self.args.e2e_repo = None, str(repo)
        _, calls = self.run_fill(self.reply())
        sent = json.loads(calls[0][1]['payload'])
        self.assertEqual(sent['phrases'], ['koncert jazzowy', 'targ jedzenia', 'concert music event',
                                           'koncert jazzowy na żywo', 'nowa fraza'])

    def test_fill_appends_query_entries_and_runs_module_with_free_tier_limits(self):
        result, calls = self.run_fill(self.reply())
        self.assertEqual(result['embeddingCache'], {'hits': 0, 'misses': 3, 'voyageCalls': 3, 'appended': 3})
        self.assertEqual(result['phrases'], 5)
        self.assertEqual(self.cache_entries(), {'document': 0, 'query': 3})
        args = calls[0][0]
        self.assertEqual(args[:3], ['docker', 'exec', '-i'])
        self.assertIn('VOYAGE_QUERY_TIMEOUT_SECONDS=30', args)
        self.assertIn('VOYAGE_QUERY_MAX_RETRIES=0', args)
        self.assertEqual(args[-3:], ['python', '-m', 'app.scripts.embeddings_cache_query_entries'])
        self.assertEqual(calls[0][1]['ok_codes'], (0, 1))
        self.assertEqual(len(ec.read_used()['queries']['keys']), 3)
        again, _ = self.run_fill(self.reply(code_entries=[]))
        self.assertEqual(again['embeddingCache']['appended'], 0)

    def cache_entries(self):
        return ec.check(self.cache)['entries']

    def test_timeout_and_error_keep_entries_made_so_far_and_fail(self):
        for status, reason in (('TIMEOUT', 'QUERY_TIMEOUT'), ('ERROR', 'QUERY_FAILED')):
            with self.subTest(status=status):
                with self.assertRaises(tool.ToolError) as caught:
                    self.run_fill(self.reply(status, reason='voyage embeddings failed: status=429'))
                self.assertEqual(str(caught.exception), reason)
                self.assertEqual(self.cache_entries()['query'], 3)

    def test_non_query_entries_are_refused(self):
        document = {'k': ec.cache_key(ec.MODEL, ec.DIMENSION, 'document', 'x'), 'm': ec.MODEL, 'd': ec.DIMENSION,
                    't': 'document', 'f': 1, 'v': ec.encode_vector(sup.fake_vector('x'))}
        with self.assertRaises(tool.ToolError) as caught:
            self.run_fill(self.reply(code_entries=[document]))
        self.assertEqual(str(caught.exception), 'QUERY_RESULT_INVALID')

    def test_no_phrases_and_missing_directory_are_errors(self):
        (self.scripts / 'a.json').unlink()
        (self.scripts / 'b.json').unlink()
        with self.assertRaises(tool.ToolError) as caught:
            tool.collect_phrases(self.scripts, None)
        self.assertEqual(str(caught.exception), 'NO_SCRIPT_PHRASES')
        with self.assertRaises(tool.ToolError) as caught:
            tool.collect_phrases(self.root / 'missing', None)
        self.assertEqual(str(caught.exception), 'SCRIPTS_DIRECTORY_MISSING')

    def test_prune_needs_both_seed_and_query_keys_and_a_confirmation(self):
        with self.assertRaises(tool.ToolError) as caught:
            tool.prune_cache(Namespace(confirm=False))
        self.assertEqual(str(caught.exception), 'USED_KEYS_MISSING')
        self.run_fill(self.reply())
        with self.assertRaises(tool.ToolError) as caught:
            tool.prune_cache(Namespace(confirm=False))
        self.assertEqual(str(caught.exception), 'USED_KEYS_INCOMPLETE')
        ec.record_used('documents', [], path=ec.USED_PATH)
        with self.assertRaises(tool.ToolError) as caught:
            tool.prune_cache(Namespace(confirm=True))
        self.assertEqual(str(caught.exception), 'USED_KEYS_INCOMPLETE')
        doc = ec.cache_key(ec.MODEL, ec.DIMENSION, 'document', 'dok')
        ec.merge(self.cache, [{'k': doc, 'm': ec.MODEL, 'd': ec.DIMENSION, 't': 'document', 'f': 1,
                               'v': ec.encode_vector(sup.fake_vector('dok'))}])
        ec.record_used('documents', ['f' * 64], path=ec.USED_PATH)
        self.assertEqual(tool.prune_cache(Namespace(confirm=False))['removed'], 1)
        self.assertEqual(self.cache_entries(), {'document': 1, 'query': 3})
        self.assertEqual(tool.prune_cache(Namespace(confirm=True))['status'], 'PRUNED')
        self.assertEqual(self.cache_entries(), {'document': 0, 'query': 3})

    def test_prune_refuses_keys_of_an_enriched_seed(self):
        self.run_fill(self.reply())
        ec.record_used('documents', ['a' * 64], enrichment_enabled=True, path=ec.USED_PATH)
        with self.assertRaises(tool.ToolError) as caught:
            tool.prune_cache(Namespace(confirm=True))
        self.assertEqual(str(caught.exception), 'USED_KEYS_FROM_ENRICHED_SEED')


if __name__ == '__main__':
    unittest.main()
