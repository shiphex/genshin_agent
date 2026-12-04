"""Validate explicit, evidence-located failure labels; never infer judgements."""
from collections import Counter

TYPES = {
    'factual_error': '明确事实错误',
    'missing_required_point': '漏掉必要要点',
    'unsupported_extra_claim': '附加无据断言',
    'unusable_answer': '没有完成可用回答',
}


def validate(row, judgement, required=False):
    details = judgement.get('failures')
    if details is None and not required:
        return
    if not isinstance(details, list):
        raise ValueError('missing explicit failure labels')
    if (judgement['verdict'] == 'fail') != bool(details):
        raise ValueError('each fail requires labels; pass/uncertain cannot have failure labels')
    seen = set()
    known = {hit['id'] for hit in row['retrieved']}
    for detail in details:
        if not isinstance(detail, dict):
            raise ValueError('invalid failure detail')
        kind = detail.get('type')
        criteria = detail.get('criteria', [])
        quote = detail.get('answer_quote', '')
        evidence = detail.get('evidence_ids', [])
        if (kind not in TYPES or kind in seen or not isinstance(detail.get('reason'), str) or not detail['reason'].strip()
                or not isinstance(criteria, list) or any(type(i) is not int or not 1 <= i <= len(row['criteria']) for i in criteria)
                or not isinstance(evidence, list) or any(i not in known for i in evidence)
                or not isinstance(quote, str) or quote not in row['answer']['text']
                or not (criteria or quote or evidence)):
            raise ValueError('invalid, duplicate or unlocated failure label')
        seen.add(kind)


def summarize(rows):
    failed = [r for r in rows if r['verdict'] == 'fail']
    kinds = Counter(d['type'] for r in failed for d in r['failures'])
    combinations = Counter('+'.join(sorted(d['type'] for d in r['failures'])) for r in failed)
    return {'n': len(rows), 'fail_total': len(failed), 'by_type': {k: kinds[k] for k in TYPES},
            'combinations': dict(combinations), 'multi_label': True}


def verify_history(annotated, historical):
    old = {r['answer_fingerprint']: r for r in historical}
    if {r['answer_fingerprint'] for r in annotated} != set(old):
        raise ValueError('historical answer fingerprints changed')
    for row in annotated:
        previous = old[row['answer_fingerprint']]
        if any(row[k] != previous[k] for k in ('verdict', 'criteria', 'reason')):
            raise ValueError('historical judgement changed while adding labels')


def comparison(rows, reviewed, baseline_rows, baseline_reviewed):
    """Compare each original sample once; repetitions remain in the baseline object."""
    def first(items):
        result = {}
        for r in sorted(items, key=lambda r: r['round']):
            result.setdefault((r['mode'], r['arm'], r['question_id']), r)
        return result
    current, previous = first(rows), first(baseline_rows)
    scores, old_scores = first(reviewed), first(baseline_reviewed)
    if set(current) != {key for key in previous if key[0] == 'on'} or len(rows) != len(current):
        raise ValueError('expanded comparison must contain the complete original thinking panel exactly once')
    changes = []
    for key, row in current.items():
        if key not in previous:
            raise ValueError('expanded run sample missing from baseline')
        before = previous[key]
        if any(row[k] != before[k] for k in ('question', 'criteria', 'reference_answer', 'retrieved')):
            raise ValueError('expanded run changed its question/reference/evidence')
        old, new = old_scores[key], scores[key]
        changes.append({'mode': key[0], 'arm': key[1], 'question_id': key[2],
                        'old_status': before['answer']['status'], 'new_status': row['answer']['status'],
                        'old_verdict': old['verdict'], 'new_verdict': new['verdict'],
                        'old_failures': old['failures'], 'new_failures': new['failures'],
                        'text_identical': before['answer']['text'] == row['answer']['text'],
                        'old_reason': old['reason'], 'new_reason': new['reason']})
    groups = {'old_'+m: [r for k, r in old_scores.items() if k[0] == m] for m in ('off', 'on')}
    groups['new_on'] = [r for k, r in scores.items() if k[0] == 'on']
    return {'conditions': {name: {'semantic': dict(Counter(r['verdict'] for r in group)),
                                 'failures': summarize(group)} for name, group in groups.items()},
            'samples': changes,
            'previously_truncated': [r for r in changes if r['old_status'] == 'truncated'],
            'previously_normal': [r for r in changes if r['old_status'] == 'ok']}


def report(comparison):
    limits = comparison['limits']
    labels = {'old_off': f"旧不开思考 {limits['old']}", 'old_on': f"旧思考 {limits['old']}",
              'new_on': f"新思考 {limits['new']}"}
    lines = ['## 放宽正文上限与失败分类', '',
             '每个题目×检索组只计一次；各类可重叠，总fail按回答计一次。分类只描述已观察到的问题。', '',
             '明确事实错误要求证据矛盾；无据附加断言尚不能证伪。漏项包括检索不足时仍未完成的任务要点。',
             '完整输出后才能确认的遗漏不一定是新产生的错误；机械重复、草稿未完成与字面思考标签分别判断。', '',
             '| 条件 | 回答数 | pass | 总fail | uncertain | '+ ' | '.join(TYPES.values())+' |',
             '| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |']
    for name, group in comparison['conditions'].items():
        s, f = group['semantic'], group['failures']
        lines.append('| '+labels[name]+' | '+' | '.join(str(v) for v in
            [f['n'], s.get('pass', 0), f['fail_total'], s.get('uncertain', 0), *f['by_type'].values()])+' |')
    for name, group in comparison['conditions'].items():
        f = group['failures']
        lines += ['', labels[name]+'各类占总fail：'+ ('；'.join(
            f"{TYPES[k]} {n}/{f['fail_total']}" for k, n in f['by_type'].items()) if f['fail_total'] else '无fail，不计算比例')+'。',
            '重叠组合：'+('；'.join('+'.join(TYPES[k] for k in combo.split('+'))+f'：{n}'
                         for combo, n in f['combinations'].items()) or '无')+'。']
    for key, label in [('previously_truncated', '原先截断'), ('previously_normal', '原先正常结束')]:
        group = comparison[key]
        lines += ['', f"{label}{len(group)}份，新正常结束{sum(r['new_status']=='ok' for r in group)}份，"
                  f"新pass {sum(r['new_verdict']=='pass' for r in group)}份；"
                  f"正文完全相同{sum(r['text_identical'] for r in group)}份。"]
    lines += ['', '## 逐答上限对照', '']
    for row in comparison['samples']:
        lines += [f"- {row['arm']}/{row['question_id']}：{row['old_status']}/{row['old_verdict']} → "
                  f"{row['new_status']}/{row['new_verdict']}。{row['new_reason']}"]
        for detail in row['new_failures']:
            lines.append(f"  - {TYPES[detail['type']]}：{detail['reason']}")
    return lines
