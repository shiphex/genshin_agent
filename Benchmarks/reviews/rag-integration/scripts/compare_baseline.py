"""Compare actual current-003 retrieval and fake-transport requests to dev/v0.2."""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile

root = Path(__file__).resolve().parents[4]
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--reference', default='fa31e4621fbcd97f96fc74cefc53852c328c6b46', help='frozen development commit')
parser.add_argument('--output-dir', type=Path, required=True, help='new directory under .cache or Benchmarks/outputs/reports')
parser.add_argument('--source-root', type=Path, help=argparse.SUPPRESS)
parser.add_argument('--capture-output', type=Path, help=argparse.SUPPRESS)
args = parser.parse_args()
base = args.output_dir.resolve()
if args.source_root is not None:
    source, output = args.source_root, args.capture_output
    sys.path.insert(0, str(source))
    from rag.scripts.evaluate_rag_mvp import LexicalIndex, load_jsonl, make_messages
    from Benchmarks.agent_story.providers import LiveProvider, QwenClient, SYSTEM
    from Benchmarks.support.common import encoded
    corpus = load_jsonl(root / 'rag/data/corpus/corpus.jsonl')
    questions = json.loads((root / 'rag/eval/questions.json').read_text(encoding='utf-8'))['questions']
    smoke = load_jsonl(root / 'rag/eval/smoke/questions.jsonl')
    index = LexicalIndex(corpus)
    rankings = []
    messages = []
    for question in [*questions, *smoke]:
        hits = index.search(question['question'], 5)
        rankings.append({'id': question['id'], 'hits': [(h['id'], h['score']) for h in hits]})
        messages.append(make_messages(question['question'], hits))
    payloads = []
    count = [0]
    def transport(endpoint, payload, timeout):
        if endpoint == 'models':
            return {'data': [{'id': 'frozen-model'}]}
        payloads.append(payload)
        count[0] += 1
        message = ({'role': 'assistant', 'content': None, 'tool_calls': [
            {'id': 'c', 'type': 'function', 'function': {'name': 'search_story', 'arguments': '{"query":"钟离"}'}}]}
            if count[0] == 1 else {'role': 'assistant', 'content': 'fake transport answer'})
        return {'choices': [{'message': message, 'finish_reason': 'tool_calls' if count[0] == 1 else 'stop'}]}
    client = QwenClient({'base_url': 'http://127.0.0.1:1/v1', 'model': 'frozen-model',
                         'timeout': 3, 'max_tokens': 64, 'temperature': 0, 'seed': 42}, transport=transport)
    provider = LiveProvider(client, corpus, 5, 8, SYSTEM)
    provider.begin('s', '钟离如何看待契约？', 1)
    provider._model({'messages': provider.expected}, 3)
    result = provider._tool({'call_id': 'c', 'name': 'search_story', 'arguments': {'query': '钟离'}})
    provider._model({'messages': [*provider.expected, {'role': 'tool', 'tool_call_id': 'c', 'content': encoded(result)}]}, 3)
    loaded = [name for name in ('jieba', 'numpy', 'torch', 'langchain') if name in sys.modules]
    output.write_text(json.dumps({'rankings': rankings, 'messages': messages, 'http_payloads': payloads,
                                 'tool_evidence': result, 'experimental_imports': loaded}, ensure_ascii=False), encoding='utf-8')
    sys.exit(0)

if not any(base.is_relative_to((root / allowed).resolve()) for allowed in ('.cache', 'Benchmarks/outputs/reports')):
    parser.error('output must be under .cache or Benchmarks/outputs/reports; raw data and baselines are read-only')
base.mkdir(parents=True, exist_ok=False)
snapshot = base / 'dev-source'
snapshot.mkdir(exist_ok=False)
archive = subprocess.check_output(['git', '-C', str(root), 'archive', args.reference])
with tarfile.open(fileobj=io.BytesIO(archive)) as stream:
    for member in stream:
        destination = (snapshot / member.name).resolve()
        if not destination.is_relative_to(snapshot.resolve()):
            raise ValueError('snapshot path escapes output')
        if member.isdir():
            destination.mkdir(parents=True, exist_ok=True)
        elif member.isfile():
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(stream.extractfile(member).read())
outputs = []
for label, source in (('dev', snapshot), ('integrated', root)):
    target = base / (label + '-default-behavior.json')
    subprocess.run([sys.executable, '-B', str(Path(__file__).resolve()), '--output-dir', str(base), '--source-root', str(source), '--capture-output', str(target)], check=True,
                   env={**os.environ, 'PYTHONIOENCODING': 'utf-8', 'PYTHONPATH': ''})
    outputs.append(json.loads(target.read_text(encoding='utf-8')))
left, right = outputs
summary = {'baseline_commit': subprocess.check_output(['git', '-C', str(root), 'rev-parse', args.reference], text=True).strip(),
           'corpus_rows': 22822, 'questions': 110, 'smoke_questions': 3,
           'rankings_equal': left['rankings'] == right['rankings'],
           'rag_messages_equal': left['messages'] == right['messages'],
           'http_payloads_equal': left['http_payloads'] == right['http_payloads'],
           'tool_evidence_equal': left['tool_evidence'] == right['tool_evidence'],
           'experimental_imports': right['experimental_imports']}
(base / 'baseline-comparison.json').write_text(json.dumps(summary, indent=2) + '\n', encoding='utf-8')
print(json.dumps(summary))
if not all(summary[name] for name in ('rankings_equal', 'rag_messages_equal', 'http_payloads_equal', 'tool_evidence_equal')) or summary['experimental_imports']:
    sys.exit(1)
