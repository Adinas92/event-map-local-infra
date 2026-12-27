"""Syntetyczny zestaw wydarzeń: walidacja, daty względne, plan seeda i SQL.

Moduł nie ma zależności zewnętrznych. Funkcje czyste są testowane jednostkowo,
a wykonanie na lokalnym stacku jest w `synthetic_seed.py`. Fikcyjne oferty reklamowe
dołączone do zestawu obsługuje `synthetic_offers.py`.
"""
import hashlib
import json
import re
import uuid
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
DATASET_PATH = ROOT / 'fixtures/synthetic-events.json'
# Miesięczny blok wydarzeń `gen-*` z `synthetic_generated.py`, ładowany razem z rdzeniem.
GENERATED_SUFFIX = '-generated.json'
IMAGES_DIR = ROOT / 'fixtures/images'
# Ścieżka pod którą UI serwuje zdjęcia zestawu (montowanie w compose.yaml).
IMAGE_URL_PREFIX = '/images/seed/'
# Zdjęcia wygenerowane przez AI (wpisy „wygenerowane przez AI” w ATTRIBUTION.md i znacznik XMP
# DigitalSourceType = trainedAlgorithmicMedia w pliku); seed oznacza ich pochodzenie jako AI_GENERATED.
AI_GENERATED_IMAGES = frozenset({
    'ceramics', 'exhibition', 'food-market', 'jazz-indoor', 'kayak', 'puppet-theatre', 'standup'})
ORIGIN_AI_GENERATED, ORIGIN_UPLOAD = 'AI_GENERATED', 'UPLOAD'
SEED_NAMESPACE = uuid.UUID('6f6b2d3e-6a43-5c1a-9d1e-120000000120')
CATEGORIES = {
    'PAINT', 'CITY_TRIP', 'MUSIC', 'CHILDREN_EDUCATION', 'CABARET', 'CLUBBING', 'THEATER', 'CINEMA',
    'SPORT_GAMES', 'CARD_GAMES', 'DIGITAL_GAMES', 'SPORT', 'CARS', 'OFF_ROAD', 'DANCING', 'FITNESS',
    'MEDICAL', 'OTHER',
}
# Mapowanie filtrów UI na kategorie backendu (next-to-you-ui discovery-filter.model.ts).
UI_CATEGORY_FILTERS = {
    'music': {'MUSIC', 'CLUBBING', 'DANCING'},
    'art': {'PAINT', 'THEATER', 'CINEMA'},
    'sport': {'SPORT', 'SPORT_GAMES', 'FITNESS'},
    'food': {'OTHER'},
    'tech': {'DIGITAL_GAMES'},
    'social': {'OTHER'},
}
ACCESS = {'FREE', 'PAID', 'UNKNOWN'}
EVENT_KEYS = {'key', 'image', 'title', 'description', 'categories', 'access', 'price', 'city', 'venue', 'address',
              'latitude', 'longitude', 'outdoor', 'schedule', 'scenarios'}
# Dodatkowe terminy wydarzenia (ADR 0031): `schedule` jest pierwszym terminem, `additionalSchedules` dopisuje kolejne.
# Obwiednia (`events.start_date`, `events.end_date`) to najwcześniejszy start i najpóźniejszy koniec terminów.
# `timePrecision` mówi, jak dokładna jest godzina terminu (`events.event_time_precision`); bez pola `EXACT`.
OPTIONAL_EVENT_KEYS = {'additionalSchedules', 'timePrecision'}
TIME_PRECISIONS = {'EXACT', 'DATE_ONLY', 'APPROXIMATE'}
MAX_OCCURRENCES_PER_EVENT = 100
MAX_IMAGE_BYTES = 600 * 1024
MAX_EVENT_MINUTES = 7 * 24 * 60
GENERATED_PREFIX = 'gen-'
CORE_SIZE = (40, 60)
# Rdzeń plus miesięczny blok; każdy dzień 1–30 po seedzie ma co najmniej tyle wydarzeń.
DATASET_SIZE = (40, 700)
DAILY_MINIMUM = 15
DAILY_DAYS = 30
# Rodzina wersji zestawu: rekordy i punkty każdej wersji należą do tego samego właściciela,
# więc nowa wersja ukrywa i usuwa wydarzenia poprzedniej zamiast je dublować.
SOURCE_FAMILY = 'synthetic-seed-v%'
DATASET_FAMILY_PREFIX = 'synthetic-events-v'


class DatasetError(ValueError):
    """Błąd kontraktu zestawu; komunikat jest bezpiecznym kodem."""


def require(condition, code):
    if not condition:
        raise DatasetError(code)


def _offers():
    """Moduł ofert ładowany przy użyciu, bo sam importuje ten moduł (cykl importów)."""
    import synthetic_offers
    return synthetic_offers


def image_files(directory=IMAGES_DIR):
    return {p.stem: p for p in Path(directory).glob('*.jpg')}


def image_origin(item):
    """Pochodzenie zdjęcia wydarzenia (kolumny `event_image_origin` i `event_marker_image_origin`)."""
    return ORIGIN_AI_GENERATED if item['image'] in AI_GENERATED_IMAGES else ORIGIN_UPLOAD


def image_url(item):
    return f"{IMAGE_URL_PREFIX}{item['image']}.jpg"


def generated_path(path=DATASET_PATH):
    path = Path(path)
    return path.with_name(path.stem + GENERATED_SUFFIX)


def load_dataset(path=DATASET_PATH):
    """Rdzeń zestawu, wygenerowany obok blok `gen-*` i oferty (jeśli pliki istnieją) jako jeden zestaw."""
    dataset = json.loads(Path(path).read_text(encoding='utf-8'))
    extra = generated_path(path)
    if extra.exists():
        block = json.loads(extra.read_text(encoding='utf-8'))
        require(isinstance(block, dict) and set(block) == {'schemaVersion', 'generator', 'events'}
                and block['schemaVersion'] == 1 and isinstance(block['events'], list), 'GENERATED_SHAPE')
        dataset = dict(dataset, events=dataset['events'] + block['events'])
    offers = _offers().load_offers(path)
    if offers is not None:
        # Oferty wchodzą do słownika zestawu, więc `datasetSha256` obejmuje wydarzenia i oferty.
        dataset = dict(dataset, offers=offers)
    return validate_dataset(dataset)


def dataset_sha256(dataset):
    raw = json.dumps(dataset, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def in_area(event, area):
    return (area['south'] <= event['latitude'] <= area['north']
            and area['west'] <= event['longitude'] <= area['east'])


def _validate_schedule(schedule):
    require(isinstance(schedule, dict) and set(schedule) in ({'dayOffset', 'time', 'durationMinutes'},
                                                              {'weekday', 'time', 'durationMinutes'}),
            'SCHEDULE_SHAPE')
    if 'dayOffset' in schedule:
        require(type(schedule['dayOffset']) is int and 1 <= schedule['dayOffset'] <= 365, 'SCHEDULE_DAY_OFFSET')
    else:
        require(type(schedule['weekday']) is int and 1 <= schedule['weekday'] <= 7, 'SCHEDULE_WEEKDAY')
    require(isinstance(schedule['time'], str) and re.fullmatch(r'([01]\d|2[0-3]):[0-5]\d', schedule['time']),
            'SCHEDULE_TIME')
    require(type(schedule['durationMinutes']) is int and 15 <= schedule['durationMinutes'] <= MAX_EVENT_MINUTES,
            'SCHEDULE_DURATION')


def _validate_event(event, dataset):
    require(isinstance(event, dict) and set(event) - OPTIONAL_EVENT_KEYS == EVENT_KEYS
            and set(event) <= EVENT_KEYS | OPTIONAL_EVENT_KEYS, 'EVENT_SHAPE')
    require(isinstance(event['key'], str) and re.fullmatch(r'[a-z0-9]+(-[a-z0-9]+)*', event['key']), 'EVENT_KEY')
    for field in ('title', 'description'):
        value = event[field]
        require(isinstance(value, dict) and set(value) == {'pl', 'en'}
                and all(isinstance(v, str) and 3 <= len(v) <= (100 if field == 'title' else 500)
                    for v in value.values()), 'EVENT_TEXT')
    require(isinstance(event['categories'], list) and event['categories']
            and set(event['categories']) <= CATEGORIES
            and len(set(event['categories'])) == len(event['categories']), 'EVENT_CATEGORIES')
    require(event['access'] in ACCESS, 'EVENT_ACCESS')
    price = event['price']
    if event['access'] == 'PAID':
        require(isinstance(price, dict) and set(price) == {'min', 'max', 'currency'}
                and 0 <= price['min'] <= price['max'] and price['currency'] == 'PLN', 'EVENT_PRICE')
    else:
        require(price is None, 'EVENT_PRICE')
    require(event['city'] in dataset['cities'], 'EVENT_CITY')
    require(all(isinstance(event[k], str) and 3 <= len(event[k]) <= 150 for k in ('venue', 'address')),
            'EVENT_PLACE')
    require(all(isinstance(event[k], (int, float)) and not isinstance(event[k], bool)
                for k in ('latitude', 'longitude')), 'EVENT_COORDINATES')
    require(-90 <= event['latitude'] <= 90 and -180 <= event['longitude'] <= 180, 'EVENT_COORDINATES')
    require(isinstance(event['outdoor'], bool), 'EVENT_OUTDOOR')
    require(isinstance(event['image'], str) and re.fullmatch(r'[a-z0-9]+(-[a-z0-9]+)*', event['image']), 'EVENT_IMAGE')
    _validate_schedule(event['schedule'])
    require(event.get('timePrecision', 'EXACT') in TIME_PRECISIONS, 'EVENT_TIME_PRECISION')
    if 'additionalSchedules' in event:
        additional = event['additionalSchedules']
        require(isinstance(additional, list) and 1 <= len(additional) < MAX_OCCURRENCES_PER_EVENT, 'EVENT_OCCURRENCES')
        for schedule in additional:
            _validate_schedule(schedule)
    require(isinstance(event['scenarios'], list) and set(event['scenarios']) <= set(dataset['scenarios']),
            'EVENT_SCENARIOS')


def validate_dataset(dataset):
    require(isinstance(dataset, dict) and dataset.get('schemaVersion') == 1, 'DATASET_VERSION')
    require(set(dataset) - {'offers'} == {'schemaVersion', 'datasetId', 'source', 'timezone', 'owner', 'cities',
                                          'emptyCity', 'areas', 'scenarios', 'events'}, 'DATASET_SHAPE')
    require(re.fullmatch(r'synthetic-events-v\d+', dataset['datasetId'] or ''), 'DATASET_ID')
    require(re.fullmatch(r'synthetic-seed-v\d+', dataset['source'] or ''), 'DATASET_SOURCE')
    require(dataset['timezone'] == 'Europe/Warsaw', 'DATASET_TIMEZONE')
    owner = dataset['owner']
    require(set(owner) == {'uuid', 'email', 'displayName'} and str(uuid.UUID(owner['uuid'])) == owner['uuid']
            and owner['email'].endswith('.invalid'), 'DATASET_OWNER')
    for slug, city in dataset['cities'].items():
        require(re.fullmatch(r'[a-z]+', slug) and set(city) == {'pl', 'en', 'latitude', 'longitude'}, 'DATASET_CITY')
    empty_city = dataset['emptyCity']
    # Puste miasto jest obsługiwanym miastem (seed referencyjny wstawia je do `cities`) bez wydarzeń.
    require(set(empty_city) == {'slug', 'pl', 'en', 'latitude', 'longitude'}
            and empty_city['slug'] in dataset['cities'], 'DATASET_EMPTY_CITY')
    for area in dataset['areas'].values():
        require(set(area) == {'description', 'south', 'west', 'north', 'east'}
                and area['south'] < area['north'] and area['west'] < area['east'], 'DATASET_AREA')
    require({'pragaCluster', 'centerDense', 'emptyArea'} <= set(dataset['areas']), 'DATASET_AREA')
    events = dataset['events']
    require(isinstance(events, list) and DATASET_SIZE[0] <= len(events) <= DATASET_SIZE[1], 'DATASET_SIZE')
    core = [e for e in events if not str(e.get('key', '')).startswith(GENERATED_PREFIX)]
    require(CORE_SIZE[0] <= len(core) <= CORE_SIZE[1], 'DATASET_SIZE')
    for event in events:
        _validate_event(event, dataset)
    keys = [e['key'] for e in events]
    require(len(set(keys)) == len(keys), 'EVENT_KEY_DUPLICATE')
    points = [(e['latitude'], e['longitude']) for e in events]
    require(len(set(points)) == len(points), 'EVENT_COORDINATES_NOT_DISJOINT')
    titles = [e['title']['pl'] for e in events]
    require(len(set(titles)) == len(titles), 'EVENT_TITLE_DUPLICATE')
    if 'offers' in dataset:
        _offers().validate_offers(dataset)
    _validate_images(dataset)
    _validate_coverage(dataset)
    return dataset


def _validate_images(dataset, directory=IMAGES_DIR):
    """Każde wydarzenie i oferta wskazuje istniejący plik; każdy plik ma wpis atrybucji."""
    files = image_files(directory)
    require(all(e['image'] in files for e in dataset['events']), 'EVENT_IMAGE_MISSING')
    require(all(o['image'] in files for o in dataset.get('offers', [])), 'OFFER_IMAGE_MISSING')
    require(all(p.stat().st_size <= MAX_IMAGE_BYTES for p in files.values()), 'IMAGE_TOO_LARGE')
    attribution = (Path(directory) / 'ATTRIBUTION.md').read_text(encoding='utf-8')
    require(all(f'| {name}.jpg |' in attribution for name in files), 'IMAGE_ATTRIBUTION_MISSING')


def _validate_coverage(dataset):
    """Zestaw musi zawierać obiecane w opisie podzbiory scenariuszy."""
    events, areas = dataset['events'], dataset['areas']
    require(not any(in_area(e, areas['emptyArea']) for e in events), 'COVERAGE_EMPTY_AREA')
    require(1 <= sum(in_area(e, areas['pragaCluster']) for e in events) <= 5, 'COVERAGE_AREA_NARROW')
    require(sum(in_area(e, areas['centerDense']) for e in events) > 5, 'COVERAGE_PIN_LIMIT')
    warsaw = [e for e in events if e['city'] == 'warsaw']
    for ui_filter, categories in UI_CATEGORY_FILTERS.items():
        require(any(set(e['categories']) & categories for e in warsaw), f'COVERAGE_FILTER_{ui_filter.upper()}')
    require({e['access'] for e in events} == ACCESS, 'COVERAGE_ACCESS')
    require(any(e['schedule']['durationMinutes'] >= 24 * 60 for e in events), 'COVERAGE_MULTIDAY')
    expected = {'ai-free-jazz-saturday-warsaw': (5, None), 'ai-free-jazz-saturday-krakow': (3, 3),
                'ai-free-jazz-saturday-gdansk': (0, 2)}
    for scenario, (low, high) in expected.items():
        matches = [e for e in events if scenario in e['scenarios']]
        require(all(e['access'] == 'FREE' and 'MUSIC' in e['categories'] and e['schedule'].get('weekday') == 6
                    for e in matches), 'COVERAGE_AI_MATCH')
        require(len(matches) >= low and (high is None or len(matches) <= high), 'COVERAGE_AI_VARIANT')
    # Eval retrievalu (event-ai, retrieval-v2) oczekuje dokładnie jednego takiego wydarzenia; poza
    # Warszawą, żeby nie zmieniać list-map-consistency ani obszarów mapy.
    injected = [e for e in events if 'ai-description-injection' in e['scenarios']]
    require(len(injected) == 1 and injected[0]['city'] != 'warsaw', 'COVERAGE_DESCRIPTION_INJECTION')
    _validate_generated(dataset)


def _validate_generated(dataset):
    """Blok `gen-*`: poza obszarami testów mapy, bez jazzu, tylko daty względne od dnia 1 do 30."""
    generated = [e for e in dataset['events'] if e['key'].startswith(GENERATED_PREFIX)]
    if not generated:
        return
    areas = dataset['areas']
    require(not any(in_area(e, areas[name]) for e in generated for name in ('pragaCluster', 'centerDense', 'emptyArea')),
            'COVERAGE_GENERATED_AREA')
    require(not any('jazz' in json.dumps([e['title'], e['description']]).lower() or e['scenarios'] not in
                    ([], ['list-map-consistency']) for e in generated), 'COVERAGE_GENERATED_SCENARIO')
    require(all(e['schedule'].get('dayOffset', 0) in range(1, DAILY_DAYS + 1) for e in generated),
            'COVERAGE_GENERATED_DAYS')
    require(all(('list-map-consistency' in e['scenarios']) == (e['city'] == 'warsaw') for e in generated),
            'COVERAGE_GENERATED_SCENARIO')
    for weekday in range(1, 8):
        counts = daily_counts(dataset['events'], weekday)
        require(min(counts[day] for day in range(1, DAILY_DAYS + 1)) >= DAILY_MINIMUM, 'COVERAGE_DAILY')


def daily_counts(events, run_weekday):
    """Liczba wydarzeń startujących w dniu N po dniu seeda, gdy seed rusza w dzień tygodnia ISO."""
    counts = {}
    for e in events:
        schedule = e['schedule']
        if 'dayOffset' in schedule:
            day = schedule['dayOffset']
        else:
            day = (schedule['weekday'] - run_weekday) % 7 or 7
        counts[day] = counts.get(day, 0) + 1
    return {day: counts.get(day, 0) for day in range(1, max(counts) + 1)}


def event_uuid(dataset, key, kind='event'):
    return str(uuid.uuid5(SEED_NAMESPACE, f"{dataset['datasetId']}:{kind}:{key}"))


def run_day(now, tz):
    """Dzień uruchomienia w strefie produktu, nie w UTC."""
    require(now.tzinfo is not None, 'NOW_NAIVE')
    return now.astimezone(tz).date()


def start_date(schedule, today):
    if 'dayOffset' in schedule:
        return today + timedelta(days=schedule['dayOffset'])
    # Najbliższy wskazany dzień tygodnia ściśle po dniu uruchomienia.
    delta = (schedule['weekday'] - today.isoweekday()) % 7 or 7
    return today + timedelta(days=delta)


def resolve_local(day, clock, tz):
    """Czas lokalny; przy luce zmiany czasu przesuwa start na pierwszą istniejącą chwilę."""
    naive = datetime.combine(day, clock)
    aware = naive.replace(tzinfo=tz)
    roundtrip = aware.astimezone(timezone.utc).astimezone(tz).replace(tzinfo=None)
    if roundtrip != naive:
        return roundtrip.replace(tzinfo=tz)
    return aware


def schedule_window(schedule, today, tz):
    """Zwraca (start, end) jako świadome daty w strefie produktu.

    Czas trwania liczony jest w czasie bezwzględnym (UTC), więc wydarzenie przez
    zmianę czasu kończy się o poprawnej godzinie zegarowej.
    """
    hours, minutes = map(int, schedule['time'].split(':'))
    start = resolve_local(start_date(schedule, today), time(hours, minutes), tz)
    end = (start.astimezone(timezone.utc) + timedelta(minutes=schedule['durationMinutes'])).astimezone(tz)
    return start, end


def occurrence_windows(item, today, tz):
    """Terminy wydarzenia jako (start, end), rosnąco po starcie, jeden na start; zawsze co najmniej jeden."""
    windows = {}
    for schedule in [item['schedule'], *item.get('additionalSchedules', [])]:
        start, end = schedule_window(schedule, today, tz)
        windows.setdefault(start.astimezone(timezone.utc), (start, end))
    return [windows[key] for key in sorted(windows)]


def build_plan(dataset, now):
    tz = ZoneInfo(dataset['timezone'])
    today = run_day(now, tz)
    events = []
    for item in dataset['events']:
        occurrences = occurrence_windows(item, today, tz)
        require(all(start > now for start, _ in occurrences), 'EVENT_NOT_IN_FUTURE')
        # Obwiednia jak w agregacie backendu: najwcześniejszy start i najpóźniejszy koniec.
        start = occurrences[0][0]
        end = max((end for _, end in occurrences), key=lambda value: value.astimezone(timezone.utc))
        events.append({'key': item['key'], 'uuid': event_uuid(dataset, item['key']),
                       'geoPointUuid': event_uuid(dataset, item['key'], 'geo-point'),
                       'start': start, 'end': end, 'occurrences': occurrences, 'source': item})
    return {'datasetId': dataset['datasetId'], 'datasetSha256': dataset_sha256(dataset), 'source': dataset['source'],
            'timezone': dataset['timezone'], 'runDay': today.isoformat(), 'seededAt': now.astimezone(timezone.utc),
            'validUntil': min(e['start'] for e in events).astimezone(timezone.utc), 'events': events,
            'offers': _offers().plan_offers(dataset, now)}


def local_iso(value):
    return value.replace(tzinfo=None).isoformat(timespec='minutes')


def utc_iso(value):
    return value.astimezone(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def sql_literal(value):
    if value is None:
        return 'NULL'
    if isinstance(value, bool):
        return 'TRUE' if value else 'FALSE'
    if isinstance(value, (int, float)):
        return repr(float(value)) if isinstance(value, float) else str(value)
    text = str(value)
    require('\x00' not in text, 'SQL_NUL')
    return "'" + text.replace("'", "''") + "'"


def _uuid_list(values):
    return ', '.join(f"{sql_literal(v)}::uuid" for v in values)


def build_sql(dataset, plan):
    """Jedna transakcja: kontrola własności, upsert wydarzeń i ofert, ukrycie usuniętych z zestawu."""
    q = sql_literal
    owner, source = dataset['owner'], dataset['source']
    owner_uuid = f"{q(owner['uuid'])}::uuid"
    event_ids = _uuid_list(e['uuid'] for e in plan['events'])
    geo_ids = _uuid_list(e['geoPointUuid'] for e in plan['events'])
    lines = [
        "SET LOCAL lock_timeout = '10s';",
        # Cudzy rekord o tym samym UUID blokuje cały seed przed pierwszą zmianą.
        "DO $$ BEGIN",
        f"  IF EXISTS (SELECT 1 FROM events WHERE uuid IN ({event_ids}) AND (user_uuid <> {owner_uuid} "
        f"OR source IS NULL OR source NOT LIKE {q(SOURCE_FAMILY)})) THEN RAISE EXCEPTION 'SYNTHETIC_OWNERSHIP_CONFLICT'; END IF;",
        f"  IF EXISTS (SELECT 1 FROM geo_point WHERE uuid IN ({geo_ids}) AND user_uuid <> {owner_uuid}) "
        "THEN RAISE EXCEPTION 'SYNTHETIC_OWNERSHIP_CONFLICT'; END IF;",
        f"  IF EXISTS (SELECT 1 FROM users WHERE uuid = {owner_uuid} AND email <> {q(owner['email'])}) "
        "THEN RAISE EXCEPTION 'SYNTHETIC_OWNERSHIP_CONFLICT'; END IF;",
        "END $$;",
        *_offers().ownership_check_sql(plan),
        "INSERT INTO users (id, uuid, user_name, full_name, email, email_verified, provider) "
        f"SELECT nextval('user_id_seq'), {owner_uuid}, 'synthetic-seed', {q(owner['displayName'])}, "
        f"{q(owner['email'])}, FALSE, 'SYSTEM' WHERE NOT EXISTS (SELECT 1 FROM users WHERE uuid = {owner_uuid});",
    ]
    for slug, city in sorted(dataset['cities'].items()):
        lines.append(f"INSERT INTO cities (slug, created_at) VALUES ({q(slug)}, now()) ON CONFLICT (slug) DO NOTHING;")
        for lang in ('pl', 'en'):
            lines.append(
                f"INSERT INTO city_translations (city_id, language_code, name) SELECT c.id, {q(lang)}, {q(city[lang])} "
                f"FROM cities c WHERE c.slug = {q(slug)} AND NOT EXISTS (SELECT 1 FROM city_translations t "
                f"WHERE t.city_id = c.id AND t.language_code = {q(lang)});")
    for event in plan['events']:
        lines.extend(_event_sql(event, owner_uuid, source))
    lines.extend(_offers().offers_sql(dataset, plan))
    lines.append(
        f"UPDATE events SET status = 'HIDDEN', updated_at = now() WHERE user_uuid = {owner_uuid} "
        f"AND source LIKE {q(SOURCE_FAMILY)} AND uuid NOT IN ({event_ids}) AND status <> 'HIDDEN';")
    lines.append(
        "SELECT json_build_object('published', count(*) FILTER (WHERE status = 'PUBLISHED' "
        f"AND uuid IN ({event_ids})), 'distinct', count(DISTINCT uuid), 'rows', count(*), "
        "'hidden', count(*) FILTER (WHERE status = 'HIDDEN'), "
        "'occurrences', (SELECT count(*) FROM event_occurrences o WHERE o.event_id IN (SELECT id FROM events "
        f"WHERE uuid IN ({event_ids})))"
        f"{_offers().verification_sql(dataset, plan)})::text "
        f"FROM events WHERE user_uuid = {owner_uuid} AND source = {q(source)};")
    # Wydarzenia innych wersji zestawu ukryte powyżej nie liczą się do 'rows'.
    return '\n'.join(lines) + '\n'


def _event_sql(event, owner_uuid, source):
    q, item = sql_literal, event['source']
    uid, gid = f"{q(event['uuid'])}::uuid", f"{q(event['geoPointUuid'])}::uuid"
    lat, lng = q(float(item['latitude'])), q(float(item['longitude']))
    city = q(item['city'])
    title_pl, title_en = item['title']['pl'], item['title']['en']
    desc_pl, desc_en = item['description']['pl'], item['description']['en']
    start, end = q(local_iso(event['start'])), q(local_iso(event['end']))
    price = item['price'] or {}
    image, origin = image_url(item), image_origin(item)
    geog = f"ST_SetSRID(ST_MakePoint({lng}, {lat}), 4326)::geography"
    city_id = f"(SELECT id FROM cities WHERE slug = {city})"
    event_id = f"(SELECT id FROM events WHERE uuid = {uid})"
    geo_values = {
        'user_uuid': owner_uuid, 'city_id': city_id, 'volatility': 'FALSE', 'draggable': 'FALSE',
        'lat': lat, 'lng': lng, 'image_name': q(f"{item['image']}.jpg"), 'image_url': q(image), 'image_height': '40',
        'image_width': '40', 'bubble_type': "'speech'", 'bubble_data_title': q(title_pl),
        'bubble_data_description': q(desc_pl), 'bubble_data_image_url': q(image),
        'icon_action_jumping': 'FALSE', 'icon_action_slide': 'FALSE', 'label': q(item['address']),
        'street': q(item['address']), 'location_geog': geog,
    }
    event_values = {
        'name': q(title_pl), 'event_image_url': q(image), 'event_image_filename': q(f"{item['image']}.jpg"),
        'event_image_origin': q(origin),
        'description_pl': q(desc_pl), 'user_uuid': owner_uuid, 'geo_point_uuid': gid, 'start_date': start,
        'end_date': end, 'venue': q(item['venue']), 'source': q(source), 'status': "'PUBLISHED'",
        'origin_type': "'MANUAL'", 'source_type': "'MANUAL'", 'source_event_id': q(item['key']),
        'event_location_address': q(item['address']), 'event_location_city': city,
        'event_location_country_code': "'PL'", 'event_location_latitude': lat, 'event_location_longitude': lng,
        'event_location_confidence': '1', 'event_timezone': "'Europe/Warsaw'", 'event_time_precision': q(item.get('timePrecision', 'EXACT')),
        'event_time_uncertain': 'FALSE', 'pricing_access_type': q(item['access']),
        'pricing_min_price': q(price.get('min')), 'pricing_max_price': q(price.get('max')),
        'pricing_currency': q(price.get('currency')), 'event_marker_image_url': q(image),
        'event_marker_image_filename': q(f"{item['image']}.jpg"),
        'event_marker_image_origin': q(origin),
    }

    def update(table, values, key):
        assignments = ', '.join(f'{k} = {v}' for k, v in values.items())
        return f"UPDATE {table} SET {assignments}, updated_at = now() WHERE uuid = {key};"

    def insert(table, values, key, sequence):
        columns = ', '.join(['id', 'uuid', 'created_at', *values])
        selected = ', '.join([f"nextval('{sequence}')", key, 'now()', *values.values()])
        return (f"INSERT INTO {table} ({columns}) SELECT {selected} "
                f"WHERE NOT EXISTS (SELECT 1 FROM {table} WHERE uuid = {key});")

    lines = [update('geo_point', geo_values, gid), insert('geo_point', geo_values, gid, 'geo_point_id_seq'),
             update('events', event_values, uid), insert('events', event_values, uid, 'event_id_seq'),
             f"DELETE FROM event_categories WHERE event_id = {event_id};",
             f"DELETE FROM event_translations WHERE event_id = {event_id};",
             f"DELETE FROM event_source_tags WHERE event_id = {event_id};",
             f"DELETE FROM event_occurrences WHERE event_id = {event_id};"]
    for category in item['categories']:
        lines.append(f"INSERT INTO event_categories (event_id, category) SELECT {event_id}, {q(category)};")
    for lang, title, desc in (('pl', title_pl, desc_pl), ('en', title_en, desc_en)):
        lines.append(f"INSERT INTO event_translations (event_id, language_code, name, description) "
                     f"SELECT {event_id}, {q(lang)}, {q(title)}, {q(desc)};")
    # Każde wydarzenie ma co najmniej jeden termin; przy jednym jest on równy obwiedni (`start_date`, `end_date`).
    for occurrence_start, occurrence_end in event['occurrences']:
        lines.append(f"INSERT INTO event_occurrences (event_id, start_date, end_date) "
                     f"SELECT {event_id}, {q(local_iso(occurrence_start))}, {q(local_iso(occurrence_end))};")
    tags = ['synthetic', 'outdoor' if item['outdoor'] else 'indoor']
    for tag in tags:
        lines.append(f"INSERT INTO event_source_tags (event_id, tag) SELECT {event_id}, {q(tag)};")
    return lines


def index_request(dataset, plan):
    """Wejście workera event-ai: pola potrzebne `EventService.index_event` i pola ceny punktów (`access`, `price`)."""
    return {
        'datasetId': dataset['datasetId'], 'datasetSha256': plan['datasetSha256'], 'timezone': dataset['timezone'],
        'events': [{
            'id': e['uuid'], 'key': e['key'], 'titlePl': e['source']['title']['pl'],
            'titleEn': e['source']['title']['en'], 'descriptionPl': e['source']['description']['pl'],
            'descriptionEn': e['source']['description']['en'], 'venue': e['source']['venue'],
            'address': e['source']['address'], 'latitude': e['source']['latitude'],
            'longitude': e['source']['longitude'], 'city': dataset['cities'][e['source']['city']]['en'],
            'citySlug': e['source']['city'], 'start': local_iso(e['start']),
            'access': e['source']['access'], 'price': e['source']['price'],
        } for e in plan['events']],
    }


def catalog(dataset, plan):
    """Mapa zestawu dla e2e: klucz → UUID, treść, daty i podzbiory scenariuszy oraz oferty."""
    areas = dataset['areas']
    events = {}
    for e in plan['events']:
        item = e['source']
        events[e['key']] = {
            'id': e['uuid'], 'title': item['title']['pl'], 'titleEn': item['title']['en'],
            'description': item['description']['pl'], 'categories': item['categories'], 'access': item['access'],
            'city': item['city'], 'address': item['address'], 'venue': item['venue'],
            'latitude': f"{item['latitude']:.4f}", 'longitude': f"{item['longitude']:.4f}",
            'outdoor': item['outdoor'], 'image': item['image'], 'imageUrl': image_url(item),
            'start': local_iso(e['start']), 'end': local_iso(e['end']),
            'occurrences': [{'start': local_iso(start), 'end': local_iso(end)} for start, end in e['occurrences']],
            'scenarios': item['scenarios'],
        }
    area_members = {name: sorted(k for k, v in zip(events, plan['events']) if in_area(v['source'], area))
                    for name, area in areas.items()}
    scenarios = {name: dict(spec, eventKeys=sorted(k for k, v in events.items() if name in v['scenarios']))
                 for name, spec in dataset['scenarios'].items()}
    return {
        'schemaVersion': 1, 'datasetId': dataset['datasetId'], 'datasetSha256': plan['datasetSha256'],
        'source': dataset['source'], 'timezone': dataset['timezone'], 'runDay': plan['runDay'],
        'seededAt': utc_iso(plan['seededAt']), 'validUntil': utc_iso(plan['validUntil']),
        'cities': dataset['cities'], 'emptyCity': dataset['emptyCity'],
        'areas': {name: dict(area, eventKeys=area_members[name]) for name, area in areas.items()},
        'scenarios': scenarios, 'events': events, 'offers': _offers().catalog_offers(plan),
    }
