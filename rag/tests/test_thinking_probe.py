"""Bounded streaming, GPU missing values and replay isolation without a real GPU."""
from contextlib import contextmanager, redirect_stdout, redirect_stderr
from argparse import Namespace
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import unittest
from unittest.mock import patch

from rag.scripts import thinking_probe as thinking, gpu_telemetry as gpu
from rag.scripts import bm25_probe as probe
from rag.scripts import review_thinking_probe as review
from rag.scripts import thinking_recovery as recovery


@contextmanager
def fake_api(chunks):
    payloads = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, *_):
            pass

        def reply(self, value):
            data = json.dumps(value).encode()
            self.send_response(200)
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self.reply([{'is_processing': False, 'next_token': {'n_decoded': 9}}])

        def do_POST(self):
            value = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            payloads.append((self.path, value))
            if self.path == '/tokenize':
                self.reply({'tokens': [ord(c) for c in value['content']]})
            elif self.path == '/detokenize':
                self.reply({'content': ''.join(chr(c) for c in value['tokens'])})
            else:
                events = [*chunks, {'choices': [{'delta': {}, 'finish_reason': 'stop'}]},
                          {'choices': [], 'usage': {'completion_tokens': 9}}]
                data = ''.join('data: '+json.dumps(e)+'\n\n' for e in events).encode()
                data += b'data: [DONE]\n\n'
                self.send_response(200)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    worker = threading.Thread(target=server.serve_forever)
    worker.start()
    try:
        yield {'base_url': f'http://127.0.0.1:{server.server_port}/v1', 'timeout': 2,
               'api_key_env': None}, payloads
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=3)
        if worker.is_alive():
            raise AssertionError('fake HTTP worker leaked')


def delta(**values):
    return {'choices': [{'delta': values, 'finish_reason': None}]}


class StreamingTests(unittest.TestCase):
    def test_reasoning_is_separate_and_multichunk_chinese_is_counted(self):
        with fake_api([delta(reasoning_content='思考内容'), delta(content='你'), delta(content='好')]) as (config, calls):
            result = thinking.stream_chat(config, {'model': 'test', 'messages': []}, io.StringIO(), 'q', 10)
        self.assertEqual(result['text'], '你好')
        self.assertEqual(result['reasoning_content'], '思考内容')
        self.assertEqual(result['final_tokens'], 2)
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(result['usage']['completion_tokens'], 9)
        self.assertTrue(calls[0][1]['stream'])

    def test_cap_cancels_and_preserves_raw_excess_instead_of_claiming_success(self):
        log = io.StringIO()
        with fake_api([delta(reasoning_content='想'), delta(content='甲乙丙丁戊')]) as (config, _):
            result = thinking.stream_chat(config, {'model': 'test'}, log, 'q', 3)
        self.assertEqual(result['text'], '甲乙丙')
        self.assertEqual(result['final_tokens'], 3)
        self.assertEqual(result['received_text'], '甲乙丙丁戊')
        self.assertEqual(result['status'], 'truncated')
        self.assertEqual(result['stop_reason'], 'final_token_limit')
        self.assertIn('甲乙丙丁戊', log.getvalue())
        self.assertGreaterEqual(result['cancellation_seconds'], 0)

    def test_reasoning_only_is_not_a_success(self):
        with fake_api([delta(reasoning_content='只有思考')]) as (config, _):
            result = thinking.stream_chat(config, {'model': 'test'}, io.StringIO(), 'q', 10)
        self.assertEqual(result['status'], 'incomplete')

    def test_http_error_is_preserved_and_slot_cleanup_is_observed(self):
        with fake_api([{'error': {'message': 'injected failure'}}]) as (config, _):
            result = thinking.stream_chat(config, {}, io.StringIO(), 'q', 10)
        self.assertEqual(result['status'], 'error')
        self.assertEqual(result['error_type'], 'ValueError')
        self.assertIsNotNone(result['server_idle_monotonic'])

    def test_mode_payload_only_changes_thinking_and_total_protection(self):
        original = {'model': 'test', 'messages': [{'role': 'user', 'content': '原文'}],
                    'temperature': 0, 'max_tokens': 1536, 'thinking_budget_tokens': 0,
                    'chat_template_kwargs': {'enable_thinking': False}}
        before = json.dumps(original)
        off, on = (thinking.mode_payload(original, mode) for mode in ['off', 'on'])
        self.assertEqual(off['messages'], on['messages'])
        self.assertEqual(on['max_tokens'], 3072)
        self.assertEqual(on['thinking_budget_tokens'], 1024)
        self.assertEqual(off['max_tokens'], 1536)
        self.assertEqual(json.dumps(original), before)

    def test_expanded_budget_keeps_prompt_and_thinking_budget(self):
        original = {'messages': [{'role': 'user', 'content': '原文'}], 'temperature': 0, 'seed': 42}
        payload = thinking.mode_payload(original, 'on', 4096)
        self.assertEqual(payload['max_tokens'], 5632)
        self.assertEqual(payload['thinking_budget_tokens'], 1024)
        self.assertEqual(payload['messages'], original['messages'])
        self.assertEqual(payload['temperature'], 0)
        with self.assertRaises(ValueError):
            thinking.mode_payload(original, 'on', 0)


class TelemetryTests(unittest.TestCase):
    def test_windows_execution_request_restores_previous_state_after_failure(self):
        calls = []

        def setter(flags):
            calls.append(flags)
            return 0x80000002 if len(calls) == 1 else 0x80000001

        with self.assertRaisesRegex(RuntimeError, 'injected'):
            with gpu.keep_awake(setter) as active:
                self.assertTrue(active)
                raise RuntimeError('injected')
        self.assertEqual(calls, [0x80000001, 0x80000002])

    def test_failed_windows_execution_request_is_not_reported_as_active(self):
        with self.assertRaisesRegex(OSError, 'execution request failed'):
            with gpu.keep_awake(lambda flags: 0):
                self.fail('must not enter')

    def test_missing_fields_are_null_and_units_are_explicit(self):
        row = gpu.parse_sample('0, GPU-test, 8192, 900, 27, 42, 40, 210, 405, [N/A], P8')
        self.assertEqual(row['memory_used_mib'], 900)
        self.assertIsNone(row['power_watts'])
        self.assertEqual(row['memory_controller_percent'], 42)
        with self.assertRaises(ValueError):
            gpu.parse_sample('bad,row')

    def test_time_weighted_summary_clips_to_window_and_does_not_fill_missing(self):
        samples = [{'monotonic': t, 'gpu_percent': x, 'power_watts': None}
                   for t, x in [(0, 10), (1, 30), (3, 90)]]
        result = gpu.summarize(samples, .5, 2)
        self.assertAlmostEqual(result['gpu_percent']['time_weighted_mean'], (10*.5+30)/1.5)
        self.assertIsNone(result['power_watts']['time_weighted_mean'])
        self.assertEqual(result['gpu_percent']['sample_peak'], 30)

    def test_owned_sampler_stops_and_joins_reader_after_exception(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)/'gpu.jsonl'
            code = "import time; print('0, GPU-test, 8192, 900, 27, 42, 40, 210, 405, [N/A], P8', flush=True); time.sleep(30)"
            sampler = gpu.GpuSampler(path, 200, command=[sys.executable, '-u', '-c', code])
            with self.assertRaisesRegex(RuntimeError, 'injected'):
                with sampler:
                    raise RuntimeError('injected')
            self.assertIsNotNone(sampler.process.poll())
            self.assertFalse(sampler.reader.is_alive())
            self.assertTrue(path.is_file())


class ReplayTests(unittest.TestCase):
    def test_resume_reuses_only_contiguous_complete_round_pairs(self):
        rows = [dict(round=1, mode=mode, arm='L', question_id='q', answer={'status': 'ok'})
                for mode in ('off', 'on')]
        rows.append(dict(round=2, mode='on', arm='L', question_id='q', answer={'status': 'ok'}))
        self.assertEqual(recovery.completed_rounds(rows, [('L', 'q')]), 1)
        self.assertEqual(recovery.completed_rounds(rows[1:], [('L', 'q')]), 0)
        rows[0]['question_id'] = 'changed'
        with self.assertRaisesRegex(ValueError, 'sample ordering'):
            recovery.completed_rounds(rows, [('L', 'q')])

    def test_resume_rejects_changed_archived_input_before_reading_results(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            run = root/'rag/data/outputs/bm25/failed'
            run.mkdir(parents=True)
            original = root/'rag/data/outputs/bm25/original'
            (root/'input.txt').write_text('changed', encoding='utf-8')
            probe.write(run/'run_manifest.json', {'execution_status': 'failed', 'parameters': {
                'action': 'compare-thinking', 'answer_run': str(original), 'config_sha256': 'config',
                'final_token_limit': 1536, 'thinking_token_limit': 1024},
                'inputs': [{'path': 'input.txt', 'sha256': '0'*64}]})
            with patch.object(probe, 'PROJECT', root):
                with self.assertRaisesRegex(ValueError, 'sealed input or executed source'):
                    recovery.load_resume(run, original, [], 3, 'config', thinking.mode_payload)

    def test_three_rounds_use_six_fresh_blocks_and_216_formal_calls(self):
        self._orchestration(False)

    def test_expanded_single_mode_runs_exactly_36_calls(self):
        self._orchestration(False, expanded=True)

    def test_api_failure_preserves_partial_run_and_cleans_owned_block(self):
        self._orchestration(True)

    def _orchestration(self, inject_failure, expanded=False):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root/'rag').mkdir()
            (root/'rag/catalog.json').write_text(json.dumps({'schema_version': 2, 'baseline_id': 'test',
                                                            'datasets': {}, 'files': {}}), encoding='utf-8')
            for name in ('pyproject.toml', 'uv.lock'):
                (root/name).write_text('', encoding='utf-8')
            config = {'base_url': 'http://127.0.0.1:8000/v1', 'model': 'test', 'timeout': 180}
            config_path = root/'config.json'
            config_path.write_text(json.dumps(config), encoding='utf-8')
            opened, closed, samples = [], [], []

            @contextmanager
            def owned_service(config_path, run, start):
                opened.append(run.name)
                try:
                    yield config, {}
                finally:
                    closed.append(run.name)

            @contextmanager
            def no_sleep():
                yield False

            class Sampler:
                def __init__(self, *args):
                    self.samples, self.errors = [], []

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    pass

                def check(self):
                    pass

            def answer(config, payload, log, sample, final_limit=1536):
                samples.append(sample)
                if expanded:
                    self.assertEqual(final_limit, 4096)
                    self.assertEqual(config['timeout'], 300)
                    self.assertEqual(payload['max_tokens'], 5632)
                return {'text': 'answer', 'status': 'error' if inject_failure and len(samples) == 2 else 'ok',
                        'started_monotonic': 1, 'server_idle_monotonic': 2, 'elapsed_seconds': 1,
                        'final_tokens': 1, 'reasoning_text_tokens': 1}

            sink = io.StringIO()
            with patch.object(probe, 'PROJECT', root), redirect_stdout(sink), redirect_stderr(sink):
                with probe.new_run('answers', [], {'effective_config': config}) as prior:
                    rows, events = [], []
                    for number in range(12):
                        for arm in ('L', 'A', 'A_alias'):
                            row = {'arm': arm, 'question_id': str(number), 'retrieved': []}
                            rows.append(row)
                            events.append({'event': 'request', 'sample': arm+':'+str(number),
                                           'payload': {'model': 'test', 'messages': [], 'max_tokens': 1536,
                                                       'chat_template_kwargs': {'enable_thinking': False}}})
                    for name, values in [('results.jsonl', rows), ('api.jsonl', events)]:
                        (prior/name).write_text(''.join(json.dumps(v)+'\n' for v in values), encoding='utf-8')
                    probe.write(prior/'service-ready.json', {})
                args = Namespace(answer_run=prior, config=config_path, start_service=True, repeats=3,
                                 gpu_sample_ms=200, preflight_only=False, output_dir=None)
                if expanded:
                    args.repeats, args.modes, args.final_token_limit, args.request_timeout = 1, ['on'], 4096, 300
                with patch.object(thinking, 'validate_identity'), patch.object(thinking, 'preflight', return_value={}), \
                        patch.object(thinking.model, 'service', owned_service), patch.object(thinking.gpu, 'GpuSampler', Sampler), \
                        patch.object(thinking, 'stream_chat', answer), patch.object(thinking.time, 'sleep'), \
                        patch.object(thinking.gpu, 'keep_awake', no_sleep):
                    if inject_failure:
                        with self.assertRaisesRegex(RuntimeError, 'formal API failure'):
                            thinking.compare(args)
                        output = root/'rag/data/outputs/bm25/r002'
                        self.assertEqual(probe.read(output/'run_manifest.json')['execution_status'], 'failed')
                        self.assertEqual(probe.read(output/'summary.json')['model_calls'], 1)
                    else:
                        output = thinking.compare(args)
                        summary = probe.read(output/'summary.json')
                        self.assertEqual(summary['model_calls'], 36 if expanded else 216)
                        self.assertEqual(summary['planned'], 36 if expanded else 216)
                        self.assertEqual(len(summary['pairs']), 0 if expanded else 108)
                        self.assertEqual(opened, ['preflight', 'round-1-on'] if expanded else
                                         ['preflight', 'round-1-off', 'round-1-on',
                                          'round-2-on', 'round-2-off', 'round-3-off', 'round-3-on'])
                        self.assertEqual(sum(not s.startswith('warmup') for s in samples), 36 if expanded else 216)
                        probe.load_run(output)
                self.assertEqual(opened, closed)

    def test_replay_keeps_historical_timeout_instead_of_public_profile_timeout(self):
        settings = {'base_url': 'http://127.0.0.1:8000/v1', 'model': 'test', 'timeout': 90}
        historical = {'parameters': {'effective_config': {**settings, 'timeout': 180}}}
        self.assertEqual(thinking.replay_config(settings, historical)['timeout'], 180)
        self.assertEqual(settings['timeout'], 90)
        historical['parameters']['effective_config']['model'] = 'different'
        with self.assertRaisesRegex(ValueError, 'differs from frozen run'):
            thinking.replay_config(settings, historical)

    def test_changed_historical_artifact_is_rejected_before_replay(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root/'rag').mkdir()
            (root/'rag/catalog.json').write_text(json.dumps({'schema_version': 2, 'baseline_id': 'test',
                                                            'datasets': {}, 'files': {}}), encoding='utf-8')
            for name in ('pyproject.toml', 'uv.lock'):
                (root/name).write_text('', encoding='utf-8')
            row = {'arm': 'L', 'question_id': 'q'}
            event = {'event': 'request', 'sample': 'L:q', 'payload': {
                'max_tokens': 1536, 'chat_template_kwargs': {'enable_thinking': False}}}
            with patch.object(probe, 'PROJECT', root):
                with probe.new_run('answers', [], {}) as run:
                    for name, value in [('results.jsonl', row), ('api.jsonl', event)]:
                        (run/name).write_text(json.dumps(value)+'\n', encoding='utf-8')
                self.assertEqual(len(thinking.load_replay(run)[2]), 1)
                (run/'api.jsonl').write_text('{}\n', encoding='utf-8')
                with self.assertRaisesRegex(ValueError, 'changed run artifact'):
                    thinking.load_replay(run)

    def test_pairing_keeps_round_identity_and_excludes_incomplete_pairs(self):
        results = []
        for number in (1, 2):
            for mode, elapsed in [('off', 2), ('on', 5)]:
                results.append({'round': number, 'mode': mode, 'arm': 'L', 'question_id': 'q',
                    'answer': {'started_monotonic': 1, 'server_idle_monotonic': 2,
                               'elapsed_seconds': elapsed, 'final_tokens': 2, 'reasoning_text_tokens': 3,
                               'status': 'ok' if number == 1 else 'truncated'}})
        summary = thinking.summarize_results(results, [], [])
        self.assertEqual(len(summary['pairs']), 2)
        self.assertEqual(summary['paired_elapsed_delta_seconds']['n'], 1)
        self.assertEqual(summary['paired_elapsed_delta_seconds']['median'], 3)
        self.assertIsNone(summary['request_resources'][0]['memory_peak_above_before_load_mib'])

    def test_server_parameter_change_rejected_even_when_model_alias_matches(self):
        with patch.object(thinking, 'server_command', return_value=['server', '--ctx-size', '16384']):
            with self.assertRaisesRegex(ValueError, 'server command differs'):
                thinking.validate_identity({}, {'command': ['server', '--ctx-size', '8192']})


class AnswerReviewTests(unittest.TestCase):
    def row(self):
        return {'round': 1, 'mode': 'off', 'arm': 'L', 'question_id': 'q', 'question': '问题',
                'criteria': ['要点'], 'reference_answer': '参考', 'retrieved': [],
                'answer': {'text': '答案', 'status': 'ok'}}

    def test_unknown_answer_cannot_receive_an_automatic_verdict(self):
        with self.assertRaisesRegex(ValueError, 'missing explicit judgement'):
            review.assemble([self.row()], {'decisions': {}})

    def test_citation_audit_does_not_ignore_hex_ids_with_a_missing_prefix(self):
        row = self.row()
        valid = 's2'+'a'*24
        row['retrieved'] = [{'id': valid}]
        row['answer']['text'] = '['+valid+']'
        self.assertTrue(review.citation_check(row)['raw_ids_legal'])
        malformed = valid[1:]
        row['answer']['text'] += ' ['+malformed+']'
        audit = review.citation_check(row)
        self.assertFalse(audit['raw_ids_legal'])
        self.assertFalse(audit['canonical_complete'])
        self.assertEqual(audit['malformed_id_mentions'], [malformed])

    def test_reuse_requires_identical_answer_and_completion_but_not_round(self):
        row = self.row()
        other = {**row, 'round': 2}
        key = review.fingerprint(row)
        self.assertEqual(key, review.fingerprint(other))
        self.assertNotEqual(key, review.fingerprint({**row, 'answer': {'text': '答案', 'status': 'truncated'}}))
        decisions = {'reviewer': 'test', 'policy': 'test', 'decisions': {
            key: {'verdict': 'pass', 'criteria': ['pass'], 'reason': '明确判断'}}}
        result = review.assemble([row, other], decisions)
        self.assertFalse(result['results'][0]['judgement_reused_for_identical_answer_and_evidence'])
        self.assertTrue(result['results'][1]['judgement_reused_for_identical_answer_and_evidence'])
        self.assertEqual(result['user_acceptance'], 'not_reviewed')

    def test_truncated_answer_cannot_pass_even_with_a_positive_manual_label(self):
        row = self.row()
        row['answer']['status'] = 'truncated'
        decisions = {'decisions': {review.fingerprint(row): {'verdict': 'pass', 'criteria': ['pass'], 'reason': 'bad'}}}
        with self.assertRaisesRegex(ValueError, 'incomplete answer'):
            review.assemble([row], decisions)

    def test_source_check_accepts_only_exact_original_or_known_display_cleanup(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            raw = root/'source.json'
            raw.write_text(json.dumps({'story': 'a<BR>b'}), encoding='utf-8')
            hit = {'id': 'chunk', 'source': {'file': raw.name, 'file_sha256': probe.file_sha(raw)}}
            unit = {'pointer': '/story', 'span': {'start': 0, 'end': 6}, 'text': 'a\nb'}
            with patch.object(review.schema, 'to_model_evidence', return_value={'id': 'chunk'}), \
                    patch.object(review.schema, 'iter_units', return_value=[unit]):
                result = review.verify_sources([{'retrieved': [hit]}], root)
                self.assertEqual(result['source_spans_verified'], 1)
                self.assertEqual(result['display_markup_cleaned_spans'], 1)
                unit['text'] = 'invented'
                with self.assertRaisesRegex(ValueError, 'differs from frozen source span'):
                    review.verify_sources([{'retrieved': [hit]}], root)
                raw.write_text(json.dumps({'story': 'different'}), encoding='utf-8')
                with self.assertRaisesRegex(ValueError, 'source hash mismatch'):
                    review.verify_sources([{'retrieved': [hit]}], root)


if __name__ == '__main__':
    unittest.main()
