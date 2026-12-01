"""Source-driven lexicon deltas, provenance and conservative promotion."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from rag.scripts.bm25_lexicon import build_lexicon, import_review, make_review_package


def row(file='a.json', name='霜华使者', alias='北境来客', text='霜华使者又名北境来客。'):
    return {'id': file, 'title': name, 'knowledge_type': 'character_profile',
            'metadata': {'entity': {'name': name, 'type': 'character'}, 'source_family': 'characters',
                         'context': {'chapter': None, 'act': None, 'related_quests': []}},
            'source': {'file': 'parsed/characters/'+file, 'file_sha256': file, 'kind': 'wiki_excerpt', 'snapshot': 'v1'},
            'content': {'turns': [], 'sections': [
                {'field': '全名', 'text': alias, 'pointer': '/full', 'span': {'start': 0, 'end': len(alias)}},
                {'field': '介绍', 'text': text, 'pointer': '/intro', 'span': {'start': 0, 'end': len(text)}}]},
            'text': text}


class LexiconTests(unittest.TestCase):
    def build(self, rows, previous=None):
        return build_lexicon(rows, previous=previous, detect_body=False, segmentation=False)

    def test_clear_names_are_generated_but_aliases_require_review(self):
        lex = self.build([row()])
        self.assertIn('霜华使者', lex['terms'])
        self.assertIn('北境来客', lex['terms'])
        self.assertEqual(lex['aliases'][0]['status'], 'pending')
        self.assertTrue(lex['candidates'][0]['evidence'])
        self.assertTrue(lex['windows'])

    def test_incremental_equals_fresh_after_add_edit_delete(self):
        original = self.build([row(), row('b.json', '远山旅人')])
        changed = [row(alias='寒境访客'), row('c.json', '云间旅人')]
        updated = self.build(changed, original)
        fresh = self.build(changed)
        for key in ['terms', 'candidates', 'aliases', 'windows', 'effective_digest']:
            self.assertEqual(updated[key], fresh[key], key)
        self.assertEqual(updated['delta']['changed_sources'], ['parsed/characters/a.json'])
        self.assertEqual(updated['delta']['deleted_sources'], ['parsed/characters/b.json'])
        self.assertNotIn('远山旅人', updated['terms'])

    def test_snapshot_rename_reuses_content_but_changed_content_does_not(self):
        rows = [row()]
        initial = self.build(rows)
        renamed = deepcopy(rows)
        renamed[0]['id'] = 'new-id'
        renamed[0]['source']['snapshot'] = 'v2'
        result = self.build(renamed, initial)
        self.assertEqual(result['delta']['reused_sources'], 1)
        self.assertEqual(result['effective_digest'], initial['effective_digest'])
        renamed[0]['content']['sections'][1]['text'] = '新正文'
        self.assertEqual(self.build(renamed, initial)['delta']['reused_sources'], 0)

    def test_review_is_bound_to_evidence_and_cannot_add_invented_relations(self):
        lex = self.build([row()])
        package = make_review_package(lex, limit=100)
        candidate = next(i for i in package['items'] if i['category'] == 'alias')
        review = {'package_sha256': package['sha256'], 'reviewer': 'test', 'decisions': [
            {'id': candidate['id'], 'verdict': 'approve', 'reason': 'explicit full-name field'}]}
        reviewed = import_review(lex, package, review)
        self.assertEqual(reviewed['aliases'][0]['status'], 'approved')
        changed = self.build([row(alias='另一个名称')], reviewed)
        self.assertTrue(all(a['status'] != 'approved' for a in changed['aliases']))
        bad = deepcopy(review)
        bad['package_sha256'] = 'changed'
        with self.assertRaises(ValueError):
            import_review(lex, package, bad)
        bad = deepcopy(review)
        bad['decisions'][0]['id'] = 'invented'
        with self.assertRaises(ValueError):
            import_review(lex, package, bad)

    def test_shared_title_is_ambiguous_even_if_review_approves_it(self):
        lex = self.build([row(), row('b.json', '远山旅人')])
        package = make_review_package(lex)
        review = {'package_sha256': package['sha256'], 'reviewer': 'test', 'decisions': [
            {'id': i['id'], 'verdict': 'approve', 'reason': 'test'} for i in package['items']]}
        result = import_review(lex, package, review)
        self.assertTrue(all(a['ambiguous'] for a in result['aliases']))

    def test_real_segmentation_rejects_an_ordinary_phrase_and_restores_scratch(self):
        try:
            import jieba
        except ImportError:
            self.skipTest('optional bm25 dependency not installed')
        with tempfile.TemporaryDirectory() as temp:
            result = build_lexicon([row(name='我想', alias='霜华使者')], detect_body=False,
                                   cache_dir=Path(temp))
            phrase = next(c for c in result['candidates'] if c['surface'] == '我想')
            self.assertFalse(phrase['segmentation']['passed'])
            self.assertNotIn('我想', result['terms'])
            self.assertIn('霜华使者', result['terms'])

    def test_unreviewed_model_guess_does_not_disable_evidenced_alias(self):
        from rag.scripts.bm25_lexicon import refresh
        result = self.build([row()])
        result['aliases'][0]['status'] = 'approved'
        result['aliases'].append({'left': '北境来客', 'right': '造物者', 'entity': 'model:造物者',
                                  'scope': None, 'status': 'pending', 'model_generated': True})
        refresh(result)
        self.assertFalse(result['aliases'][0]['ambiguous'])


if __name__ == '__main__':
    unittest.main()
