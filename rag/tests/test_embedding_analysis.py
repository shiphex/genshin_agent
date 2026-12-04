"""Offline ranking analysis contracts; no model, index, or local corpus required."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from rag.scripts import analyze_embedding_retrieval as analysis


def fixture():
    corpus = [dict(id=f'p{i}', title='test', text='evidence', source_file='parsed/a.json',
                   source_pointer=pointers) for i, pointers in
              [(1, ['/a', '/b']), (2, ['/a']), (3, ['/c'])]]
    questions = [dict(id='q1', question='test', type='fact', difficulty='easy',
                      sources=[dict(file='parsed/a.json', pointer=p) for p in ['/a', '/b', '/b', '/missing']]),
                 dict(id='q2', question='test2', type='fact', difficulty='easy', sources=[])]
    document = dict(version='test', dataset='test', source_snapshot='test', questions=questions)
    rankings = [dict(arm=arm, question_id=q['id'], question=q['question'],
                     protocol_id=analysis.evaluation.PROTOCOL_ID, execution_status='completed',
                     ranking=[dict(id=pid) for pid in ids])
                for arm, ids in [('A', ['p1', 'p2', 'p3']), ('E2', ['p3', 'p2', 'p1'])]
                for q in questions]
    classes = [dict(question_id=q['id'], primary_type='fact', tags=['fact', 'dialogue'], reason='manual')
               for q in questions]
    return document, corpus, rankings, classes


class AnalysisTests(unittest.TestCase):
    def analyze(self, data=None, ks=(1, 2, 3)):
        return analysis.analyze(*(data or fixture()), ks=ks, candidate_k=3)

    def test_exact_locations_deduplicate_and_keep_missing_and_unscored(self):
        summary, rows = self.analyze()
        first = rows[0]['by_k']['1']
        self.assertEqual(first['A']['matched_locations'], 2)
        self.assertEqual(first['A']['annotated_locations'], 3)
        self.assertEqual(first['A']['coverage_at_k'], 2 / 3)
        self.assertEqual(rows[0]['corpus_status'], 'partial_unmapped')
        self.assertIsNone(rows[1]['by_k']['1']['A']['coverage_at_k'])
        metrics = summary['overall']['1']['A']
        self.assertEqual(metrics['scored_questions'], 1)
        self.assertEqual(metrics['unscored_questions'], 1)
        self.assertEqual(metrics['annotated_locations'], 3)
        self.assertEqual(summary['availability']['reachable_locations'], 2)

    def test_unresolved_source_never_matches_even_when_pointer_exists(self):
        data = fixture()
        data[0]['questions'][0]['sources'][0]['migration_status'] = 'unresolved'
        summary, rows = self.analyze(data)
        self.assertEqual(rows[0]['by_k']['3']['A']['matched_locations'], 1)
        self.assertEqual(summary['availability']['reachable_locations'], 1)

    def test_monotonicity_pairing_and_nonexclusive_tag_groups(self):
        summary, rows = self.analyze()
        self.assertEqual(rows[0]['by_k']['1']['e2_minus_a_matched'], -2)
        self.assertEqual(rows[0]['by_k']['2']['e2_minus_a_matched'], -1)
        self.assertEqual(rows[0]['by_k']['3']['e2_minus_a_matched'], 0)
        self.assertEqual(summary['by_primary']['fact']['question_count'], 2)
        self.assertEqual(summary['by_tag']['fact']['question_count'], 2)
        self.assertEqual(summary['by_tag']['dialogue']['question_count'], 2)
        self.assertEqual(summary['overall']['1']['comparison']['a_only_locations'], 2)

    def test_incomplete_duplicate_or_mismatched_ranking_rejected(self):
        for change in ('missing', 'duplicate_id', 'unknown_parent', 'question', 'protocol', 'duplicate_row'):
            with self.subTest(change=change):
                data = deepcopy(fixture())
                ranking = data[2][0]
                if change == 'missing':
                    data[2].pop()
                elif change == 'duplicate_id':
                    ranking['ranking'][1]['id'] = 'p1'
                elif change == 'unknown_parent':
                    ranking['ranking'][0]['id'] = 'unknown'
                elif change == 'question':
                    ranking['question'] = 'changed'
                elif change == 'protocol':
                    ranking['protocol_id'] = 'different'
                else:
                    data[2].append(deepcopy(ranking))
                with self.assertRaises(ValueError):
                    self.analyze(data)

    def test_classification_missing_duplicate_unknown_or_invalid_rejected(self):
        for change in ('missing', 'duplicate', 'unknown', 'primary', 'tag', 'empty_reason'):
            with self.subTest(change=change):
                data = deepcopy(fixture())
                classes = data[3]
                if change == 'missing':
                    classes.pop()
                elif change == 'duplicate':
                    classes.append(deepcopy(classes[0]))
                elif change == 'unknown':
                    classes[0]['question_id'] = 'unknown'
                elif change == 'primary':
                    classes[0]['primary_type'] = 'unknown'
                elif change == 'tag':
                    classes[0]['tags'] = ['unknown']
                else:
                    classes[0]['reason'] = ''
                with self.assertRaises(ValueError):
                    self.analyze(data)

    def test_top5_must_reproduce_historical_details(self):
        data = fixture()
        data[2][0]['source_location'] = {'incorrect': True}
        with self.assertRaisesRegex(ValueError, 'Top5'):
            analysis.analyze(*data, ks=(5,), candidate_k=3)

    def test_case_selection_prefers_top5_then_deeper_and_ties_by_id(self):
        summary, rows = self.analyze()
        # Small synthetic K values exercise the same selection algorithm.
        cases = analysis.select_cases(rows, ks=(1, 2, 3))
        self.assertEqual(len(cases), 1)
        self.assertEqual((cases[0]['question_id'], cases[0]['kind'], cases[0]['k']), ('q1', 'regression', 1))

    def test_case_selection_uses_coverage_not_raw_field_count(self):
        def row(qid, changes):
            return dict(question_id=qid, primary_type='fact', by_k={str(k): dict(
                e2_minus_a_matched=delta, A=dict(annotated_locations=total), a_only=[], e2_only=[])
                for k, delta, total in changes})
        rows = [row('z', [(5, 1, 1), (20, -1, 1), (100, 0, 1)]),
                row('a', [(5, 3, 4), (20, 0, 4), (100, 0, 4)]),
                row('b', [(5, 1, 1), (20, 0, 1), (100, 0, 1)])]
        selected = analysis.select_cases(rows)
        self.assertEqual(selected[0]['question_id'], 'b')  # Coverage=1 beats .75, then ID wins.
        self.assertEqual((selected[1]['question_id'], selected[1]['k']), ('z', 20))


class ProvenanceTests(unittest.TestCase):
    def test_run_artifact_tampering_and_traversal_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ('results.jsonl', 'summary.json'):
                (root / name).write_text('{}', encoding='utf-8')
            manifest = dict(purpose='embedding', execution_status='completed',
                parameters=dict(action='evaluate', candidate_k=100, protocol_id=analysis.evaluation.PROTOCOL_ID),
                metadata=dict(artifacts={name: analysis.sha(root / name) for name in ('results.jsonl', 'summary.json')}))
            analysis.write(root / 'run_manifest.json', manifest)
            analysis.verify_run(root)
            (root / 'results.jsonl').write_text('changed', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'artifact'):
                analysis.verify_run(root)
            manifest['metadata']['artifacts'] = {'results.jsonl': analysis.sha(root / 'results.jsonl'),
                                                'summary.json': analysis.sha(root / 'summary.json'), '../escape': '0'}
            (root / 'run_manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'artifact'):
                analysis.verify_run(root)

    def test_raw_quote_parent_membership_hash_and_review_scope(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'snapshot'
            (root / 'parsed').mkdir(parents=True)
            raw_file = root / 'parsed/a.json'
            raw_file.write_text('{"text":"proof"}', encoding='utf-8')
            parent = dict(schema_version=2, id='p', text='proof',
                source=dict(file='parsed/a.json', file_sha256=analysis.sha(raw_file)),
                content=dict(turns=[], sections=[dict(pointer='/text', text='proof', span=dict(start=0,end=5))]))
            selection = [dict(question_id='q', k=5)]
            rankings = [dict(question_id='q', arm=arm, ranking=[dict(id='p')]) for arm in ('A', 'E2')]
            review = dict(reviewer='AI', independence_limitation='not independent', cases=[dict(
                question_id='q', k=5, judgment='gain', reason='source supports fact', evidence=[dict(
                    parent_id='p', file='parsed/a.json', pointer='/text', quote='proof', span=dict(start=0,end=5))])])
            files = analysis.validate_reviews(deepcopy(review), selection, dict(source_snapshot='snapshot'), [parent], rankings, root)
            self.assertEqual(files[raw_file], analysis.sha(raw_file))
            for mutation in ('span', 'locator', 'scope', 'hash', 'snapshot'):
                with self.subTest(mutation=mutation):
                    bad = deepcopy(review)
                    document = dict(source_snapshot='snapshot')
                    changed_parent = deepcopy(parent)
                    if mutation == 'span':
                        bad['cases'][0]['evidence'][0]['span']['start'] = 1
                    elif mutation == 'locator':
                        bad['cases'][0]['evidence'][0]['pointer'] = '/different'
                    elif mutation == 'scope':
                        bad['cases'] = []
                    elif mutation == 'hash':
                        changed_parent['source']['file_sha256'] = '0'
                    else:
                        document['source_snapshot'] = 'wrong'
                    with self.assertRaises(ValueError):
                        analysis.validate_reviews(bad, selection, document, [changed_parent], rankings, root)

    def test_cli_seals_separate_offline_output_and_refuses_reuse(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'rag').mkdir()
            (root / 'rag/catalog.json').write_text(json.dumps(dict(schema_version=2,baseline_id='test',files={},datasets={})), encoding='utf-8')
            document, corpus, rankings, classes = fixture()
            for i in range(4,101):
                corpus.append(dict(id=f'p{i}',title='test',text='other',source_file='parsed/a.json',source_pointer=[f'/other/{i}']))
            for row in rankings:
                row['ranking'] += [dict(id=f'p{i}') for i in range(4,101)]
                q = next(q for q in document['questions'] if q['id']==row['question_id'])
                byid = {r['id']:r for r in corpus}
                row['source_location'] = analysis.evaluation.score_locations(q['sources'],
                    [byid[h['id']] for h in row['ranking'][:5]],analysis.evaluation.corpus_locations(corpus))
            original = root / 'old'
            original.mkdir()
            cpath, qpath = root / 'corpus.jsonl', root / 'questions.json'
            cpath.write_text(''.join(json.dumps(c)+'\n' for c in corpus),encoding='utf-8')
            analysis.write(qpath, document)
            (original / 'results.jsonl').write_text(''.join(json.dumps(r)+'\n' for r in rankings),encoding='utf-8')
            analysis.write(original / 'summary.json', {})
            analysis.write(original / 'run_manifest.json',dict(purpose='embedding',execution_status='completed',
                parameters=dict(action='evaluate',candidate_k=100,protocol_id=analysis.evaluation.PROTOCOL_ID,
                                corpus=str(cpath),questions=str(qpath)),
                inputs=[dict(path=str(p),bytes=p.stat().st_size,sha256=analysis.sha(p)) for p in (qpath,cpath)],
                metadata=dict(artifacts={name:analysis.sha(original/name) for name in ('results.jsonl','summary.json')})))
            label_path=root/'labels.json'
            analysis.write(label_path,dict(schema_version=1,methodology='manual before grouping',questions=classes,
                questions_sha256=analysis.sha(qpath),retrieval_manifest_sha256=analysis.sha(original/'run_manifest.json')))
            label_path.write_bytes(label_path.read_bytes().replace(b'\n', b'\r\n'))
            output=root/'rag/data/outputs/embedding/r001'
            args=['--retrieval-run',str(original),'--classifications',str(label_path),'--output-dir',str(output)]
            inputs_before={p:analysis.sha(p) for p in (cpath,qpath,label_path,original/'run_manifest.json',original/'results.jsonl')}
            with patch.object(analysis,'PROJECT',root), patch('sys.stdout'), patch('sys.stderr'):
                self.assertEqual(analysis.main(args),0)
                saved=analysis.read(output/'run_manifest.json')
                self.assertEqual(saved['execution_status'],'completed')
                self.assertEqual(saved['review_status'],'not_reviewed')
                self.assertEqual(analysis.read(output/'summary.json')['retrieval_calls'],0)
                self.assertEqual((output/'classifications.json').read_bytes(),label_path.read_bytes())
                for name,digest in saved['metadata']['artifacts'].items():
                    self.assertEqual(analysis.sha(output/name),digest)
                self.assertEqual(analysis.main(args),1)
                real_analyze = analysis.analyze
                original_corpus = cpath.read_bytes()
                def changed_during_analysis(*values, **options):
                    result = real_analyze(*values, **options)
                    cpath.write_bytes(original_corpus + b'\n')
                    return result
                with patch.object(analysis, 'analyze', side_effect=changed_during_analysis):
                    self.assertEqual(analysis.main(args[:-1]+[str(output.with_name('r002'))]),1)
                self.assertFalse(output.with_name('r002').exists())
                cpath.write_bytes(original_corpus)
            self.assertEqual(inputs_before,{p:analysis.sha(p) for p in inputs_before})

    def test_availability_notes_cover_all_unmapped_positions(self):
        # This contract is independent of corpus/model setup.
        rows=[dict(question_id='q',by_k={'5':dict(A=dict(sources=[dict(file='parsed/a.json',pointer='/genre',in_corpus=False)]))})]
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            (root/'parsed').mkdir()
            (root/'parsed/a.json').write_text('{"genre":"history"}',encoding='utf-8')
            note=dict(question_id='q',file='parsed/a.json',pointer='/genre',reason='metadata not indexed',
                      evidence=[dict(file='parsed/a.json',pointer='/genre',quote='history',span=dict(start=0,end=7))])
            analysis.validate_availability_reviews([note],rows,root)
            with self.assertRaises(ValueError):
                analysis.validate_availability_reviews([],rows,root)
            note['evidence'][0]['file']='../outside.json'
            with self.assertRaises(ValueError):
                analysis.validate_availability_reviews([note],rows,root)


if __name__ == '__main__':
    unittest.main()
