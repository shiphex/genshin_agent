"""Derive a presentation of frozen r024 judgements without model calls or rescoring."""
from collections import Counter
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import shutil

try:
    from . import artifact_catalog as artifacts
except ImportError:
    import artifact_catalog as artifacts

ROOT = Path(__file__).resolve().parents[2]

SOURCE = ROOT / 'rag/data/outputs/bm25/r024'
FACT_STATES = ('pass', 'fail', 'uncertain', 'not_reviewed')
LABELS = {
    'new_on': '新思考4096', 'old_off': '旧不开思考1536', 'old_on': '旧思考1536',
}
KNOWN_TYPES = {'factual_error', 'missing_required_point',
               'unsupported_extra_claim', 'unusable_answer'}


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load(path):
    return json.loads(path.read_text(encoding='utf-8'))


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n',
                    encoding='utf-8', newline='\n')


def present(row, condition, pointer):
    legacy = deepcopy(row)
    details = row['failures']
    kinds = {d['type'] for d in details}
    if not kinds <= KNOWN_TYPES or len(kinds) != len(details):
        raise ValueError('Unknown or duplicate label')
    if row['verdict'] not in {'pass', 'fail', 'uncertain'}:
        raise ValueError('Unknown legacy verdict')
    if (row['verdict'] == 'fail') != bool(details):
        raise ValueError('Missing or inconsistent explicit labels')
    if any(not d.get('reason') for d in details):
        raise ValueError('Missing legacy reason')
    unusable = 'unusable_answer' in kinds or row['api_status'] != 'ok'
    if 'factual_error' in kinds:
        fact = 'fail'
    elif unusable:
        fact = 'not_reviewed'
    elif row['verdict'] == 'uncertain':
        fact = 'uncertain'
    else:
        fact = 'pass'
    return {
        'condition': condition, 'arm': row['arm'], 'question_id': row['question_id'],
        'source_pointer': pointer, 'answer_fingerprint': row['answer_fingerprint'],
        'factual_check': fact,
        'answer_availability': 'unusable' if unusable else 'usable_under_legacy_review',
        'coverage_notes': [deepcopy(d) for d in details if d['type'] == 'missing_required_point'],
        'evidence_notes': [deepcopy(d) for d in details if d['type'] == 'unsupported_extra_claim'],
        'factual_error_notes': [deepcopy(d) for d in details if d['type'] == 'factual_error'],
        'availability_notes': [deepcopy(d) for d in details if d['type'] == 'unusable_answer'],
        'legacy_review': legacy,
    }


def summarize(rows):
    facts = Counter(r['factual_check'] for r in rows)
    return {
        'n': len(rows), 'factual_check': {key: facts[key] for key in FACT_STATES},
        'coverage_notes': sum(bool(r['coverage_notes']) for r in rows),
        'evidence_notes': sum(bool(r['evidence_notes']) for r in rows),
        'unusable': sum(r['answer_availability'] == 'unusable' for r in rows),
        'legacy_verdicts': dict(Counter(r['legacy_review']['verdict'] for r in rows)),
    }


def convert(source):
    rows = [present(row, 'new_on', f'/results/{i}')
            for i, row in enumerate(source['results'])]
    seen = {}
    for i, row in enumerate(source['baseline']['results']):
        key = (row['mode'], row['arm'], row['question_id'])
        if key in seen:
            previous = seen[key]
            fields = ('answer_fingerprint', 'api_status', 'verdict', 'criteria',
                      'reason', 'failures', 'sufficiency', 'citations')
            if any(row[k] != previous[k] for k in fields):
                raise ValueError('Repeated rounds differ; cannot collapse them')
        else:
            if row['round'] != 1 or row['mode'] not in {'off', 'on'}:
                raise ValueError('Expected first round of frozen two-mode panel')
            seen[key] = row
            rows.append(present(row, 'old_' + row['mode'], f'/baseline/results/{i}'))
    groups = {}
    for condition in LABELS:
        selected = [r for r in rows if r['condition'] == condition]
        pairs = {(r['arm'], r['question_id']) for r in selected}
        if len(selected) != 36 or len(pairs) != 36:
            raise ValueError('Expected 36 unique question/arm pairs per condition')
        if condition != 'new_on' and pairs != {
                (r['arm'], r['question_id']) for r in rows if r['condition'] == 'new_on'}:
            raise ValueError('Condition panels do not match')
        old = source['limit_comparison']['conditions'][condition]
        if dict(Counter(r['legacy_review']['verdict'] for r in selected)) != old['semantic']:
            raise ValueError('Legacy summary disagrees with individual judgements')
        kinds = Counter(d['type'] for r in selected for d in r['legacy_review']['failures'])
        if {key: kinds[key] for key in KNOWN_TYPES} != old['failures']['by_type']:
            raise ValueError('Legacy label summary disagrees with individual judgements')
        groups[condition] = summarize(selected)
    return rows, groups


def location(detail):
    ids = detail.get('criteria', [])
    return '（原标准第' + '、'.join(map(str, ids)) + '项）' if ids else ''


def report(rows, groups):
    lines = [
        '# 回答审阅分项展示（基于r024，未重跑模型）', '',
        '## 范围与判读', '',
        '本报告只转换既有AI初审的展示方式，不新增模型回答、不重新评分或核验剧情事实。'
        '原[报告](../r024/report.md)、[结构化审阅](../r024/semantic-review.json)及原整答判定保持原字节；'
        '新视图和原判定分别保存于[分项数据](presentation.json)。', '',
        '事实核对pass仅表示在既有审阅范围内未发现明确事实错误，不证明所有说法为真、'
        '证据充分或任务完整。fail仅承接既有明确事实错误标签；uncertain保留原审阅未决项。'
        '未形成可用回答且没有已标记事实错误时记not_reviewed，不因没说出可核对内容而记pass。'
        '已标记事实错误优先于其他状态，回答完成情况仍单列。', '',
        '“回答覆盖记录”承接旧覆盖标签，不自动认定所缺细节必不可少，也不自动认定只是措辞差异；'
        '明确子问题缺答与参考细节差异尚未逐项重分。“补充内容的证据待核记录”承接旧附加内容标签，'
        '只表示既有材料未充分支持内容或来源性质，不证明为假。没有标签不等于所有内容已获证据支持；'
        '原审阅说明中的引用错配、来源限定及其他保留意见继续有效。', '',
        '题意、姓名断词等未决项沿用原记录；正文思考标签不自动算事实错误或未完成。'
        '下文“已形成答复”沿用原审阅对可用性的判断，不代表覆盖全部问题。'
        '本次未变更题库、criteria、原verdict或用户验收状态。', '',
        '## 汇总', '',
        '每个条件为同12题×3检索组，每个题目×检索组计一次。旧两模式三轮共216条记录折叠为72组，'
        '新单轮36组，总计108组；重复轮次未增加独立题目数。', '',
        '| 条件 | 回答数 | 事实pass | 事实fail | 待核uncertain | 未评not_reviewed | 有覆盖附注 | 有证据待核附注 | 未形成可用回答 | 原整答pass/fail/uncertain |',
        '| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |',
    ]
    for key in ('old_off', 'old_on', 'new_on'):
        s = groups[key]
        old = s['legacy_verdicts']
        values = [s['n'], *(s['factual_check'][k] for k in FACT_STATES),
                  s['coverage_notes'], s['evidence_notes'], s['unusable']]
        lines.append('| ' + LABELS[key] + ' | ' + ' | '.join(map(str, values)) +
                     f" | {old.get('pass', 0)}/{old.get('fail', 0)}/{old.get('uncertain', 0)} |")
    lines += ['', '事实核对四种状态互斥，合计等于回答数；覆盖与证据附注可以重叠，'
              '不能相加当作错误数。旧、新结果来自相同题目，不将此表解释为事实正确率或新增实验。', '',
              '新思考4096的25份事实pass包含原12份整答pass，以及原fail中仅有覆盖或证据附注的13份；'
              '原20份整答fail另有5份事实fail与2份未评。原4份uncertain保持待核。', '',
              '## 新思考4096：分组统计', '',
              '| 检索组 | 事实pass | 事实fail | 待核 | 未评 | 有覆盖附注 | 有证据待核附注 |',
              '| --- | ---: | ---: | ---: | ---: | ---: | ---: |']
    for arm in ('L', 'A', 'A_alias'):
        s = summarize([r for r in rows if r['condition'] == 'new_on' and r['arm'] == arm])
        counts = [*(s['factual_check'][k] for k in FACT_STATES), s['coverage_notes'], s['evidence_notes']]
        lines.append('| ' + arm + ' | ' + ' | '.join(map(str, counts)) + ' |')
    for condition in LABELS:
        lines += ['', f'## {LABELS[condition]}：逐答附注', '']
        selected = sorted((r for r in rows if r['condition'] == condition),
                          key=lambda r: (r['question_id'], ('L', 'A', 'A_alias').index(r['arm'])))
        for row in selected:
            old = row['legacy_review']
            lines += [f"### {row['arm']} / {row['question_id']}", '',
                      f"事实核对：**{row['factual_check']}**。原整答判定：{old['verdict']}。"
                      f"回答状态：{'未形成可用回答' if row['answer_availability'] == 'unusable' else '已形成答复'}；"
                      f"API状态：{old['api_status']}。", '']
            for field, label in (
                    ('factual_error_notes', '事实错误依据'), ('coverage_notes', '回答覆盖记录'),
                    ('evidence_notes', '补充内容的证据待核记录'), ('availability_notes', '未完成记录')):
                for detail in row[field]:
                    lines.append(f"- {label}：{detail['reason']}{location(detail)}")
            if not row['coverage_notes']:
                lines.append('- 回答覆盖记录：未单列覆盖差异；不据此新增完整性认证。')
            if not row['evidence_notes']:
                lines.append('- 补充内容的证据状态：未单列待核标签；其他保留意见见原审阅说明。')
            lines += ['', f"原审阅说明（原文保留，含旧口径措辞）：{old['reason']}", '',
                      f"追溯：`{row['source_pointer']}`；回答指纹：`{row['answer_fingerprint']}`。", '']
    lines += ['## 来源与验证', '',
              '输入r024产物已按原manifest核对哈希，旧三轮重复判断的一致性、三个条件面板、'
              '原汇总和标签计数均已校验。逐答保留原审阅对象及其JSON定位；新汇总由逐答重新计数。'
              '生成后再检查所有原输入哈希，并在新manifest封存本次执行源码与产物哈希。', '',
              '当前结论属于既有AI初审的离线展示转换，不是新增独立剧情核验或用户逐题验收。'
              '是否必须覆盖某个细节、补充内容实际真假及引用的逐条充分性，仍需按原文进一步审阅。', '']
    return '\n'.join(lines)


def main():
    manifest = load(SOURCE / 'run_manifest.json')
    if manifest['execution_status'] != 'completed':
        raise ValueError('Source review is incomplete')
    for relative, expected in manifest['metadata']['artifacts'].items():
        if digest(SOURCE / relative) != expected:
            raise ValueError('Source artifact hash mismatch: ' + relative)
    protected = {p: digest(p) for p in SOURCE.rglob('*') if p.is_file()}
    source = load(SOURCE / 'semantic-review.json')
    rows, groups = convert(source)
    text = report(rows, groups)
    output = artifacts.reserve_output(ROOT, 'bm25')
    inputs = [SOURCE / name for name in ('run_manifest.json', 'report.md', 'semantic-review.json')]
    inputs += [Path(__file__), Path(artifacts.__file__)]
    try:
        artifacts.seal_inputs(ROOT, output, inputs, {
            'operation': 'review-presentation-only', 'source_run': str(SOURCE.relative_to(ROOT)),
            'model_requests': 0, 'new_semantic_reviews': 0, 'legacy_judgements_modified': False,
            'policy': 'factual-check-v1-from-explicit-legacy-labels', 'user_acceptance': 'not_reviewed',
        })
        executed = output / 'executed_source' / Path(__file__).name
        shutil.copyfile(Path(__file__), executed)
        write(output / 'presentation.json', {
            'schema_version': 1, 'operation': 'review-presentation-only',
            'source_run': str(SOURCE.relative_to(ROOT)), 'model_requests': 0,
            'new_semantic_reviews': 0, 'user_acceptance': 'not_reviewed',
            'summary': groups, 'results': rows,
        })
        (output / 'report.md').write_text(text, encoding='utf-8', newline='\n')
        if any(digest(p) != sha for p, sha in protected.items()):
            raise ValueError('Source files changed')
        hashes = {p.relative_to(output).as_posix(): digest(p)
                  for p in output.rglob('*') if p.is_file() and p.name != 'run_manifest.json'}
        artifacts.finish_output(ROOT, output, 'completed', {
            'artifacts': hashes, 'source_files_unchanged': len(protected),
            'source_rows': len(source['results']) + len(source['baseline']['results']),
            'unique_rows': len(rows), 'summary': groups,
        })
    except BaseException:
        artifacts.finish_output(ROOT, output, 'failed')
        raise
    print(json.dumps({'output': str(output.relative_to(ROOT)), 'summary': groups}, ensure_ascii=False))


if __name__ == '__main__':
    main()
