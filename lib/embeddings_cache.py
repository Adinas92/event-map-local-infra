"""Cache wektorów embeddingów po stronie hosta: odczyt, walidacja, dopisywanie i kontrola reguły dat.

Kontrakt (klucz, format plików, manifest) jest wspólny z `event-ai` (moduł `cached_embeddings`) i opisany
w `docs/synthetic-events.md`. Host jest jedynym zapisującym: kontener `event-ai` montuje katalog tylko do
odczytu, a worker seeda i moduł zasilający zapytania zwracają nowe wpisy w odpowiedzi JSON.

Wpis zawiera wyłącznie hasz klucza, metadane klucza (model, wymiar, typ wejścia, wersja formatu) i wektor.
Nie ma w nim tekstu, więc cache nie przechowuje treści wydarzeń ani fraz użytkowników. Komunikaty błędów
nie zawierają wartości z plików ani z odpowiedzi workera (tylko kody, liczby i nazwy plików).
"""
import base64
import binascii
import fcntl
import hashlib
import json
import math
import os
import re
import struct
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CACHE_DIR = ROOT / 'fixtures/embeddings-cache'
LOCK_PATH = ROOT / '.synthetic-seed/embeddings-cache.lock'
USED_PATH = ROOT / '.synthetic-seed/embeddings-cache-used.json'
FORMAT_VERSION = 1
MODEL = 'voyage-4-lite'
DIMENSION = 1024
INPUT_TYPES = ('document', 'query')
ENTRY_FIELDS = ('k', 'm', 'd', 't', 'f', 'v')
MANIFEST_NAME = 'manifest.json'
# Twardy limit odpowiedzi workera (stdout), także pojedynczego shardu przy odczycie.
MAX_RESPONSE_BYTES = 64 * 1024 * 1024
# Wektor z adaptera jest znormalizowany L2; tolerancja obejmuje zaokrąglenie float32.
NORM_TOLERANCE = 0.01
COUNTER_FIELDS = ('hits', 'misses', 'voyageCalls', 'appended')
EXTRA_COUNTER_FIELDS = ('missedEvents',)
KEY_PATTERN = re.compile(r'[0-9a-f]{64}')
SHARD_PATTERN = re.compile(r'v([1-9][0-9]*)/(document|query)/([0-9a-f])\.jsonl')
ALLOWED_FILES = {MANIFEST_NAME, '.gitkeep'}


class CacheError(Exception):
    """Bezpieczny kod błędu cache (wielkie litery, bez wartości z danych)."""

    def __init__(self, code, details=None):
        super().__init__(code)
        self.code = code
        self.details = details or {}


def require(condition, code, **details):
    if not condition:
        raise CacheError(code, details)


def is_int(value):
    return type(value) is int


def cache_key(model, dimension, input_type, text, format_version=FORMAT_VERSION):
    """Klucz wpisu: sha256(model NUL wymiar NUL typ NUL wersja formatu NUL tekst), tekst dokładnie jak do dostawcy."""
    raw = '\0'.join((model, str(dimension), input_type, str(format_version), text))
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def shard_path(input_type, key, format_version=FORMAT_VERSION):
    return f'v{format_version}/{input_type}/{key[0]}.jsonl'


def empty_manifest(model=MODEL, dimension=DIMENSION, format_version=FORMAT_VERSION):
    return {'formatVersion': format_version, 'model': model, 'dimension': dimension,
            'entries': {'document': 0, 'query': 0}, 'shards': {}}


def manifest_text(manifest):
    ordered = {'formatVersion': manifest['formatVersion'], 'model': manifest['model'],
               'dimension': manifest['dimension'], 'entries': {t: manifest['entries'][t] for t in INPUT_TYPES},
               'shards': dict(sorted(manifest['shards'].items()))}
    return json.dumps(ordered, ensure_ascii=False, indent=2) + '\n'


def validate_manifest(manifest):
    require(isinstance(manifest, dict)
            and set(manifest) == {'formatVersion', 'model', 'dimension', 'entries', 'shards'}, 'CACHE_MANIFEST_INVALID',
            reason='fields')
    version = manifest['formatVersion']
    require(is_int(version) and version >= 1, 'CACHE_MANIFEST_INVALID', reason='formatVersion')
    require(isinstance(manifest['model'], str) and re.fullmatch(r'[A-Za-z0-9._/-]{1,80}', manifest['model']),
            'CACHE_MANIFEST_INVALID', reason='model')
    require(is_int(manifest['dimension']) and 1 <= manifest['dimension'] <= 8192, 'CACHE_MANIFEST_INVALID',
            reason='dimension')
    entries = manifest['entries']
    require(isinstance(entries, dict) and set(entries) == set(INPUT_TYPES)
            and all(is_int(entries[t]) and entries[t] >= 0 for t in INPUT_TYPES), 'CACHE_MANIFEST_INVALID',
            reason='entries')
    shards = manifest['shards']
    require(isinstance(shards, dict), 'CACHE_MANIFEST_INVALID', reason='shards')
    for name, digest in shards.items():
        match = SHARD_PATTERN.fullmatch(name) if isinstance(name, str) else None
        require(match is not None and int(match.group(1)) == version, 'CACHE_MANIFEST_INVALID', reason='shard-name')
        require(isinstance(digest, str) and KEY_PATTERN.fullmatch(digest), 'CACHE_MANIFEST_INVALID',
                reason='shard-sha256')
    return manifest


def regular_file(path):
    return path.is_file() and not path.is_symlink()


def load_manifest(directory):
    path = Path(directory) / MANIFEST_NAME
    require(regular_file(path), 'CACHE_MANIFEST_MISSING')
    require(path.stat().st_size <= MAX_RESPONSE_BYTES, 'CACHE_MANIFEST_INVALID', reason='size')
    try:
        manifest = json.loads(path.read_text(encoding='utf-8'))
    except (ValueError, UnicodeDecodeError):
        raise CacheError('CACHE_MANIFEST_INVALID', {'reason': 'json'}) from None
    return validate_manifest(manifest)


def decode_vector(encoded, dimension):
    """Wektor float32 little-endian z base64; błąd, gdy zapis jest niekanoniczny, ma zły rozmiar albo wartość nieskończoną."""
    require(isinstance(encoded, str), 'CACHE_ENTRY_INVALID', reason='vector')
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        raise CacheError('CACHE_ENTRY_INVALID', {'reason': 'vector-base64'}) from None
    require(base64.b64encode(raw).decode('ascii') == encoded, 'CACHE_ENTRY_INVALID', reason='vector-base64')
    require(len(raw) == 4 * dimension, 'CACHE_ENTRY_INVALID', reason='vector-size')
    values = struct.unpack(f'<{dimension}f', raw)
    require(all(math.isfinite(v) for v in values), 'CACHE_ENTRY_INVALID', reason='vector-not-finite')
    norm = math.sqrt(sum(v * v for v in values))
    require(abs(norm - 1.0) <= NORM_TOLERANCE, 'CACHE_ENTRY_INVALID', reason='vector-not-normalized')
    return values


def encode_vector(values):
    return base64.b64encode(struct.pack(f'<{len(values)}f', *values)).decode('ascii')


def validate_entry(entry, manifest):
    """Kształt wpisu: dokładnie pola k, m, d, t, f, v; metadane zgodne z manifestem; wektor poprawny."""
    require(isinstance(entry, dict) and set(entry) == set(ENTRY_FIELDS), 'CACHE_ENTRY_INVALID', reason='fields')
    require(isinstance(entry['k'], str) and KEY_PATTERN.fullmatch(entry['k']), 'CACHE_ENTRY_INVALID', reason='key')
    require(entry['m'] == manifest['model'] and isinstance(entry['m'], str), 'CACHE_ENTRY_INVALID', reason='model')
    require(is_int(entry['d']) and entry['d'] == manifest['dimension'], 'CACHE_ENTRY_INVALID', reason='dimension')
    require(entry['t'] in INPUT_TYPES, 'CACHE_ENTRY_INVALID', reason='input-type')
    require(is_int(entry['f']) and entry['f'] == manifest['formatVersion'], 'CACHE_ENTRY_INVALID',
            reason='format-version')
    decode_vector(entry['v'], manifest['dimension'])
    return entry


def serialize_entry(entry):
    return json.dumps({name: entry[name] for name in ENTRY_FIELDS}, ensure_ascii=False, separators=(',', ':'))


def parse_shard(raw, manifest, name):
    """Wpisy shardu: UTF-8, jedna linia = jeden wpis, posortowane rosnąco po kluczu, bez duplikatów."""
    match = SHARD_PATTERN.fullmatch(name)
    require(match is not None, 'CACHE_SHARD_INVALID', shard=name, reason='name')
    _, input_type, first = match.groups()
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError:
        raise CacheError('CACHE_SHARD_INVALID', {'shard': name, 'reason': 'utf-8'}) from None
    require(text == '' or text.endswith('\n'), 'CACHE_SHARD_INVALID', shard=name, reason='newline')
    entries, previous = [], ''
    for number, line in enumerate(text.split('\n')[:-1] if text else [], start=1):
        try:
            entry = json.loads(line)
            validate_entry(entry, manifest)
        except (ValueError, CacheError):
            raise CacheError('CACHE_ENTRY_INVALID', {'shard': name, 'line': number}) from None
        require(line == serialize_entry(entry), 'CACHE_ENTRY_INVALID', shard=name, line=number)
        require(entry['t'] == input_type and entry['k'][0] == first, 'CACHE_ENTRY_INVALID', shard=name, line=number)
        require(entry['k'] > previous, 'CACHE_SHARD_INVALID', shard=name, line=number, reason='order')
        previous = entry['k']
        entries.append(entry)
    return entries


def read_shard(directory, manifest, name, *, verify=True):
    path = Path(directory) / name
    require(regular_file(path), 'CACHE_SHARD_MISSING', shard=name)
    require(path.stat().st_size <= MAX_RESPONSE_BYTES, 'CACHE_SHARD_INVALID', shard=name, reason='size')
    raw = path.read_bytes()
    if verify:
        require(hashlib.sha256(raw).hexdigest() == manifest['shards'].get(name), 'CACHE_CHECKSUM_MISMATCH', shard=name)
    return parse_shard(raw, manifest, name), raw


def unlisted_files(directory, manifest):
    """Pliki w katalogu, których nie wymienia manifest (np. pozostałość po przerwanym zapisie)."""
    base = Path(directory)
    listed = set(manifest['shards']) | ALLOWED_FILES
    found = []
    for path in sorted(base.rglob('*')):
        if path.is_dir() and not path.is_symlink():
            continue
        relative = path.relative_to(base).as_posix()
        if relative not in listed:
            found.append(relative)
    return found


def check(directory):
    """Pełna kontrola: manifest, sumy shardów, kształt wpisów, liczby i brak plików spoza manifestu."""
    manifest = load_manifest(directory)
    counts = {t: 0 for t in INPUT_TYPES}
    size = (Path(directory) / MANIFEST_NAME).stat().st_size
    for name in sorted(manifest['shards']):
        entries, raw = read_shard(directory, manifest, name)
        size += len(raw)
        counts[SHARD_PATTERN.fullmatch(name).group(2)] += len(entries)
    require(counts == manifest['entries'], 'CACHE_COUNT_MISMATCH', manifest=manifest['entries'], found=counts)
    extra = unlisted_files(directory, manifest)
    require(not extra, 'CACHE_UNLISTED_FILE', files=extra[:5])
    return {'formatVersion': manifest['formatVersion'], 'model': manifest['model'],
            'dimension': manifest['dimension'], 'entries': counts, 'shards': len(manifest['shards']), 'bytes': size}


def require_filled(summary):
    """Cache pusty (brak wpisów dokumentów albo fraz) nie nadaje się do trybu cache-only: każdy seed i zapytanie kończą się missem."""
    empty = sorted(t for t in INPUT_TYPES if not summary['entries'].get(t))
    require(not empty, 'CACHE_EMPTY', empty=empty, entries=summary['entries'])
    return summary


def load_keys(directory):
    """Zbiór kluczy każdego typu (po pełnej kontroli); do testów i raportów."""
    check(directory)
    manifest = load_manifest(directory)
    keys = {t: set() for t in INPUT_TYPES}
    for name in manifest['shards']:
        entries, _ = read_shard(directory, manifest, name)
        keys[SHARD_PATTERN.fullmatch(name).group(2)].update(e['k'] for e in entries)
    return keys


@contextmanager
def cache_lock(path=None):
    """Wyłączny zapis: równoległe seedy różnych projektów nie nadpisują sobie wpisów."""
    path = Path(path or LOCK_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.is_symlink():
        raise CacheError('CACHE_LOCK_INVALID')
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'r+') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def stage(path, data):
    """Plik tymczasowy obok celu, zapisany i zsynchronizowany; zamiana na cel dopiero po przygotowaniu wszystkich."""
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix='.tmp-')
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp, 0o644)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise
    return Path(temp)


def commit(staged, removed=()):
    """Zamiana plików tymczasowych (manifest ostatni), potem usunięcie pustych shardów."""
    for temp, final in staged:
        final.parent.mkdir(parents=True, exist_ok=True)
        os.replace(temp, final)
    for path in removed:
        path.unlink(missing_ok=True)
        try:
            path.parent.rmdir()
            path.parent.parent.rmdir()
        except OSError:
            pass


def abandon(staged):
    for temp, _ in staged:
        Path(temp).unlink(missing_ok=True)


def bootstrap_manifest(directory):
    """Pierwsze zasilenie: nieistniejący albo pusty katalog dostaje manifest początkowy (0 wpisów, model i wymiar domyślne).

    Katalog z plikami, ale bez manifestu jest błędem (nie zgadujemy, co to jest), tak samo jak w `check`.
    """
    directory = Path(directory)
    if (directory / MANIFEST_NAME).exists() or (directory.exists() and any(directory.iterdir())):
        return False
    directory.mkdir(parents=True, exist_ok=True)
    staged = [(stage(directory / MANIFEST_NAME, manifest_text(empty_manifest()).encode('utf-8')),
               directory / MANIFEST_NAME)]
    commit(staged)
    return True


def merge(directory, new_entries, *, lock=None):
    """Dopisuje nowe wpisy: walidacja, scalenie z istniejącymi shardami, zapis atomowy i aktualizacja manifestu.

    Wpis o kluczu już obecnym w cache jest pomijany (hasz obejmuje cały tekst, więc wektor jest ten sam).
    Zwraca `{'appended': N}`. Przy błędzie żaden plik nie zostaje zmieniony.
    """
    directory = Path(directory)
    require(isinstance(new_entries, list), 'CACHE_ENTRY_INVALID', reason='list')
    if not new_entries:
        return {'appended': 0}
    with cache_lock(lock):
        bootstrap_manifest(directory)
        manifest = load_manifest(directory)
        incoming = {}
        for entry in new_entries:
            validate_entry(entry, manifest)
            incoming.setdefault(entry['k'], entry)
        grouped = {}
        for entry in incoming.values():
            grouped.setdefault(shard_path(entry['t'], entry['k'], manifest['formatVersion']), []).append(entry)
        staged, appended = [], {t: 0 for t in INPUT_TYPES}
        shards = dict(manifest['shards'])
        try:
            for name, fresh in sorted(grouped.items()):
                current = read_shard(directory, manifest, name)[0] if name in manifest['shards'] else []
                known = {e['k'] for e in current}
                added = [e for e in fresh if e['k'] not in known]
                if not added:
                    continue
                combined = sorted(current + added, key=lambda e: e['k'])
                data = ''.join(serialize_entry(e) + '\n' for e in combined).encode('utf-8')
                (directory / name).parent.mkdir(parents=True, exist_ok=True)
                staged.append((stage(directory / name, data), directory / name))
                shards[name] = hashlib.sha256(data).hexdigest()
                appended[SHARD_PATTERN.fullmatch(name).group(2)] += len(added)
            total = sum(appended.values())
            if not total:
                return {'appended': 0}
            updated = dict(manifest, shards=shards,
                           entries={t: manifest['entries'][t] + appended[t] for t in INPUT_TYPES})
            staged.append((stage(directory / MANIFEST_NAME, manifest_text(updated).encode('utf-8')),
                           directory / MANIFEST_NAME))
            # Manifest zamieniany jako ostatni: przerwanie wcześniej daje niezgodność sum, którą wykrywa `check`.
            staged.sort(key=lambda pair: pair[1].name == MANIFEST_NAME)
            commit(staged)
        except BaseException:
            abandon(staged)
            raise
    return {'appended': total}


def prune(directory, keep, *, apply=False, lock=None):
    """Usuwa wpisy spoza zbioru `keep`; bez `apply` tylko liczy. Zwraca `{'removed': N, 'kept': M}`."""
    directory = Path(directory)
    with cache_lock(lock):
        manifest = load_manifest(directory)
        shards, staged, removed_files = dict(manifest['shards']), [], []
        counts = {t: manifest['entries'][t] for t in INPUT_TYPES}
        removed = 0
        try:
            for name in sorted(manifest['shards']):
                entries, _ = read_shard(directory, manifest, name)
                kept = [e for e in entries if e['k'] in keep]
                if len(kept) == len(entries):
                    continue
                removed += len(entries) - len(kept)
                counts[SHARD_PATTERN.fullmatch(name).group(2)] -= len(entries) - len(kept)
                if not apply:
                    continue
                if kept:
                    data = ''.join(serialize_entry(e) + '\n' for e in kept).encode('utf-8')
                    staged.append((stage(directory / name, data), directory / name))
                    shards[name] = hashlib.sha256(data).hexdigest()
                else:
                    shards.pop(name)
                    removed_files.append(directory / name)
            if apply and removed:
                updated = dict(manifest, shards=shards, entries=counts)
                staged.append((stage(directory / MANIFEST_NAME, manifest_text(updated).encode('utf-8')),
                               directory / MANIFEST_NAME))
                staged.sort(key=lambda pair: pair[1].name == MANIFEST_NAME)
                commit(staged, removed_files)
        except BaseException:
            abandon(staged)
            raise
    return {'removed': removed, 'kept': sum(counts.values())}


def counters(report):
    """Liczniki trafień, missów, wywołań dostawcy i dopisań z odpowiedzi workera (nieujemne liczby całkowite)."""
    require(isinstance(report, dict) and set(COUNTER_FIELDS) <= set(report)
            and set(report) <= set(COUNTER_FIELDS) | set(EXTRA_COUNTER_FIELDS), 'CACHE_REPORT_INVALID')
    require(all(is_int(report[name]) and report[name] >= 0 for name in report), 'CACHE_REPORT_INVALID')
    return {name: report[name] for name in (*COUNTER_FIELDS, *EXTRA_COUNTER_FIELDS) if name in report}


def used_keys(response):
    keys = response.get('usedKeys', [])
    require(isinstance(keys, list) and all(isinstance(k, str) and KEY_PATTERN.fullmatch(k) for k in keys),
            'CACHE_REPORT_INVALID')
    return sorted(set(keys))


def absorb(response, directory=None, *, lock=None):
    """Waliduje i dopisuje pola cache z odpowiedzi workera; zwraca raport licznika albo None bez pola `embeddingCache`.

    Wartość `appended` w raporcie pochodzi z hosta (liczba rzeczywiście dopisanych wpisów), nie z workera.
    """
    if not isinstance(response, dict) or 'embeddingCache' not in response:
        return None
    report = counters(response['embeddingCache'])
    new_entries = response.get('newEntries', [])
    require(isinstance(new_entries, list), 'CACHE_REPORT_INVALID')
    report['appended'] = merge(directory or CACHE_DIR, new_entries, lock=lock)['appended']
    return report


def report_line(report):
    """Linia logu seeda: tylko liczby, bez tekstów wydarzeń, wektorów i klucza."""
    if report is None:
        return 'Cache embeddingów: brak danych (starsze event-ai bez cache).'
    return ('Cache embeddingów: trafienia={hits} missy={misses} wywołania Voyage={voyageCalls} '
            'dopisane wpisy={appended}').format(**report)


def record_used(section, keys, *, enrichment_enabled=False, path=None):
    """Zapisuje klucze użyte w ostatnim przebiegu (`documents` z seeda, `queries` z fill-queries) dla `prune`."""
    path = Path(path or USED_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        current = json.loads(path.read_text(encoding='utf-8')) if path.is_file() else {}
    except ValueError:
        current = {}
    current[section] = {'keys': sorted(set(keys)), 'enrichmentEnabled': bool(enrichment_enabled),
                        'at': datetime.now(timezone.utc).isoformat(timespec='seconds')}
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix='.used-')
    with os.fdopen(fd, 'w', encoding='utf-8') as handle:
        json.dump(current, handle, indent=2)
        handle.write('\n')
    os.replace(temp, path)


def read_used(path=None):
    path = Path(path or USED_PATH)
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        raise CacheError('CACHE_USED_KEYS_MISSING') from None
    require(isinstance(value, dict), 'CACHE_USED_KEYS_MISSING')
    return value


# Reguła dat w tekście embeddingu: hasz liczony z pełnego tekstu bez normalizacji musi być taki sam w każdym
# dniu seeda, więc tekst nie może zawierać daty ani godziny. Wyjątek: nazwa dnia tygodnia zgodna z `weekday`
# wydarzenia, bo `weekday` jest stały, a dzień seeda się zmienia tylko o tydzień wprzód.
POLISH_MONTHS = ('stycznia|styczeń|styczniu|lutego|luty|lutym|marca|marzec|marcu|kwietnia|kwiecień|kwietniu|maja|maj|'
                 'maju|czerwca|czerwiec|czerwcu|lipca|lipiec|lipcu|sierpnia|sierpień|sierpniu|września|wrzesień|'
                 'wrześniu|października|październik|październiku|listopada|listopad|listopadzie|grudnia|grudzień|'
                 'grudniu')
ENGLISH_MONTHS = 'january|february|april|june|july|august|september|october|november|december'
AMBIGUOUS_MONTHS = 'may|march'
DATE_TIME_PATTERNS = {
    'DATE_ISO': r'\b\d{4}-\d{1,2}-\d{1,2}\b',
    'DATE_NUMERIC': r'\b\d{1,2}[./]\d{1,2}(?:[./]\d{2,4})?\b',
    'TIME_CLOCK': r'\b\d{1,2}:\d{2}\b',
    'TIME_HOUR': r'\bgodz(?:\.|ina|inie|ine)\s*\d|\b\d{1,2}\s*(?:am|pm)\b',
    'YEAR': r'\b20\d{2}\b',
    'MONTH_NAME': rf'\b(?:{POLISH_MONTHS}|{ENGLISH_MONTHS})\b',
    'MONTH_WITH_DAY': (rf'\b\d{{1,2}}(?:st|nd|rd|th)?\s+(?:{AMBIGUOUS_MONTHS})\b'
                       rf'|\b(?:{AMBIGUOUS_MONTHS})\s+\d{{1,2}}\b'),
}
WEEKDAY_PATTERNS = {
    1: r'poniedzia\w*|monday',
    2: r'wtor\w*|tuesday',
    3: r'śro(?:da|dę|dy|dzie|dą)\b|środow(?:a|e|y|ej|ego|ym|ą)\b|wednesday',
    4: r'czwart\w*|thursday',
    5: r'pi[ąa]t(?:ek|ku|kow\w*)|friday',
    6: r'sobot\w*|saturday',
    7: r'niedziel\w*|sunday',
}


def date_time_problems(text, weekday=None):
    """Kody naruszeń reguły dat w tekście embeddingu (bez cytowania tekstu). Pusta lista = tekst zgodny."""
    problems = [code for code, pattern in DATE_TIME_PATTERNS.items() if re.search(pattern, text, re.IGNORECASE)]
    for number, pattern in WEEKDAY_PATTERNS.items():
        if number != weekday and re.search(rf'\b(?:{pattern})', text, re.IGNORECASE):
            problems.append('WEEKDAY_NOT_MATCHING')
            break
    return problems


def embedding_texts(event, dataset):
    """Teksty wydarzenia, z których event-ai składa tekst embeddingu (tytuły, opisy, miejsce, adres, miasto)."""
    city = dataset['cities'][event['city']]
    return [event['title']['pl'], event['title']['en'], event['description']['pl'], event['description']['en'],
            event['venue'], event['address'], city['pl'], city['en']]
