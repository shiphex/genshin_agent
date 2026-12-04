"""Explicitly download a pinned official BGE snapshot; never used by profiling."""
import argparse
import hashlib
import json
from pathlib import Path

REPOSITORY = 'BAAI/bge-small-zh-v1.5'
DEFAULT_MODEL = Path(r'D:\Models\GGUF\bge-small-zh-v1.5')
REQUIRED = {'config.json', 'model.safetensors', 'tokenizer.json', 'tokenizer_config.json',
            'special_tokens_map.json', 'vocab.txt', 'modules.json',
            'sentence_bert_config.json', 'config_sentence_transformers.json',
            '1_Pooling/config.json'}


def file_info(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return {'bytes': Path(path).stat().st_size, 'sha256': digest.hexdigest()}


def verify_model(directory):
    directory = Path(directory)
    manifest = json.loads((directory / 'model_manifest.json').read_text(encoding='utf-8'))
    if (manifest.get('repository') != REPOSITORY or not isinstance(manifest.get('revision'), str)
            or len(manifest['revision']) != 40 or not REQUIRED <= manifest.get('files', {}).keys()):
        raise ValueError('invalid pinned BGE model manifest')
    for name, expected in manifest['files'].items():
        path = (directory / name).resolve()
        if not path.is_relative_to(directory.resolve()) or file_info(path) != expected:
            raise ValueError('model fingerprint mismatch: ' + name)
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model-dir', type=Path, default=DEFAULT_MODEL)
    parser.add_argument('--revision', default='main', help='resolved to an immutable commit before download')
    args = parser.parse_args()
    if (args.model_dir / 'model_manifest.json').exists():
        print(json.dumps(verify_model(args.model_dir), ensure_ascii=False))
        return
    # Refuse to mix a new download with unrelated or incomplete local files.
    if args.model_dir.exists() and any(args.model_dir.iterdir()):
        raise ValueError('model directory must be empty or contain a verified model_manifest.json')
    from huggingface_hub import HfApi, snapshot_download
    revision = HfApi().model_info(REPOSITORY, revision=args.revision).sha
    snapshot_download(REPOSITORY, revision=revision, local_dir=args.model_dir,
                      allow_patterns=sorted(REQUIRED | {'README.md'}))
    files = {name: file_info(args.model_dir / name) for name in sorted(REQUIRED | {'README.md'})}
    manifest = {'repository': REPOSITORY, 'revision': revision, 'format': 'safetensors', 'files': files}
    (args.model_dir / 'model_manifest.json').write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    verify_model(args.model_dir)
    print(json.dumps(manifest, ensure_ascii=False))


if __name__ == '__main__':
    main()
