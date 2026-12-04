"""Factual pass guards and immutable provenance for the offline r024 view."""
from copy import deepcopy
import unittest

from rag.scripts import present_r024_review as presentation


class PresentationTests(unittest.TestCase):
    def row(self, kinds=(), verdict=None, api_status='ok'):
        return {
            'verdict': verdict or ('fail' if kinds else 'pass'),
            'failures': [{'type': kind, 'reason': '原审阅依据', 'criteria': [1]} for kind in kinds],
            'api_status': api_status, 'arm': 'L', 'question_id': 'q',
            'answer_fingerprint': 'fingerprint', 'reason': '原说明', 'criteria': ['pass'],
        }

    def present(self, row):
        return presentation.present(row, 'new_on', '/results/0')

    def test_coverage_and_evidence_notes_do_not_become_factual_errors(self):
        row = self.row(('missing_required_point', 'unsupported_extra_claim'))
        before = deepcopy(row)
        result = self.present(row)
        self.assertEqual(result['factual_check'], 'pass')
        self.assertEqual(len(result['coverage_notes']), 1)
        self.assertEqual(len(result['evidence_notes']), 1)
        self.assertEqual(result['legacy_review'], before)
        result['coverage_notes'][0]['reason'] = '修改派生附注'
        self.assertEqual(row, before)
        self.assertEqual(result['legacy_review'], before)

    def test_factual_error_takes_priority_over_overlapping_notes_and_unusable_status(self):
        result = self.present(self.row(('factual_error', 'missing_required_point',
                                        'unsupported_extra_claim', 'unusable_answer'), api_status='truncated'))
        self.assertEqual(result['factual_check'], 'fail')
        self.assertEqual(result['answer_availability'], 'unusable')
        self.assertEqual(len(result['factual_error_notes']), 1)

    def test_uncertain_and_unusable_answers_cannot_obtain_factual_pass(self):
        cases = [
            (self.row(verdict='uncertain'), 'uncertain'),
            (self.row(('unusable_answer',)), 'not_reviewed'),
            (self.row(('missing_required_point',), api_status='truncated'), 'not_reviewed'),
        ]
        for row, expected in cases:
            with self.subTest(expected=expected, row=row):
                self.assertEqual(self.present(row)['factual_check'], expected)

    def test_missing_unknown_or_duplicate_legacy_labels_are_rejected(self):
        cases = [self.row(verdict='fail'), self.row(('unknown',)),
                 self.row(('missing_required_point', 'missing_required_point')),
                 self.row(('factual_error',), verdict='pass')]
        for row in cases:
            with self.subTest(row=row), self.assertRaises(ValueError):
                self.present(row)

    def panel(self):
        current = []
        baseline = []
        for arm in ('L', 'A', 'A_alias'):
            for qid in range(12):
                row = {**self.row(), 'arm': arm, 'question_id': f'q{qid}', 'mode': 'on',
                       'round': 1, 'sufficiency': 'sufficient', 'citations': {}}
                current.append(row)
        for number in (1, 2, 3):
            for mode in ('off', 'on'):
                baseline.extend({**deepcopy(row), 'mode': mode, 'round': number} for row in current)
        group = {'semantic': {'pass': 36}, 'failures': {
            'by_type': {kind: 0 for kind in presentation.KNOWN_TYPES}}}
        return {'results': current, 'baseline': {'results': baseline}, 'limit_comparison': {
            'conditions': {key: deepcopy(group) for key in presentation.LABELS}}}

    def test_repeated_rounds_do_not_inflate_counts_and_every_original_is_preserved(self):
        source = self.panel()
        before = deepcopy(source)
        rows, groups = presentation.convert(source)
        self.assertEqual(len(rows), 108)
        self.assertEqual([groups[key]['n'] for key in presentation.LABELS], [36, 36, 36])
        for row in rows:
            original = source
            for part in row['source_pointer'].strip('/').split('/'):
                original = original[int(part)] if isinstance(original, list) else original[part]
            self.assertEqual(row['legacy_review'], original)
        self.assertEqual(source, before)

    def test_changed_repeats_and_inconsistent_legacy_summary_are_rejected(self):
        changed = self.panel()
        changed['baseline']['results'][72]['reason'] = '重复轮次判断变化'
        with self.assertRaisesRegex(ValueError, 'Repeated rounds differ'):
            presentation.convert(changed)
        changed = self.panel()
        changed['limit_comparison']['conditions']['new_on']['semantic'] = {'pass': 35, 'fail': 1}
        with self.assertRaisesRegex(ValueError, 'Legacy summary disagrees'):
            presentation.convert(changed)


if __name__ == '__main__':
    unittest.main()
