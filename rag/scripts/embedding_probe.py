"""Bounded CPU embedding experiment; never promotes the default corpus or retriever."""
import argparse
from collections import Counter, defaultdict
from contextlib import contextmanager
import gc
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import threading
import time

try:
    from . import artifact_catalog as catalog, evaluate_retrieval as evaluation, corpus_schema as schema
    from .prepare_embedding_model import DEFAULT_MODEL, REQUIRED, file_info
    from .profile_embedding_corpus import distribution
    from . import bm25_probe
except ImportError:
    import artifact_catalog as catalog, evaluate_retrieval as evaluation, corpus_schema as schema
    from prepare_embedding_model import DEFAULT_MODEL, REQUIRED, file_info
    from profile_embedding_corpus import distribution
    import bm25_probe

PROJECT = catalog.PROJECT
DEFAULT_CORPUS = PROJECT / 'rag/data/outputs/corpus/r002/corpus.jsonl'
DEFAULT_QUESTIONS = PROJECT / 'rag/data/outputs/prepared/r004/questions.json'
DEFAULT_BM25 = PROJECT / 'rag/data/outputs/bm25/r009'
SOURCE_NAMES = ['embedding_probe.py', 'embedding.py', 'embedding_chunking.py', 'artifact_catalog.py',
                'corpus_schema.py', 'prepare_embedding_model.py', 'profile_embedding_corpus.py',
                'evaluate_retrieval.py', 'evaluate_rag_mvp.py', 'bm25.py', 'bm25_probe.py',
                'full_corpus.py', 'prepare_rag_mvp.py', 'gpu_telemetry.py',
                'embedding_granularity.py', 'analyze_embedding_retrieval.py']
FIXED = {'threads': 2, 'interop_threads': 1, 'batch_size': 8, 'online_batch_size': 1,
         'max_tokens': 512, 'dimensions': 512, 'pooling': 'cls', 'normalization': 'l2',
         'dtype': 'float32', 'device': 'cpu', 'attention': 'eager', 'overlap': 0,
         'top_k': 5, 'candidate_k': 100, 'rrf_k': 60, 'warmup_queries': 5}


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def write(path, data):
    with Path(path).open('x', encoding='utf-8', newline='\n') as stream:
        json.dump(data, stream, ensure_ascii=False, sort_keys=True, allow_nan=False, indent=2)
        stream.write('\n')


def jsonl(path):
    with Path(path).open(encoding='utf-8') as stream:
        return [json.loads(line) for line in stream if line.strip()]


def append_row(stream, row):
    stream.write(json.dumps(row, ensure_ascii=False, sort_keys=True, allow_nan=False) + '\n')
    stream.flush()


def sha(path):
    return file_info(path)['sha256']


def digest(value):
    return hashlib.sha256(schema.canonical(value).encode('utf-8')).hexdigest()


def positive(value):
    result = int(value)
    if result < 1:
        raise ValueError('must be positive')
    return result


@contextmanager
def new_run(action, inputs, parameters, output=None):
    run = catalog.reserve_output(PROJECT, 'embedding', output)
    print(run, flush=True)
    try:
        paths = list(dict.fromkeys(Path(p).resolve() for p in inputs))
        before = {str(p): sha(p) for p in paths}
        sources = [PROJECT / 'rag/scripts' / name for name in SOURCE_NAMES]
        sources += [PROJECT / 'pyproject.toml', PROJECT / 'uv.lock']
        sources = [p for p in sources if p.is_file() and p not in paths]
        catalog.seal_inputs(PROJECT, run, [*paths, *sources],
                            {'action': action, 'python': platform.python_version(),
                             'platform': platform.platform(), **FIXED, **parameters})
        if any(sha(p) != before[str(p)] for p in paths):
            raise ValueError('input changed while sealing')
        yield run
        if any(sha(p) != before[str(p)] for p in paths):
            raise ValueError('input changed during execution')
        artifacts = {p.relative_to(run).as_posix(): sha(p) for p in run.rglob('*')
                     if p.is_file() and p.name != 'run_manifest.json'}
        catalog.finish_output(PROJECT, run, 'completed', {'artifacts': artifacts})
    except BaseException as error:
        catalog.finish_output(PROJECT, run, 'interrupted' if isinstance(error, KeyboardInterrupt)
                              else 'failed', {'error_type': type(error).__name__, 'error': str(error)})
        raise


def load_run(path, action=None):
    path = Path(path).resolve()
    manifest = read(path / 'run_manifest.json')
    if manifest.get('purpose') != 'embedding' or manifest.get('execution_status') != 'completed':
        raise ValueError('a completed embedding run is required')
    if action and manifest['parameters']['action'] != action:
        raise ValueError('unexpected embedding action')
    for name, expected in manifest['metadata']['artifacts'].items():
        target = (path / name).resolve()
        if not target.is_relative_to(path) or sha(target) != expected:
            raise ValueError('changed run artifact: ' + name)
    return path, manifest


def source_path(manifest, field='corpus'):
    return Path(manifest['parameters'][field])


def check_input(path, manifest):
    path = Path(path).resolve()
    expected = next((x for x in manifest['inputs'] if
                     (PROJECT / x['path']).resolve() == path), None)
    if expected is None or file_info(path) != {k: expected[k] for k in ('bytes', 'sha256')}:
        raise ValueError('input identity differs from completed run: ' + str(path))


def memory_snapshot():
    import psutil
    process = psutil.Process()
    cpu = process.cpu_times()
    result = {'monotonic': time.perf_counter(), 'clock': 'perf_counter', 'rss_bytes': process.memory_info().rss,
              'cpu_seconds': cpu.user + cpu.system, 'os_threads': process.num_threads()}
    try:
        result['uss_bytes'] = process.memory_full_info().uss
    except (psutil.AccessDenied, AttributeError, OSError):
        result['uss_bytes'] = None
    return result


class MemorySampler:
    """One owned sampler per resource pass; timed queries run without this thread."""
    def __init__(self, interval=.1):
        self.interval, self.samples, self.errors = interval, [], []
        self.stop = threading.Event()
        self.thread = None

    def sample(self):
        try:
            self.samples.append(memory_snapshot())
        except OSError as error:
            self.errors.append(str(error))

    def __enter__(self):
        self.sample()
        self.thread = threading.Thread(target=self._run, name='embedding-resource-sampler')
        self.thread.start()
        return self

    def _run(self):
        while not self.stop.wait(self.interval):
            self.sample()

    def __exit__(self, *_):
        self.stop.set()
        self.thread.join(timeout=5)
        if self.thread.is_alive():
            raise RuntimeError('resource sampler did not stop')
        self.sample()

    def summary(self):
        if not self.samples:
            return {'samples': 0, 'errors': self.errors}
        first, last = self.samples[0], self.samples[-1]
        elapsed = last['monotonic'] - first['monotonic']
        cpu = last['cpu_seconds'] - first['cpu_seconds']
        return {'samples': len(self.samples), 'interval_seconds': self.interval,
                'sampled_peak_rss_bytes': max(s['rss_bytes'] for s in self.samples),
                'sampled_peak_uss_bytes': max((s['uss_bytes'] for s in self.samples
                                             if s['uss_bytes'] is not None), default=None),
                'cpu_seconds': cpu, 'mean_cpu_cores': cpu / elapsed if elapsed else None,
                'sampled_peak_cpu_cores': max(((b['cpu_seconds'] - a['cpu_seconds']) /
                    (b['monotonic'] - a['monotonic']) for a, b in zip(self.samples, self.samples[1:])
                    if b['monotonic'] > a['monotonic']), default=None),
                'scope': 'process_only', 'errors': self.errors,
                'limitation': 'sampled peaks can miss transient peaks; OS threads include idle pools'}


@contextmanager
def resources(run, name):
    try:
        from .gpu_telemetry import GpuSampler
    except ImportError:
        from gpu_telemetry import GpuSampler
    gpu, gpu_error = None, None
    try:
        gpu = GpuSampler(run / (name + '-gpu.jsonl'), interval_ms=200)
        gpu.__enter__()
    except (OSError, RuntimeError) as error:
        gpu_error = str(error)
        if gpu is not None:
            gpu.close()
        gpu = None
    sampler = MemorySampler()
    try:
        with sampler:
            yield sampler
    finally:
        if gpu is not None:
            gpu.close()
        write(run / (name + '-resources.json'), {'process': sampler.summary(), 'gpu_error': gpu_error,
              'gpu_samples': len(gpu.samples) if gpu else 0,
              'gpu_scope': 'whole_card; unrelated desktop usage is not attributable to this process',
              'process_gpu_memory': None, 'process_gpu_memory_reason': 'not measured under Windows WDDM'})
        with (run / (name + '-process.jsonl')).open('x', encoding='utf-8', newline='\n') as stream:
            for sample in sampler.samples:
                append_row(stream, sample)


def validate_raw(rows, raw_root, run):
    try:
        from .full_corpus import reconstruct_record, clean_markup, resolve_pointer
    except ImportError:
        from full_corpus import reconstruct_record, clean_markup, resolve_pointer
    groups = defaultdict(list)
    for row in rows:
        groups[row['source']['file']].append(row)
    count = 0
    with (run / 'raw-verification.jsonl').open('x', encoding='utf-8', newline='\n') as stream:
        for name, records in sorted(groups.items()):
            path = (raw_root / name).resolve()
            if not path.is_relative_to(raw_root.resolve()):
                raise ValueError('source path traversal')
            actual = sha(path)
            if any(r['source']['file_sha256'] != actual for r in records):
                raise ValueError('frozen source hash mismatch: ' + name)
            original = read(path)
            for row in records:
                if reconstruct_record(original, row) != row['text']:
                    raise ValueError('frozen source reconstruction differs: ' + row['id'])
                for unit in schema.iter_units(row):
                    span = unit['span']
                    field = resolve_pointer(original, unit['pointer'])
                    if clean_markup(field[span['start']:span['end']]) != unit['text']:
                        raise ValueError('frozen source unit differs: ' + row['id'])
                count += 1
            append_row(stream, {'file': name, 'sha256': actual, 'parents': len(records)})
    return {'files': len(groups), 'parents': count, 'reconstructed': True,
            'mapping_coordinates': 'source spans locate full V2 units; unit_text_span locates cleaned text'}


def build(args):
    try:
        from . import embedding as engine
        from .embedding_chunking import make_children, audit_children
    except ImportError:
        import embedding as engine
        from embedding_chunking import make_children, audit_children
    engine.configure_threads()
    model_files = [args.model_dir / name for name in sorted(REQUIRED | {'README.md', 'model_manifest.json'})]
    reuse_run = getattr(args, 'reuse_e2_run', None)
    limit = 256 if args.variant == 'e3' else 512
    inputs = [args.corpus, *model_files]
    if reuse_run is not None:
        if args.variant != 'e3':
            raise ValueError('vector reuse is only supported for E3')
        reuse_run, reuse_manifest = load_run(reuse_run, 'build')
        if reuse_manifest['parameters']['variant'] != 'e2':
            raise ValueError('reuse requires an E2 index')
        for key in ('threads', 'interop_threads', 'batch_size', 'dtype', 'pooling', 'normalization'):
            if reuse_manifest['parameters'].get(key) != FIXED[key]:
                raise ValueError('reuse encoding configuration differs: ' + key)
        check_input(args.corpus, reuse_manifest)
        inputs += [reuse_run / n for n in ('run_manifest.json', 'index.json', 'children.jsonl', 'vectors.npy')]
    params = {'variant': args.variant, 'corpus': str(args.corpus.resolve()),
              'model_dir': str(args.model_dir.resolve()), 'raw_root': str(args.raw_root.resolve()),
              'max_tokens': limit, 'model_max_tokens': 512,
              'reuse_e2_run': str(reuse_run) if reuse_run else None}
    if args.variant == 'e3':
        try:
            from .embedding_granularity import PROTOCOL
        except ImportError:
            from embedding_granularity import PROTOCOL
        params['granularity_protocol_sha256'] = digest(PROTOCOL)
        note = PROJECT / '.agents/notes/proposed/2026-12-03-embedding-granularity.md'
        if note.is_file():
            inputs.append(note)
    with new_run('build', inputs, params, args.output_dir) as run:
        if args.variant == 'e3':
            write(run / 'protocol.json', PROTOCOL)
            if note.is_file():
                (run / 'preregistered-note.md').write_bytes(note.read_bytes())
        total = time.perf_counter()
        phases = {'before_import': memory_snapshot()}
        with resources(run, 'build'):
            started = time.perf_counter()
            import numpy as np
            import torch
            import transformers
            imports_seconds = time.perf_counter() - started
            phases['after_import'] = memory_snapshot()
            started = time.perf_counter()
            encoder = engine.Encoder(args.model_dir)
            load_seconds = time.perf_counter() - started
            phases['after_model_load'] = memory_snapshot()
            started = time.perf_counter()
            corpus = bm25_probe.load_corpus(args.corpus)
            # Default V2 must remain the exact BM25 experiment input.
            if args.corpus.resolve() == DEFAULT_CORPUS.resolve():
                _, prior = bm25_probe.load_run(DEFAULT_BM25)
                check_input(args.corpus, prior)
                if len(corpus) != 23254:
                    raise ValueError('unexpected default V2 parent count')
            schema.assert_snapshot_match(corpus, args.raw_root.name)
            raw_audit = validate_raw(corpus, args.raw_root, run)
            source_seconds = time.perf_counter() - started
            children, audits = [], []
            started = time.perf_counter()
            with (run / 'children.jsonl').open('x', encoding='utf-8', newline='\n') as stream:
                for row in corpus:
                    group = make_children(row, encoder.tokenizer, args.variant, max_tokens=limit)
                    audits.append(audit_children(row, group))
                    for child in group:
                        child['row'] = len(children)
                        effective = encoder.tokenizer(child['input_text'], add_special_tokens=True,
                            truncation=args.variant == 'e1', max_length=512, padding=False)['input_ids']
                        child['token_ids_sha256'] = digest(effective)
                        child['input_key'] = digest({'input_text': child['input_text'],
                            'encoder': encoder.identity, 'token_ids_sha256': child['token_ids_sha256']})
                        append_row(stream, child)
                        children.append(child)
            chunk_seconds = time.perf_counter() - started
            phases['before_encode'] = memory_snapshot()
            started = time.perf_counter()
            reused = []
            if reuse_run:
                try:
                    from .embedding_granularity import reuse_vectors
                except ImportError:
                    from embedding_granularity import reuse_vectors
                if read(reuse_run / 'index.json')['encoder'] != encoder.identity:
                    raise ValueError('E2 reuse encoder identity differs')
                old_vectors = np.load(reuse_run / 'vectors.npy', allow_pickle=False)
                vectors, reused = reuse_vectors(encoder, children, jsonl(reuse_run / 'children.jsonl'), old_vectors)
                del old_vectors
                write(run / 'vector-reuse.json', {'source_run': str(reuse_run),
                    'source_vectors_sha256': sha(reuse_run / 'vectors.npy'), 'rows': reused})
            else:
                vectors = encoder.encode([c['input_text'] for c in children], batch_size=8,
                                         truncation=args.variant == 'e1')
            encode_seconds = time.perf_counter() - started
            phases['after_encode'] = memory_snapshot()
            started = time.perf_counter()
            with (run / 'vectors.npy').open('xb') as stream:
                np.save(stream, vectors, allow_pickle=False)
            save_seconds = time.perf_counter() - started
        write(run / 'phases.json', phases)
        write(run / 'index.json', {'schema_version': 1, 'variant': args.variant,
            'corpus_sha256': sha(args.corpus), 'parents': len(corpus), 'rows': len(children),
            'children_sha256': sha(run / 'children.jsonl'), 'vectors_sha256': sha(run / 'vectors.npy'),
            'dtype': 'float32', 'shape': list(vectors.shape), 'encoder': encoder.identity,
            'chunking': {'version': 1, 'max_tokens': limit, 'overlap': 0},
            'raw_root': str(args.raw_root.resolve())})
        write(run / 'summary.json', {'action': 'build', 'variant': args.variant, 'parents': len(corpus),
            'children': len(children), 'lengths': distribution([c['tokens'] for c in children]),
            'children_per_parent': distribution(list(Counter(c['parent_id'] for c in children).values())),
            'reused_vectors': len(reused), 'newly_encoded_vectors': len(children) - len(reused),
            'build_timing_scope': 'actual build with reuse; not a from-scratch estimate' if reuse_run else 'from scratch',
            'original_lengths': distribution([c['original_tokens'] for c in children]),
            'split_reasons': dict(Counter(c['split_reason'] for c in children)),
            'intentional_truncated_parents': sum(c.get('intentional_truncation', False) for c in children),
            'raw_verification': raw_audit, 'coverage_audits': audits,
            'vector_payload_bytes': vectors.nbytes, 'vector_file_bytes': (run / 'vectors.npy').stat().st_size,
            'mapping_file_bytes': (run / 'children.jsonl').stat().st_size,
            'imports_seconds': imports_seconds, 'model_load_seconds': load_seconds,
            'source_validation_seconds': source_seconds, 'chunk_seconds': chunk_seconds,
            'encode_seconds': encode_seconds, 'save_seconds': save_seconds,
            'full_build_seconds': time.perf_counter() - total,
            'embedding_forward_batches': encoder.batch_count, 'llm_calls': 0,
            'runtime': encoder.runtime})
    return run


def load_index(run, corpus, int8=False):
    try:
        from . import embedding as engine
    except ImportError:
        import embedding as engine
    import numpy as np
    info = read(run / 'index.json')
    if info['corpus_sha256'] != digest_corpus_file(corpus):
        raise ValueError('index and corpus identity differ')
    children = jsonl(run / 'children.jsonl')
    if len(children) != info['rows'] or any(c['row'] != i for i, c in enumerate(children)):
        raise ValueError('vector row mapping differs')
    if sha(run / 'children.jsonl') != info['children_sha256'] or sha(run / 'vectors.npy') != info['vectors_sha256']:
        raise ValueError('index artifact hash differs')
    vectors = np.load(run / 'vectors.npy', allow_pickle=False)
    if list(vectors.shape) != info['shape'] or str(vectors.dtype) != info['dtype']:
        raise ValueError('vector array contract differs')
    inv = np.load(run / 'inv_norms.npy', allow_pickle=False) if int8 else None
    return engine.VectorIndex(vectors, children, corpus['rows'], inv_norms=inv)


def digest_corpus_file(corpus):
    return corpus['sha256']


def short_equivalence(e1, e2, indexes):
    """Batch padding can change rounding; unchanged input must retain the same embedding."""
    import numpy as np
    left, right = jsonl(e1 / 'children.jsonl'), jsonl(e2 / 'children.jsonl')
    groups = defaultdict(list)
    for i, child in enumerate(right):
        groups[child['parent_id']].append((i, child))
    max_absolute, min_cosine, checked = 0., 1., 0
    for i, child in enumerate(left):
        if child['original_tokens'] > 512:
            continue
        other, = groups[child['parent_id']]
        j, candidate = other
        if any(child[key] != candidate[key] for key in ('input_text', 'tokens', 'input_key', 'token_ids_sha256')):
            raise ValueError('unchanged E1/E2 input differs: ' + child['parent_id'])
        a, b = indexes['E1'].vectors[i], indexes['E2'].vectors[j]
        absolute, cosine = float(np.max(np.abs(a-b))), float(a @ b)
        max_absolute, min_cosine = max(max_absolute, absolute), min(min_cosine, cosine)
        if absolute > 1e-4 or cosine < 1 - 1e-5:
            raise ValueError('unchanged E1/E2 vector differs beyond FP32 tolerance')
        checked += 1
    return {'parents': checked, 'max_absolute_difference': max_absolute, 'minimum_cosine': min_cosine,
            'absolute_tolerance': 1e-4, 'cosine_tolerance': 1e-5, 'input_identity_equal': True}


def truncation_diagnostics(results, e1, e2):
    """Potential truncation recovery only; a later text review must identify the actual argument."""
    first = {c['parent_id']: c for c in jsonl(e1 / 'children.jsonl')}
    second = {c['child_id']: c for c in jsonl(e2 / 'children.jsonl')}
    rows = []
    for result in results:
        for hit in result['retrieved']:
            baseline = first[hit['id']]
            if not baseline.get('intentional_truncation'):
                continue
            child = second[hit['winning_child_id']]
            boundary = max((r['end'] for r in baseline['encoded_body_ranges']), default=0)
            for source in result['source_location']['sources']:
                if not any(m['id'] == hit['id'] for m in source['matches']):
                    continue
                slices = [s for s in child['source_slices'] if s['file'] == source['file']
                          and s['pointer'] == source['pointer']]
                positions = []
                for segment in slices:
                    span = segment['parent_span']
                    classification = ('outside_e1_prefix' if span['start'] >= boundary else
                                      'crosses_e1_boundary' if span['end'] > boundary else 'inside_e1_prefix')
                    positions.append({'parent_span': span, 'unit_text_span': segment['unit_text_span'],
                                      'source_unit_span': segment['span'], 'classification': classification})
                rows.append({'question_id': result['question_id'], 'parent_id': hit['id'],
                    'child_id': hit['winning_child_id'], 'file': source['file'], 'pointer': source['pointer'],
                    'e1_last_encoded_parent_offset': boundary, 'winning_child_contains_location': bool(slices),
                    'positions': positions, 'semantic_evidence_recovery': 'requires_text_review'})
    return rows


def case_panels(results, document, diagnostics):
    """Freeze representative candidates by metric change, without tuning retrieval parameters."""
    indexed = {arm: {r['question_id']: r for r in rows} for arm, rows in results.items()}
    questions = {q['id']: q for q in document['questions']}
    candidates = defaultdict(list)
    for qid, a in indexed['A'].items():
        e1, e2, h = (indexed[arm][qid] for arm in ('E1', 'E2', 'H'))
        av, ev, hv = matched(a), matched(e2), matched(h)
        for category, changes in [('embedding_gain', ev - av), ('semantic_mismatch_candidate', av - ev),
                                  ('truncation_candidate', ev - matched(e1)), ('rrf_loss', (av | ev) - hv)]:
            if changes:
                candidates[category].append((len(changes), qid))
        missing = [s for s in a['source_location']['sources'] if not s['in_corpus']]
        if missing:
            candidates['corpus_or_annotation_issue'].append((len(missing), qid))
    panels = []
    for category, changes in sorted(candidates.items()):
        for magnitude, qid in sorted(changes, key=lambda p: (-p[0], p[1]))[:2]:
            panels.append({'category': category, 'selection_magnitude': magnitude, 'question': questions[qid],
                'arms': {arm: rows[qid] for arm, rows in indexed.items()},
                'truncation': [d for d in diagnostics if d['question_id'] == qid],
                'semantic_status': 'requires_text_review'})
    return panels


def matched(row):
    return {(s['file'], s['pointer']) for s in row['source_location']['sources'] if s['matches']}


def complementarity(results):
    indexed = {arm: {r['question_id']: r for r in rows} for arm, rows in results.items()}
    values = []
    for qid in indexed['A']:
        a, e, h = (matched(indexed[arm][qid]) for arm in ('A', 'E2', 'H'))
        values.append({'question_id': qid, 'a_only': sorted(map(list, a - e)),
                       'e2_only': sorted(map(list, e - a)), 'shared': sorted(map(list, a & e)),
                       'fusion_retained_a_only': sorted(map(list, (a - e) & h)),
                       'fusion_retained_e2_only': sorted(map(list, (e - a) & h)),
                       'fusion_retained': sorted(map(list, (a | e) & h)),
                       'fusion_lost': sorted(map(list, (a | e) - h))})
    return values


def summarize_arm(rows, baseline):
    summary = evaluation.summarize(rows, len(baseline), 'completed', None)
    # The reused function's model_calls=0 means no LLM; do not mislabel embedding inference.
    summary.pop('model_calls')
    summary.update(llm_calls=0, by_type=evaluation.group_metrics(rows, 'type'),
                   by_difficulty=evaluation.group_metrics(rows, 'difficulty'))
    reference = {r['question_id']: r for r in baseline}
    changes = []
    for row in rows:
        prior = reference[row['question_id']]
        changes.append({'question_id': row['question_id'],
            'matched_delta': row['source_location']['matched_locations'] - prior['source_location']['matched_locations'],
            'hit_delta': (row['source_location']['hit_at_k'] or 0) - (prior['source_location']['hit_at_k'] or 0),
            'coverage_delta': (row['source_location']['coverage_at_k'] or 0) - (prior['source_location']['coverage_at_k'] or 0),
            'added': sorted(map(list, matched(row) - matched(prior))),
            'lost': sorted(map(list, matched(prior) - matched(row))),
            'before_ids': [r['id'] for r in prior['retrieved']],
            'after_ids': [r['id'] for r in row['retrieved']]})
    summary['changes_vs_A'] = changes
    summary['improved_questions'] = sum(r['matched_delta'] > 0 for r in changes)
    summary['regressed_questions'] = sum(r['matched_delta'] < 0 for r in changes)
    return summary


def result_row(question, arm, hits, available, seconds):
    return {'schema_version': 1, 'protocol_id': evaluation.PROTOCOL_ID, 'arm': arm,
        'question_id': question['id'], 'question': question['question'], 'type': question['type'],
        'difficulty': question['difficulty'], 'execution_status': 'completed',
        'retrieval_seconds': seconds, 'retrieved': hits[:5],
        'ranking': [{k: h[k] for k in ('id', 'score', 'winning_child_id') if k in h} for h in hits],
        'source_location': evaluation.score_locations(question['sources'], hits[:5], available)}


def evaluate(args):
    try:
        from . import embedding as engine
        from .bm25 import BM25Index, Tokenizer
    except ImportError:
        import embedding as engine
        from bm25 import BM25Index, Tokenizer
    engine.configure_threads()
    e1, m1 = load_run(args.e1_run, 'build')
    e2, m2 = load_run(args.e2_run, 'build')
    prior, am = bm25_probe.load_run(args.bm25_run)
    corpus_path = source_path(m1)
    if source_path(m2) != corpus_path or m1['parameters']['variant'] != 'e1' or m2['parameters']['variant'] != 'e2':
        raise ValueError('expected E1 and E2 of the same corpus')
    for manifest in (m1, m2, am):
        check_input(corpus_path, manifest)
    check_input(args.questions, am)
    if read(e1 / 'index.json')['encoder'] != read(e2 / 'index.json')['encoder']:
        raise ValueError('E1 and E2 encoder configurations differ')
    inputs = [corpus_path, args.questions, prior / 'run_manifest.json', prior / 'A-index.json',
              prior / 'results.jsonl', e1 / 'run_manifest.json', e2 / 'run_manifest.json',
              e1 / 'index.json', e2 / 'index.json']
    params = {'corpus': str(corpus_path), 'questions': str(args.questions.resolve()),
              'e1_run': str(e1), 'e2_run': str(e2), 'bm25_run': str(prior), 'rounds': args.rounds,
              'protocol_id': evaluation.PROTOCOL_ID}
    with new_run('evaluate', inputs, params, args.output_dir) as run:
        import numpy as np
        rows = bm25_probe.load_corpus(corpus_path)
        document = read(args.questions)
        evaluation.validate_inputs(document, rows)
        corpus = {'rows': rows, 'sha256': sha(corpus_path)}
        available = evaluation.corpus_locations(rows)
        a = BM25Index.load(prior / 'A-index.json', rows, Tokenizer('jieba'))
        indexes = {'E1': load_index(e1, corpus), 'E2': load_index(e2, corpus)}
        write(run / 'short-equivalence.json', short_equivalence(e1, e2, indexes))
        encoder = engine.Encoder(Path(m1['parameters']['model_dir']))
        if encoder.identity != read(e1 / 'index.json')['encoder']:
            raise ValueError('query encoder differs from document encoder')
        query_started = time.perf_counter()
        query_vectors = encoder.encode([engine.QUERY_INSTRUCTION + q['question'] for q in document['questions']],
                                       batch_size=1, truncation=False)
        query_seconds = time.perf_counter() - query_started
        with (run / 'queries.npy').open('xb') as stream:
            np.save(stream, query_vectors, allow_pickle=False)
        write(run / 'queries.json', {'ids': [q['id'] for q in document['questions']],
            'questions_sha256': sha(args.questions), 'encoder': encoder.identity})
        historical = {r['question_id']: r for r in jsonl(prior / 'results.jsonl') if r['arm'] == 'A'}
        results = {arm: [] for arm in ('A', 'E1', 'E2', 'H')}
        with (run / 'results.jsonl').open('x', encoding='utf-8', newline='\n') as stream:
            for q, query in zip(document['questions'], query_vectors):
                started = time.perf_counter()
                ahits = a.search(q['question'], 100, aliases=())
                a_seconds = time.perf_counter() - started
                old = historical[q['id']]
                if [h['id'] for h in ahits[:5]] != [h['id'] for h in old['retrieved']]:
                    raise ValueError('reused A Top5 ranking differs: ' + q['id'])
                hits = {'A': ahits}
                seconds = {'A': a_seconds}
                for arm in ('E1', 'E2'):
                    started = time.perf_counter()
                    hits[arm] = indexes[arm].search(query, 100)
                    seconds[arm] = time.perf_counter() - started
                started = time.perf_counter()
                hits['H'] = engine.rrf([ahits, hits['E2']], top_k=5, k=60)
                seconds['H'] = a_seconds + seconds['E2'] + time.perf_counter() - started
                for arm in results:
                    row = result_row(q, arm, hits[arm], available, seconds[arm])
                    if arm == 'A' and row['source_location'] != old['source_location']:
                        raise ValueError('reused A location scores differ: ' + q['id'])
                    results[arm].append(row)
                    append_row(stream, row)
        summary = {'action': 'evaluate', 'arms': {arm: summarize_arm(values, results['A'])
                   for arm, values in results.items()}, 'query_encode_seconds': query_seconds,
                   'embedding_forward_batches': encoder.batch_count, 'llm_calls': 0,
                   'query_encoder': encoder.identity, 'timing_scope': 'quality pass excludes query encoding; see performance'}
        write(run / 'complementarity.json', complementarity(results))
        diagnostics = truncation_diagnostics(results['E2'], e1, e2)
        write(run / 'truncation-diagnostics.json', diagnostics)
        write(run / 'case-panels.json', case_panels(results, document, diagnostics))
        write(run / 'summary.json', summary)
        del indexes, encoder, query_vectors, a
        gc.collect()
        performance(run, params, ['A', 'E1', 'E2', 'H'], args.rounds)
    return run


def int8(args):
    try:
        from . import embedding as engine
    except ImportError:
        import embedding as engine
    engine.configure_threads()
    e2, em = load_run(args.e2_run, 'build')
    prior, pm = load_run(args.retrieval_run, 'evaluate')
    if Path(pm['parameters']['e2_run']) != e2:
        raise ValueError('INT8 source is not the evaluated E2')
    check_input(e2 / 'run_manifest.json', pm)
    check_input(e2 / 'index.json', pm)
    cp, qp = source_path(em), source_path(pm, 'questions')
    check_input(cp, em)
    check_input(qp, pm)
    inputs = [e2 / 'run_manifest.json', e2 / 'vectors.npy', e2 / 'children.jsonl',
              e2 / 'index.json', prior / 'run_manifest.json', prior / 'queries.npy', prior / 'queries.json', cp, qp]
    params = {'e2_run': str(e2), 'retrieval_run': str(prior), 'corpus': str(cp), 'questions': str(qp),
              'rounds': args.rounds, 'quantization': 'per-vector symmetric maxabs/127, nearest-even, int32 accumulate'}
    with new_run('int8', inputs, params, args.output_dir) as run:
        import numpy as np
        import shutil
        start = time.perf_counter()
        vectors = np.load(e2 / 'vectors.npy', allow_pickle=False)
        quantized, scales, inv = engine.quantize(vectors)
        for name, array in [('vectors', quantized), ('scales', scales), ('inv_norms', inv)]:
            with (run / (name + '.npy')).open('xb') as stream:
                np.save(stream, array, allow_pickle=False)
        shutil.copyfile(e2 / 'children.jsonl', run / 'children.jsonl')
        info = read(e2 / 'index.json')
        info.update(dtype='int8', vectors_sha256=sha(run / 'vectors.npy'))
        write(run / 'index.json', info)
        quantize_seconds = time.perf_counter() - start
        document, corpus_rows = read(qp), bm25_probe.load_corpus(cp)
        evaluation.validate_inputs(document, corpus_rows)
        corpus = {'rows': corpus_rows, 'sha256': sha(cp)}
        index = load_index(run, corpus, int8=True)
        queries = np.load(prior / 'queries.npy', allow_pickle=False)
        query_identity = read(prior / 'queries.json')
        if query_identity['ids'] != [q['id'] for q in document['questions']]:
            raise ValueError('query row mapping differs')
        if (query_identity['questions_sha256'] != sha(qp)
                or query_identity['encoder'] != read(e2 / 'index.json')['encoder']):
            raise ValueError('query encoder or question identity differs')
        if queries.shape != (len(document['questions']), 512) or queries.dtype != np.float32:
            raise ValueError('query vector array contract differs')
        available = evaluation.corpus_locations(corpus_rows)
        reference = [r for r in jsonl(prior / 'results.jsonl') if r['arm'] == 'E2']
        if [r['question_id'] for r in reference] != [q['id'] for q in document['questions']]:
            raise ValueError('reference question panel differs')
        results, ranks = [], []
        with (run / 'results.jsonl').open('x', encoding='utf-8', newline='\n') as stream:
            for q, query, before in zip(document['questions'], queries, reference):
                start = time.perf_counter()
                hits = index.search(query, 100)
                row = result_row(q, 'E2_INT8', hits, available, time.perf_counter() - start)
                results.append(row)
                append_row(stream, row)
                old = [r['id'] for r in before['ranking']]
                new = [r['id'] for r in row['ranking']]
                ranks.append({'question_id': q['id'], 'top5_order_equal': old[:5] == new[:5],
                    'top5_set_equal': set(old[:5]) == set(new[:5]),
                    'top5_overlap': len(set(old[:5]) & set(new[:5])),
                    'rank_changes': [{'id': pid, 'fp32_rank': old.index(pid)+1 if pid in old else None,
                        'int8_rank': new.index(pid)+1 if pid in new else None} for pid in dict.fromkeys(old + new)]})
        write(run / 'rank-changes.json', ranks)
        summary = summarize_arm(results, reference)
        summary['changes_vs_E2_FP32'] = summary.pop('changes_vs_A')
        summary.update(action='int8', comparison_baseline='E2_FP32', quantize_seconds=quantize_seconds,
            vector_payload_bytes=quantized.nbytes, auxiliary_payload_bytes=scales.nbytes + inv.nbytes,
            vector_file_bytes=(run / 'vectors.npy').stat().st_size,
            auxiliary_file_bytes=sum((run / (n + '.npy')).stat().st_size for n in ('scales', 'inv_norms')),
            embedding_forward_batches=0, native_int8_acceleration=False,
            compute='NumPy einsum int8 operands/int32 accumulator, float32 norm factors; no full FP32 dequantization',
            same_top5_order=sum(r['top5_order_equal'] for r in ranks),
            same_top5_set=sum(r['top5_set_equal'] for r in ranks))
        write(run / 'summary.json', summary)
        del vectors, quantized, scales, inv, index, queries
        gc.collect()
        performance(run, params, ['search_fp32', 'search_int8'], args.rounds)
    return run


def environment():
    result = {'python': platform.python_version(), 'platform': platform.platform(),
              'logical_processors': os.cpu_count(), 'game_coexistence': 'not_tested',
              'qwen9b_coexistence': 'not_tested', 'cold_file_cache': 'not_controlled',
              'clock_domains': {name: vars(time.get_clock_info(name)) for name in ('perf_counter', 'monotonic')}}
    if sys.platform == 'win32':
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                r'HARDWARE\DESCRIPTION\System\CentralProcessor\0') as key:
            result['cpu'] = winreg.QueryValueEx(key, 'ProcessorNameString')[0].strip()
    else:
        result['cpu'] = platform.processor()
    result['dependencies'] = {name: importlib.metadata.version(name) for name in
                             ('numpy', 'torch', 'transformers', 'tokenizers', 'threadpoolctl', 'psutil', 'jieba')}
    import psutil
    result['background_models_or_game'] = []
    for process in psutil.process_iter(['name']):
        name = (process.info['name'] or '').lower()
        if any(term in name for term in ('genshin', 'yuanshen', 'llama-server')):
            result['background_models_or_game'].append(name)
    result['cpu_inference_build'] = '+cpu' in result['dependencies']['torch']
    return result


def stop_worker(process):
    """Stop only the owned worker and the descendants observed before termination."""
    import psutil
    try:
        descendants = psutil.Process(process.pid).children(recursive=True)
    except psutil.NoSuchProcess:
        descendants = []
    for child in descendants:
        try:
            child.terminate()
        except psutil.NoSuchProcess:
            pass
    if process.poll() is None:
        process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=10)
    _, alive = psutil.wait_procs(descendants, timeout=5)
    for child in alive:
        try:
            child.kill()
        except psutil.NoSuchProcess:
            pass
    _, alive = psutil.wait_procs(alive, timeout=5)
    if alive:
        raise RuntimeError('owned worker descendants did not stop')


def worker(request):
    """Private owned subprocess: one precision/arm resident; no parent FP32 vector allocation."""
    try:
        from . import embedding as engine
        from .bm25 import BM25Index, Tokenizer
    except ImportError:
        import embedding as engine
        from bm25 import BM25Index, Tokenizer
    engine.configure_threads()
    output, arm = Path(request['output']), request['arm']
    output.mkdir(exist_ok=False)
    phases, timings = {'before_import': memory_snapshot()}, {}
    start = time.perf_counter()
    np = None
    if arm != 'A':
        import numpy as np
    import threadpoolctl
    encoder = None
    if arm in ('E1', 'E2', 'E3', 'H'):
        import torch
        import transformers
    timings['imports_seconds'] = time.perf_counter() - start
    phases['after_import'] = memory_snapshot()
    if arm in ('E1', 'E2', 'E3', 'H'):
        encoder_run = Path(request.get('e3_run') if arm == 'E3' else request.get('e1_run', request['e2_run']))
        info = read(encoder_run / 'run_manifest.json')
        start = time.perf_counter()
        encoder = engine.Encoder(Path(info['parameters']['model_dir']))
        if encoder.identity != read(encoder_run / 'index.json')['encoder']:
            raise ValueError('performance query encoder differs from document encoder')
        timings['model_load_seconds'] = time.perf_counter() - start
        phases['after_model_load'] = memory_snapshot()
    start = time.perf_counter()
    rows = bm25_probe.load_corpus(Path(request['corpus']))
    document = read(request['questions'])
    timings['corpus_load_seconds'] = time.perf_counter() - start
    phases['after_corpus_load'] = memory_snapshot()
    bm25, index, queries = None, None, None
    if arm in ('A', 'H'):
        start = time.perf_counter()
        bm25 = BM25Index.load(Path(request['bm25_run']) / 'A-index.json', rows, Tokenizer('jieba'))
        timings['bm25_load_seconds'] = time.perf_counter() - start
        phases['after_bm25_load'] = memory_snapshot()
    if arm != 'A':
        index_run = Path(request['e1_run'] if arm == 'E1' else request['e2_run'])
        if arm == 'E3':
            index_run = Path(request['e3_run'])
        if arm == 'search_int8':
            index_run = Path(request['int8_run'])
        start = time.perf_counter()
        vectors = np.load(index_run / 'vectors.npy', allow_pickle=False)
        inv = np.load(index_run / 'inv_norms.npy', allow_pickle=False) if arm == 'search_int8' else None
        scales = np.load(index_run / 'scales.npy', allow_pickle=False) if arm == 'search_int8' else None
        timings['vector_load_seconds'] = time.perf_counter() - start
        phases['after_vector_load'] = memory_snapshot()
        start = time.perf_counter()
        children = jsonl(index_run / 'children.jsonl')
        index = engine.VectorIndex(vectors, children, rows, inv_norms=inv)
        # VectorIndex retains compact IDs/row arrays; source-rich build records are offline audit data.
        del children
        gc.collect()
        timings['mapping_validation_seconds'] = time.perf_counter() - start
        phases['after_mapping_load'] = memory_snapshot()
        if arm.startswith('search_'):
            queries = np.load(Path(request['retrieval_run']) / 'queries.npy', allow_pickle=False)
    pools = threadpoolctl.threadpool_limits(limits=2)
    runtime = {'threadpools': threadpoolctl.threadpool_info(),
               'encoder': encoder.runtime if encoder else None,
               'numpy_cpu_features': {k: bool(v) for k, v in np._core._multiarray_umath.__cpu_features__.items()
                                      if 'AVX' in k or 'VNNI' in k} if np is not None else {},
               'native_int8_acceleration': False if arm == 'search_int8' else None}
    records = []

    def query(qindex, phase):
        question = document['questions'][qindex]
        start = time.perf_counter()
        encoded = encoder.query(question['question']) if encoder else None
        encode_end = time.perf_counter()
        ahits = bm25.search(question['question'], 100 if arm == 'H' else 5, aliases=()) if bm25 else None
        bm25_end = time.perf_counter()
        vhits = index.search(queries[qindex] if queries is not None else encoded,
                             100 if arm == 'H' else 5) if index else None
        vector_end = time.perf_counter()
        hits = engine.rrf([ahits, vhits], top_k=5, k=60) if arm == 'H' else ahits if arm == 'A' else vhits
        end = time.perf_counter()
        records.append({'question_id': question['id'], 'arm': arm, 'round': request['round'], 'phase': phase,
            'total_seconds': end - start, 'query_encode_seconds': encode_end - start if encoder else None,
            'bm25_seconds': bm25_end - encode_end if bm25 else None,
            'vector_seconds': vector_end - bm25_end if index else None,
            'fusion_seconds': end - vector_end if arm == 'H' else None,
            'query_quantization_seconds': index.last_timings.get('query_quantization_seconds', 0) if index else None,
            'vector_scan_seconds': index.last_timings.get('scan_seconds') if index else None,
            'parent_aggregation_seconds': index.last_timings.get('aggregation_seconds') if index else None,
            'ids': [r['id'] for r in hits]})

    def workload():
        phases['before_queries'] = memory_snapshot()
        query(0, 'first')
        for i in range(5):
            query(i % len(document['questions']), 'warmup')
        for i in range(len(document['questions'])):
            query(i, 'steady')
        phases['after_queries'] = memory_snapshot()

    if request['resources']:
        with resources(output, 'online'):
            workload()
    else:
        workload()
    write(output / 'samples.json', records)
    write(output / 'phases.json', {'memory': phases, 'timings': timings, 'runtime': runtime,
          'embedding_forward_batches': encoder.batch_count if encoder else 0,
          'process_scope': 'one arm, one index precision; excludes orchestrator'})
    del pools


def performance(run, parameters, arms, rounds):
    base = run / 'performance'
    base.mkdir()
    env = environment()
    write(base / 'environment.json', env)
    jobs, samples = [], []
    for round_number in range(1, rounds + 2):
        resource_pass = round_number == rounds + 1
        order = arms if round_number % 2 else list(reversed(arms))
        for position, arm in enumerate(order, 1):
            name = ('resources' if resource_pass else f'round-{round_number}') + '-' + arm
            output = base / name
            request = {**parameters, 'arm': arm, 'round': round_number, 'resources': resource_pass,
                       'output': str(output), 'int8_run': str(run)}
            request_file = base / (name + '-request.json')
            write(request_file, request)
            print('performance ' + name, flush=True)
            with (base / (name + '.log')).open('xb') as log:
                process = subprocess.Popen([sys.executable, '-B', str(Path(__file__).resolve()),
                    '_worker', '--request', str(request_file)], stdout=log, stderr=subprocess.STDOUT,
                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                try:
                    code = process.wait(timeout=3600)
                finally:
                    if process.poll() is None:
                        stop_worker(process)
                if code:
                    raise RuntimeError('performance worker failed; see ' + str(base / (name + '.log')))
            jobs.append({'arm': arm, 'round': round_number, 'resources': resource_pass,
                         'order': position, 'directory': name})
            if not resource_pass:
                samples.extend(read(output / 'samples.json'))
    summary = {}
    for arm in arms:
        summary[arm] = {}
        for phase in ('first', 'warmup', 'steady'):
            selected = [s for s in samples if s['arm'] == arm and s['phase'] == phase]
            summary[arm][phase] = {field: distribution([s[field] for s in selected if s[field] is not None])
                for field in ('total_seconds', 'query_encode_seconds', 'bm25_seconds', 'vector_seconds',
                              'fusion_seconds', 'query_quantization_seconds', 'vector_scan_seconds',
                              'parent_aggregation_seconds')}
    write(base / 'summary.json', {'jobs': jobs, 'arms': summary,
          'rounds': {str(n): {a: distribution([s['total_seconds'] for s in samples if s['round'] == n
                    and s['arm'] == a and s['phase'] == 'steady']) for a in arms} for n in range(1, rounds+1)},
          'limitations': ['fresh processes do not imply cold filesystem cache',
              'timing passes exclude resource polling; resource pass latencies are excluded',
              'game and Qwen9B coexistence not tested']})


def report(args):
    retrieval, rm = load_run(args.retrieval_run, 'evaluate')
    quantized, qm = load_run(args.int8_run, 'int8')
    if Path(qm['parameters']['retrieval_run']) != retrieval:
        raise ValueError('report inputs are not paired')
    inputs = [retrieval / 'run_manifest.json', quantized / 'run_manifest.json']
    if args.decisions:
        inputs.append(args.decisions)
    with new_run('report', inputs, {'retrieval_run': str(retrieval), 'int8_run': str(quantized)}, args.output_dir) as run:
        r, q = read(retrieval / 'summary.json'), read(quantized / 'summary.json')
        decisions = read(args.decisions) if args.decisions else {'status': 'not_reviewed', 'cases': []}
        if args.decisions:
            if decisions.get('retrieval_manifest_sha256') != sha(retrieval / 'run_manifest.json'):
                raise ValueError('case decisions belong to another retrieval run')
            cp = source_path(rm)
            check_input(cp, rm)
            parents = {p['id']: p for p in bm25_probe.load_corpus(cp)}
            question_ids = {v['question_id'] for v in jsonl(retrieval / 'results.jsonl')}
            for case in decisions.get('cases', []):
                if case.get('question_id') not in question_ids or not case.get('reason'):
                    raise ValueError('case requires a known question and reason')
                for evidence in case.get('evidence', []):
                    row = parents.get(evidence.get('parent_id'))
                    if row is None or not evidence.get('quote') or evidence['quote'] not in row['text']:
                        raise ValueError('case quote is absent from its frozen parent text')
            decisions['validation'] = 'run identity, known question IDs and exact parent quotations checked; semantic judgment remains AI review'
        write(run / 'decisions.json', decisions)
        lines = ['# Embedding 检索与 CPU 技术探针', '',
            '固定 V2、110 题、Top5；指标为来源位置代理，不等于语义覆盖或答案正确。', '',
            '| 组 | Hit@5 | 宏 Coverage | 微 Coverage |', '| --- | ---: | ---: | ---: |']
        for arm, s in [*r['arms'].items(), ('E2_INT8', q)]:
            lines.append(f"| {arm} | {evaluation.percentage(s['source_location_hit_at_k'])} | "
                         f"{evaluation.percentage(s['source_location_macro_coverage_at_k'])} | {s['matched_locations']}/{s['annotated_locations']} |")
        lines += ['', '## 稳态查询延迟', '', '| 组 | P50 ms | P95 ms | Max ms |', '| --- | ---: | ---: | ---: |']
        for root in (retrieval, quantized):
            perf = read(root / 'performance/summary.json')
            for arm, values in perf['arms'].items():
                s = values['steady']['total_seconds']
                lines.append(f"| {arm} | {s['p50']*1000:.3f} | {s['p95']*1000:.3f} | {s['max']*1000:.3f} |")
        lines += ['', 'A/E1/E2/H 为完整在线检索；search_fp32/search_int8 仅搜索已生成查询向量。',
                  '首次、预热、逐轮数据及资源边界见输入运行 performance。INT8 未声明原生加速。']
        lines += detailed_report(retrieval, quantized, rm, r, q, decisions)
        with (run / 'report.md').open('x', encoding='utf-8', newline='\n') as stream:
            stream.write('\n'.join(lines) + '\n')
        write(run / 'summary.json', {'action': 'report', 'review_status': 'not_reviewed',
            'cases_review_status': 'ai_text_review' if args.decisions else 'not_reviewed',
            'validated_case_count': len(decisions.get('cases', [])),
            'retrieval_run': str(retrieval), 'int8_run': str(quantized), 'llm_calls': 0,
            'recommendation': decisions.get('recommendation', 'pending_text_review')})
    return run


def detailed_report(retrieval, quantized, manifest, results, quantization, decisions):
    lines = ['', '## 输入与变量控制', '',
        f"语料 SHA-256：`{sha(source_path(manifest))}`。题库 SHA-256：`{sha(source_path(manifest, 'questions'))}`。",
        'E1/E2 官方 Safetensors、CPU FP32、CLS、L2、512 维、2 线程，文档 batch=8；查询 batch=1。',
        'H 固定等权 RRF k=60、两路父块 Top100。INT8 复用原始 FP32 文档和查询向量。', '',
        '## 全量构建', '',
        '| 组 | 父块 | 向量数 | Token P50/P90/P95/P99/Max | 编码秒 | 数据阶段秒 | 向量文件 MiB |',
        '| --- | ---: | ---: | --- | ---: | ---: | ---: |']
    environment_path = retrieval / 'performance/environment.json'
    if environment_path.is_file():
        env = read(environment_path)
        lines[2:2] = [f"CPU：{env['cpu']}，{env['logical_processors']} 逻辑处理器；依赖版本："
                       f"`{json.dumps(env['dependencies'], ensure_ascii=False)}`。", '']
    build_notes = []
    for arm, field in [('E1', 'e1_run'), ('E2', 'e2_run')]:
        path = Path(manifest['parameters'][field])
        load_run(path, 'build')
        s = read(path / 'summary.json')
        d = s['lengths']
        lengths = '/'.join(str(d[key]) for key in ('p50', 'p90', 'p95', 'p99', 'max'))
        lines.append(f"| {arm} | {s['parents']} | {s['children']} | {lengths} | {s['encode_seconds']:.2f} | "
                     f"{s['full_build_seconds']:.2f} | {s['vector_file_bytes']/1048576:.2f} |")
        build_notes += ['', f"{arm} 框架导入 {s['imports_seconds']:.3f}s，模型加载 {s['model_load_seconds']:.3f}s，"
            f"来源读取／校验 {s['source_validation_seconds']:.3f}s，切块 {s['chunk_seconds']:.3f}s，写向量 {s['save_seconds']:.3f}s。",
            f"正文覆盖审计 {len(s['coverage_audits'])}/{s['parents']}；原文复原 {s['raw_verification']['parents']} 块。"
            f"切分原因：`{json.dumps(s['split_reasons'], ensure_ascii=False)}`。", '']
        if (path / 'build-resources.json').is_file():
            res = read(path / 'build-resources.json')['process']
            mem = read(path / 'phases.json')
            build_notes += [f"{arm} 模型加载前（框架导入后）RSS {mem['after_import']['rss_bytes']/1048576:.2f} MiB，"
                f"加载后 {mem['after_model_load']['rss_bytes']/1048576:.2f} MiB；构建采样峰值 RSS "
                f"{res['sampled_peak_rss_bytes']/1048576:.2f} MiB，平均 CPU {res['mean_cpu_cores']:.3f} 核当量。", '']
    lines += build_notes
    lines += ['', '数据阶段计时不含运行清单输入／输出哈希封存；完整运行时段可由 manifest.created_at/finished_at 复算。'
              '模型加载计时包含模型指纹验证。首轮构建有资源采样，正常桌面和短时离线测试未关闭。']
    eq = read(retrieval / 'short-equivalence.json')
    lines += [f"未超长父块 {eq['parents']} 条输入身份一致；最大向量绝对差 {eq['max_absolute_difference']:.3g}，"
              f"最小余弦 {eq['minimum_cosine']:.8f}。", '', '## 逐题增退与互补', '',
              '| 组 | 相对 A 改善题 | 退化题 |', '| --- | ---: | ---: |']
    for arm, s in results['arms'].items():
        lines.append(f"| {arm} | {s['improved_questions']} | {s['regressed_questions']} |")
    comp = read(retrieval / 'complementarity.json')
    lines += ['', '按逐题唯一来源位置统计：' + '；'.join(f"{key}={sum(len(v[key]) for v in comp)}"
              for key in ('a_only', 'e2_only', 'shared', 'fusion_retained_a_only',
                          'fusion_retained_e2_only', 'fusion_retained', 'fusion_lost')) + '。',
              '独有位置仍需核对实际论据，标注不穷尽等价出处。完整逐题增退见 summary.json。']
    for field, title in [('by_type', '题型'), ('by_difficulty', '难度')]:
        lines += ['', f'## 按{title}', '', '| 组 | 分组 | 命中题/计分题 | 宏 Coverage | 微 Coverage |',
                  '| --- | --- | ---: | ---: | ---: |']
        for arm, s in results['arms'].items():
            for group in s[field]:
                lines.append(f"| {arm} | {group['label']} | {group['hits']}/{group['scored']} | "
                             f"{evaluation.percentage(group['macro'])} | {evaluation.percentage(group['micro'])} |")
    lines += ['', '## 首次、预热及搜索阶段', '',
              '| 组 | 阶段 | N | P50 ms | P95 ms | Max ms |', '| --- | --- | ---: | ---: | ---: | ---: |']
    for root in (retrieval, quantized):
        perf = read(root / 'performance/summary.json')
        for arm, values in perf['arms'].items():
            entries = [(phase, values[phase]['total_seconds']) for phase in ('first', 'warmup')]
            entries += [(key, value) for key, value in values['steady'].items()
                        if key != 'total_seconds' and value['count']]
            for name, s in entries:
                lines.append(f"| {arm} | {name} | {s['count']} | {s['p50']*1000:.3f} | "
                             f"{s['p95']*1000:.3f} | {s['max']*1000:.3f} |")
    lines += ['', '每条件每轮新进程，首次 1 次、预热 5 次；操作系统文件缓存未清空。', '',
        '## 独立资源进程', '', '| 组 | 导入后 RSS MiB | 模型后 RSS MiB | 查询前 RSS MiB | '
        '查询期峰值 RSS MiB | 查询前私有 USS MiB | 平均 CPU 核 | 采样点 |', '| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |']
    resource_notes = []
    for root in (retrieval, quantized):
        perf = read(root / 'performance/summary.json')
        for job in perf['jobs']:
            if not job['resources']:
                continue
            path = root / 'performance' / job['directory']
            phases = read(path / 'phases.json')
            mem = phases['memory']
            res = read(path / 'online-resources.json')['process']
            def mib(value):
                return '未测' if value is None else f'{value/1048576:.2f}'
            model = mem.get('after_model_load', {}).get('rss_bytes')
            lines.append(f"| {job['arm']} | {mib(mem['after_import']['rss_bytes'])} | {mib(model)} | "
                f"{mib(mem['before_queries']['rss_bytes'])} | {mib(res.get('sampled_peak_rss_bytes'))} | "
                f"{mib(mem['before_queries']['uss_bytes'])} | {res['mean_cpu_cores']:.3f} | {res['samples']} |")
            load = phases['timings']
            resource_notes += ['', f"{job['arm']} 加载计时秒：`{json.dumps(load, ensure_ascii=False)}`。",
                      f"实际线程池：`{json.dumps(phases['runtime']['threadpools'], ensure_ascii=False)}`。", '']
    lines += resource_notes
    lines += ['', '资源轮单独运行，延迟不混入计时轮。RSS/USS 包含对应进程的框架、父语料、映射和向量；'
              '查询期峰值为采样值，加载阶段另看前后快照。进程 GPU 显存未测，整卡采样不能归因于本模型。'
              '进程计时使用 perf_counter，GPU 采样使用 monotonic，Python 3.11 Windows 下不直接拼接两者的绝对时间。', '',
              '## INT8 对照', '',
              f"向量数据 {quantization['vector_payload_bytes']/1048576:.2f} MiB，辅助数组数据 "
              f"{quantization['auxiliary_payload_bytes']/1048576:.2f} MiB；实际文件分别 "
              f"{quantization['vector_file_bytes']/1048576:.2f} 与 {quantization['auxiliary_file_bytes']/1048576:.2f} MiB。",
              f"{quantization['expected_questions']} 题中 Top5 顺序相同 {quantization['same_top5_order']} 题、集合相同 "
              f"{quantization['same_top5_set']} 题。逐题排名见 rank-changes.json。",
              '逐向量 maxabs/127、最近偶数舍入；INT8 输入、INT32 累加，再用量化范数计算余弦。'
              '不反量化整个文档矩阵，不声称 NumPy 的计算调用了 VNNI；CPU 特性与实际库记录在 performance。', '',
              '## 案例与建议', '', str(decisions.get('recommendation', '待原文核对')),
              str(decisions.get('reason', '')), '', str(decisions.get('vector_storage_recommendation', ''))]
    if decisions.get('limitations'):
        lines += ['', '测量与解释限制：' + '；'.join(decisions['limitations']) + '。']
    for case in decisions.get('cases', []):
        lines += ['', f"### {case['question_id']} · {case.get('category', '文本核对')}", '', case['reason']]
        for evidence in case.get('evidence', []):
            lines += ['', f"父块 `{evidence['parent_id']}`：", '',
                      '\n'.join('> ' + line for line in evidence['quote'].splitlines())]
    lines += ['', '案例判断是 AI 文本分析，不是用户逐题验收；完整核对对象和身份见 decisions.json。', '',
              '真实游戏与 Qwen 9B 共存未验证；GGUF 部署为后续阶段，未改变默认基线。', '',
              f'检索原件：{retrieval.as_posix()}', f'INT8 原件：{quantized.as_posix()}']
    return lines


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True,
        metavar='{build,evaluate,int8,report,compare-granularity,report-granularity}')
    p = commands.add_parser('build')
    p.add_argument('--variant', choices=['e1', 'e2', 'e3'], required=True)
    p.add_argument('--reuse-e2-run', type=Path)
    p.add_argument('--model-dir', type=Path, default=DEFAULT_MODEL)
    p.add_argument('--corpus', type=Path, default=DEFAULT_CORPUS)
    p.add_argument('--raw-root', type=Path, default=PROJECT / catalog.load_catalog()['raw_input']['path'])
    p.set_defaults(func=build)
    p = commands.add_parser('evaluate')
    p.add_argument('--e1-run', type=Path, required=True)
    p.add_argument('--e2-run', type=Path, required=True)
    p.add_argument('--bm25-run', type=Path, default=DEFAULT_BM25)
    p.add_argument('--questions', type=Path, default=DEFAULT_QUESTIONS)
    p.add_argument('--rounds', type=positive, default=5)
    p.set_defaults(func=evaluate)
    p = commands.add_parser('int8')
    p.add_argument('--e2-run', type=Path, required=True)
    p.add_argument('--retrieval-run', type=Path, required=True)
    p.add_argument('--rounds', type=positive, default=5)
    p.set_defaults(func=int8)
    p = commands.add_parser('report')
    p.add_argument('--retrieval-run', type=Path, required=True)
    p.add_argument('--int8-run', type=Path, required=True)
    p.add_argument('--decisions', type=Path)
    p.set_defaults(func=report)
    def granularity_call(args):
        try:
            from . import embedding_granularity as granularity
        except ImportError:
            import embedding_granularity as granularity
        return (granularity.compare if args.command == 'compare-granularity' else granularity.report)(args)
    p = commands.add_parser('compare-granularity')
    for name in ('e2-run', 'e3-run', 'reference-run', 'analysis-run'):
        p.add_argument('--' + name, type=Path, required=True)
    p.add_argument('--rounds', type=positive, default=5)
    p.set_defaults(func=granularity_call)
    p = commands.add_parser('report-granularity')
    p.add_argument('--comparison-run', type=Path, required=True)
    p.add_argument('--reviews', type=Path, required=True)
    p.set_defaults(func=granularity_call)
    for p in commands.choices.values():
        p.add_argument('--output-dir', type=Path)
    private = commands.add_parser('_worker')
    private.add_argument('--request', type=Path, required=True)
    private.set_defaults(func=lambda args: worker(read(args.request)))
    args = parser.parse_args(argv)
    try:
        args.func(args)
    except KeyboardInterrupt:
        raise
    except Exception as error:
        print(type(error).__name__ + ': ' + str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
