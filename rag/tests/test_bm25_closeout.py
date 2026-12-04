"""Small-panel selection, exact reuse and bounded orchestration; no live model."""
from argparse import Namespace
from contextlib import contextmanager, nullcontext, redirect_stdout, redirect_stderr
from copy import deepcopy
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from rag.scripts import bm25_model as model, bm25_probe as probe, full_corpus
from rag.scripts import thinking_probe as thinking, review_thinking_probe as review


def fixture():
    extractor = full_corpus.Extractor({'名称': '测试', '介绍': '原文证据。'},
        'parsed/weapons/a.json', 'weapons', '测试', 800, snapshot='test', source_sha256='a'*64)
    extractor.run()
    corpus = extractor.records
    hit = corpus[0]
    panel = [f'q{i}' for i in range(5)]
    questions = [{'id': q, 'question': q+'？', 'criteria': ['原文'], 'answer': '原文',
                  'sources': [{'file': hit['source']['file'], 'pointer': u['pointer']}
                              for u in probe.schema.iter_units(hit)]} for q in panel]
    retrieval = [{'arm': a, 'question_id': q['id'], 'question': q['question'],
                  'retrieved': [deepcopy(hit) for _ in range(5)], 'source_location': {
                      'hit_at_k': 1, 'matched_locations': 1, 'annotated_locations': 1, 'coverage_at_k': 1.0}}
                 for q in questions for a in ['A', 'B']]
    support = {'reviewer': 'explicit test review', 'questions': {q: {
        'evidence_ids': [h['id'] for h in corpus], 'criteria': [
            {'criterion': 1, 'evidence_ids': [hit['id']], 'reason': '原文支持'}]}
        for q in panel[:3]}}
    rows = model.closeout_rows({'questions': questions}, corpus, retrieval, panel, panel[:3], support)
    return questions, corpus, retrieval, panel, support, rows


class SelectionTests(unittest.TestCase):
    def test_oracle_uses_only_whole_source_matched_chunks_and_no_reference_in_prompt(self):
        questions, corpus, _, _, _, rows = fixture()
        self.assertEqual(len(rows), 13)
        self.assertEqual([r['retrieved'] for r in rows if r['arm'] == 'Oracle'], [corpus]*3)
        payload = model.mvp.make_messages(rows[-1]['question'], rows[-1]['retrieved'])
        self.assertNotIn('criteria', json.dumps(payload))
        self.assertNotIn('reference_answer', json.dumps(payload))

    def test_bad_panel_unknown_support_and_bad_quotes_are_rejected(self):
        qs, corpus, retrieval, panel, support, _ = fixture()
        for ids, oracle in [(panel[:4], panel[:3]), (panel, panel[:2]), (panel, ['x', 'q1', 'q2'])]:
            with self.assertRaises(ValueError):
                model.closeout_rows({'questions': qs}, corpus, retrieval, ids, oracle, support)
        for mutate in [lambda s: s['questions']['q0'].update(evidence_ids=['unknown']),
                       lambda s: s['questions']['q0'].update(criteria=[]),
                       lambda s: s['questions']['q0']['criteria'][0].update(
                           quotes=[{'evidence_id': corpus[0]['id'], 'text': '不存在的引文'}])]:
            invalid = deepcopy(support)
            mutate(invalid)
            with self.assertRaises(ValueError):
                model.closeout_rows({'questions': qs}, corpus, retrieval, panel, panel[:3], invalid)

    def test_reuse_requires_matching_generation_identity_evidence_order_and_reference(self):
        row = fixture()[-1][0]
        old = {**deepcopy(row), 'answer': {'status': 'ok'}}
        payload = {'messages': ['原文'], 'seed': 42}
        self.assertTrue(model.reusable_closeout(row, old, payload, payload, True))
        self.assertFalse(model.reusable_closeout(row, old, payload, payload, False))
        self.assertFalse(model.reusable_closeout(row, old, payload, {**payload, 'seed': 1}, True))
        for changed in [{**old, 'criteria': ['不同']}, {**old, 'answer': {'status': 'truncated'}},
                        {**old, 'reference_answer': '不同'}]:
            self.assertFalse(model.reusable_closeout(row, changed, payload, payload, True))
        altered = deepcopy(old)
        extractor = full_corpus.Extractor({'名称': '另一份', '介绍': '不同原文。'},
            'parsed/weapons/b.json', 'weapons', '另一份', 800, snapshot='test', source_sha256='b'*64)
        extractor.run()
        altered['retrieved'][0] = extractor.records[0]
        same_order = deepcopy(row)
        same_order['retrieved'][0] = extractor.records[0]
        self.assertTrue(model.reusable_closeout(same_order, altered, payload, payload, True))
        altered['retrieved'].reverse()
        self.assertFalse(model.reusable_closeout(same_order, altered, payload, payload, True))


class ExecutionTests(unittest.TestCase):
    def execute(self, root, identity_error=False, overflow=False, api_error=False, preflight=False, config_error=None):
        _, corpus, _, panel, support, rows = fixture()
        prior, old, run = root/'retrieval', root/'old', root/'new'
        prior.mkdir(); old.mkdir(); run.mkdir()
        (old/'round-1-on').mkdir()
        (root/'rag').mkdir()
        write = lambda p, value: p.write_text(json.dumps(value), encoding='utf-8')
        write(root/'rag/catalog.json', {'raw_input': {'path': 'raw'}})
        write(root/'corpus.json', corpus)
        write(root/'questions.json', {})
        write(root/'oracle.json', support)
        write(root/'config.json', {})
        write(old/'round-1-on/service-ready.json', {})
        template = thinking.mode_payload({'temperature': 0, 'seed': 42, 'model': 'test'}, 'on', 4096)
        historical, events = [], []
        for row in rows[:10]:
            if row['arm'] != 'A' or row['question_id'] == 'q0':
                continue
            historical.append({**deepcopy(row), 'answer': {'status': 'ok', 'text': '旧答'}})
            events.append({'event': 'request', 'sample': '1:on:A:'+row['question_id'],
                           'payload': {**template, 'messages': model.mvp.make_messages(row['question'], row['retrieved'])}})
        for name, values in [('results.jsonl', historical), ('api.jsonl', events)]:
            (old/name).write_text(''.join(json.dumps(v)+'\n' for v in values), encoding='utf-8')
        (prior/'results.jsonl').write_text('', encoding='utf-8')
        write(prior/'summary.json', {'parameters': {'k1': 1.2, 'b': .75, 'top_k': 5,
              'corpus': str(root/'corpus.json'), 'questions': str(root/'questions.json'),
              'corpus_sha256': probe.file_sha(root/'corpus.json'),
              'questions_sha256': probe.file_sha(root/'questions.json')}})
        manifest = {'parameters': {'action': 'compare-thinking', 'final_token_limit': 4096,
                    'thinking_token_limit': 1024, 'selected_modes': ['on'], 'repeats': 1,
                    'transport_timeout_seconds': 300, 'historical_parameters': {'effective_config': {
                        'base_url': 'http://localhost/v1', 'model': 'test', 'api_key_env': None}}}}
        @contextmanager
        def output(*a, **kw):
            yield run
        def loaded(path):
            return (prior, {'parameters': {'action': 'evaluate'}}) if path == prior else (old, manifest)
        args = Namespace(retrieval_run=prior, answer_run=old, oracle_review=root/'oracle.json',
                         start_service=True, question_ids=panel, oracle_question_ids=panel[:3],
                         config=root/'config.json', output_dir=None, preflight_only=preflight)
        response = {'status': 'error' if api_error else 'ok', 'text': '新答'}
        config = manifest['parameters']['historical_parameters']['effective_config'].copy()
        if config_error == 'override':
            config = {}
        elif config_error == 'model':
            config['model'] = 'different-model'
        with patch.object(probe, 'PROJECT', root), patch.object(probe, 'load_run', side_effect=loaded), \
             patch.object(probe, 'load_corpus', return_value=corpus), \
             patch.object(model, 'closeout_rows', return_value=rows), \
             patch.object(review, 'verify_sources', return_value={}), \
             patch.object(model, 'load_settings', return_value={}), \
             patch.object(model, 'api_config', return_value=config), \
             patch.object(thinking, 'validate_identity', side_effect=ValueError('changed weight') if identity_error else None), \
             patch.object(probe, 'new_run', side_effect=output), \
             patch.object(model, 'service', return_value=nullcontext(({}, {}))), \
             patch.object(thinking.gpu, 'keep_awake', return_value=nullcontext()), \
             patch.object(thinking, 'native_json', side_effect=lambda c, path, p: {'prompt': 'x'} if path == '/apply-template' else {'tokens': [0]*(17000 if overflow else 10)}), \
             patch.object(thinking, 'stream_chat', return_value=response) as chat, \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            if overflow or api_error or config_error:
                with self.assertRaises((ValueError, RuntimeError)):
                    model.closeout(args)
            else:
                model.closeout(args)
            return chat.call_count, probe.read(run/'summary.json') if (run/'summary.json').exists() else {}

    def test_four_reuses_make_nine_calls_and_identity_mismatch_makes_thirteen(self):
        for mismatch, expected in [(False, 9), (True, 13)]:
            with tempfile.TemporaryDirectory() as temp:
                calls, summary = self.execute(Path(temp), identity_error=mismatch)
                self.assertEqual(calls, expected)
                self.assertEqual(summary['new_model_calls'], expected)
                self.assertEqual(summary['reused_results'], 13-expected)

    def test_overflow_and_preflight_make_no_generation_calls(self):
        for options in [{'overflow': True}, {'preflight': True}]:
            with tempfile.TemporaryDirectory() as temp:
                calls, summary = self.execute(Path(temp), **options)
                self.assertEqual(calls, 0)
                self.assertEqual(summary['new_model_calls'], 0)

    def test_api_failure_is_saved_once_without_retry(self):
        with tempfile.TemporaryDirectory() as temp:
            calls, summary = self.execute(Path(temp), api_error=True)
            self.assertEqual(calls, 1)
            self.assertEqual(summary['results'], 1)
            self.assertEqual(summary['normal_completion'], 0)

    def test_override_only_config_and_model_change_fail_before_generation(self):
        for kind in ['override', 'model']:
            with tempfile.TemporaryDirectory() as temp:
                calls, summary = self.execute(Path(temp), config_error=kind)
                self.assertEqual(calls, 0)
                self.assertEqual(summary, {})


class ReviewTests(unittest.TestCase):
    def test_complete_panel_uses_existing_judgements_and_rejects_missing_sample(self):
        _, _, _, panel, _, rows = fixture()
        for row in rows:
            row['answer'] = {'text': '答复', 'status': 'ok'}
        decisions = {'reviewer': 'test', 'policy': 'explicit', 'decisions': {
            review.fingerprint(r): {'verdict': 'pass', 'criteria': ['pass'],
                'reason': '明确审阅', 'sufficiency': 'sufficient', 'failures': []} for r in rows},
            'comparisons': {q: {'ab': '逐题比较', 'oracle': '逐题诊断'} for q in panel}}
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            prior, output = root/'prior', root/'review'
            prior.mkdir(); output.mkdir()
            (prior/'results.jsonl').write_text(''.join(probe.canonical(r)+'\n' for r in rows), encoding='utf-8')
            probe.write(prior/'summary.json', {'new_model_calls': 9, 'reused_results': 4})
            probe.write(root/'decisions.json', decisions)
            args = Namespace(baseline_run=None, baseline_review=None,
                             decisions=root/'decisions.json', raw_root=root/'raw')
            manifest = {'parameters': {'panel': panel, 'oracle_panel': panel[:3]}}
            @contextmanager
            def run(*a, **kw):
                yield output
            validation = {'raw_files_verified': 1, 'unique_chunks_verified': 1, 'source_spans_verified': 1}
            with patch.object(probe, 'new_run', side_effect=run), \
                 patch.object(review, 'verify_sources', return_value=validation):
                review.review_closeout(args, prior, manifest)
            result = probe.read(output/'semantic-review.json')
            self.assertEqual([result['presentation']['by_arm'][a]['n'] for a in ['A', 'B', 'Oracle']], [5, 5, 3])
            self.assertEqual(result['user_acceptance'], 'not_reviewed')
            self.assertEqual(result['retrieval_source_location']['A']['matched'], 5)
            key = review.fingerprint(rows[0])
            decisions['historical_judgement_sources'] = {key: {'run': str(output)}}
            decisions['decisions'][key]['reason'] = '改写历史判断'
            (root/'decisions.json').write_text(probe.canonical(decisions), encoding='utf-8')
            with patch.object(probe, 'load_run', return_value=(output, {})), \
                 patch.object(review, 'verify_sources', return_value=validation):
                with self.assertRaisesRegex(ValueError, 'historical judgement changed'):
                    review.review_closeout(args, prior, manifest)
            (prior/'results.jsonl').write_text(''.join(probe.canonical(r)+'\n' for r in rows[:-1]), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'complete'):
                review.review_closeout(args, prior, manifest)


if __name__ == '__main__':
    unittest.main()
