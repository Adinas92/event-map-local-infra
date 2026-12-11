"""Worker w kontenerze event-ai: indeks Qdrant syntetycznego zestawu.

Używa `EventService.index_event` i prawdziwego modelu embeddingów. Nie łączy się
z bazą, nie tworzy kolekcji, zapisuje tylko punkty z markerem `synthetic_seed`.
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
_base = sys.modules['fixture_index_worker']
WorkerError, NoDatabase = _base.WorkerError, _base.NoDatabase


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

    def __init__(self, client, collection, marker):
        self.client, self.collection, self.marker = client, collection, marker
        self.written = []
        self.written_by_event = {}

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
        from qdrant_client.models import PointStruct
        self.client.upsert(collection_name=self.collection, wait=True,
                           points=[PointStruct(id=point_id, vector=vector,
                                               payload=dict(payload, visibility=payload.get('visibility', 'ACTIVE'),
                                                            synthetic_seed=self.marker))])
        self.written.append(point_id)
        self.written_by_event.setdefault(payload['event_id'], []).append(point_id)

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
        if present:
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
    store = SyntheticStore(client, settings.qdrant_collection_events, marker)
    from app.config.embeddings_provider import build_embeddings_factory, embeddings_model_id
    from app.core.usecase.event_service import EventService
    # Jedyny model to Voyage (ścieżka dokumentowa adaptera, z jego limitami partii i ponowieniami).
    embeddings = build_embeddings_factory(settings)()
    if embeddings.get_dimension() != settings.qdrant_vector_size:
        raise WorkerError('EMBEDDING_DIMENSION_MISMATCH')
    tally = {'llmCalls': 0, 'inputTokens': 0, 'outputTokens': 0, 'outcomes': {}, 'results': {}}
    enrichment = build_enrichment(settings, tally)
    service = EventService(NoDatabase(), store, embeddings, enrichment=enrichment)
    stale = 0

    def index_one(item):
        event = domain_event(item, request['timezone'])
        # Dozwolone są dwa plany: ze wzbogaceniem albo, gdy wywołanie modelu zawiodło, z destylatem regułowym.
        plans = [planned_ids(service, item['id'], event, enriched=False)]
        if enrichment is not None:
            plans.append(planned_ids(service, item['id'], event, enriched=True))
        service.index_event(item['id'], event)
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
    return {'complete': True, 'status': 'INDEXED', 'events': len(request['events']), 'points': len(store.written),
            'stalePointsRemoved': stale, 'projectionTarget': target, 'embeddingModel': embeddings_model_id(settings),
            'enrichment': dict(tally, enabled=enrichment is not None)}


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
            result = {'complete': True, 'status': 'BLOCKED', 'reason': safe}
    signal.alarm(0)
    output.write(json.dumps(result, ensure_ascii=False, separators=(',', ':')))
    output.flush()


main()
