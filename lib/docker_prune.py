"""Higiena obrazów i build cache Dockera dla lokalnych stacków Event Map.

Polecenie `make docker-prune` domyślnie tylko pokazuje, co usunęłoby. Usuwa dopiero
z `CONFIRM=yes`, i to wyłącznie zasoby wypisane w podglądzie.

Obraz jest usuwany tylko wtedy, gdy spełnia wszystkie warunki naraz:
- zbudował go Compose: etykiety `com.docker.compose.project` i `.service`, projekt
  `event-map-*`, a każdy tag obrazu to dokładnie `<projekt>-<usługa>:<tag>`;
- nie ma żadnego innego tagu (współdzielone tagi, np. `localhost/event-map/*`, są nietykalne);
- nie używa go żaden kontener, także zatrzymany;
- jest starszy niż próg wieku (poza trybem `--project`, który sprząta własne obrazy zadania).

Usuwanie nigdy nie używa `--force`: gdy obraz zacznie być używany w trakcie, Docker odmówi.
Build cache to zasób wspólny: przycinany jest tylko cache nieużywany od co najmniej progu.
"""
import argparse
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone

PROJECT_PATTERN = re.compile(r'^event-map-[a-z0-9][a-z0-9_-]*$')
LABEL_PROJECT = 'com.docker.compose.project'
LABEL_SERVICE = 'com.docker.compose.service'
DEFAULT_MIN_AGE_HOURS = '24'
MAX_AGE_HOURS = 8760
IGNORED_CACHE_TYPES = {'internal', 'frontend'}
INSPECT_CHUNK = 50
TIME_PATTERN = re.compile(r'^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(\.\d+)?\s*(Z|[+-]\d{2}:?\d{2})?')
SIZE_PATTERN = re.compile(r'^\s*([0-9]*\.?[0-9]+)\s*([kKMGT]?)i?B\s*$')
SIZE_UNITS = {'': 1, 'k': 1000, 'K': 1000, 'M': 1000 ** 2, 'G': 1000 ** 3, 'T': 1000 ** 4}


class UsageError(Exception):
    """Błędne wywołanie albo brak dostępu do silnika; kończy się kodem 2 bez usuwania."""


def default_runner(args):
    try:
        done = subprocess.run(args, capture_output=True, text=True, check=False)
    except FileNotFoundError:
        return 127, '', f'{args[0]}: nie znaleziono polecenia'
    return done.returncode, done.stdout, done.stderr


class Engine:
    def __init__(self, name, runner):
        self.name, self.runner = name, runner

    def call(self, *args):
        code, out, err = self.runner([self.name, *args])
        if code != 0:
            raise UsageError(f"{self.name} {' '.join(args[:2])}: {_first_line(err) or f'kod {code}'}")
        return out

    def try_call(self, *args):
        code, out, err = self.runner([self.name, *args])
        return code, out, err


def _first_line(text):
    for line in (text or '').splitlines():
        if line.strip():
            return line.strip()[:200]
    return ''


def parse_time(value):
    """Czas z Dockera (RFC 3339 albo zapis Go z `UTC`); brak lub wartość zerowa daje None."""
    match = TIME_PATTERN.match(value or '')
    if not match:
        return None
    day, clock, fraction, zone = match.groups()
    stamp = datetime.fromisoformat(f'{day}T{clock}{(fraction or "")[:7]}')
    if zone and zone != 'Z':
        zone = zone if ':' in zone else f'{zone[:3]}:{zone[3:]}'
        offset = timedelta(hours=int(zone[1:3]), minutes=int(zone[4:6]))
        stamp = stamp.replace(tzinfo=timezone(offset if zone[0] == '+' else -offset))
    else:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp if stamp.year >= 1970 else None


def parse_size(value):
    if isinstance(value, (int, float)):
        return int(value)
    match = SIZE_PATTERN.match(str(value or ''))
    return int(float(match.group(1)) * SIZE_UNITS[match.group(2)]) if match else 0


def human_size(size):
    for unit, factor in (('GB', 1000 ** 3), ('MB', 1000 ** 2), ('kB', 1000)):
        if size >= factor:
            return f'{size / factor:.2f}'.rstrip('0').rstrip('.') + unit
    return f'{size}B'


def validate_hours(raw):
    text = str(raw).strip()
    if not re.fullmatch(r'[0-9]{1,5}', text) or not 1 <= int(text) <= MAX_AGE_HOURS:
        raise UsageError(f'Odmowa: MIN_AGE_HOURS musi być całkowitą liczbą godzin od 1 do {MAX_AGE_HOURS}, jest: {text[:40]!r}.')
    return int(text)


def _inspect_all(engine, kind, ids):
    """Inspekcja partiami; obiekt, który zniknął między listą a inspekcją, jest pomijany."""
    items = []
    for start in range(0, len(ids), INSPECT_CHUNK):
        chunk = ids[start:start + INSPECT_CHUNK]
        code, out, _ = engine.try_call(kind, 'inspect', *chunk)
        if code == 0:
            items.extend(json.loads(out) or [])
            continue
        for ident in chunk:
            code, out, err = engine.try_call(kind, 'inspect', ident)
            if code == 0:
                items.extend(json.loads(out) or [])
            elif 'No such' not in err:
                raise UsageError(f"{engine.name} {kind} inspect: {_first_line(err) or f'kod {code}'}")
    return items


def _ids(output):
    return list(dict.fromkeys(line.strip() for line in output.splitlines() if line.strip()))


def read_images(engine):
    ids = _ids(engine.call('image', 'ls', '-q', '--no-trunc'))
    return _inspect_all(engine, 'image', ids)


def read_containers(engine):
    """Obrazy używane przez kontenery: pełne ID, odwołania z konfiguracji i nazwy kontenerów."""
    ids = _ids(engine.call('container', 'ls', '-a', '-q', '--no-trunc'))
    used_ids, used_refs = {}, {}
    for container in _inspect_all(engine, 'container', ids):
        name = (container.get('Name') or '').lstrip('/')
        used_ids.setdefault(container.get('Image') or '', []).append(name)
        configured = (container.get('Config') or {}).get('Image') or ''
        if configured:
            used_refs.setdefault(configured, []).append(name)
    return used_ids, used_refs


def _normalized(ref):
    last = ref.rsplit('/', 1)[-1]
    return ref if ':' in last or '@' in ref else f'{ref}:latest'


def containers_using(image, used_ids, used_refs):
    names = list(used_ids.get(image.get('Id') or '', []))
    tags = {_normalized(tag) for tag in image.get('RepoTags') or []}
    short = (image.get('Id') or '').removeprefix('sha256:')
    for configured, owners in used_refs.items():
        by_tag = _normalized(configured) in tags
        by_id = bool(re.fullmatch(r'(sha256:)?[0-9a-f]{12,64}', configured)) and short.startswith(configured.removeprefix('sha256:'))
        if by_tag or by_id:
            names.extend(owners)
    return sorted(set(names))


def classify_image(image, used_ids, used_refs, now, min_age_hours, project):
    """Zwraca ('candidate', dane), ('skip', ref, powód) albo None, gdy obraz nie jest rozważany."""
    tags = [tag for tag in image.get('RepoTags') or [] if tag and '<none>' not in tag]
    labels = (image.get('Config') or {}).get('Labels') or {}
    owner, service = labels.get(LABEL_PROJECT) or '', labels.get(LABEL_SERVICE) or ''
    if not tags or not PROJECT_PATTERN.match(owner) or not service:
        return None
    if project and owner != project:
        return None
    expected = f'{owner}-{service}'
    repositories = {tag.rsplit(':', 1)[0] for tag in tags}
    if expected not in repositories:
        return None
    label = ', '.join(tags)
    foreign = sorted(tag for tag in tags if tag.rsplit(':', 1)[0] != expected)
    if foreign:
        return ('skip', label, f'ma tag spoza projektu ({", ".join(foreign)})')
    users = containers_using(image, used_ids, used_refs)
    if users:
        return ('skip', label, f'używany przez kontener ({", ".join(users[:3])}{", ..." if len(users) > 3 else ""})')
    age_hours = None
    if not project:
        stamps = [stamp for stamp in (parse_time(image.get('Created')),
                                      parse_time((image.get('Metadata') or {}).get('LastTagTime'))) if stamp]
        if not stamps:
            return ('skip', label, 'nieznany wiek')
        age_hours = int((now - max(stamps)).total_seconds() // 3600)
        if age_hours < min_age_hours:
            return ('skip', label, f'młodszy niż próg ({age_hours} h)')
    return ('candidate', {'tags': tags, 'full_id': image.get('Id') or '',
                          'id': (image.get('Id') or '').removeprefix('sha256:')[:12],
                          'size': int(image.get('Size') or 0), 'age_hours': age_hours})


def still_planned(engine, item):
    """Tuż przed usunięciem: każdy tag nadal wskazuje obraz z planu (build mógł go przenieść)."""
    for tag in item['tags']:
        code, out, _ = engine.try_call('image', 'inspect', '--format', '{{.Id}}', tag)
        if code != 0 or out.strip() != item['full_id']:
            return False
    return True


def plan_images(engine, now, min_age_hours, project):
    used_ids, used_refs = read_containers(engine)
    candidates, skipped = [], []
    for image in read_images(engine):
        verdict = classify_image(image, used_ids, used_refs, now, min_age_hours, project)
        if verdict is None:
            continue
        (candidates if verdict[0] == 'candidate' else skipped).append(verdict[1] if verdict[0] == 'candidate' else verdict[1:])
    candidates.sort(key=lambda item: item['tags'][0])
    skipped.sort()
    return candidates, skipped


def plan_cache(engine, now, min_age_hours):
    """Szacunek: nieużywany cache starszy niż próg; docker nie ma podglądu dla `builder prune`."""
    report = json.loads(engine.call('system', 'df', '-v', '--format', 'json'))
    entries = size = 0
    for record in report.get('BuildCache') or []:
        if str(record.get('InUse')).lower() == 'true':
            continue
        if (record.get('CacheType') or record.get('Type') or '') in IGNORED_CACHE_TYPES:
            continue
        used = parse_time(record.get('LastUsedAt')) or parse_time(record.get('CreatedAt'))
        if used is None or (now - used).total_seconds() < min_age_hours * 3600:
            continue
        entries += 1
        size += parse_size(record.get('Size'))
    return entries, size


def build_parser():
    parser = argparse.ArgumentParser(prog='docker-prune', description=__doc__.split('\n\n')[0])
    parser.add_argument('--engine', default='docker')
    parser.add_argument('--min-age-hours', default=DEFAULT_MIN_AGE_HOURS)
    parser.add_argument('--project', default='')
    parser.add_argument('--cache-only', action='store_true')
    parser.add_argument('--confirm', action='store_true')
    return parser


def run(argv, runner, now, say):
    args = build_parser().parse_args(argv)
    min_age = validate_hours(args.min_age_hours)
    project = args.project.strip()
    if project and not PROJECT_PATTERN.match(project):
        raise UsageError(f'Odmowa: PROJECT musi mieć postać event-map-<nazwa> (małe litery, cyfry, - i _), jest: {project[:60]!r}.')
    if project and args.cache_only:
        raise UsageError('Odmowa: PROJECT i CACHE_ONLY wykluczają się; PROJECT sprząta obrazy jednego projektu, CACHE_ONLY tylko cache.')
    if args.engine != 'docker':
        raise UsageError('BLOCKED: make docker-prune obsługuje tylko CONTAINER_ENGINE=docker.')
    engine = Engine(args.engine, runner)
    engine.call('version', '--format', '{{.Server.Version}}')

    with_images, with_cache = not args.cache_only, not project
    candidates, skipped = plan_images(engine, now, min_age, project) if with_images else ([], [])
    cache_entries, cache_size = plan_cache(engine, now, min_age) if with_cache else (0, 0)

    scope = [f'obrazy projektu {project} bez kontenera (bez progu wieku)'] if project else []
    if with_images and not project:
        scope.append(f'obrazy projektów event-map-* bez kontenera, starsze niż {min_age} h')
    if with_cache:
        scope.append(f'build cache nieużywany od co najmniej {min_age} h')
    say(('Usuwam' if args.confirm else 'Podgląd (nic nie zostanie usunięte bez CONFIRM=yes)') + ': ' + '; '.join(scope) + '.')
    if with_images:
        say(f'\nObrazy do usunięcia ({len(candidates)}, razem {human_size(sum(item["size"] for item in candidates))}):')
        for item in candidates:
            age = '' if item['age_hours'] is None else f', wiek {item["age_hours"]} h'
            say(f'  {", ".join(item["tags"])}  {item["id"]}  {human_size(item["size"])}{age}')
        if skipped:
            say(f'\nPominięte obrazy projektów ({len(skipped)}):')
            for label, reason in skipped:
                say(f'  {label}: {reason}')
    if with_cache:
        say(f'\nBuild cache do usunięcia (szacunek, docker nie ma podglądu): {cache_entries} wpisów, {human_size(cache_size)}.')
    if not args.confirm:
        say('\nNic nie usunięto. Aby usunąć wypisane zasoby: dodaj CONFIRM=yes.')
        return 0

    failures = 0
    for item in candidates:
        label = ', '.join(item['tags'])
        if not still_planned(engine, item):
            say(f'pominięto: {label}: tag wskazuje już inny obraz albo zniknął (zmiana w trakcie)')
            continue
        # Jeden tag: usuwanie po pełnym ID, więc przeniesiony w międzyczasie tag nie zabierze nowego obrazu.
        target = [item['full_id']] if len(item['tags']) == 1 else item['tags']
        code, _, err = engine.try_call('image', 'rm', *target)
        if code == 0:
            say(f'usunięto: {label}')
        else:
            failures += 1
            say(f'BŁĄD: {label}: {_first_line(err) or f"kod {code}"}')
    if with_cache and cache_entries:
        code, out, err = engine.try_call('builder', 'prune', '--force', '--filter', f'until={min_age}h')
        if code == 0:
            say(f'build cache: {_first_line(out.splitlines()[-1] if out.strip() else "") or "przycięty"}')
        else:
            failures += 1
            say(f'BŁĄD: build cache: {_first_line(err) or f"kod {code}"}')
    return 1 if failures else 0


def main(argv=None, runner=None, now=None, out=None):
    say = out or print
    try:
        return run(sys.argv[1:] if argv is None else argv, runner or default_runner,
                   now or datetime.now(timezone.utc), say)
    except UsageError as error:
        print(str(error), file=sys.stderr)
        return 2
    except (ValueError, KeyError, TypeError, AttributeError) as error:  # JSONDecodeError to ValueError
        print(f'BLOCKED: nieoczekiwana odpowiedź silnika ({type(error).__name__}); nic nie usunięto.', file=sys.stderr)
        return 2
