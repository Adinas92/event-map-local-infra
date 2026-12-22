"""Atrapy kontraktu event-ai (cache wektorów) i stacku dla testów seeda bez Dockera, Qdrant i Voyage.

`install()` wstrzykuje do `sys.modules` zamienniki modułów `app.*`, których używa worker seeda, w kształcie
kontraktu P-1: `CachedEmbeddings` z `stats().counts()`, `drain_new_entries()` i `EmbeddingCacheMissError`
(dostawca `embeddings-cache`). Wektory pochodzą z haszu tekstu, więc są deterministyczne i znormalizowane.
"""
import base64
import hashlib
import io
import json
import math
import re
import signal
import struct
import sys
import types
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from unittest import mock

LIB = Path(__file__).resolve().parents[1] / 'lib'
sys.path.insert(0, str(LIB))
import embeddings_cache as ec  # noqa: E402

DIMENSION = ec.DIMENSION
MODEL = ec.MODEL


class EmbeddingsProviderError(RuntimeError):
    def __init__(self, provider, reason, *, status_code=None, attempts=1):
        self.provider, self.reason, self.attempts = provider, reason, attempts
        super().__init__(f'{provider} embeddings failed: {reason}')


class EmbeddingCacheMissError(EmbeddingsProviderError):
    def __init__(self, input_type, misses):
        self.input_type, self.misses = input_type, misses
        super().__init__('embeddings-cache', f'cache miss (input_type={input_type}, misses={misses})')


def strip_contact_details(text):
    text = re.sub(r'[\w.+-]+@[\w-]+\.[\w.-]+', '', text)
    return re.sub(r'\+?\d[\d ()-]{7,}\d', '', text).strip()


def fake_vector(text, dimension=DIMENSION):
    """Deterministyczny wektor L2-znormalizowany (float32) z haszu tekstu."""
    seed = hashlib.sha256(text.encode('utf-8')).digest()
    raw = [((seed[i % 32] + i * 7) % 255) - 127 or 1 for i in range(dimension)]
    norm = math.sqrt(sum(v * v for v in raw))
    return list(struct.unpack(f'<{dimension}f', struct.pack(f'<{dimension}f', *[v / norm for v in raw])))


class RecordingVoyage:
    """Atrapa Voyage: zapisuje otrzymane teksty (tylko w teście) i zlicza wywołania."""

    def __init__(self, fail_on_call=None):
        self.calls, self.texts, self.fail_on_call = 0, [], fail_on_call

    def get_dimension(self):
        return DIMENSION

    def _call(self, texts):
        self.calls += 1
        if self.fail_on_call is not None and self.calls >= self.fail_on_call:
            raise EmbeddingsProviderError('voyage', 'status=429')
        self.texts.extend(texts)
        return [fake_vector(t) for t in texts]

    def embed_batch(self, texts):
        return self._call(texts)

    embed_batch_in_turn = embed_batch

    def embed_query(self, text):
        return self._call([text])[0]


class ExplodingHttp:
    """Atrapa klienta HTTP: każde wywołanie jest błędem (brak sieci i klucza)."""

    def __init__(self):
        self.requests = 0

    def post(self, *args, **kwargs):
        self.requests += 1
        raise AssertionError('wywołanie HTTP do dostawcy w teście bez sieci')


class HttpVoyage:
    """Adapter Voyage nad klientem HTTP: bez wpisów w cache każdy tekst oznacza żądanie HTTP."""

    def __init__(self, http):
        self.http = http

    def get_dimension(self):
        return DIMENSION

    def embed_batch(self, texts):
        self.http.post('https://api.voyageai.com/v1/embeddings', json={'input': texts})

    embed_batch_in_turn = embed_batch

    def embed_query(self, text):
        self.http.post('https://api.voyageai.com/v1/embeddings', json={'input': [text]})


@dataclass
class CacheStats:
    hits: int = 0
    misses: int = 0
    inner_calls: int = 0
    appended: int = 0
    used_keys: set = field(default_factory=set)

    def counts(self):
        return {'hits': self.hits, 'misses': self.misses, 'innerCalls': self.inner_calls, 'appended': self.appended}


class Store:
    """Odczyt cache z katalogu przez bibliotekę hosta (tylko w testach); suma shardów nie jest sprawdzana, jak w event-ai."""

    def __init__(self, directory):
        self.directory = Path(directory)
        self.manifest = ec.load_manifest(directory)
        self.vectors = {}
        for name in self.manifest['shards']:
            entries, _ = ec.read_shard(directory, self.manifest, name, verify=False)
            for entry in entries:
                self.vectors[entry['k']] = list(struct.unpack(f'<{DIMENSION}f', base64.b64decode(entry['v'])))

    def get(self, key, input_type=None):
        return self.vectors.get(key)


class CachedEmbeddings:
    def __init__(self, store, model, dimension, inner=None, record_new=False):
        self.store, self.model, self.dimension, self.inner, self.record_new = store, model, dimension, inner, record_new
        self._stats, self._pending, self._session = CacheStats(), [], {}

    def stats(self):
        return CacheStats(self._stats.hits, self._stats.misses, self._stats.inner_calls, self._stats.appended,
                          set(self._stats.used_keys))

    def get_dimension(self):
        return self.dimension

    def drain_new_entries(self):
        pending, self._pending = self._pending, []
        return sorted(pending, key=lambda e: (e['t'], e['k']))

    def embed(self, text):
        return self._resolve([strip_contact_details(text)], 'query')[0]

    embed_query = embed

    def embed_batch(self, texts):
        return self._resolve([strip_contact_details(t) for t in texts], 'document')

    embed_documents = embed_batch_in_turn = embed_batch

    def _resolve(self, texts, input_type):
        keys = [ec.cache_key(self.model, self.dimension, input_type, t) for t in texts]
        found = {k: self._session.get(k) or self.store.get(k, input_type) for k in keys}
        missing = {k: t for k, t in zip(keys, texts) if found[k] is None}
        self._stats.hits += sum(found[k] is not None for k in keys)
        self._stats.misses += len(missing)
        if missing:
            if self.inner is None:
                raise EmbeddingCacheMissError(input_type, len(missing))
            fresh = ([self.inner.embed_query(t) for t in missing.values()] if input_type == 'query'
                     else self.inner.embed_batch(list(missing.values())))
            self._stats.inner_calls += 1
            for key, vector in zip(missing, fresh):
                found[key] = vector
                if self.record_new:
                    self._session[key] = vector
                    self._pending.append({'k': key, 'm': self.model, 'd': self.dimension, 't': input_type,
                                          'f': ec.FORMAT_VERSION, 'v': ec.encode_vector(vector)})
                    self._stats.appended += 1
        self._stats.used_keys.update(keys)
        return [found[k] for k in keys]


class FakePoint:
    def __init__(self, ident, payload):
        self.id, self.payload = ident, payload


class FakeQdrant:
    def __init__(self):
        self.points = {}
        self.upserts = 0

    def retrieve(self, collection_name, ids, with_payload, with_vectors):
        return [FakePoint(i, self.points[i][1]) for i in ids if i in self.points]

    def upsert(self, collection_name, wait, points):
        for point in points:
            self.upserts += 1
            self.points[str(point.id)] = (list(point.vector), point.payload)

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
        matching = [payload for _, payload in self.points.values() if all(passes(payload, c) for c in count_filter.must)]
        return types.SimpleNamespace(count=len(matching))


def price_rule(access, minimum=None, maximum=None, currency=None):
    """Uproszczona reguła `price_interval_pln` z event-ai (obraz z prefiltrem ceny): FREE 0..0, PAID jego przedział."""
    if access == 'FREE':
        return 0.0, 0.0
    if access == 'PAID' and minimum is not None and currency in (None, 'PLN'):
        return float(minimum), float(max(minimum, maximum if maximum is not None else minimum))
    return None


class FakeService:
    """EventService z dwoma punktami na wydarzenie (główny i destylat), jak krótkie wydarzenie w event-ai."""

    def __init__(self, database, store, embeddings, enrichment=None):
        self.store, self.embeddings = store, embeddings
        self.chunking_service = types.SimpleNamespace(
            planned_point_ids=lambda event_id, *args, **kwargs: [event_id, f'{event_id}#1'])

    _build_bilingual_title = staticmethod(lambda event: f'{event.name_pl} / {event.name_en}')
    _build_bilingual_description = staticmethod(lambda event: f'{event.description_pl} / {event.description_en}')

    def index_event(self, event_id, event):
        title, description = self._build_bilingual_title(event), self._build_bilingual_description(event)
        main = f'{title} {description} {event.venue}'.strip()
        distillate = f'{title}. {event.city}'
        vectors = self.embeddings.embed_batch([main, distillate])
        payload = {'event_id': event_id, 'event_date': event.event_date.isoformat(), 'city': event.city}
        self.store.upsert(event_id, vectors[0], payload)
        self.store.upsert(f'{event_id}#1', vectors[1], payload)


class Harness:
    """Worker seeda (prawdziwy kod z lib/) nad atrapami; `engine` podstawia się pod `synthetic_seed.tool`."""

    def __init__(self, case, *, voyage=None, cache_only=False, key=True):
        import synthetic_seed as seed
        self.seed, self.qdrant, self.voyage = seed, FakeQdrant(), voyage
        self.cache_only, self.key = cache_only, key
        self.legacy = False
        self.sql = []
        models = types.ModuleType('qdrant_client.models')
        models.PointStruct = lambda id, vector, payload: types.SimpleNamespace(id=id, vector=vector, payload=payload)
        models.Filter = lambda must: types.SimpleNamespace(must=must)
        models.FieldCondition = lambda key, match=None, range=None: types.SimpleNamespace(key=key, match=match, range=range)
        models.MatchValue = lambda value: types.SimpleNamespace(value=value)
        models.Range = lambda gte=None: types.SimpleNamespace(gte=gte)
        chunking = types.ModuleType('app.core.usecase.chunking_service')
        chunking.build_chunk_point_id = lambda event_id, index: f'{event_id}#{index}'
        base = types.ModuleType('fixture_index_worker')
        base.WorkerError = type('WorkerError', (Exception,), {})
        base.NoDatabase = object
        base.connect_existing_collection = lambda: (self.qdrant, self.settings())
        base.projection_target = lambda settings: {'qdrantTarget': 'http://qdrant:6333', 'collection': 'events'}
        cached = types.ModuleType('app.adapters.embeddings.cached_embeddings')
        cached.build_cached_embeddings = self.build_cached
        modules = {
            'qdrant_client': types.ModuleType('qdrant_client'), 'qdrant_client.models': models,
            'app': types.ModuleType('app'), 'app.core': types.ModuleType('app.core'),
            'app.core.usecase': types.ModuleType('app.core.usecase'),
            'app.core.usecase.chunking_service': chunking, 'fixture_index_worker': base,
            'app.adapters': types.ModuleType('app.adapters'),
            'app.adapters.embeddings': types.ModuleType('app.adapters.embeddings'),
            'app.adapters.embeddings.cached_embeddings': cached,
            'app.config': types.ModuleType('app.config'),
            'app.config.embeddings_provider': types.SimpleNamespace(
                embeddings_model_id=lambda s: 'voyage/' + MODEL,
                build_embeddings_factory=lambda s: (lambda: types.SimpleNamespace(
                    get_dimension=lambda: DIMENSION, embed_batch=lambda texts: [fake_vector(t) for t in texts]))),
            'app.core.usecase.event_service': types.SimpleNamespace(EventService=FakeService),
            'app.core.domain': types.SimpleNamespace(Event=lambda **kw: types.SimpleNamespace(**kw),
                                                     EventSource=types.SimpleNamespace(MANUAL='manual')),
            'app.core.domain.price_interval': types.SimpleNamespace(price_interval_pln=price_rule),
        }
        saved = {k: sys.modules.get(k) for k in modules}
        sys.modules.update(modules)
        case.addCleanup(self.restore, saved)
        patches = [mock.patch.object(seed, 'container', lambda engine, project, service, health: service),
                   mock.patch.object(seed, 'check_schema', lambda engine, pg: None),
                   mock.patch.object(seed, 'psql', self.psql),
                   mock.patch.object(seed.so, 'counts_ok', lambda counts, plan: True),
                   mock.patch.object(seed, 'tool', self.tool)]
        for patch in patches:
            patch.start()
            case.addCleanup(patch.stop)
        source = (LIB / 'synthetic_seed_worker.py').read_text().replace('\nmain()\n', '\n')
        self.worker = types.ModuleType('synthetic_seed_worker')
        exec(compile(source, 'synthetic_seed_worker', 'exec'), self.worker.__dict__)

    @staticmethod
    def restore(saved):
        import logging
        logging.disable(logging.NOTSET)
        for key, value in saved.items():
            if value is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = value

    def settings(self):
        return types.SimpleNamespace(qdrant_collection_events='events', qdrant_vector_size=DIMENSION,
                                     index_enrichment_enabled=False, llm_provider='scripted')

    def build_cached(self, settings, *, directory, record_new):
        inner = None if self.cache_only or not self.key else self.voyage
        self.directory, self.record_new = directory, record_new
        # Kontener widzi katalog pod `directory`; w teście ten sam katalog to cache hosta.
        return CachedEmbeddings(Store(ec.CACHE_DIR), MODEL, DIMENSION, inner=inner, record_new=record_new)

    def psql(self, engine, pg, sql, timeout=120):
        if sql.startswith('SELECT uuid'):
            return ''
        self.sql.append(sql)
        count = sql.count('INSERT INTO events (')
        occurrences = sql.count('INSERT INTO event_occurrences (')
        return json.dumps({'published': count, 'distinct': count, 'rows': count, 'hidden': 0, 'occurrences': occurrences})

    def tool(self, args, *, payload=None, timeout=60, env=None, max_bytes=None, ok_codes=(0,)):
        """`docker exec ... python -c <worker>`: uruchamia worker z lib/ na atrapach i zwraca jego stdout."""
        assert 'python' in args
        stdin, stdout = io.StringIO(payload), io.StringIO()
        with mock.patch.object(sys, 'stdin', stdin), mock.patch.object(sys, 'stdout', stdout), \
                mock.patch.object(signal, 'signal'), mock.patch.object(signal, 'alarm'):
            self.worker.main()
        return stdout.getvalue()

    def events_sql_starts(self):
        """start_date z SQL (UPDATE events) per UUID wydarzenia, z ostatniego wywołania seeda."""
        starts = {}
        for line in self.sql[-1].splitlines():
            if line.startswith('UPDATE events SET ') and 'start_date = ' in line:
                start = re.search(r"start_date = '([^']+)'", line).group(1)
                uuid = re.search(r"WHERE uuid = '([0-9a-f-]+)'::uuid;$", line).group(1)
                starts[uuid] = start
        return starts


def parse_iso_local(value):
    return datetime.fromisoformat(value).replace(tzinfo=None).isoformat(timespec='minutes')
