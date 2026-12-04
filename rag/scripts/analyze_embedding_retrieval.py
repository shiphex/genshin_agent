"""Re-score saved A/E2 parent rankings offline, without loading a model or index."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import sys

try:
    from . import artifact_catalog as catalog, evaluate_retrieval as evaluation
    from .prepare_eval import resolve_pointer
except ImportError:
    import artifact_catalog as catalog, evaluate_retrieval as evaluation
    from prepare_eval import resolve_pointer

PROJECT = catalog.PROJECT
KS = (5, 10, 20, 50, 100)
PRIMARY = {'lookup': '精确名称及对白', 'alias_paraphrase': '别名与语义改写',
           'fact': '具体事实', 'causal': '因果机制', 'synthesis': '多来源综合'}
TAGS = {'exact_name': '精确名称', 'dialogue': '对白', 'alias': '别名对应',
        'paraphrase': '语义改写', 'fact': '具体事实', 'causal_mechanism': '因果机制',
        'multi_source': '多来源综合'}


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def jsonl(path):
    with Path(path).open(encoding='utf-8') as stream:
        return [json.loads(line) for line in stream if line.strip()]


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write(path, value):
    with Path(path).open('x', encoding='utf-8', newline='\n') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write('\n')


def verify_run(path):
    path = Path(path).resolve()
    manifest = read(path / 'run_manifest.json')
    if (manifest.get('purpose') != 'embedding' or manifest.get('execution_status') != 'completed'
            or manifest['parameters'].get('action') != 'evaluate'
            or manifest['parameters'].get('protocol_id') != evaluation.PROTOCOL_ID
            or manifest['parameters'].get('candidate_k') != 100):
        raise ValueError('expected a completed embedding evaluate run with parent Top100')
    artifacts = manifest['metadata']['artifacts']
    if not {'results.jsonl', 'summary.json'}.issubset(artifacts):
        raise ValueError('missing fingerprinted retrieval artifacts')
    for name, expected in artifacts.items():
        target = (path / name).resolve()
        if not target.is_relative_to(path) or sha(target) != expected:
            raise ValueError('changed run artifact: ' + name)
    return manifest


def verify_input(path, manifest):
    path = Path(path).resolve()
    identity = next((x for x in manifest['inputs'] if (PROJECT / x['path']).resolve() == path), None)
    if identity is None or path.stat().st_size != identity['bytes'] or sha(path) != identity['sha256']:
        raise ValueError('input differs from saved retrieval run: ' + str(path))


def validate_classes(classes, questions):
    expected = {q['id'] for q in questions}
    indexed = {}
    for row in classes:
        qid = row['question_id']
        if qid in indexed or qid not in expected:
            raise ValueError('duplicate or unknown classification: ' + qid)
        if row['primary_type'] not in PRIMARY:
            raise ValueError('invalid primary_type: ' + qid)
        tags = row['tags']
        if (not isinstance(tags, list) or not tags or any(t not in TAGS for t in tags)
                or len(set(tags)) != len(tags)):
            raise ValueError('invalid tags: ' + qid)
        if not isinstance(row['reason'], str) or not row['reason'].strip():
            raise ValueError('classification reason is required: ' + qid)
        indexed[qid] = row
    if set(indexed) != expected:
        raise ValueError('classification question set differs from input')
    return indexed


def locations(score):
    return {(s['file'], s['pointer']) for s in score['sources'] if s['matches']}


def metrics(scores):
    scored = [s for s in scores if s['annotated_locations']]
    annotated = sum(s['annotated_locations'] for s in scored)
    matched = sum(s['matched_locations'] for s in scored)
    return dict(scored_questions=len(scored), unscored_questions=len(scores) - len(scored),
                hit_questions=sum(s['hit_at_k'] for s in scored), annotated_locations=annotated,
                matched_locations=matched,
                hit_at_k=sum(s['hit_at_k'] for s in scored) / len(scored) if scored else None,
                macro_coverage_at_k=sum(s['coverage_at_k'] for s in scored) / len(scored) if scored else None,
                micro_coverage_at_k=matched / annotated if annotated else None)


def aggregate(rows, ks):
    result = {}
    for k in ks:
        paired = [r['by_k'][str(k)] for r in rows]
        compare = Counter()
        for row in paired:
            a, e = locations(row['A']), locations(row['E2'])
            compare.update(a_only_locations=len(a - e), e2_only_locations=len(e - a),
                           shared_locations=len(a & e), improved_questions=int(len(e) > len(a)),
                           regressed_questions=int(len(e) < len(a)), tied_questions=int(len(e) == len(a)))
        result[str(k)] = {arm: metrics([r[arm] for r in paired]) for arm in ('A', 'E2')}
        result[str(k)]['comparison'] = dict(compare)
        a, e = result[str(k)]['A'], result[str(k)]['E2']
        result[str(k)]['comparison']['e2_minus_a'] = {
            key: e[key] - a[key] if e[key] is not None and a[key] is not None else None
            for key in ('hit_at_k', 'macro_coverage_at_k', 'micro_coverage_at_k')}
    return result


def analyze(document, corpus, rankings, classes, *, ks=KS, candidate_k=100):
    evaluation.validate_inputs(document, corpus)
    questions = document['questions']
    classified = validate_classes(classes, questions)
    byid = {r['id']: r for r in corpus}
    qbyid = {q['id']: q for q in questions}
    indexed = {}
    for row in rankings:
        arm, qid = row.get('arm'), row.get('question_id')
        if arm not in ('A', 'E2'):
            continue
        if qid not in qbyid or (arm, qid) in indexed:
            raise ValueError('duplicate or unknown ranking question')
        if (row.get('protocol_id') != evaluation.PROTOCOL_ID
                or row.get('execution_status') != 'completed' or row.get('question') != qbyid[qid]['question']):
            raise ValueError('ranking protocol, status or question text mismatch')
        ids = [h['id'] for h in row['ranking']]
        if len(ids) != candidate_k or len(set(ids)) != len(ids) or any(i not in byid for i in ids):
            raise ValueError('incomplete, duplicate or unknown parent ranking')
        indexed[arm, qid] = row
    if set(indexed) != {(arm, qid) for arm in ('A', 'E2') for qid in qbyid}:
        raise ValueError('ranking question sets differ')
    available = evaluation.corpus_locations(corpus)
    results = []
    for q in questions:
        row = dict(classified[q['id']], question=q['question'], by_k={})
        for k in ks:
            pair = {}
            for arm in ('A', 'E2'):
                previous = indexed[arm, q['id']]
                parents = [byid[h['id']] for h in previous['ranking'][:k]]
                score = evaluation.score_locations(q['sources'], parents, available)
                if k == 5 and score != previous.get('source_location'):
                    raise ValueError('Top5 differs from historical source_location: ' + q['id'])
                pair[arm] = score
            a, e = locations(pair['A']), locations(pair['E2'])
            pair.update(e2_minus_a_matched=len(e) - len(a),
                        e2_minus_a_coverage=(pair['E2']['coverage_at_k'] - pair['A']['coverage_at_k'])
                        if pair['A']['annotated_locations'] else None,
                        a_only=sorted(a - e), e2_only=sorted(e - a), shared=sorted(a & e))
            row['by_k'][str(k)] = pair
        source = row['by_k'][str(ks[0])]['A']
        n, missing = source['annotated_locations'], source['unmapped_locations']
        row['corpus_status'] = ('unscored' if not n else 'all_locations_mapped' if not missing else
                                'all_unmapped' if missing == n else 'partial_unmapped')
        row['first_hit_rank'] = {}
        for arm in ('A', 'E2'):
            full = evaluation.score_locations(q['sources'],
                [byid[h['id']] for h in indexed[arm, q['id']]['ranking']], available)
            row['first_hit_rank'][arm] = min((m['rank'] for s in full['sources'] for m in s['matches']), default=None)
        results.append(row)
    first = [r['by_k'][str(ks[0])]['A'] for r in results]
    annotated = sum(s['annotated_locations'] for s in first)
    reachable = sum(s['annotated_locations'] - s['unmapped_locations'] for s in first)
    summary = dict(schema_version=1, protocol_id=evaluation.PROTOCOL_ID, k_values=list(ks),
        question_count=len(questions), overall=aggregate(results, ks),
        by_primary={}, by_tag={}, by_corpus_status={},
        availability=dict(annotated_locations=annotated, reachable_locations=reachable,
                          micro_coverage_ceiling=reachable / annotated if annotated else None),
        model_calls=0, query_encoding_calls=0, index_builds=0, retrieval_calls=0,
        semantic_coverage='not_evaluated', answer_correctness='not_evaluated')
    for target, labels, predicate in (
        ('by_primary', PRIMARY, lambda r, label: r['primary_type'] == label),
        ('by_tag', TAGS, lambda r, label: label in r['tags']),
        ('by_corpus_status', sorted({r['corpus_status'] for r in results}), lambda r, label: r['corpus_status'] == label)):
        for label in labels:
            selected = [r for r in results if predicate(r, label)]
            summary[target][label] = dict(question_count=len(selected), question_ids=[r['question_id'] for r in selected],
                                         metrics=aggregate(selected, ks))
    return summary, results


def select_cases(rows, ks=(5, 20, 100)):
    selected = []
    for primary in PRIMARY:
        group = [r for r in rows if r['primary_type'] == primary]
        for kind in ('gain', 'regression', 'tie_different_sources'):
            for k in ks:
                eligible = []
                for row in group:
                    pair = row['by_k'][str(k)]
                    delta = pair['e2_minus_a_matched']
                    if ((kind == 'gain' and delta > 0) or (kind == 'regression' and delta < 0)
                            or (kind == 'tie_different_sources' and delta == 0 and pair['a_only'] and pair['e2_only'])):
                        # Compare normalized per-question Coverage, not the number of annotated fields.
                        weight = abs(delta) / pair['A']['annotated_locations']
                        eligible.append((-weight, row['question_id']))
                if eligible:
                    qid = min(eligible)[1]
                    selected.append(dict(primary_type=primary, kind=kind, k=k, question_id=qid))
                    break
    return selected


def validate_reviews(reviews, selected, document, corpus, rankings, raw_root):
    expected = {(x['question_id'], x['k']) for x in selected}
    if reviews.get('reviewer') != 'AI' or not reviews.get('independence_limitation'):
        raise ValueError('reviews must identify AI authorship and independence limits')
    actual = [(x['question_id'], x['k']) for x in reviews['cases']]
    if len(actual) != len(set(actual)) or set(actual) != expected:
        raise ValueError('reviews must cover exactly the selected cases')
    snapshot = str(document['source_snapshot']).replace('\\', '/').rstrip('/').rsplit('/', 1)[-1]
    raw_root = Path(raw_root).resolve()
    if snapshot != raw_root.name:
        raise ValueError('review raw snapshot mismatch')
    byid = {r['id']: r for r in corpus}
    ranking = {(r['arm'], r['question_id']): [h['id'] for h in r['ranking']]
               for r in rankings if r['arm'] in ('A', 'E2')}
    files = {}
    for case in reviews['cases']:
        if not case.get('judgment') or not case.get('reason') or not case.get('evidence'):
            raise ValueError('case judgment, reason and evidence required')
        for item in case['evidence']:
            parent = byid[item['parent_id']]
            if (item['file'], item['pointer']) not in {
                    (f, p) for f, p, _ in evaluation.schema.iter_locations(parent)}:
                raise ValueError('case locator does not belong to parent')
            path = (raw_root / item['file']).resolve()
            if not path.is_relative_to(raw_root / 'parsed'):
                raise ValueError('case source escapes parsed')
            if path not in files:
                files[path] = sha(path)
            if files[path] != evaluation.schema.source_info(parent)['file_sha256']:
                raise ValueError('case source bytes differ from indexed snapshot')
            text = resolve_pointer(read(path), item['pointer'])
            start, end = item['span']['start'], item['span']['end']
            if (type(start) is not int or type(end) is not int or not 0 <= start < end <= len(text)
                    or text[start:end] != item['quote'] or item['quote'] not in parent['text']):
                raise ValueError('case raw/parent quote mismatch')
            item['source_sha256'] = files[path]
            item['ranks'] = {arm: (ids.index(parent['id']) + 1 if parent['id'] in ids else None)
                             for arm in ('A', 'E2') for ids in [ranking[arm, case['question_id']]]}
    return files


def validate_availability_reviews(notes, rows, raw_root):
    """Keep mapping absence distinct from semantic absence; seal the cited frozen evidence."""
    expected = {(r['question_id'], s['file'], s['pointer']) for r in rows
                for s in r['by_k']['5']['A']['sources'] if not s['in_corpus']}
    actual = [(n['question_id'], n['file'], n['pointer']) for n in notes]
    if len(set(actual)) != len(actual) or set(actual) != expected:
        raise ValueError('availability reviews must cover exactly all unmapped annotations')
    raw_root = Path(raw_root).resolve()
    files = {}
    for note in notes:
        if not note.get('reason') or not note.get('evidence'):
            raise ValueError('availability review reason and evidence required')
        for evidence in note['evidence']:
            path = (raw_root / evidence['file']).resolve()
            if not any(path.is_relative_to(raw_root / prefix) for prefix in ('parsed', 'pages')):
                raise ValueError('availability evidence escapes raw snapshot')
            text = resolve_pointer(read(path), evidence['pointer'])
            start, end = evidence['span']['start'], evidence['span']['end']
            if (type(start) is not int or type(end) is not int or not 0 <= start < end <= len(text)
                    or text[start:end] != evidence['quote']):
                raise ValueError('availability quote mismatch')
            files[path] = sha(path)
            evidence['source_sha256'] = files[path]
    return files


def pct(value):
    return '—' if value is None else f'{value:.2%}'


def metric_table(metrics_by_k, ks=KS):
    lines = ['| K | A Hit | E2 Hit | A 宏／微 Coverage | E2 宏／微 Coverage | E2 改善／退化／持平 |',
             '| --- | ---: | ---: | ---: | ---: | ---: |']
    for k in ks:
        value = metrics_by_k[str(k)]
        a, e, c = value['A'], value['E2'], value['comparison']
        lines.append(f"| {k} | {a['hit_questions']}/{a['scored_questions']} | {e['hit_questions']}/{e['scored_questions']} | "
                     f"{pct(a['macro_coverage_at_k'])}／{pct(a['micro_coverage_at_k'])} ({a['matched_locations']}/{a['annotated_locations']}) | "
                     f"{pct(e['macro_coverage_at_k'])}／{pct(e['micro_coverage_at_k'])} ({e['matched_locations']}/{e['annotated_locations']}) | "
                     f"{c.get('improved_questions', 0)}／{c.get('regressed_questions', 0)}／{c.get('tied_questions', 0)} |")
    return lines


def report(summary, rows, classes, selected, reviews):
    lines = ['# A／E2 多 K 与任务分类分析', '',
             '复用已保存父块 Top100；没有调用模型、编码查询、执行检索或重建索引。', '',
             'Hit／Coverage 仅衡量标注来源位置；宏平均按题等权，微平均按位置加权。缺失位置保留分母，'
             '无标注题不计分。原文抽查是 AI 判断，不是全量语义覆盖、模型答对率或用户验收。', '',
             '## 总体', '', *metric_table(summary['overall']), '',
             f"标注位置 {summary['availability']['annotated_locations']}；可映射位置 "
             f"{summary['availability']['reachable_locations']}；可映射位置微覆盖上限 "
             f"{pct(summary['availability']['micro_coverage_ceiling'])}。", '',
             '## 分类定义', '', classes['methodology'], '',
             '分类依据题目、参考答案与 criteria，先定分类再比较分组结果。标签组互相重叠，不能相加。', '']
    for title, key, labels in [('主类型', 'by_primary', PRIMARY), ('标签', 'by_tag', TAGS)]:
        lines += [f'## 按{title}分组', '']
        for label, name in labels.items():
            group = summary[key][label]
            lines += [f"### {name} · {group['question_count']} 题", '', *metric_table(group['metrics']), '']
    lines += ['## 来源可达性', '', '“全部位置可映射”不代表全部论据充分；“位置未映射”不代表语料中不存在等价证据。', '']
    for status, group in summary['by_corpus_status'].items():
        lines += [f"### {status} · {group['question_count']} 题", '', *metric_table(group['metrics']), '']
    for row in rows:
        if row['corpus_status'] not in ('all_locations_mapped', 'unscored'):
            source = row['by_k']['5']['A']
            lines += [f"- {row['question_id']} · {row['corpus_status']}：{row.get('source_note', '仅确认标注位置不可达，语义缺失待核实。')}"]
            lines += [f"  - `{s['file']}#{s['pointer']}`" for s in source['sources'] if not s['in_corpus']]
    lines += ['', '## 代表案例', '', '每类按 Top5 覆盖差选择最大改善、最大退化与同覆盖异来源；不足时依次查看 Top20、Top100。', '']
    if reviews:
        lines += [reviews['independence_limitation'], '']
        if reviews.get('interpretation'):
            lines += ['### 观察与限制', '', *[f'- {s}' for s in reviews['interpretation']], '']
    cases = {(x['question_id'], x['k']): x for x in (reviews or {}).get('cases', [])}
    for primary, name in PRIMARY.items():
        missing = {'gain', 'regression', 'tie_different_sources'} - {c['kind'] for c in selected if c['primary_type'] == primary}
        if missing:
            lines += [f"{name}没有符合规则的案例槽位：{', '.join(sorted(missing))}。", '']
    for selection in selected:
        qid, k = selection['question_id'], selection['k']
        case = cases.get((qid, k))
        lines += [f"### {qid} · {PRIMARY[selection['primary_type']]} · {selection['kind']} · K={k}", '']
        if case is None:
            lines += ['尚未原文核对。', '']
            continue
        lines += [f"**{case['judgment']}**：{case['reason']}", '']
        for evidence in case['evidence']:
            lines += [f"- `{evidence['parent_id']}`；A/E2排名 {evidence['ranks']['A']}/{evidence['ranks']['E2']}；"
                      f"`{evidence['file']}#{evidence['pointer']}`，字符[{evidence['span']['start']},{evidence['span']['end']})："
                      f"{evidence['quote']}"]
        lines += ['']
    lines += ['## 逐题分类', '', '| 题号 | 主类型 | 标签 | 分类依据 |', '| --- | --- | --- | --- |']
    for row in rows:
        lines += [f"| {row['question_id']} | {PRIMARY[row['primary_type']]} | "
                  f"{'、'.join(TAGS[t] for t in row['tags'])} | {row['reason'].replace('|', '／')} |"]
    return '\n'.join(lines) + '\n'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--retrieval-run', type=Path, required=True)
    parser.add_argument('--classifications', type=Path, required=True)
    parser.add_argument('--reviews', type=Path, help='AI representative-case judgments; optional')
    parser.add_argument('--raw-root', type=Path, help='frozen raw snapshot for validating review quotations')
    parser.add_argument('--output-dir', type=Path, help='new embedding output directory')
    args = parser.parse_args(argv)
    output = None
    try:
        source = args.retrieval_run.resolve()
        initial_hashes = {source / 'run_manifest.json': sha(source / 'run_manifest.json')}
        historical = verify_run(source)
        initial_hashes.update({source / name: historical['metadata']['artifacts'][name]
                               for name in ('results.jsonl', 'summary.json')})
        corpus_path = Path(historical['parameters']['corpus'])
        questions_path = Path(historical['parameters']['questions'])
        for path in (corpus_path, questions_path):
            verify_input(path, historical)
            initial_hashes[path.resolve()] = next(x['sha256'] for x in historical['inputs']
                                                  if (PROJECT / x['path']).resolve() == path.resolve())
        initial_hashes[args.classifications.resolve()] = sha(args.classifications)
        classes = read(args.classifications)
        if (classes.get('schema_version') != 1 or not classes.get('methodology')
                or classes.get('questions_sha256') != initial_hashes[questions_path.resolve()]
                or classes.get('retrieval_manifest_sha256') != initial_hashes[source / 'run_manifest.json']):
            raise ValueError('classification identity or methodology mismatch')
        if args.reviews:
            initial_hashes[args.reviews.resolve()] = sha(args.reviews)
        reviews = read(args.reviews) if args.reviews else None
        corpus, document, rankings = jsonl(corpus_path), read(questions_path), jsonl(source / 'results.jsonl')
        summary, rows = analyze(document, corpus, rankings, classes['questions'])
        selected = select_cases(rows)
        raw_files = {}
        if reviews is not None:
            if reviews.get('classifications_sha256') != initial_hashes[args.classifications.resolve()]:
                raise ValueError('review classification identity mismatch')
            raw_root = args.raw_root or PROJECT / catalog.load_catalog()['raw_input']['path']
            raw_files = validate_reviews(reviews, selected, document, corpus, rankings, raw_root)
            raw_files.update(validate_availability_reviews(reviews.get('availability_reviews', []), rows, raw_root))
        summary['selected_cases'] = selected
        summary['sample_review'] = 'AI_reviewed' if reviews is not None else 'not_reviewed'
        inputs = [source / 'run_manifest.json', source / 'results.jsonl', source / 'summary.json',
                  corpus_path, questions_path, args.classifications, *raw_files,
                  Path(__file__), Path(evaluation.__file__), Path(evaluation.schema.__file__),
                  Path(evaluation.evaluate_rag_mvp.__file__),
                  Path(catalog.__file__), Path(sys.modules[resolve_pointer.__module__].__file__)]
        if args.reviews:
            inputs.append(args.reviews)
        inputs = list(dict.fromkeys(Path(p).resolve() for p in inputs))
        before = {p: initial_hashes[p] if p in initial_hashes else raw_files[p] if p in raw_files else sha(p)
                  for p in inputs}
        if any(sha(p) != expected for p, expected in before.items()):
            raise ValueError('input changed while loading or analyzing')
        output = catalog.reserve_output(PROJECT, 'embedding', args.output_dir)
        catalog.seal_inputs(PROJECT, output, inputs, dict(action='analyze', python=sys.version.split()[0],
            protocol_id=evaluation.PROTOCOL_ID,
            k_values=list(KS), candidate_k=100, retrieval_run=str(source), top5_reproduced=True,
            model_calls=0, index_builds=0, retrieval_calls=0))
        if any(sha(p) != expected for p, expected in before.items()):
            raise ValueError('input changed while sealing')
        # Reviews bind the input bytes, including Windows CRLF and JSON formatting.
        with (output / 'classifications.json').open('xb') as stream:
            stream.write(args.classifications.read_bytes())
        write(output / 'summary.json', summary)
        if reviews is not None:
            write(output / 'case-reviews.json', reviews)
        with (output / 'results.jsonl').open('x', encoding='utf-8', newline='\n') as stream:
            for row in rows:
                stream.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + '\n')
        with (output / 'report.md').open('x', encoding='utf-8', newline='\n') as stream:
            stream.write(report(summary, rows, classes, selected, reviews))
        if any(sha(p) != expected for p, expected in before.items()):
            raise ValueError('input changed during analysis')
        artifacts = {p.relative_to(output).as_posix(): sha(p) for p in output.rglob('*')
                     if p.is_file() and p.name != 'run_manifest.json'}
        catalog.finish_output(PROJECT, output, 'completed', dict(artifacts=artifacts))
        print(output)
        return 0
    except (ValueError, KeyError, OSError, TypeError, IndexError, KeyboardInterrupt) as error:
        if output is not None:
            catalog.finish_output(PROJECT, output, 'interrupted' if isinstance(error, KeyboardInterrupt) else 'failed',
                                  dict(error_type=type(error).__name__, error=str(error)))
        print(f'Analysis failed: {error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
