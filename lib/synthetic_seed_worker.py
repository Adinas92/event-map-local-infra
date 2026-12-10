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
                                               payload=dict(payload, synthetic_seed=self.marker))])
        self.written.append(point_id)

    def delete(self, ids, event_id):
        present = self.owned(ids, event_id)
        if present:
            self.client.delete(collection_name=self.collection, points_selector=sorted(present), wait=True)
        return present


def candidate_ids(event_id):
    from app.core.usecase.chunking_service import build_chunk_point_id
    return [event_id] + [build_chunk_point_id(event_id, index) for index in range(MAX_CHUNKS)]


def planned_ids(service, event_id, event):
    from app.core.usecase.chunking_service import build_chunk_point_id
    title = service._build_bilingual_title(event)
    description = service._build_bilingual_description(event)
    if not service.chunking_service.should_chunk_event(title, description):
        # Krótkie wydarzenie: punkt główny plus fragment-destylat, jeśli nie powtarza tytułu (jak EventService.index_event).
        ids = {event_id}
        make_distillate = getattr(service.chunking_service, 'distillate_chunk', None)  # starsze event-ai bez destylatu
        distillate = make_distillate(
            event_id=event_id, chunk_index=1, title=title, categories=(), description=description, url=event.url
        ) if make_distillate else None
        if distillate is not None:
            ids.add(build_chunk_point_id(event_id, distillate.chunk_index))
        return ids
    chunks = service.chunking_service.chunk_event(event_id, title, description, event.venue or '', event.url)
    if not chunks or len(chunks) > MAX_CHUNKS:
        raise WorkerError('CHUNK_PLAN_INVALID')
    return {build_chunk_point_id(event_id, chunk.chunk_index) for chunk in chunks}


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
    service = EventService(NoDatabase(), store, embeddings)
    stale = 0
    for item in request['events']:
        event = domain_event(item, request['timezone'])
        plan = planned_ids(service, item['id'], event)
        # Usuń własne punkty spoza bieżącego planu (np. inna liczba chunków po zmianie treści).
        stale += len(store.delete(set(candidate_ids(item['id'])) - plan, item['id']))
        before = len(store.written)
        service.index_event(item['id'], event)
        if set(store.written[before:]) != plan:
            raise WorkerError('INDEX_PLAN_INCOMPLETE')
    for event_id in request.get('retiredIds', []):
        stale += len(store.delete(candidate_ids(event_id), event_id))
    return {'complete': True, 'status': 'INDEXED', 'events': len(request['events']), 'points': len(store.written),
            'stalePointsRemoved': stale, 'projectionTarget': target, 'embeddingModel': embeddings_model_id(settings)}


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
