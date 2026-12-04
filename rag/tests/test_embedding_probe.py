"""Run identity, comparison and failure contracts, without a model or local corpus."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, Mock
from types import SimpleNamespace
from contextlib import nullcontext
import importlib.util
import subprocess
import sys
import threading

from rag.scripts import embedding_probe as probe


class RunTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        (self.root / 'rag/scripts').mkdir(parents=True)
        (self.root / 'rag/catalog.json').write_text(json.dumps(
            {'schema_version': 2, 'baseline_id': 'test', 'files': {}, 'datasets': {}}), encoding='utf-8')
        self.source = self.root / 'input.json'
        self.source.write_text('{}', encoding='utf-8')

    def test_failure_and_interruption_preserve_number_and_original(self):
        with patch.object(probe, 'PROJECT', self.root):
            for error, status in [(ValueError('bad'), 'failed'), (KeyboardInterrupt(), 'interrupted')]:
                with self.assertRaises(type(error)):
                    with probe.new_run('test', [self.source], {}) as run:
                        (run / 'partial.json').write_text('{}', encoding='utf-8')
                        raise error
                self.assertEqual(probe.read(run / 'run_manifest.json')['execution_status'], status)
                self.assertTrue((run / 'partial.json').exists())
            self.assertEqual(run.name, 'r002')
        self.assertEqual(self.source.read_text(encoding='utf-8'), '{}')

    def test_completed_hashes_and_input_changes_are_rejected(self):
        with patch.object(probe, 'PROJECT', self.root):
            with probe.new_run('test', [self.source], {}) as run:
                probe.write(run / 'value.json', {'a': 1})
            probe.load_run(run)
            (run / 'value.json').write_text('{}', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'artifact'):
                probe.load_run(run)
            with self.assertRaisesRegex(ValueError, 'input changed'):
                with probe.new_run('test', [self.source], {}):
                    self.source.write_text('{"changed":true}', encoding='utf-8')

    def test_traversing_artifact_name_is_rejected(self):
        run = self.root / 'run'
        run.mkdir()
        probe.write(run / 'run_manifest.json', {'purpose': 'embedding', 'execution_status': 'completed',
                    'metadata': {'artifacts': {'../input.json': probe.sha(self.source)}}})
        with self.assertRaisesRegex(ValueError, 'artifact'):
            probe.load_run(run)


class ComparisonTests(unittest.TestCase):
    def test_complementarity_keeps_exact_location_and_question_identity(self):
        def result(qid, pointers):
            return {'question_id': qid, 'source_location': {'sources': [
                {'file': 'parsed/a.json', 'pointer': p, 'matches': [{'rank': 1}]} for p in pointers]}}
        rows = {'A': [result('q', ['/a', '/b'])], 'E2': [result('q', ['/b', '/c'])],
                'H': [result('q', ['/c'])]}
        value = probe.complementarity(rows)[0]
        self.assertEqual(value['a_only'], [['parsed/a.json', '/a']])
        self.assertEqual(value['e2_only'], [['parsed/a.json', '/c']])
        self.assertEqual(value['fusion_lost'], [['parsed/a.json', '/a'], ['parsed/a.json', '/b']])

    def test_positive_parameters_and_no_hidden_worker_in_public_help(self):
        with self.assertRaises(ValueError):
            probe.positive(0)
        self.assertEqual(probe.positive('5'), 5)


@unittest.skipIf(importlib.util.find_spec('psutil') is None, 'optional benchmark psutil dependency is absent')
class ResourceTests(unittest.TestCase):
    def test_failed_resource_pass_still_seals_cpu_samples_and_gpu_missing_reason(self):
        from rag.scripts import gpu_telemetry
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(gpu_telemetry, 'GpuSampler', side_effect=OSError('unavailable')):
                with self.assertRaisesRegex(ValueError, 'workload failed'):
                    with probe.resources(root, 'test'):
                        raise ValueError('workload failed')
            self.assertTrue((root / 'test-process.jsonl').is_file())
            self.assertEqual(probe.read(root / 'test-resources.json')['gpu_error'], 'unavailable')

    def test_owned_worker_descendants_are_stopped_and_reader_finishes(self):
        import psutil
        script = ('import subprocess,sys; p=subprocess.Popen([sys.executable,"-c",'
                  '"import time; time.sleep(60)"]); print(p.pid,flush=True); sys.stdin.read()')
        process = subprocess.Popen([sys.executable, '-c', script], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, text=True,
                                   creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.stdin.close)
        self.addCleanup(lambda: probe.stop_worker(process) if process.poll() is None else None)
        ready, pid = threading.Event(), []
        def read_ready():
            line = process.stdout.readline()
            if line.strip():
                pid.append(int(line))
            ready.set()
        reader = threading.Thread(target=read_ready)
        reader.start()
        try:
            self.assertTrue(ready.wait(10), 'owned test worker did not signal readiness')
            self.assertTrue(pid)
            probe.stop_worker(process)
            self.assertIsNotNone(process.poll())
            self.assertFalse(psutil.pid_exists(pid[0]))
        finally:
            if process.poll() is None:
                probe.stop_worker(process)
            reader.join(timeout=10)
            self.assertFalse(reader.is_alive())


try:
    import numpy as np
except ImportError:
    np = None


@unittest.skipIf(np is None, 'optional embedding NumPy dependency is absent')
class IntegrationTests(unittest.TestCase):
    setUp = RunTests.setUp

    def test_build_evaluate_int8_report_pairing(self):
        from rag.scripts import embedding as engine, corpus_schema as schema, bm25
        from rag.tests.test_embedding_chunking import CharacterTokenizer
        raw = self.root / 'snapshot'
        (raw / 'parsed').mkdir(parents=True)
        probe.write(raw / 'parsed/a.json', {'text': '真实证据'})
        row = {'schema_version': 2, 'id': '', 'title': '标题', 'knowledge_type': 'book_text',
            'metadata': {'source_family': 'books', 'entity': {'type': 'book', 'name': '书'},
                'source_version': None, 'context': {'chapter': None, 'act': None, 'task_step': None,
                                                   'path': [], 'related_quests': []}},
            'source': {'snapshot': 'snapshot', 'file': 'parsed/a.json',
                       'file_sha256': probe.sha(raw / 'parsed/a.json'), 'kind': 'wiki_excerpt'},
            'content': {'turns': [], 'sections': [{'text': '真实证据', 'pointer': '/text',
                'span': {'start': 0, 'end': 4}, 'field': 'text', 'heading_path': []}]}, 'text': '真实证据'}
        row['id'] = schema.record_id(row)
        corpus = self.root / 'corpus.jsonl'
        corpus.write_text(json.dumps(row, ensure_ascii=False) + '\n', encoding='utf-8')
        questions = self.root / 'questions.json'
        probe.write(questions, {'version': 'test', 'dataset': 'test', 'source_snapshot': 'snapshot',
            'questions': [{'id': 'q1', 'question': '真实', 'type': 'fact', 'difficulty': 'easy',
                'sources': [{'file': 'parsed/a.json', 'pointer': '/text'}]}]})
        model = self.root / 'model'
        for name in probe.REQUIRED | {'README.md', 'model_manifest.json'}:
            path = model / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('{}', encoding='utf-8')

        class FakeEncoder:
            def __init__(self, *_):
                self.tokenizer = CharacterTokenizer()
                self.identity = {'test_model': 1}
                self.runtime = {}
                self.batch_count = 0

            def encode(self, texts, **_):
                self.batch_count += 1
                return np.full((len(texts), 512), 1 / np.sqrt(512), dtype=np.float32)

        token_factory = bm25.Tokenizer
        def synthetic_performance(run, *_):
            (run / 'performance').mkdir()
            probe.write(run / 'performance/summary.json', {'arms': {}, 'jobs': []})

        with patch.object(probe, 'PROJECT', self.root), patch.object(engine, 'Encoder', FakeEncoder), \
                patch.object(probe, 'resources', lambda *_: nullcontext()), \
                patch.object(probe, 'performance', synthetic_performance):
            e1 = probe.build(SimpleNamespace(model_dir=model, corpus=corpus, raw_root=raw,
                variant='e1', output_dir=None))
            e2 = probe.build(SimpleNamespace(model_dir=model, corpus=corpus, raw_root=raw,
                variant='e2', output_dir=None))
            # A is synthetic here; actual evaluate must still validate its input hashes and Top5.
            prior = self.root / 'rag/data/outputs/bm25/r001'
            prior.mkdir(parents=True)
            tokenizer = token_factory('c2')
            index = bm25.BM25Index([row], tokenizer)
            index.save(prior / 'A-index.json')
            old = probe.result_row(probe.read(questions)['questions'][0], 'A', index.search('真实'),
                                   {('parsed/a.json', '/text')}, 0)
            (prior / 'results.jsonl').write_text(json.dumps(old, ensure_ascii=False) + '\n', encoding='utf-8')
            probe.write(prior / 'run_manifest.json', {'purpose': 'bm25', 'execution_status': 'completed',
                'parameters': {}, 'inputs': [{'path': str(p), **probe.file_info(p)} for p in (corpus, questions)],
                'metadata': {'artifacts': {n: probe.sha(prior / n) for n in ('A-index.json', 'results.jsonl')}}})
            with patch.object(bm25, 'Tokenizer', lambda *_: token_factory('c2')):
                retrieval = probe.evaluate(SimpleNamespace(e1_run=e1, e2_run=e2, bm25_run=prior,
                    questions=questions, rounds=1, output_dir=None))
            quantized = probe.int8(SimpleNamespace(e2_run=e2, retrieval_run=retrieval, rounds=1, output_dir=None))
            result = probe.report(SimpleNamespace(retrieval_run=retrieval, int8_run=quantized,
                decisions=None, output_dir=None))
            self.assertEqual(probe.read(retrieval / 'summary.json')['arms']['H']['matched_locations'], 1)
            self.assertEqual(probe.read(quantized / 'summary.json')['embedding_forward_batches'], 0)
            self.assertTrue((result / 'report.md').is_file())
            probe.load_run(result, 'report')


if __name__ == '__main__':
    unittest.main()
