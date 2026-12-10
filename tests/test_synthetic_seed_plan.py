"""Plan punktów indeksu seeda syntetycznego: punkt główny i fragment-destylat krótkiego wydarzenia."""
import sys
import types
import unittest
from pathlib import Path


class FakeChunking:
    def __init__(self, distillate):
        self._distillate = distillate
        self.calls = []

    def should_chunk_event(self, title, description):
        return False

    def distillate_chunk(self, **kwargs):
        self.calls.append(kwargs)
        return self._distillate


class FakeService:
    def __init__(self, chunking):
        self.chunking_service = chunking

    def _build_bilingual_title(self, event):
        return 'Tytuł'

    def _build_bilingual_description(self, event):
        return 'Opis. Drugie zdanie.'


class PlannedIdsTest(unittest.TestCase):
    def setUp(self):
        models = types.ModuleType('qdrant_client.models')
        chunking = types.ModuleType('app.core.usecase.chunking_service')
        chunking.build_chunk_point_id = lambda event_id, index: f'{event_id}#{index}'
        base = types.ModuleType('fixture_index_worker')
        base.WorkerError = type('WorkerError', (Exception,), {})
        base.NoDatabase = object
        modules = {'qdrant_client': types.ModuleType('qdrant_client'), 'qdrant_client.models': models,
                   'app.core.usecase.chunking_service': chunking, 'fixture_index_worker': base}
        self._saved = {k: sys.modules.get(k) for k in modules}
        sys.modules.update(modules)
        source = (Path(__file__).resolve().parents[1] / 'lib/synthetic_seed_worker.py').read_text().replace('\nmain()\n', '\n')
        self.worker = types.ModuleType('synthetic_seed_worker')
        exec(compile(source, 'synthetic_seed_worker', 'exec'), self.worker.__dict__)

    def tearDown(self):
        for name, value in self._saved.items():
            if value is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = value

    def event(self):
        return types.SimpleNamespace(url='https://example.invalid/e')

    def test_short_event_plans_main_point_and_distillate(self):
        chunking = FakeChunking(types.SimpleNamespace(chunk_index=1))
        ids = self.worker.planned_ids(FakeService(chunking), 'e1', self.event())
        self.assertEqual(ids, {'e1', 'e1#1'})
        self.assertEqual(chunking.calls[0]['categories'], ())

    def test_short_event_without_distillate_plans_main_point_only(self):
        ids = self.worker.planned_ids(FakeService(FakeChunking(None)), 'e1', self.event())
        self.assertEqual(ids, {'e1'})

    def test_older_event_ai_without_distillate_keeps_main_point_only(self):
        class Legacy:
            def should_chunk_event(self, title, description):
                return False

        ids = self.worker.planned_ids(FakeService(Legacy()), 'e1', self.event())
        self.assertEqual(ids, {'e1'})


if __name__ == '__main__':
    unittest.main()
