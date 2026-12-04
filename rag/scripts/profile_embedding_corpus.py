"""Profile local RAG corpora without truncation, embedding inference or network access."""
import argparse
from collections import Counter, defaultdict
import importlib.metadata
import hashlib
import json
import math
from pathlib import Path
import platform
import sys
import unicodedata

try:
    from . import artifact_catalog as artifacts
    from . import corpus_schema as schema
    from .prepare_embedding_model import DEFAULT_MODEL, file_info, verify_model
except ImportError:
    import artifact_catalog as artifacts
    import corpus_schema as schema
    from prepare_embedding_model import DEFAULT_MODEL, file_info, verify_model

PROJECT = artifacts.PROJECT
DEFAULT_CORPUS = PROJECT / 'rag/data/outputs/corpus/r002/corpus.jsonl'
DEFAULT_BM25 = PROJECT / 'rag/data/outputs/bm25/r009/run_manifest.json'
CHAR_BINS = [(0, 0), (1, 128), (129, 256), (257, 512), (513, 800), (801, 1024), (1025, None)]


def compact(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + '\n', encoding='utf-8')


def write_jsonl(path, values):
    with path.open('w', encoding='utf-8', newline='\n') as stream:
        for value in values:
            stream.write(compact(value) + '\n')


def distribution(values, chars=False):
    ordered = sorted(values)
    n = len(ordered)
    result = {'count': n, 'total': sum(ordered), 'mean': sum(ordered) / n if n else None}
    for label, percentile in [('p50', .5), ('p90', .9), ('p95', .95), ('p99', .99), ('max', 1)]:
        result[label] = ordered[math.ceil(percentile * n) - 1] if n else None
    if chars:
        result['bins'] = {f'{low}-{high if high is not None else "+"}':
                          sum(low <= x and (high is None or x <= high) for x in ordered)
                          for low, high in CHAR_BINS}
    else:
        result['exceeds'] = {str(limit): {'count': sum(x > limit for x in ordered),
                            'ratio': sum(x > limit for x in ordered) / n if n else None}
                            for limit in (256, 512)}
    return result


def read_corpus(path):
    rows, ids = [], set()
    with path.open(encoding='utf-8') as stream:
        for number, line in enumerate(stream, 1):
            if not line.strip():
                raise ValueError(f'{path}:{number}: blank corpus row')
            row = json.loads(line)
            if not isinstance(row, dict) or any(not isinstance(row.get(k), str) for k in ('id', 'text', 'title')):
                raise ValueError(f'{path}:{number}: id/title/text must be strings')
            if not row['id'] or row['id'] in ids:
                raise ValueError(f'{path}:{number}: empty or duplicate chunk ID')
            info = schema.source_info(row)
            if not isinstance(info.get('file'), str) or not info['file']:
                raise ValueError(f'{path}:{number}: missing source file')
            if schema.version(row) == 2 and not isinstance(row.get('metadata'), dict):
                raise ValueError(f'{path}:{number}: missing V2 metadata')
            ids.add(row['id'])
            rows.append(row)
    if not rows:
        raise ValueError('corpus must be nonempty')
    return rows


def profile(rows, tokenizer):
    details = []
    overhead = tokenizer.num_special_tokens_to_add(pair=False)
    for start in range(0, len(rows), 128):
        batch = rows[start:start + 128]
        texts = [s for row in batch for s in (row['text'], row['title'] + '\n' + row['text'])]
        encoded = tokenizer(texts, add_special_tokens=False, truncation=False, padding=False,
                            return_attention_mask=False, return_token_type_ids=False, verbose=False)['input_ids']
        for i, row in enumerate(batch):
            meta = row.get('metadata', {})
            detail = {'id': row['id'], 'source': schema.source_info(row),
                      'locations': list(schema.iter_locations(row)),
                      'source_family': meta.get('source_family') or row.get('type') or 'unknown',
                      'knowledge_type': row.get('knowledge_type') or 'unknown',
                      'source_version': meta.get('source_version') or 'unknown'}
            for field, offset in [('text', 0), ('index_text', 1)]:
                text = texts[i * 2 + offset]
                tokens = len(encoded[i * 2 + offset])
                detail[field] = {'characters': len(text), 'utf8_bytes': len(text.encode('utf-8')),
                                 'tokens': tokens, 'tokens_with_special': tokens + overhead}
            # Structured content repeats the body: report separately, do not count as default metadata.
            payload = {k: v for k, v in row.items() if k not in {'text', 'title', 'content'}}
            detail['metadata_bytes'] = len(compact(payload).encode('utf-8'))
            detail['structured_content_bytes'] = len(compact(row['content']).encode('utf-8')) if 'content' in row else 0
            details.append(detail)
    return details


def summarize(details):
    summary = {'chunks': len(details), 'source_files': len({d['source']['file'] for d in details})}
    for field in ('text', 'index_text'):
        summary[field] = {metric: distribution([d[field][metric] for d in details], metric == 'characters')
                          for metric in ('characters', 'tokens', 'tokens_with_special')}
        summary[field]['utf8_bytes'] = sum(d[field]['utf8_bytes'] for d in details)
    summary['metadata_bytes'] = sum(d['metadata_bytes'] for d in details)
    summary['structured_content_bytes'] = sum(d['structured_content_bytes'] for d in details)
    return summary


def grouped(details):
    result = {}
    for dimension in ('source_family', 'knowledge_type', 'source_version'):
        groups = defaultdict(list)
        for detail in details:
            groups[str(detail[dimension])].append(detail)
        result[dimension] = {name: summarize(group) for name, group in sorted(groups.items())}
    return result


def duplicates(rows):
    summaries, groups = {}, []
    for field in ('text', 'index_text'):
        summaries[field] = {}
        for mode in ('exact', 'normalized'):
            buckets = defaultdict(list)
            for row in rows:
                value = row['text'] if field == 'text' else row['title'] + '\n' + row['text']
                key = value if mode == 'exact' else ' '.join(unicodedata.normalize('NFC', value).split())
                buckets[key].append((row, len(value.encode('utf-8'))))
            redundant = len(rows) - len(buckets)
            saving = sum(sum(size for _, size in group[1:]) for group in buckets.values())
            summaries[field][mode] = {'unique_texts': len(buckets), 'redundant_chunks': redundant,
                                      'redundancy_ratio': redundant / len(rows),
                                      'duplicate_groups': sum(len(group) > 1 for group in buckets.values()),
                                      'potential_saved_text_bytes': saving}
            for key, members in buckets.items():
                if len(members) > 1:
                    groups.append({'field': field, 'mode': mode,
                                   'text_sha256': hashlib.sha256(key.encode('utf-8')).hexdigest(),
                                   'members': [{'id': row['id'], 'source': schema.source_info(row)} for row, _ in members]})
    return summaries, groups


def raw_statistics(root, rows):
    files = sorted(p for p in root.rglob('*') if p.is_file())
    if not (root / 'pages').is_dir() or not (root / 'parsed').is_dir():
        raise ValueError('raw root must contain pages/ and parsed/')
    page_ids, missing = set(), 0
    page_files = sorted((root / 'pages').glob('*.json'))
    for path in page_files:
        document = json.loads(path.read_text(encoding='utf-8'))
        pages = document.get('query', {}).get('pages', {})
        for page in pages.values():
            page_id = page.get('pageid')
            if isinstance(page_id, int) and page_id > 0:
                page_ids.add(page_id)
            else:
                missing += 1
    parsed = list((root / 'parsed').rglob('*.json'))
    result = {'snapshot': root.name, 'all_files': len(files), 'page_files': len(page_files),
              'unique_page_ids': len(page_ids), 'pages_without_valid_id': missing,
              'parsed_files': len(parsed), 'contributing_source_files': len({schema.source_info(r)['file'] for r in rows})}
    checked = {}
    for row in rows:
        info = schema.source_info(row)
        if info.get('snapshot') and info['snapshot'] != root.name:
            raise ValueError('corpus/raw snapshot mismatch')
        path = (root / info['file']).resolve()
        if not path.is_relative_to(root.resolve()) or not path.is_file():
            raise ValueError('corpus source missing or outside raw snapshot')
        if info.get('file_sha256'):
            if path not in checked:
                checked[path] = file_info(path)['sha256']
            if checked[path] != info['file_sha256']:
                raise ValueError('corpus/raw source fingerprint mismatch: ' + info['file'])
    return result, files


def capacity(summary, duplicate_summary, dimensions, multipliers=(1, 2, 5, 10), overheads=(0, .5, 1), replicas=1):
    unique = duplicate_summary['index_text']['exact']['unique_texts']
    result = []
    for factor in multipliers:
        n = math.ceil(summary['chunks'] * factor)
        payload = math.ceil((summary['index_text']['utf8_bytes'] + summary['metadata_bytes']) * factor)
        for precision, size in [('float32', 4), ('float16', 2)]:
            vector = n * dimensions * size
            result.append({'growth_multiplier': factor, 'chunks': n, 'precision': precision,
                           'vector_bytes': vector, 'text_and_metadata_bytes': payload,
                           'exact_shared_vector_bytes': math.ceil(unique * factor) * dimensions * size,
                           'replicas': replicas,
                           'total_bytes_by_vector_overhead_ratio': {
                               str(ratio): replicas * (vector + math.ceil(vector * ratio) + payload)
                               for ratio in overheads}})
    return result


def render_report(summary):
    main, raw = summary['primary'], summary['raw']
    lines = ['# RAG Embedding 语料统计与容量估算', '',
             f"主要语料：{main['chunks']:,} 块；对照基线：{summary['baseline']['chunks']:,} 块。",
             'Token 使用本地 BGE-small-zh-v1.5 Tokenizer；不截断、不 padding、不加查询指令。',
             '正文与 title + 换行 + text 分列；适配性以包含特殊 token 的索引文本为准。分位数采用 nearest-rank。', '',
             '## 原始文档与数据身份', '',
             '| 统计项 | 数量 |', '| --- | ---: |',
             *[f'| {label} | {raw[key]:,} |' for label, key in [
                 ('快照全部文件', 'all_files'), ('原始页面文件', 'page_files'), ('按 page ID 去重页面', 'unique_page_ids'),
                 ('无有效 page ID 的条目', 'pages_without_valid_id'), ('parsed 文件（构建扫描口径）', 'parsed_files'),
                 ('贡献语料的来源文件', 'contributing_source_files')]], '',
             f"模型 revision：`{summary['model']['revision']}`；维度 {summary['model']['dimensions']}，输入上限 {summary['model']['max_tokens']}。",
             '原始文件含页面、解析结果及元数据，不能直接当作不同文档相加。旧基线的原始快照已不在本地。', '',
             '## 长度与模型适配性', '',
             '| 语料／文本／长度口径 | 均值 | P50 | P90 | P95 | P99 | Max | >256 数量／比例 | >512 数量／比例 |',
             '| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |']
    for name in ('primary', 'baseline'):
        for field in ('text', 'index_text'):
            for metric in ('characters', 'tokens', 'tokens_with_special'):
                d = summary[name][field][metric]
                values = ' | '.join(str(d[k]) for k in ('p50', 'p90', 'p95', 'p99', 'max'))
                exceeds = ['—', '—'] if metric == 'characters' else [
                    f"{d['exceeds'][str(n)]['count']:,} / {d['exceeds'][str(n)]['ratio']:.2%}" for n in (256, 512)]
                lines.append(f"| {name}/{field}/{metric} | {d['mean']:.2f} | {values} | {' | '.join(exceeds)} |")
    lines += ['', '字符分桶（正文与索引文本）：', '', '| 语料／文本 | 0 | 1–128 | 129–256 | 257–512 | 513–800 | 801–1024 | 1025+ |',
              '| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |']
    for name in ('primary', 'baseline'):
        for field in ('text', 'index_text'):
            bins = summary[name][field]['characters']['bins']
            lines.append(f"| {name}/{field} | " + ' | '.join(str(v) for v in bins.values()) + ' |')
    limit = summary['model']['max_tokens']
    # The official BGE limit is validated as 512 in main; counts therefore match the threshold table.
    truncated = main['index_text']['tokens_with_special']['exceeds'][str(limit)]
    lines += ['', f"按 {limit} token 输入预算，当前索引文本有 {truncated['count']:,} 块（{truncated['ratio']:.2%}）超限。",
              '本报告保留完整长度；若后续直接启用截断，这些块会损失内容，需先评估按 token 重切或分段编码。', '',
              '## 类型与版本标签分布', '']
    for dimension, groups in summary['groups'].items():
        lines += [f'### {dimension}', '', '| 分类 | 块数 | 字符均值 | Token P50 | P90 | P95 | P99 | Max | >256 | >512 |',
                  '| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |']
        for name, group in groups.items():
            d = group['index_text']['tokens_with_special']
            values = ' | '.join(str(d[k]) for k in ('p50', 'p90', 'p95', 'p99', 'max'))
            lines.append(f"| {name.replace('|', '/')} | {group['chunks']} | {group['index_text']['characters']['mean']:.2f} | {values} | "
                         f"{d['exceeds']['256']['ratio']:.2%} | {d['exceeds']['512']['ratio']:.2%} |")
        lines.append('')
    lines += ['## 文本重复', '', '| 语料／文本／口径 | 唯一文本 | 重复组 | 冗余块 | 冗余率 | 潜在节省文本字节 |',
              '| --- | ---: | ---: | ---: | ---: | ---: |']
    for name in ('primary', 'baseline'):
        for field, modes in summary[name]['duplicates'].items():
            for mode, d in modes.items():
                lines.append(f"| {name}/{field}/{mode} | {d['unique_texts']} | {d['duplicate_groups']} | {d['redundant_chunks']} | "
                             f"{d['redundancy_ratio']:.2%} | {d['potential_saved_text_bytes']} |")
    lines += ['', 'normalized 为 NFC＋空白折叠。冗余率=(总块数−唯一文本数)/总块数；不含语义近重复。',
              '重复不代表来源可删除；只有完整索引文本完全相同的块可作为共享向量的理论场景，出处仍须保留。', '',
              '## 增长与容量场景', '',
              '历史增长：无法实测，目前只有一份原始快照。基线与 V2 的块数差属于构建／格式差异，不是游戏版本增长。',
              'source_version 是来源标签，不是历史快照；以下增长倍率是假设，平均文本和元数据大小保持不变。',
              '容量=副本数×[原始向量×(1+额外开销率)+索引文本+元数据]。1 MiB=1,048,576 字节。',
              '元数据为除 text/title/content 外字段的紧凑 JSON；content 内结构化正文另列，不计默认负载。',
              f"当前索引文本 {main['index_text']['utf8_bytes']:,} B；元数据 {main['metadata_bytes']:,} B；"
              f"结构化正文副本 {main['structured_content_bytes']:,} B；语料文件 {main['file_bytes']:,} B。",
              f"模型文件 {summary['model']['file_bytes']:,} B，单列，不随语料增长倍率放大。", '',
              '| 增长倍率 | 块数 | 精度 | 原始向量 MiB | 共享相同文本向量 MiB | 文本＋元数据 MiB | 假设额外开销 → 合计 MiB |',
              '| --- | ---: | --- | ---: | ---: | ---: | --- |']
    for d in summary['capacity']:
        totals = '；'.join(f'{float(k):.0%}: {v / 1048576:.2f}' for k, v in d['total_bytes_by_vector_overhead_ratio'].items())
        lines.append(f"| {d['growth_multiplier']}× | {d['chunks']} | {d['precision']} | {d['vector_bytes']/1048576:.2f} | "
                     f"{d['exact_shared_vector_bytes']/1048576:.2f} | {d['text_and_metadata_bytes']/1048576:.2f} | {totals} |")
    lines += ['', '额外开销率仅用于敏感性分析，不是数据库实测；精度支持、索引图、ID映射、过滤索引、WAL、缓存及内存驻留策略需选库后验证。',
              '默认副本数1；模型推理内存、构建峰值和查询资源不在这些容量数值中。未生成向量或安装向量库。', '',
              '## 明细与复核', '',
              '`primary-lengths.jsonl`、`baseline-lengths.jsonl` 保存逐块长度和来源；`duplicates.jsonl` 保存重复组。',
              '`summary.json` 保存全部分组分布、超限比例与字节数；`run_manifest.json` 封存输入及执行源码指纹。', '']
    return '\n'.join(lines)


def positive(value):
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError('must be positive and finite')
    return number


def nonnegative(value):
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise argparse.ArgumentTypeError('must be nonnegative and finite')
    return number


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--corpus', type=Path, default=DEFAULT_CORPUS)
    parser.add_argument('--baseline-corpus', type=Path, default=artifacts.dataset_path(PROJECT, 'full_corpus'))
    parser.add_argument('--raw-root', type=Path, default=PROJECT / artifacts.load_catalog()['raw_input']['path'])
    parser.add_argument('--model-dir', type=Path, default=DEFAULT_MODEL)
    parser.add_argument('--output-dir', type=Path)
    parser.add_argument('--growth-multipliers', type=positive, nargs='+', default=[1, 2, 5, 10])
    parser.add_argument('--vector-overheads', type=nonnegative, nargs='+', default=[0, .5, 1])
    parser.add_argument('--replicas', type=int, default=1)
    args = parser.parse_args(argv)
    if args.replicas < 1:
        parser.error('--replicas must be positive')
    output = artifacts.reserve_output(PROJECT, 'embedding_profile', args.output_dir)
    try:
        model_manifest = verify_model(args.model_dir)
        config = json.loads((args.model_dir / 'config.json').read_text(encoding='utf-8'))
        token_config = json.loads((args.model_dir / 'tokenizer_config.json').read_text(encoding='utf-8'))
        if config['max_position_embeddings'] != 512 or token_config['model_max_length'] != 512:
            raise ValueError('expected official BGE 512-token configuration')
        primary, baseline = read_corpus(args.corpus), read_corpus(args.baseline_corpus)
        extra_inputs = []
        if args.corpus.resolve() == DEFAULT_CORPUS.resolve():
            manifest = json.loads(DEFAULT_BM25.read_text(encoding='utf-8'))
            expected = next(d for d in manifest['inputs'] if d['path'] == args.corpus.resolve().relative_to(PROJECT).as_posix())
            if file_info(args.corpus) != {k: expected[k] for k in ('bytes', 'sha256')} or len(primary) != 23254:
                raise ValueError('BM25 corpus fingerprint/count mismatch')
            extra_inputs.append(DEFAULT_BM25)
        if args.baseline_corpus.resolve() == artifacts.dataset_path(PROJECT, 'full_corpus').resolve():
            catalog = artifacts.load_catalog()
            artifacts.verify_files(PROJECT, [catalog['datasets']['full_corpus']['path']])
            if len(baseline) != catalog['datasets']['full_corpus']['rows']:
                raise ValueError('baseline row count mismatch')
        raw, raw_files = raw_statistics(args.raw_root, primary)
        model_files = [args.model_dir / name for name in model_manifest['files']]
        paths = [args.corpus, args.baseline_corpus, PROJECT / 'rag/catalog.json',
                 PROJECT / 'pyproject.toml', PROJECT / 'uv.lock', Path(__file__),
                 Path(artifacts.__file__), Path(schema.__file__),
                 Path(__file__).with_name('prepare_embedding_model.py'),
                 args.model_dir / 'model_manifest.json', *model_files, *extra_inputs, *raw_files]
        parameters = {k: str(v) if isinstance(v, Path) else v for k, v in vars(args).items()}
        artifacts.seal_inputs(PROJECT, output, paths, parameters)
        from transformers import AutoTokenizer
        tokenizer = AutoTokenizer.from_pretrained(str(args.model_dir), local_files_only=True, trust_remote_code=False)
        summary = {'schema_version': 1, 'raw': raw,
                   'model': {'repository': model_manifest['repository'], 'revision': model_manifest['revision'],
                             'dimensions': config['hidden_size'], 'max_tokens': token_config['model_max_length'],
                             'special_tokens': tokenizer.num_special_tokens_to_add(pair=False),
                             'file_bytes': sum(d['bytes'] for d in model_manifest['files'].values()),
                             'tokenizer_class': type(tokenizer).__name__},
                   'environment': {'python': platform.python_version(),
                                   **{name: importlib.metadata.version(name) for name in
                                      ('transformers', 'tokenizers', 'huggingface-hub')}},
                   'historical_growth': {'status': 'unavailable', 'reason': 'only one raw snapshot available'}}
        duplicate_groups = []
        for name, rows, path in [('primary', primary, args.corpus), ('baseline', baseline, args.baseline_corpus)]:
            details = profile(rows, tokenizer)
            summary[name] = summarize(details)
            summary[name].update(file_bytes=path.stat().st_size, input=file_info(path))
            summary[name]['duplicates'], groups = duplicates(rows)
            duplicate_groups.extend(dict(dataset=name, **group) for group in groups)
            write_jsonl(output / f'{name}-lengths.jsonl', details)
            if name == 'primary':
                summary['groups'] = grouped(details)
            else:
                summary['baseline_groups'] = grouped(details)
        summary['capacity'] = capacity(summary['primary'], summary['primary']['duplicates'], config['hidden_size'],
                                       args.growth_multipliers, args.vector_overheads, args.replicas)
        write_jsonl(output / 'duplicates.jsonl', duplicate_groups)
        write_json(output / 'summary.json', summary)
        (output / 'report.md').write_text(render_report(summary), encoding='utf-8', newline='\n')
        outputs = {p.name: file_info(p) for p in output.iterdir() if p.is_file() and p.name != 'run_manifest.json'}
        artifacts.finish_output(PROJECT, output, 'completed', {'outputs': outputs, 'environment': summary['environment']})
        print(str(output))
        return 0
    except KeyboardInterrupt:
        artifacts.finish_output(PROJECT, output, 'interrupted')
        raise
    except Exception as error:
        artifacts.finish_output(PROJECT, output, 'failed', {'error': str(error)})
        print(f'{type(error).__name__}: {error}\nRun: {output}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
