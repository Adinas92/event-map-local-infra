"""Worker w kontenerze event-ai: indeks Qdrant syntetycznego zestawu.

Używa `EventService.index_event` i embeddingów przez cache wektorów (`cached_embeddings` w event-ai;
kontrakt w docs/synthetic-events.md): trafienia z cache, a braki z dostawcą Voyage tylko wtedy, gdy tryb
cache-only jest wyłączony i jest klucz. Nie łączy się z bazą, nie tworzy kolekcji, zapisuje tylko punkty z markerem
`synthetic_seed`. Punkty są najpierw zbierane w pamięci i zapisywane dopiero po policzeniu wszystkich embeddingów,
więc brak wpisu w cache nie zostawia częściowego indeksu. Katalog cache jest zamontowany tylko do odczytu: nowe wpisy
worker zwraca hostowi (`newEntries`), który jako jedyny je zapisuje.
Funkcje `connect_existing_collection`, `projection_target` i `WorkerError`
pochodzą z `fixture_index_worker`, wstrzykniętego przez hosta.
"""
import contextlib
import json
import logging
import math
import os
import signal
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

MAX_CHUNKS = 64
DATASET_FAMILY_PREFIX = 'synthetic-events-v'
CACHE_DIRECTORY = '/run/embeddings-cache'
CACHE_MODULE = 'app.adapters.embeddings.cached_embeddings'
CACHE_PROVIDER = 'embeddings-cache'
PRICE_MODULE = 'app.core.domain.price_interval'
_base = sys.modules['fixture_index_worker']
WorkerError, NoDatabase = _base.WorkerError, _base.NoDatabase
# Embeddingi bieżącego przebiegu: po błędzie `main` dołącza do wyniku liczniki i wpisy już opłacone u dostawcy.
_run = {}


class EmbeddingCacheMiss(WorkerError):
    """Brak wpisu w cache bez dostawcy: wynik niesie liczniki (`report`), bez żadnego tekstu."""

    def __init__(self, report):
        super().__init__('EMBEDDING_CACHE_MISS')
        self.report = report


def price_interval_rule():
    """Reguła `price_interval_pln` z event-ai (ta sama, której używa projekcja i prefiltr ceny, EM-468) albo None.

    Starsze event-ai bez modułu nie ma prefiltra ceny, więc seed nie zapisuje wtedy pól ceny (jak dotąd).
    """
    try:
        from app.core.domain.price_interval import price_interval_pln
    except ModuleNotFoundError as error:
        if not error.name or not (PRICE_MODULE == error.name or PRICE_MODULE.startswith(error.name + '.')):
            raise
        return None
    return price_interval_pln


def item_price_interval(rule, item):
    """Przedział `(price_min, price_max)` w PLN wydarzenia zestawu albo None (UNKNOWN, brak ceny)."""
    price = item.get('price') or {}
    return rule(item.get('access'), price.get('min'), price.get('max'), price.get('currency'))


def domain_event(item, timezone):
    from app.core.domain import Event, EventSource
    return Event(
        url=f"urn:event-map:synthetic:{item['key']}", name=item['titlePl'], name_pl=item['titlePl'],
        name_en=item['titleEn'], description_pl=item['descriptionPl'], description_en=item['descriptionEn'],
        venue=item['venue'], address=item['address'], latitude=float(item['latitude']),
        longitude=float(item['longitude']), city=item['city'], city_slug=item['citySlug'],
        event_date=datetime.fromisoformat(item['start']).replace(tzinfo=ZoneInfo(timezone)),
        source=EventSource.MANUAL,
    )


class SyntheticStore:
    """Upsert i usuwanie wyłącznie punktów z markerem tego zestawu i własnym event_id."""

    def __init__(self, client, collection, marker, staged=False):
        self.client, self.collection, self.marker = client, collection, marker
        self.written = []
        self.written_by_event = {}
        # staged: zapisy i usunięcia czekają w pamięci do `commit` (po policzeniu wszystkich embeddingów).
        self.staged = staged
        self.pending_points, self.pending_deletes = [], []
        # event_id -> (price_min, price_max): `EventService.index_event` (ingest legacy) nie zapisuje pól ceny, więc
        # seed dopisuje je do każdego punktu wydarzenia, jak projekcja NTY (inaczej prefiltr ceny nie zwraca punktów seeda).
        self.price_intervals = {}

    def owned(self, ids, event_id):
        if not ids:
            return set()
        records = self.client.retrieve(collection_name=self.collection, ids=list(ids), with_payload=True,
                                       with_vectors=False)
        for record in records:
            payload = record.payload or {}
            marker = payload.get('synthetic_seed') or {}
            # Każda wersja zestawu jest własnością seeda; obce punkty blokują zapis.
            if (payload.get('event_id') != event_id
                    or not str(marker.get('datasetId', '')).startswith(DATASET_FAMILY_PREFIX)):
                raise WorkerError('POINT_OWNERSHIP_CONFLICT')
        return {str(record.id) for record in records}

    def upsert(self, point_id, vector, payload):
        if (payload.get('event_id') is None or not vector
                or not all(isinstance(n, (int, float)) and math.isfinite(n) for n in vector)):
            raise WorkerError('POINT_WRITE_INVALID')
        self.owned([point_id], payload['event_id'])
        # `EventService` zapisuje punkty ingestu legacy jako INACTIVE (ADR 0008, właściciel wydarzenia publikuje je
        # kanałem projekcji). Seed jest właścicielem własnych syntetycznych punktów, a filtr widoczności w event-ai
        # jest stały, więc wymuszamy ACTIVE niezależnie od wartości z `EventService`.
        full = dict(payload, visibility='ACTIVE', synthetic_seed=self.marker)
        # Filtr zaznaczonego obszaru mapy w event-ai czyta geo-pole `location` ({lat, lon}), które zapisuje kanał projekcji;
        # ingest legacy zapisuje tylko `latitude` i `longitude`, więc seed uzupełnia `location` z tych współrzędnych.
        if 'location' not in full and full.get('latitude') is not None and full.get('longitude') is not None:
            full['location'] = {'lat': full['latitude'], 'lon': full['longitude']}
        interval = self.price_intervals.get(payload['event_id'])
        if interval is not None:
            full['price_min'], full['price_max'] = interval
        if self.staged:
            self.pending_points.append((point_id, list(vector), full))
        else:
            self.write_point(point_id, vector, full)
        self.written.append(point_id)
        self.written_by_event.setdefault(payload['event_id'], []).append(point_id)

    def write_point(self, point_id, vector, payload):
        from qdrant_client.models import PointStruct
        self.client.upsert(collection_name=self.collection, wait=True,
                           points=[PointStruct(id=point_id, vector=vector, payload=payload)])

    def commit(self):
        """Zapisuje zebrane punkty, potem usuwa nieaktualne własne punkty (kolejność jak bez zbierania)."""
        for point_id, vector, payload in self.pending_points:
            self.write_point(point_id, vector, payload)
        for ids in self.pending_deletes:
            self.client.delete(collection_name=self.collection, points_selector=ids, wait=True)
        self.pending_points, self.pending_deletes = [], []

    def priced_points_written(self):
        """Liczba punktów zapisanych (zebranych albo już w Qdrant) z polami ceny, do kontroli po `commit`."""
        return sum(len(points) for event_id, points in self.written_by_event.items()
                   if self.price_intervals.get(event_id) is not None)

    def count_priced_points(self):
        """Punkty tego zestawu z polem `price_min` w Qdrant (to samo, co widzi prefiltr ceny w event-ai)."""
        from qdrant_client.models import FieldCondition, Filter, MatchValue, Range
        return self.client.count(
            collection_name=self.collection, exact=True,
            count_filter=Filter(must=[FieldCondition(key='synthetic_seed.datasetId',
                                                     match=MatchValue(value=self.marker['datasetId'])),
                                      FieldCondition(key='price_min', range=Range(gte=0))])).count

    def get_event_points_by_chunk_type(self, event_id, chunk_types):
        """Zapisane fragmenty wzbogacenia zdarzenia (z wektorami), by ponowny seed nie wołał modelu bez potrzeby."""
        from app.ports.vector_store import StoredPoint
        from qdrant_client.models import FieldCondition, Filter, MatchAny, MatchValue
        found, _ = self.client.scroll(
            collection_name=self.collection, limit=64, with_payload=True, with_vectors=True,
            scroll_filter=Filter(must=[FieldCondition(key='event_id', match=MatchValue(value=event_id)),
                                       FieldCondition(key='chunk_type', match=MatchAny(any=list(chunk_types)))]))
        return [StoredPoint(str(point.id), [float(v) for v in point.vector], dict(point.payload or {}))
                for point in found if isinstance(point.vector, list) and point.vector]

    def delete(self, ids, event_id):
        present = self.owned(ids, event_id)
        if present and self.staged:
            self.pending_deletes.append(sorted(present))
        elif present:
            self.client.delete(collection_name=self.collection, points_selector=sorted(present), wait=True)
        return present


def candidate_ids(event_id):
    from app.core.usecase.chunking_service import build_chunk_point_id
    return [event_id] + [build_chunk_point_id(event_id, index) for index in range(MAX_CHUNKS)]


def planned_ids(service, event_id, event, enriched=False):
    """Punkty zdarzenia wg planu event-ai (`ChunkingService.planned_point_ids`): bez wzbogacenia (destylat regułowy)
    albo ze wzbogaceniem (destylat i frazy wyszukiwania LLM). Krótkie zdarzenie ma punkt główny pod UUID zdarzenia."""
    title = service._build_bilingual_title(event)
    description = service._build_bilingual_description(event)
    ids = service.chunking_service.planned_point_ids(
        event_id, title, description, event.venue or '', (), enriched=enriched, legacy_short_main=True)
    if not ids or len(ids) > MAX_CHUNKS:
        raise WorkerError('CHUNK_PLAN_INVALID')
    return set(ids)


def build_embeddings(settings, record_new):
    """Embeddingi seeda przez cache wektorów (kontrakt event-ai `build_cached_embeddings`).

    Starsze event-ai bez modułu cache używa samego adaptera Voyage (wynik bez pola `embeddingCache`).
    """
    try:
        from app.adapters.embeddings.cached_embeddings import build_cached_embeddings
    except ModuleNotFoundError as error:
        if error.name != CACHE_MODULE:
            raise
        from app.config.embeddings_provider import build_embeddings_factory
        return build_embeddings_factory(settings)()
    return build_cached_embeddings(settings, directory=os.environ.get('EMBEDDINGS_CACHE_DIR') or CACHE_DIRECTORY,
                                   record_new=record_new)


def cache_report(embeddings):
    """Liczniki cache (trafienia, missy, wywołania dostawcy, dopisane) albo None bez dekoratora cache.

    Kontrakt event-ai: `stats()` zwraca `CacheStats` z `counts()` (hits, misses, innerCalls, appended) i `used_keys`.
    """
    stats = getattr(embeddings, 'stats', None)
    if not callable(stats):
        return None
    value = stats()
    counts = value.counts() if callable(getattr(value, 'counts', None)) else value

    def number(*names):
        for name in names:
            found = counts.get(name) if isinstance(counts, dict) else getattr(counts, name, None)
            if type(found) is int:
                return found
        return 0
    return {'hits': number('hits'), 'misses': number('misses'),
            'voyageCalls': number('innerCalls', 'inner_calls', 'voyageCalls'), 'appended': number('appended')}


def cache_used_keys(embeddings):
    value = embeddings.stats()
    found = value.get('used_keys') if isinstance(value, dict) else getattr(value, 'used_keys', None)
    return sorted(str(key) for key in (found or ()))


def is_cache_miss(error):
    return getattr(error, 'provider', None) == CACHE_PROVIDER


def build_enrichment(settings, tally):
    """Wzbogacenie indeksu jak w produkcji (Haiku przez AnthropicLLMAdapter), albo None, gdy wyłączone
    (INDEX_ENRICHMENT_ENABLED=false albo LLM_PROVIDER=scripted). `tally` zlicza wywołania, tokeny i wyniki."""
    # Starsze event-ai bez wzbogacenia nie ma tego ustawienia: wtedy indeks ma tylko destylat regułowy.
    if not getattr(settings, 'index_enrichment_enabled', False) or settings.llm_provider.strip().lower() == 'scripted':
        return None
    from app.config.bootstrap import build_index_enrichment_llm_adapter
    from app.adapters.embeddings.contact_sanitizer import strip_contact_details
    from app.core.usecase.index_enrichment import EnrichmentMetrics, IndexEnrichmentService
    from app.utils.sync_bridge import SyncBridge

    def count_call(outcome, seconds):
        tally['llmCalls'] += 1
        tally['outcomes'][outcome] = tally['outcomes'].get(outcome, 0) + 1

    def count_event(result):
        tally['results'][result] = tally['results'].get(result, 0) + 1

    def count_tokens(input_tokens, output_tokens):
        tally['inputTokens'] += input_tokens
        tally['outputTokens'] += output_tokens

    return IndexEnrichmentService(
        build_index_enrichment_llm_adapter, SyncBridge('seed-enrichment'), sanitize=strip_contact_details,
        min_similarity=settings.index_enrichment_min_change_ratio, timeout_seconds=settings.index_enrichment_timeout_seconds,
        max_input_chars=settings.index_enrichment_max_input_chars,
        metrics=EnrichmentMetrics(llm_call=count_call, event=count_event, tokens=count_tokens))


def execute(request):
    client, settings = _base.connect_existing_collection()
    target = _base.projection_target(settings)
    marker = {'datasetId': request['datasetId'], 'datasetSha256': request['datasetSha256']}
    store = SyntheticStore(client, settings.qdrant_collection_events, marker, staged=True)
    from app.config.embeddings_provider import embeddings_model_id
    from app.core.usecase.event_service import EventService
    tally = {'llmCalls': 0, 'inputTokens': 0, 'outputTokens': 0, 'outcomes': {}, 'results': {}}
    enrichment = build_enrichment(settings, tally)
    # Jedyny model to Voyage; wektory idą przez cache, nowe wpisy tylko bez wzbogacenia (teksty wzbogacenia zmienia model LLM).
    embeddings = build_embeddings(settings, record_new=enrichment is None)
    _run['embeddings'] = embeddings
    if embeddings.get_dimension() != settings.qdrant_vector_size:
        raise WorkerError('EMBEDDING_DIMENSION_MISMATCH')
    service = EventService(NoDatabase(), store, embeddings, enrichment=enrichment)
    price_rule = price_interval_rule()
    stale = 0
    missed = []

    def index_one(item):
        event = domain_event(item, request['timezone'])
        if price_rule is not None and (interval := item_price_interval(price_rule, item)) is not None:
            store.price_intervals[item['id']] = interval
        # Dozwolone są dwa plany: ze wzbogaceniem albo, gdy wywołanie modelu zawiodło, z destylatem regułowym.
        plans = [planned_ids(service, item['id'], event, enriched=False)]
        if enrichment is not None:
            plans.append(planned_ids(service, item['id'], event, enriched=True))
        try:
            service.index_event(item['id'], event)
        except Exception as error:
            if not is_cache_miss(error):
                raise
            # Brak wpisu bez dostawcy: liczymy wszystkie wydarzenia z brakami, nic nie jest jeszcze zapisane w Qdrant.
            missed.append(item['id'])
            return 0
        written = set(store.written_by_event.get(item['id'], ()))
        if written not in plans:
            raise WorkerError('INDEX_PLAN_INCOMPLETE')
        # Usuń własne punkty spoza zapisanego planu (np. inna liczba chunków po zmianie treści albo trybu wzbogacenia).
        return len(store.delete(set(candidate_ids(item['id'])) - written, item['id']))

    if enrichment is None:
        stale += sum(index_one(item) for item in request['events'])
    else:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=settings.index_enrichment_max_concurrency) as pool:
            stale += sum(pool.map(index_one, request['events']))
    for event_id in request.get('retiredIds', []):
        stale += len(store.delete(candidate_ids(event_id), event_id))
    report = cache_report(embeddings)
    if missed:
        raise EmbeddingCacheMiss(dict(report or {}, misses=max((report or {}).get('misses', 0), len(missed)),
                                      missedEvents=len(missed)))
    store.commit()
    # Kontrola po zapisie: każdy punkt wydarzenia z ceną ma w Qdrant `price_min` (inaczej flaga prefiltra ceny daje 0 wyników).
    priced = {'supported': price_rule is not None, 'points': store.priced_points_written()}
    if price_rule is not None and store.count_priced_points() != priced['points']:
        raise WorkerError('PRICE_FIELDS_NOT_INDEXED')
    result = {'complete': True, 'status': 'INDEXED', 'events': len(request['events']), 'points': len(store.written),
              'stalePointsRemoved': stale, 'projectionTarget': target, 'embeddingModel': embeddings_model_id(settings),
              'enrichment': dict(tally, enabled=enrichment is not None), 'priceFields': priced}
    if report is not None:
        result.update(embeddingCache=report, newEntries=embeddings.drain_new_entries(),
                      usedKeys=cache_used_keys(embeddings))
    return result


def failure_extras(error):
    """Liczniki cache i wpisy już opłacone u dostawcy, dołączane do wyniku BLOCKED (bez tekstów)."""
    extras = {}
    try:
        embeddings = _run.get('embeddings')
        if isinstance(error, EmbeddingCacheMiss):
            extras['embeddingCache'] = error.report
        elif embeddings is not None and cache_report(embeddings) is not None:
            extras['embeddingCache'] = cache_report(embeddings)
        if embeddings is not None and callable(getattr(embeddings, 'drain_new_entries', None)):
            entries = embeddings.drain_new_entries()
            if entries:
                extras['newEntries'] = entries
                extras.setdefault('embeddingCache', cache_report(embeddings))
    except Exception:
        # Raport pomocniczy nie może zasłonić właściwego kodu błędu.
        return {}
    return extras


def main():
    logging.disable(logging.CRITICAL)
    request = json.loads(sys.stdin.read(2_000_001))
    seconds = request.get('maxSeconds')
    if type(seconds) is not int or not 1 <= seconds <= 900:
        raise WorkerError('WORKER_TIMEOUT_INVALID')
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    signal.alarm(seconds)
    output = sys.stdout
    with open(os.devnull, 'w') as sink, contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
        try:
            result = execute(request)
        except Exception as error:
            safe = str(error) if isinstance(error, WorkerError) else 'INDEX_WORKER_FAILED'
            if not safe.replace('_', '').isupper():
                safe = 'INDEX_WORKER_FAILED'
            result = dict({'complete': True, 'status': 'BLOCKED', 'reason': safe}, **failure_extras(error))
    signal.alarm(0)
    output.write(json.dumps(result, ensure_ascii=False, separators=(',', ':')))
    output.flush()


main()
