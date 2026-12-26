"""Narzędzie hosta do cache wektorów embeddingów: `check`, `fill-queries` i `prune`.

`fill-queries` uruchamia w kontenerze `event-ai` moduł `app.scripts.embeddings_cache_query_entries` z frazami
wyszukiwania (`semanticQuery`, `vectorQuery` i `semanticPhrase`) ze skryptów LLM repo e2e oraz z opcjonalnego manifestu fraz,
a nowe wpisy zapisuje host. Kontener potrzebuje klucza Voyage tylko dla fraz, których nie ma jeszcze w cache.
Wynik i komunikaty zawierają wyłącznie liczby i kody; frazy nie są wypisywane ani zapisywane.
"""
import argparse
import json
import os
import re
import sys
from pathlib import Path

import embeddings_cache as ec
import synthetic_seed as seed

ROOT = ec.ROOT
DEFAULT_E2E_REPO = '../event-map-e2e'
# Klucze, pod którymi tura wyszukiwania event-ai przekazuje tekst do embeddingu zapytania.
PHRASE_KEYS = ('semanticQuery', 'vectorQuery', 'semanticPhrase')
# Narzędzia pętli Evi (wpisy `converse`), których argument `query` trafia do dostawcy embeddingów.
PHRASE_TOOLS = ('search_events', 'recall_past_events')
QUERY_MODULE = 'app.scripts.embeddings_cache_query_entries'
MAX_PHRASES = 2000
MAX_PHRASE_CHARS = 20_000
MAX_PAYLOAD_BYTES = 1_000_000
MAX_SOURCE_BYTES = 5_000_000
PROJECT_PATTERN = seed.PROJECT_PATTERN
# Limity darmowego konta Voyage: pojedyncza próba zapytania z długim czasem, bez ponowień (zob. docs/synthetic-events.md).
QUERY_TIMEOUT_SECONDS = 30


class ToolError(Exception):
    """Bezpieczny kod błędu narzędzia."""

    def __init__(self, code, details=None):
        super().__init__(code)
        self.details = details or {}


def read_json(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_SOURCE_BYTES:
        raise ToolError('PHRASE_SOURCE_INVALID')
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (ValueError, UnicodeDecodeError):
        raise ToolError('PHRASE_SOURCE_INVALID') from None


def semantic_queries(value):
    """Frazy do embeddingu w drzewie JSON skryptu (także zagnieżdżone).

    To napisy pod kluczami `semanticQuery`, `vectorQuery` i `semanticPhrase` (wpisy grafu) oraz `input.query` wywołania
    narzędzia `search_events` albo `recall_past_events` (kroki wpisów `converse`). Inne klucze `query` nie są frazami.
    """
    found = []
    if isinstance(value, dict):
        arguments = value.get('input')
        if value.get('name') in PHRASE_TOOLS and isinstance(arguments, dict) and isinstance(arguments.get('query'), str):
            found.append(arguments['query'])
        for key, item in value.items():
            if key in PHRASE_KEYS and isinstance(item, str):
                found.append(item)
            else:
                found.extend(semantic_queries(item))
    elif isinstance(value, list):
        for item in value:
            found.extend(semantic_queries(item))
    return found


def script_phrases(directory):
    directory = Path(directory)
    if directory.is_symlink() or not directory.is_dir():
        raise ToolError('SCRIPTS_DIRECTORY_MISSING')
    phrases = []
    for path in sorted(directory.glob('*.json')):
        phrases.extend(semantic_queries(read_json(path)))
    if not any(p.strip() for p in phrases):
        # Katalog bez fraz to prawie na pewno zły katalog skryptów; cisza dałaby cache bez wektorów zapytań.
        raise ToolError('NO_SCRIPT_PHRASES')
    return phrases


def manifest_phrases(path):
    value = read_json(path)
    phrases = value.get('phrases') if isinstance(value, dict) else None
    if not isinstance(phrases, list) or not all(isinstance(p, str) for p in phrases):
        raise ToolError('PHRASE_SOURCE_INVALID')
    return phrases


def collect_phrases(scripts_dir, manifest=None):
    """Frazy bez powtórzeń w kolejności źródeł (skrypty, potem manifest); tekst dokładnie jak w źródle."""
    phrases = script_phrases(scripts_dir) + (manifest_phrases(manifest) if manifest else [])
    unique = list(dict.fromkeys(p for p in phrases if p.strip()))
    if not unique:
        raise ToolError('NO_PHRASES')
    if len(unique) > MAX_PHRASES or any(len(p) > MAX_PHRASE_CHARS for p in unique):
        raise ToolError('PHRASES_TOO_MANY_OR_TOO_LONG')
    return unique


def query_counters(stats):
    """Liczniki z pola `stats` modułu zasilającego (hits, misses, innerCalls = wywołania Voyage, appended)."""
    if not isinstance(stats, dict):
        raise ToolError('QUERY_RESULT_INVALID')

    def number(*names):
        for name in names:
            if type(stats.get(name)) is int and stats[name] >= 0:
                return stats[name]
        return 0
    return {'hits': number('hits'), 'misses': number('misses'), 'voyageCalls': number('innerCalls', 'inner_calls'),
            'appended': 0}


def run_query_module(engine, project, phrases, seconds, query_timeout=QUERY_TIMEOUT_SECONDS):
    ai = seed.container(engine, project, 'event-ai', True)
    payload = json.dumps({'phrases': phrases, 'maxSeconds': seconds}, ensure_ascii=False)
    if len(payload.encode('utf-8')) > MAX_PAYLOAD_BYTES:
        raise ToolError('PHRASES_TOO_MANY_OR_TOO_LONG')
    # Kod 1 modułu to błąd dostawcy albo konfiguracji z JSON-em na stdout (wpisy zrobione do tej pory); kod 2 to zły wejściowy JSON.
    raw = seed.tool([engine, 'exec', '-i', '-e', f'VOYAGE_QUERY_TIMEOUT_SECONDS={query_timeout}',
                     '-e', 'VOYAGE_QUERY_MAX_RETRIES=0', ai, 'python', '-m', QUERY_MODULE],
                    payload=payload, timeout=seconds + 30, max_bytes=ec.MAX_RESPONSE_BYTES, ok_codes=(0, 1))
    try:
        response = json.loads(raw)
    except ValueError:
        raise ToolError('QUERY_RESULT_UNAVAILABLE') from None
    if not isinstance(response, dict):
        raise ToolError('QUERY_RESULT_UNAVAILABLE')
    return response


def resolve_scripts_dir(args):
    """Katalog skryptów LLM: `--scripts-dir`, potem `LLM_SCRIPTS_DIR`, potem `<repo e2e>/config/llm-scripts`."""
    if args.scripts_dir:
        return args.scripts_dir
    return Path(args.e2e_repo or DEFAULT_E2E_REPO) / 'config/llm-scripts'


def fill_queries(args):
    manifest = args.e2e_queries
    if not manifest and args.e2e_repo:
        candidate = Path(args.e2e_repo) / 'config/embedding-queries.json'
        manifest = candidate if candidate.is_file() else None
    phrases = collect_phrases(resolve_scripts_dir(args), manifest)
    response = run_query_module(args.engine, args.project, phrases, args.worker_timeout, args.query_timeout)
    entries = response.get('newEntries', [])
    if not isinstance(entries, list) or any(not isinstance(e, dict) or e.get('t') != 'query' for e in entries):
        raise ToolError('QUERY_RESULT_INVALID')
    counters = query_counters(response.get('stats'))
    try:
        # Wpisy zrobione do tej pory trafiają do cache także przy TIMEOUT i ERROR (koszt dostawcy już poniesiony).
        counters['appended'] = ec.merge(ec.CACHE_DIR, entries)['appended']
        used = ec.used_keys(response)
    except ec.CacheError as error:
        raise ToolError(error.code) from None
    status = response.get('status')
    if status == 'TIMEOUT':
        raise ToolError('QUERY_TIMEOUT', {'embeddingCache': counters})
    if status != 'OK':
        detail = response.get('reason')
        raise ToolError('QUERY_FAILED', dict({'embeddingCache': counters},
                                             **({'detail': detail[:200]} if isinstance(detail, str) else {})))
    ec.record_used('queries', used)
    return {'status': 'FILLED', 'phrases': len(phrases), 'embeddingCache': counters}


def prune_cache(args):
    try:
        used = ec.read_used()
    except ec.CacheError:
        raise ToolError('USED_KEYS_MISSING') from None
    documents, queries = used.get('documents'), used.get('queries')
    if not isinstance(documents, dict) or not isinstance(queries, dict):
        raise ToolError('USED_KEYS_INCOMPLETE')
    if documents.get('enrichmentEnabled'):
        # Seed ze wzbogaceniem używa innych tekstów niż seed deterministic, więc jego klucze nie opisują cache.
        raise ToolError('USED_KEYS_FROM_ENRICHED_SEED')
    if not documents.get('keys') or not queries.get('keys'):
        raise ToolError('USED_KEYS_INCOMPLETE')
    keep = set(documents['keys']) | set(queries['keys'])
    if not all(isinstance(k, str) and ec.KEY_PATTERN.fullmatch(k) for k in keep):
        raise ToolError('USED_KEYS_INCOMPLETE')
    try:
        result = ec.prune(ec.CACHE_DIR, keep, apply=args.confirm)
    except ec.CacheError as error:
        raise ToolError(error.code) from None
    return {'status': 'PRUNED' if args.confirm else 'PLANNED', 'removed': result['removed'], 'kept': result['kept']}


def check_cache(args):
    try:
        summary = ec.check(ec.CACHE_DIR)
        if getattr(args, 'require_entries', False):
            ec.require_filled(summary)
        return dict({'status': 'OK'}, **summary)
    except ec.CacheError as error:
        raise ToolError(error.code, error.details) from None


def parse(argv):
    parser = argparse.ArgumentParser(description='Cache wektorów embeddingów (fixtures/embeddings-cache).')
    commands = parser.add_subparsers(dest='command', required=True)
    check = commands.add_parser('check', help='kształt wpisów, sumy shardów, liczby i brak plików spoza manifestu')
    check.add_argument('--require-entries', action='store_true',
                       help='odrzuca cache bez wpisów dokumentów albo fraz (wymóg trybu cache-only)')
    fill = commands.add_parser('fill-queries', help='wektory fraz wyszukiwania ze skryptów LLM i manifestu e2e')
    fill.add_argument('--engine', choices=['docker', 'podman'], default=os.environ.get('CONTAINER_ENGINE', 'docker'))
    fill.add_argument('--project', default=os.environ.get('COMPOSE_PROJECT_NAME', 'event-map-local'))
    fill.add_argument('--scripts-dir', default=os.environ.get('LLM_SCRIPTS_DIR') or None,
                      help='katalog skryptów LLM (domyślnie LLM_SCRIPTS_DIR, potem <e2e-repo>/config/llm-scripts)')
    fill.add_argument('--e2e-repo', default=os.environ.get('E2E_REPO') or DEFAULT_E2E_REPO,
                      help='checkout event-map-e2e: config/llm-scripts i config/embedding-queries.json')
    fill.add_argument('--e2e-queries', default=os.environ.get('E2E_QUERIES_FILE') or None,
                      help='jawna ścieżka manifestu fraz {"phrases": [...]} (domyślnie E2E_QUERIES_FILE)')
    fill.add_argument('--query-timeout', type=int, default=QUERY_TIMEOUT_SECONDS,
                      help='VOYAGE_QUERY_TIMEOUT_SECONDS w kontenerze (bez ponowień)')
    fill.add_argument('--worker-timeout', type=int, default=300)
    prune = commands.add_parser('prune', help='usuwa wpisy nieużyte w ostatnim seedzie i fill-queries')
    prune.add_argument('--confirm', action='store_true', help='bez tego tylko podgląd liczb')
    args = parser.parse_args(argv)
    if args.command == 'fill-queries':
        if not re.fullmatch(PROJECT_PATTERN, args.project):
            parser.error('--project: niepoprawna nazwa projektu')
        if not 1 <= args.worker_timeout <= 900:
            parser.error('--worker-timeout 1–900')
        if not 1 <= args.query_timeout <= 120:
            parser.error('--query-timeout 1–120')
    return args


def main(argv=None):
    args = parse(argv)
    handlers = {'check': check_cache, 'fill-queries': fill_queries, 'prune': prune_cache}
    try:
        result = handlers[args.command](args)
    except (ToolError, seed.SeedError) as error:
        details = getattr(error, 'details', {})
        if 'embeddingCache' in details:
            print(ec.report_line(details['embeddingCache']), file=sys.stderr)
        print(json.dumps(dict({'status': 'BLOCKED', 'reason': str(error)}, **details)))
        return 2
    if 'embeddingCache' in result:
        print(ec.report_line(result['embeddingCache']), file=sys.stderr)
    print(json.dumps(result, ensure_ascii=False))
    return 0
