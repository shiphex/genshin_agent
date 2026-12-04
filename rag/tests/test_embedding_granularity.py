"""Granularity control experiment: lossless chunks, paired metrics and reuse identity."""
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch

from rag.scripts import embedding_granularity as g
from rag.scripts import embedding_probe as p
from rag.tests.test_embedding_analysis import fixture
from rag.tests.test_embedding_chunking import CharacterTokenizer, record, section, speech
from rag.scripts.embedding_chunking import make_children, audit_children


class GranularityTests(unittest.TestCase):
    def test_compare_rejects_non_protocol_rounds_before_loading_or_reserving(self):
        with patch.object(p, 'load_run') as load_run, patch.object(p, 'new_run') as new_run:
            with self.assertRaises(ValueError):
                g.compare(SimpleNamespace(rounds=1))
            load_run.assert_not_called()
            new_run.assert_not_called()

    def test_recommendation_requires_case_gain_and_frozen_gates(self):
        summary = dict(quality_gates=dict(macro=True, hit=True, weak_groups=True))
        perf = dict(resource_gates=dict(vector=True, uss=True, p95=True), online_top5_mismatches=[])
        reviews = dict(cases=[dict(judgment='tie')], substantive_gain_confirmed=True)
        self.assertEqual(g.choose_recommendation(summary, perf, reviews), 3)
        reviews['cases'] = [dict(judgment='gain')]
        self.assertEqual(g.choose_recommendation(summary, perf, reviews), 1)
        summary['quality_gates']['macro'] = False
        self.assertEqual(g.choose_recommendation(summary, perf, reviews), 2)

    def test_e3_limit_prefixes_and_complete_partition(self):
        row = record(turns=[speech('speaker', 'a。' * 400)])
        children = make_children(row, CharacterTokenizer(), 'e3', 256)
        self.assertTrue(audit_children(row, children)['ok'])
        self.assertGreater(len(children), 1)
        self.assertTrue(all(c['tokens'] <= 256 for c in children))
        self.assertTrue(all(c['input_text'].startswith('题\nspeaker：') for c in children))

    def test_e3_short_parent_and_e2_unchanged(self):
        row = record(sections=[section('x' * 252)])
        a, = make_children(row, CharacterTokenizer(), 'e2')
        b, = make_children(row, CharacterTokenizer(), 'e3', 256)
        self.assertEqual(a['input_text'], b['input_text'])
        self.assertEqual(b['tokens'], 256)
        self.assertNotEqual(a['child_id'], b['child_id'])
        row = record(sections=[section('x' * 253)])
        self.assertEqual(len(make_children(row, CharacterTokenizer(), 'e2')), 1)
        self.assertGreater(len(make_children(row, CharacterTokenizer(), 'e3', 256)), 1)

    def test_prefix_budget_failure_is_explicit(self):
        row = record(sections=[section('body')], title='x' * 256)
        with self.assertRaisesRegex(ValueError, 'no room'):
            make_children(row, CharacterTokenizer(), 'e3', 256)

    def test_three_arm_metrics_keep_denominators_and_old_contract(self):
        doc, corpus, rankings, classes = fixture()
        for row in rankings:
            q = next(q for q in doc['questions'] if q['id'] == row['question_id'])
            byid = {r['id']: r for r in corpus}
            row['source_location'] = p.evaluation.score_locations(q['sources'],
                [byid[h['id']] for h in row['ranking']], p.evaluation.corpus_locations(corpus))
        third = [dict(deepcopy(r), arm='E3') for r in rankings if r['arm'] == 'A']
        summary, rows = g.analyze(doc, corpus, rankings + third, classes, ks=(1,2,3), candidate_k=3)
        self.assertEqual(summary['overall']['1']['E3']['matched_locations'], 2)
        self.assertEqual(summary['overall']['1']['E3']['annotated_locations'], 3)
        self.assertEqual(summary['overall']['1']['comparison']['improved_questions'], 1)
        self.assertEqual(summary['availability']['reachable_locations'], 2)
        self.assertEqual(rows[0]['by_k']['1']['e3_minus_e2_matched'], 2)
        with self.assertRaises(ValueError):
            g.analyze(doc, corpus, rankings + third[:-1], classes, ks=(1,), candidate_k=3)

    def test_selection_prefers_top5_then_normalized_delta_and_id(self):
        def row(qid, ds):
            return dict(question_id=qid, primary_type='fact', by_k={str(k):dict(
                e3_minus_e2_matched=d, E2={'annotated_locations':n}, e2_only=[], e3_only=[])
                for k,d,n in ds})
        rows=[row('z',[(5,1,1),(20,0,1),(100,0,1)]),
              row('a',[(5,3,4),(20,-1,4),(100,0,4)]),
              row('b',[(5,1,1),(20,0,1),(100,0,1)])]
        selected=g.select_cases(rows, fixed=())
        self.assertEqual([(r['question_id'],r['k']) for r in selected], [('b',5),('a',20)])

    def test_bootstrap_deterministic_and_constant_difference(self):
        result=g.bootstrap([.1]*10)
        self.assertAlmostEqual(result['lower'], .1)
        self.assertEqual(result, g.bootstrap([.1]*10))

    def test_input_buckets_and_unchanged_parent_can_change_rank(self):
        def c(pid,key):
            return dict(parent_id=pid,input_key=key)
        result=g.chunk_diagnostics([c('a','1'),c('b','2'),c('c','3'),c('c','4')],
            [c('a','1'),c('b','5'),c('b','6'),c('c','7'),c('c','8')])
        self.assertEqual([r['bucket'] for r in result],['identical_inputs','newly_split','refined'])
        with self.assertRaises(ValueError):
            g.chunk_diagnostics([c('a','1')],[c('b','1')])

    def test_fixed_and_generated_cases_merge_ks_without_losing_selection(self):
        row=dict(question_id='q',primary_type='fact',by_k={str(k):dict(e3_minus_e2_matched=d,
            E2={'annotated_locations':2},e2_only=[],e3_only=[]) for k,d in ((5,0),(20,1),(100,0))})
        selected=g.select_cases([row],fixed=('q',))
        self.assertEqual(len(selected),1)
        self.assertEqual(selected[0]['ks'],[5,20])
        self.assertEqual(len(selected[0]['selection_reasons']),2)

    def test_review_requires_all_criteria_and_exact_raw_quote(self):
        from rag.scripts import corpus_schema as schema
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)/'snapshot'; (root/'parsed').mkdir(parents=True)
            p.write(root/'parsed/a.json',{'text':'proof'})
            parent=dict(schema_version=2,id='p',text='proof',source=dict(file='parsed/a.json',
                file_sha256=p.sha(root/'parsed/a.json')),content=dict(turns=[],sections=[dict(pointer='/text',text='proof',span=dict(start=0,end=5))]))
            doc=dict(source_snapshot='snapshot',questions=[dict(id='q',criteria=['criterion'])])
            rankings=[dict(arm=arm,question_id='q',ranking=[dict(id='p',winning_child_id='c')]) for arm in ('A','E2','E3')]
            children={arm:[dict(child_id='c',parent_id='p',input_text='proof')] for arm in ('E2','E3')}
            review=dict(reviewer='AI',independence_limitation='sample',cases=[dict(question_id='q',judgment='tie',
                reason='same',parent_assessment='same',child_assessment='same',context_assessment='same',
                criteria=[dict(criterion='criterion',E2='supported',E3='supported',reason='proof')],
                evidence=[dict(parent_id='p',file='parsed/a.json',pointer='/text',quote='proof',span=dict(start=0,end=5))])])
            selection=[dict(question_id='q',ks=[5])]
            self.assertEqual(len(g.validate_reviews(deepcopy(review),selection,doc,[parent],rankings,children,root)),1)
            for mutation in ('criteria','quote','hash','duplicate','snapshot'):
                bad=deepcopy(review); par=deepcopy(parent); document=deepcopy(doc)
                if mutation=='criteria': bad['cases'][0]['criteria']=[]
                elif mutation=='quote': bad['cases'][0]['evidence'][0]['quote']='wrong'
                elif mutation=='hash': par['source']['file_sha256']='wrong'
                elif mutation=='duplicate': bad['cases'].append(deepcopy(bad['cases'][0]))
                else: document['source_snapshot']='other'
                with self.subTest(mutation=mutation),self.assertRaises(ValueError):
                    g.validate_reviews(bad,selection,document,[par],rankings,children,root)

    def test_reuse_rejects_corrupt_input_key_and_encodes_only_missing(self):
        try:
            import numpy as np
        except ImportError:
            self.skipTest('optional NumPy dependency absent')
        encoder=Mock(identity={'model':'same'})
        encoder.encode.side_effect=lambda texts, **kw: np.full((len(texts),512),1/np.sqrt(512),dtype=np.float32)
        def child(text):
            c=dict(input_text=text,token_ids_sha256=p.digest([text]))
            c['input_key']=g.input_key(c,encoder.identity)
            return c
        old=[child('same')]; new=[child('same'),child('new')]
        matrix=np.full((1,512),1/np.sqrt(512),dtype=np.float32)
        vectors, mapping=g.reuse_vectors(encoder,new,old,matrix)
        self.assertTrue(np.array_equal(vectors[0],matrix[0]))
        encoder.encode.assert_called_once_with(['new'],batch_size=8,truncation=False)
        self.assertEqual(mapping,[{'row':0,'source_row':0}])
        old[0]['input_text']='tampered'
        with self.assertRaisesRegex(ValueError,'input key'):
            g.reuse_vectors(encoder,new,old,matrix)

    def test_reuse_all_rows_performs_no_forward_and_model_changes_fail(self):
        try:
            import numpy as np
        except ImportError:
            self.skipTest('optional NumPy dependency absent')
        encoder=Mock(identity={'model':'old'})
        child=dict(input_text='same',token_ids_sha256=p.digest([1,2,3]))
        child['input_key']=g.input_key(child,encoder.identity)
        matrix=np.full((1,512),1/np.sqrt(512),dtype=np.float32)
        vectors,mapping=g.reuse_vectors(encoder,[child],[child],matrix)
        encoder.encode.assert_not_called()
        self.assertEqual(mapping,[dict(row=0,source_row=0)])
        self.assertTrue(np.array_equal(vectors,matrix))
        encoder.identity={'model':'changed'}
        with self.assertRaisesRegex(ValueError,'identity'):
            g.reuse_vectors(encoder,[child],[child],matrix)

    def test_resource_budget_crossing_is_uncertain_even_if_pooled_p95_passes(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); e2=root/'e2'; e3=root/'e3'
            for path,size in ((e2,10),(e3,15)):
                path.mkdir(); (path/'vectors.npy').write_bytes(b'x'*size)
            (root/'performance').mkdir()
            jobs=[]
            for arm in ('E2','E3'):
                for n in (1,2):
                    name=f'{n}-{arm}'; target=root/'performance'/name; target.mkdir()
                    p.write(target/'phases.json',dict(memory=dict(before_queries=dict(rss_bytes=100,uss_bytes=90))))
                    p.write(target/'samples.json',[dict(question_id='q',ids=['p'],phase='steady')])
                    jobs.append(dict(arm=arm,round=n,resources=False,directory=name))
            p.write(root/'performance/summary.json',dict(jobs=jobs,
                arms={arm:dict(steady=dict(total_seconds=dict(p95=v))) for arm,v in (('E2',1),('E3',1.1))},
                rounds={'1':{'E2':{'p95':1},'E3':{'p95':1.1}},'2':{'E2':{'p95':1},'E3':{'p95':1.3}}}))
            result=g.performance_comparison(root,e2,e3,[dict(arm=arm,question_id='q',ranking=[dict(id='p')]) for arm in ('E2','E3')])
            self.assertTrue(result['p95_budget_uncertain'])
            self.assertFalse(result['resource_gates']['p95'])
            self.assertEqual(result['online_top5_mismatches'],[])


if __name__ == '__main__':
    unittest.main()
