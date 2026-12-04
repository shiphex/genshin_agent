"""Embedding-only child boundaries, input offsets and structured source provenance."""
from copy import deepcopy
import unittest

from rag.scripts.corpus_schema import render_text
from rag.scripts.embedding_chunking import audit_children, make_children


class CharacterTokenizer:
    truncation_side = 'right'

    def __init__(self, skip_spaces=False):
        self.skip_spaces = skip_spaces

    def __call__(self, text, *, add_special_tokens=True, truncation=False, max_length=None,
                 return_offsets_mapping=False, **kwargs):
        offsets = [(i, i + 1) for i, char in enumerate(text)
                   if not (self.skip_spaces and char.isspace())]
        if truncation:
            offsets = offsets[:max_length - (2 if add_special_tokens else 0)]
        if add_special_tokens:
            offsets = [(0, 0), *offsets, (0, 0)]
        result = {'input_ids': list(range(len(offsets)))}
        if return_offsets_mapping:
            result['offset_mapping'] = offsets
        return result


def location(text, pointer='/卷/一', offset=10):
    return {'text': text, 'pointer': pointer, 'span': {'start': offset, 'end': offset + len(text)}}


def section(text, pointer='/卷/一', field='段落'):
    return dict(location(text, pointer), field=field, heading_path=[])


def speech(speaker, text):
    return dict(location(text, '/对话/一'), kind='speech', speaker=speaker, options=[])


def record(*, turns=(), sections=(), title='题'):
    content = {'turns': turns, 'sections': sections}
    return {'id': 'p1', 'title': title, 'text': render_text(content),
            'source': {'file': 'parsed/a.json'}, 'content': content}


class EmbeddingChunkingTests(unittest.TestCase):
    def setUp(self):
        self.tok = CharacterTokenizer()

    def test_one_child_e1_and_e2_match_at_limit_including_specials(self):
        row = record(sections=[section('A😀')])
        for variant in ('e1', 'e2'):
            kids = make_children(row, self.tok, variant, max_tokens=6)
            self.assertEqual(len(kids), 1)
            child = kids[0]
            self.assertEqual(child['input_text'], '题\nA😀')
            self.assertEqual((child['tokens'], child['original_tokens']), (6, 6))
            self.assertEqual(child['parent_ranges'], [dict(start=0, end=2, input_start=2, input_end=4)])
            self.assertTrue(audit_children(row, kids)['ok'])

    def test_e1_uses_actual_truncated_offsets_excluding_title_specials_and_gaps(self):
        row = record(sections=[section(' 一 二 三 四')])
        child, = make_children(row, CharacterTokenizer(skip_spaces=True), 'e1', 5)
        self.assertEqual(child['input_text'], row['title'] + '\n' + row['text'])
        self.assertEqual((child['tokens'], child['original_tokens']), (5, 7))
        self.assertTrue(child['intentional_truncation'])
        self.assertEqual(child['encoded_body_ranges'], [dict(start=1, end=2), dict(start=3, end=4)])
        self.assertTrue(audit_children(row, [child])['ok'])

    def test_greedy_complete_sections_preserve_separators_and_source_offsets(self):
        row = record(sections=[section('甲乙', '/a'), section('丙丁', '/b'), section('戊己', '/c')])
        kids = make_children(row, self.tok, 'e2', 12)
        self.assertEqual([k['input_text'] for k in kids], ['题\n甲乙\n\n丙丁\n\n', '题\n戊己'])
        self.assertEqual([s['pointer'] for s in kids[0]['source_slices']], ['/a', '/b'])
        self.assertEqual(kids[0]['source_slices'][1]['parent_span'], dict(start=4, end=6))
        self.assertEqual(kids[0]['source_slices'][1]['input_span'], dict(start=6, end=8))
        self.assertTrue(audit_children(row, kids)['ok'])

    def test_paragraph_then_sentence_then_token_offsets_and_speech_prefixes(self):
        original = '甲。乙！丙\n\n丁。戊己庚辛壬癸子丑寅卯辰巳午未😀  '
        row = record(turns=[speech('派蒙', original)])
        kids = make_children(row, self.tok, max_tokens=15)
        self.assertEqual(kids[0]['input_text'], '题\n派蒙：甲。乙！丙\n\n')
        self.assertEqual(kids[1]['input_text'], '题\n派蒙：丁。')
        self.assertTrue(all(k['input_text'].startswith('题\n派蒙：') for k in kids))
        self.assertEqual([bool(k['repeated_prefixes']) for k in kids], [False] + [True] * (len(kids) - 1))
        self.assertTrue(all(k['tokens'] <= 15 and k['tokens'] == k['original_tokens'] for k in kids))
        self.assertTrue(audit_children(row, kids)['ok'])
        slices = [s for k in kids for s in k['source_slices']]
        self.assertTrue(all(s['speaker'] == '派蒙' and s['file'] == 'parsed/a.json' for s in slices))
        self.assertTrue(all(s['span'] == dict(start=10, end=10 + len(original)) and
                            s['span_kind'] == 'source_unit' for s in slices))
        self.assertEqual([s['unit_text_span'] for s in slices],
                         [dict(start=s['parent_span']['start'] - 3, end=s['parent_span']['end'] - 3)
                          for s in slices])

    def test_cleaned_unit_has_distinct_raw_unit_and_display_subspan_coordinates(self):
        unit = section('甲&乙丙丁')
        unit['span']['end'] += len('&amp;') - len('&')
        row = record(sections=[unit])
        kids = make_children(row, self.tok, max_tokens=7)
        self.assertTrue(audit_children(row, kids)['ok'])
        second, = kids[1]['source_slices']
        self.assertEqual(second['span'], unit['span'])
        self.assertEqual(second['unit_text_span'], dict(start=3, end=5))

    def test_choice_group_kept_whole_when_it_fits_and_options_keep_individual_pointers(self):
        options = [location('是', '/opt/0'), location('否', '/opt/1')]
        choice = dict(kind='choice', options=options)
        row = record(turns=[speech('派蒙', '一' * 12), choice, speech('乙', '二' * 9)])
        limit = len(record(turns=[choice])['text']) + 4
        kids = make_children(row, self.tok, max_tokens=limit)
        self.assertIn('题\n' + record(turns=[choice])['text'], [k['input_text'] for k in kids])
        self.assertTrue(audit_children(row, kids)['ok'])
        slices = [s for k in kids for s in k['source_slices'] if s['pointer'].startswith('/opt')]
        self.assertEqual([(s['pointer'], s['speaker']) for s in slices], [('/opt/0', None), ('/opt/1', None)])

    def test_reproducible_identity_includes_variant_limit_parent_and_input(self):
        row = record(sections=[section('甲')])
        def first(row, variant='e2', limit=20):
            return make_children(row, self.tok, variant, limit)[0]['child_id']
        baseline = first(row)
        self.assertEqual(first(row), baseline)
        for other in [first(row, 'e1'), first(row, limit=21), first(dict(row, id='p2')),
                      first(dict(row, title='另'))]:
            self.assertNotEqual(other, baseline)

    def test_impossible_title_or_speaker_budget_fails(self):
        for row in [record(sections=[section('正文')], title='超长的标题'), record(turns=[speech('派蒙', '正文')])]:
            with self.assertRaises(ValueError):
                make_children(row, self.tok, max_tokens=7)
        with self.assertRaises(ValueError):
            make_children(record(turns=[speech('派蒙', '正文')]), self.tok, 'e1', 7)

    def test_tiny_valid_budget_can_preserve_separator_between_two_full_units(self):
        row = record(sections=[section('甲'), section('乙')])
        kids = make_children(row, self.tok, max_tokens=5)
        self.assertEqual([k['input_text'][2:] for k in kids], ['甲', '\n', '\n', '乙'])
        self.assertTrue(audit_children(row, kids)['ok'])

    def test_fallback_reencodes_final_wordpiece_before_accepting_boundary(self):
        class WordTokenizer(CharacterTokenizer):
            def __call__(self, text, **kwargs):
                result = super().__call__(text, **kwargs)
                if text.endswith('丙') and not kwargs.get('truncation'):
                    result['input_ids'].append(99)
                return result

        row = record(sections=[section('甲乙丙丁戊')])
        kids = make_children(row, WordTokenizer(), max_tokens=7)
        self.assertEqual([k['input_text'][2:] for k in kids], ['甲乙', '丙丁戊'])
        self.assertTrue(audit_children(row, kids)['ok'])

    def test_audit_rejects_lost_range_bad_source_missing_slice_and_modified_input(self):
        row = record(sections=[section('一二三四五六')])
        kids = make_children(row, self.tok, max_tokens=7)
        for key in ['parent_ranges', 'source_slices', 'input_text', 'span']:
            damaged = deepcopy(kids)
            if key == 'span':
                damaged[0]['source_slices'][0]['span']['start'] += 1
            elif key == 'input_text':
                damaged[0][key] = damaged[0][key].replace('一', '错')
            else:
                damaged[0][key].clear()
            with self.subTest(key=key), self.assertRaises(ValueError):
                audit_children(row, damaged)


if __name__ == '__main__':
    unittest.main()
