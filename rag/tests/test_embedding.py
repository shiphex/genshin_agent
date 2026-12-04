"""Offline behavior checks for CPU embedding and parent retrieval."""
from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from rag.scripts import embedding

try:
    import numpy as np
except ImportError:
    np = None


class ThreadSettingsTests(unittest.TestCase):
    def test_explicit_cpu_thread_settings(self):
        with patch.dict(os.environ, {'OMP_NUM_THREADS': '12', 'CUDA_VISIBLE_DEVICES': '0'}):
            embedding.configure_threads()
            self.assertEqual(os.environ['OMP_NUM_THREADS'], '2')
            self.assertEqual(os.environ['MKL_NUM_THREADS'], '2')
            self.assertEqual(os.environ['OPENBLAS_NUM_THREADS'], '2')
            self.assertEqual(os.environ['TOKENIZERS_PARALLELISM'], 'false')
            self.assertEqual(os.environ['CUDA_VISIBLE_DEVICES'], '')
        for value in (0, -1, True, 1.5):
            with self.subTest(value=value), self.assertRaises(ValueError):
                embedding.configure_threads(value)


@unittest.skipIf(np is None, 'NumPy is provided by the optional embedding group')
class EncoderTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='private-model-path-')))
        self.pooling_path = self.directory / '1_Pooling/config.json'
        self.pooling_path.parent.mkdir()
        self.pooling = {'word_embedding_dimension': 512, 'pooling_mode_cls_token': True,
                        'pooling_mode_mean_tokens': False}
        self.pooling_path.write_text(json.dumps(self.pooling), encoding='utf-8')
        self.tokenizer = Mock(model_max_length=512, padding_side='right', truncation_side='right',
                              is_fast=True, side_effect=self.tokenize)
        self.tokenizer.num_special_tokens_to_add.return_value = 2
        self.model = Mock(config=SimpleNamespace(hidden_size=512, max_position_embeddings=512),
                          side_effect=self.forward)
        self.model.to.return_value = self.model
        self.model.eval.return_value = self.model
        self.interop_threads = 2
        self.torch = SimpleNamespace(
            float32='float32', __version__='test', set_num_threads=Mock(), get_num_threads=lambda: 2,
            set_num_interop_threads=Mock(side_effect=lambda n: setattr(self, 'interop_threads', n)),
            get_num_interop_threads=lambda: self.interop_threads, inference_mode=Mock(side_effect=nullcontext),
        )
        self.transformers = SimpleNamespace(
            AutoTokenizer=SimpleNamespace(from_pretrained=Mock(return_value=self.tokenizer)),
            AutoModel=SimpleNamespace(from_pretrained=Mock(return_value=self.model)), __version__='test',
        )
        self.manifest = {'repository': 'BAAI/bge-small-zh-v1.5', 'revision': 'a' * 40,
                         'format': 'safetensors', 'files': {'tokenizer.json': {'sha256': 'tokenizer'}}}
        self.pools = SimpleNamespace(threadpool_limits=Mock(), threadpool_info=lambda: [], __version__='test')
        self.enterContext(patch.dict('sys.modules', {'torch': self.torch, 'transformers': self.transformers,
                                                     'threadpoolctl': self.pools,
                                                     'tokenizers': SimpleNamespace(__version__='test')}))
        self.enterContext(patch.dict(os.environ))
        self.verify_model = self.enterContext(patch.object(embedding, 'verify_model', return_value=self.manifest))

    @staticmethod
    def tokenize(texts, **options):
        token_count = max(len(text) + 2 for text in texts)
        if options['truncation']:
            token_count = min(token_count, options['max_length'])

        class Encoding(dict):
            def to(self, device):
                assert device == 'cpu'
                return self

        return Encoding(input_ids=np.zeros((len(texts), token_count), dtype=np.int32))

    @staticmethod
    def forward(input_ids):
        class Hidden:
            def __getitem__(self, index):
                assert index == (slice(None), 0)
                data = np.zeros((len(input_ids), 512), dtype=np.float32)
                data[:, :2] = [3, 4]
                return SimpleNamespace(numpy=lambda: data)

        return SimpleNamespace(last_hidden_state=Hidden(), pooler_output=None)

    def test_local_eager_cpu_cls_and_batches(self):
        encoder = embedding.Encoder(self.directory)
        self.verify_model.assert_called_once_with(self.directory)
        tokenizer_options = self.transformers.AutoTokenizer.from_pretrained.call_args.kwargs
        model_options = self.transformers.AutoModel.from_pretrained.call_args.kwargs
        self.assertTrue(tokenizer_options['local_files_only'])
        self.assertTrue(model_options['local_files_only'])
        self.assertTrue(model_options['use_safetensors'])
        self.assertFalse(model_options['add_pooling_layer'])
        self.assertEqual(model_options['attn_implementation'], 'eager')
        self.model.to.assert_called_once_with(device='cpu', dtype='float32')
        self.model.eval.assert_called_once()
        self.torch.set_num_threads.assert_called_once_with(2)
        self.assertEqual(encoder.runtime['threading']['torch_interop'], 1)
        self.assertNotIn('private-model-path', repr(encoder.identity))
        self.assertEqual(encoder.identity['revision'], self.manifest['revision'])

        result = encoder.encode(['一', '二', '三'], batch_size=2)
        self.assertEqual(result.shape, (3, 512))
        self.assertEqual(result.dtype, np.float32)
        self.assertTrue(result.flags.c_contiguous)
        np.testing.assert_allclose(result[:, :2], [[.6, .8]] * 3)
        np.testing.assert_array_equal(result[:, 2:], 0)
        self.assertEqual(encoder.batch_count, 2)
        self.assertGreater(self.torch.inference_mode.call_count, 0)

    def test_length_includes_special_tokens_and_query_instruction(self):
        encoder = embedding.Encoder(self.directory)
        self.assertEqual(encoder.encode(['字' * 510]).shape, (1, 512))
        with self.assertRaisesRegex(ValueError, '512'):
            encoder.encode(['字' * 511])
        self.assertEqual(encoder.batch_count, 1)
        self.assertEqual(encoder.encode(['字' * 511], truncation=True).shape, (1, 512))
        self.assertEqual(encoder.query('问题').shape, (1, 512))
        self.assertEqual(self.tokenizer.call_args.args[0], ['为这个句子生成表示以用于检索相关文章：问题'])
        with self.assertRaisesRegex(ValueError, '512'):
            encoder.query('字' * 510)
        self.assertEqual(encoder.encode([]).shape, (0, 512))
        self.assertEqual(encoder.batch_count, 3)

    def test_encoding_identity_tracks_runtime_and_actual_tokenizer_class(self):
        identity = embedding.Encoder(self.directory).identity
        self.assertEqual(identity['dependencies'], {
            'numpy': np.__version__, 'torch': 'test', 'transformers': 'test', 'tokenizers': 'test',
        })
        cls = type(self.tokenizer)
        self.assertEqual(identity['tokenizer_class'], f'{cls.__module__}.{cls.__qualname__}')
        source = Path(embedding.__file__).read_bytes()
        self.assertEqual(identity['encoder_sha256'], hashlib.sha256(source).hexdigest())
        self.torch.__version__ = 'changed'
        self.assertNotEqual(identity, embedding.Encoder(self.directory).identity)

    def test_pooling_must_be_cls_only_and_512_dimensional(self):
        for changes in ({'pooling_mode_cls_token': False}, {'pooling_mode_mean_tokens': True},
                        {'word_embedding_dimension': 768}):
            self.pooling_path.write_text(json.dumps({**self.pooling, **changes}), encoding='utf-8')
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, 'CLS pooling'):
                embedding.Encoder(self.directory)
        self.transformers.AutoModel.from_pretrained.assert_not_called()

    def test_tokenizer_rejects_incompatible_limit_or_special_tokens(self):
        self.tokenizer.num_special_tokens_to_add.return_value = 3
        with self.assertRaisesRegex(ValueError, 'special tokens'):
            embedding.Encoder(self.directory)
        self.tokenizer.num_special_tokens_to_add.return_value = 2
        self.tokenizer.model_max_length = 1024
        with self.assertRaisesRegex(ValueError, '512'):
            embedding.Encoder(self.directory)
        self.transformers.AutoModel.from_pretrained.assert_not_called()


@unittest.skipIf(np is None, 'NumPy is provided by the optional embedding group')
class VectorTests(unittest.TestCase):
    def setUp(self):
        self.a, self.b = np.eye(2, 512, dtype=np.float32)
        self.parents = [{'id': 'b', 'text': '完整父块', 'source': {'file': 'story'}},
                        {'id': 'a'}, {'id': 'c'}, {'id': 'd'}]
        self.children = [{'child_id': 'b0', 'parent_id': 'b'}, {'child_id': 'b1', 'parent_id': 'b'},
                         {'child_id': 'a0', 'parent_id': 'a'}, {'child_id': 'c0', 'parent_id': 'c'},
                         {'child_id': 'b2', 'parent_id': 'b'}, {'child_id': 'd0', 'parent_id': 'd'}]
        self.vectors = np.array([self.b, self.a, self.a, -self.a, self.a, .6 * self.a + .8 * self.b])

    def test_global_parent_max_sort_and_parent_payload(self):
        hits = embedding.VectorIndex(self.vectors, self.children, self.parents).search(self.a[None, :], top_k=4)
        self.assertEqual([hit['id'] for hit in hits], ['a', 'b', 'd', 'c'])
        self.assertEqual(hits[1]['winning_child_id'], 'b1')
        self.assertEqual(hits[1]['child_index'], 1)
        self.assertEqual(hits[1]['source'], {'file': 'story'})
        self.assertEqual(hits[1]['text'], '完整父块')
        np.testing.assert_allclose([hit['score'] for hit in hits], [1, 1, .6, -1])
        self.assertNotIn('score', self.parents[0])

    def test_reject_invalid_shape_values_or_mapping(self):
        for invalid in (self.vectors[:-1], self.vectors[:, :-1], self.vectors.astype(np.float64),
                        self.vectors * 2, self.vectors * np.float32(np.nan)):
            with self.subTest(shape=invalid.shape, dtype=invalid.dtype), self.assertRaises(ValueError):
                embedding.VectorIndex(invalid, self.children, self.parents)
        for invalid in (self.children[:-1] + [self.children[0]],
                        self.children[:-1] + [{'child_id': 'd0', 'parent_id': 'absent'}]):
            with self.subTest(children=invalid), self.assertRaises(ValueError):
                embedding.VectorIndex(self.vectors, invalid, self.parents)
        index = embedding.VectorIndex(self.vectors, self.children, self.parents)
        with self.assertRaises(ValueError):
            index.search(np.zeros((1, 512), dtype=np.float32))

    def test_symmetric_quantization_and_int32_cosine(self):
        dense = np.full(512, .25, dtype=np.float32)
        source = np.stack([dense, -dense, self.a, .75 * self.a - .25 * self.b])
        vectors, scales, inv_norms = embedding.quantize(source)
        self.assertEqual(vectors.dtype, np.int8)
        self.assertEqual(scales.dtype, np.float32)
        self.assertEqual(inv_norms.dtype, np.float32)
        np.testing.assert_array_equal(vectors[0], 127)
        np.testing.assert_array_equal(vectors[1], -127)
        np.testing.assert_array_equal(vectors[-1, :2], [127, -42])
        np.testing.assert_allclose(scales, [s / 127 for s in (.25, .25, 1, .75)])
        with patch.object(np, 'einsum', wraps=np.einsum) as contraction:
            scores = embedding.int8_scores(vectors, vectors[0], inv_norms, inv_norms[0])
        self.assertEqual(contraction.call_args.kwargs, {'dtype': np.int32, 'casting': 'safe', 'optimize': False})
        self.assertEqual(scores.dtype, np.float32)
        reference = vectors.astype(np.float64)
        reference /= np.linalg.norm(reference, axis=1)[:, None]
        np.testing.assert_allclose(scores, reference @ reference[0], rtol=1e-6)
        with self.assertRaises(ValueError):
            embedding.quantize(np.zeros((1, 512), dtype=np.float32))

    def test_int8_parent_search_and_saved_norm_validation(self):
        vectors, _, inv_norms = embedding.quantize(self.vectors)
        index = embedding.VectorIndex(vectors, self.children, self.parents, inv_norms=inv_norms)
        hits = index.search(self.a[None, :], top_k=3)
        self.assertEqual([hit['id'] for hit in hits], ['a', 'b', 'd'])
        self.assertEqual(hits[1]['winning_child_id'], 'b1')
        self.assertAlmostEqual(hits[0]['score'], 1)
        with self.assertRaises(ValueError):
            embedding.VectorIndex(vectors, self.children, self.parents, inv_norms=inv_norms * 2)


class FusionTests(unittest.TestCase):
    def test_equal_reciprocal_ranks_and_top_100_limit(self):
        first = [{'id': 'b', 'score': 50}, {'id': 'a', 'score': 5}]
        first.extend({'id': f'f{i}'} for i in range(98))
        first.append({'id': 'absent'})
        second = [{'id': 'a', 'score': .9}, {'id': 'b', 'score': .1}, {'id': 'z'}]
        hits = embedding.rrf([first, second], top_k=110)
        self.assertEqual([hit['id'] for hit in hits[:3]], ['a', 'b', 'f0'])
        self.assertAlmostEqual(hits[0]['score'], 1 / 61 + 1 / 62)
        self.assertEqual({hit['id']: hit['score'] for hit in hits}['z'], 1 / 63)
        self.assertNotIn('absent', {hit['id'] for hit in hits})


if __name__ == '__main__':
    unittest.main()
