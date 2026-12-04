"""Seal explicit AI answer judgements; reuse only identical answer/evidence fingerprints."""
import argparse
from collections import Counter
import os
from pathlib import Path
import re
import statistics

try:
    from . import bm25_probe as probe, evaluate_rag_mvp as mvp, corpus_schema as schema
    from .full_corpus import clean_markup
    from . import answer_failure_analysis as failure
except ImportError:
    import bm25_probe as probe, evaluate_rag_mvp as mvp, corpus_schema as schema
    from full_corpus import clean_markup
    import answer_failure_analysis as failure


def fingerprint(row):
    return probe.digest({'question': row['question'], 'criteria': row['criteria'],
                         'reference_answer': row['reference_answer'],
                         'evidence': [schema.to_model_evidence(hit) for hit in row['retrieved']],
                         'text': row['answer']['text'], 'status': row['answer']['status']})


def citation_check(row):
    text = row['answer']['text']
    known = {hit['id'] for hit in row['retrieved']}
    candidates = re.findall(r'\bs2[0-9a-f]{6,40}\b|\b[0-9a-f]{12,40}\b', text)
    # Also catch citations that lost their leading "s"/"s2"; a check limited
    # to valid-looking prefixes would silently ignore these malformed IDs.
    raw = {value for value in candidates if value.startswith('s2') or re.search(r'[a-f]', value)}
    audit = mvp.citation_audit(text, row['retrieved'])
    return {**audit, 'raw_ids': sorted(raw), 'raw_unknown_ids': sorted(raw-known),
            'malformed_id_mentions': sorted(value for value in raw if not value.startswith('s2')),
            'raw_ids_legal': bool(raw) and raw <= known,
            'canonical_complete': bool(audit['has_citations']) and raw <= known
                and not bool(re.search(r'\[片段ID|\[[^\]\n]*s2[0-9a-f]*$', text))}


def verify_sources(rows, raw_root):
    raw_root = Path(raw_root).resolve()
    documents, chunks = {}, {}
    units = normalized = 0
    for row in rows:
        for hit in row['retrieved']:
            evidence_digest = probe.digest(schema.to_model_evidence(hit))
            if hit['id'] in chunks:
                if chunks[hit['id']] != evidence_digest:
                    raise ValueError('same evidence ID has different delivered content')
                continue
            chunks[hit['id']] = evidence_digest
            source = hit['source']
            path = (raw_root/source['file']).resolve()
            if not path.is_relative_to(raw_root):
                raise ValueError('source path escapes frozen raw root')
            if source['file'] not in documents:
                if probe.file_sha(path) != source['file_sha256']:
                    raise ValueError('frozen raw source hash mismatch')
                documents[source['file']] = probe.read(path)
            for unit in schema.iter_units(hit):
                value = documents[source['file']]
                for component in unit['pointer'][1:].split('/'):
                    component = component.replace('~1', '/').replace('~0', '~')
                    value = value[int(component)] if isinstance(value, list) else value[component]
                span = unit['span']
                if not isinstance(value, str):
                    raise ValueError('delivered evidence differs from frozen source span')
                original = value[span['start']:span['end']]
                if original != unit['text']:
                    if clean_markup(original) != unit['text']:
                        raise ValueError('delivered evidence differs from frozen source span')
                    normalized += 1
                units += 1
    return {'raw_files_verified': len(documents), 'unique_chunks_verified': len(chunks),
            'source_spans_verified': units, 'display_markup_cleaned_spans': normalized, 'source_read_only': True}


def assemble(rows, decisions, require_failure_types=False):
    if decisions.get('failure_taxonomy') not in (None, 'v1'):
        raise ValueError('unknown failure taxonomy')
    reviewed = []
    seen = set()
    for row in rows:
        key = fingerprint(row)
        judgement = decisions['decisions'].get(key)
        if not judgement:
            raise ValueError('missing explicit judgement for '+key)
        if (judgement['verdict'] not in ('pass', 'fail', 'uncertain') or not judgement.get('reason')
                or len(judgement['criteria']) != len(row['criteria'])
                or any(v not in ('pass', 'fail', 'uncertain') for v in judgement['criteria'])):
            raise ValueError('invalid explicit judgement')
        if judgement['verdict'] == 'pass' and (row['answer']['status'] != 'ok' or any(v != 'pass' for v in judgement['criteria'])):
            raise ValueError('incomplete answer or failed criterion cannot pass')
        failure.validate(row, judgement, require_failure_types or decisions.get('failure_taxonomy') == 'v1')
        reviewed.append({'round': row['round'], 'mode': row['mode'], 'arm': row['arm'],
                         'question_id': row['question_id'], 'answer_fingerprint': key,
                         'judgement_reused_for_identical_answer_and_evidence': key in seen,
                         'api_status': row['answer']['status'],
                         'body_contains_think_delimiter': bool(re.search(r'</?think>', row['answer']['text'])),
                         'citations': citation_check(row), **judgement})
        seen.add(key)
    summaries = []
    for number in sorted({r['round'] for r in reviewed}):
        for mode in sorted({r['mode'] for r in reviewed}):
            for arm in sorted({r['arm'] for r in reviewed}):
                group = [r for r in reviewed if (r['round'], r['mode'], r['arm']) == (number, mode, arm)]
                summaries.append({'round': number, 'mode': mode, 'arm': arm, 'n': len(group),
                                  'semantic': dict(Counter(r['verdict'] for r in group)),
                                  'normal_api': sum(r['api_status'] == 'ok' for r in group),
                                  'body_think_delimiters': sum(r['body_contains_think_delimiter'] for r in group),
                                  'canonical_complete': sum(r['citations']['canonical_complete'] for r in group),
                                  'raw_ids_legal': sum(r['citations']['raw_ids_legal'] for r in group)})
    comparisons = []
    lookup = {(r['round'], r['mode'], r['arm'], r['question_id']): r for r in reviewed}
    for row in reviewed:
        if row['mode'] != 'off':
            continue
        other = lookup.get((row['round'], 'on', row['arm'], row['question_id']))
        if other:
            comparisons.append({'round': row['round'], 'arm': row['arm'], 'question_id': row['question_id'],
                                'off': row['verdict'], 'on': other['verdict'],
                                'off_reason': row['reason'], 'on_reason': other['reason']})
    result = {'reviewer': decisions['reviewer'], 'policy': decisions['policy'],
            'unique_judgements_used': len(seen), 'results': reviewed, 'by_round_mode_arm': summaries,
            'comparisons': comparisons, 'user_acceptance': 'not_reviewed'}
    if reviewed and all('failures' in r for r in reviewed):
        result['failure_taxonomy'] = 'v1'
        result['failure_by_mode'] = {m: failure.summarize([r for r in reviewed if r['mode'] == m])
                                     for m in sorted({r['mode'] for r in reviewed})}
    return result


def resource_report(summary, resources):
    def fmt(value):
        return '缺测' if value is None else str(value) if isinstance(value, int) else f'{value:.2f}'

    def metric(mode, field, stat, aggregate):
        return summary['modes'][mode]['gpu'][field][stat][aggregate]

    def phase_memory(mode, phase, stat, aggregate):
        values = [p['gpu']['memory_used_mib'][stat] for p in summary['phases']
                  if p.get('mode') == mode and p['phase'] == phase
                  and p['gpu']['memory_used_mib'][stat] is not None]
        return aggregate(values) if values else None

    modes = [m for m, values in summary['modes'].items() if values['calls']]
    lines = ['## GPU与耗时', '',
             '| 指标 | '+' | '.join(modes)+' |', '| --- | '+' | '.join(['---:']*len(modes))+' |']
    measures = [
        ('正式记录', lambda m: summary['modes'][m]['calls']),
        ('正常完成', lambda m: summary['modes'][m]['normal_completion']),
        ('截断', lambda m: summary['modes'][m]['truncated']),
        ('请求耗时中位秒', lambda m: summary['modes'][m]['elapsed_seconds']['median']),
        ('GPU负载均值中位%', lambda m: metric(m, 'gpu_percent', 'request_mean', 'median')),
        ('显存控制器负载均值中位%', lambda m: metric(m, 'memory_controller_percent', 'request_mean', 'median')),
        ('加载前整卡显存均值中位MiB', lambda m: phase_memory(m, 'before_load', 'time_weighted_mean', statistics.median)),
        ('加载期整卡显存采样峰值MiB', lambda m: phase_memory(m, 'load', 'sample_peak', max)),
        ('推理整卡显存采样峰值MiB', lambda m: metric(m, 'memory_used_mib', 'request_peak', 'maximum')),
        ('估计显存增量峰值MiB', lambda m: max((r['memory_peak_above_before_load_mib']
             for r in resources if r['mode'] == m and r['memory_peak_above_before_load_mib'] is not None), default=None)),
        ('温度采样峰值℃', lambda m: metric(m, 'temperature_c', 'request_peak', 'maximum')),
        ('核心频率均值中位MHz', lambda m: metric(m, 'graphics_mhz', 'request_mean', 'median')),
        ('显存频率均值中位MHz', lambda m: metric(m, 'memory_mhz', 'request_mean', 'median')),
        ('可用功耗均值中位W', lambda m: metric(m, 'power_watts', 'request_mean', 'median')),
    ]
    for label, value in measures:
        lines.append(f'| {label} | '+' | '.join(fmt(value(mode)) for mode in modes)+' |')
    paired = summary['paired_elapsed_ratio']
    lines += ['', '负载与频率先在每请求窗口按时间加权，再取请求中位数；峰值取全部请求的采样最大值。',
              '显存增量是整卡请求峰值减该块加载前10秒均值，只是模型相关估计；桌面背景仍在内，不是进程专属显存。',
              '200ms采样不保证捕获硬件瞬时峰值。功耗缺测不写0，不据此估算能耗。',
              (f"双方正常完成的{paired['n']}对请求，逐对耗时比（思考／不开思考）中位数为{fmt(paired['median'])}；截断不纳入此比值，但保留在上表分母中。"
               if paired['n'] else '本次没有同轮双模式配对；单轮资源记录不作为多轮性能结论。')]
    if summary.get('resume'):
        resume = summary['resume']
        lines += ['', f"本目录复用已校验的{summary['reused_results']}份完整轮次记录，新执行{summary['new_model_calls']}次；"
                  f"另保留{resume['excluded_incomplete_attempts']}次中断请求，未纳入有效轮次或延迟统计。历史失败状态不改写。",
                  '恢复前后桌面背景可能变化，逐块加载前空闲与增量估计随原始数据保留。']
    return lines


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', required=True, type=Path)
    parser.add_argument('--decisions', required=True, type=Path)
    parser.add_argument('--raw-root', required=True, type=Path)
    parser.add_argument('--require-failure-types', action='store_true')
    parser.add_argument('--baseline-run', type=Path)
    parser.add_argument('--baseline-review', type=Path)
    args = parser.parse_args(argv)
    prior, manifest = probe.load_run(args.run)
    if manifest['parameters']['action'] == 'closeout':
        return review_closeout(args, prior, manifest)
    if manifest['parameters']['action'] != 'compare-thinking':
        raise ValueError('expected a completed thinking comparison')
    rows = mvp.load_jsonl(prior/'results.jsonl')
    if not rows:
        raise ValueError('preflight has no formal answers to review')
    if bool(args.baseline_run) != bool(args.baseline_review):
        raise ValueError('baseline-run and baseline-review must be provided together')
    decisions = probe.read(args.decisions)
    review = assemble(rows, decisions, args.require_failure_types or bool(args.baseline_run))
    review['source_validation'] = verify_sources(rows, args.raw_root)
    baseline_inputs = []
    if args.baseline_run:
        if any(r['mode'] != 'on' or r['round'] != 1 for r in rows):
            raise ValueError('baseline comparison requires a single expanded thinking round')
        base, base_manifest = probe.load_run(args.baseline_run)
        old_review_path, old_manifest = probe.load_run(args.baseline_review)
        if (base_manifest['parameters']['action'] != 'compare-thinking'
                or old_manifest['parameters']['action'] != 'thinking-answer-review'
                or old_manifest['parameters']['answers_sha256'] != probe.file_sha(base/'results.jsonl')):
            raise ValueError('baseline review does not belong to baseline answers')
        base_rows = mvp.load_jsonl(base/'results.jsonl')
        baseline_review = assemble(base_rows, decisions, True)
        failure.verify_history(baseline_review['results'], probe.read(old_review_path/'semantic-review.json')['results'])
        review['baseline'] = baseline_review
        review['baseline']['source_validation'] = verify_sources(base_rows, args.raw_root)
        review['limit_comparison'] = failure.comparison(rows, review['results'], base_rows, baseline_review['results'])
        review['limit_comparison']['limits'] = {'old': base_manifest['parameters']['final_token_limit'],
                                               'new': manifest['parameters']['final_token_limit']}
        baseline_inputs = [base/'run_manifest.json', base/'results.jsonl', old_review_path/'run_manifest.json',
                           old_review_path/'semantic-review.json']
    summary = probe.read(prior/'summary.json')
    resources = mvp.load_jsonl(prior/'request-resources.jsonl')
    with probe.new_run('thinking-answer-review', [prior/'run_manifest.json', prior/'results.jsonl',
                        prior/'summary.json', prior/'request-resources.jsonl', args.decisions,
                        Path(__file__), Path(__file__).with_name('full_corpus.py'),
                        Path(__file__).with_name('answer_failure_analysis.py'), *baseline_inputs],
                       {'answers_sha256': probe.file_sha(prior/'results.jsonl'),
                        'reviewer': review['reviewer'], 'user_acceptance': 'not_reviewed'}) as run:
        probe.write(run/'semantic-review.json', review)
        probe.write(run/'explicit-decisions.json', probe.read(args.decisions))
        source_link = Path(os.path.relpath(prior, run)).as_posix()
        panel_size = len({r['question_id'] for r in rows})
        round_count = len({r['round'] for r in rows})
        arm_names = '／'.join(sorted({r['arm'] for r in rows}))
        historical = manifest['parameters']['historical_parameters']['effective_config']
        parameters = manifest['parameters']
        generation = historical.get('generation', {})
        lines = ['# 标准思考对照：资源与回答AI初审', '',
                 f"固定{panel_size}题、{arm_names}，模式{'／'.join(sorted({r['mode'] for r in rows}))}、{round_count}轮，"
                 f"正文上限{parameters['final_token_limit']}、思考预算{parameters['thinking_token_limit']}；模型与冻结历史指纹一致。",
                 f"标准指1024思考预算；采样沿用冻结请求的temperature={generation.get('temperature', historical.get('temperature'))}、seed={generation.get('seed', historical.get('seed'))}等设置。",
                 f'输入与执行原件见[模型运行]({source_link}/report.md)。以实际送达证据和完整回答判断，含附加断言；不是用户验收。', '',
                 *([f'显卡型号、驱动及桌面背景见[环境记录]({source_link}/environment.json)。']
                   if (prior/'environment.json').is_file() else []),
                 f'每请求测量见[资源明细]({source_link}/request-resources.jsonl)。', '',
                 *resource_report(summary, resources), '', '## 回答初审', '',
                 '| 模式 | AI整答pass | fail | uncertain |', '| --- | ---: | ---: | ---: |']
        for mode in sorted({r['mode'] for r in rows}):
            counts = Counter(r['verdict'] for r in review['results'] if r['mode'] == mode)
            lines.append(f"| {mode} | {counts['pass']} | {counts['fail']} | {counts['uncertain']} |")
        first = {(r['mode'], r['arm'], r['question_id']): fingerprint(r) for r in rows if r['round'] == 1}
        repeats = [r for r in rows if r['round'] > 1]
        identical = sum(fingerprint(r) == first.get((r['mode'], r['arm'], r['question_id'])) for r in repeats)
        sources = review['source_validation']
        lines += ['', f'后续轮次有{identical}/{len(repeats)}份回答与首轮正文、证据、题意及状态完全一致；重复次数不增加独立题目数。',
                  f"冻结原文核对通过：{sources['raw_files_verified']}份文件、{sources['unique_chunks_verified']}个独立片段、"
                  f"{sources['source_spans_verified']}处文本跨度，其中{sources['display_markup_cleaned_spans']}处仅作显示标记清理。"]
        lines += ['',
                 '| 轮 | 思考 | 组 | pass | fail | uncertain | API正常 | 正文思考标记 | 引用格式检查 | 裸ID合法 |',
                 '| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |']
        for row in review['by_round_mode_arm']:
            counts = row['semantic']
            lines.append(f"| {row['round']} | {row['mode']} | {row['arm']} | {counts.get('pass',0)} | "
                         f"{counts.get('fail',0)} | {counts.get('uncertain',0)} | {row['normal_api']} | {row['body_think_delimiters']} | "
                         f"{row['canonical_complete']} | {row['raw_ids_legal']} |")
        lines += ['', f"共{len(rows)}份回答，使用{review['unique_judgements_used']}项明确判断；仅正文、证据、题意及完成状态均相同才复用。", '',
                  '正文思考标记仅统计字面标签，未覆盖所有分析外溢或机械重复；完整性与事实支持另按逐答判断。', '',
                  '引用格式检查检测规范ID、占位符和未闭合等问题，不证明每条断言的引用充分；ID合法与语义支持分别审阅。']
        if review['comparisons']:
            lines += ['', '## 首轮思考开关变化', '']
            for off, on, label in [('fail', 'pass', '由fail转pass'), ('pass', 'fail', '由pass转fail')]:
                changed = [r for r in review['comparisons'] if r['round'] == 1 and r['off'] == off and r['on'] == on]
                lines.append(label+'：'+('、'.join(r['arm']+'/'+r['question_id'] for r in changed) or '无')+'。')
        lines += ['', '姓名断词、题目取证范围等未决项保留，不修改题库或据此登记独立事实核验通过。', '',
                  '## 首轮逐答', '']
        for row in review['results']:
            if row['round'] == 1:
                lines.append(f"- {row['mode']} / {row['arm']} / {row['question_id']}：{row['verdict']}。{row['reason']}")
        if 'limit_comparison' in review:
            limits = review['limit_comparison']['limits']
            lines += ['', f"旧思考正文上限{limits['old']}，新思考正文上限{limits['new']}；思考预算、输入证据与采样不变。"
                      '总生成保护和客户端时限随额度调整，实际参数见模型运行manifest。',
                      *failure.report(review['limit_comparison'])]
        (run/'report.md').write_text('\n'.join(lines)+'\n', encoding='utf-8')
    return 0


def review_closeout(args, prior, manifest):
    """Reuse explicit judgement validation; do not fabricate GPU or paired-mode data."""
    try:
        from .present_r024_review import present, summarize
    except ImportError:
        from present_r024_review import present, summarize
    if args.baseline_run or args.baseline_review:
        raise ValueError('closeout does not use the thinking-limit baseline comparison')
    rows = mvp.load_jsonl(prior/'results.jsonl')
    panel = manifest['parameters']['panel']
    oracle_panel = manifest['parameters']['oracle_panel']
    expected = {(a, q) for q in panel for a in ['A', 'B']} | {('Oracle', q) for q in oracle_panel}
    if len(rows) != 13 or {(r['arm'], r['question_id']) for r in rows} != expected:
        raise ValueError('closeout review requires the complete five-pair/three-Oracle panel')
    decisions = probe.read(args.decisions)
    comparisons = decisions.get('comparisons', {})
    if set(comparisons) != set(panel) or any(not comparisons[q].get('ab')
            or (q in oracle_panel and not comparisons[q].get('oracle')) for q in panel):
        raise ValueError('closeout requires explicit per-question A/B and Oracle diagnoses')
    review = assemble(rows, decisions, True)
    review['source_validation'] = verify_sources(rows, args.raw_root)
    historical_inputs, histories = [], {}
    for key, source in decisions.get('historical_judgement_sources', {}).items():
        name = source['run']
        if name not in histories:
            old, _ = probe.load_run(Path(name))
            histories[name] = {r['answer_fingerprint']: r for r in probe.read(old/'semantic-review.json')['results']}
            historical_inputs += [old/'run_manifest.json', old/'semantic-review.json']
        previous = histories[name].get(key)
        judgement = decisions['decisions'].get(key)
        if not previous or not judgement or any(previous.get(k) != judgement.get(k)
                for k in ('verdict', 'criteria', 'reason', 'failures', 'sufficiency')):
            raise ValueError('reused historical judgement changed')
    review['historical_judgement_sources'] = decisions.get('historical_judgement_sources', {})
    views = [present(r, r['arm'], f'/results/{i}') for i, r in enumerate(review['results'])]
    review['presentation'] = {'results': views, 'by_arm': {
        arm: summarize([v for v in views if v['arm'] == arm]) for arm in ['A', 'B', 'Oracle']}}
    review['closeout_comparisons'] = comparisons
    summary = probe.read(prior/'summary.json')
    inputs = [prior/'run_manifest.json', prior/'results.jsonl', prior/'summary.json',
              prior/'plan.json', prior/'oracle-review.json', args.decisions, Path(__file__),
              Path(__file__).with_name('present_r024_review.py'),
              Path(__file__).with_name('answer_failure_analysis.py'),
              Path(__file__).with_name('full_corpus.py'), *historical_inputs]
    with probe.new_run('closeout-answer-review', inputs,
                       {'answers_sha256': probe.file_sha(prior/'results.jsonl'),
                        'answer_run': str(prior), 'reviewer': review['reviewer'],
                        'user_acceptance': 'not_reviewed'}) as run:
        probe.write(run/'explicit-decisions.json', decisions)
        lines = ['# BM25 五题 A/B 与三题 Oracle', '',
                 '单轮诊断面板；不外推110题正确率，也不据此切换默认基线。AI审阅不是用户逐题验收。', '',
                 f"新问答请求{summary['new_model_calls']}次，复用A回答{summary['reused_results']}份，共13份结果。"
                 '复用来源和实际请求见回答运行plan.json与api.jsonl；本次不比较性能。', '',
                 'A为通用Jieba，B增加既有6454个结构化领域词；均关闭alias，不加入5个正文词。'
                 '固定Top5、k1=1.2、b=0.75、9B Q4_K_M、思考1024、正文4096、temperature=0、seed=42、300秒。', '',
                 'Oracle以核对后的完整原文替换检索结果，三题分别运行一次，供A/B共用。'
                 '它同时改变证据内容、数量及噪声，改善仅作个案诊断，不构成确定因果或检索质量指标。', '',
                 '事实pass仅表示审阅未发现明确事实错误，不证明证据充分或覆盖完整。'
                 '覆盖与补充证据附注可重叠；引用ID合法不证明引用支持了相应断言。', '',
                 '| 组 | 份数 | API正常 | 引用格式检查 | 裸ID合法 | 事实pass/fail/待核/未评 | 有覆盖附注 | 有补充证据附注 | 整答pass/fail/待核 |',
                 '| --- | ---: | ---: | ---: | ---: | --- | ---: | ---: | --- |']
        for arm in ['A', 'B', 'Oracle']:
            group = [r for r in review['results'] if r['arm'] == arm]
            view = review['presentation']['by_arm'][arm]
            facts, legacy = view['factual_check'], view['legacy_verdicts']
            lines.append(f"| {arm} | {len(group)} | {sum(r['api_status']=='ok' for r in group)} | "
                         f"{sum(r['citations']['canonical_complete'] for r in group)} | "
                         f"{sum(r['citations']['raw_ids_legal'] for r in group)} | "
                         + '/'.join(str(facts[k]) for k in ['pass', 'fail', 'uncertain', 'not_reviewed'])
                         + f" | {view['coverage_notes']} | {view['evidence_notes']} | "
                         + '/'.join(str(legacy.get(k, 0)) for k in ['pass', 'fail', 'uncertain'])+' |')
        retrieval = {}
        for arm in ['A', 'B']:
            locations = [r['source_location'] for r in rows if r['arm'] == arm]
            retrieval[arm] = {'hit_questions': sum(r['hit_at_k'] for r in locations),
                              'questions': len(locations),
                              'matched': sum(r['matched_locations'] for r in locations),
                              'annotated': sum(r['annotated_locations'] for r in locations),
                              'macro_coverage': statistics.mean(r['coverage_at_k'] for r in locations)}
        review['retrieval_source_location'] = retrieval
        lines += ['', '| 组 | Hit@5题数 | 宏Coverage@5 | 命中标注位置 |',
                  '| --- | ---: | ---: | ---: |']
        for arm, values in retrieval.items():
            lines.append(f"| {arm} | {values['hit_questions']}/{values['questions']} | "
                         f"{values['macro_coverage']:.2%} | {values['matched']}/{values['annotated']} |")
        lines += ['', '上表复用原检索结果，仅计算这5题的来源位置代理指标，不能替代语义证据覆盖或回答质量。']
        lines += ['', '## 逐题诊断', '']
        for qid in panel:
            lines += [f'### {qid}', '', comparisons[qid]['ab'], '']
            if qid in oracle_panel:
                lines += ['Oracle：'+comparisons[qid]['oracle'], '']
            for r in review['results']:
                if r['question_id'] == qid:
                    lines += [f"- {r['arm']}：{r['verdict']}；送达证据{r.get('sufficiency', '未评')}。{r['reason']}"]
            lines += ['']
        verified = review['source_validation']
        lines += ['## 可追溯性', '',
                  f"冻结原文核对{verified['raw_files_verified']}份文件、{verified['unique_chunks_verified']}个片段、"
                  f"{verified['source_spans_verified']}处跨度；来源身份与逐答引用检查保存在semantic-review.json。",
                  f"完整回答运行：{Path(os.path.relpath(prior, run)).as_posix()}；历史A判断的复用来源见explicit-decisions.json。",
                  '保留历史判断的覆盖、引用、来源限定及未决说明；不追认题库或20题事实核验已获用户验收。']
        probe.write(run/'semantic-review.json', review)
        (run/'report.md').write_text('\n'.join(lines)+'\n', encoding='utf-8')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
