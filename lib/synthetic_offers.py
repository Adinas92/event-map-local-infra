"""Fikcyjne oferty reklamowe syntetycznego zestawu: walidacja, daty ważności, SQL i katalog.

Oferty leżą w `fixtures/synthetic-offers.json` obok zestawu wydarzeń i są ładowane razem
z nim (ten sam `datasetId`, ta sama transakcja). Moduł zawiera funkcje czyste; wykonanie
na lokalnym stacku jest w `synthetic_seed.py`. Oferty nie trafiają do indeksu Qdrant.
Moduł importuje `synthetic_events`, a ten z kolei ładuje go dopiero przy użyciu (cykl importów).
"""
import json
import re
from datetime import time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import synthetic_events as se

OFFERS_FILE = 'synthetic-offers.json'
# Słownik kategorii zgodny z tabelą `sponsored_offer_category` (migracja backendu).
OFFER_CATEGORIES = {'food', 'cafe', 'pub', 'hotel', 'sport_shop', 'bookshop'}
OFFER_KEYS = {'key', 'brand', 'title', 'detail', 'timeLabel', 'image', 'color', 'city', 'latitude', 'longitude',
              'category', 'alcohol', 'validity', 'active'}
KEBAB = r'[a-z0-9]+(-[a-z0-9]+)*'
COLOR = r'#[0-9A-Fa-f]{6}'
# Aktywna oferta zaczyna się w dniu seeda i trwa co najmniej tyle dni.
MIN_ACTIVE_DAYS = 30
MAX_VALIDITY_DAYS = 365
# Punkt oferty leży w pobliżu centrum swojego miasta (stopnie geograficzne).
MAX_CITY_DISTANCE_DEG = 0.5
WARSAW_CATEGORIES = {'pub', 'cafe', 'hotel', 'food', 'sport_shop'}
CITY_ACTIVE_RANGE = (2, 3)
MAP_AREAS = ('pragaCluster', 'centerDense', 'emptyArea')
# Oferty ze wszystkich wersji zestawu należą do rodziny `synthetic-events-v%`.
DATASET_FAMILY = se.DATASET_FAMILY_PREFIX + '%'


def offers_path(path=se.DATASET_PATH):
    return Path(path).with_name(OFFERS_FILE)


def load_offers(path=se.DATASET_PATH):
    """Lista ofert z pliku obok zestawu albo None, gdy pliku nie ma."""
    file = offers_path(path)
    if not file.exists():
        return None
    document = json.loads(file.read_text(encoding='utf-8'))
    se.require(isinstance(document, dict) and set(document) == {'schemaVersion', 'offers'}
               and document['schemaVersion'] == 1 and isinstance(document['offers'], list), 'OFFER_SHAPE')
    return document['offers']


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _validate_offer(offer, dataset):
    require = se.require
    require(isinstance(offer, dict) and set(offer) == OFFER_KEYS, 'OFFER_SHAPE')
    require(isinstance(offer['key'], str) and re.fullmatch(KEBAB, offer['key']), 'OFFER_KEY')
    # Długość surowej wartości odpowiada kolumnie varchar; strip() odrzuca tekst z samych spacji,
    # którego niezmiennik domeny w next-to-you i tak by nie przyjął.
    require(isinstance(offer['brand'], str) and offer['brand'].strip() and len(offer['brand']) <= 80, 'OFFER_BRAND')
    require(all(isinstance(offer[f], str) and len(offer[f].strip()) >= 3 and len(offer[f]) <= limit
                for f, limit in (('title', 120), ('detail', 240))), 'OFFER_TEXT')
    label = offer['timeLabel']
    require(label is None or (isinstance(label, str) and label.strip() and len(label) <= 40), 'OFFER_TIME_LABEL')
    require(isinstance(offer['image'], str) and re.fullmatch(KEBAB, offer['image']), 'OFFER_IMAGE')
    require(isinstance(offer['color'], str) and re.fullmatch(COLOR, offer['color']), 'OFFER_COLOR')
    require(offer['city'] in dataset['cities'], 'OFFER_CITY')
    require(_is_number(offer['latitude']) and _is_number(offer['longitude'])
            and -90 <= offer['latitude'] <= 90 and -180 <= offer['longitude'] <= 180, 'OFFER_POINT')
    centre = dataset['cities'][offer['city']]
    require(abs(offer['latitude'] - centre['latitude']) <= MAX_CITY_DISTANCE_DEG
            and abs(offer['longitude'] - centre['longitude']) <= MAX_CITY_DISTANCE_DEG, 'OFFER_POINT')
    require(offer['category'] in OFFER_CATEGORIES, 'OFFER_CATEGORY')
    require(isinstance(offer['alcohol'], bool) and offer['alcohol'] == (offer['category'] == 'pub'), 'OFFER_ALCOHOL')
    validity = offer['validity']
    require(isinstance(validity, dict) and set(validity) == {'fromDayOffset', 'days'}
            and type(validity['fromDayOffset']) is int and type(validity['days']) is int
            and -MAX_VALIDITY_DAYS <= validity['fromDayOffset'] <= 0
            and 1 <= validity['days'] <= MAX_VALIDITY_DAYS, 'OFFER_VALIDITY')
    require(isinstance(offer['active'], bool), 'OFFER_ACTIVE')


def is_expired(offer):
    """Aktywna w danych, ale z oknem ważności zakończonym przed dniem seeda."""
    validity = offer['validity']
    return offer['active'] and validity['fromDayOffset'] + validity['days'] <= 0


def is_live(offer):
    """Oferta widoczna w produkcie: aktywna, od dnia seeda, co najmniej 30 dni."""
    validity = offer['validity']
    return offer['active'] and validity['fromDayOffset'] == 0 and validity['days'] >= MIN_ACTIVE_DAYS


def validate_offers(dataset):
    """Kontrakt ofert: kształt każdej oferty, unikalność i pokrycie opisane w dokumentacji zestawu."""
    require = se.require
    offers = dataset['offers']
    require(isinstance(offers, list) and offers, 'OFFER_SHAPE')
    for offer in offers:
        _validate_offer(offer, dataset)
    keys = [o['key'] for o in offers]
    require(len(set(keys)) == len(keys), 'OFFER_KEY_DUPLICATE')
    points = [(o['latitude'], o['longitude']) for o in offers]
    event_points = {(e['latitude'], e['longitude']) for e in dataset['events']}
    require(len(set(points)) == len(points) and not set(points) & event_points, 'OFFER_POINT_NOT_DISJOINT')
    colors = [o['color'].upper() for o in offers]
    require(len(set(colors)) == len(colors), 'COVERAGE_OFFERS_COLOR')
    _validate_offer_coverage(dataset)


def _validate_offer_coverage(dataset):
    require = se.require
    offers, areas = dataset['offers'], dataset['areas']
    require(not any(se.in_area(o, areas[name]) for o in offers for name in MAP_AREAS), 'COVERAGE_OFFERS_AREA')
    require(all(is_live(o) or is_expired(o) or not o['active'] for o in offers), 'COVERAGE_OFFERS_WINDOW')
    expired = [o for o in offers if is_expired(o)]
    require(len(expired) == 1 and expired[0]['city'] == 'warsaw', 'COVERAGE_OFFERS_EXPIRED')
    inactive = [o for o in offers if not o['active']]
    require(len(inactive) == 1 and inactive[0]['city'] == 'warsaw'
            and inactive[0]['validity']['fromDayOffset'] == 0 and inactive[0]['validity']['days'] >= MIN_ACTIVE_DAYS,
            'COVERAGE_OFFERS_INACTIVE')
    live = [o for o in offers if is_live(o)]
    require(WARSAW_CATEGORIES <= {o['category'] for o in live if o['city'] == 'warsaw'}, 'COVERAGE_OFFERS_WARSAW')
    empty_city = dataset['emptyCity']['slug']
    require(not any(o['city'] == empty_city for o in offers), 'COVERAGE_OFFERS_EMPTY_CITY')
    for slug in dataset['cities']:
        if slug not in ('warsaw', empty_city):
            count = sum(o['city'] == slug for o in live)
            require(CITY_ACTIVE_RANGE[0] <= count <= CITY_ACTIVE_RANGE[1], 'COVERAGE_OFFERS_CITY')


def plan_offers(dataset, now):
    """Okna ważności względem dnia seeda w strefie produktu.

    `valid_from` to północ lokalna dnia seeda przesunięta o `fromDayOffset`, `valid_to` to
    północ lokalna `days` dni kalendarzowych później; DST nie skraca ani nie wydłuża dni.
    """
    tz = ZoneInfo(dataset['timezone'])
    today = se.run_day(now, tz)
    plan = []
    for offer in dataset.get('offers', []):
        first_day = today + timedelta(days=offer['validity']['fromDayOffset'])
        valid_from = se.resolve_local(first_day, time(0, 0), tz).astimezone(timezone.utc)
        valid_to = se.resolve_local(first_day + timedelta(days=offer['validity']['days']), time(0, 0), tz)
        valid_to = valid_to.astimezone(timezone.utc)
        if not offer['active']:
            state = 'inactive'
        elif valid_from <= now < valid_to:
            state = 'active'
        else:
            state = 'expired'
        plan.append({'key': offer['key'], 'uuid': se.event_uuid(dataset, offer['key'], 'offer'),
                     'validFrom': valid_from, 'validTo': valid_to, 'state': state, 'source': offer})
    return plan


def ownership_check_sql(plan):
    """Fragment bloku DO: cudzy albo bezwłaściciela rekord o UUID oferty blokuje cały seed."""
    if not plan['offers']:
        return []
    ids = se._uuid_list(o['uuid'] for o in plan['offers'])
    return ["DO $$ BEGIN",
            f"  IF EXISTS (SELECT 1 FROM sponsored_offer WHERE id IN ({ids}) AND (dataset_id IS NULL "
            f"OR dataset_id NOT LIKE {se.sql_literal(DATASET_FAMILY)})) "
            "THEN RAISE EXCEPTION 'SYNTHETIC_OWNERSHIP_CONFLICT'; END IF;",
            "END $$;"]


def _timestamp(value):
    return f"{se.sql_literal(se.utc_iso(value))}::timestamptz"


def _offer_upsert(offer, dataset):
    q, item = se.sql_literal, offer['source']
    geog = f"ST_SetSRID(ST_MakePoint({q(float(item['longitude']))}, {q(float(item['latitude']))}), 4326)::geography"
    values = {
        'id': f"{q(offer['uuid'])}::uuid", 'dataset_id': q(dataset['datasetId']), 'seed_key': q(item['key']),
        'brand': q(item['brand']), 'title': q(item['title']), 'detail': q(item['detail']),
        'time_label': q(item['timeLabel']), 'image_url': q(se.image_url(item)), 'brand_color': q(item['color']),
        'location': geog, 'city_slug': q(item['city']), 'category': q(item['category']),
        'contains_alcohol': q(item['alcohol']), 'valid_from': _timestamp(offer['validFrom']),
        'valid_to': _timestamp(offer['validTo']), 'active': q(item['active']),
    }
    updates = ', '.join(f'{column} = EXCLUDED.{column}' for column in values if column != 'id')
    return (f"INSERT INTO sponsored_offer ({', '.join(values)}, created_at, updated_at) "
            f"VALUES ({', '.join(values.values())}, now(), now()) "
            f"ON CONFLICT (id) DO UPDATE SET {updates}, updated_at = now();")


def offers_sql(dataset, plan):
    """Upsert ofert bieżącego zestawu i dezaktywacja ofert z rodziny zestawów spoza planu."""
    if not plan['offers']:
        # Zestaw bez pliku ofert wycofuje wszystkie wcześniej zaseedowane oferty rodziny.
        return [f"UPDATE sponsored_offer SET active = FALSE, updated_at = now() WHERE dataset_id LIKE "
                f"{se.sql_literal(DATASET_FAMILY)} AND active;"]
    ids = se._uuid_list(o['uuid'] for o in plan['offers'])
    lines = [_offer_upsert(o, dataset) for o in plan['offers']]
    lines.append(f"UPDATE sponsored_offer SET active = FALSE, updated_at = now() WHERE dataset_id LIKE "
                 f"{se.sql_literal(DATASET_FAMILY)} AND id NOT IN ({ids}) AND active;")
    return lines


def verification_sql(dataset, plan):
    """Pary klucz-wartość dołączane do JSON-a weryfikacji (puste, gdy zestaw nie ma ofert)."""
    if not plan['offers']:
        return ''
    ids = se._uuid_list(o['uuid'] for o in plan['offers'])
    current = f"FROM sponsored_offer WHERE dataset_id = {se.sql_literal(dataset['datasetId'])}"
    return (f", 'offers', (SELECT count(*) {current} AND id IN ({ids})), "
            f"'offerRows', (SELECT count(*) {current}), "
            f"'offerDistinct', (SELECT count(DISTINCT seed_key) {current}), "
            f"'offersActive', (SELECT count(*) {current} AND id IN ({ids}) AND active)")


def counts_ok(counts, plan):
    """Zgodność wyniku SQL z planem: liczba ofert, brak duplikatów klucza seeda, liczba aktywnych."""
    offers = plan['offers']
    if not offers:
        return True
    return (counts.get('offers') == len(offers) and counts.get('offerDistinct') == counts.get('offerRows')
            and counts.get('offersActive') == sum(o['source']['active'] for o in offers))


def catalog_offers(plan):
    """Sekcja `offers` katalogu dla e2e: klucz → UUID, treść, współrzędne, daty UTC i stan."""
    result = {}
    for offer in plan['offers']:
        item = offer['source']
        result[offer['key']] = {
            'id': offer['uuid'], 'brand': item['brand'], 'title': item['title'], 'detail': item['detail'],
            'timeLabel': item['timeLabel'], 'category': item['category'], 'alcohol': item['alcohol'],
            'city': item['city'], 'latitude': f"{item['latitude']:.4f}", 'longitude': f"{item['longitude']:.4f}",
            'image': item['image'], 'imageUrl': se.image_url(item), 'color': item['color'],
            'validFrom': se.utc_iso(offer['validFrom']), 'validTo': se.utc_iso(offer['validTo']),
            'state': offer['state'],
        }
    return result
