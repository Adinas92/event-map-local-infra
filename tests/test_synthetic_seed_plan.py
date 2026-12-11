"""Plan punktów indeksu seeda syntetycznego: punkt główny i fragment-destylat krótkiego wydarzenia."""
import sys
import types
import unittest
from pathlib import Path


class FakeChunking:
    """Plan punktów jak `ChunkingService.planned_point_ids`: krótkie wydarzenie, główny punkt pod UUID wydarzenia."""

    def __init__(self, rule_distillate=True):
        self.rule_distillate = rule_distillate
        self.calls = []

    def planned_point_ids(self, event_id, title, description, venue='', categories=(), *, enriched=False,
                          legacy_short_main=False):
        self.calls.append({'enriched': enriched, 'legacy_short_main': legacy_short_main, 'categories': categories})
        ids = [event_id if legacy_short_main else f'{event_id}#0']
        if enriched:
            ids += [f'{event_id}#1', f'{event_id}#2']
        elif self.rule_distillate:
            ids.append(f'{event_id}#1')
        return ids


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
        return types.SimpleNamespace(url='https://example.invalid/e', venue='Sala')

    def test_without_enrichment_plans_main_point_and_rule_distillate(self):
        chunking = FakeChunking()
        ids = self.worker.planned_ids(FakeService(chunking), 'e1', self.event())
        self.assertEqual(ids, {'e1', 'e1#1'})
        self.assertEqual(chunking.calls[0], {'enriched': False, 'legacy_short_main': True, 'categories': ()})

    def test_without_enrichment_and_without_distillate_plans_main_point_only(self):
        ids = self.worker.planned_ids(FakeService(FakeChunking(rule_distillate=False)), 'e1', self.event())
        self.assertEqual(ids, {'e1'})

    def test_with_enrichment_plans_distillate_and_search_phrases(self):
        chunking = FakeChunking()
        ids = self.worker.planned_ids(FakeService(chunking), 'e1', self.event(), enriched=True)
        self.assertEqual(ids, {'e1', 'e1#1', 'e1#2'})
        self.assertTrue(chunking.calls[0]['enriched'])

    def test_plan_over_the_limit_is_rejected(self):
        class Huge(FakeChunking):
            def planned_point_ids(self, event_id, *args, **kwargs):
                return [f'{event_id}#{i}' for i in range(self.worker_max + 1)]
        huge = Huge()
        huge.worker_max = self.worker.MAX_CHUNKS
        with self.assertRaises(sys.modules['fixture_index_worker'].WorkerError):
            self.worker.planned_ids(FakeService(huge), 'e1', self.event())

    def test_enrichment_is_off_without_the_setting_or_with_scripted_llm(self):
        tally = {}
        old = types.SimpleNamespace(llm_provider='anthropic')
        scripted = types.SimpleNamespace(index_enrichment_enabled=True, llm_provider=' Scripted ')
        disabled = types.SimpleNamespace(index_enrichment_enabled=False, llm_provider='anthropic')
        for settings in (old, scripted, disabled):
            self.assertIsNone(self.worker.build_enrichment(settings, tally))


if __name__ == '__main__':
    unittest.main()
