"""Extract versioned terms and evidenced alias candidates from admitted V2 data."""
from collections import Counter, defaultdict
from copy import deepcopy
import hashlib
from pathlib import Path
import re

try:
    from .bm25 import Tokenizer, digest
except ImportError:
    from bm25 import Tokenizer, digest

RULES = 'lexicon-v2'
NAME_FIELDS = {'名称', '全名', '称号', '昵称/外号'}
MARKERS = re.compile(r'又名|别名|原名|化名|别称|人称|称为|称作|名字|名叫|被称|也就是')
QUOTES = re.compile(r'[「『“《]([^「」『』“”《》\n]{2,24})[」』”》]')
PLACEHOLDERS = {'未知', '不明', '旁白', '玩家', '旅行者', '主角', '选项', '角色', '无', '名称', '未命名条目'}
CONTROLS = ['今天天气很好', '我们一起去看看吧', '这件事情还需要讨论', '他正在整理图书',
            '请先阅读说明再开始', '她在山间散步', '我想了解事情的经过', '这个问题需要更多证据',
            '大家准备明天出发', '这里有很多值得研究的故事']


def surface(value):
    return value.strip().strip('「」『』“”《》') if isinstance(value, str) else ''


def valid_name(value):
    return (isinstance(value, str) and bool(value) and value not in PLACEHOLDERS and 1 <= len(value) <= 32
            and re.fullmatch(r'[\u3400-\u9fffA-Za-z0-9·\-]+', value) is not None
            and not value.isdecimal())


def evidence(row, pointer=None, span=None, text=None):
    return {'file': row['source']['file'], 'file_sha256': row['source'].get('file_sha256'),
            'kind': row['source']['kind'], 'pointer': pointer, 'span': span,
            'text': text if text is not None else row['metadata']['entity']['name']}


def extraction_unit(rows):
    """IDs and snapshot labels change without changing extraction evidence."""
    return [{'title': r['title'], 'metadata': r['metadata'], 'knowledge_type': r['knowledge_type'],
             'content': r['content'], 'file_sha256': r['source'].get('file_sha256'),
             'source_kind': r['source']['kind']} for r in rows]


def extract_source(rows, tokenizer=None):
    terms, aliases, windows = [], [], []
    def add(value, origin, proof, count=1):
        term = surface(value)
        if valid_name(term):
            terms.append({'surface': term, 'origin': origin, 'evidence': proof, 'count': count})
    for row in rows:
        entity = surface(row['metadata']['entity']['name'])
        add(entity, 'entity', evidence(row))
        for field in ('chapter', 'act'):
            value = row['metadata']['context'].get(field)
            if value:
                add(value.split(' / ')[-1], 'context', evidence(row, text=value))
        blocks = []
        for section in row['content']['sections']:
            proof = evidence(row, section['pointer'], section.get('span'), section['text'])
            if section['field'] in NAME_FIELDS:
                add(section['text'], 'name_field', proof)
                name = surface(section['text'])
                if (section['field'] != '名称' and name != entity
                        and valid_name(name) and valid_name(entity)):
                    aliases.append({'left': name, 'right': entity,
                                    'kind': 'title' if section['field'] == '称号' else 'exact_alias',
                                    'entity': row['metadata']['entity']['type']+':'+entity,
                                    'scope': None, 'evidence': [proof]})
            elif section['field'] in {'所属', '出身'}:
                add(section['text'], 'context', proof)
            blocks.append((section['text'], proof))
        for turn in row['content']['turns']:
            if turn.get('speaker') and turn.get('kind') == 'speech' and not turn.get('quality_flags'):
                name = surface(turn['speaker'])
                if '的' not in name:
                    add(name, 'speaker', evidence(row, turn['row_pointer'], text=turn['speaker']))
            if turn.get('text'):
                blocks.append((turn['text'], evidence(row, turn['pointer'], turn.get('span'), turn['text'])))
            for option in turn.get('options', []):
                blocks.append((option['text'], evidence(row, option['pointer'], option.get('span'), option['text'])))
        for text, proof in blocks:
            # Count original text once per source location, not repeated chunk titles.
            if tokenizer is not None:
                body = [t for t in tokenizer(text) if 2 <= len(t) <= 12
                        and not tokenizer.jieba.FREQ.get(t, 0)]
                body.extend(m.group(1) for m in QUOTES.finditer(text))
                for term in sorted(set(body)):
                    add(term, 'body', proof, text.count(term))
            marker = MARKERS.search(text)
            if marker:
                start, end = max(0, marker.start()-220), min(len(text), marker.end()+420)
                short = {**proof, 'text': text[start:end], 'excerpt_offset': start}
                windows.append({'id': digest(short), 'evidence': short})
    # Repeated rendering of a source field must not inflate extraction counts.
    unique = {digest(t): t for t in terms}
    return {'terms': sorted(unique.values(), key=digest), 'aliases': aliases,
            'windows': sorted({w['id']: w for w in windows}.values(), key=lambda w: w['id'])}


def segmentation_check(term, proofs, tokenizer, cache_dir=None, changed=None):
    if tokenizer is None:
        return {'passed': True, 'tested': False}
    changed = changed or Tokenizer('jieba', cache_dir=cache_dir)
    # Reuse a private scratch tokenizer, restoring every changed prefix and total.
    # Jieba.add_word(freq>0) only changes these values; no del_word/global HMM state.
    engine = changed.jieba
    prefixes = [term[:i] for i in range(1, len(term)+1)]
    before = {prefix: engine.FREQ.get(prefix) for prefix in prefixes}
    total = engine.total
    frequency = engine.suggest_freq(term, tune=False)
    try:
        engine.add_word(term, frequency)
        controls_ok = all(tokenizer(s) == changed(s) for s in CONTROLS)
        contexts = [p['text'] for p in proofs if term in p['text']][:5]
        intact = all(term in changed(s) for s in contexts)
        return {'passed': controls_ok and intact, 'tested': True, 'controls': len(CONTROLS),
                'contexts': len(contexts), 'frequency': frequency}
    finally:
        engine.total = total
        for prefix, value in before.items():
            if value is None:
                engine.FREQ.pop(prefix, None)
            else:
                engine.FREQ[prefix] = value


def refresh(lexicon):
    by_surface = defaultdict(set)
    for relation in lexicon['aliases']:
        if (relation['status'] == 'rejected' or relation.get('scope')
                or (relation.get('model_generated') and relation['status'] != 'approved')):
            continue
        by_surface[relation['left']].add(relation['entity'])
        by_surface[relation['right']].add(relation['entity'])
    for relation in lexicon['aliases']:
        relation['ambiguous'] = any(len(by_surface[s]) > 1 for s in (relation['left'], relation['right']))
    lexicon['terms'] = sorted(c['surface'] for c in lexicon['candidates'] if c['status'] == 'approved')
    lexicon['structured_terms'] = sorted(c['surface'] for c in lexicon['candidates']
                                        if c['status'] == 'approved' and c['structured'])
    lexicon['effective_digest'] = digest({'terms': lexicon['terms'], 'aliases': lexicon['aliases']})
    return lexicon


def build_lexicon(rows, previous=None, *, detect_body=True, segmentation=True, cache_dir=None):
    if not rows or any(r.get('schema_version', 2) != 2 or 'content' not in r for r in rows):
        raise ValueError('lexicon generation requires nonempty structured V2 records')
    tokenizer = Tokenizer('jieba', cache_dir=cache_dir) if detect_body or segmentation else None
    settings = {'rules': RULES, 'detect_body': detect_body, 'segmentation': segmentation,
                'tokenizer': tokenizer.settings if tokenizer else None,
                'extractor_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
    grouped = defaultdict(list)
    for row in rows:
        grouped[row['source']['file']].append(row)
    old_sources = (previous or {}).get('sources', {})
    reusable = (previous or {}).get('extraction_settings') == settings
    sources, reused, changed, added = {}, 0, [], []
    for file, source_rows in sorted(grouped.items()):
        key = digest(extraction_unit(source_rows))
        old = old_sources.get(file)
        if reusable and old and old['content_sha256'] == key:
            sources[file] = deepcopy(old)
            reused += 1
        else:
            sources[file] = {'content_sha256': key, **extract_source(source_rows, tokenizer if detect_body else None)}
            (changed if old else added).append(file)
    grouped_terms, grouped_aliases, windows = defaultdict(list), defaultdict(list), {}
    for source in sources.values():
        for candidate in source['terms']:
            grouped_terms[candidate['surface']].append(candidate)
        for relation in source['aliases']:
            grouped_aliases[(relation['left'], relation['right'], relation['kind'], relation['entity'])].extend(relation['evidence'])
        windows.update({w['id']: w for w in source['windows']})
    previous_candidates = {c['id']: c for c in (previous or {}).get('candidates', [])}
    previous_aliases = {a['id']: a for a in (previous or {}).get('aliases', [])}
    changed_tokenizer = Tokenizer('jieba', cache_dir=cache_dir) if segmentation else None
    candidates = []
    for term, entries in sorted(grouped_terms.items()):
        proofs = sorted({digest(e['evidence']): e['evidence'] for e in entries}.values(), key=digest)
        structured = any(e['origin'] != 'body' for e in entries)
        tf = sum(e['count'] for e in entries)
        df = len({p['file'] for p in proofs})
        if not structured and (tf < 5 or df < 3):
            continue
        check = segmentation_check(term, proofs, tokenizer if segmentation else None, cache_dir, changed_tokenizer)
        candidate = {'surface': term, 'origins': sorted({e['origin'] for e in entries}),
                     'structured': structured, 'tf_evidence': tf, 'df_sources': df,
                     'evidence': proofs, 'segmentation': check,
                     'status': 'approved' if structured and check['passed'] else 'pending'}
        candidate['id'] = digest({'surface': term, 'evidence': proofs, 'settings': settings})
        old = previous_candidates.get(candidate['id'])
        if old and old.get('review') and (old['status'] != 'approved' or check['passed']):
            candidate.update(status=old['status'], review=old['review'])
        candidates.append(candidate)
    aliases = []
    for (left, right, kind, entity), proofs in sorted(grouped_aliases.items()):
        proofs = sorted({digest(p): p for p in proofs}.values(), key=digest)
        relation = {'left': left, 'right': right, 'kind': kind, 'entity': entity,
                    'scope': None, 'evidence': proofs, 'status': 'pending'}
        relation['id'] = digest(relation)
        old = previous_aliases.get(relation['id'])
        if old and old.get('review'):
            relation.update(status=old['status'], review=old['review'])
        aliases.append(relation)
    if previous:
        # Replay model proposals only while the exact source window still exists.
        for relation in previous.get('aliases', []):
            if relation.get('model_generated') and relation.get('window_id') in windows:
                aliases.append(deepcopy(relation))
    if segmentation:
        approved = [c for c in candidates if c['status'] == 'approved']
        combined = Tokenizer('jieba', [c['surface'] for c in approved], cache_dir)
        changed_controls = [s for s in CONTROLS if tokenizer(s) != combined(s)]
        if changed_controls:
            for candidate in approved:
                if any(candidate['surface'] in s for s in changed_controls):
                    candidate['status'] = 'pending'
                    candidate['segmentation'].update(passed=False, combined_control_conflict=True)
            combined = Tokenizer('jieba', [c['surface'] for c in candidates if c['status'] == 'approved'], cache_dir)
            if any(tokenizer(s) != combined(s) for s in CONTROLS):
                raise ValueError('combined dictionary changes ordinary control segmentation')
        for candidate in candidates:
            if candidate['status'] == 'approved':
                contexts = [p['text'] for p in candidate['evidence'] if candidate['surface'] in p['text']][:5]
                if not all(candidate['surface'] in combined(s) for s in contexts):
                    candidate['status'] = 'pending'
                    candidate['segmentation'].update(passed=False, combined_context_conflict=True)
    result = {'schema_version': 1, 'extraction_settings': settings, 'sources': sources,
                    'candidates': candidates, 'aliases': aliases,
                    'windows': sorted(windows.values(), key=lambda w: w['id']),
                    'delta': {'reused_sources': reused, 'changed_sources': changed, 'added_sources': added,
                              'deleted_sources': sorted(set(old_sources)-set(grouped))}}
    if previous and previous.get('model_extractions'):
        result['model_extractions'] = deepcopy(previous['model_extractions'])
        by_term = {c['surface']: c for c in candidates}
        for event in previous['model_extractions']:
            for term in event.get('terms', []):
                if term['window_id'] in windows and term['surface'] in by_term:
                    support = by_term[term['surface']].setdefault('local_support', [])
                    if term not in support:
                        support.append(deepcopy(term))
    return refresh(result)


def make_review_package(lexicon, limit=100):
    if type(limit) is not int or not 0 <= limit <= 100:
        raise ValueError('review limit must be between 0 and 100')
    aliases = [{'category': 'alias', **a} for a in lexicon['aliases'] if a['status'] == 'pending']
    terms = [{'category': 'term', **c} for c in lexicon['candidates'] if not c['structured'] and c['status'] == 'pending']
    # Prefer explicit aliases; body candidates sort by independent source count.
    structured = sorted((a for a in aliases if not a.get('model_generated')), key=lambda a: a['id'])
    generated = sorted((a for a in aliases if a.get('model_generated')), key=lambda a: a['id'])
    terms = sorted(terms, key=lambda c: (not bool(c.get('local_support')), -c['df_sources'], c['id']))
    preferred = structured[:60]+generated[:30]+terms[:10]
    seen = {i['id'] for i in preferred}
    items = preferred+[i for i in structured+generated+terms if i['id'] not in seen]
    short = [{**i, 'evidence': [{**p, 'text': p['text'][:500]} for p in i['evidence'][:2]]} for i in items[:limit]]
    payload = {'lexicon_sha256': digest(lexicon), 'items': short, 'limit': limit,
               'pending_total': len(items)}
    return {**payload, 'sha256': digest(payload)}


def import_review(lexicon, package, review):
    payload = {k: v for k, v in package.items() if k != 'sha256'}
    if (package['sha256'] != digest(payload) or package['lexicon_sha256'] != digest(lexicon)
            or review.get('package_sha256') != package['sha256'] or not review.get('reviewer')):
        raise ValueError('review package/evidence identity mismatch')
    allowed = {i['id']: i for i in package['items']}
    decisions = review.get('decisions')
    if not isinstance(decisions, list) or len({d['id'] for d in decisions}) != len(decisions):
        raise ValueError('invalid/duplicate review decisions')
    result = deepcopy(lexicon)
    lookup = {i['id']: i for i in [*result['aliases'], *result['candidates']]}
    for decision in decisions:
        if (decision['id'] not in allowed or decision.get('verdict') not in {'approve', 'reject', 'uncertain'}
                or not isinstance(decision.get('reason'), str) or not decision['reason'].strip()):
            raise ValueError('invalid or invented review decision')
        item = lookup[decision['id']]
        if decision['verdict'] == 'approve' and 'segmentation' in item and not item['segmentation']['passed']:
            raise ValueError('cannot enable a term that failed segmentation tests')
        item['status'] = {'approve': 'approved', 'reject': 'rejected', 'uncertain': 'pending'}[decision['verdict']]
        item['review'] = {'reviewer': review['reviewer'], 'package_sha256': package['sha256'], **decision}
    result['review_import'] = {'sha256': digest(review), 'reviewer': review['reviewer']}
    return refresh(result)
