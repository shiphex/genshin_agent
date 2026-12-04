"""Build traceable embedding inputs from a V2 parent without changing corpus text."""
from dataclasses import dataclass
import hashlib
import re

if __package__:
    from . import corpus_schema as schema
else:
    import corpus_schema as schema


@dataclass(frozen=True)
class _Unit:
    source: dict
    speaker: str | None
    speech: bool
    start: int
    body_start: int
    end: int
    group_end: bool


def _layout(row):
    """Use the corpus renderer for every prefix, including choice and empty-speaker labels."""
    units = []
    text = row['text']
    for field in ('turns', 'sections'):
        for group in row['content'][field]:
            choice = group.get('kind') == 'choice'
            members = group['options'] if choice else [group]
            for i, member in enumerate(members):
                body = {'turns': [], 'sections': []}
                body[field] = [dict(group, options=[member]) if choice else member]
                piece = schema.render_text(body)
                start = units[-1].end + 2 if units else 0
                end = start + len(piece)
                body_start = end - len(member['text'])
                if (text[start:end] != piece or text[body_start:end] != member['text']
                        or (units and text[start - 2:start] != '\n\n')):
                    raise ValueError('parent text differs from structured source units')
                units.append(_Unit(member, group.get('speaker'), group.get('kind') == 'speech',
                                   start, body_start, end, i == len(members) - 1))
    if not units or units[-1].end != len(text):
        raise ValueError('missing structured text or extra parent characters')
    return units


def _span(start, end):
    return {'start': start, 'end': end}


def _slices(row, units, start, end, input_start):
    result = []
    for unit in units:
        left, right = max(unit.body_start, start), min(unit.end, end)
        if left >= right:
            continue
        # Source spans address raw fields. Child offsets address text after clean_markup.
        result.append({'file': row['source']['file'], 'pointer': unit.source['pointer'],
                       'span': dict(unit.source['span']), 'span_kind': 'source_unit',
                       'unit_text_span': _span(left - unit.body_start, right - unit.body_start),
                       'parent_span': _span(left, right),
                       'input_span': _span(input_start + left - start, input_start + right - start),
                       'speaker': unit.speaker})
    return result


def _encode(tokenizer, text, limit=None, offsets=False):
    kwargs = {'add_special_tokens': True, 'padding': False, 'truncation': limit is not None,
              'return_offsets_mapping': offsets, 'verbose': False}
    if limit is not None:
        kwargs['max_length'] = limit
    return tokenizer(text, **kwargs)


def _encoded_body(offsets, body_start):
    """Union of retained token offsets in the parent body; keep gaps from normalization."""
    result = []
    for left, right in offsets:
        if right <= max(left, body_start):
            continue
        left, right = max(left - body_start, 0), right - body_start
        if result and left <= result[-1]['end']:
            result[-1]['end'] = max(result[-1]['end'], right)
        else:
            result.append(_span(left, right))
    return result


def _prefix(row, unit, start):
    label = ''
    repeated = []
    header = row['title'] + '\n'
    if unit.speech and unit.body_start < start < unit.end:
        label = row['text'][unit.start:unit.body_start]
        repeated.append({'kind': 'speaker', 'synthetic': True, 'text': label,
                         'speaker': unit.speaker, 'input_span': _span(len(header), len(header) + len(label)),
                         'from_parent_span': _span(unit.start, unit.body_start)})
    return header + label, repeated


_PARAGRAPH_END = re.compile(r'(?:\r\n|\r|\n)(?:[ \t]*(?:\r\n|\r|\n))*')
_SENTENCE_END = re.compile(r'''[。！？!?…]+[」』”’）)"']*|\.(?=\s|$)''')


def _split_end(row, units, index, start, prefix, tokenizer, limit):
    unit = units[index]
    text = row['text']
    lengths = {}

    def fits(end):
        if end not in lengths:
            lengths[end] = len(_encode(tokenizer, prefix + text[start:end])['input_ids'])
        return lengths[end] <= limit

    def last_fitting(ends):
        best = None
        for end in ends:
            if not fits(end):
                break
            best = end
        return best

    # Keep entire turns (including their options) or sections whenever possible.
    end = last_fitting(u.end for u in units[index:] if u.group_end)
    reason = 'structured_unit'
    if end is None and not unit.group_end:
        end = last_fitting(u.end for u in units[index:])
        reason = 'choice_option'
    if end is not None:
        if end < len(text):
            # Preserve as much of the inter-unit separator as the previous child can carry.
            end = last_fitting((end + 1, end + 2)) or end
        return end, reason

    # Oversize unit. Obtain a candidate budget from the actual truncated input.
    # Re-encoding a prefix can change WordPiece segmentation at its final word.
    minimum = max(start + 1, unit.body_start + 1)
    truncated = _encode(tokenizer, prefix + text[start:unit.end], limit, offsets=True)
    offsets = truncated['offset_mapping']
    stops = sorted({start + right - len(prefix) for left, right in offsets
                    if right > left and right > len(prefix)}, reverse=True)
    stop = next((end for end in stops if end >= minimum and fits(end)), None)
    if stop is None:
        if not fits(minimum):
            if start < unit.start:
                separator_end = last_fitting(range(start + 1, unit.start + 1))
                if separator_end is not None:
                    return separator_end, 'inter_unit_separator'
            raise ValueError(f"{row['id']}: title and required label leave no room for source text")
        stop = minimum
    for pattern, reason in ((_PARAGRAPH_END, 'paragraph'), (_SENTENCE_END, 'sentence')):
        matches = pattern.finditer(text, max(start, unit.body_start), unit.end)
        boundaries = []
        for match in matches:
            if match.end() > stop:
                break
            boundaries.append(match.end())
        best = next((end for end in reversed(boundaries) if fits(end)), None)
        if best is not None:
            return best, reason
    return stop, 'token_offset'


def make_children(row, tokenizer, variant='e2', max_tokens=None):
    """Return zero-based children; input offsets include the title, newline and any repeated label."""
    if max_tokens is None:
        max_tokens = 256 if variant == 'e3' else 512
    if variant not in ('e1', 'e2', 'e3') or type(max_tokens) is not int or max_tokens <= 0:
        raise ValueError('expected e1/e2/e3 and a positive integer token limit')
    if getattr(tokenizer, 'truncation_side', 'right') != 'right':
        raise ValueError('embedding tokenizer requires right truncation')
    units = _layout(row)
    text = row['text']
    header = row['title'] + '\n'
    original_tokens = len(_encode(tokenizer, header + text)['input_ids'])
    split = variant in ('e2', 'e3') and original_tokens > max_tokens
    children = []
    start = index = 0
    while start < len(text):
        while units[index].end <= start:
            index += 1
        prefix, repeated = _prefix(row, units[index], start)
        if split:
            end, reason = _split_end(row, units, index, start, prefix, tokenizer, max_tokens)
        else:
            end, reason = len(text), 'whole_parent'
        input_text = prefix + text[start:end]
        original = len(_encode(tokenizer, input_text)['input_ids']) if split else original_tokens
        encoded_ranges = None
        truncated = variant == 'e1' and original > max_tokens
        tokens = original
        if variant == 'e1':
            encoded = _encode(tokenizer, input_text, max_tokens, offsets=True)
            tokens = len(encoded['input_ids'])
            encoded_ranges = _encoded_body(encoded['offset_mapping'], len(prefix))
            if truncated:
                reason = 'intentional_truncation'
                if not any(r['start'] < u.end and u.body_start < r['end']
                           for r in encoded_ranges for u in units):
                    raise ValueError(f"{row['id']}: truncated title and label leave no source text token")
        if tokens > max_tokens:
            raise ValueError(f"{row['id']}: encoded child exceeds token limit")
        ordinal = len(children)
        identity = [row['id'], variant, max_tokens, ordinal, start, end, input_text]
        digest = hashlib.sha256(schema.canonical(identity).encode('utf-8')).hexdigest()
        child = {'parent_id': row['id'], 'child_id': f'{variant}-{digest[:24]}', 'ordinal': ordinal,
                 'input_text': input_text, 'tokens': tokens, 'original_tokens': original,
                 'parent_ranges': [dict(start=start, end=end, input_start=len(prefix), input_end=len(input_text))],
                 'source_slices': _slices(row, units, start, end, len(prefix)),
                 'split_reason': reason, 'repeated_prefixes': repeated, 'intentional_truncation': truncated}
        if encoded_ranges is not None:
            child['encoded_body_ranges'] = encoded_ranges
        children.append(child)
        start = end
    return children


def audit_children(row, children):
    """Check an ordered lossless partition and its child-to-cleaned-unit source mapping."""
    units = _layout(row)
    cursor = index = slice_count = 0
    for ordinal, child in enumerate(children):
        if child['parent_id'] != row['id'] or child['ordinal'] != ordinal or len(child['parent_ranges']) != 1:
            raise ValueError('child parent, ordering or range count mismatch')
        rng, = child['parent_ranges']
        start, end = rng['start'], rng['end']
        if start != cursor or not start < end <= len(row['text']):
            raise ValueError('child ranges omit, duplicate or exceed parent text')
        while units[index].end <= start:
            index += 1
        prefix, repeated = _prefix(row, units[index], start)
        input_text = child['input_text']
        if (rng['input_start'] != len(prefix) or rng['input_end'] != len(input_text)
                or child['repeated_prefixes'] != repeated
                or input_text != prefix + row['text'][start:end]):
            raise ValueError('input text or repeated prefix differs from parent range')
        expected = _slices(row, units, start, end, len(prefix))
        if child['source_slices'] != expected:
            raise ValueError('child source offsets or locator differ from structured units')
        included = (unit for unit in units if start < unit.end and unit.body_start < end)
        for source, unit in zip(expected, included, strict=True):
            child_span, unit_span = source['input_span'], source['unit_text_span']
            if (input_text[child_span['start']:child_span['end']]
                    != unit.source['text'][unit_span['start']:unit_span['end']]):
                raise ValueError('child source slice differs from cleaned unit text')
        cursor = end
        slice_count += len(expected)
    if cursor != len(row['text']):
        raise ValueError('children omit parent tail')
    return {'ok': True, 'children': len(children), 'parent_characters': cursor, 'source_slices': slice_count}
