"""Local BGE encoding and exact child-vector retrieval at parent granularity."""
from collections import defaultdict
from collections.abc import Mapping
import hashlib
import json
import math
import os
from pathlib import Path
import re
import time

try:
    from .prepare_embedding_model import verify_model
except ImportError:
    from prepare_embedding_model import verify_model


DIMENSION = 512
MAX_LENGTH = 512
QUERY_INSTRUCTION = '为这个句子生成表示以用于检索相关文章：'
THREAD_VARIABLES = ('OMP_NUM_THREADS', 'MKL_NUM_THREADS', 'OPENBLAS_NUM_THREADS')


def _positive_int(value, name):
    if type(value) is not int or value < 1:
        raise ValueError(f'{name} must be a positive integer')


def configure_threads(threads=2):
    """Set process-wide CPU defaults before importing numerical libraries."""
    _positive_int(threads, 'threads')
    for key in THREAD_VARIABLES:
        os.environ[key] = str(threads)
    os.environ['TOKENIZERS_PARALLELISM'] = 'false'
    os.environ['CUDA_VISIBLE_DEVICES'] = ''


class Encoder:
    def __init__(self, model_dir, threads=2):
        configure_threads(threads)
        directory = Path(model_dir)
        manifest = verify_model(directory)
        if manifest.get('format') != 'safetensors' or not re.fullmatch('[0-9a-f]{40}', manifest['revision']):
            raise ValueError('invalid pinned BGE model manifest')
        pooling = json.loads((directory / '1_Pooling/config.json').read_text(encoding='utf-8'))
        if (not isinstance(pooling, dict) or pooling.get('word_embedding_dimension') != DIMENSION
                or pooling.get('pooling_mode_cls_token') is not True
                or any(value is not False for key, value in pooling.items()
                       if key.startswith('pooling_mode_') and key != 'pooling_mode_cls_token')):
            raise ValueError('BGE pooling config must specify CLS pooling only at dimension 512')

        try:
            import numpy as np
            import threadpoolctl
            import tokenizers
            import torch
            import transformers
        except ImportError as error:
            raise RuntimeError('install the locked uv embedding dependency group') from error

        self._np = np
        self._torch = torch
        torch.set_num_threads(threads)
        if torch.get_num_interop_threads() != 1:
            torch.set_num_interop_threads(1)
        self.tokenizer = transformers.AutoTokenizer.from_pretrained(
            directory, local_files_only=True, trust_remote_code=False, use_fast=True,
        )
        if (not self.tokenizer.is_fast or self.tokenizer.model_max_length != MAX_LENGTH
                or self.tokenizer.padding_side != 'right' or self.tokenizer.truncation_side != 'right'):
            raise ValueError('BGE requires a fast tokenizer with a 512-token limit, right padding and right truncation')
        special_tokens = self.tokenizer.num_special_tokens_to_add(pair=False)
        if special_tokens != 2:
            raise ValueError('BGE single inputs must include two special tokens')
        self._model = transformers.AutoModel.from_pretrained(
            directory, local_files_only=True, trust_remote_code=False, use_safetensors=True,
            dtype=torch.float32, attn_implementation='eager', add_pooling_layer=False,
        )
        self._model.to(device='cpu', dtype=torch.float32)
        self._model.eval()
        config = self._model.config
        if config.hidden_size != DIMENSION or config.max_position_embeddings != MAX_LENGTH:
            raise ValueError('BGE model must support 512 tokens and 512 dimensions')

        # Apply limits to already-loaded libraries as well as recording their actual pools.
        self._thread_limit = threadpoolctl.threadpool_limits(limits=threads)
        dependencies = {
            'numpy': np.__version__, 'torch': torch.__version__, 'transformers': transformers.__version__,
            'tokenizers': tokenizers.__version__,
        }
        tokenizer_class = type(self.tokenizer)
        self.identity = {
            'repository': manifest['repository'], 'revision': manifest['revision'],
            'format': manifest['format'], 'files': manifest['files'],
            'device': 'cpu', 'dtype': 'float32', 'attention': 'eager',
            'pooling': 'cls', 'normalization': 'l2', 'dimension': DIMENSION,
            'max_length': MAX_LENGTH, 'special_tokens': special_tokens, 'query_instruction': QUERY_INSTRUCTION,
            'dependencies': dependencies,
            'tokenizer_class': f'{tokenizer_class.__module__}.{tokenizer_class.__qualname__}',
            'encoder_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        }
        self.runtime = {
            'dependencies': {**dependencies, 'threadpoolctl': threadpoolctl.__version__},
            'threading': {
                'requested': threads,
                'environment': {key: os.environ[key] for key in
                                (*THREAD_VARIABLES, 'TOKENIZERS_PARALLELISM', 'CUDA_VISIBLE_DEVICES')},
                'torch_intraop': torch.get_num_threads(), 'torch_interop': torch.get_num_interop_threads(),
                'threadpools': threadpoolctl.threadpool_info(),
            },
        }
        self.batch_count = 0

    def encode(self, texts, batch_size=8, truncation=False):
        _positive_int(batch_size, 'batch_size')
        if isinstance(texts, str):
            raise ValueError('texts must be a sequence of strings')
        texts = list(texts)
        if any(not isinstance(text, str) for text in texts) or type(truncation) is not bool:
            raise ValueError('texts must be strings and truncation must be boolean')
        np = self._np
        output = np.empty((len(texts), DIMENSION), dtype=np.float32)
        length_option = {'max_length': MAX_LENGTH} if truncation else {}
        with self._torch.inference_mode():
            for start in range(0, len(texts), batch_size):
                stop = min(start + batch_size, len(texts))
                inputs = self.tokenizer(
                    texts[start:stop], add_special_tokens=True, padding=True, truncation=truncation,
                    return_tensors='pt', verbose=False, **length_option,
                )
                length = inputs['input_ids'].shape[1]
                if length > MAX_LENGTH:
                    raise ValueError(f'encoded batch begins at row {start} and has {length} tokens, limit is {MAX_LENGTH}')
                hidden = self._model(**inputs.to('cpu')).last_hidden_state
                self.batch_count += 1
                cls = hidden[:, 0].numpy()
                norms = np.linalg.norm(cls, axis=1)
                if not np.all(np.isfinite(norms) & (norms > 0)):
                    raise ValueError('BGE returned a nonfinite or zero CLS vector')
                np.divide(cls, norms[:, None], out=output[start:stop])
        return output

    def query(self, question):
        return self.encode([QUERY_INSTRUCTION + question], batch_size=1)


def _int8_inv_norms(vectors):
    import numpy as np

    squared = np.einsum('ij,ij->i', vectors, vectors, dtype=np.int32, casting='safe', optimize=False)
    if np.any(squared == 0):
        raise ValueError('INT8 vectors must be nonzero')
    return np.reciprocal(np.sqrt(squared, dtype=np.float32))


def quantize(vectors):
    """Return symmetric INT8 rows, FP32 scales and FP32 inverse integer norms."""
    import numpy as np

    values = np.asarray(vectors, dtype=np.float32)
    if values.ndim != 2 or values.shape[1] != DIMENSION:
        raise ValueError(f'quantization expects an (n, {DIMENSION}) matrix')
    scales = np.max(np.abs(values), axis=1) / 127
    if not np.all(np.isfinite(scales) & (scales > 0)):
        raise ValueError('quantization requires finite vectors with positive scales')
    rounded = np.divide(values, scales[:, None])
    np.rint(rounded, out=rounded)
    np.clip(rounded, -127, 127, out=rounded)
    integer = np.ascontiguousarray(rounded, dtype=np.int8)
    return integer, scales, _int8_inv_norms(integer)


def int8_scores(documents_i8, query_i8, document_inv_norms, query_inv_norm):
    """Cosine of quantized rows, with dot products accumulated in INT32."""
    import numpy as np

    documents = np.asarray(documents_i8)
    query = np.asarray(query_i8)
    norms = np.asarray(document_inv_norms, dtype=np.float32)
    if (documents.ndim != 2 or documents.shape[1] != DIMENSION or documents.dtype != np.int8
            or query.shape not in {(DIMENSION,), (1, DIMENSION)} or query.dtype != np.int8
            or norms.shape != (len(documents),)):
        raise ValueError('invalid INT8 cosine inputs')
    dots = np.einsum('ij,j->i', documents, query.reshape(DIMENSION),
                     dtype=np.int32, casting='safe', optimize=False)
    scores = dots.astype(np.float32)
    scores *= norms
    scores *= np.float32(query_inv_norm)
    return scores


def _check_unit_norm(vectors):
    import numpy as np

    squared = np.einsum('ij,ij->i', vectors, vectors, optimize=False)
    if not np.allclose(squared, 1, rtol=1e-4, atol=1e-5):
        raise ValueError('FP32 vectors must be finite and unit normalized')


class VectorIndex:
    def __init__(self, vectors, children, parents, *, inv_norms=None):
        import numpy as np

        matrix = np.asarray(vectors)
        children = list(children)
        if not children or matrix.shape != (len(children), DIMENSION) or matrix.dtype not in (np.float32, np.int8):
            raise ValueError(f'expected a nonempty FP32 or INT8 matrix with {DIMENSION} columns and one row per child')
        if matrix.dtype == np.float32:
            _check_unit_norm(matrix)
            if inv_norms is not None:
                raise ValueError('inverse integer norms require INT8 vectors')
            self.inv_norms = None
        else:
            if np.min(matrix) < -127:
                raise ValueError('symmetric INT8 vectors must be in [-127, 127]')
            actual = _int8_inv_norms(matrix)
            if inv_norms is not None:
                inv_norms = np.asarray(inv_norms)
                if inv_norms.dtype != np.float32 or inv_norms.shape != actual.shape or not np.allclose(
                        inv_norms, actual, rtol=1e-6, atol=0):
                    raise ValueError('saved INT8 inverse norms do not match vectors')
            self.inv_norms = actual if inv_norms is None else inv_norms

        by_id = {}
        rows = parents.items() if isinstance(parents, Mapping) else ((row.get('id'), row) for row in parents)
        for identifier, row in rows:
            if not isinstance(identifier, str) or not identifier or identifier in by_id or row.get('id') != identifier:
                raise ValueError('parents must have unique IDs matching their rows')
            by_id[identifier] = row
        parent_ids = sorted(by_id)
        positions = {identifier: position for position, identifier in enumerate(parent_ids)}
        child_ids, child_parents = [], []
        for row in children:
            identifier = row.get('child_id', row.get('id'))
            parent = row.get('parent_id')
            if not isinstance(identifier, str) or not identifier or not isinstance(parent, str) or parent not in positions:
                raise ValueError('each child must have an ID and a mapped parent ID')
            child_ids.append(identifier)
            child_parents.append(positions[parent])
        if len(set(child_ids)) != len(child_ids) or len(set(child_parents)) != len(by_id):
            raise ValueError('child IDs must be unique and every parent must have a child')

        self.vectors = matrix
        self._parents = [by_id[identifier] for identifier in parent_ids]
        self._child_ids = child_ids
        self._child_parents = np.asarray(child_parents, dtype=np.intp)
        self._child_indices = np.arange(len(children), dtype=np.intp)
        self._parent_indices = np.arange(len(by_id), dtype=np.intp)
        self.last_timings = {}

    def search(self, query_vector, top_k=5):
        import numpy as np

        _positive_int(top_k, 'top_k')
        query = np.asarray(query_vector)
        if query.dtype != np.float32 or query.shape not in {(DIMENSION,), (1, DIMENSION)}:
            raise ValueError(f'expected one FP32 query vector with {DIMENSION} dimensions')
        query = query.reshape(1, DIMENSION)
        _check_unit_norm(query)

        quantization = 0.0
        if self.inv_norms is not None:
            started = time.perf_counter()
            query_i8, _, query_inv_norm = quantize(query)
            quantization = time.perf_counter() - started
        started = time.perf_counter()
        if self.inv_norms is None:
            scores = self.vectors @ query[0]
        else:
            scores = int8_scores(self.vectors, query_i8[0], self.inv_norms, query_inv_norm[0])

        scored = time.perf_counter()
        maximum = np.full(len(self._parents), -np.inf, dtype=np.float32)
        np.maximum.at(maximum, self._child_parents, scores)
        winning = np.full(len(self._parents), len(scores), dtype=np.intp)
        tied = scores == maximum[self._child_parents]
        np.minimum.at(winning, self._child_parents[tied], self._child_indices[tied])
        # Parent positions are assigned in ID order. Child ties prefer the first row.
        order = np.lexsort((self._parent_indices, -maximum))[:top_k]
        hits = [{**self._parents[p], 'score': float(maximum[p]),
                 'winning_child_id': self._child_ids[winning[p]], 'child_index': int(winning[p])} for p in order]
        finished = time.perf_counter()
        self.last_timings = {'query_quantization_seconds': quantization, 'scan_seconds': scored - started,
                             'aggregation_seconds': finished - scored, 'search_seconds': finished - started}
        return hits

    def rank(self, query_vector, top_k=100):
        return self.search(query_vector, top_k=top_k)


def rrf(rankings, top_k=5, k=60):
    """Fuse each route's first 100 parent ranks with equal weight."""
    _positive_int(top_k, 'top_k')
    _positive_int(k, 'k')
    hits = {}
    contributions = defaultdict(list)
    for ranking in rankings:
        seen = set()
        for rank, hit in enumerate(ranking[:100], start=1):
            identifier = hit['id']
            if identifier in seen:
                raise ValueError('RRF rankings must contain unique parent IDs per route')
            seen.add(identifier)
            hits.setdefault(identifier, hit)
            contributions[identifier].append(1 / (k + rank))
    scores = {identifier: math.fsum(weights) for identifier, weights in contributions.items()}
    ordered = sorted(scores, key=lambda identifier: (-scores[identifier], identifier))[:top_k]
    return [{**hits[identifier], 'score': scores[identifier]} for identifier in ordered]
