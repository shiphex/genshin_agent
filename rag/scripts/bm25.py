"""Small count-preserving BM25 index; optional isolated Jieba tokenization."""
from collections import Counter, defaultdict
import hashlib
import json
import math
from pathlib import Path
import re
import time

VERSION = 'bm25-probe-v1'
RUNS = re.compile(r'[\u3400-\u9fff]+|[A-Za-z0-9]+')


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode('utf-8')).hexdigest()


def corpus_digest(rows):
    return digest(rows)


class Tokenizer:
    def __init__(self, mode, terms=(), cache_dir=None):
        if mode not in {'c2', 'c3', 'jieba'}:
            raise ValueError('unsupported tokenizer')
        self.mode = mode
        self.terms = sorted(set(terms))
        if mode != 'jieba' and self.terms:
            raise ValueError('character tokenizers do not use a dictionary')
        self.jieba = None
        self.frequencies = {}
        self.settings = {'mode': mode, 'terms': self.terms, 'version': VERSION}
        if mode == 'jieba':
            try:
                import jieba
            except ImportError as error:
                raise RuntimeError('install the locked uv bm25 dependency group') from error
            jieba.setLogLevel(40)
            self.jieba = jieba.Tokenizer()
            if cache_dir is None:
                cache_dir = Path(__file__).resolve().parents[2] / '.cache/rag-bm25'
            cache_dir = Path(cache_dir)
            cache_dir.mkdir(parents=True, exist_ok=True)
            self.jieba.tmp_dir = str(cache_dir)
            self.jieba.cache_file = 'jieba-base.cache'
            self.jieba.initialize()
            with self.jieba.get_dict_file() as stream:
                base_sha = hashlib.sha256(stream.read()).hexdigest()
            # Sorted insertion is part of the algorithm; derive frequency from
            # the segmentation graph instead of equating corpus TF with frequency.
            for term in self.terms:
                frequency = self.jieba.suggest_freq(term, tune=False)
                self.jieba.add_word(term, frequency)
                self.frequencies[term] = frequency
            self.settings.update(jieba=jieba.__version__, base_dictionary_sha256=base_sha,
                                 hmm=True, accurate=True, frequencies=self.frequencies)

    def __call__(self, text):
        return [token for token, _, _ in self.spans(text)]

    def spans(self, text):
        tokens = []
        for match in RUNS.finditer(text):
            run, offset = match.group(), match.start()
            if not ('\u3400' <= run[0] <= '\u9fff'):
                tokens.append((run.lower(), offset, match.end()))
            elif self.mode == 'jieba':
                tokens.extend((token, offset+start, offset+end)
                              for token, start, end in self.jieba.tokenize(run, HMM=True))
            else:
                n = int(self.mode[-1])
                tokens.extend((run[i:i+n], offset+i, offset+i+n) for i in range(len(run)-n+1))
        return tokens


def query_parts(query, tokenizer, aliases):
    """One-hop, unambiguous alternatives, matched before tokenization."""
    targets = defaultdict(set)
    for row in aliases:
        if row.get('status') != 'approved' or row.get('scope') or row.get('ambiguous'):
            continue
        left, right = row['left'], row['right']
        targets[left].add(right)
        targets[right].add(left)
    # Different targets are ambiguous unless the edges explicitly share one
    # canonical identity. No graph traversal or transitive synonym union.
    identities = defaultdict(set)
    for row in aliases:
        if row.get('status') == 'approved' and not row.get('scope') and not row.get('ambiguous'):
            entity = row.get('entity') or row['right']
            identities[row['left']].add(entity)
            identities[row['right']].add(entity)
    surfaces = sorted((s for s in targets if len(identities[s]) == 1), key=lambda s: (-len(s), s))
    groups, mentions = [], []
    pattern = re.compile('|'.join(re.escape(s) for s in surfaces), re.IGNORECASE) if surfaces else None
    for match in pattern.finditer(query) if pattern else ():
        # Avoid treating an ASCII name as a substring of another word.
        if (match.group().isascii() and
                ((match.start() and query[match.start()-1].isascii() and query[match.start()-1].isalnum())
                 or (match.end() < len(query) and query[match.end()].isascii() and query[match.end()].isalnum()))):
            continue
        surface = next(s for s in surfaces if s.casefold() == match.group().casefold())
        mentions.append((match.start(), match.end()))
        alternatives = [surface, *sorted(targets[surface])[:4]]
        groups.append({'surface': match.group(), 'alternatives': alternatives,
                       'tokens': [sorted(set(tokenizer(s))) for s in alternatives]})
    # Retain original tokens that cross a name boundary; only tokens fully
    # inside a mention move into its synonym group. Do not retokenize fragments.
    remaining = {token for token, start, end in tokenizer.spans(query)
                 if not any(a <= start and end <= b for a, b in mentions)}
    return sorted(remaining), groups


class BM25Index:
    def __init__(self, corpus, tokenizer, k1=1.2, b=.75):
        if not corpus or len({r['id'] for r in corpus}) != len(corpus):
            raise ValueError('corpus must be nonempty with unique IDs')
        if not math.isfinite(k1) or k1 < 0 or not math.isfinite(b) or not 0 <= b <= 1:
            raise ValueError('invalid BM25 parameters')
        started = time.perf_counter()
        self.corpus, self.tokenizer, self.k1, self.b = corpus, tokenizer, k1, b
        self.identity = self.expected_identity(corpus, tokenizer, k1, b)
        self.postings = defaultdict(list)
        self.lengths = []
        for position, row in enumerate(corpus):
            counts = Counter(tokenizer(row['title'] + '\n' + row['text']))
            self.lengths.append(sum(counts.values()))
            for token, count in counts.items():
                self.postings[token].append((position, count))
        self._statistics()
        self.build_seconds = time.perf_counter() - started

    @staticmethod
    def expected_identity(corpus, tokenizer, k1=1.2, b=.75):
        return {'corpus_sha256': corpus_digest(corpus), 'tokenizer': tokenizer.settings,
                'k1': k1, 'b': b, 'version': VERSION,
                'engine_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}

    def _statistics(self):
        self.average_length = sum(self.lengths) / len(self.lengths)
        self.length_norms = [self.k1*(1-self.b+self.b*n/self.average_length) if self.average_length else 0
                             for n in self.lengths]
        self.idf = {t: math.log(1 + (len(self.corpus)-len(p)+.5)/(len(p)+.5))
                    for t, p in self.postings.items()}

    def _scores(self, tokens):
        scores = defaultdict(float)
        for token in sorted(set(tokens)):
            for position, tf in self.postings.get(token, ()):
                scores[position] += self.idf[token]*tf*(self.k1+1)/(tf+self.length_norms[position])
        return scores

    def explain(self, query, aliases=()):
        tokens, groups = query_parts(query, self.tokenizer, aliases)
        return {'tokens': tokens, 'alias_groups': groups}

    def search(self, query, top_k=5, aliases=()):
        if type(top_k) is not int or top_k < 1:
            raise ValueError('top_k must be positive')
        parts = self.explain(query, aliases)
        scores = self._scores(parts['tokens'])
        # Alternatives within one mention are a disjunction, never additive.
        seen = set()
        for group in parts['alias_groups']:
            identity = tuple(tuple(t) for t in group['tokens'])
            if identity in seen:
                continue
            seen.add(identity)
            best = defaultdict(float)
            for tokens in group['tokens']:
                for position, score in self._scores(tokens).items():
                    best[position] = max(best[position], score)
            for position, score in best.items():
                scores[position] += score
        ordered = sorted(scores, key=lambda p: (-scores[p], self.corpus[p]['id']))[:top_k]
        return [{**self.corpus[p], 'score': round(scores[p], 6)} for p in ordered]

    def save(self, path):
        state = {'identity': self.identity, 'lengths': self.lengths,
                 'postings': dict(self.postings), 'build_seconds': self.build_seconds}
        with Path(path).open('x', encoding='utf-8', newline='\n') as stream:
            stream.write(canonical({'sha256': digest(state), 'state': state})+'\n')

    @classmethod
    def load(cls, path, corpus, tokenizer, k1=1.2, b=.75):
        doc = json.loads(Path(path).read_text(encoding='utf-8'))
        state = doc['state']
        if doc['sha256'] != digest(state) or state['identity'] != cls.expected_identity(corpus, tokenizer, k1, b):
            raise ValueError('stale or corrupt BM25 index')
        index = cls.__new__(cls)
        index.corpus, index.tokenizer, index.k1, index.b = corpus, tokenizer, k1, b
        index.identity = state['identity']
        index.lengths, index.postings = state['lengths'], state['postings']
        index.build_seconds = state['build_seconds']
        index._statistics()
        return index

    def vocabulary(self):
        return [{'term': t, 'tf': sum(n for _, n in self.postings[t]),
                 'df': len(self.postings[t])} for t in sorted(self.postings)]
