"""Experimental evidence formatting must not alter the established V1 requests."""
from copy import deepcopy
from types import SimpleNamespace
import unittest

from Benchmarks.agent_story import providers
from rag.scripts.evaluate_rag_mvp import make_messages, SYSTEM
from rag.scripts.full_corpus import Extractor


class EvidenceModeTests(unittest.TestCase):
    def legacy(self):
        return {'id': 'old', 'title': '故事', 'text': '故事原文', 'source_file': 'a.json',
                'source_pointer': ['/text'], 'source_spans': [{'start': 0, 'end': 4}]}

    def structured(self):
        extractor = Extractor({'名称': '剑', '故事': '故事原文'}, 'parsed/weapons/a.json',
                              'weapons', '剑', 800, snapshot='test')
        extractor.run()
        return extractor.records[0]

    def tool_result(self, row):
        sent = []
        def chat(messages, tools, remaining):
            sent.append(deepcopy(tools))
            return {'message': {'role': 'assistant', 'content': '完成'}, 'finish_reason': 'stop'}
        provider = providers.LiveProvider(SimpleNamespace(chat=chat), [row], 5, 8, providers.SYSTEM)
        provider.begin('s', '故事', 1)
        provider._model({'messages': deepcopy(provider.expected)}, 1)
        provider.pending = {'c': {'function': {'name': 'search_story', 'arguments': '{"query":"故事"}'}}}
        result = provider._tool({'call_id': 'c', 'name': 'search_story', 'arguments': {'query': '故事'}})
        return provider, result, sent

    def test_legacy_tool_preserves_full_ranked_hits_and_original_description(self):
        provider, result, sent = self.tool_result(self.legacy())
        self.assertEqual(result['result']['evidence'], provider.index.search('故事', 5))
        self.assertEqual(sent[0][0]['function']['description'],
                         '检索冻结剧情语料，返回带来源和片段ID的证据；不保证语义充分。')

    def test_explicit_v2_uses_structured_tool_and_compact_payload(self):
        provider, result, sent = self.tool_result(self.structured())
        hit = result['result']['evidence'][0]
        self.assertIn('content', hit)
        self.assertNotIn('text', hit)
        self.assertNotIn('score', hit)
        self.assertIn('quality_flags', sent[0][0]['function']['description'])
        self.assertIn('text', next(iter(provider.evidence.values())))

    def test_v1_and_no_retrieval_keep_original_system_prompt(self):
        expected = SYSTEM.replace('结构化资料的speaker与text分别表示原说话者和正文；quality_flags表示待核查限制，不能据正文前缀擅自修正归属。', '')
        for rows in (None, [], [self.legacy()]):
            self.assertEqual(make_messages('问题', rows)[0]['content'], expected)
        self.assertIn('quality_flags', make_messages('问题', [self.structured()])[0]['content'])
