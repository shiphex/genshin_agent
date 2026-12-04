import unittest
from copy import deepcopy
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
from unittest.mock import patch

from rag.scripts import answer_failure_analysis as failure
from rag.scripts import review_thinking_probe as review
from rag.scripts import bm25_probe as probe, thinking_probe as thinking


class FailureAnalysisTests(unittest.TestCase):
    def row(self):
        return {'criteria': ['要点'], 'retrieved': [], 'answer': {'text': '回答', 'status': 'ok'}}

    def judgement(self):
        return {'verdict': 'fail', 'failures': [
            {'type': 'missing_required_point', 'reason': '遗漏要点', 'criteria': [1]},
            {'type': 'unusable_answer', 'reason': '仅有草稿', 'answer_quote': '回答'}]}

    def test_multilabel_counts_one_total_failure_and_two_reasons(self):
        j = self.judgement()
        failure.validate(self.row(), j, required=True)
        summary = failure.summarize([j, {'verdict': 'pass', 'failures': []}])
        self.assertEqual(summary['fail_total'], 1)
        self.assertEqual(sum(summary['by_type'].values()), 2)
        self.assertEqual(sum(summary['combinations'].values()), 1)

    def test_required_classification_rejects_missing_labels_but_legacy_is_readable(self):
        failure.validate(self.row(), {'verdict': 'fail'}, required=False)
        with self.assertRaises(ValueError):
            failure.validate(self.row(), {'verdict': 'fail'}, required=True)

    def test_invalid_or_duplicate_labels_and_unlocated_reasons_are_rejected(self):
        for change in ('unknown', 'duplicate', 'quote', 'criterion', 'location', 'pass'):
            j = self.judgement()
            if change == 'unknown': j['failures'][0]['type'] = 'guess'
            if change == 'duplicate': j['failures'].append(deepcopy(j['failures'][0]))
            if change == 'quote': j['failures'][1]['answer_quote'] = '不存在的原句'
            if change == 'criterion': j['failures'][0]['criteria'] = [2]
            if change == 'location': j['failures'][0].pop('criteria')
            if change == 'pass': j['verdict'] = 'pass'
            with self.subTest(change=change), self.assertRaises(ValueError):
                failure.validate(self.row(), j, required=True)

    def test_historical_verdict_and_criteria_cannot_change_when_adding_labels(self):
        old = [{'answer_fingerprint': 'f', 'verdict': 'fail', 'criteria': ['fail'], 'reason': '原判'}]
        new = deepcopy(old)
        new[0]['failures'] = self.judgement()['failures']
        failure.verify_history(new, old)
        new[0]['verdict'] = 'pass'
        with self.assertRaises(ValueError):
            failure.verify_history(new, old)

    def test_classified_review_reports_total_and_overlap_and_legacy_remains_valid(self):
        row = {**self.row(), 'round': 1, 'mode': 'on', 'arm': 'L', 'question_id': 'q',
               'question': '题', 'reference_answer': '答'}
        judgement = {**self.judgement(), 'reason': '原判', 'criteria': ['fail']}
        decisions = {'reviewer': 'test', 'policy': 'test', 'failure_taxonomy': 'v1',
                     'decisions': {review.fingerprint(row): judgement}}
        result = review.assemble([row], decisions)
        self.assertEqual(result['failure_by_mode']['on']['fail_total'], 1)
        self.assertEqual(result['failure_taxonomy'], 'v1')
        decisions['failure_taxonomy'] = 'unknown'
        with self.assertRaises(ValueError):
            review.assemble([row], decisions)
        decisions['failure_taxonomy'] = 'v1'
        del decisions['decisions'][review.fingerprint(row)]['failures']
        with self.assertRaises(ValueError):
            review.assemble([row], decisions)

    def test_limit_comparison_requires_the_complete_original_panel(self):
        row = {**self.row(), 'round': 1, 'mode': 'on', 'arm': 'L', 'question_id': 'q',
               'question': '题', 'reference_answer': '答'}
        other = {**row, 'question_id': 'other'}
        score = {**row, 'verdict': 'fail', 'reason': '理由', 'failures': self.judgement()['failures']}
        with self.assertRaises(ValueError):
            failure.comparison([row], [score], [row, other], [score, {**score, 'question_id': 'other'}])
        result = failure.comparison([row], [score], [row], [score])
        self.assertEqual(len(result['previously_normal']), 1)
        self.assertTrue(result['samples'][0]['text_identical'])

    def test_real_review_cli_seals_new_and_historical_classifications(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root/'rag').mkdir()
            for name in ('pyproject.toml', 'uv.lock'):
                (root/name).write_text('', encoding='utf-8')
            probe.write(root/'rag/catalog.json', {'schema_version': 2, 'baseline_id': 'test', 'datasets': {}, 'files': {}})
            base_row = {**self.row(), 'round': 1, 'mode': 'on', 'arm': 'L', 'question_id': 'q',
                        'question': '题', 'reference_answer': '答'}
            base_row['answer'].update(started_monotonic=1, server_idle_monotonic=2, elapsed_seconds=1,
                                      final_tokens=2, reasoning_text_tokens=1)
            expanded = deepcopy(base_row)
            expanded['answer']['text'] = '扩容回答'
            judge = {'verdict': 'fail', 'criteria': ['fail'], 'reason': '漏项',
                     'failures': [{'type': 'missing_required_point', 'reason': '漏项', 'criteria': [1]}]}
            decisions = {'reviewer': 'test', 'policy': 'test', 'failure_taxonomy': 'v1',
                         'decisions': {review.fingerprint(r): deepcopy(judge) for r in (base_row, expanded)}}
            decision_path = root/'decisions.json'
            probe.write(decision_path, decisions)
            parameters = {'final_token_limit': 1536, 'thinking_token_limit': 1024,
                          'historical_parameters': {'effective_config': {'temperature': 0, 'seed': 42}}}
            with patch.object(probe, 'PROJECT', root), redirect_stdout(io.StringIO()) as output:
                with probe.new_run('compare-thinking', [], parameters) as baseline:
                    (baseline/'results.jsonl').write_text(probe.canonical(base_row)+'\n', encoding='utf-8')
                historical = review.assemble([base_row], decisions)
                with probe.new_run('thinking-answer-review', [], {'answers_sha256': probe.file_sha(baseline/'results.jsonl')}) as old_review:
                    probe.write(old_review/'semantic-review.json', historical)
                with probe.new_run('compare-thinking', [], {**parameters, 'final_token_limit': 4096}) as current:
                    (current/'results.jsonl').write_text(probe.canonical(expanded)+'\n', encoding='utf-8')
                    summary = thinking.summarize_results([expanded], [], [])
                    resources = summary.pop('request_resources')
                    probe.write(current/'summary.json', summary)
                    (current/'request-resources.jsonl').write_text(''.join(probe.canonical(r)+'\n' for r in resources), encoding='utf-8')
                self.assertEqual(review.main(['--run', str(current), '--decisions', str(decision_path),
                    '--raw-root', str(root), '--baseline-run', str(baseline), '--baseline-review', str(old_review)]), 0)
                result_path = Path(output.getvalue().splitlines()[-1])
                _, manifest = probe.load_run(result_path)
                self.assertEqual(manifest['execution_status'], 'completed')
                result = probe.read(result_path/'semantic-review.json')
                self.assertEqual(result['baseline']['failure_by_mode']['on']['fail_total'], 1)
                self.assertEqual(result['limit_comparison']['conditions']['new_on']['failures']['fail_total'], 1)
                self.assertIn('新思考 4096', (result_path/'report.md').read_text(encoding='utf-8'))
