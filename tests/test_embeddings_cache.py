"""Cache wektorów po stronie hosta: klucz, kształt plików, zapis atomowy, kontrola, prune i reguła dat w tekście."""
import base64
import copy
import json
import struct
import sys
import tempfile
import unittest
from pathlib import Path

import support_embeddings as sup

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
import embeddings_cache as ec  # noqa: E402
import synthetic_events as se  # noqa: E402
import synthetic_seed as seed  # noqa: E402


def entry(text, input_type='document', **changes):
    key = ec.cache_key(ec.MODEL, ec.DIMENSION, input_type, text)
    value = {'k': key, 'm': ec.MODEL, 'd': ec.DIMENSION, 't': input_type, 'f': ec.FORMAT_VERSION,
             'v': ec.encode_vector(sup.fake_vector(text))}
    return dict(value, **changes)


class CacheTestCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.directory = self.root / 'cache'
        self.directory.mkdir()
        (self.directory / ec.MANIFEST_NAME).write_text(ec.manifest_text(ec.empty_manifest()))
        self.lock = self.root / 'lock'

    def merge(self, entries):
        return ec.merge(self.directory, entries, lock=self.lock)


class KeyTest(unittest.TestCase):
    """AC-5: zmiana modelu, wymiaru, typu wejścia, wersji formatu albo tekstu zmienia klucz."""

    def test_every_component_changes_the_key(self):
        base = ec.cache_key('voyage-4-lite', 1024, 'document', 'tekst', 1)
        variants = [ec.cache_key('voyage-4', 1024, 'document', 'tekst', 1),
                    ec.cache_key('voyage-4-lite', 512, 'document', 'tekst', 1),
                    ec.cache_key('voyage-4-lite', 1024, 'query', 'tekst', 1),
                    ec.cache_key('voyage-4-lite', 1024, 'document', 'tekst', 2),
                    ec.cache_key('voyage-4-lite', 1024, 'document', 'tekst ', 1),
                    ec.cache_key('voyage-4-lite', 1024, 'document', 'Tekst', 1)]
        self.assertEqual(len({base, *variants}), 7)
        self.assertEqual(base, ec.cache_key('voyage-4-lite', 1024, 'document', 'tekst', 1))

    def test_golden_keys_are_fixed_literals(self):
        """Wartości stałe, żeby ten sam wektor wejściowy dał ten sam hasz w testach event-ai."""
        golden = [(('voyage-4-lite', 1024, 'document', 1, 'Test'),
                   'a39c508101da6855d4a27ecaa0962b87d513f78746440c0c54ff6ed003d88a4a'),  # pragma: allowlist secret -- golden SHA-256 cache key, not a credential
                  (('voyage-4-lite', 1024, 'query', 1, 'jazz'),
                   'b07e50e9952a246ebd3d90f74dd37855cd3af011f0e44ea3c9630a2f38a3fe3f'),  # pragma: allowlist secret -- golden SHA-256 cache key, not a credential
                  (('voyage-4-lite', 1024, 'query', 1, 'zażółć gęślą'),
                   '61a9e0c074ddeb3f501cf23ff08fad5061a73b11601e81438ebde8137effa5ef')]  # pragma: allowlist secret -- golden SHA-256 cache key, not a credential
        for (model, dimension, input_type, version, text), expected in golden:
            with self.subTest(input_type=input_type, text=text):
                self.assertEqual(ec.cache_key(model, dimension, input_type, text, version), expected)

    def test_key_follows_the_contract_formula(self):
        import hashlib
        raw = 'voyage-4-lite\x001024\x00query\x001\x00zażółć'
        self.assertEqual(ec.cache_key('voyage-4-lite', 1024, 'query', 'zażółć'),
                         hashlib.sha256(raw.encode('utf-8')).hexdigest())

    def test_old_format_entry_is_not_accepted_for_the_current_manifest(self):
        old = entry('stary', f=0)
        with self.assertRaises(ec.CacheError):
            ec.validate_entry(old, ec.empty_manifest())
        self.assertNotEqual(old['k'], ec.cache_key(ec.MODEL, ec.DIMENSION, 'document', 'stary', 2))


class EntryShapeTest(unittest.TestCase):
    """AC-6: wpis ma tylko hasz, metadane klucza i wektor."""

    def setUp(self):
        self.manifest = ec.empty_manifest()

    def reject(self, value):
        with self.assertRaises(ec.CacheError):
            ec.validate_entry(value, self.manifest)

    def test_valid_entry_passes(self):
        self.assertEqual(ec.validate_entry(entry('a'), self.manifest)['t'], 'document')

    def test_text_or_any_extra_field_is_rejected(self):
        for field in ('text', 'content', 'phrase', 'x'):
            self.reject(dict(entry('a'), **{field: 'treść wydarzenia'}))

    def test_missing_field_is_rejected(self):
        value = entry('a')
        del value['f']
        self.reject(value)

    def test_metadata_must_match_manifest(self):
        for changes in ({'m': 'inny'}, {'d': 512}, {'t': 'other'}, {'f': 2}, {'k': 'ABC'}, {'k': 'a' * 63},
                        {'d': True}, {'f': '1'}):
            with self.subTest(changes=changes):
                self.reject(entry('a', **changes))

    def test_vector_must_be_canonical_finite_normalized_and_sized(self):
        good = sup.fake_vector('a')
        bad_values = [struct.pack(f'<{ec.DIMENSION}f', *([float('nan')] + good[1:])),
                      struct.pack(f'<{ec.DIMENSION}f', *([float('inf')] + good[1:])),
                      struct.pack(f'<{ec.DIMENSION}f', *[0.0] * ec.DIMENSION),
                      struct.pack(f'<{ec.DIMENSION}f', *[v * 3 for v in good]),
                      struct.pack('<10f', *good[:10])]
        for raw in bad_values:
            self.reject(entry('a', v=base64.b64encode(raw).decode()))
        self.reject(entry('a', v='not base64!'))
        self.reject(entry('a', v=ec.encode_vector(good).rstrip('=')))
        self.reject(entry('a', v=list(good)))

    def test_serialized_line_has_exactly_the_contract_fields_in_order(self):
        line = ec.serialize_entry(entry('a'))
        self.assertEqual(list(json.loads(line)), list(ec.ENTRY_FIELDS))


class MergeTest(CacheTestCase):
    def test_merge_writes_sorted_shards_manifest_and_sums(self):
        entries = [entry(f'tekst {n}') for n in range(40)] + [entry(f'fraza {n}', 'query') for n in range(5)]
        self.assertEqual(self.merge(entries), {'appended': 45})
        summary = ec.check(self.directory)
        self.assertEqual(summary['entries'], {'document': 40, 'query': 5})
        manifest = ec.load_manifest(self.directory)
        self.assertEqual(manifest['entries'], {'document': 40, 'query': 5})
        for name in manifest['shards']:
            keys = [json.loads(line)['k'] for line in (self.directory / name).read_text().splitlines()]
            self.assertEqual(keys, sorted(keys))
            self.assertTrue(all(k[0] == Path(name).stem for k in keys))
            self.assertRegex(name, r'^v1/(document|query)/[0-9a-f]\.jsonl$')

    def test_second_merge_adds_only_new_entries_and_is_idempotent(self):
        first = [entry(f'tekst {n}') for n in range(10)]
        self.merge(first)
        before = (self.directory / ec.MANIFEST_NAME).read_text()
        self.assertEqual(self.merge(first), {'appended': 0})
        self.assertEqual((self.directory / ec.MANIFEST_NAME).read_text(), before)
        self.assertEqual(self.merge(first + [entry('nowy')]), {'appended': 1})
        self.assertEqual(ec.check(self.directory)['entries']['document'], 11)

    def test_merge_is_deterministic_regardless_of_order(self):
        entries = [entry(f'tekst {n}') for n in range(30)]
        self.merge(entries)
        other = self.root / 'other'
        other.mkdir()
        (other / ec.MANIFEST_NAME).write_text(ec.manifest_text(ec.empty_manifest()))
        ec.merge(other, list(reversed(entries)), lock=self.lock)
        files = sorted(p.relative_to(self.directory).as_posix() for p in self.directory.rglob('*.jsonl'))
        self.assertEqual(files, sorted(p.relative_to(other).as_posix() for p in other.rglob('*.jsonl')))
        for name in files:
            self.assertEqual((self.directory / name).read_bytes(), (other / name).read_bytes())
        self.assertEqual((self.directory / ec.MANIFEST_NAME).read_text(), (other / ec.MANIFEST_NAME).read_text())

    def test_invalid_entry_changes_nothing(self):
        self.merge([entry('a')])
        snapshot = {p: p.read_bytes() for p in self.directory.rglob('*') if p.is_file()}
        with self.assertRaises(ec.CacheError):
            self.merge([entry('b'), dict(entry('c'), text='treść')])
        self.assertEqual({p: p.read_bytes() for p in self.directory.rglob('*') if p.is_file()}, snapshot)

    def test_no_temporary_files_remain(self):
        self.merge([entry(f'tekst {n}') for n in range(20)])
        self.assertEqual(ec.unlisted_files(self.directory, ec.load_manifest(self.directory)), [])

    def test_merge_refuses_a_corrupted_shard(self):
        self.merge([entry('a')])
        name = next(iter(ec.load_manifest(self.directory)['shards']))
        (self.directory / name).write_text((self.directory / name).read_text() + '\n')
        with self.assertRaises(ec.CacheError) as caught:
            self.merge([entry('a', 'document'), entry('b')])
        self.assertIn(caught.exception.code, {'CACHE_CHECKSUM_MISMATCH', 'CACHE_SHARD_INVALID'})

    def test_first_fill_starts_from_a_directory_without_manifest(self):
        for fresh in (self.root / 'absent', self.root / 'empty'):
            with self.subTest(directory=fresh.name):
                if fresh.name == 'empty':
                    fresh.mkdir()
                self.assertEqual(ec.merge(fresh, [entry('a')], lock=self.lock), {'appended': 1})
                self.assertEqual(ec.check(fresh)['entries'], {'document': 1, 'query': 0})

    def test_directory_with_files_but_without_manifest_is_not_guessed(self):
        stray = self.root / 'stray'
        stray.mkdir()
        (stray / 'notes.txt').write_text('x')
        with self.assertRaises(ec.CacheError) as caught:
            ec.merge(stray, [entry('a')], lock=self.lock)
        self.assertEqual(caught.exception.code, 'CACHE_MANIFEST_MISSING')


class CheckTest(CacheTestCase):
    def filled(self):
        self.merge([entry(f'tekst {n}') for n in range(25)] + [entry('fraza', 'query')])
        return ec.load_manifest(self.directory)

    def code(self):
        with self.assertRaises(ec.CacheError) as caught:
            ec.check(self.directory)
        return caught.exception.code

    def test_valid_cache_and_empty_initial_manifest_pass(self):
        self.assertEqual(ec.check(self.directory)['entries'], {'document': 0, 'query': 0})
        self.filled()
        self.assertGreater(ec.check(self.directory)['bytes'], 0)

    def test_missing_manifest(self):
        (self.directory / ec.MANIFEST_NAME).unlink()
        self.assertEqual(self.code(), 'CACHE_MANIFEST_MISSING')

    def test_checksum_mismatch(self):
        manifest = self.filled()
        name = sorted(manifest['shards'])[0]
        path = self.directory / name
        lines = path.read_text().splitlines()
        path.write_text('\n'.join(lines) + '\n' if len(lines) > 1 else '')
        self.assertIn(self.code(), {'CACHE_CHECKSUM_MISMATCH'})

    def test_count_mismatch(self):
        manifest = self.filled()
        manifest['entries']['document'] += 1
        (self.directory / ec.MANIFEST_NAME).write_text(ec.manifest_text(manifest))
        self.assertEqual(self.code(), 'CACHE_COUNT_MISMATCH')

    def test_entry_with_text_field_is_rejected_even_with_matching_sum(self):
        import hashlib
        manifest = self.filled()
        name = sorted(manifest['shards'])[0]
        path = self.directory / name
        first = json.loads(path.read_text().splitlines()[0])
        path.write_text(json.dumps(dict(first, text='treść')) + '\n')
        manifest['shards'][name] = hashlib.sha256(path.read_bytes()).hexdigest()
        (self.directory / ec.MANIFEST_NAME).write_text(ec.manifest_text(manifest))
        self.assertEqual(self.code(), 'CACHE_ENTRY_INVALID')

    def test_unsorted_shard_is_rejected(self):
        import hashlib
        manifest = self.filled()
        name = next(n for n in sorted(manifest['shards']) if len((self.directory / n).read_text().splitlines()) > 1)
        path = self.directory / name
        lines = path.read_text().splitlines()
        path.write_text('\n'.join(reversed(lines)) + '\n')
        manifest['shards'][name] = hashlib.sha256(path.read_bytes()).hexdigest()
        (self.directory / ec.MANIFEST_NAME).write_text(ec.manifest_text(manifest))
        self.assertEqual(self.code(), 'CACHE_SHARD_INVALID')

    def test_file_outside_manifest_is_rejected(self):
        self.filled()
        (self.directory / 'v1' / 'document' / 'notes.txt').write_text('x')
        self.assertEqual(self.code(), 'CACHE_UNLISTED_FILE')

    def test_manifest_shape_and_other_format_version(self):
        manifest = copy.deepcopy(ec.empty_manifest())
        manifest['shards'] = {'v2/document/a.jsonl': 'a' * 64}
        (self.directory / ec.MANIFEST_NAME).write_text(json.dumps(manifest))
        self.assertEqual(self.code(), 'CACHE_MANIFEST_INVALID')
        (self.directory / ec.MANIFEST_NAME).write_text('{"formatVersion": 1}')
        self.assertEqual(self.code(), 'CACHE_MANIFEST_INVALID')

    def test_require_filled_rejects_empty_documents_or_queries(self):
        self.assertEqual(self.expect_empty(), ['document', 'query'])
        self.merge([entry('a')])
        self.assertEqual(self.expect_empty(), ['query'])
        self.merge([entry('fraza', 'query')])
        self.assertEqual(ec.require_filled(ec.check(self.directory))['entries'], {'document': 1, 'query': 1})

    def expect_empty(self):
        with self.assertRaises(ec.CacheError) as caught:
            ec.require_filled(ec.check(self.directory))
        self.assertEqual(caught.exception.code, 'CACHE_EMPTY')
        return caught.exception.details['empty']

    def test_cli_check_require_entries_flag(self):
        import embeddings_cache_tool as tool
        from unittest import mock
        with mock.patch.object(ec, 'CACHE_DIR', self.directory):
            args = tool.parse(['check'])
            self.assertEqual(tool.check_cache(args)['status'], 'OK')
            args = tool.parse(['check', '--require-entries'])
            with self.assertRaises(tool.ToolError) as caught:
                tool.check_cache(args)
            self.assertEqual(str(caught.exception), 'CACHE_EMPTY')

    def test_committed_fixture_directory_is_valid(self):
        summary = ec.check(ec.CACHE_DIR)
        self.assertEqual((summary['model'], summary['dimension'], summary['formatVersion']), (ec.MODEL, ec.DIMENSION, 1))

    def test_cache_files_contain_no_text(self):
        """AC-6: w plikach nie ma treści wydarzeń ani fraz, tylko hasze i wektory."""
        phrases = ['koncert jazzowy', 'Warsztaty ceramiki w Warszawie']
        dataset = se.load_dataset()
        texts = [t for e in dataset['events'][:30] for t in ec.embedding_texts(e, dataset)]
        self.merge([entry(t) for t in texts] + [entry(p, 'query') for p in phrases])
        raw = b''.join(p.read_bytes() for p in self.directory.rglob('*') if p.is_file()).decode('utf-8')
        for text in texts + phrases:
            self.assertNotIn(text, raw)
        for line in raw.replace(json.dumps(json.loads((self.directory / ec.MANIFEST_NAME).read_text())), '').splitlines():
            if line.startswith('{"k"'):
                self.assertEqual(list(json.loads(line)), list(ec.ENTRY_FIELDS))


class PruneTest(CacheTestCase):
    def test_prune_removes_only_unused_entries_and_empty_shards(self):
        entries = [entry(f'tekst {n}') for n in range(40)]
        self.merge(entries)
        keep = {e['k'] for e in entries[:10]}
        self.assertEqual(ec.prune(self.directory, keep, lock=self.lock), {'removed': 30, 'kept': 10})
        self.assertEqual(ec.check(self.directory)['entries']['document'], 40)
        self.assertEqual(ec.prune(self.directory, keep, apply=True, lock=self.lock), {'removed': 30, 'kept': 10})
        self.assertEqual(ec.check(self.directory)['entries']['document'], 10)
        self.assertEqual(ec.load_keys(self.directory)['document'], keep)
        ec.prune(self.directory, set(), apply=True, lock=self.lock)
        self.assertEqual(ec.check(self.directory)['shards'], 0)


class AbsorbTest(CacheTestCase):
    def test_absorb_appends_and_reports_host_count(self):
        response = {'embeddingCache': {'hits': 3, 'misses': 2, 'voyageCalls': 1, 'appended': 99},
                    'newEntries': [entry('a'), entry('b')], 'usedKeys': [entry('a')['k']]}
        report = ec.absorb(response, self.directory, lock=self.lock)
        self.assertEqual(report, {'hits': 3, 'misses': 2, 'voyageCalls': 1, 'appended': 2})
        self.assertEqual(ec.absorb(response, self.directory, lock=self.lock)['appended'], 0)

    def test_response_without_cache_field_is_legacy(self):
        self.assertIsNone(ec.absorb({'status': 'INDEXED'}, self.directory, lock=self.lock))

    def test_invalid_counters_are_rejected(self):
        for report in ({'hits': -1, 'misses': 0, 'voyageCalls': 0, 'appended': 0},
                       {'hits': 'x', 'misses': 0, 'voyageCalls': 0, 'appended': 0},
                       {'hits': 1}, {'hits': 0, 'misses': 0, 'voyageCalls': 0, 'appended': 0, 'text': 1}):
            with self.assertRaises(ec.CacheError):
                ec.absorb({'embeddingCache': report}, self.directory, lock=self.lock)

    def test_report_line_has_only_numbers(self):
        line = ec.report_line({'hits': 5, 'misses': 1, 'voyageCalls': 1, 'appended': 1})
        self.assertEqual(line, 'Cache embeddingów: trafienia=5 missy=1 wywołania Voyage=1 dopisane wpisy=1')

    def test_used_keys_file_is_merged_per_section(self):
        path = self.root / 'used.json'
        ec.record_used('documents', ['a' * 64], path=path)
        ec.record_used('queries', ['b' * 64], path=path)
        value = ec.read_used(path)
        self.assertEqual(value['documents']['keys'], ['a' * 64])
        self.assertEqual(value['queries']['keys'], ['b' * 64])


class ResponseLimitTest(unittest.TestCase):
    """Twardy limit odpowiedzi workera (64 MB) i przekazanie wejścia przez stdin."""

    def test_limit_is_64_mib(self):
        self.assertEqual(ec.MAX_RESPONSE_BYTES, 64 * 1024 * 1024)

    def test_output_over_the_limit_kills_the_process(self):
        code = 'import sys\nwhile True: sys.stdout.write("x" * 100000)'
        with self.assertRaises(seed.SeedError) as caught:
            seed.tool([sys.executable, '-c', code], max_bytes=1_000_000, timeout=30)
        self.assertEqual(str(caught.exception), 'WORKER_RESPONSE_TOO_LARGE')

    def test_output_within_the_limit_and_stdin_round_trip(self):
        code = 'import sys; sys.stdout.write(sys.stdin.read().upper())'
        self.assertEqual(seed.tool([sys.executable, '-c', code], payload='zażółć', max_bytes=1000), 'ZAŻÓŁĆ')

    def test_large_stdin_does_not_deadlock(self):
        code = 'import sys; sys.stdout.write(str(len(sys.stdin.read())))'
        self.assertEqual(seed.tool([sys.executable, '-c', code], payload='x' * 2_000_000, max_bytes=1000), '2000000')

    def test_exit_code_and_timeout(self):
        with self.assertRaises(seed.SeedError) as caught:
            seed.tool([sys.executable, '-c', 'raise SystemExit(3)'], max_bytes=1000)
        self.assertEqual(str(caught.exception), 'ENGINE_OR_TOOL_NONZERO')
        self.assertEqual(seed.tool([sys.executable, '-c', 'print("ok"); raise SystemExit(1)'], max_bytes=1000,
                                   ok_codes=(0, 1)), 'ok')
        with self.assertRaises(seed.SeedError) as caught:
            seed.tool([sys.executable, '-c', 'import time; time.sleep(30)'], max_bytes=1000, timeout=1)
        self.assertEqual(str(caught.exception), 'ENGINE_OR_TOOL_UNAVAILABLE')


class EmbeddingTextDateRuleTest(unittest.TestCase):
    """AC-7: tekst embeddingu bez daty i godziny; wyjątek: nazwa dnia tygodnia zgodna z `weekday`."""

    def test_fixture_texts_have_no_date_or_time(self):
        dataset = se.load_dataset()
        violations = []
        for event in dataset['events']:
            weekday = event['schedule'].get('weekday')
            for text in ec.embedding_texts(event, dataset):
                problems = ec.date_time_problems(text, weekday)
                if problems:
                    violations.append((event['key'], problems))
        self.assertEqual(violations, [])

    def test_weekday_name_matching_weekday_is_the_only_exception(self):
        event = next(e for e in se.load_dataset()['events'] if e['key'] == 'jazz-niedziela-stare-miasto')
        self.assertEqual(event['schedule']['weekday'], 7)
        self.assertEqual(ec.date_time_problems('Niedzielny jazz na Rynku', 7), [])
        self.assertEqual(ec.date_time_problems('Koncert w niedzielę', 7), [])
        self.assertEqual(ec.date_time_problems('Koncert w sobotę', 7), ['WEEKDAY_NOT_MATCHING'])
        self.assertEqual(ec.date_time_problems('Koncert w niedzielę', None), ['WEEKDAY_NOT_MATCHING'])
        self.assertEqual(ec.date_time_problems('Środowisko i środowiskowe warsztaty', None), [])

    def test_dates_and_times_are_reported(self):
        for text in ('Start 2026-12-14', 'Start 14.12.2026', 'Start 14/12', 'Początek o 19:30', 'godz. 19',
                     'Doors at 7 pm', 'W grudniu', '14 grudnia', 'Dec 14 is january', 'Sunday event 2027', 'May 5',
                     '5 March'):
            with self.subTest(text=text):
                self.assertTrue(ec.date_time_problems(text, 7), text)
        self.assertEqual(ec.date_time_problems('Godzinny trening siłowy. Bilety od 20 zł.', None), [])
        self.assertEqual(ec.date_time_problems('You may like the march', None), [])

    def test_violation_in_a_fixture_is_detected(self):
        dataset = copy.deepcopy(se.load_dataset())
        event = dataset['events'][0]
        event['description']['pl'] += ' Start 19:30.'
        found = [e['key'] for e in dataset['events']
                 if any(ec.date_time_problems(t, e['schedule'].get('weekday')) for t in ec.embedding_texts(e, dataset))]
        self.assertEqual(found, [event['key']])


if __name__ == '__main__':
    unittest.main()
