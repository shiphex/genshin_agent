"""Versioned BM25 probe: lexicon, model-terms, review, evaluate, answers, report, update-check."""
import argparse
from collections import Counter, defaultdict
from contextlib import contextmanager
import gc
import hashlib
import json
from pathlib import Path
import platform
import random
import statistics
import sys
import time

try:
    from . import artifact_catalog as catalog, evaluate_retrieval as evaluation, evaluate_rag_mvp as mvp
    from . import corpus_schema as schema, bm25_lexicon as lex
    from .bm25 import BM25Index, Tokenizer, canonical, digest
except ImportError:
    import artifact_catalog as catalog, evaluate_retrieval as evaluation, evaluate_rag_mvp as mvp
    import corpus_schema as schema, bm25_lexicon as lex
    from bm25 import BM25Index, Tokenizer, canonical, digest

PROJECT = Path(__file__).resolve().parents[2]
DEFAULT_CORPUS = PROJECT / 'rag/data/outputs/corpus/r002/corpus.jsonl'
DEFAULT_QUESTIONS = PROJECT / 'rag/data/outputs/prepared/r004/questions.json'
SOURCE_NAMES = ['bm25.py', 'bm25_lexicon.py', 'bm25_probe.py', 'bm25_model.py', 'artifact_catalog.py',
                'evaluate_retrieval.py', 'evaluate_rag_mvp.py', 'corpus_schema.py', 'local_model_config.py', 'serve_local_model.py',
                'thinking_probe.py', 'gpu_telemetry.py', 'thinking_recovery.py']


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def write(path, data):
    with Path(path).open('x', encoding='utf-8', newline='\n') as stream:
        stream.write(canonical(data)+'\n')


def file_sha(path):
    hasher = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024*1024), b''):
            hasher.update(block)
    return hasher.hexdigest()


def load_run(path):
    path = Path(path).resolve()
    manifest = read(path/'run_manifest.json')
    if manifest['purpose'] != 'bm25' or manifest['execution_status'] != 'completed':
        raise ValueError('a completed BM25 run is required')
    artifacts = manifest['metadata']['artifacts']
    for name, sha in artifacts.items():
        target = (path/name).resolve()
        if not target.is_relative_to(path) or file_sha(target) != sha:
            raise ValueError('changed run artifact: '+name)
    return path, manifest


@contextmanager
def new_run(action, inputs, parameters, output=None, expected_inputs=None):
    files = [PROJECT/'rag/scripts'/name for name in SOURCE_NAMES if (PROJECT/'rag/scripts'/name).exists()]
    paths = list(dict.fromkeys(Path(p).resolve() for p in inputs))
    before = {str(p): file_sha(p) for p in paths}
    run = catalog.reserve_output(PROJECT, 'bm25', output)
    print(str(run), flush=True)
    try:
        catalog.seal_inputs(PROJECT, run, [*paths, *files, PROJECT/'pyproject.toml', PROJECT/'uv.lock'],
                            {'action': action, 'python': platform.python_version(), 'platform': platform.platform(),
                             **parameters})
        if expected_inputs and any(before[str(Path(p).resolve())] != sha for p, sha in expected_inputs.items()):
            raise ValueError('loaded input differs from the sealed file')
        if any(file_sha(p) != before[str(p)] for p in paths):
            raise ValueError('input changed while sealing')
        yield run
        if any(file_sha(p) != before[str(p)] for p in paths):
            raise ValueError('input changed during execution')
    except BaseException as error:
        status = 'interrupted' if isinstance(error, KeyboardInterrupt) else 'failed'
        catalog.finish_output(PROJECT, run, status, {'error_type': type(error).__name__})
        raise
    else:
        artifacts = {p.relative_to(run).as_posix(): file_sha(p) for p in run.rglob('*')
                     if p.is_file() and p.name != 'run_manifest.json'}
        catalog.finish_output(PROJECT, run, 'completed', {'artifacts': artifacts})


def load_corpus(path):
    rows = mvp.load_jsonl(path)
    if not rows:
        raise ValueError('empty corpus')
    for row in rows:
        schema.validate_record(row)
    schema.assert_snapshot_match(rows, None)
    return rows


def select_panel(document):
    rng = random.Random(42)
    panel = []
    for kind in sorted({q['type'] for q in document['questions']}):
        candidates = sorted((q for q in document['questions'] if q['type'] == kind), key=lambda q: q['id'])
        panel.extend(rng.sample(candidates, min(3, len(candidates))))
    return [q['id'] for q in panel]


def build(args):
    loaded_sha = file_sha(args.corpus)
    corpus = load_corpus(args.corpus)
    inputs = [args.corpus]
    previous = None
    if args.previous_run:
        prior, _ = load_run(args.previous_run)
        previous = read(prior/'lexicon.json')
        inputs += [prior/'run_manifest.json', prior/'lexicon.json']
    with new_run('lexicon', inputs, {'corpus': str(args.corpus.resolve())}, args.output_dir,
                 expected_inputs={args.corpus: loaded_sha}) as run:
        started = time.perf_counter()
        result = lex.build_lexicon(corpus, previous=previous)
        result['corpus_file_sha256'] = file_sha(args.corpus)
        result['source_snapshot'] = schema.source_info(corpus[0]).get('snapshot')
        write(run/'lexicon.json', result)
        write(run/'review-package.json', lex.make_review_package(result))
        write(run/'summary.json', {'action': 'lexicon', 'seconds': time.perf_counter()-started,
              'terms': len(result['terms']), 'structured_terms': len(result['structured_terms']),
              'candidates': len(result['candidates']), 'aliases': len(result['aliases']),
              'windows': len(result['windows']), 'delta': result['delta']})
    return run


def review(args):
    prior, _ = load_run(args.lexicon_run)
    original, package, decisions = read(prior/'lexicon.json'), read(prior/'review-package.json'), read(args.review)
    result = lex.import_review(original, package, decisions)
    with new_run('review', [prior/'lexicon.json', prior/'review-package.json', args.review], {}, args.output_dir) as run:
        write(run/'lexicon.json', result)
        write(run/'review.json', decisions)
        write(run/'review-package.json', lex.make_review_package(result, limit=0))
        write(run/'summary.json', {'approved_terms': len(result['terms']), 'aliases': dict(Counter(
            a['status'] for a in result['aliases'])), 'ambiguous': sum(a['ambiguous'] for a in result['aliases'])})


def arm_specs(lexicon):
    specs = [('A', 'jieba', []), ('B', 'jieba', lexicon['structured_terms']),
             ('C2', 'c2', []), ('C3', 'c3', [])]
    if lexicon['terms'] != lexicon['structured_terms']:
        specs.append(('B_body', 'jieba', lexicon['terms']))
    return specs


def validate_lexicon_corpus(lexicon, path):
    if lexicon.get('corpus_file_sha256') != file_sha(path):
        raise ValueError('lexicon belongs to another corpus version; regenerate it first')


def evaluate(args):
    if args.timing_rounds < 1:
        raise ValueError('timing-rounds must be positive')
    prior, _ = load_run(args.lexicon_run)
    lexicon = read(prior/'lexicon.json')
    validate_lexicon_corpus(lexicon, args.corpus)
    loaded_inputs = {p: file_sha(p) for p in (args.questions, args.corpus)}
    document, corpus = read(args.questions), load_corpus(args.corpus)
    evaluation.validate_inputs(document, corpus)
    panel = select_panel(document)
    parameters = {'corpus': str(args.corpus.resolve()), 'questions': str(args.questions.resolve()),
                  'corpus_sha256': file_sha(args.corpus), 'questions_sha256': file_sha(args.questions),
                  'protocol_id': evaluation.PROTOCOL_ID, 'top_k': 5, 'k1': 1.2, 'b': .75,
                  'timing_rounds': args.timing_rounds, 'lexicon_sha256': digest(lexicon)}
    inputs = [args.corpus, args.questions, prior/'lexicon.json']
    previous = None
    if getattr(args, 'previous_run', None):
        previous, _ = load_run(args.previous_run)
        inputs += [previous/'run_manifest.json']
    with new_run('evaluate', inputs, parameters, args.output_dir, expected_inputs=loaded_inputs) as run:
        # Freeze the semantic panel before any retrieval ranking is observed.
        write(run/'panel.json', {'seed': 42, 'ids': panel, 'questions_sha256': file_sha(args.questions)})
        available = evaluation.corpus_locations(corpus)
        aggregate, timing, baseline, diagnostics = {}, [], None, []
        proper = sorted((c for c in lexicon['candidates'] if c['structured']), key=lambda c: c['id'])
        selected_names = ([c for c in proper if len(c['surface']) <= 2][:10]
                          +[c for c in proper if len(c['surface']) > 2][:10])
        diagnostic_aliases = sorted((a for a in lexicon['aliases'] if a['status'] == 'approved'
                                    and not a.get('scope') and not a['ambiguous']), key=lambda a: a['id'])[:20]
        diagnostic_queries = [{'kind': 'name_tokenization', 'query': c['surface'], 'target': c['surface']}
                              for c in selected_names]
        diagnostic_queries += [{'kind': 'alias_literal_support', 'query': a['left'], 'target': a['right']}
                               for a in diagnostic_aliases]
        with (run/'results.jsonl').open('x', encoding='utf-8', newline='\n') as output:
            for name, mode, terms in [('L', None, []), *arm_specs(lexicon)]:
                print('index '+name, file=sys.stderr, flush=True)
                started = time.perf_counter()
                tokenizer = Tokenizer(mode, terms) if mode else None
                tokenize_seconds = time.perf_counter()-started
                if mode == 'jieba' and terms:
                    base = Tokenizer('jieba')
                    if any(base(s) != tokenizer(s) for s in lex.CONTROLS):
                        raise ValueError('enabled dictionary changes ordinary control segmentation')
                reused = False
                loaded_seconds = None
                if tokenizer and previous and (previous/(name+'-index.json')).exists():
                    start = time.perf_counter()
                    try:
                        index = BM25Index.load(previous/(name+'-index.json'), corpus, tokenizer)
                        reused = True
                        loaded_seconds = time.perf_counter()-start
                    except ValueError:
                        index = BM25Index(corpus, tokenizer)
                else:
                    index = BM25Index(corpus, tokenizer) if tokenizer else mvp.LexicalIndex(corpus)
                if tokenizer:
                    index.save(run/(name+'-index.json'))
                    write(run/(name+'-vocabulary.json'), index.vocabulary())
                    write(run/(name+'-tokenizer.json'), tokenizer.settings)
                settings = [(name, [])] if name == 'L' else [(name, []), (name+'_alias', lexicon['aliases'])]
                for arm, aliases in settings:
                    for diagnostic in diagnostic_queries:
                        hits = index.search(diagnostic['query'], 5, aliases=aliases) if tokenizer else index.search(diagnostic['query'], 5)
                        diagnostics.append({**diagnostic, 'arm': arm,
                            'tokens': tokenizer(diagnostic['query']) if tokenizer else sorted(mvp.tokenize(diagnostic['query'])),
                            'ids': [h['id'] for h in hits], 'literal_target_in_top5': any(
                                diagnostic['target'] in h['title']+'\n'+h['text'] for h in hits),
                            'semantic_correctness': 'not_evaluated'})
                    results = []
                    for q in document['questions']:
                        start = time.perf_counter()
                        hits = index.search(q['question'], 5, aliases=aliases) if tokenizer else index.search(q['question'], 5)
                        elapsed = time.perf_counter()-start
                        row = {'schema_version': 1, 'protocol_id': evaluation.PROTOCOL_ID, 'arm': arm,
                               'question_id': q['id'], 'question': q['question'], 'type': q['type'],
                               'difficulty': q['difficulty'], 'execution_status': 'completed',
                               'retrieval_seconds': elapsed, 'retrieved': hits,
                               'source_location': evaluation.score_locations(q['sources'], hits, available),
                               'query': index.explain(q['question'], aliases) if tokenizer else {'tokens': sorted(mvp.tokenize(q['question']))}}
                        output.write(canonical(row)+'\n')
                        output.flush()
                        results.append(row)
                    summary = evaluation.summarize(results, len(document['questions']), 'completed', 0 if reused else index.build_seconds)
                    summary.update(top_k=5, tokenizer_load_seconds=tokenize_seconds,
                                   index_reused=reused, index_load_seconds=loaded_seconds,
                                   index_bytes=(run/(name+'-index.json')).stat().st_size if tokenizer else None,
                                   by_type=evaluation.group_metrics(results, 'type'),
                                   by_difficulty=evaluation.group_metrics(results, 'difficulty'))
                    if arm == 'L':
                        baseline = {r['question_id']: r['source_location'] for r in results}
                    changes = [{'question_id': r['question_id'], 'matched_delta': r['source_location']['matched_locations']-
                                baseline[r['question_id']]['matched_locations'], 'coverage_delta':
                                (r['source_location']['coverage_at_k'] or 0)-(baseline[r['question_id']]['coverage_at_k'] or 0)} for r in results]
                    summary['changes_vs_L'] = changes
                    summary['wins_vs_L'] = sum(c['matched_delta'] > 0 for c in changes)
                    summary['losses_vs_L'] = sum(c['matched_delta'] < 0 for c in changes)
                    aggregate[arm] = summary
                del index, tokenizer
                gc.collect()
        # All algorithms alternate order by round. Load one index at a time;
        # tokenizer/JSON loading is recorded separately from reused-query timing.
        specs = [('L', None, []), *arm_specs(lexicon)]
        for round_number in range(args.timing_rounds):
            ordered = specs if round_number % 2 == 0 else list(reversed(specs))
            for name, mode, terms in ordered:
                start = time.perf_counter()
                tokenizer = Tokenizer(mode, terms) if mode else None
                token_seconds = time.perf_counter()-start
                start = time.perf_counter()
                index = BM25Index.load(run/(name+'-index.json'), corpus, tokenizer) if tokenizer else mvp.LexicalIndex(corpus)
                load_seconds = time.perf_counter()-start
                conditions = [(name, []), (name+'_alias', lexicon['aliases'])] if tokenizer else [(name, [])]
                if round_number % 2:
                    conditions.reverse()
                # One untimed query per condition before the complete workload.
                for arm, aliases in conditions:
                    if tokenizer:
                        index.search(document['questions'][0]['question'], 5, aliases=aliases)
                    else:
                        index.search(document['questions'][0]['question'], 5)
                    samples = []
                    for q in document['questions']:
                        start = time.perf_counter()
                        if tokenizer:
                            index.search(q['question'], 5, aliases=aliases)
                        else:
                            index.search(q['question'], 5)
                        samples.append(time.perf_counter()-start)
                    timing.append({'arm': arm, 'round': round_number+1, 'samples': samples,
                                   'total_seconds': sum(samples), 'median_seconds': statistics.median(samples),
                                   'tokenizer_load_seconds': token_seconds, 'index_load_seconds': load_seconds,
                                   'order_in_round': len([t for t in timing if t['round'] == round_number+1])+1})
                del index, tokenizer
                gc.collect()
        write(run/'timing.json', timing)
        write(run/'diagnostics.json', {'selection': 'fixed source-derived names and approved aliases; diagnostic only',
                                      'results': diagnostics})
        write(run/'summary.json', {'parameters': parameters, 'arms': aggregate,
                                  'semantic_coverage': 'not_evaluated', 'answer_correctness': 'not_evaluated'})
        render_report(run, aggregate)
    return run


def update(args):
    """One explicit command refreshes extraction and invalidates stale indexes."""
    from argparse import Namespace
    if not args.lexicon_run:
        raise ValueError('update requires --lexicon-run; --previous-run optionally reuses indexes')
    lex_args = Namespace(**vars(args))
    lex_args.previous_run = args.lexicon_run
    lex_args.output_dir = None
    new_lexicon = build(lex_args)
    eval_args = Namespace(**vars(args))
    eval_args.lexicon_run = new_lexicon
    return evaluate(eval_args)


def render_report(run, arms):
    lines = ['# BM25 检索探针对照', '', '来源位置代理指标；不代表语义覆盖或回答正确率。', '',
             '| 组别 | Hit@5 | 宏 Coverage@5 | 微 Coverage@5 | 增／退题数 | 建索引秒 |',
             '| --- | ---: | ---: | ---: | ---: | ---: |']
    for name, s in arms.items():
        lines.append(f"| {name} | {evaluation.percentage(s['source_location_hit_at_k'])} | "
                     f"{evaluation.percentage(s['source_location_macro_coverage_at_k'])} | "
                     f"{evaluation.percentage(s['source_location_micro_coverage_at_k'])} | "
                     f"{s['wins_vs_L']}/{s['losses_vs_L']} | {s['index_build_seconds']:.3f} |")
    lines += ['', '各组固定相同题库、语料与Top5；未进入语料及迁移未决位置保留分母。', '',
              'results.jsonl保存完整命中、切词及扩展，summary.json保存分组与逐题增退，timing.json保存全部复用查询计时。',
              '建索引计时不含tokenizer加载；索引含语料指纹计算。持久化加载、读盘、写盘与模型耗时另计。',
              '查询计时按轮交替方案及别名开关顺序，各条件预热一次，记录全部样本；无自动性能门槛。']
    (run/'report.md').write_text('\n'.join(lines)+'\n', encoding='utf-8')


def update_check(args):
    loaded_sha = file_sha(args.corpus)
    corpus = load_corpus(args.corpus)
    files = sorted({r['source']['file'] for r in corpus})
    held = {f for f in files if int(digest(f)[:8], 16) % 5 == 0}
    old = [r for r in corpus if r['source']['file'] not in held]
    with new_run('update-check', [args.corpus], {'heldout_source_files': len(held)}, args.output_dir,
                 expected_inputs={args.corpus: loaded_sha}) as run:
        # No model calls here: compare deterministic extraction, including body
        # statistics. Model decisions are separately invalidated by evidence IDs.
        initial = lex.build_lexicon(old, segmentation=False)
        updated = lex.build_lexicon(corpus, previous=initial, segmentation=False)
        fresh = lex.build_lexicon(corpus, segmentation=False)
        keys = ['terms', 'structured_terms', 'candidates', 'aliases', 'windows', 'effective_digest']
        checks = {key: updated[key] == fresh[key] for key in keys}
        reduced = lex.build_lexicon(old, previous=updated, segmentation=False)
        checks['deletion_roundtrip'] = all(reduced[k] == initial[k] for k in keys)
        write(run/'summary.json', {'checks': checks, 'delta': updated['delta'],
                                  'sources': len(files), 'heldout_sources': len(held)})
        if not all(checks.values()):
            raise ValueError('incremental extraction differs from fresh build')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['lexicon', 'review', 'model-terms', 'evaluate', 'answers', 'report', 'update', 'update-check', 'compare-thinking', 'closeout'])
    parser.add_argument('--corpus', type=Path, default=DEFAULT_CORPUS)
    parser.add_argument('--questions', type=Path, default=DEFAULT_QUESTIONS)
    for name in ['previous-run', 'lexicon-run', 'review', 'retrieval-run', 'answer-run', 'resume-run', 'config', 'output-dir']:
        parser.add_argument('--'+name, type=Path)
    parser.add_argument('--timing-rounds', type=int, default=5)
    parser.add_argument('--window-limit', type=int, default=200)
    parser.add_argument('--start-service', action='store_true')
    parser.add_argument('--repeats', type=int, default=3)
    parser.add_argument('--gpu-sample-ms', type=int, default=200)
    parser.add_argument('--preflight-only', action='store_true')
    parser.add_argument('--modes', nargs='+', choices=['off', 'on'], default=['off', 'on'])
    parser.add_argument('--final-token-limit', type=int, default=1536)
    parser.add_argument('--request-timeout', type=int)
    parser.add_argument('--question-ids', nargs='+')
    parser.add_argument('--oracle-question-ids', nargs='+')
    parser.add_argument('--oracle-review', type=Path)
    args = parser.parse_args(argv)
    try:
        if args.action == 'compare-thinking':
            try:
                from .thinking_probe import compare
            except ImportError:
                from thinking_probe import compare
            compare(args)
        elif args.action == 'lexicon':
            build(args)
        elif args.action == 'review':
            if not args.lexicon_run or not args.review:
                raise ValueError('review requires --lexicon-run and --review')
            review(args)
        elif args.action == 'evaluate':
            if not args.lexicon_run:
                raise ValueError('evaluate requires --lexicon-run')
            evaluate(args)
        elif args.action == 'update-check':
            update_check(args)
        elif args.action == 'update':
            update(args)
        elif args.action == 'report':
            prior, _ = load_run(args.retrieval_run)
            with new_run('report', [prior/'summary.json'], {}, args.output_dir) as run:
                render_report(run, read(prior/'summary.json')['arms'])
        else:
            try:
                from . import bm25_model
            except ImportError:
                import bm25_model
            if not args.config:
                raise ValueError('model stages require --config')
            stages = {'model-terms': bm25_model.model_terms, 'answers': bm25_model.answers,
                      'closeout': bm25_model.closeout}
            stages[args.action](args)
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        print(f'BM25 probe failed ({type(error).__name__}): {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
