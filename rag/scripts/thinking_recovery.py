"""Validate completed rounds of an interrupted probe; never upgrade its status."""
from pathlib import Path
import shutil

try:
    from . import bm25_probe as probe, gpu_telemetry as gpu, evaluate_rag_mvp as mvp
except ImportError:
    import bm25_probe as probe, gpu_telemetry as gpu, evaluate_rag_mvp as mvp


def completed_rounds(rows, expected):
    """Only contiguous, complete pairs of blocks can be reused."""
    number = 1
    while True:
        blocks = [[r for r in rows if r['round'] == number and r['mode'] == mode] for mode in ('off', 'on')]
        if any(len(block) != len(expected) for block in blocks):
            break
        for block in blocks:
            if [(r['arm'], r['question_id']) for r in block] != expected:
                raise ValueError('resumed block differs from frozen sample ordering')
            if any(r['answer']['status'] == 'error' for r in block):
                return number-1
        number += 1
    return number-1


def load_resume(path, original_run, original_rows, repeats, config_sha256, mode_payload):
    path = Path(path).resolve()
    base = (probe.PROJECT/'rag/data/outputs/bm25').resolve()
    if not path.is_relative_to(base):
        raise ValueError('resume-run must be an existing BM25 output')
    manifest = probe.read(path/'run_manifest.json')
    parameters = manifest['parameters']
    if manifest['execution_status'] not in ('failed', 'interrupted') or parameters['action'] != 'compare-thinking':
        raise ValueError('resume-run must be a failed/interrupted thinking comparison')
    if (Path(parameters['answer_run']).resolve() != original_run.resolve()
            or parameters['config_sha256'] != config_sha256
            or parameters['final_token_limit'] != 1536 or parameters['thinking_token_limit'] != 1024):
        raise ValueError('resumed experiment identity or budget changed')
    # Check original sealed inputs against archived execution copies, never
    # against a subsequently modified implementation in the working tree.
    for entry in manifest['inputs']:
        value = entry.get('executed_copy', entry['path'])
        target = Path(value)
        target = target if target.is_absolute() else probe.PROJECT/target
        if probe.file_sha(target) != entry['sha256']:
            raise ValueError('resumed sealed input or executed source was changed')
    rows = mvp.load_jsonl(path/'results.jsonl')
    expected = [(r['arm'], r['question_id']) for r in original_rows]
    complete = completed_rounds(rows, expected)
    if complete < 1 or complete >= repeats:
        raise ValueError('resume requires at least one complete round and unfinished planned rounds')
    rows = [r for r in rows if r['round'] <= complete]
    events = mvp.load_jsonl(path/'api.jsonl')
    requests = {e['sample']: e['payload'] for e in events if e['event'] == 'request'}
    results = {e['sample']: e['result'] for e in events if e['event'] == 'result'}
    originals = {(r['arm'], r['question_id']): r for r in original_rows}
    samples = mvp.load_jsonl(path/'gpu.jsonl')
    historical_identity = probe.read(original_run/'service-ready.json')
    for number in range(1, complete+1):
        for mode in ('off', 'on'):
            block = path/f'round-{number}-{mode}'
            if probe.read(block/'service-stopped.json').get('owned_processes_stopped') is not True:
                raise ValueError('resumed owned service did not stop cleanly')
            identity = probe.read(block/'service-ready.json')
            if any(identity[k] != historical_identity[k] for k in ('weight_sha256', 'server_sha256', 'command')):
                raise ValueError('resumed model/service identity differs from original')
    for row in rows:
        original = originals[row['arm'], row['question_id']]
        sample = f'{row["round"]}:{row["mode"]}:{row["arm"]}:{row["question_id"]}'
        if requests.get(sample) != mode_payload(original['replay_payload'], row['mode']) or results.get(sample) != row['answer']:
            raise ValueError('resumed answer differs from its raw request/result trace')
        for key in ('question', 'criteria', 'reference_answer', 'retrieved'):
            if row[key] != original[key]:
                raise ValueError('resumed question, reference or evidence changed')
        answer = row['answer']
        measured = gpu.summarize(samples, answer['started_monotonic'], answer['server_idle_monotonic'])
        for field in ('gpu_percent', 'memory_used_mib'):
            if measured[field]['covered_seconds'] < .98*answer['elapsed_seconds']:
                raise ValueError('resumed completed request has a GPU sampling gap')
    phases = [p for p in probe.read(path/'phases.json') if 0 < p.get('round', 0) <= complete]
    cutoff = max(p['end'] for p in phases)
    samples = [s for s in samples if s['monotonic'] <= cutoff]
    attempted = sum(e['event'] == 'request' and e['sample'].split(':', 1)[0].isdigit() for e in events)
    return {'path': path, 'rows': rows, 'phases': phases, 'samples': samples,
            'next_round': complete+1, 'inputs': [p for p in path.rglob('*') if p.is_file()],
            'metadata': {'source_run': str(path), 'source_execution_status': manifest['execution_status'],
                         'reused_complete_rounds': complete, 'reused_results': len(rows),
                         'excluded_incomplete_attempts': attempted-len(rows), 'gpu_cutoff_monotonic': cutoff,
                         'validation': 'sealed inputs, raw request/result equality, frozen evidence, stopped services, GPU coverage >=98%'}}


def copy_original(recovery, run):
    if recovery:
        shutil.copytree(recovery['path'], run/'resumed_source')
