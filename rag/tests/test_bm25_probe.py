"""Offline probe runs, source identities and bounded model proposal parsing."""
from contextlib import redirect_stdout, redirect_stderr
from argparse import Namespace
from copy import deepcopy
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from rag.scripts import bm25_probe as probe, bm25_model as model, full_corpus
from rag.scripts.bm25 import canonical, digest


class ProposalTests(unittest.TestCase):
    def test_only_literal_evidence_is_accepted_and_never_auto_approved(self):
        window = {'id': 'a'*64, 'evidence': {'text': '霜华使者又名北境来客。', 'file': 'parsed/a.json'}}
        value = {'window_id': 'a'*16, 'left': '北境来客', 'right': '霜华使者',
                 'kind': 'exact_alias', 'scope': None, 'quote': window['evidence']['text']}
        answer = {'status': 'ok', 'text': canonical({'aliases': [value], 'terms': []})}
        aliases, _, errors = model.parse_proposals(answer, [window])
        self.assertFalse(errors)
        self.assertEqual(aliases[0]['status'], 'pending')
        value['right'] = '凭记忆新增'
        answer['text'] = canonical({'aliases': [value]})
        aliases, _, errors = model.parse_proposals(answer, [window])
        self.assertFalse(aliases)
        self.assertIn('unsupported_relation', errors)
        for bad in [dict(status='error'), dict(status='ok', text='not json')]:
            self.assertTrue(model.parse_proposals(bad, [window])[2])

    def test_alias_arm_selection_has_deterministic_ties(self):
        arms = {name: dict(source_location_macro_coverage_at_k=.5, source_location_hit_at_k=.6,
                           source_location_micro_coverage_at_k=.4) for name in ['L', 'A', 'A_alias', 'B', 'B_alias']}
        self.assertEqual(model.answer_arms({'arms': arms}), ['L', 'A', 'A_alias'])

    def test_transport_records_raw_usage_and_does_not_accept_empty_content(self):
        config = {'model': 'test', 'max_tokens': 10, 'temperature': 0}
        response = {'choices': [{'message': {'content': None}, 'finish_reason': 'stop'}],
                    'usage': {'prompt_tokens': 7, 'completion_tokens': 2}}
        output = io.StringIO()
        with patch.object(model.mvp, 'api_request', return_value=response):
            result = model.observed_chat(config, [], output, 'test')
        self.assertEqual(result['status'], 'incomplete')
        self.assertEqual(result['usage'], response['usage'])
        events = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(events[1]['response'], response)


class RunTests(unittest.TestCase):
    def test_real_evaluation_persists_separate_arms_and_rejects_tampering(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root/'rag').mkdir()
            (root/'rag/catalog.json').write_text(canonical({'schema_version': 2, 'baseline_id': 'test',
                                                           'datasets': {}, 'files': {}}), encoding='utf-8')
            for name in ['pyproject.toml', 'uv.lock']:
                (root/name).write_text('', encoding='utf-8')
            extractor = full_corpus.Extractor({'名称': '霜华剑', '介绍': '记录远山旅人。'},
                'parsed/weapons/a.json', 'weapons', '霜华剑', 800,
                snapshot='test-snapshot', source_sha256='a'*64)
            extractor.run()
            corpus = root/'corpus.jsonl'
            corpus.write_text(''.join(canonical(r)+'\n' for r in extractor.records), encoding='utf-8')
            questions = root/'questions.json'
            document = {'version': 'test', 'dataset': 'test', 'source_snapshot': 'test-snapshot', 'questions': [
                {'id': 'q1', 'type': 'fact', 'difficulty': 'easy', 'question': '霜华剑记录谁？',
                 'sources': [{'file': 'parsed/weapons/a.json', 'pointer': '/介绍'}]}]}
            questions.write_text(canonical(document), encoding='utf-8')
            lexicon = {'corpus_file_sha256': probe.file_sha(corpus), 'terms': [], 'structured_terms': [], 'aliases': [], 'candidates': []}
            sink = io.StringIO()
            with patch.object(probe, 'PROJECT', root), redirect_stdout(sink), redirect_stderr(sink):
                with probe.new_run('lexicon', [corpus], {}) as prior:
                    probe.write(prior/'lexicon.json', lexicon)
                args = Namespace(corpus=corpus, questions=questions, lexicon_run=prior,
                                 output_dir=None, timing_rounds=1)
                with patch.object(probe, 'arm_specs', return_value=[('C2', 'c2', []), ('C3', 'c3', [])]):
                    probe.evaluate(args)
                run = root/'rag/data/outputs/bm25/r002'
                probe.load_run(run)
                summary = probe.read(run/'summary.json')
                self.assertEqual(len(summary['arms']), 5)
                self.assertEqual(summary['arms']['L']['expected_questions'], 1)
                self.assertEqual(probe.read(run/'panel.json')['ids'], ['q1'])
                # Unchanged input reuses persistent indexes, independently of
                # alias state. A corpus update rebuilds them through one command.
                args.previous_run = run
                with patch.object(probe, 'arm_specs', return_value=[('C2', 'c2', []), ('C3', 'c3', [])]):
                    reused = probe.evaluate(args)
                    self.assertTrue(probe.read(reused/'summary.json')['arms']['C2']['index_reused'])
                    args.previous_run = reused
                    original_build = probe.lex.build_lexicon
                    with patch.object(probe.lex, 'build_lexicon', side_effect=lambda rows, **kw:
                            original_build(rows, previous=kw.get('previous'), detect_body=False, segmentation=False)):
                        args.corpus = root/'new-corpus.jsonl'
                        changed = deepcopy(extractor.records)
                        changed[0]['source']['snapshot'] = 'test-snapshot'
                        changed[0]['title'] += '新增标题'
                        # Title is presentation data; schema IDs do not bind it.
                        args.corpus.write_text(''.join(canonical(r)+'\n' for r in changed), encoding='utf-8')
                        updated = probe.update(args)
                    self.assertFalse(probe.read(updated/'summary.json')['arms']['C2']['index_reused'])
                (run/'summary.json').write_text('{}', encoding='utf-8')
                with self.assertRaises(ValueError):
                    probe.load_run(run)
                lexicon['corpus_file_sha256'] = 'stale'
                with self.assertRaises(ValueError):
                    probe.validate_lexicon_corpus(lexicon, corpus)

    def test_failed_and_interrupted_runs_keep_distinct_terminal_records(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root/'rag').mkdir()
            (root/'rag/catalog.json').write_text(canonical({'schema_version': 2, 'baseline_id': 'test',
                                                           'datasets': {}, 'files': {}}), encoding='utf-8')
            for name in ['pyproject.toml', 'uv.lock']:
                (root/name).write_text('', encoding='utf-8')
            with patch.object(probe, 'PROJECT', root), redirect_stdout(io.StringIO()):
                for error, status in [(ValueError, 'failed'), (KeyboardInterrupt, 'interrupted')]:
                    with self.assertRaises(error):
                        with probe.new_run('test', [], {}) as run:
                            probe.write(run/'partial.json', {'preserved': True})
                            raise error()
                    self.assertEqual(probe.read(run/'run_manifest.json')['execution_status'], status)
                    self.assertTrue((run/'partial.json').is_file())
                with patch.object(probe.catalog, 'seal_inputs', side_effect=OSError('seal failed')):
                    with self.assertRaises(OSError):
                        with probe.new_run('test', [], {}):
                            self.fail('must not execute after seal failure')
                failed = root/'rag/data/outputs/bm25/r003/run_manifest.json'
                self.assertEqual(probe.read(failed)['execution_status'], 'failed')


if __name__ == '__main__':
    unittest.main()
