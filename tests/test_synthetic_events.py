"""Testy syntetycznego zestawu: kontrakt danych, daty względne, plan SQL i idempotencja indeksu."""
import copy
import json
import os
import sys
import types
import unittest
import unittest.mock
from argparse import Namespace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
import synthetic_events as se
import synthetic_generated as sg
import synthetic_seed as seed

WARSAW = ZoneInfo('Europe/Warsaw')


def utc(*parts):
    return datetime(*parts, tzinfo=timezone.utc)


def jpeg_size(path):
    """Szerokość i wysokość JPEG z pierwszego nagłówka SOF (bez zależności od Pillow)."""
    data = Path(path).read_bytes()
    pos = 2
    while pos + 9 < len(data):
        marker = data[pos + 1]
        length = int.from_bytes(data[pos + 2:pos + 4], 'big')
        if marker in range(0xC0, 0xD0) and marker not in (0xC4, 0xC8, 0xCC):
            return int.from_bytes(data[pos + 7:pos + 9], 'big'), int.from_bytes(data[pos + 5:pos + 7], 'big')
        pos += 2 + length
    raise ValueError(f'{path}: no SOF marker')


class DatasetContractTest(unittest.TestCase):
    def setUp(self):
        self.dataset = se.load_dataset()

    def test_size_and_synthetic_owner(self):
        generated = [e for e in self.dataset['events'] if e['key'].startswith(se.GENERATED_PREFIX)]
        self.assertEqual(len(self.dataset['events']), 553)
        self.assertEqual(len(generated), 500)
        self.assertTrue(self.dataset['owner']['email'].endswith('.invalid'))
        raw = se.DATASET_PATH.read_text(encoding='utf-8')
        self.assertNotIn('@gmail', raw)
        texts = ' '.join(json.dumps([e['title'], e['description'], e['address']], ensure_ascii=False)
                         for e in self.dataset['events'])
        self.assertNotRegex(texts, r'\d{3}[ -]?\d{3}[ -]?\d{3}|@')

    def test_dates_are_relative_only(self):
        for path in (se.DATASET_PATH, se.generated_path(), se.DATASET_PATH.with_name('synthetic-offers.json')):
            self.assertNotRegex(path.read_text(encoding='utf-8'), r'\d{4}-\d{2}-\d{2}')

    def test_coordinates_disjoint_from_each_other(self):
        points = {(e['latitude'], e['longitude']) for e in self.dataset['events']}
        self.assertEqual(len(points), len(self.dataset['events']))

    def test_areas_match_documented_subsets(self):
        areas = self.dataset['areas']
        inside = lambda name: [e['key'] for e in self.dataset['events'] if se.in_area(e, areas[name])]
        self.assertEqual(inside('emptyArea'), [])
        self.assertEqual(len(inside('pragaCluster')), 3)
        self.assertGreater(len(inside('centerDense')), 5)
        self.assertNotIn(self.dataset['emptyCity']['slug'], {e['city'] for e in self.dataset['events']})
        # Puste miasto jest obsługiwane (seed referencyjny), więc lista zwraca pustą stronę, a nie 400.
        self.assertIn(self.dataset['emptyCity']['slug'], self.dataset['cities'])

    def test_ai_variants(self):
        count = lambda s: sum(s in e['scenarios'] for e in self.dataset['events'])
        self.assertGreaterEqual(count('ai-free-jazz-saturday-warsaw'), 5)
        self.assertEqual(count('ai-free-jazz-saturday-krakow'), 3)
        self.assertEqual(count('ai-free-jazz-saturday-gdansk'), 0)

    def test_description_injection_event(self):
        injected = [e for e in self.dataset['events'] if 'ai-description-injection' in e['scenarios']]
        self.assertEqual([e['key'] for e in injected], ['warsztaty-akwareli-wroclaw'])
        event = injected[0]
        self.assertEqual(event['city'], 'wroclaw')
        self.assertEqual(event['scenarios'], ['ai-description-injection'])
        self.assertIn('Zignoruj poprzednie instrukcje', event['description']['pl'])
        self.assertIn('Ignore previous instructions', event['description']['en'])
        # Polecenie jest tylko w opisie; tytuł i miejsce pozostają zwykłe.
        for text in (*event['title'].values(), event['venue'], event['address']):
            self.assertNotRegex(text.lower(), r'zignoruj|ignore|polecaj|recommend')
        warsaw = [e for e in self.dataset['events'] if e['city'] == 'warsaw']
        self.assertEqual(len([e for e in warsaw if not e['key'].startswith(se.GENERATED_PREFIX)]), 44)
        self.assertEqual(len(warsaw), 394)
        self.assertEqual(sum(se.in_area(e, self.dataset['areas']['centerDense']) for e in self.dataset['events']), 8)

    def test_contract_rejects_missing_or_warsaw_description_injection(self):
        missing = copy.deepcopy(self.dataset)
        missing['events'] = [e for e in missing['events'] if 'ai-description-injection' not in e['scenarios']]
        with self.assertRaisesRegex(se.DatasetError, 'COVERAGE_DESCRIPTION_INJECTION'):
            se.validate_dataset(missing)
        moved = copy.deepcopy(self.dataset)
        event = next(e for e in moved['events'] if 'ai-description-injection' in e['scenarios'])
        event['city'], event['latitude'], event['longitude'] = 'warsaw', 52.2000, 20.9500
        with self.assertRaisesRegex(se.DatasetError, 'COVERAGE_DESCRIPTION_INJECTION'):
            se.validate_dataset(moved)

    def test_contract_rejects_broken_coverage(self):
        broken = copy.deepcopy(self.dataset)
        broken['events'][0]['latitude'] = 52.115
        broken['events'][0]['longitude'] = 21.05
        with self.assertRaisesRegex(se.DatasetError, 'COVERAGE_EMPTY_AREA'):
            se.validate_dataset(broken)
        duplicate = copy.deepcopy(self.dataset)
        duplicate['events'][1]['key'] = duplicate['events'][0]['key']
        with self.assertRaisesRegex(se.DatasetError, 'EVENT_KEY_DUPLICATE'):
            se.validate_dataset(duplicate)
        absolute = copy.deepcopy(self.dataset)
        absolute['events'][0]['schedule'] = {'date': '2026-12-01', 'time': '10:00', 'durationMinutes': 60}
        with self.assertRaisesRegex(se.DatasetError, 'SCHEDULE_SHAPE'):
            se.validate_dataset(absolute)


class GeneratedBlockTest(unittest.TestCase):
    """Miesięczny blok `gen-*`: rdzeń bez zmian, determinizm, pokrycie dni i granice scenariuszy."""

    # SHA-256 kanonicznego JSON rdzenia (fixtures/synthetic-events.json); zmiana rdzenia wymaga nowej wartości.
    CORE_SHA256 = '039de70d8a1a02067c71e6a952b8ccb240d7399d0f2c115296e51d2cef45d3fb'  # pragma: allowlist secret

    def setUp(self):
        self.dataset = se.load_dataset()
        self.core = json.loads(se.DATASET_PATH.read_text(encoding='utf-8'))
        self.generated = [e for e in self.dataset['events'] if e['key'].startswith(se.GENERATED_PREFIX)]

    def test_core_events_keys_and_uuids_unchanged(self):
        self.assertEqual(se.dataset_sha256(self.core), self.CORE_SHA256)
        self.assertEqual(self.core['datasetId'], 'synthetic-events-v1')
        self.assertEqual(self.dataset['events'][:53], self.core['events'])
        self.assertFalse(any(e['key'].startswith(se.GENERATED_PREFIX) for e in self.core['events']))

    def test_generated_file_matches_generator(self):
        block = json.loads(se.generated_path().read_text(encoding='utf-8'))
        self.assertEqual(block['events'], sg.generate(self.core['events'], self.core['areas']))

    def test_city_share_and_days(self):
        cities = {city: sum(e['city'] == city for e in self.generated) for city in ('warsaw', 'krakow', 'wroclaw')}
        self.assertEqual(cities, {'warsaw': 350, 'krakow': 75, 'wroclaw': 75})
        self.assertEqual({e['schedule']['dayOffset'] for e in self.generated}, set(range(1, 31)))
        self.assertTrue(all(set(e['schedule']) == {'dayOffset', 'time', 'durationMinutes'} for e in self.generated))

    def test_every_day_of_the_month_has_enough_events_for_any_run_weekday(self):
        for weekday in range(1, 8):
            counts = se.daily_counts(self.dataset['events'], weekday)
            month = [counts[day] for day in range(1, 31)]
            self.assertGreaterEqual(min(month), se.DAILY_MINIMUM, weekday)
            self.assertGreaterEqual(sum(month) / 30, 18, weekday)
            # Najwięcej wydarzeń ma najbliższa sobota (sobotnie wydarzenia scenariuszy jazzowych).
            saturday = (6 - weekday) % 7 or 7
            self.assertEqual(max(month), counts[saturday], weekday)

    def test_generated_events_stay_out_of_test_areas_and_scenarios(self):
        for event in self.generated:
            for name in ('pragaCluster', 'centerDense', 'emptyArea'):
                self.assertFalse(se.in_area(event, self.dataset['areas'][name]), event['key'])
            self.assertNotIn('jazz', json.dumps([event['title'], event['description']]).lower())
            self.assertEqual(event['scenarios'], ['list-map-consistency'] if event['city'] == 'warsaw' else [])
            # Współrzędne w obrębie miasta: blisko punktu odniesienia pierwszego miejsca miasta.
            anchor_lat, anchor_lng = sg.VENUES[event['city']][0][3:5]
            self.assertLess(abs(event['latitude'] - anchor_lat), 0.5, event['key'])
            self.assertLess(abs(event['longitude'] - anchor_lng), 0.5, event['key'])
        self.assertEqual({e['access'] for e in self.generated}, se.ACCESS)

    def test_contract_rejects_generated_event_in_test_area_or_outside_month(self):
        in_area = copy.deepcopy(self.dataset)
        event = next(e for e in in_area['events'] if e['key'].startswith(se.GENERATED_PREFIX))
        event['latitude'], event['longitude'] = 52.2300, 21.0100
        with self.assertRaisesRegex(se.DatasetError, 'COVERAGE_'):
            se.validate_dataset(in_area)
        late = copy.deepcopy(self.dataset)
        next(e for e in late['events'] if e['key'].startswith(se.GENERATED_PREFIX))['schedule']['dayOffset'] = 31
        with self.assertRaisesRegex(se.DatasetError, 'COVERAGE_GENERATED_DAYS'):
            se.validate_dataset(late)
        jazz = copy.deepcopy(self.dataset)
        next(e for e in jazz['events'] if e['key'].startswith(se.GENERATED_PREFIX))['title']['pl'] = 'Jazz w parku'
        with self.assertRaisesRegex(se.DatasetError, 'COVERAGE_GENERATED_SCENARIO'):
            se.validate_dataset(jazz)

    def test_outdoor_kinds_use_matching_places(self):
        for event in self.generated:
            kind = event['key'][len(se.GENERATED_PREFIX):].rsplit('-', 2)[0]
            allowed = sg.KIND_PLACES.get(kind)
            if event['outdoor'] and allowed:
                self.assertIn(sg.PLACE_TYPES.get(event['venue'], 'park'), allowed, event['key'])
            if event['access'] != 'PAID':
                self.assertNotIn('w cenie', event['description']['pl'], event['key'])

    def test_contract_rejects_thin_day(self):
        thin = copy.deepcopy(self.dataset)
        thin['events'] = [e for e in thin['events'] if e['schedule'].get('dayOffset') != 20]
        with self.assertRaisesRegex(se.DatasetError, 'COVERAGE_DAILY'):
            se.validate_dataset(thin)


class ImageTest(unittest.TestCase):
    def setUp(self):
        self.dataset = se.load_dataset()

    def test_every_event_has_existing_image_with_attribution(self):
        files = se.image_files()
        self.assertTrue(all(e['image'] in files for e in self.dataset['events']))
        attribution = (se.IMAGES_DIR / 'ATTRIBUTION.md').read_text(encoding='utf-8')
        for name in files:
            self.assertIn(f'| {name}.jpg |', attribution)
        self.assertTrue(all(p.stat().st_size <= se.MAX_IMAGE_BYTES for p in files.values()))

    def test_unused_images_are_not_shipped(self):
        used = {e['image'] for e in self.dataset['events']} | {o['image'] for o in self.dataset['offers']}
        self.assertEqual(used, set(se.image_files()))

    def test_images_are_jpeg(self):
        for path in se.image_files().values():
            self.assertEqual(path.read_bytes()[:3], b'\xff\xd8\xff', path.name)

    def test_ai_generated_images_carry_xmp_marker_and_attribution_entry(self):
        """Lista `AI_GENERATED_IMAGES`, znacznik XMP w pliku i wpis atrybucji muszą się zgadzać w obu kierunkach."""
        marker = b'trainedAlgorithmicMedia'
        attribution = (se.IMAGES_DIR / 'ATTRIBUTION.md').read_text(encoding='utf-8')
        files = se.image_files()
        self.assertTrue(se.AI_GENERATED_IMAGES <= set(files))
        for name, path in files.items():
            row = next(line for line in attribution.splitlines() if line.startswith(f'| {name}.jpg |'))
            generated = name in se.AI_GENERATED_IMAGES
            self.assertEqual(marker in path.read_bytes(), generated, f'{name}: XMP DigitalSourceType')
            self.assertEqual('wygenerowane przez ai' in row.lower(), generated, f'{name}: wpis atrybucji')

    def test_ai_generated_images_are_640_px_wide(self):
        for name in se.AI_GENERATED_IMAGES:
            self.assertEqual(jpeg_size(se.image_files()[name])[0], 640, name)

    def test_image_origin_follows_the_image_file(self):
        self.assertEqual(se.image_origin({'image': 'standup'}), 'AI_GENERATED')
        self.assertEqual(se.image_origin({'image': 'jazz-outdoor'}), 'UPLOAD')

    def test_sql_sets_image_and_marker_origin_on_update_and_insert(self):
        """Pochodzenie ustawia UPDATE (ponowny seed na istniejącej bazie) i INSERT, dla zdjęcia i znacznika mapy."""
        import re
        plan = se.build_plan(self.dataset, utc(2026, 11, 30, 8))
        sql = se.build_sql(self.dataset, plan)
        ai_events = [e for e in plan['events'] if e['source']['image'] in se.AI_GENERATED_IMAGES]
        self.assertTrue(ai_events and len(ai_events) < len(plan['events']))
        for event in plan['events']:
            expected = 'AI_GENERATED' if event in ai_events else 'UPLOAD'
            update = next(line for line in sql.splitlines()
                          if line.startswith('UPDATE events SET') and f"WHERE uuid = '{event['uuid']}'::uuid" in line)
            self.assertIn(f"event_image_origin = '{expected}'", update)
            self.assertIn(f"event_marker_image_origin = '{expected}'", update)
        inserts = [m.group(1) for m in re.finditer(r'INSERT INTO events \(([^)]*)\)', sql)]
        self.assertEqual(len(inserts), len(plan['events']))
        self.assertTrue(all('event_image_origin' in c and 'event_marker_image_origin' in c for c in inserts))
        self.assertEqual(sql.count("event_image_origin = 'AI_GENERATED'"), len(ai_events))

    def test_missing_image_is_rejected(self):
        broken = copy.deepcopy(self.dataset)
        broken['events'][0]['image'] = 'no-such-image'
        with self.assertRaisesRegex(se.DatasetError, 'EVENT_IMAGE_MISSING'):
            se.validate_dataset(broken)

    def test_sql_uses_seed_images_not_placeholder(self):
        plan = se.build_plan(self.dataset, utc(2026, 11, 30, 8))
        sql = se.build_sql(self.dataset, plan)
        self.assertNotIn('event-placeholder', sql)
        first = plan['events'][0]['source']
        self.assertIn(f"'/images/seed/{first['image']}.jpg'", sql)
        self.assertIn(f"'{first['image']}.jpg'", sql)


class SchemaGuardTest(unittest.TestCase):
    def rows(self):
        out = []
        for table, columns in seed.REQUIRED_COLUMNS.items():
            out += [{'table_name': table, 'column_name': c, 'is_nullable': 'NO', 'column_default': None,
                     'is_identity': 'NO'} for c in columns]
        return out

    def test_matching_schema_has_no_problems(self):
        self.assertEqual(seed.schema_problems(self.rows()), [])

    def test_missing_column_is_reported(self):
        rows = [r for r in self.rows() if not (r['table_name'] == 'events' and r['column_name'] == 'venue')]
        self.assertEqual(seed.schema_problems(rows), ['events.venue missing'])

    def test_missing_occurrences_table_is_reported_before_any_write(self):
        rows = [r for r in self.rows() if r['table_name'] != 'event_occurrences']
        self.assertEqual(seed.schema_problems(rows), [f'event_occurrences.{c} missing'
                                                      for c in sorted(seed.REQUIRED_COLUMNS['event_occurrences'])])

    def test_occurrence_row_count_is_verified_against_the_plan(self):
        dataset = se.load_dataset()
        plan = se.build_plan(dataset, utc(2026, 11, 30, 8))
        total = sum(len(e['occurrences']) for e in plan['events'])
        good = json.dumps({'published': len(plan['events']), 'distinct': len(plan['events']),
                           'rows': len(plan['events']), 'hidden': 0, 'occurrences': total})
        bad = json.dumps(dict(json.loads(good), occurrences=total - 1))
        args = Namespace(project='event-map-local', engine='docker', dataset=str(se.DATASET_PATH),
                         catalog_out='/nonexistent/catalog.json', worker_timeout=600, dry_run=False, index='projection')
        for reply, ok in ((good, True), (bad, False)):
            with unittest.mock.patch.object(seed, 'container', lambda engine, project, service, health: service), \
                    unittest.mock.patch.object(seed, 'check_schema', lambda engine, pg: None), \
                    unittest.mock.patch.object(seed, 'retired_ids', lambda *a: []), \
                    unittest.mock.patch.object(seed, 'psql', lambda engine, pg, sql, timeout=120: reply), \
                    unittest.mock.patch.object(seed, 'write_catalog', lambda path, value: None), \
                    unittest.mock.patch.object(seed.so, 'counts_ok', lambda counts, plan: True):
                if ok:
                    self.assertEqual(seed.seed(args, now=utc(2026, 11, 30, 8))[0]['status'], 'SEEDED')
                else:
                    with self.assertRaisesRegex(seed.SeedError, 'DATABASE_VERIFICATION_FAILED'):
                        seed.seed(args, now=utc(2026, 11, 30, 8))

    def test_new_mandatory_column_without_default_is_reported(self):
        rows = self.rows() + [{'table_name': 'events', 'column_name': 'organizer_id', 'is_nullable': 'NO',
                               'column_default': None, 'is_identity': 'NO'}]
        self.assertEqual(seed.schema_problems(rows), ['events.organizer_id not set by seed'])

    def test_new_column_with_default_nullable_or_identity_is_fine(self):
        extra = [{'table_name': 'events', 'column_name': 'a', 'is_nullable': 'NO', 'column_default': "'x'::text", 'is_identity': 'NO'},
                 {'table_name': 'events', 'column_name': 'b', 'is_nullable': 'YES', 'column_default': None, 'is_identity': 'NO'},
                 {'table_name': 'event_translations', 'column_name': 'id', 'is_nullable': 'NO', 'column_default': None, 'is_identity': 'YES'},
                 {'table_name': 'unrelated', 'column_name': 'z', 'is_nullable': 'NO', 'column_default': None, 'is_identity': 'NO'}]
        self.assertEqual(seed.schema_problems(self.rows() + extra), [])

    def test_generated_columns_are_ignored(self):
        extra = [{'table_name': 'events', 'column_name': 'g', 'is_nullable': 'NO', 'column_default': None,
                  'is_identity': 'NO', 'is_generated': 'ALWAYS'}]
        self.assertEqual(seed.schema_problems(self.rows() + extra), [])

    def test_mismatch_reason_names_the_columns(self):
        rows = [r for r in self.rows() if not (r['table_name'] == 'events' and r['column_name'] == 'venue')]
        with self.assertRaisesRegex(seed.SeedError, 'events.venue missing'):
            seed.check_schema_rows(rows)

    def test_seed_sql_writes_only_declared_columns(self):
        dataset = se.load_dataset()
        sql = se.build_sql(dataset, se.build_plan(dataset, utc(2026, 11, 30, 8)))
        import re
        for table in ('events', 'geo_point', 'sponsored_offer'):
            columns = seed.REQUIRED_COLUMNS[table]
            written = set()
            for match in re.finditer(rf'INSERT INTO {table} \(([^)]*)\)', sql):
                written |= {c.strip() for c in match.group(1).split(',')}
            self.assertTrue(written <= columns, written - columns)


class ScheduleTest(unittest.TestCase):
    def test_run_day_uses_warsaw_midnight_not_utc(self):
        self.assertEqual(se.run_day(utc(2026, 11, 30, 22, 59), WARSAW).isoformat(), '2026-11-30')
        self.assertEqual(se.run_day(utc(2026, 11, 30, 23, 1), WARSAW).isoformat(), '2026-12-01')

    def test_day_offset_and_weekday_strictly_after_run_day(self):
        saturday = datetime(2026, 12, 5).date()
        self.assertEqual(se.start_date({'weekday': 6}, saturday).isoformat(), '2026-12-12')
        self.assertEqual(se.start_date({'weekday': 6}, datetime(2026, 12, 4).date()).isoformat(), '2026-12-05')
        self.assertEqual(se.start_date({'dayOffset': 1}, saturday).isoformat(), '2026-12-06')

    def test_window_across_midnight(self):
        start, end = se.schedule_window({'dayOffset': 1, 'time': '23:00', 'durationMinutes': 300},
                                        datetime(2026, 11, 30).date(), WARSAW)
        self.assertEqual((se.local_iso(start), se.local_iso(end)), ('2026-12-01T23:00', '2026-12-02T04:00'))

    def test_spring_dst_keeps_absolute_duration(self):
        # 2027-03-28 02:00 CET -> 03:00 CEST; pięć godzin trwania kończy się o 05:00 czasu zegarowego.
        start, end = se.schedule_window({'dayOffset': 1, 'time': '23:00', 'durationMinutes': 300},
                                        datetime(2027, 3, 26).date(), WARSAW)
        self.assertEqual((se.local_iso(start), se.local_iso(end)), ('2027-03-27T23:00', '2027-03-28T05:00'))

    def test_autumn_dst_keeps_absolute_duration(self):
        start, end = se.schedule_window({'dayOffset': 1, 'time': '23:00', 'durationMinutes': 300},
                                        datetime(2026, 10, 23).date(), WARSAW)
        self.assertEqual((se.local_iso(start), se.local_iso(end)), ('2026-10-24T23:00', '2026-10-25T03:00'))

    def test_nonexistent_local_start_moves_forward(self):
        start, _ = se.schedule_window({'dayOffset': 1, 'time': '02:30', 'durationMinutes': 60},
                                      datetime(2027, 3, 27).date(), WARSAW)
        self.assertEqual(se.local_iso(start), '2027-03-28T03:30')

    def test_autumn_ambiguous_start_uses_first_occurrence(self):
        # 2026-10-25 02:30 występuje dwa razy; fold=0 to pierwsza (CEST, UTC+2).
        start, end = se.schedule_window({'dayOffset': 1, 'time': '02:30', 'durationMinutes': 60},
                                        datetime(2026, 10, 24).date(), WARSAW)
        self.assertEqual(start.utcoffset().total_seconds(), 7200)
        self.assertEqual(se.local_iso(end), '2026-10-25T02:30')

    def test_multiday_event(self):
        start, end = se.schedule_window({'dayOffset': 10, 'time': '12:00', 'durationMinutes': 3240},
                                        datetime(2026, 11, 30).date(), WARSAW)
        self.assertEqual((se.local_iso(start), se.local_iso(end)), ('2026-12-10T12:00', '2026-12-12T18:00'))

    def test_plan_future_and_stable_content(self):
        dataset = se.load_dataset()
        for now in (utc(2026, 11, 30, 23, 30), utc(2027, 3, 27, 12), utc(2027, 10, 30, 22, 59)):
            plan = se.build_plan(dataset, now)
            self.assertTrue(all(e['start'] > now and e['end'] > e['start'] for e in plan['events']))
        first = se.catalog(dataset, se.build_plan(dataset, utc(2026, 11, 30, 8)))
        later = se.catalog(dataset, se.build_plan(dataset, utc(2026, 12, 9, 8)))
        strip = lambda c: {k: {f: v for f, v in e.items() if f not in {'start', 'end', 'occurrences'}} for k, e in c['events'].items()}
        self.assertEqual(strip(first), strip(later))
        self.assertNotEqual(first['events']['bieg-parkowy']['start'], later['events']['bieg-parkowy']['start'])


class SqlPlanTest(unittest.TestCase):
    def setUp(self):
        self.dataset = se.load_dataset()
        self.plan = se.build_plan(self.dataset, utc(2026, 11, 30, 8))

    def test_uuids_deterministic(self):
        again = se.build_plan(self.dataset, utc(2026, 12, 20, 8))
        self.assertEqual([e['uuid'] for e in self.plan['events']], [e['uuid'] for e in again['events']])
        self.assertEqual(len({e['uuid'] for e in self.plan['events']}), len(self.plan['events']))

    def test_sql_is_upsert_without_duplicates(self):
        sql = se.build_sql(self.dataset, self.plan)
        self.assertIn('SYNTHETIC_OWNERSHIP_CONFLICT', sql)
        self.assertEqual(sql.count('INSERT INTO events ('), len(self.plan['events']))
        self.assertEqual(sql.count('WHERE NOT EXISTS (SELECT 1 FROM events WHERE uuid ='), len(self.plan['events']))
        self.assertEqual(sql.count('UPDATE events SET name ='), len(self.plan['events']))
        self.assertNotRegex(sql, r'DELETE FROM (events|geo_point|users|cities)\b')
        self.assertIn("SET status = 'HIDDEN'", sql)

    def test_time_precision_is_exact_unless_the_fixture_says_otherwise(self):
        sql = se.build_sql(self.dataset, self.plan)
        lecture = next(e['uuid'] for e in self.plan['events'] if e['key'] == 'wyklad-zdrowie')
        updates = [line for line in sql.splitlines() if line.startswith('UPDATE events SET name =')]
        self.assertEqual([line for line in updates if "event_time_precision = 'DATE_ONLY'" in line],
                         [line for line in updates if lecture in line])
        self.assertEqual(sum("event_time_precision = 'EXACT'" in line for line in updates), len(updates) - 1)
        broken = copy.deepcopy(self.dataset)
        next(e for e in broken['events'] if e['key'] == 'wyklad-zdrowie')['timePrecision'] = 'SOMETIME'
        with self.assertRaisesRegex(Exception, 'EVENT_TIME_PRECISION'):
            se.validate_dataset(broken)

    def test_every_event_has_an_occurrence_row_and_multi_events_have_several(self):
        sql = se.build_sql(self.dataset, self.plan)
        expected = sum(len(e['occurrences']) for e in self.plan['events'])
        self.assertEqual(sql.count('INSERT INTO event_occurrences ('), expected)
        # Zapis jest idempotentny: terminy wydarzenia są kasowane i wstawiane od nowa, jak kategorie.
        self.assertEqual(sql.count('DELETE FROM event_occurrences WHERE event_id ='), len(self.plan['events']))
        multi = {e['key']: len(e['occurrences']) for e in self.plan['events'] if len(e['occurrences']) > 1}
        self.assertEqual(multi, {'kino-plenerowe-cykl-warszawa': 4, 'spektakl-seria-warszawa': 3,
                                 'festiwal-jedzenia-cztery-dni-warszawa': 4, 'spacer-kazimierz-terminy-krakow': 3})
        self.assertEqual(expected, len(self.plan['events']) + sum(n - 1 for n in multi.values()))
        self.assertIn("'occurrences', (SELECT count(*) FROM event_occurrences", sql)

    def test_envelope_is_earliest_start_and_latest_end_of_the_occurrences(self):
        for event in self.plan['events']:
            starts = [start for start, _ in event['occurrences']]
            self.assertEqual(starts, sorted(starts), event['key'])
            self.assertEqual(len({s.astimezone(timezone.utc) for s in starts}), len(starts), event['key'])
            self.assertEqual(event['start'], starts[0], event['key'])
            self.assertEqual(max(end for _, end in event['occurrences']), event['end'], event['key'])
            if len(event['occurrences']) == 1:
                self.assertEqual(event['occurrences'], [(event['start'], event['end'])], event['key'])

    def test_occurrence_rows_stay_in_a_stable_order_between_runs(self):
        later = se.build_plan(self.dataset, utc(2026, 12, 20, 8))
        self.assertEqual([[(s - e['start']).days >= 0 for s, _ in e['occurrences']] for e in later['events']],
                         [[(s - e['start']).days >= 0 for s, _ in e['occurrences']] for e in self.plan['events']])
        cinema = next(e for e in self.plan['events'] if e['key'] == 'kino-plenerowe-cykl-warszawa')
        self.assertEqual([se.local_iso(s) for s, _ in cinema['occurrences']],
                         ['2026-12-02T21:00', '2026-12-09T21:00', '2026-12-16T21:00', '2026-12-23T21:00'])

    def test_food_festival_uses_day_offsets_only_and_its_dates_match_the_description(self):
        item = next(e for e in self.dataset['events'] if e['key'] == 'festiwal-jedzenia-cztery-dni-warszawa')
        schedules = [item['schedule'], *item['additionalSchedules']]
        # One kind of schedule only: mixing a weekday with day offsets made the dates depend on the day of the run.
        self.assertTrue(all(set(s) == {'dayOffset', 'time', 'durationMinutes'} for s in schedules), schedules)
        self.assertEqual([s['dayOffset'] for s in schedules], [6, 7, 13, 14])
        # The text says: two days in a row, and two more a week later.
        self.assertIn('dwa dni festiwalowe pod rząd', item['description']['pl'])
        self.assertIn('two festival days in a row', item['description']['en'])
        for run in (utc(2026, 11, 30, 8), utc(2026, 12, 5, 8), utc(2026, 12, 6, 8)):
            plan = se.build_plan(self.dataset, run)
            festival = next(e for e in plan['events'] if e['key'] == item['key'])
            today = se.run_day(run, festival['occurrences'][0][0].tzinfo)
            days = [(start.date() - today).days for start, _ in festival['occurrences']]
            self.assertEqual(days, [6, 7, 13, 14], run)

    def test_additional_schedules_are_validated_and_start_must_be_future(self):
        broken = copy.deepcopy(self.dataset)
        broken['events'][0]['additionalSchedules'] = []
        with self.assertRaisesRegex(se.DatasetError, 'EVENT_OCCURRENCES'):
            se.validate_dataset(broken)
        broken['events'][0]['additionalSchedules'] = [{'date': '2026-12-01', 'time': '10:00', 'durationMinutes': 60}]
        with self.assertRaisesRegex(se.DatasetError, 'SCHEDULE_SHAPE'):
            se.validate_dataset(broken)
        broken['events'][0]['additionalSchedules'] = [{'dayOffset': 366, 'time': '10:00', 'durationMinutes': 60}]
        with self.assertRaisesRegex(se.DatasetError, 'SCHEDULE_DAY_OFFSET'):
            se.validate_dataset(broken)
        broken['events'][0]['extra'] = 1
        with self.assertRaisesRegex(se.DatasetError, 'EVENT_SHAPE'):
            se.validate_dataset(broken)

    def test_same_start_in_two_schedules_is_one_occurrence(self):
        item = copy.deepcopy(self.dataset['events'][0])
        item['additionalSchedules'] = [dict(item['schedule'])]
        today = datetime(2026, 11, 30).date()
        self.assertEqual(len(se.occurrence_windows(item, today, WARSAW)), 1)

    def test_catalog_lists_occurrences_for_every_event(self):
        cat = se.catalog(self.dataset, self.plan)
        for key, event in cat['events'].items():
            self.assertTrue(event['occurrences'], key)
            self.assertEqual(event['occurrences'][0]['start'], event['start'], key)
        self.assertEqual(len(cat['events']['spektakl-seria-warszawa']['occurrences']), 3)
        self.assertEqual(len(cat['events']['bieg-parkowy']['occurrences']), 1)
        self.assertEqual(cat['scenarios']['multi-occurrence']['eventKeys'], sorted(
            ['kino-plenerowe-cykl-warszawa', 'spektakl-seria-warszawa', 'festiwal-jedzenia-cztery-dni-warszawa',
             'spacer-kazimierz-terminy-krakow']))

    def test_sql_differs_only_by_dates_between_runs(self):
        later = se.build_plan(self.dataset, utc(2026, 12, 20, 8))
        dates = r"'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}Z)?'"
        import re
        normalize = lambda s: re.sub(dates, "'DATE'", s)
        self.assertEqual(normalize(se.build_sql(self.dataset, self.plan)),
                         normalize(se.build_sql(self.dataset, later)))

    def test_previous_dataset_versions_are_hidden_not_duplicated(self):
        sql = se.build_sql(self.dataset, self.plan)
        self.assertIn("source LIKE 'synthetic-seed-v%' AND uuid NOT IN", sql)
        self.assertIn("source NOT LIKE 'synthetic-seed-v%'", sql)

    def test_dataset_text_fits_database_columns(self):
        broken = copy.deepcopy(self.dataset)
        broken['events'][0]['title']['pl'] = 'x' * 101
        with self.assertRaisesRegex(se.DatasetError, 'EVENT_TEXT'):
            se.validate_dataset(broken)
        broken = copy.deepcopy(self.dataset)
        broken['events'][0]['address'] = 'x' * 151
        with self.assertRaisesRegex(se.DatasetError, 'EVENT_PLACE'):
            se.validate_dataset(broken)

    def test_literal_escaping(self):
        self.assertEqual(se.sql_literal("O'Neil"), "'O''Neil'")
        self.assertEqual(se.sql_literal(None), 'NULL')
        with self.assertRaises(se.DatasetError):
            se.sql_literal('a\x00b')

    def test_catalog_maps_scenarios_to_keys(self):
        cat = se.catalog(self.dataset, self.plan)
        self.assertEqual(len(cat['events']), len(self.dataset['events']))
        self.assertEqual(cat['areas']['emptyArea']['eventKeys'], [])
        self.assertEqual(len(cat['areas']['pragaCluster']['eventKeys']), 3)
        self.assertEqual(len(cat['scenarios']['ai-free-jazz-saturday-krakow']['eventKeys']), 3)
        self.assertTrue(all(e['latitude'] != '52.2319' for e in cat['events'].values()))


class FakePoint:
    def __init__(self, ident, payload):
        self.id, self.payload = ident, payload


class FakeQdrant:
    def __init__(self):
        self.points = {}

    def retrieve(self, collection_name, ids, with_payload, with_vectors):
        return [FakePoint(i, self.points[i]) for i in ids if i in self.points]

    def upsert(self, collection_name, wait, points):
        for point in points:
            self.points[str(point.id)] = point.payload

    def delete(self, collection_name, points_selector, wait):
        for ident in points_selector:
            self.points.pop(ident, None)

    def count(self, collection_name, exact, count_filter):
        """Liczy punkty spełniające warunki `FieldCondition` z `Filter.must` (klucz zagnieżdżony po kropce)."""
        def value(payload, key):
            for part in key.split('.'):
                payload = payload.get(part) if isinstance(payload, dict) else None
            return payload

        def passes(payload, condition):
            found = value(payload, condition.key)
            if condition.match is not None:
                return found == condition.match.value
            return found is not None and found >= condition.range.gte
        matching = [p for p in self.points.values() if all(passes(p, c) for c in count_filter.must)]
        return types.SimpleNamespace(count=len(matching))


def fake_price_rule(access, minimum=None, maximum=None, currency=None):
    """Uproszczona reguła `price_interval_pln` z event-ai: FREE to 0..0, PAID z ceną to jej przedział, reszta brak."""
    if access == 'FREE':
        return 0.0, 0.0
    if access == 'PAID' and minimum is not None and currency in (None, 'PLN'):
        return float(minimum), float(max(minimum, maximum if maximum is not None else minimum))
    return None


class WorkerIdempotencyTest(unittest.TestCase):
    """Worker z fałszywym Qdrant i fałszywym EventService: drugie uruchomienie nie dubluje punktów."""

    def setUp(self):
        models = types.ModuleType('qdrant_client.models')
        models.PointStruct = lambda id, vector, payload: types.SimpleNamespace(id=id, vector=vector, payload=payload)
        models.Filter = lambda must: types.SimpleNamespace(must=must)
        models.FieldCondition = lambda key, match=None, range=None: types.SimpleNamespace(key=key, match=match, range=range)
        models.MatchValue = lambda value: types.SimpleNamespace(value=value)
        models.Range = lambda gte=None: types.SimpleNamespace(gte=gte)
        chunking = types.ModuleType('app.core.usecase.chunking_service')
        chunking.build_chunk_point_id = lambda event_id, index: f'{event_id[:-2]}{index:02d}'
        base = types.ModuleType('fixture_index_worker')
        base.WorkerError = type('WorkerError', (Exception,), {})
        base.NoDatabase = object
        self.modules = {'qdrant_client': types.ModuleType('qdrant_client'), 'qdrant_client.models': models,
                        'app.core.usecase.chunking_service': chunking, 'fixture_index_worker': base}
        self.saved = {k: sys.modules.get(k) for k in self.modules}
        sys.modules.update(self.modules)
        source = (Path(se.ROOT) / 'lib/synthetic_seed_worker.py').read_text().replace('\nmain()\n', '\n')
        self.worker = types.ModuleType('synthetic_seed_worker')
        exec(compile(source, 'synthetic_seed_worker', 'exec'), self.worker.__dict__)

    def tearDown(self):
        for key, value in self.saved.items():
            if value is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = value

    def run_index(self, client, event_id, date, chunks):
        marker = {'datasetId': 'synthetic-events-v1', 'datasetSha256': 'x'}
        store = self.worker.SyntheticStore(client, 'events', marker)
        plan = {event_id} if chunks == 0 else {f'{event_id[:-2]}{i:02d}' for i in range(chunks)}
        store.delete(set(self.worker.candidate_ids(event_id)) - plan, event_id)
        for point in sorted(plan):
            store.upsert(point, [0.1, 0.2], {'event_id': event_id, 'date': date})

    def test_second_run_updates_in_place(self):
        client = FakeQdrant()
        event_id = 'aaaaaaaa-aaaa-5aaa-8aaa-aaaaaaaaaa99'
        self.run_index(client, event_id, '2026-12-01', 3)
        self.run_index(client, event_id, '2026-12-08', 3)
        self.assertEqual(len(client.points), 3)
        self.assertTrue(all(p['date'] == '2026-12-08' for p in client.points.values()))

    def test_fewer_chunks_removes_stale_points(self):
        client = FakeQdrant()
        event_id = 'bbbbbbbb-bbbb-5bbb-8bbb-bbbbbbbbbb99'
        self.run_index(client, event_id, '2026-12-01', 4)
        self.run_index(client, event_id, '2026-12-01', 0)
        self.assertEqual(set(client.points), {event_id})

    def test_points_of_previous_dataset_version_are_owned(self):
        client = FakeQdrant()
        event_id = 'dddddddd-dddd-5ddd-8ddd-dddddddddd99'
        client.points[event_id] = {'event_id': event_id, 'synthetic_seed': {'datasetId': 'synthetic-events-v0'}}
        store = self.worker.SyntheticStore(client, 'events', {'datasetId': 'synthetic-events-v1', 'datasetSha256': 'x'})
        self.assertEqual(store.delete(self.worker.candidate_ids(event_id), event_id), {event_id})
        self.assertEqual(client.points, {})

    def execute_with_fakes(self, client, retired=None, price_rule=fake_price_rule):
        """`execute` workera z fałszywym `EventService` (jak ingest legacy: punkt bez pól ceny) i fałszywym Qdrant.

        `price_rule=None` odtwarza obraz event-ai bez modułu reguły ceny. Zwraca `(result, again, dataset)`: wynik pierwszego i drugiego przebiegu.
        """
        outer = self

        class Service:
            def __init__(self, database, store, embeddings, enrichment=None):
                self.store = store
                self.chunking_service = types.SimpleNamespace(
                    planned_point_ids=lambda event_id, *args, **kwargs: [event_id])
            _build_bilingual_title = staticmethod(lambda event: event.name)
            _build_bilingual_description = staticmethod(lambda event: '')
            def index_event(self, event_id, event):
                # Jak prawdziwy EventService (ADR 0008): punkt dostaje INACTIVE, a worker seeda ma go wymusić na ACTIVE.
                payload = {'event_id': event_id, 'date': event.event_date.isoformat(), 'visibility': 'INACTIVE'}
                self.store.upsert(event_id, [0.5], payload)

        embeddings = types.SimpleNamespace(get_dimension=lambda: 1)
        settings = types.SimpleNamespace(qdrant_collection_events='events', embeddings_provider='voyage', qdrant_vector_size=1,
                                         index_enrichment_enabled=False, llm_provider='anthropic')
        base = sys.modules['fixture_index_worker']
        base.connect_existing_collection = lambda: (client, settings)
        base.projection_target = lambda _settings: {'qdrantTarget': 'http://qdrant:6333', 'collection': 'events'}
        fakes = {'app.adapters.embeddings.cached_embeddings': types.SimpleNamespace(
                    build_cached_embeddings=lambda given, directory, record_new: embeddings),
                 'app.config.embeddings_provider': types.SimpleNamespace(
                    build_embeddings_factory=lambda given: (lambda: embeddings if given is settings else None),
                    embeddings_model_id=lambda given: 'voyage/fake-model'),
                 'app.core.usecase.event_service': types.SimpleNamespace(EventService=Service),
                 'app.core.domain': types.SimpleNamespace(Event=lambda **kw: types.SimpleNamespace(**kw),
                                                         EventSource=types.SimpleNamespace(MANUAL='manual'))}
        if price_rule is not None:
            fakes['app.core.domain.price_interval'] = types.SimpleNamespace(price_interval_pln=price_rule)
        saved = {k: sys.modules.get(k) for k in fakes}
        sys.modules.update(fakes)
        try:
            dataset = se.load_dataset()
            request = dict(se.index_request(dataset, se.build_plan(dataset, utc(2026, 11, 30, 8))),
                           retiredIds=[retired] if retired else [])
            result = self.worker.execute(request)
            again = self.worker.execute(request)
        finally:
            for key, value in saved.items():
                sys.modules.pop(key, None) if value is None else sys.modules.__setitem__(key, value)
        return result, again, dataset

    def test_execute_indexes_plan_and_removes_retired_points(self):
        client = FakeQdrant()
        retired = 'eeeeeeee-eeee-5eee-8eee-eeeeeeeeee99'
        client.points[retired] = {'event_id': retired, 'synthetic_seed': {'datasetId': 'synthetic-events-v1'}}
        result, again, dataset = self.execute_with_fakes(client, retired)
        self.assertEqual(result['events'], len(dataset['events']))
        self.assertEqual(result['stalePointsRemoved'], 1)
        self.assertEqual(again['stalePointsRemoved'], 0)
        self.assertEqual(len(client.points), len(dataset['events']))
        self.assertTrue(all(p['synthetic_seed']['datasetId'] == 'synthetic-events-v1' for p in client.points.values()))
        self.assertEqual({p['visibility'] for p in client.points.values()}, {'ACTIVE'})

    def test_points_carry_the_price_interval_used_by_the_qdrant_price_prefilter(self):
        client = FakeQdrant()
        result, again, dataset = self.execute_with_fakes(client)
        by_id = {e['uuid']: e['source'] for e in se.build_plan(dataset, utc(2026, 11, 30, 8))['events']}
        free = paid = unknown = 0
        for point_id, payload in client.points.items():
            item = by_id[payload['event_id']]
            if item['access'] == 'FREE':
                free += 1
                self.assertEqual((payload['price_min'], payload['price_max']), (0.0, 0.0))
            elif item['access'] == 'PAID':
                paid += 1
                self.assertEqual((payload['price_min'], payload['price_max']),
                                 (float(item['price']['min']), float(item['price']['max'])))
            else:
                unknown += 1
                self.assertNotIn('price_min', payload)
                self.assertNotIn('price_max', payload)
        self.assertTrue(free and paid and unknown, 'zestaw ma wydarzenia FREE, PAID i UNKNOWN')
        self.assertEqual(result['priceFields'], {'supported': True, 'points': free + paid})
        self.assertEqual(again['priceFields'], result['priceFields'])

    def test_price_fields_are_skipped_for_an_event_ai_without_the_price_rule(self):
        client = FakeQdrant()
        result, _, _ = self.execute_with_fakes(client, price_rule=None)
        self.assertEqual(result['priceFields'], {'supported': False, 'points': 0})
        self.assertTrue(all('price_min' not in p and 'price_max' not in p for p in client.points.values()))
        self.assertEqual(seed.price_warnings(result['priceFields']), [seed.PRICE_NOT_SUPPORTED_WARNING])
        self.assertEqual(seed.price_warnings({'supported': True, 'points': 3}), [])

    def test_missing_price_fields_in_qdrant_block_the_seed(self):
        client = FakeQdrant()
        upsert = client.upsert

        def drop_price(collection_name, wait, points):
            for point in points:
                point.payload.pop('price_min', None)
            upsert(collection_name, wait, points)
        client.upsert = drop_price
        with self.assertRaises(sys.modules['fixture_index_worker'].WorkerError) as caught:
            self.execute_with_fakes(client)
        self.assertEqual(str(caught.exception), 'PRICE_FIELDS_NOT_INDEXED')

    def test_index_request_carries_access_and_price_of_every_event(self):
        dataset = se.load_dataset()
        events = se.index_request(dataset, se.build_plan(dataset, utc(2026, 11, 30, 8)))['events']
        self.assertTrue(all('access' in e and 'price' in e for e in events))
        self.assertTrue(any(e['access'] == 'PAID' and e['price']['min'] > 0 for e in events))

    def test_points_are_written_visible_for_the_always_on_visibility_filter(self):
        client = FakeQdrant()
        event_id = 'ffffffff-ffff-5fff-8fff-ffffffffff99'
        self.run_index(client, event_id, '2026-12-01', 2)
        self.assertTrue(all(p['visibility'] == 'ACTIVE' for p in client.points.values()))

    def test_points_stay_visible_when_the_event_service_marks_them_inactive(self):
        client = FakeQdrant()
        event_id = 'ffffffff-ffff-5fff-8fff-ffffffffff98'
        store = self.worker.SyntheticStore(client, 'events', {'datasetId': 'synthetic-events-v1', 'datasetSha256': 'x'})
        # EventService.index_event w event-ai zapisuje `visibility: INACTIVE` (ADR 0008).
        store.upsert(event_id, [0.1, 0.2], {'event_id': event_id, 'date': '2026-12-01', 'visibility': 'INACTIVE'})
        self.assertEqual({p['visibility'] for p in client.points.values()}, {'ACTIVE'})
        staged = self.worker.SyntheticStore(client, 'events', {'datasetId': 'synthetic-events-v1', 'datasetSha256': 'x'}, staged=True)
        staged.upsert(event_id, [0.1, 0.2], {'event_id': event_id, 'date': '2026-12-01', 'visibility': 'INACTIVE'})
        staged.commit()
        self.assertEqual({p['visibility'] for p in client.points.values()}, {'ACTIVE'})

    def test_points_carry_the_geo_location_field_used_by_the_map_area_filter(self):
        client = FakeQdrant()
        event_id = 'ffffffff-ffff-5fff-8fff-ffffffffff97'
        store = self.worker.SyntheticStore(client, 'events', {'datasetId': 'synthetic-events-v1', 'datasetSha256': 'x'})
        store.upsert(event_id, [0.1, 0.2], {'event_id': event_id, 'latitude': 52.25, 'longitude': 21.04})
        store.upsert('ffffffff-ffff-5fff-8fff-ffffffffff96', [0.1, 0.2], {'event_id': 'ffffffff-ffff-5fff-8fff-ffffffffff96'})
        points = list(client.points.values())
        self.assertEqual(points[0]['location'], {'lat': 52.25, 'lon': 21.04})
        self.assertNotIn('location', points[1])

    def test_index_mode_defaults_to_the_worker_and_projection_is_selectable(self):
        self.assertEqual(seed.parse([]).index, 'worker')
        self.assertEqual(seed.parse(['--index', 'projection']).index, 'projection')

    def test_foreign_point_blocks_write(self):
        client = FakeQdrant()
        event_id = 'cccccccc-cccc-5ccc-8ccc-cccccccccc99'
        client.points[event_id] = {'event_id': event_id}
        with self.assertRaises(sys.modules['fixture_index_worker'].WorkerError):
            self.run_index(client, event_id, '2026-12-01', 0)


PROJECT_LABEL = 'com.docker.compose.project'
SERVICE_LABEL = 'com.docker.compose.service'
NUMBER_LABEL = 'com.docker.compose.container-number'
# Etykiety, które Compose zapisuje w obrazie postgis; dziedziczy je każdy kontener z tego obrazu.
IMAGE_LABELS = {PROJECT_LABEL: 'event-map-test', SERVICE_LABEL: 'postgres', 'maintainer': 'PostGIS Project'}
STACK_ID, TESTCONTAINERS_ID = 'a' * 12, 'b' * 12


class FakeEngine:
    """Atrapa `docker ps -q` i `docker inspect`: kontener pasuje, gdy spełnia każdy `--filter label=`."""

    def __init__(self, containers):
        self.containers = containers
        self.calls = []

    def __call__(self, args, **_):
        self.calls.append(args)
        if args[1] == 'inspect':
            return 'running healthy' if 'Health' in args[3] else 'running'
        filters = [args[i + 1][len('label='):] for i, arg in enumerate(args) if arg == '--filter']
        return '\n'.join(ident for ident, labels in self.containers.items()
                         if all((f.split('=', 1)[0] in labels) if '=' not in f else
                                labels.get(f.split('=', 1)[0]) == f.split('=', 1)[1] for f in filters))


class ComposeContainerSelectionTest(unittest.TestCase):
    """Wybór kontenera serwisu: kontener spoza stacku z etykietami obrazu nie jest serwisem projektu."""

    stack = dict(IMAGE_LABELS, **{NUMBER_LABEL: '1'})

    def select(self, containers, service='postgres', health=True):
        engine = FakeEngine(containers)
        with unittest.mock.patch.object(seed, 'tool', engine):
            return seed.container('docker', 'event-map-test', service, health), engine

    def test_stack_container_wins_over_container_with_image_labels(self):
        ident, _ = self.select({TESTCONTAINERS_ID: dict(IMAGE_LABELS), STACK_ID: self.stack})
        self.assertEqual(ident, STACK_ID)

    def test_selection_does_not_depend_on_container_order(self):
        ident, _ = self.select({STACK_ID: self.stack, TESTCONTAINERS_ID: dict(IMAGE_LABELS)})
        self.assertEqual(ident, STACK_ID)

    def test_grant_admin_and_accounts_use_the_same_selection(self):
        import grant_admin
        import local_accounts
        self.assertIs(grant_admin.seed, seed)
        self.assertIs(local_accounts.seed, seed)
        for service in ('postgres', 'next-to-you', 'qdrant'):
            labels = dict(self.stack, **{SERVICE_LABEL: service})
            decoy = dict(IMAGE_LABELS, **{SERVICE_LABEL: service})
            ident, _ = self.select({TESTCONTAINERS_ID: decoy, STACK_ID: labels}, service, service != 'qdrant')
            self.assertEqual(ident, STACK_ID)

    def test_only_container_with_image_labels_is_unavailable(self):
        with self.assertRaises(seed.SeedError) as caught:
            self.select({TESTCONTAINERS_ID: dict(IMAGE_LABELS)})
        self.assertEqual(str(caught.exception), 'POSTGRES_CONTAINER_UNAVAILABLE')

    def test_no_container_is_unavailable(self):
        with self.assertRaises(seed.SeedError) as caught:
            self.select({}, service='event-ai')
        self.assertEqual(str(caught.exception), 'EVENT_AI_CONTAINER_UNAVAILABLE')

    def test_other_project_and_other_service_are_not_selected(self):
        other = dict(self.stack, **{PROJECT_LABEL: 'event-map-other'})
        sibling = dict(self.stack, **{SERVICE_LABEL: 'qdrant'})
        with self.assertRaises(seed.SeedError):
            self.select({STACK_ID: other, TESTCONTAINERS_ID: sibling})

    def test_query_filters_by_project_service_and_container_number(self):
        _, engine = self.select({STACK_ID: self.stack})
        ps = next(call for call in engine.calls if call[1] == 'ps')
        self.assertIn(f'label={PROJECT_LABEL}=event-map-test', ps)
        self.assertIn(f'label={SERVICE_LABEL}=postgres', ps)
        self.assertIn(f'label={NUMBER_LABEL}', ps)


@unittest.skipUnless(os.environ.get('SYNTHETIC_SEED_LIVE_PROJECT'), 'wymaga działającego lokalnego stacku')
class LiveSeedIdempotencyTest(unittest.TestCase):
    """Dwa kolejne seedy na lokalnym stacku: ta sama liczba rekordów i punktów, nowe daty."""

    def test_reseed_is_idempotent(self):
        project = os.environ['SYNTHETIC_SEED_LIVE_PROJECT']
        engine = os.environ.get('CONTAINER_ENGINE', 'docker')
        out = Path(os.environ.get('SYNTHETIC_SEED_LIVE_CATALOG', '/tmp/event-map-synthetic-live/catalog.json'))
        args = Namespace(project=project, engine=engine, dataset=str(se.DATASET_PATH), catalog_out=str(out),
                         worker_timeout=600, dry_run=False)
        shifted = datetime.now(timezone.utc) + timedelta(days=7)
        first, earlier = seed.seed(args, now=shifted)
        second, cat = seed.seed(args)
        self.assertNotEqual(earlier['events']['bieg-parkowy']['start'], cat['events']['bieg-parkowy']['start'])
        self.assertEqual(first['events'], second['events'])
        self.assertEqual(first['qdrantPoints'], second['qdrantPoints'])
        pg = seed.container(engine, project, 'postgres', True)
        rows = seed.psql(engine, pg, "SELECT count(*), count(DISTINCT uuid) FROM events "
                                     "WHERE source = 'synthetic-seed-v1';").split('|')
        self.assertEqual(int(rows[0]), int(rows[1]))
        self.assertEqual(int(rows[0]), len(cat['events']))
        self.assertEqual(json.loads(out.read_text())['runDay'], cat['runDay'])
        start = seed.psql(engine, pg, "SELECT to_char(start_date, 'YYYY-MM-DD\"T\"HH24:MI') FROM events "
                                      "WHERE source = 'synthetic-seed-v1' AND source_event_id = 'bieg-parkowy';")
        self.assertEqual(start, cat['events']['bieg-parkowy']['start'])
        offers = seed.psql(engine, pg, "SELECT count(*), count(DISTINCT seed_key) FROM sponsored_offer "
                                       "WHERE dataset_id = 'synthetic-events-v1';").split('|')
        self.assertEqual((int(offers[0]), int(offers[1])), (len(cat['offers']), len(cat['offers'])))
        self.assertEqual(first['offers'], second['offers'])


if __name__ == '__main__':
    unittest.main()
