"""Testy fikcyjnych ofert reklamowych zestawu: kontrakt, pokrycie, daty, SQL, katalog i schemat."""
import copy
import json
import re
import sys
import unittest
from argparse import Namespace
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
import synthetic_events as se
import synthetic_offers as so
import synthetic_seed as seed

WARSAW = ZoneInfo('Europe/Warsaw')
# Nazwy istniejących sieci; marki zestawu muszą być zmyślone.
REAL_BRANDS = ('żabka', 'zabka', 'circle k', 'starbucks', "mcdonald", 'kfc', 'costa', 'biedronka', 'decathlon',
               'empik', 'ibis', 'hilton', 'marriott', 'orlen', 'lidl', 'carrefour', 'subway', 'pizza hut')


def utc(*parts):
    return datetime(*parts, tzinfo=timezone.utc)


class OffersTestCase(unittest.TestCase):
    def setUp(self):
        self.dataset = se.load_dataset()

    def offer(self, key):
        return next(o for o in self.dataset['offers'] if o['key'] == key)

    def mutated(self, change):
        broken = copy.deepcopy(self.dataset)
        change(broken)
        return broken

    def assertRejected(self, code, change):
        with self.assertRaisesRegex(se.DatasetError, f'^{code}$'):
            se.validate_dataset(self.mutated(change))


class OfferContractTest(OffersTestCase):
    def test_fixture_loads_with_dataset_and_keeps_dataset_id(self):
        self.assertEqual(self.dataset['datasetId'], 'synthetic-events-v1')
        self.assertEqual(len(self.dataset['offers']), 13)
        keys = [o['key'] for o in self.dataset['offers']]
        self.assertEqual(len(set(keys)), len(keys))
        self.assertTrue(all(re.fullmatch(r'offer-[a-z0-9]+(-[a-z0-9]+)*', k) for k in keys))

    def test_fixture_has_relative_dates_only_and_fictional_brands(self):
        raw = so.offers_path().read_text(encoding='utf-8')
        self.assertNotRegex(raw, r'\d{4}-\d{2}-\d{2}')
        brands = ' '.join(o['brand'].lower() for o in self.dataset['offers'])
        for real in REAL_BRANDS:
            self.assertNotIn(real, brands)
        self.assertEqual(len({o['color'] for o in self.dataset['offers']}), len(self.dataset['offers']))

    def test_every_offer_matches_database_dictionary_and_alcohol_rule(self):
        for offer in self.dataset['offers']:
            self.assertIn(offer['category'], {'food', 'cafe', 'pub', 'hotel', 'sport_shop', 'bookshop'})
            self.assertEqual(offer['alcohol'], offer['category'] == 'pub', offer['key'])
            self.assertRegex(offer['color'], r'^#[0-9A-Fa-f]{6}$')
            self.assertTrue((se.IMAGES_DIR / f"{offer['image']}.jpg").exists(), offer['key'])

    def test_points_are_disjoint_from_events_and_each_other(self):
        points = [(o['latitude'], o['longitude']) for o in self.dataset['offers']]
        events = {(e['latitude'], e['longitude']) for e in self.dataset['events']}
        self.assertEqual(len(set(points)), len(points))
        self.assertFalse(set(points) & events)

    def test_active_offers_are_close_to_event_clusters(self):
        for offer in self.dataset['offers']:
            nearest = min(((e['latitude'] - offer['latitude']) * 111) ** 2
                          + ((e['longitude'] - offer['longitude']) * 70) ** 2
                          for e in self.dataset['events'] if e['city'] == offer['city']) ** 0.5
            self.assertLess(nearest, 1.5, offer['key'])

    def test_rejects_missing_or_empty_brand(self):
        self.assertRejected('OFFER_BRAND', lambda d: d['offers'][0].update(brand=''))
        self.assertRejected('OFFER_BRAND', lambda d: d['offers'][0].update(brand='   '))
        self.assertRejected('OFFER_BRAND', lambda d: d['offers'][0].update(brand=None))
        # Długość surowej wartości: varchar(80) w bazie nie przyjmie marki ze spacjami ponad limit.
        self.assertRejected('OFFER_BRAND', lambda d: d['offers'][0].update(brand=' ' * 2 + 'B' * 79))

    def test_rejects_whitespace_only_texts(self):
        self.assertRejected('OFFER_TEXT', lambda d: d['offers'][0].update(title='     '))
        self.assertRejected('OFFER_TEXT', lambda d: d['offers'][0].update(detail='    '))
        self.assertRejected('OFFER_TIME_LABEL', lambda d: d['offers'][0].update(timeLabel='  '))
        self.assertRejected('OFFER_SHAPE', lambda d: d['offers'][0].pop('brand'))

    def test_rejects_missing_image_value_or_file(self):
        self.assertRejected('OFFER_IMAGE', lambda d: d['offers'][0].update(image=''))
        self.assertRejected('OFFER_IMAGE', lambda d: d['offers'][0].update(image=None))
        self.assertRejected('OFFER_SHAPE', lambda d: d['offers'][0].pop('image'))
        self.assertRejected('OFFER_IMAGE_MISSING', lambda d: d['offers'][0].update(image='no-such-offer-image'))

    def test_rejects_missing_or_invalid_point(self):
        self.assertRejected('OFFER_POINT', lambda d: d['offers'][0].update(latitude=None))
        self.assertRejected('OFFER_POINT', lambda d: d['offers'][0].update(longitude='21.0'))
        self.assertRejected('OFFER_POINT', lambda d: d['offers'][0].update(latitude=True))
        self.assertRejected('OFFER_POINT', lambda d: d['offers'][0].update(latitude=91))
        # Punkt Warszawy podpięty pod Kraków leży poza zasięgiem miasta.
        self.assertRejected('OFFER_POINT', lambda d: d['offers'][0].update(city='krakow'))
        self.assertRejected('OFFER_SHAPE', lambda d: d['offers'][0].pop('latitude'))

    def test_rejects_point_shared_with_event_or_other_offer(self):
        def on_event(d):
            event = next(e for e in d['events'] if e['city'] == 'warsaw' and not se.in_area(e, d['areas']['centerDense']))
            d['offers'][0].update(latitude=event['latitude'], longitude=event['longitude'])
        self.assertRejected('OFFER_POINT_NOT_DISJOINT', on_event)
        self.assertRejected('OFFER_POINT_NOT_DISJOINT',
                            lambda d: d['offers'][1].update(latitude=d['offers'][0]['latitude'],
                                                            longitude=d['offers'][0]['longitude']))

    def test_rejects_category_outside_dictionary(self):
        self.assertRejected('OFFER_CATEGORY', lambda d: d['offers'][0].update(category='casino'))
        self.assertRejected('OFFER_CATEGORY', lambda d: d['offers'][0].update(category=None))

    def test_rejects_invalid_color(self):
        for color in ('red', '#12345', '#GGGGGG', '123456', '#1234567', None):
            with self.subTest(color=color):
                self.assertRejected('OFFER_COLOR', lambda d, c=color: d['offers'][0].update(color=c))

    def test_rejects_invalid_validity(self):
        for validity in ({'fromDayOffset': 0, 'days': 0}, {'fromDayOffset': 1, 'days': 30},
                         {'fromDayOffset': 0}, {'fromDayOffset': 0, 'days': 30.5},
                         {'fromDayOffset': 0, 'days': 400}, '2026-12-01'):
            with self.subTest(validity=validity):
                self.assertRejected('OFFER_VALIDITY', lambda d, v=validity: d['offers'][0].update(validity=v))

    def test_rejects_duplicate_key_text_and_alcohol_mismatch(self):
        self.assertRejected('OFFER_KEY_DUPLICATE', lambda d: d['offers'][1].update(key=d['offers'][0]['key']))
        self.assertRejected('OFFER_KEY', lambda d: d['offers'][0].update(key='Offer_Pub'))
        self.assertRejected('OFFER_TEXT', lambda d: d['offers'][0].update(title='x' * 121))
        self.assertRejected('OFFER_TEXT', lambda d: d['offers'][0].update(detail='x' * 241))
        self.assertRejected('OFFER_TIME_LABEL', lambda d: d['offers'][0].update(timeLabel='x' * 41))
        self.assertRejected('OFFER_ALCOHOL', lambda d: self_offer(d, 'offer-warsaw-pub').update(alcohol=False))
        self.assertRejected('OFFER_ALCOHOL', lambda d: self_offer(d, 'offer-warsaw-cafe').update(alcohol=True))
        self.assertRejected('OFFER_SHAPE', lambda d: d['offers'][0].update(extra='x'))

    def test_rejects_empty_offer_list(self):
        self.assertRejected('OFFER_SHAPE', lambda d: d.update(offers=[]))


def self_offer(dataset, key):
    return next(o for o in dataset['offers'] if o['key'] == key)


class OfferCoverageTest(OffersTestCase):
    def test_warsaw_covers_required_categories_with_live_offers(self):
        live = {o['category'] for o in self.dataset['offers'] if o['city'] == 'warsaw' and so.is_live(o)}
        self.assertTrue({'pub', 'cafe', 'hotel', 'food', 'sport_shop'} <= live)

    def test_other_cities_have_two_or_three_live_offers_and_empty_city_none(self):
        for city in ('krakow', 'wroclaw'):
            self.assertIn(sum(so.is_live(o) and o['city'] == city for o in self.dataset['offers']), (2, 3))
        self.assertFalse([o for o in self.dataset['offers'] if o['city'] == self.dataset['emptyCity']['slug']])

    def test_exactly_one_expired_and_one_inactive_control_in_warsaw(self):
        expired = [o for o in self.dataset['offers'] if so.is_expired(o)]
        inactive = [o for o in self.dataset['offers'] if not o['active']]
        self.assertEqual([o['city'] for o in expired], ['warsaw'])
        self.assertEqual([o['city'] for o in inactive], ['warsaw'])
        self.assertTrue(all(so.is_live(o) for o in self.dataset['offers'] if o not in expired + inactive))

    def test_offers_stay_outside_map_test_areas(self):
        for offer in self.dataset['offers']:
            for name in ('pragaCluster', 'centerDense', 'emptyArea'):
                self.assertFalse(se.in_area(offer, self.dataset['areas'][name]), (offer['key'], name))

    def test_adding_offers_does_not_change_event_subsets(self):
        areas = self.dataset['areas']
        self.assertEqual(sum(se.in_area(e, areas['pragaCluster']) for e in self.dataset['events']), 3)
        self.assertEqual(sum(se.in_area(e, areas['centerDense']) for e in self.dataset['events']), 8)
        self.assertEqual(len(self.dataset['events']), 549)

    def test_rejects_missing_warsaw_category(self):
        self.assertRejected('COVERAGE_OFFERS_WARSAW', lambda d: d.update(
            offers=[o for o in d['offers'] if o['key'] != 'offer-warsaw-pub']))

    def test_rejects_wrong_number_of_expired_or_inactive(self):
        def second_expired(d):
            self_offer(d, 'offer-warsaw-food').update(validity={'fromDayOffset': -20, 'days': 10})
        self.assertRejected('COVERAGE_OFFERS_EXPIRED', second_expired)
        self.assertRejected('COVERAGE_OFFERS_EXPIRED', lambda d: d.update(
            offers=[o for o in d['offers'] if o['key'] != 'offer-warsaw-bookshop-expired']))
        self.assertRejected('COVERAGE_OFFERS_INACTIVE', lambda d: self_offer(d, 'offer-warsaw-food').update(active=False))
        self.assertRejected('COVERAGE_OFFERS_INACTIVE', lambda d: d.update(
            offers=[o for o in d['offers'] if o['key'] != 'offer-warsaw-cafe-inactive']))

    def test_rejects_active_offer_with_short_or_shifted_window(self):
        self.assertRejected('COVERAGE_OFFERS_WINDOW',
                            lambda d: self_offer(d, 'offer-warsaw-food').update(validity={'fromDayOffset': 0, 'days': 10}))
        self.assertRejected('COVERAGE_OFFERS_WINDOW',
                            lambda d: self_offer(d, 'offer-warsaw-food').update(validity={'fromDayOffset': -5, 'days': 40}))

    def test_rejects_offer_in_empty_city_or_wrong_city_count(self):
        def in_gdansk(d):
            self_offer(d, 'offer-wroclaw-bookshop').update(city='gdansk', latitude=54.352, longitude=18.6466)
        self.assertRejected('COVERAGE_OFFERS_EMPTY_CITY', in_gdansk)
        self.assertRejected('COVERAGE_OFFERS_CITY', lambda d: d.update(
            offers=[o for o in d['offers'] if o['city'] != 'krakow' or o['category'] == 'pub']))

    def test_rejects_offer_inside_map_test_area_and_duplicate_colors(self):
        self.assertRejected('COVERAGE_OFFERS_AREA',
                            lambda d: d['offers'][0].update(latitude=52.230, longitude=21.011))
        self.assertRejected('COVERAGE_OFFERS_COLOR',
                            lambda d: d['offers'][1].update(color=d['offers'][0]['color'].lower()))


class OfferDatesTest(OffersTestCase):
    def plan(self, now):
        return {o['key']: o for o in se.build_plan(self.dataset, now)['offers']}

    def test_windows_start_at_warsaw_midnight_of_run_day(self):
        plan = self.plan(utc(2026, 12, 3, 8))
        pub = plan['offer-warsaw-pub']
        self.assertEqual(pub['validFrom'].astimezone(WARSAW).isoformat(), '2026-12-03T00:00:00+01:00')
        self.assertEqual(pub['validTo'].astimezone(WARSAW).isoformat(), '2027-01-17T00:00:00+01:00')
        expired = plan['offer-warsaw-bookshop-expired']
        self.assertEqual(expired['validFrom'].astimezone(WARSAW).isoformat(), '2026-11-13T00:00:00+01:00')
        self.assertEqual(expired['validTo'].astimezone(WARSAW).isoformat(), '2026-11-23T00:00:00+01:00')

    def test_run_day_is_warsaw_not_utc(self):
        # 23:30 UTC to już następny dzień w Warszawie.
        pub = self.plan(utc(2026, 12, 2, 23, 30))['offer-warsaw-pub']
        self.assertEqual(pub['validFrom'], utc(2026, 12, 2, 23))

    def test_next_day_shifts_windows_and_keeps_ids(self):
        today, tomorrow = self.plan(utc(2026, 12, 3, 8)), self.plan(utc(2026, 12, 4, 8))
        self.assertEqual(today.keys(), tomorrow.keys())
        for key in today:
            self.assertEqual(today[key]['uuid'], tomorrow[key]['uuid'], key)
            self.assertEqual(tomorrow[key]['validFrom'] - today[key]['validFrom'], utc(2026, 12, 4) - utc(2026, 12, 3),
                             key)
            self.assertEqual(tomorrow[key]['validTo'] - today[key]['validTo'], utc(2026, 12, 4) - utc(2026, 12, 3), key)
        self.assertEqual(len({o['uuid'] for o in today.values()}), len(today))

    def test_uuids_use_offer_namespace_distinct_from_events(self):
        plan = se.build_plan(self.dataset, utc(2026, 12, 3, 8))
        offer = plan['offers'][0]
        self.assertEqual(offer['uuid'], se.event_uuid(self.dataset, offer['key'], 'offer'))
        self.assertFalse({o['uuid'] for o in plan['offers']} & {e['uuid'] for e in plan['events']})

    def test_validity_is_calendar_based_across_spring_dst(self):
        # Zmiana czasu 2027-03-28: północ lokalna zostaje północą, więc przesunięcie UTC się zmienia.
        pub = self.plan(utc(2027, 3, 20, 12))['offer-warsaw-pub']
        self.assertEqual(pub['validFrom'], utc(2027, 3, 19, 23))
        self.assertEqual(pub['validTo'], utc(2027, 5, 3, 22))
        self.assertEqual(pub['validTo'].astimezone(WARSAW).isoformat(), '2027-05-04T00:00:00+02:00')

    def test_validity_is_calendar_based_across_autumn_dst(self):
        pub = self.plan(utc(2026, 10, 20, 12))['offer-warsaw-pub']
        self.assertEqual(pub['validFrom'], utc(2026, 10, 19, 22))
        self.assertEqual(pub['validTo'].astimezone(WARSAW).isoformat(), '2026-12-04T00:00:00+01:00')

    def test_states(self):
        plan = self.plan(utc(2026, 12, 3, 8))
        states = {key: offer['state'] for key, offer in plan.items()}
        self.assertEqual(states['offer-warsaw-bookshop-expired'], 'expired')
        self.assertEqual(states['offer-warsaw-cafe-inactive'], 'inactive')
        self.assertEqual(sum(s == 'active' for s in states.values()), 11)
        for now in (utc(2027, 3, 20, 12), utc(2027, 10, 30, 22, 59)):
            self.assertEqual(sum(o['state'] == 'active' for o in self.plan(now).values()), 11)


class OfferSqlTest(OffersTestCase):
    def setUp(self):
        super().setUp()
        self.plan = se.build_plan(self.dataset, utc(2026, 12, 3, 8))
        self.sql = se.build_sql(self.dataset, self.plan)

    def test_upsert_per_offer_in_same_transaction_with_dataset_id(self):
        self.assertEqual(self.sql.count('INSERT INTO sponsored_offer ('), 13)
        self.assertEqual(self.sql.count('ON CONFLICT (id) DO UPDATE SET'), 13)
        self.assertEqual(self.sql.count("'synthetic-events-v1', 'offer-"), 13)
        self.assertIn('ST_SetSRID(ST_MakePoint(21.02, 52.238), 4326)::geography', self.sql)
        self.assertIn("'/images/seed/offer-pub.jpg'", self.sql)
        self.assertIn("'2026-12-02T23:00:00Z'::timestamptz", self.sql)
        self.assertNotRegex(self.sql, r'DELETE FROM sponsored_offer')
        self.assertEqual(self.sql.count('BEGIN;') + self.sql.count('COMMIT;'), 0)

    def test_offers_outside_plan_are_deactivated_not_deleted(self):
        self.assertRegex(self.sql, r"UPDATE sponsored_offer SET active = FALSE, updated_at = now\(\) "
                                   r"WHERE dataset_id LIKE 'synthetic-events-v%' AND id NOT IN \(")

    def test_dataset_without_offers_deactivates_all_seeded_offers(self):
        lines = so.offers_sql(self.dataset, dict(self.plan, offers=[]))
        self.assertEqual(lines, ["UPDATE sponsored_offer SET active = FALSE, updated_at = now() "
                                 "WHERE dataset_id LIKE 'synthetic-events-v%' AND active;"])

    def test_foreign_or_ownerless_offer_blocks_seed_before_first_write(self):
        conflict = "dataset_id IS NULL OR dataset_id NOT LIKE 'synthetic-events-v%'"
        self.assertIn(conflict, self.sql)
        self.assertLess(self.sql.index(conflict), self.sql.index('INSERT INTO users'))
        self.assertLess(self.sql.index(conflict), self.sql.index('INSERT INTO sponsored_offer'))

    def test_verification_returns_offer_counts(self):
        for key in ("'offers'", "'offerRows'", "'offerDistinct'", "'offersActive'"):
            self.assertIn(key, self.sql)
        # Duplikat oznacza dwa wiersze z tym samym kluczem seeda; id jest kluczem głównym.
        self.assertIn("count(DISTINCT seed_key)", self.sql)
        self.assertTrue(self.sql.rstrip().endswith("source = 'synthetic-seed-v1';"))

    def test_sql_differs_only_by_dates_between_runs(self):
        later = se.build_plan(self.dataset, utc(2026, 12, 20, 8))
        normalize = lambda s: re.sub(r"'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}Z)?'", "'DATE'", s)
        self.assertEqual(normalize(self.sql), normalize(se.build_sql(self.dataset, later)))

    def test_text_is_escaped(self):
        broken = self.mutated(lambda d: d['offers'][0].update(brand="Kufel's i Kompas"))
        sql = se.build_sql(broken, se.build_plan(broken, utc(2026, 12, 3, 8)))
        self.assertIn("'Kufel''s i Kompas'", sql)

    def test_dataset_without_offers_only_deactivates_seeded_offers(self):
        plain = copy.deepcopy(self.dataset)
        del plain['offers']
        plan = se.build_plan(plain, utc(2026, 12, 3, 8))
        sql = se.build_sql(plain, plan)
        self.assertNotIn('INSERT INTO sponsored_offer', sql)
        self.assertIn("UPDATE sponsored_offer SET active = FALSE, updated_at = now() "
                      "WHERE dataset_id LIKE 'synthetic-events-v%' AND active;", sql)
        self.assertEqual(plan['offers'], [])
        self.assertEqual(se.catalog(plain, plan)['offers'], {})
        self.assertTrue(so.counts_ok({}, plan))

    def test_offers_do_not_reach_search_index(self):
        request = se.index_request(self.dataset, self.plan)
        raw = json.dumps(request, ensure_ascii=False)
        self.assertEqual(len(request['events']), 549)
        self.assertNotIn('offers', request)
        self.assertFalse([o['uuid'] for o in self.plan['offers'] if o['uuid'] in raw])
        self.assertFalse([o['source']['brand'] for o in self.plan['offers'] if o['source']['brand'] in raw])

    def test_dataset_hash_covers_offers(self):
        changed = self.mutated(lambda d: d['offers'][0].update(title='Inny tytuł oferty'))
        self.assertNotEqual(se.dataset_sha256(self.dataset), se.dataset_sha256(changed))

    def test_counts_must_match_plan(self):
        good = {'offers': 13, 'offerRows': 13, 'offerDistinct': 13, 'offersActive': 12}
        self.assertTrue(so.counts_ok(good, self.plan))
        for bad in ({'offers': 12}, {'offerDistinct': 12}, {'offersActive': 11}):
            self.assertFalse(so.counts_ok(dict(good, **bad), self.plan), bad)
        self.assertFalse(so.counts_ok({}, self.plan))


class OfferCatalogAndSeedTest(OffersTestCase):
    def test_catalog_has_offers_with_states_urls_and_utc_dates(self):
        plan = se.build_plan(self.dataset, utc(2026, 12, 3, 8))
        catalog = se.catalog(self.dataset, plan)
        offers = catalog['offers']
        self.assertEqual(len(offers), 13)
        pub = offers['offer-warsaw-pub']
        self.assertEqual(pub['id'], plan['offers'][0]['uuid'])
        self.assertEqual((pub['category'], pub['alcohol'], pub['city']), ('pub', True, 'warsaw'))
        self.assertEqual((pub['latitude'], pub['longitude']), ('52.2380', '21.0200'))
        self.assertEqual((pub['image'], pub['imageUrl']), ('offer-pub', '/images/seed/offer-pub.jpg'))
        self.assertEqual((pub['validFrom'], pub['validTo']), ('2026-12-02T23:00:00Z', '2027-01-16T23:00:00Z'))
        self.assertEqual(set(pub), {'id', 'brand', 'title', 'detail', 'timeLabel', 'category', 'alcohol', 'city',
                                    'latitude', 'longitude', 'image', 'imageUrl', 'color', 'validFrom', 'validTo',
                                    'state'})
        self.assertEqual({o['state'] for o in offers.values()}, {'active', 'expired', 'inactive'})
        self.assertEqual(offers['offer-warsaw-hotel']['timeLabel'], None)
        self.assertEqual(offers['offer-warsaw-bookshop-expired']['state'], 'expired')
        self.assertEqual(offers['offer-warsaw-cafe-inactive']['state'], 'inactive')
        # Oferty nie skracają ważności katalogu wydarzeń.
        self.assertEqual(catalog['validUntil'], se.utc_iso(plan['validUntil']))
        self.assertEqual(json.loads(json.dumps(catalog))['offers'], offers)

    def test_dry_run_reports_offers_without_touching_stack(self):
        args = Namespace(project='event-map-test', dataset=str(se.DATASET_PATH), dry_run=True)
        result, catalog = seed.seed(args, now=utc(2026, 12, 3, 8))
        self.assertEqual((result['status'], result['events'], result['offers']), ('PLANNED', 549, 13))
        self.assertEqual(len(catalog['offers']), 13)

    def test_schema_guard_detects_missing_offer_table_and_column(self):
        rows = [{'table_name': t, 'column_name': c, 'is_nullable': 'NO', 'column_default': None, 'is_identity': 'NO'}
                for t, columns in seed.REQUIRED_COLUMNS.items() for c in columns]
        self.assertEqual(seed.schema_problems(rows), [])
        without_table = [r for r in rows if r['table_name'] != 'sponsored_offer']
        problems = seed.schema_problems(without_table)
        self.assertIn('sponsored_offer.brand missing', problems)
        self.assertEqual(len(problems), len(seed.REQUIRED_COLUMNS['sponsored_offer']))
        with self.assertRaisesRegex(seed.SeedError, 'SCHEMA_MISMATCH: sponsored_offer'):
            seed.check_schema_rows(without_table)
        without_column = [r for r in rows if not (r['table_name'] == 'sponsored_offer' and r['column_name'] == 'valid_to')]
        self.assertEqual(seed.schema_problems(without_column), ['sponsored_offer.valid_to missing'])
        extra = rows + [{'table_name': 'sponsored_offer', 'column_name': 'sponsor_id', 'is_nullable': 'NO',
                         'column_default': None, 'is_identity': 'NO'}]
        self.assertEqual(seed.schema_problems(extra), ['sponsored_offer.sponsor_id not set by seed'])

    def test_seed_sql_writes_only_declared_offer_columns(self):
        sql = se.build_sql(self.dataset, se.build_plan(self.dataset, utc(2026, 12, 3, 8)))
        written = set()
        for match in re.finditer(r'INSERT INTO sponsored_offer \(([^)]*)\)', sql):
            written |= {c.strip() for c in match.group(1).split(',')}
        self.assertEqual(written, seed.REQUIRED_COLUMNS['sponsored_offer'])


class OfferImageBoundaryTest(OffersTestCase):
    def test_every_used_image_has_attribution_and_unused_files_are_not_shipped(self):
        used = {e['image'] for e in self.dataset['events']} | {o['image'] for o in self.dataset['offers']}
        files = se.image_files()
        self.assertEqual(used, set(files))
        attribution = (se.IMAGES_DIR / 'ATTRIBUTION.md').read_text(encoding='utf-8')
        for name in used:
            self.assertIn(f'| {name}.jpg |', attribution)
        for offer in {o['image'] for o in self.dataset['offers']}:
            row = next(line for line in attribution.splitlines() if line.startswith(f'| {offer}.jpg |'))
            # Zdjęcie z Commons: wiersz ma licencję i stronę źródłową pliku.
            self.assertIn('https://commons.wikimedia.org/wiki/File:', row)
            self.assertRegex(row, r'\| (CC0|CC BY(-SA)? [0-9.]+|Public domain) \|')

    def test_offer_images_are_small_jpeg(self):
        for offer in self.dataset['offers']:
            path = se.image_files()[offer['image']]
            self.assertEqual(path.read_bytes()[:3], b'\xff\xd8\xff')
            self.assertLessEqual(path.stat().st_size, se.MAX_IMAGE_BYTES)

    def test_offer_image_without_attribution_is_rejected(self):
        import tempfile
        import shutil
        with tempfile.TemporaryDirectory() as tmp:
            for name, path in se.image_files().items():
                shutil.copy(path, Path(tmp) / f'{name}.jpg')
            text = (se.IMAGES_DIR / 'ATTRIBUTION.md').read_text(encoding='utf-8')
            (Path(tmp) / 'ATTRIBUTION.md').write_text(
                '\n'.join(l for l in text.splitlines() if not l.startswith('| offer-pub.jpg |')), encoding='utf-8')
            with self.assertRaisesRegex(se.DatasetError, 'IMAGE_ATTRIBUTION_MISSING'):
                se._validate_images(self.dataset, tmp)


if __name__ == '__main__':
    unittest.main()
