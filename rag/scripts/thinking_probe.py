"""Replay a frozen BM25 answer panel with bounded thinking and GPU telemetry."""
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import sys
import time
from urllib.parse import urlparse
from urllib.request import Request, urlopen

try:
    from . import bm25_probe as probe, bm25_model as model, gpu_telemetry as gpu
    from . import evaluate_rag_mvp as mvp
    from . import thinking_recovery as recovery_tools
    from .local_model_config import load_settings, api_config
    from .serve_local_model import server_command
except ImportError:
    import bm25_probe as probe, bm25_model as model, gpu_telemetry as gpu
    import evaluate_rag_mvp as mvp
    import thinking_recovery as recovery_tools
    from local_model_config import load_settings, api_config
    from serve_local_model import server_command

FINAL_LIMIT = 1536
THINKING_LIMIT = 1024


def request(config, path, payload=None):
    base = config['base_url'].rstrip('/')
    parsed = urlparse(base)
    if parsed.scheme != 'http' or parsed.hostname not in ('127.0.0.1', 'localhost', '::1') or parsed.path != '/v1':
        raise ValueError('thinking probe requires a loopback /v1 API')
    headers = {'Content-Type': 'application/json'}
    if config.get('api_key_env'):
        headers['Authorization'] = 'Bearer '+os.environ[config['api_key_env']]
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode('utf-8')
    return Request(base[:-3]+path, data=data, headers=headers)


def native_json(config, path, payload=None):
    with urlopen(request(config, path, payload), timeout=config.get('timeout', 180)) as response:
        return json.loads(response.read())


def tokens(config, text):
    return native_json(config, '/tokenize', {'content': text, 'add_special': False,
                                           'parse_special': False})['tokens']


def wait_idle(config, timeout=10):
    deadline = time.monotonic()+timeout
    while True:
        slots = native_json({**config, 'timeout': min(2, timeout)}, '/slots')
        if slots and all(not s['is_processing'] for s in slots):
            return time.monotonic(), slots
        if time.monotonic() >= deadline:
            raise TimeoutError('server did not become idle after completion/cancellation')
        time.sleep(.05)


def mode_payload(original, mode, final_limit=FINAL_LIMIT):
    if mode not in ('off', 'on') or type(final_limit) is not int or final_limit < 1:
        raise ValueError('unknown thinking mode or invalid final token limit')
    result = deepcopy(original)
    result.update(stream=True, stream_options={'include_usage': True},
                  max_tokens=final_limit+THINKING_LIMIT+512 if mode == 'on' else final_limit,
                  thinking_budget_tokens=THINKING_LIMIT if mode == 'on' else 0,
                  chat_template_kwargs={**original.get('chat_template_kwargs', {}), 'enable_thinking': mode == 'on'})
    return result


def replay_config(settings, historical_manifest):
    config = api_config(settings)
    historical = historical_manifest['parameters']['effective_config']
    config['timeout'] = historical['timeout']
    if any(config.get(key) != historical.get(key) for key in ('base_url', 'model', 'api_key_env')):
        raise ValueError('client endpoint/model/auth environment differs from frozen run')
    return config


def stream_chat(config, payload, log, sample, final_limit=FINAL_LIMIT):
    """Same tokenizer cap for both modes; preserve received excess and cancel tail."""
    if type(final_limit) is not int or final_limit < 1:
        raise ValueError('final limit must be positive')
    payload = {**payload, 'stream': True, 'stream_options': {'include_usage': True}}
    started = time.monotonic()
    deadline = started+config.get('timeout', 180)
    received = reasoning = ''
    usage = timings = None
    stop_reason = finish = None
    first_event = first_reasoning = first_content = None
    content_chunks = 0
    last_count = 0
    body_tokens = []
    cancelled_at = None
    error_info = None

    def event(kind, **data):
        log.write(probe.canonical({'sample': sample, 'event': kind, 'monotonic': time.monotonic(), **data})+'\n')
        log.flush()

    event('request', payload=payload)
    try:
        with urlopen(request(config, '/v1/chat/completions', payload), timeout=config.get('timeout', 180)) as response:
            while True:
                remaining = deadline-time.monotonic()
                if remaining <= 0:
                    raise TimeoutError('request exceeded wall-clock deadline')
                # urllib's initial timeout is per read; keep the wall-clock
                # deadline even if a server stalls after sending some chunks.
                response.fp.raw._sock.settimeout(remaining)
                raw = response.readline()
                if not raw:
                    break
                line = raw.decode('utf-8').strip()
                if not line.startswith('data:'):
                    continue
                data = line[5:].strip()
                if data == '[DONE]':
                    break
                chunk = json.loads(data)
                event('chunk', response=chunk)
                if chunk.get('error'):
                    raise ValueError('stream returned an API error')
                now = time.monotonic()
                first_event = now if first_event is None else first_event
                usage = chunk.get('usage') or usage
                timings = chunk.get('timings') or timings
                for choice in chunk.get('choices', []):
                    piece = choice.get('delta', {})
                    if piece.get('reasoning_content'):
                        first_reasoning = now if first_reasoning is None else first_reasoning
                        reasoning += piece['reasoning_content']
                    if piece.get('content'):
                        first_content = now if first_content is None else first_content
                        received += piece['content']
                        content_chunks += 1
                        # Batch cheap CPU tokenizer calls until near the bound. All
                        # received data stays in the raw log; only the prefix is scored.
                        if content_chunks % 32 == 0 or last_count >= final_limit-64 or len(received.encode('utf-8')) >= final_limit*4:
                            body_tokens = tokens(config, received)
                            last_count = len(body_tokens)
                            if last_count >= final_limit:
                                stop_reason = 'final_token_limit'
                                cancelled_at = time.monotonic()
                                break
                    finish = choice.get('finish_reason') or finish
                if cancelled_at is not None:
                    break
    except Exception as error:
        error_info = {'error_type': type(error).__name__, 'error': str(error)}
        event('error', **error_info)
        cancelled_at = time.monotonic()
        stop_reason = 'request_error'
    # Socket close is not proof of cancellation: wait until the owned slot is idle.
    idle, slots = wait_idle(config)
    body_tokens = tokens(config, received)
    text = received
    if len(body_tokens) >= final_limit:
        stop_reason = 'final_token_limit'
        if len(body_tokens) > final_limit:
            text = native_json(config, '/detokenize', {'tokens': body_tokens[:final_limit]})['content']
            # A byte-level token boundary can split UTF-8. Remove a trailing
            # replacement character and verify the actual scored text again.
            text = text.rstrip('\ufffd')
            while len(tokens(config, text)) > final_limit:
                text = text[:-1]
    kept_tokens = len(tokens(config, text))
    if error_info:
        status = 'error'
    elif stop_reason == 'final_token_limit' or finish == 'length':
        status = 'truncated'
    elif finish == 'stop' and text.strip():
        status = 'ok'
    else:
        status = 'incomplete'
    result = {'text': text, 'received_text': received, 'reasoning_content': reasoning,
              'final_tokens': kept_tokens, 'received_final_tokens': len(body_tokens),
              'reasoning_text_tokens': len(tokens(config, reasoning)),
              'finish_reason': finish, 'stop_reason': stop_reason or finish or 'missing_finish',
              'status': status, 'usage': usage, 'timings': timings,
              'started_monotonic': started, 'server_idle_monotonic': idle,
              'elapsed_seconds': idle-started,
              'cancellation_seconds': idle-cancelled_at if cancelled_at is not None else None,
              'first_event_seconds': first_event-started if first_event is not None else None,
              'first_reasoning_seconds': first_reasoning-started if first_reasoning is not None else None,
              'first_content_seconds': first_content-started if first_content is not None else None,
              'idle_slots': slots, **(error_info or {})}
    event('result', result=result)
    return result


def load_replay(answer_run):
    prior, manifest = probe.load_run(answer_run)
    if manifest['parameters']['action'] != 'answers':
        raise ValueError('answer-run must be a completed answers stage')
    rows = mvp.load_jsonl(prior/'results.jsonl')
    events = mvp.load_jsonl(prior/'api.jsonl')
    requests = [e for e in events if e['event'] == 'request']
    if len(rows) != len(requests) or not rows:
        raise ValueError('historical requests and results differ')
    for row, event in zip(rows, requests):
        if event['sample'] != row['arm']+':'+row['question_id']:
            raise ValueError('historical sample ordering mismatch')
        payload = event['payload']
        if payload['max_tokens'] != FINAL_LIMIT or payload['chat_template_kwargs']['enable_thinking']:
            raise ValueError('expected historical nonthinking 1536-token baseline')
        row['replay_payload'] = payload
    return prior, manifest, rows


def validate_identity(settings, historical):
    command = server_command(settings)
    # Preserve all server options, not only the alias and GGUF filename.
    if command != historical['command']:
        raise ValueError('server command differs from frozen answer run')
    executable = shutil.which(command[0])
    weight = Path(command[command.index('--model')+1])
    if not executable or not weight.is_file():
        raise ValueError('historical local executable or weight is missing')
    for path, key in [(Path(executable), 'server_sha256'), (weight, 'weight_sha256')]:
        if probe.file_sha(path) != historical[key]:
            raise ValueError('server/weight hash differs from historical run')


def preflight(config, rows, log, modes=('off', 'on'), final_limit=FINAL_LIMIT):
    checks = []
    for mode in modes:
        for row in rows:
            payload = mode_payload(row['replay_payload'], mode, final_limit)
            prompt = native_json(config, '/apply-template', payload)['prompt']
            count = len(native_json(config, '/tokenize', {'content': prompt, 'add_special': True,
                                                        'parse_special': True})['tokens'])
            if count+payload['max_tokens'] > 16384:
                raise ValueError('frozen input plus generation protection exceeds 16K')
            checks.append({'mode': mode, 'sample': row['arm']+':'+row['question_id'], 'prompt_tokens': count})
    base = deepcopy(rows[0]['replay_payload'])
    base['messages'] = [{'role': 'user', 'content': '计算17乘19，简短回答。'}]
    observed = {}
    for mode in ('off', 'on'):
        observed[mode] = stream_chat(config, mode_payload(base, mode, final_limit), log, 'preflight:'+mode, final_limit)
        if observed[mode]['status'] != 'ok':
            raise ValueError('preflight did not produce a normally completed answer')
    if not observed['on']['reasoning_content'] or observed['off']['reasoning_content']:
        raise ValueError('thinking switch was not observed in preflight')
    for mode in ('off', 'on'):
        # Force a very small *client* cap without asking the model to be short.
        long_prompt = deepcopy(base)
        long_prompt['messages'] = [{'role': 'user', 'content': '从一到一百，逐个用中文数字列出。'}]
        observed['cap_'+mode] = stream_chat(config, mode_payload(long_prompt, mode), log, 'preflight:cap:'+mode, 8)
        if observed['cap_'+mode]['stop_reason'] != 'final_token_limit' or observed['cap_'+mode]['final_tokens'] > 8:
            raise ValueError('final-content limit preflight failed')
    return {'context_checks': checks, 'observed': observed}


def summarize_results(results, samples, phases):
    resources = []
    baselines = {(p['round'], p['mode']): gpu.summarize(samples, p['start'], p['end'])
                 for p in phases if p['phase'] == 'before_load'}
    for row in results:
        measurement = gpu.summarize(samples, row['answer']['started_monotonic'], row['answer']['server_idle_monotonic'])
        baseline = baselines.get((row['round'], row['mode']), {})
        idle_memory = baseline.get('memory_used_mib', {}).get('time_weighted_mean')
        peak = measurement['memory_used_mib']['sample_peak']
        resources.append({'round': row['round'], 'mode': row['mode'], 'arm': row['arm'],
                          'question_id': row['question_id'], 'gpu': measurement,
                          'before_load_memory_mib': idle_memory,
                          'memory_peak_above_before_load_mib': peak-idle_memory
                              if peak is not None and idle_memory is not None else None})
    modes = {}
    for mode in ('off', 'on'):
        selected = [r for r in results if r['mode'] == mode]
        windows = [gpu.summarize(samples, r['answer']['started_monotonic'], r['answer']['server_idle_monotonic'])
                   for r in selected]
        modes[mode] = {'calls': len(selected), 'normal_completion': sum(r['answer']['status'] == 'ok' for r in selected),
                      'truncated': sum(r['answer']['status'] == 'truncated' for r in selected),
                      'elapsed_seconds': gpu.describe([r['answer']['elapsed_seconds'] for r in selected]),
                      'final_tokens': gpu.describe([r['answer']['final_tokens'] for r in selected]),
                      'reasoning_text_tokens': gpu.describe([r['answer']['reasoning_text_tokens'] for r in selected]),
                      'gpu': {field: {'request_mean': gpu.describe([w[field]['time_weighted_mean'] for w in windows]),
                                     'request_peak': gpu.describe([w[field]['sample_peak'] for w in windows])}
                              for field in gpu.METRICS}}
    paired = []
    lookup = {(r['round'], r['mode'], r['arm'], r['question_id']): r for r in results}
    for key, off in lookup.items():
        round_number, mode, arm, qid = key
        if mode != 'off' or (round_number, 'on', arm, qid) not in lookup:
            continue
        on = lookup[round_number, 'on', arm, qid]
        a, b = off['answer'], on['answer']
        paired.append({'round': round_number, 'arm': arm, 'question_id': qid,
                       'off_seconds': a['elapsed_seconds'], 'on_seconds': b['elapsed_seconds'],
                       'delta_seconds': b['elapsed_seconds']-a['elapsed_seconds'],
                       'ratio': b['elapsed_seconds']/a['elapsed_seconds'],
                       'both_normal': a['status'] == b['status'] == 'ok'})
    rounds = []
    for number in sorted({r['round'] for r in results}):
        for mode in ('off', 'on'):
            selected = [r for r in results if r['round'] == number and r['mode'] == mode]
            rounds.append({'round': number, 'mode': mode, 'calls': len(selected),
                           'elapsed_seconds': gpu.describe([r['answer']['elapsed_seconds'] for r in selected]),
                           'total_request_seconds': sum(r['answer']['elapsed_seconds'] for r in selected),
                           'normal_completion': sum(r['answer']['status'] == 'ok' for r in selected)})
    return {'modes': modes, 'pairs': paired, 'rounds': rounds, 'request_resources': resources,
            'paired_elapsed_delta_seconds': gpu.describe([p['delta_seconds'] for p in paired if p['both_normal']]),
            'paired_elapsed_ratio': gpu.describe([p['ratio'] for p in paired if p['both_normal']]),
            'phases': [{**p, 'gpu': gpu.summarize(samples, p['start'], p['end'])} for p in phases],
            'semantic_review': 'not_evaluated', 'user_acceptance': 'not_reviewed',
            'limits': ['whole-card GPU measurements include normal desktop background',
                       '200ms sampled peaks are not instantaneous hardware peaks',
                       'reasoning_text_tokens are tokenizer counts, not hidden-control-token accounting',
                       'both modes use streaming and client token counting; original transport was nonstreaming',
                       'cancellation tail and any received excess remain part of measured work']}


def render_report(run, summary):
    lines = ['# 标准思考与不开思考对照', '',
             f"冻结历史题目与检索组；模式{'／'.join(summary['selected_modes'])}，每模式{summary['repeats']}轮；"
             f"正文上限{summary['final_token_limit']}，思考预算1024。GPU为整卡采样。", '',
             '| 模式 | 请求数 | 正常完成 | 截断 | 耗时中位秒 | 正文token中位 | 思考文本token中位 |',
             '| --- | ---: | ---: | ---: | ---: | ---: | ---: |']
    for mode, s in summary['modes'].items():
        if not s['calls']:
            continue
        lines.append(f"| {mode} | {s['calls']} | {s['normal_completion']} | {s['truncated']} | "
                     f"{s['elapsed_seconds']['median']} | {s['final_tokens']['median']} | {s['reasoning_text_tokens']['median']} |")
    lines += ['', '| 模式 | 显存采样最高MiB | 逐请求GPU均值中位% | 显存控制器均值中位% | 温度采样最高℃ |',
              '| --- | ---: | ---: | ---: | ---: |']
    for mode, s in summary['modes'].items():
        if not s['calls']:
            continue
        metrics = s['gpu']
        lines.append(f"| {mode} | {metrics['memory_used_mib']['request_peak']['maximum']} | "
                     f"{metrics['gpu_percent']['request_mean']['median']} | "
                     f"{metrics['memory_controller_percent']['request_mean']['median']} | "
                     f"{metrics['temperature_c']['request_peak']['maximum']} |")
    lines += ['', 'summary.json保存逐次配对及资源汇总，gpu.jsonl保存全部采样，results.jsonl保存正文、思考、实际证据及停止原因。',
              '阶段窗口保存在phases.json，api.jsonl保留完整原始流；warmup及预检不计正式请求。', '',
              'API完成、引用合法、证据支持、整答AI初审和用户验收分别报告。当前语义审阅尚未完成。', '',
              '功耗等缺测值为null；不得据此计算能耗。采样峰值不是硬件瞬时峰值，整卡占用不是进程专属显存。']
    (run/'report.md').write_text('\n'.join(lines)+'\n', encoding='utf-8')


def compare(args):
    if not args.answer_run or not args.config or not args.start_service:
        raise ValueError('compare-thinking requires --answer-run, --config and --start-service')
    if args.repeats < 1 or args.gpu_sample_ms < 100:
        raise ValueError('positive repeats and GPU sampling of at least 100ms required')
    modes = getattr(args, 'modes', ['off', 'on'])
    final_limit = getattr(args, 'final_token_limit', FINAL_LIMIT)
    timeout = getattr(args, 'request_timeout', None)
    if (not modes or len(set(modes)) != len(modes) or any(m not in ('off', 'on') for m in modes)
            or type(final_limit) is not int or final_limit < 1
            or (timeout is not None and (type(timeout) is not int or timeout < 1))):
        raise ValueError('invalid mode selection, final limit or timeout')
    if getattr(args, 'resume_run', None) and (set(modes) != {'off', 'on'} or final_limit != FINAL_LIMIT or timeout is not None):
        raise ValueError('resume-run supports only the historical paired modes and default budgets/timeout')
    prior, historical_manifest, rows = load_replay(args.answer_run)
    settings = load_settings(args.config)
    validate_identity(settings, probe.read(prior/'service-ready.json'))
    config = replay_config(settings, historical_manifest)
    if timeout is not None:
        config['timeout'] = timeout
    recovery = recovery_tools.load_resume(args.resume_run, prior, rows, args.repeats,
                    probe.file_sha(args.config), mode_payload) if getattr(args, 'resume_run', None) else None
    if recovery and args.preflight_only:
        raise ValueError('resume-run cannot be combined with preflight-only')
    parameters = {'answer_run': str(prior), 'repeats': args.repeats, 'gpu_sample_ms': args.gpu_sample_ms,
                  'final_token_limit': final_limit, 'thinking_token_limit': THINKING_LIMIT,
                  'selected_modes': modes,
                  'preflight_only': args.preflight_only, 'historical_parameters': historical_manifest['parameters'],
                  'transport_timeout_seconds': config['timeout'],
                  'windows_system_execution_request': sys.platform == 'win32',
                  'resume': recovery['metadata'] if recovery else None,
                  'config_sha256': probe.file_sha(args.config), 'utc': datetime.now(timezone.utc).isoformat()}
    inputs = [prior/name for name in ('run_manifest.json', 'results.jsonl', 'api.jsonl', 'service-ready.json')]
    if recovery:
        inputs += recovery['inputs']
    with probe.new_run('compare-thinking', inputs, parameters, args.output_dir) as run:
        recovery_tools.copy_original(recovery, run)
        results = list(recovery['rows']) if recovery else []
        phases = list(recovery['phases']) if recovery else []
        historical_samples = recovery['samples'] if recovery else []
        recovered_count = len(results)
        first_round = recovery['next_round'] if recovery else 1

        def phase(label, started, **details):
            phases.append({'phase': label, 'start': started, 'end': time.monotonic(), **details})

        with gpu.keep_awake(), gpu.GpuSampler(run/'gpu.jsonl', args.gpu_sample_ms) as sampler, \
                (run/'api.jsonl').open('x', encoding='utf-8', newline='\n') as log, \
                (run/'results.jsonl').open('x', encoding='utf-8', newline='\n') as out:
            for record in results:
                out.write(probe.canonical(record)+'\n')
            out.flush()
            try:
                # Preflight has a separate owned service and cannot contaminate
                # the caches or warmup histories of any formal block.
                pre = run/'preflight'
                pre.mkdir()
                start = time.monotonic()
                with model.service(args.config, pre, True):
                    phase('preflight_load', start)
                    probe.write(run/'preflight.json', preflight(config, rows, log, modes, final_limit))
                if not args.preflight_only:
                    for round_number in range(first_round, args.repeats+1):
                        for mode in [m for m in (('off', 'on') if round_number % 2 else ('on', 'off')) if m in modes]:
                            sampler.check()
                            block = run/f'round-{round_number}-{mode}'
                            block.mkdir()
                            details = {'round': round_number, 'mode': mode}
                            start = time.monotonic()
                            time.sleep(10)
                            phase('before_load', start, **details)
                            start = time.monotonic()
                            with model.service(args.config, block, True):
                                phase('load', start, **details)
                                start = time.monotonic()
                                time.sleep(10)
                                phase('loaded_idle', start, **details)
                                warm = deepcopy(rows[0]['replay_payload'])
                                warm['messages'] = [{'role': 'user', 'content': '请回答：你好。'}]
                                start = time.monotonic()
                                warmup = stream_chat(config, mode_payload(warm, mode, final_limit), log, f'warmup:{round_number}:{mode}', final_limit)
                                probe.write(block/'warmup.json', warmup)
                                phase('warmup', start, **details)
                                if warmup['status'] != 'ok':
                                    raise ValueError('warmup did not complete normally')
                                for row in rows:
                                    sampler.check()
                                    sample = f'{round_number}:{mode}:{row["arm"]}:{row["question_id"]}'
                                    answer = stream_chat(config, mode_payload(row['replay_payload'], mode, final_limit), log, sample, final_limit)
                                    record = {k: deepcopy(v) for k, v in row.items() if k not in ('replay_payload', 'answer', 'citations', 'semantic_review')}
                                    record.update(round=round_number, mode=mode, answer=answer,
                                                  citations=mvp.citation_audit(answer['text'], row['retrieved']),
                                                  semantic_review='not_evaluated', user_acceptance='not_reviewed')
                                    out.write(probe.canonical(record)+'\n')
                                    out.flush()
                                    results.append(record)
                                    print(f'thinking {len(results)}/{len(rows)*len(modes)*args.repeats} {sample} {answer["status"]} {answer["elapsed_seconds"]:.1f}s', file=sys.stderr, flush=True)
                                    if answer['status'] == 'error':
                                        raise RuntimeError('formal API failure; partial results retained without retry')
                            start = time.monotonic()
                            time.sleep(10)
                            phase('after_stop', start, **details)
                sampler.check()
            finally:
                probe.write(run/'phases.json', phases)
                summary = summarize_results(results, historical_samples+list(sampler.samples), phases)
                summary.update(planned=0 if args.preflight_only else len(rows)*len(modes)*args.repeats,
                               selected_modes=modes, repeats=args.repeats, final_token_limit=final_limit,
                               model_calls=len(results), preflight_only=args.preflight_only,
                               telemetry_errors=sampler.errors,
                               new_model_calls=len(results)-recovered_count, reused_results=recovered_count,
                               resume=recovery['metadata'] if recovery else None,
                               gpu_identity=sampler.samples[0] if sampler.samples else None)
                with (run/'request-resources.jsonl').open('x', encoding='utf-8', newline='\n') as resource_out:
                    for resource in summary.pop('request_resources'):
                        resource_out.write(probe.canonical(resource)+'\n')
                probe.write(run/'summary.json', summary)
                render_report(run, summary)
        if len(results) != summary['planned']:
            raise ValueError('formal request count differs from plan')
    return run
