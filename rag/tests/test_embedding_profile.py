"""Deterministic statistics and failure contracts; no model, network or extra dependencies."""
import argparse
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from rag.scripts import profile_embedding_corpus as profile
from rag.scripts.prepare_embedding_model import REQUIRED, file_info, verify_model


class CharacterTokenizer:
    def num_special_tokens_to_add(self, pair=False):
        return 2

    def __call__(self, texts, **kwargs):
        assert kwargs['truncation'] is False and kwargs['padding'] is False
        assert kwargs['add_special_tokens'] is False
        return {'input_ids': [list(range(len(text))) for text in texts]}


def row(identifier='a', text='文本', title='标题', source='parsed/books/a.json'):
    return {'id': identifier, 'text': text, 'title': title, 'type': 'books',
            'source_file': source, 'source_pointer': ['/text'], 'source_spans': [{'start': 0, 'end': len(text)}]}


class StatisticsTests(unittest.TestCase):
    def test_nearest_rank_and_empty_distribution(self):
        stats = profile.distribution(list(range(1, 101)))
        self.assertEqual([stats[k] for k in ('p50', 'p90', 'p95', 'p99', 'max')], [50, 90, 95, 99, 100])
        self.assertEqual(profile.distribution([1, 5])['p50'], 1)
        self.assertIsNone(profile.distribution([])['p50'])

    def test_boundaries_special_tokens_and_no_truncation(self):
        rows = [row(str(n), '中' * n, '') for n in (254, 256, 510, 512, 900)]
        details = profile.profile(rows, CharacterTokenizer())
        summary = profile.summarize(details)
        self.assertEqual(summary['text']['tokens']['exceeds']['256']['count'], 3)
        self.assertEqual(summary['text']['tokens']['exceeds']['512']['count'], 1)
        self.assertEqual(summary['text']['tokens_with_special']['exceeds']['512']['count'], 2)
        self.assertEqual(summary['text']['tokens']['max'], 900)
        self.assertEqual(details[0]['index_text']['tokens_with_special'], 257)

    def test_unicode_characters_bytes_and_empty_body(self):
        rows = [row('a', '汉A😀'), row('b', '', '')]
        details = profile.profile(rows, CharacterTokenizer())
        self.assertEqual(details[0]['text']['characters'], 3)
        self.assertEqual(details[0]['text']['utf8_bytes'], 8)
        self.assertEqual(details[1]['text']['tokens'], 0)
        self.assertEqual(details[1]['text']['tokens_with_special'], 2)
        self.assertEqual(details[1]['index_text']['characters'], 1)

    def test_histogram_covers_every_boundary(self):
        values = [0, 1, 128, 129, 256, 257, 512, 513, 800, 801, 1024, 1025, 2000]
        bins = profile.distribution(values, chars=True)['bins']
        self.assertEqual(list(bins.values()), [1, 2, 2, 2, 2, 2, 2])
        self.assertEqual(sum(bins.values()), len(values))

    def test_group_totals_and_unknown_categories(self):
        rows = [row('a'), row('b')]
        del rows[1]['type']
        groups = profile.grouped(profile.profile(rows, CharacterTokenizer()))
        self.assertEqual(set(groups['source_family']), {'books', 'unknown'})
        for dimension in groups.values():
            self.assertEqual(sum(d['chunks'] for d in dimension.values()), 2)

    def test_structured_body_not_double_counted_as_metadata(self):
        base = row()
        structured = dict(base, content={'text': '文本' * 100})
        before = profile.profile([base], CharacterTokenizer())[0]
        after = profile.profile([structured], CharacterTokenizer())[0]
        self.assertEqual(before['metadata_bytes'], after['metadata_bytes'])
        self.assertGreater(after['structured_content_bytes'], 0)

    def test_duplicate_definition_preserves_different_sources_and_titles(self):
        rows = [row('a', 'é  中', 'T'), row('b', 'é  中', 'U', 'parsed/books/b.json'),
                row('c', 'e\u0301\t中', 'T')]
        summary, groups = profile.duplicates(rows)
        self.assertEqual(summary['text']['exact']['redundant_chunks'], 1)
        self.assertEqual(summary['text']['normalized']['redundant_chunks'], 2)
        self.assertEqual(summary['index_text']['exact']['redundant_chunks'], 0)
        self.assertEqual(summary['index_text']['normalized']['redundant_chunks'], 1)
        self.assertEqual(summary['text']['exact']['redundancy_ratio'], 1/3)
        duplicate = next(g for g in groups if g['field'] == 'text' and g['mode'] == 'exact')
        self.assertEqual(len({m['source']['file'] for m in duplicate['members']}), 2)

    def test_capacity_formula_replication_and_dedup(self):
        summary = {'chunks': 10, 'index_text': {'utf8_bytes': 100}, 'metadata_bytes': 200}
        duplicate = {'index_text': {'exact': {'unique_texts': 8}}}
        result = profile.capacity(summary, duplicate, 512, [2], [0, .5], 2)
        self.assertEqual(result[0]['vector_bytes'], 20 * 512 * 4)
        self.assertEqual(result[0]['exact_shared_vector_bytes'], 16 * 512 * 4)
        self.assertEqual(result[0]['total_bytes_by_vector_overhead_ratio']['0.5'], 2 * (20 * 512 * 4 * 1.5 + 600))
        self.assertEqual(result[1]['vector_bytes'], result[0]['vector_bytes'] / 2)


class InputTests(unittest.TestCase):
    def test_end_to_end_custom_inputs_and_output_reconciliation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'rag').mkdir()
            raw = root / 'raw'
            (raw / 'pages').mkdir(parents=True)
            (raw / 'parsed/books').mkdir(parents=True)
            (raw / 'parsed/books/a.json').write_text('{}', encoding='utf-8')
            profile.write_json(raw / 'pages/a.json', {'query': {'pages': {'1': {'pageid': 1}}}})
            corpus = root / 'custom.jsonl'
            profile.write_jsonl(corpus, [row('a', '中' * 900), row('b', '重复'), row('c', '重复')])
            catalog = {'schema_version': 2, 'baseline_id': 'test',
                       'datasets': {'full_corpus': {'path': 'rag/unused.jsonl'}},
                       'raw_input': {'path': 'raw'}, 'files': {}}
            profile.write_json(root / 'rag/catalog.json', catalog)
            for name in ('pyproject.toml', 'uv.lock'):
                (root / name).write_text('', encoding='utf-8')
            model = root / 'model'
            model.mkdir()
            for name in REQUIRED:
                path = model / name
                path.parent.mkdir(exist_ok=True)
                profile.write_json(path, {})
            profile.write_json(model / 'config.json', {'hidden_size': 512, 'max_position_embeddings': 512})
            profile.write_json(model / 'tokenizer_config.json', {'model_max_length': 512})
            profile.write_json(model / 'model_manifest.json', {
                'repository': 'BAAI/bge-small-zh-v1.5', 'revision': 'a' * 40,
                'files': {name: file_info(model / name) for name in REQUIRED}})
            fake_module = SimpleNamespace(AutoTokenizer=SimpleNamespace(
                from_pretrained=lambda *args, **kwargs: CharacterTokenizer()))
            output = root / 'rag/data/outputs/embedding_profile/r001'
            with patch.object(profile, 'PROJECT', root), patch.object(profile.artifacts, 'load_catalog',
                    wraps=lambda *args: catalog), patch.dict('sys.modules', {'transformers': fake_module}), \
                    patch.object(profile.importlib.metadata, 'version', return_value='test'):
                result = profile.main(['--corpus', str(corpus), '--baseline-corpus', str(corpus),
                                       '--raw-root', str(raw), '--model-dir', str(model), '--output-dir', str(output)])
            self.assertEqual(result, 0)
            summary = json.loads((output / 'summary.json').read_text(encoding='utf-8'))
            details = [json.loads(line) for line in (output / 'primary-lengths.jsonl').read_text(encoding='utf-8').splitlines()]
            manifest = json.loads((output / 'run_manifest.json').read_text(encoding='utf-8'))
            self.assertEqual(summary['primary']['chunks'], len(details))
            self.assertEqual(summary['primary']['index_text']['tokens']['max'], 903)
            self.assertEqual(summary['primary']['duplicates']['index_text']['exact']['redundant_chunks'], 1)
            self.assertEqual(manifest['execution_status'], 'completed')
            for name, expected in manifest['metadata']['outputs'].items():
                self.assertEqual(file_info(output / name), expected)
            self.assertIn('无法实测', (output / 'report.md').read_text(encoding='utf-8'))

    def test_invalid_and_duplicate_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'corpus.jsonl'
            cases = [[], [row(), row()], [dict(row(), text=None)], [dict(row(), source_file='')], [dict(row(), id='')]]
            for rows in cases:
                with self.subTest(rows=rows):
                    profile.write_jsonl(path, rows)
                    with self.assertRaises(ValueError):
                        profile.read_corpus(path)
            profile.write_jsonl(path, [row(text='')])
            self.assertEqual(profile.read_corpus(path)[0]['text'], '')

    def test_raw_page_dedup_and_snapshot_checks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'pages').mkdir()
            (root / 'parsed/books').mkdir(parents=True)
            source = root / 'parsed/books/a.json'
            source.write_text('{}', encoding='utf-8')
            for name in ('one', 'two'):
                profile.write_json(root / f'pages/{name}.json', {'query': {'pages': {'10': {'pageid': 10}}}})
            rows = [row()]
            counts, files = profile.raw_statistics(root, rows)
            self.assertEqual(counts['page_files'], 2)
            self.assertEqual(counts['unique_page_ids'], 1)
            self.assertEqual(counts['all_files'], len(files))
            rows[0]['source_file'] = '../outside.json'
            with self.assertRaisesRegex(ValueError, 'missing or outside'):
                profile.raw_statistics(root, rows)
            v2 = dict(row(), schema_version=2, source={'file': 'parsed/books/a.json', 'snapshot': 'other'})
            with self.assertRaisesRegex(ValueError, 'snapshot mismatch'):
                profile.raw_statistics(root, [v2])
            v2['source']['snapshot'] = root.name
            v2['source']['file_sha256'] = '0' * 64
            with self.assertRaisesRegex(ValueError, 'fingerprint mismatch'):
                profile.raw_statistics(root, [v2])

    def test_model_fingerprint_missing_and_tampered(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaises(FileNotFoundError):
                verify_model(root)
            for name in REQUIRED:
                path = root / name
                path.parent.mkdir(exist_ok=True)
                path.write_text('{}', encoding='utf-8')
            manifest = {'repository': 'BAAI/bge-small-zh-v1.5', 'revision': 'a' * 40,
                        'files': {name: file_info(root / name) for name in REQUIRED}}
            profile.write_json(root / 'model_manifest.json', manifest)
            self.assertEqual(verify_model(root), manifest)
            (root / 'vocab.txt').write_text('changed', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'fingerprint mismatch'):
                verify_model(root)
            manifest['files']['../outside'] = {'bytes': 0, 'sha256': ''}
            profile.write_json(root / 'model_manifest.json', manifest)
            with self.assertRaises(ValueError):
                verify_model(root)

    def test_missing_model_retains_failed_run_and_existing_output_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'rag').mkdir()
            profile.write_json(root / 'rag/catalog.json', {'schema_version': 2, 'baseline_id': 'test',
                               'datasets': {'full_corpus': {'path': 'rag/corpus.jsonl'}},
                               'raw_input': {'path': 'raw'}, 'files': {}})
            output = root / 'rag/data/outputs/embedding_profile/r001'
            with patch.object(profile, 'PROJECT', root), patch.object(profile.artifacts, 'load_catalog',
                    wraps=lambda *args: json.loads((root / 'rag/catalog.json').read_text(encoding='utf-8'))):
                self.assertEqual(profile.main(['--model-dir', str(root / 'absent'), '--output-dir', str(output)]), 1)
                manifest = json.loads((output / 'run_manifest.json').read_text(encoding='utf-8'))
                self.assertEqual(manifest['execution_status'], 'failed')
                with self.assertRaises(FileExistsError):
                    profile.main(['--output-dir', str(output)])

    def test_invalid_capacity_arguments(self):
        for value in ('0', '-1', 'nan', 'inf'):
            with self.assertRaises(argparse.ArgumentTypeError):
                profile.positive(value)
        for value in ('-1', 'nan', 'inf'):
            with self.assertRaises(argparse.ArgumentTypeError):
                profile.nonnegative(value)


if __name__ == '__main__':
    unittest.main()
