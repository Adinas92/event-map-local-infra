"""Wykonanie seeda syntetycznych wydarzeń na lokalnym stacku Compose.

Kolejność: kontrola celu i schematu, jedna transakcja w Postgres `next_to_you`
(wydarzenia i fikcyjne oferty reklamowe), indeks Qdrant przez worker w kontenerze
event-ai (tylko wydarzenia), kontrola braku duplikatów, zapis katalogu dla e2e.
Błąd indeksu kończy komendę błędem.
"""
import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

import embeddings_cache as ec
import synthetic_events as se
import synthetic_offers as so

ROOT = se.ROOT
DEFAULT_CATALOG = ROOT / '.synthetic-seed/catalog.json'
PROJECT_PATTERN = r'event-map-[a-z0-9][a-z0-9-]{0,40}'
REQUIRED_COLUMNS = {
    'events': {'id', 'uuid', 'name', 'event_image_url', 'event_image_filename', 'description_pl', 'created_at',
               'updated_at', 'user_uuid', 'geo_point_uuid', 'start_date', 'end_date', 'venue', 'source', 'status',
               'origin_type', 'source_type', 'source_event_id', 'event_location_address', 'event_location_city',
               'event_location_country_code', 'event_location_latitude', 'event_location_longitude',
               'event_location_confidence', 'event_timezone', 'event_time_precision', 'event_time_uncertain',
               'pricing_access_type', 'pricing_min_price', 'pricing_max_price', 'pricing_currency',
               'event_marker_image_url', 'event_marker_image_filename', 'event_image_origin',
               'event_marker_image_origin'},
    'geo_point': {'id', 'uuid', 'created_at', 'updated_at', 'user_uuid', 'city_id', 'volatility', 'draggable', 'lat',
                  'lng', 'image_name', 'image_url', 'image_height', 'image_width', 'bubble_type',
                  'bubble_data_title', 'bubble_data_description', 'bubble_data_image_url', 'icon_action_jumping',
                  'icon_action_slide', 'label', 'street', 'location_geog'},
    'event_categories': {'event_id', 'category'},
    # Terminy wydarzenia (ADR 0031); tabelę tworzy migracja backendu, każde wydarzenie dostaje co najmniej jeden wiersz.
    'event_occurrences': {'event_id', 'start_date', 'end_date'},
    'event_translations': {'event_id', 'language_code', 'name', 'description'},
    'event_source_tags': {'event_id', 'tag'},
    'cities': {'id', 'slug', 'created_at'},
    'city_translations': {'city_id', 'language_code', 'name'},
    'users': {'id', 'uuid', 'user_name', 'full_name', 'email', 'email_verified', 'provider'},
    # Tabelę tworzy migracja backendu; bez niej seed kończy się SCHEMA_MISMATCH przed zapisem.
    'sponsored_offer': {'id', 'dataset_id', 'seed_key', 'brand', 'title', 'detail', 'time_label', 'image_url',
                        'brand_color', 'location', 'city_slug', 'category', 'contains_alcohol', 'valid_from',
                        'valid_to', 'active', 'created_at', 'updated_at'},
}


class SeedError(Exception):
    """Bezpieczny kod błędu; bez surowego stderr narzędzi. `details` to liczby do wyniku (np. liczniki cache)."""

    def __init__(self, code, details=None):
        super().__init__(code)
        self.details = details or {}


def capped_run(args, payload, timeout, env, max_bytes, ok_codes=(0,)):
    """Uruchamia proces i czyta stdout z twardym limitem rozmiaru; przekroczenie albo czas zabija proces."""
    try:
        process = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   env=env)
    except OSError:
        raise SeedError('ENGINE_OR_TOOL_UNAVAILABLE') from None
    timed_out = threading.Event()

    def expire():
        timed_out.set()
        process.kill()

    def feed():
        try:
            process.stdin.write((payload or '').encode('utf-8'))
            process.stdin.close()
        except OSError:
            pass

    timer = threading.Timer(timeout, expire)
    timer.start()
    threading.Thread(target=feed, daemon=True).start()
    chunks, size = [], 0
    try:
        while True:
            chunk = process.stdout.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > max_bytes:
                process.kill()
                raise SeedError('WORKER_RESPONSE_TOO_LARGE')
            chunks.append(chunk)
        process.wait()
    finally:
        timer.cancel()
        process.stdout.close()
        process.wait()
    if timed_out.is_set():
        raise SeedError('ENGINE_OR_TOOL_UNAVAILABLE')
    if process.returncode not in ok_codes:
        raise SeedError('ENGINE_OR_TOOL_NONZERO')
    return b''.join(chunks).decode('utf-8', errors='replace').strip()


def tool(args, *, payload=None, timeout=60, env=None, max_bytes=None, ok_codes=(0,)):
    # ok_codes (tylko z max_bytes): kody wyjścia, przy których stdout niesie wynik (np. 1 = błąd raportowany w JSON).
    if max_bytes is not None:
        return capped_run(args, payload, timeout, env, max_bytes, ok_codes)
    try:
        result = subprocess.run(args, input=payload, text=True, stdout=subprocess.PIPE, env=env,
                                stderr=subprocess.DEVNULL, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise SeedError('ENGINE_OR_TOOL_UNAVAILABLE') from None
    if result.returncode:
        raise SeedError('ENGINE_OR_TOOL_NONZERO')
    return result.stdout.strip()


def container(engine, project, service, health):
    # Tylko odczyt etykiet Compose: bez wrappera bin/compose, którego blokada stacku
    # jest wspólna dla całego hosta i nie chroni danych tego projektu.
    # Obraz budowany przez Compose niesie etykiety project i service, więc kontener spoza stacku
    # (np. Testcontainers z obrazu PostGIS) wygląda jak serwis projektu. Numer kontenera nadaje
    # Compose wyłącznie kontenerom serwisów, nigdy obrazowi.
    ident = tool([engine, 'ps', '-q', '--filter', f'label=com.docker.compose.project={project}',
                  '--filter', f'label=com.docker.compose.service={service}',
                  '--filter', 'label=com.docker.compose.container-number'])
    if not re.fullmatch(r'[a-f0-9]{12,64}', ident):
        raise SeedError(f'{service.upper().replace("-", "_")}_CONTAINER_UNAVAILABLE')
    template = '{{.State.Status}}' + (' {{.State.Health.Status}}' if health else '')
    if tool([engine, 'inspect', '--format', template, ident]).split() != ['running'] + (['healthy'] if health else []):
        raise SeedError(f'{service.upper().replace("-", "_")}_NOT_READY')
    return ident


def psql(engine, pg, sql, timeout=120):
    return tool([engine, 'exec', '-i', pg, 'psql', '-U', 'postgres', '-d', 'next_to_you', '-X', '-q', '-A', '-t',
                 '-v', 'ON_ERROR_STOP=1', '--single-transaction', '-f', '-'], payload=sql, timeout=timeout)


def schema_problems(rows):
    """Porównuje schemat bazy z kolumnami, które seed ustawia.

    Brakująca kolumna seeda albo nowa kolumna NOT NULL bez wartości domyślnej i bez
    generatora, której seed nie ustawia, uniemożliwia poprawny INSERT, więc seed
    zatrzymuje się przed zapisem zamiast ujawniać to jako błąd SQL.
    """
    present, mandatory = set(), {table: set() for table in REQUIRED_COLUMNS}
    for row in rows:
        table, column = row['table_name'], row['column_name']
        present.add((table, column))
        generated = row.get('is_generated') == 'ALWAYS' or row.get('identity_generation') == 'ALWAYS'
        if (table in mandatory and row['is_nullable'] == 'NO' and row['column_default'] is None
                and row['is_identity'] != 'YES' and not generated):
            mandatory[table].add(column)
    problems = []
    for table, columns in REQUIRED_COLUMNS.items():
        problems += [f'{table}.{column} missing' for column in sorted(columns) if (table, column) not in present]
        problems += [f'{table}.{column} not set by seed' for column in sorted(mandatory[table] - columns)]
    return problems


def check_schema_rows(rows):
    problems = schema_problems(rows)
    if problems:
        # Nazwy tabel i kolumn nie są wrażliwe; operator widzi, co poprawić w seedzie.
        raise SeedError('SCHEMA_MISMATCH: ' + '; '.join(problems[:5]))


def check_schema(engine, pg):
    lines = psql(engine, pg, "SELECT row_to_json(c) FROM (SELECT table_name, column_name, is_nullable, "
                             "column_default, is_identity, is_generated FROM information_schema.columns "
                             "WHERE table_schema = 'public') c;").splitlines()
    try:
        rows = [json.loads(line) for line in lines if line.strip()]
    except ValueError:
        raise SeedError('SCHEMA_UNREADABLE') from None
    check_schema_rows(rows)


def worker_source():
    contract = (ROOT / 'lib/fixture_contract.py').read_text()
    base = (ROOT / 'lib/fixture_index_worker.py').read_text()
    code = (ROOT / 'lib/synthetic_seed_worker.py').read_text()
    return ('import types,sys\n'
            '_c=types.ModuleType("fixture_contract");sys.modules["fixture_contract"]=_c\n'
            f'exec(compile({contract!r},"fixture_contract","exec"),_c.__dict__)\n'
            '_b=types.ModuleType("fixture_index_worker");sys.modules["fixture_index_worker"]=_b\n'
            f'exec(compile({base!r},"fixture_index_worker","exec"),_b.__dict__)\n' + code)


def index(engine, ai, request, seconds):
    """Worker w kontenerze event-ai; zwraca odpowiedź po dopisaniu nowych wpisów do cache wektorów (pole `cache`)."""
    raw = tool([engine, 'exec', '-i', ai, 'python', '-c', worker_source()],
               payload=json.dumps(dict(request, maxSeconds=seconds), ensure_ascii=False), timeout=seconds + 30,
               max_bytes=ec.MAX_RESPONSE_BYTES)
    try:
        response = json.loads(raw)
    except ValueError:
        raise SeedError('WORKER_RESULT_UNAVAILABLE') from None
    try:
        # Wpisy z wywołań dostawcy trafiają do cache także przy późniejszym błędzie (koszt już poniesiony).
        cache = ec.absorb(response)
    except ec.CacheError as error:
        raise SeedError(error.code) from None
    if not isinstance(response, dict) or response.get('status') != 'INDEXED':
        reason = response.get('reason') if isinstance(response, dict) else None
        raise SeedError(reason if isinstance(reason, str) and re.fullmatch(r'[A-Z_]+', reason) else 'INDEX_FAILED',
                        {'embeddingCache': cache} if cache else None)
    return dict(response, cache=cache)


def retired_ids(engine, pg, dataset, plan):
    """UUID własnych wydarzeń spoza bieżącego zestawu: ukryte w DB, punkty usuwane z indeksu."""
    current = {e['uuid'] for e in plan['events']}
    rows = psql(engine, pg, f"SELECT uuid FROM events WHERE user_uuid = {se.sql_literal(dataset['owner']['uuid'])}"
                            f"::uuid AND source LIKE {se.sql_literal(se.SOURCE_FAMILY)};").splitlines()
    return sorted(set(r.strip() for r in rows if r.strip()) - current)


def write_catalog(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix='.catalog-')
    with os.fdopen(fd, 'w', encoding='utf-8') as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2)
        handle.write('\n')
    os.replace(temp, path)


def seed(args, now=None):
    if not re.fullmatch(PROJECT_PATTERN, args.project):
        raise SeedError('PROJECT_INVALID')
    dataset = se.load_dataset(args.dataset)
    plan = se.build_plan(dataset, now or datetime.now(timezone.utc))
    cat = se.catalog(dataset, plan)
    if args.dry_run:
        return {'status': 'PLANNED', 'events': len(plan['events']), 'offers': len(plan['offers']),
                'runDay': plan['runDay'], 'validUntil': cat['validUntil']}, cat
    pg = container(args.engine, args.project, 'postgres', True)
    ai = container(args.engine, args.project, 'event-ai', True)
    container(args.engine, args.project, 'qdrant', False)
    # Liquibase backendu musi już działać, żeby schemat był kompletny.
    container(args.engine, args.project, 'next-to-you', True)
    check_schema(args.engine, pg)
    retired = retired_ids(args.engine, pg, dataset, plan)
    counts = json.loads(psql(args.engine, pg, se.build_sql(dataset, plan)).splitlines()[-1])
    expected = len(plan['events'])
    if (counts['published'] != expected or counts['distinct'] != counts['rows']
            or counts['occurrences'] != sum(len(e['occurrences']) for e in plan['events'])
            or not so.counts_ok(counts, plan)):
        raise SeedError('DATABASE_VERIFICATION_FAILED')
    if getattr(args, 'index', 'worker') == 'projection':
        # Indeks wypełnia projekcja EM-414 (producent NTY i rekonsyliacja z zapisem), nie worker: zob. README.
        write_catalog(Path(args.catalog_out), cat)
        return {'status': 'SEEDED', 'events': expected, 'offers': len(plan['offers']), 'retired': len(retired),
                'runDay': plan['runDay'], 'validUntil': cat['validUntil'], 'index': 'projection',
                'catalog': str(args.catalog_out)}, cat
    request = dict(se.index_request(dataset, plan), retiredIds=retired)
    indexed = index(args.engine, ai, request, args.worker_timeout)
    if indexed['events'] != expected:
        raise SeedError('INDEX_VERIFICATION_FAILED')
    cache = indexed['cache']
    if cache is not None:
        # Klucze użyte przez ten seed (tylko hasze) dla `bin/embeddings-cache prune`.
        enrichment_enabled = bool((indexed.get('enrichment') or {}).get('enabled'))
        ec.record_used('documents', ec.used_keys(indexed), enrichment_enabled=enrichment_enabled)
    write_catalog(Path(args.catalog_out), cat)
    result = {'status': 'SEEDED', 'events': expected, 'offers': len(plan['offers']), 'retired': len(retired),
              'runDay': plan['runDay'], 'validUntil': cat['validUntil'], 'qdrantPoints': indexed['points'],
              'stalePointsRemoved': indexed['stalePointsRemoved'], 'catalog': str(args.catalog_out),
              'enrichment': indexed.get('enrichment'), 'embeddingCache': cache,
              'priceFields': indexed.get('priceFields')}
    warnings = cache_warnings(cache) + price_warnings(indexed.get('priceFields'))
    if warnings:
        result['warnings'] = warnings
    return result, cat


NOT_RECORDED_WARNING = 'EMBEDDING_CACHE_NOT_RECORDED'


def cache_warnings(cache):
    """Brak trafień i zero dopisanych wpisów oznacza, że worker nie zapisuje nowych wektorów (np. wzbogacenie włączone).

    Kody bez tekstów: cache nie rośnie, więc następny seed w trybie cache-only skończy się missem.
    """
    if cache and cache.get('misses', 0) > 0 and cache.get('appended', 0) == 0:
        return [NOT_RECORDED_WARNING]
    return []


PRICE_NOT_SUPPORTED_WARNING = 'PRICE_FIELDS_NOT_SUPPORTED_BY_EVENT_AI'


def price_warnings(price_fields):
    """Obraz `event-ai` bez reguły ceny (sprzed prefiltra ceny) nie dostaje pól `price_min` i `price_max`."""
    if isinstance(price_fields, dict) and price_fields.get('supported') is False:
        return [PRICE_NOT_SUPPORTED_WARNING]
    return []


def parse(argv):
    parser = argparse.ArgumentParser(description='Ładuje albo odświeża syntetyczny zestaw wydarzeń w lokalnym stacku.')
    parser.add_argument('--engine', choices=['docker', 'podman'], default=os.environ.get('CONTAINER_ENGINE', 'docker'))
    parser.add_argument('--project', default=os.environ.get('COMPOSE_PROJECT_NAME', 'event-map-local'))
    parser.add_argument('--dataset', default=str(se.DATASET_PATH))
    parser.add_argument('--catalog-out', default=str(DEFAULT_CATALOG))
    parser.add_argument('--worker-timeout', type=int, default=600)
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--index', choices=['worker', 'projection'], default=os.environ.get('SEED_INDEX', 'worker'),
                        help='worker: punkty zapisuje worker w event-ai (visibility ACTIVE, wzbogacenie); '
                             'projection: tylko baza, indeks wypełnia rekonsyliacja NTY (EM-414)')
    args = parser.parse_args(argv)
    if not 1 <= args.worker_timeout <= 900:
        parser.error('--worker-timeout 1–900')
    return args


def main(argv=None):
    args = parse(argv)
    lock_dir = ROOT / '.synthetic-seed'
    lock_dir.mkdir(exist_ok=True)
    if lock_dir.is_symlink():
        print(json.dumps({'status': 'BLOCKED', 'reason': 'LOCK_DIRECTORY_INVALID'}))
        return 2
    fd = os.open(lock_dir / f'seed-{args.project}.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'r+') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print(json.dumps({'status': 'BLOCKED', 'reason': 'SEED_ALREADY_RUNNING'}))
            return 2
        try:
            result, _ = seed(args)
        except (SeedError, se.DatasetError) as error:
            details = getattr(error, 'details', {})
            if 'embeddingCache' in details:
                print(ec.report_line(details['embeddingCache']), file=sys.stderr)
            print(json.dumps(dict({'status': 'BLOCKED', 'reason': str(error)}, **details)))
            return 2
    if 'embeddingCache' in result:
        print(ec.report_line(result['embeddingCache']), file=sys.stderr)
    for warning in result.get('warnings', []):
        print(f'WARN: {warning}: nowe wektory nie trafiły do cache (wzbogacenie opisów włączone?); '
              'ustaw INDEX_ENRICHMENT_ENABLED=false albo użyj scripted LLM (zob. docs/synthetic-events.md).', file=sys.stderr)
    print(json.dumps(result, ensure_ascii=False))
    return 0
