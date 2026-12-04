"""Frozen input bytes must survive Git staging and checkout on either platform."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


PROJECT = Path(__file__).resolve().parents[2]
INPUTS = ('rag/eval/questions.json', 'rag/eval/review20.json', 'rag/eval/smoke/questions.jsonl')


class BaselineCheckoutTests(unittest.TestCase):
    def test_frozen_inputs_keep_catalog_bytes_across_git_checkouts(self):
        catalog = json.loads((PROJECT / 'rag/catalog.json').read_text(encoding='utf-8'))
        env = {key: value for key, value in os.environ.items()
               if key not in {'GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE'}}
        env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            def git(*args):
                return subprocess.run(['git', '-C', str(root), *args], env=env,
                                      capture_output=True, check=True, timeout=20)
            git('init', '-q')
            git('config', 'core.autocrlf', 'true')
            (root / '.gitattributes').write_bytes((PROJECT / '.gitattributes').read_bytes())
            for name in INPUTS:
                target = root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                data = (PROJECT / name).read_bytes()
                self.assertEqual(hashlib.sha256(data).hexdigest(), catalog['files'][name]['sha256'], name)
                target.write_bytes(data)
            git('add', '--', '.gitattributes', *INPUTS)
            for autocrlf in ('false', 'true'):
                git('config', 'core.autocrlf', autocrlf)
                checkout = root / ('checkout-' + autocrlf)
                checkout.mkdir()
                git('checkout-index', '--all', '--force', '--prefix=' + checkout.as_posix() + '/')
                for name in INPUTS:
                    with self.subTest(autocrlf=autocrlf, path=name):
                        data = (checkout / name).read_bytes()
                        self.assertEqual(hashlib.sha256(data).hexdigest(), catalog['files'][name]['sha256'])
                        self.assertEqual(len(data), catalog['files'][name]['bytes'])
