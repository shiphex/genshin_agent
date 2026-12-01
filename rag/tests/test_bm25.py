"""Behavioral checks for scoring, tokenizer isolation and index invalidation."""
import math
from pathlib import Path
import tempfile
import unittest

from rag.scripts.bm25 import BM25Index, Tokenizer, corpus_digest


def records(*texts):
    return [{'id': f'd{i}', 'title': '', 'text': text} for i, text in enumerate(texts)]


class ScoringTests(unittest.TestCase):
    def test_formula_and_repeated_document_terms(self):
        rows = records('alpha alpha', 'alpha beta', 'gamma')
        index = BM25Index(rows, Tokenizer('c2'))
        hits = index.search('alpha alpha', 3)
        expected = math.log(1 + 1.5 / 2.5) * 2 * 2.2 / (2 + 1.2 * (.25 + .75 * 2 / (5 / 3)))
        self.assertEqual(hits[0]['id'], 'd0')
        self.assertAlmostEqual(hits[0]['score'], expected, places=6)
        self.assertEqual(hits, index.search('alpha', 3))

    def test_document_frequency_length_and_empty_query(self):
        index = BM25Index(records('alpha', 'alpha beta beta beta'), Tokenizer('c2'))
        self.assertEqual(index.search('alpha')[0]['id'], 'd0')
        self.assertGreater(index.search('alpha')[0]['score'], 0)
        self.assertEqual(index.search('不存在'), [])
        self.assertEqual(index.search('?!'), [])
        with self.assertRaises(ValueError):
            index.search('alpha', 0)

    def test_ties_and_gram_boundaries(self):
        self.assertEqual(Tokenizer('c2')('甲乙，丙丁 A1'), ['甲乙', '丙丁', 'a1'])
        self.assertEqual(Tokenizer('c3')('甲乙，丙丁戊'), ['丙丁戊'])
        index = BM25Index(records('alpha', 'alpha'), Tokenizer('c2'))
        self.assertEqual([h['id'] for h in index.search('alpha')], ['d0', 'd1'])

    def test_alias_maximum_does_not_double_count(self):
        rows = records('alpha', 'beta', 'alpha beta')
        aliases = [{'left': 'alpha', 'right': 'beta', 'status': 'approved', 'kind': 'exact_alias', 'scope': None}]
        index = BM25Index(rows, Tokenizer('c2'))
        hits = index.search('alpha', aliases=aliases)
        self.assertEqual({h['id'] for h in hits}, {'d0', 'd1', 'd2'})
        score = next(h['score'] for h in hits if h['id'] == 'd2')
        self.assertEqual(score, index.search('alpha')[1]['score'])
        self.assertTrue(index.explain('alpha', aliases)['alias_groups'])

    def test_ambiguous_scoped_and_pending_aliases_do_not_expand(self):
        index = BM25Index(records('alpha', 'beta', 'gamma'), Tokenizer('c2'))
        for relation in [dict(status='pending', scope=None), dict(status='approved', scope='past')]:
            rel = {'left': 'alpha', 'right': 'beta', **relation}
            self.assertEqual(index.search('alpha', aliases=[rel]), index.search('alpha'))
        rels = [{'left': 'alpha', 'right': v, 'status': 'approved', 'scope': None} for v in ['beta', 'gamma']]
        self.assertEqual(index.search('alpha', aliases=rels), index.search('alpha'))

    def test_alias_keeps_original_cross_boundary_character_grams(self):
        index = BM25Index(records('钟离的契约', '摩拉克斯的契约'), Tokenizer('c2'))
        aliases = [{'left': '钟离', 'right': '摩拉克斯', 'status': 'approved', 'scope': None}]
        explanation = index.explain('钟离的契约', aliases)
        self.assertIn('离的', explanation['tokens'])
        self.assertIn('的契', explanation['tokens'])
        self.assertIn(['钟离'], explanation['alias_groups'][0]['tokens'])

    def test_persisted_index_rejects_changed_inputs_and_tampering(self):
        rows = records('alpha', 'beta')
        tokenizer = Tokenizer('c2')
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'index.json'
            index = BM25Index(rows, tokenizer)
            index.save(path)
            restored = BM25Index.load(path, rows, tokenizer)
            self.assertEqual(restored.search('alpha'), index.search('alpha'))
            with self.assertRaises(ValueError):
                BM25Index.load(path, records('changed', 'beta'), tokenizer)
            with self.assertRaises(ValueError):
                BM25Index.load(path, rows, Tokenizer('c3'))
            path.write_text(path.read_text().replace('alpha', 'other'), encoding='utf-8')
            with self.assertRaises(ValueError):
                BM25Index.load(path, rows, tokenizer)
        self.assertNotEqual(corpus_digest(rows), corpus_digest(records('beta', 'alpha')))

    def test_jieba_instances_are_isolated(self):
        try:
            import jieba  # noqa: F401
        except ImportError:
            self.skipTest('optional bm25 dependency not installed')
        with tempfile.TemporaryDirectory() as temp:
            a = Tokenizer('jieba', cache_dir=Path(temp))
            before = a('测试霜华秘境今天开放')
            b = Tokenizer('jieba', ['霜华秘境'], cache_dir=Path(temp))
            self.assertIn('霜华秘境', b('测试霜华秘境今天开放'))
            self.assertEqual(a('测试霜华秘境今天开放'), before)


if __name__ == '__main__':
    unittest.main()
