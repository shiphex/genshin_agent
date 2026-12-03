"""Fixed E2/E3 granularity experiment; original A/E2 results remain read-only."""
from collections import Counter, defaultdict
from copy import deepcopy
from pathlib import Path
import random
import statistics
import time

try:
    from . import embedding_probe as p, analyze_embedding_retrieval as a
except ImportError:
    import embedding_probe as p
    import analyze_embedding_retrieval as a

FIXED_CASES = ('gq2-013', 'gq2-049', 'gq2-065', 'gq2-072', 'gq2-100', 'gq2-109', 'gq2-027')
PROTOCOL = dict(schema_version=1, hypothesis='H2', document_max_tokens=256, model_max_tokens=512,
    overlap=0, k_values=list(a.KS), fixed_cases=list(FIXED_CASES), bootstrap_replicates=10000,
    bootstrap_seed=20261203, macro_gain_min=.05, hit_must_not_decrease=True,
    causal_synthesis_must_not_decrease=True, causal_or_synthesis_gain_min=.05,
    vector_file_ratio_max=2., online_p95_ratio_max=1.25, uss_delta_max_bytes=256*1024**2,
    selection='per primary: gain, regression, tie_different_sources; first eligible K=5,20,100; '
              'descending absolute normalized Coverage delta, then question ID; deduplicate IDs; retain all selected K',
    semantic_gate='confirm added substantive arguments; source-location gains alone cannot justify option 1',
    uncertainty='report paired question bootstrap separately; performance crossing a budget is inconclusive',
    prohibited='no BM25 rerun, model change, overlap, fusion tuning, quantization, answer evaluation or baseline promotion')


def input_key(child, encoder_identity):
    return p.digest({'input_text': child['input_text'], 'encoder': encoder_identity,
                     'token_ids_sha256': child['token_ids_sha256']})


def reuse_vectors(encoder, children, previous, matrix):
    """One in-memory lookup; copy verified original FP32 rows, encode only missing rows."""
    import numpy as np
    if matrix.dtype != np.float32 or matrix.shape != (len(previous), 512):
        raise ValueError('reused vector array contract differs')
    if not np.allclose(np.linalg.norm(matrix, axis=1), 1, rtol=1e-4, atol=1e-5):
        raise ValueError('reused vectors must be finite unit FP32 rows')
    lookup = {}
    for i, child in enumerate(previous):
        if child['input_key'] != input_key(child, encoder.identity):
            raise ValueError('reused input key differs from text/encoder/token identity')
        if child.get('row', i) != i:
            raise ValueError('reused vector row mapping differs')
        lookup.setdefault(child['input_key'], i)
    vectors = np.empty((len(children), 512), dtype=np.float32)
    reused, missing = [], []
    for i, child in enumerate(children):
        key = input_key(child, encoder.identity)
        if key != child['input_key']:
            raise ValueError('new input key differs from encoding identity')
        j = lookup.get(key)
        if j is None:
            missing.append(i)
        else:
            if any(child[k] != previous[j][k] for k in ('input_text', 'token_ids_sha256')):
                raise ValueError('matching input key has different text or tokens')
            vectors[i] = matrix[j]
            reused.append(dict(row=i, source_row=j))
    if missing:
        vectors[missing] = encoder.encode([children[i]['input_text'] for i in missing],
                                         batch_size=8, truncation=False)
    return vectors, reused


def bootstrap(differences):
    values = list(differences)
    if not values:
        return dict(n=0, lower=None, upper=None)
    rng = random.Random(PROTOCOL['bootstrap_seed'])
    n = len(values)
    means = sorted(sum(values[rng.randrange(n)] for _ in range(n))/n
                   for _ in range(PROTOCOL['bootstrap_replicates']))
    return dict(n=n, mean=sum(values)/n, lower=means[249], upper=means[9749],
                method='paired question percentile bootstrap; diagnostic sample, not population guarantee',
                seed=PROTOCOL['bootstrap_seed'], replicates=len(means))


def aggregate(rows, ks):
    result = {}
    for k in ks:
        pairs = [r['by_k'][str(k)] for r in rows]
        metrics = {arm: a.metrics([r[arm] for r in pairs]) for arm in ('A', 'E2', 'E3')}
        counts = Counter()
        for pair in pairs:
            left, right = a.locations(pair['E2']), a.locations(pair['E3'])
            counts.update(improved_questions=int(len(right)>len(left)),
                          regressed_questions=int(len(right)<len(left)), tied_questions=int(len(right)==len(left)),
                          e2_only_locations=len(left-right), e3_only_locations=len(right-left),
                          shared_locations=len(left&right))
        counts['e3_minus_e2'] = {key: metrics['E3'][key]-metrics['E2'][key]
            if metrics['E3'][key] is not None else None for key in
            ('hit_at_k', 'macro_coverage_at_k', 'micro_coverage_at_k')}
        result[str(k)] = {**metrics, 'comparison': dict(counts)}
    return result


def analyze(document, corpus, rankings, classes, *, ks=a.KS, candidate_k=100):
    """Use the unchanged r009 scorer twice, validating all three complete parent rankings."""
    old_summary, old_rows = a.analyze(document, corpus, rankings, classes, ks=ks, candidate_k=candidate_k)
    remapped = [dict(r, arm='A' if r['arm']=='E2' else 'E2') for r in rankings if r['arm'] in ('E2','E3')]
    _, paired_rows = a.analyze(document, corpus, remapped, classes, ks=ks, candidate_k=candidate_k)
    rows = []
    for old, paired in zip(old_rows, paired_rows, strict=True):
        row = {k:v for k,v in old.items() if k not in ('by_k','first_hit_rank')}
        row['by_k'] = {}
        for k in ks:
            pair = paired['by_k'][str(k)]
            row['by_k'][str(k)] = dict(A=old['by_k'][str(k)]['A'], E2=pair['A'], E3=pair['E2'],
                e3_minus_e2_matched=pair['e2_minus_a_matched'],
                e3_minus_e2_coverage=pair['e2_minus_a_coverage'],
                e2_only=pair['a_only'], e3_only=pair['e2_only'], shared=pair['shared'])
        row['first_hit_rank'] = {**old['first_hit_rank'], 'E3':paired['first_hit_rank']['E2']}
        rows.append(row)
    summary = dict(schema_version=1, protocol_id=p.evaluation.PROTOCOL_ID, k_values=list(ks),
        question_count=len(rows), overall=aggregate(rows,ks), availability=old_summary['availability'],
        by_primary={}, by_tag={}, by_corpus_status={}, quality_query_encoding_calls=0,
        llm_answer_calls=0, semantic_coverage='representative_AI_review_pending', answer_correctness='not_evaluated')
    for target, labels, predicate in (
        ('by_primary',a.PRIMARY,lambda r,l:r['primary_type']==l),
        ('by_tag',a.TAGS,lambda r,l:l in r['tags']),
        ('by_corpus_status',sorted({r['corpus_status'] for r in rows}),lambda r,l:r['corpus_status']==l)):
        for label in labels:
            selected=[r for r in rows if predicate(r,label)]
            summary[target][label]=dict(question_count=len(selected),question_ids=[r['question_id'] for r in selected],
                                       metrics=aggregate(selected,ks))
    if 5 in ks:
        summary['top5_paired_macro_bootstrap']=bootstrap([r['by_k']['5']['e3_minus_e2_coverage']
            for r in rows if r['by_k']['5']['e3_minus_e2_coverage'] is not None])
    return summary, rows


def select_cases(rows, fixed=FIXED_CASES):
    byid={r['question_id']:r for r in rows}
    selected={}
    def add(qid,k,reason):
        item=selected.setdefault(qid,dict(question_id=qid,k=k,ks=[],selection_reasons=[]))
        if k not in item['ks']:
            item['ks'].append(k)
        item['selection_reasons'].append(reason)
    for qid in fixed:
        if qid not in byid:
            raise ValueError('missing fixed review case: '+qid)
        add(qid,5,'fixed_representative')
    for primary in a.PRIMARY:
        for kind in ('gain','regression','tie_different_sources'):
            for k in (5,20,100):
                eligible=[]
                for row in rows:
                    if row['primary_type']!=primary:
                        continue
                    pair=row['by_k'][str(k)]
                    delta=pair['e3_minus_e2_matched']
                    if ((kind=='gain' and delta>0) or (kind=='regression' and delta<0) or
                        (kind=='tie_different_sources' and delta==0 and pair['e2_only'] and pair['e3_only'])):
                        eligible.append((-abs(delta)/pair['E2']['annotated_locations'],row['question_id']))
                if eligible:
                    add(min(eligible)[1],k,primary+':'+kind)
                    break
    return list(selected.values())


def chunk_diagnostics(left, right):
    groups=[]
    for children in (left,right):
        grouped=defaultdict(list)
        for c in children:
            grouped[c['parent_id']].append(c)
        groups.append(grouped)
    if groups[0].keys()!=groups[1].keys():
        raise ValueError('E2/E3 parent sets differ')
    result=[]
    for pid, before in groups[0].items():
        after=groups[1][pid]
        equal=[c['input_key'] for c in before]==[c['input_key'] for c in after]
        bucket='identical_inputs' if equal else 'newly_split' if len(before)==1 else 'refined'
        result.append(dict(parent_id=pid,bucket=bucket,e2_children=len(before),e3_children=len(after)))
    return result


def quality_gates(summary):
    top=summary['overall']['5']
    changes={key:summary['by_primary'][key]['metrics']['5']['comparison']['e3_minus_e2']['macro_coverage_at_k']
             for key in ('causal','synthesis')}
    return dict(macro=top['comparison']['e3_minus_e2']['macro_coverage_at_k']>=PROTOCOL['macro_gain_min'],
                hit=top['E3']['hit_questions']>=top['E2']['hit_questions'],
                weak_groups=all(v>=0 for v in changes.values()) and max(changes.values())>=.05,
                weak_group_deltas=changes)


def compare(args):
    if args.rounds != 5:
        raise ValueError('granularity protocol requires exactly five performance rounds')
    try:
        from . import embedding as engine
    except ImportError:
        import embedding as engine
    engine.configure_threads()
    e2,m2=p.load_run(args.e2_run,'build'); e3,m3=p.load_run(args.e3_run,'build')
    reference,rm=p.load_run(args.reference_run,'evaluate')
    analysis,am=p.load_run(args.analysis_run,'analyze')
    if (m2['parameters']['variant']!='e2' or m3['parameters']['variant']!='e3' or
            Path(rm['parameters']['e2_run']).resolve()!=e2 or
            Path(am['parameters']['retrieval_run']).resolve()!=reference):
        raise ValueError('granularity source run pairing differs')
    cp=p.source_path(rm); qp=p.source_path(rm,'questions')
    for m in (m2,m3,rm,am):
        p.check_input(cp,m)
    p.check_input(qp,rm); p.check_input(qp,am)
    p.check_input(e2/'run_manifest.json',rm); p.check_input(e2/'index.json',rm)
    i2=p.read(e2/'index.json'); i3=p.read(e3/'index.json')
    if (i2['encoder']!=i3['encoder'] or i2['chunking']['max_tokens']!=512 or
            i3['chunking']!=dict(version=1,max_tokens=256,overlap=0) or
            p.read(e3/'protocol.json')!=PROTOCOL or
            m3['parameters']['granularity_protocol_sha256']!=p.digest(PROTOCOL)):
        raise ValueError('granularity encoder/chunking/protocol differs')
    classes_path=analysis/'classifications.json'; classes=p.read(classes_path)
    if classes['retrieval_manifest_sha256']!=p.sha(reference/'run_manifest.json') or classes['questions_sha256']!=p.sha(qp):
        raise ValueError('classification identity differs')
    inputs=[cp,qp,classes_path,*[r/'run_manifest.json' for r in (e2,e3,reference,analysis)],
            reference/'queries.npy',reference/'queries.json',e3/'protocol.json']
    params=dict(corpus=str(cp),questions=str(qp),e2_run=str(e2),e3_run=str(e3),
                reference_run=str(reference),analysis_run=str(analysis),rounds=args.rounds,
                protocol_id=p.evaluation.PROTOCOL_ID,granularity_protocol_sha256=p.digest(PROTOCOL),
                max_tokens=None,document_max_tokens={'E2':512,'E3':256},model_max_tokens=512)
    with p.new_run('compare-granularity',inputs,params,args.output_dir) as run:
        import numpy as np
        corpus_rows=p.bm25_probe.load_corpus(cp); doc=p.read(qp)
        rankings=[r for r in p.jsonl(reference/'results.jsonl') if r['arm'] in ('A','E2')]
        old_summary,old_rows=a.analyze(doc,corpus_rows,rankings,classes['questions'])
        old_summary.update(selected_cases=a.select_cases(old_rows),sample_review='AI_reviewed')
        if old_summary!=p.read(analysis/'summary.json'):
            raise ValueError('historical r009 summary not reproduced')
        query_info=p.read(reference/'queries.json')
        queries=np.load(reference/'queries.npy',allow_pickle=False)
        if (query_info['encoder']!=i3['encoder'] or query_info['questions_sha256']!=p.sha(qp) or
            query_info['ids']!=[q['id'] for q in doc['questions']] or
            queries.dtype!=np.float32 or queries.shape!=(len(doc['questions']),512)):
            raise ValueError('query identity, ordering or vector contract differs')
        corpus=dict(rows=corpus_rows,sha256=p.sha(cp))
        index=p.load_index(e3,corpus)
        available=p.evaluation.corpus_locations(corpus_rows)
        for question,query in zip(doc['questions'],queries,strict=True):
            start=time.perf_counter(); hits=index.search(query,100)
            rankings.append(p.result_row(question,'E3',hits,available,time.perf_counter()-start))
        summary,rows=analyze(doc,corpus_rows,rankings,classes['questions'])
        summary['quality_gates']=quality_gates(summary)
        summary['selected_cases']=select_cases(rows)
        (run/'classifications.json').write_bytes(classes_path.read_bytes())
        p.write(run/'protocol.json',PROTOCOL)
        for name,values in (('results',rankings),('metrics',rows)):
            with (run/(name+'.jsonl')).open('x',encoding='utf-8',newline='\n') as stream:
                for row in values:
                    p.append_row(stream,row)
        children2=p.jsonl(e2/'children.jsonl'); children3=p.jsonl(e3/'children.jsonl')
        diagnostics=chunk_diagnostics(children2,children3)
        p.write(run/'chunk-impact.json',dict(parent_buckets=dict(Counter(r['bucket'] for r in diagnostics)),parents=diagnostics))
        ranks=rank_diagnostics(doc,corpus_rows,rankings,diagnostics,children2,children3)
        p.write(run/'rank-changes.json',ranks)
        p.write(run/'case-selection.json',summary['selected_cases'])
        p.write(run/'summary.json',summary)
        del index,queries,children2,children3
        import gc
        gc.collect()
        p.performance(run,params,['E2','E3'],args.rounds)
        p.write(run/'performance-comparison.json',performance_comparison(run,e2,e3,rankings))
    return run


def rank_diagnostics(document,corpus,rankings,diagnostics,children2,children3):
    """Only Top100 ranks are known; unannotated parents are not assumed to be false evidence."""
    indexed={(r['arm'],r['question_id']):r for r in rankings}
    byid={r['id']:r for r in corpus}; groups={r['parent_id']:r for r in diagnostics}
    children={arm:{c['child_id']:c for c in cs} for arm,cs in (('E2',children2),('E3',children3))}
    available=p.evaluation.corpus_locations(corpus)
    result=[]
    for q in document['questions']:
        maps={arm:{h['id']:i for i,h in enumerate(indexed[arm,q['id']]['ranking'],1)} for arm in ('E2','E3')}
        locations={}
        for arm in ('A','E2','E3'):
            score=p.evaluation.score_locations(q['sources'],[byid[h['id']] for h in indexed[arm,q['id']]['ranking']],available)
            locations[arm]={(s['file'],s['pointer']):min((m['rank'] for m in s['matches']),default=None) for s in score['sources']}
        candidates=[]
        for pid in dict.fromkeys([h['id'] for arm in ('E2','E3') for h in indexed[arm,q['id']]['ranking']]):
            item={**groups[pid], 'ranks':{arm:maps[arm].get(pid) for arm in maps}, 'arms':{}}
            for arm in ('E2','E3'):
                if pid not in maps[arm]:
                    continue
                hit=indexed[arm,q['id']]['ranking'][maps[arm][pid]-1]
                child=children[arm][hit['winning_child_id']]
                match=p.evaluation.score_locations(q['sources'],[byid[pid]],available)
                item['arms'][arm]=dict(score=hit['score'],winning_child_id=child['child_id'],
                    parent_ranges=child['parent_ranges'],matched_annotated_locations=match['matched_locations'],
                    winning_child_location_overlap=[dict(file=s['file'],pointer=s['pointer']) for s in match['sources']
                        if s['matches'] and any(x['file']==s['file'] and x['pointer']==s['pointer'] for x in child['source_slices'])])
            candidates.append(item)
        result.append(dict(question_id=q['id'],rank_scope='Top100; null means outside candidate range',
            source_ranks=[dict(file=f,pointer=ptr,ranks={arm:locations[arm].get((f,ptr)) for arm in locations})
                          for f,ptr in locations['E2']],parents=candidates))
    return result


def performance_comparison(run,e2,e3,rankings):
    perf=p.read(run/'performance/summary.json')
    references={(r['arm'],r['question_id']):[h['id'] for h in r['ranking'][:5]] for r in rankings}
    memory={}; mismatches=[]
    for arm in ('E2','E3'):
        snapshots=[]
        for job in perf['jobs']:
            if job['arm']!=arm:
                continue
            directory=run/'performance'/job['directory']
            if not job['resources']:
                snapshots.append(p.read(directory/'phases.json')['memory']['before_queries'])
            for sample in p.read(directory/'samples.json'):
                if sample['ids']!=references[arm,sample['question_id']]:
                    mismatches.append(dict(arm=arm,round=job['round'],phase=sample['phase'],question_id=sample['question_id'],
                                           ids=sample['ids'],reference=references[arm,sample['question_id']]))
        memory[arm]={key:statistics.median([s[key] for s in snapshots if s[key] is not None])
            if any(s[key] is not None for s in snapshots) else None for key in ('rss_bytes','uss_bytes')}
    ratio=perf['arms']['E3']['steady']['total_seconds']['p95']/perf['arms']['E2']['steady']['total_seconds']['p95']
    round_ratios={n:v['E3']['p95']/v['E2']['p95'] for n,v in perf['rounds'].items()}
    uss_delta=memory['E3']['uss_bytes']-memory['E2']['uss_bytes'] if all(memory[x]['uss_bytes'] is not None for x in memory) else None
    file_ratio=(e3/'vectors.npy').stat().st_size/(e2/'vectors.npy').stat().st_size
    return dict(query_before_medians=memory,p95_ratio=ratio,round_p95_ratios=round_ratios,
        vector_file_ratio=file_ratio,uss_delta_bytes=uss_delta,online_top5_mismatches=mismatches,
        resource_gates=dict(vector=file_ratio<=2,uss=uss_delta is not None and uss_delta<=PROTOCOL['uss_delta_max_bytes'],
            p95=ratio<=1.25 and all(v<=1.25 for v in round_ratios.values())),
        p95_budget_uncertain=min(round_ratios.values())<=1.25<max(round_ratios.values()),
        memory_scope='median of timing-worker pre-query snapshots; resource peaks are separate')


def validate_reviews(reviews, selection, document, corpus, rankings, children, raw_root):
    """Validate frozen quotations and criteria completeness, never auto-approve semantics."""
    if reviews.get('reviewer')!='AI' or not reviews.get('independence_limitation'):
        raise ValueError('AI review authorship and limitations required')
    cases=reviews['cases']; expected={r['question_id']:r for r in selection}
    if len({r['question_id'] for r in cases})!=len(cases) or {r['question_id'] for r in cases}!=set(expected):
        raise ValueError('reviews must cover exactly selected question IDs')
    byid={r['id']:r for r in corpus}; questions={q['id']:q for q in document['questions']}
    indexed={(r['arm'],r['question_id']):r for r in rankings}
    childmap={arm:{c['child_id']:c for c in cs} for arm,cs in children.items()}
    raw_root=Path(raw_root).resolve()
    if str(document['source_snapshot']).replace('\\','/').rstrip('/').rsplit('/',1)[-1]!=raw_root.name:
        raise ValueError('raw review snapshot differs')
    files={}
    for case in cases:
        qid=case['question_id']; question=questions[qid]
        if case.get('judgment') not in ('gain','regression','mixed','tie','uncertain'):
            raise ValueError('invalid semantic judgment')
        if any(not case.get(k) for k in ('reason','parent_assessment','child_assessment','context_assessment','evidence')):
            raise ValueError('case requires parent/child/context assessments and evidence')
        criteria=case.get('criteria',[])
        additional=case.get('criteria_by_k',{})
        if set(additional)!={str(k) for k in expected[qid]['ks'] if k!=expected[qid].get('k',5)}:
            raise ValueError('additional selected K require separate criteria assessments')
        for assessed in (criteria,*additional.values()):
            if [r.get('criterion') for r in assessed]!=question['criteria']:
                raise ValueError('case must assess all unchanged criteria in order')
            for criterion in assessed:
                if any(criterion.get(arm) not in ('supported','partial','absent','conflicting') for arm in ('E2','E3')) or not criterion.get('reason'):
                    raise ValueError('criterion support and explanation required')
        for evidence in case['evidence']:
            parent=byid[evidence['parent_id']]
            if (evidence['file'],evidence['pointer']) not in {(f,ptr) for f,ptr,_ in p.schema.iter_locations(parent)}:
                raise ValueError('evidence locator not in parent')
            path=(raw_root/evidence['file']).resolve()
            if not path.is_relative_to(raw_root/'parsed'):
                raise ValueError('raw evidence path escapes parsed')
            files.setdefault(path,p.sha(path))
            if files[path]!=p.schema.source_info(parent)['file_sha256']:
                raise ValueError('raw evidence hash differs')
            raw=a.resolve_pointer(p.read(path),evidence['pointer'])
            start,end=evidence['span']['start'],evidence['span']['end']
            if (type(start) is not int or type(end) is not int or not 0<=start<end<=len(raw)
                    or raw[start:end]!=evidence['quote'] or evidence['quote'] not in parent['text']):
                raise ValueError('raw quotation differs from raw field/parent')
            if not any(unit['pointer']==evidence['pointer'] and unit['span']['start']<=start<end<=unit['span']['end']
                       for unit in p.schema.iter_units(parent)):
                raise ValueError('raw quote range lies outside indexed source unit')
            evidence['source_sha256']=files[path]
            evidence['ranks']={}
            evidence['winning_child_contains_quote']={}
            for arm in ('A','E2','E3'):
                hits=indexed[arm,qid]['ranking']
                hit=next((h for h in hits if h['id']==parent['id']),None)
                evidence['ranks'][arm]=hits.index(hit)+1 if hit else None
                if arm in childmap and hit:
                    child=childmap[arm][hit['winning_child_id']]
                    if child['parent_id']!=parent['id']:
                        raise ValueError('winning child belongs to different parent')
                    evidence['winning_child_contains_quote'][arm]=evidence['quote'] in child['input_text']
    return files


def impact_summary(rank_changes):
    """Describe associations; no source annotation is treated as a semantic false-positive label."""
    values=defaultdict(lambda:defaultdict(list))
    counts=defaultdict(Counter)
    for question in rank_changes:
        for parent in question['parents']:
            bucket=parent['bucket']; left=parent['ranks']['E2']; right=parent['ranks']['E3']
            matched=any(v['matched_annotated_locations'] for v in parent['arms'].values())
            label='annotated_location' if matched else 'no_annotated_match'
            counts[bucket].update({label+'_candidate_pairs':1})
            if left is not None and right is not None:
                values[bucket][label+'_rank_gain'].append(left-right)
            for arm in ('E2','E3'):
                rank=parent['ranks'][arm]
                if rank is not None and rank<=5:
                    counts[bucket].update({arm+'_top5_'+label:1})
    return {bucket:{**dict(counts[bucket]),**{key:p.distribution(v) for key,v in fields.items()}}
            for bucket,fields in values.items()}


def report(args):
    comparison,cm=p.load_run(args.comparison_run,'compare-granularity')
    params=cm['parameters']; e2,m2=p.load_run(params['e2_run'],'build'); e3,m3=p.load_run(params['e3_run'],'build')
    for run in (e2,e3):
        p.check_input(run/'run_manifest.json',cm)
    cp=p.source_path(cm); qp=p.source_path(cm,'questions')
    p.check_input(cp,cm); p.check_input(qp,cm)
    if p.read(comparison/'protocol.json')!=PROTOCOL:
        raise ValueError('report protocol differs from registered experiment')
    reviews=p.read(args.reviews)
    if (reviews.get('comparison_manifest_sha256')!=p.sha(comparison/'run_manifest.json') or
            reviews.get('classifications_sha256')!=p.sha(comparison/'classifications.json') or
            reviews.get('protocol_sha256')!=p.digest(PROTOCOL)):
        raise ValueError('review experiment/classification/protocol identity differs')
    document=p.read(qp); corpus=p.bm25_probe.load_corpus(cp); rankings=p.jsonl(comparison/'results.jsonl')
    selection=p.read(comparison/'case-selection.json')
    children={arm:p.jsonl(run/'children.jsonl') for arm,run in (('E2',e2),('E3',e3))}
    files=validate_reviews(reviews,selection,document,corpus,rankings,children,Path(m3['parameters']['raw_root']))
    summary=p.read(comparison/'summary.json'); perf=p.read(comparison/'performance-comparison.json')
    recommendation=choose_recommendation(summary,perf,reviews)
    if reviews.get('recommendation')!=recommendation or not reviews.get('decision_reason'):
        raise ValueError('review recommendation inconsistent with frozen gates / substantive gains')
    inputs=[comparison/'run_manifest.json',args.reviews,cp,qp,*files,e2/'run_manifest.json',e3/'run_manifest.json']
    with p.new_run('report-granularity',inputs,dict(comparison_run=str(comparison),
                   protocol_sha256=p.digest(PROTOCOL)),args.output_dir) as run:
        p.write(run/'case-reviews.json',reviews)
        p.write(run/'decision.json',dict(recommendation=recommendation,quality_gates=summary['quality_gates'],
            resources=perf,reason=reviews['decision_reason'],semantic_scope='selected AI review; not user acceptance',
            answer_correctness='not_evaluated'))
        impacts=impact_summary(p.read(comparison/'rank-changes.json'))
        p.write(run/'impact-summary.json',impacts)
        text=render_report(comparison,summary,perf,reviews,e2,e3,selection,impacts)
        with (run/'report.md').open('x',encoding='utf-8',newline='\n') as stream:
            stream.write(text)
    return run


def choose_recommendation(summary, perf, reviews):
    meaningful=any(c['judgment'] in ('gain','mixed') for c in reviews['cases'])
    gates=(all(summary['quality_gates'][k] for k in ('macro','hit','weak_groups')) and
           all(perf['resource_gates'].values()) and not perf['online_top5_mismatches'])
    semantic_confirmed=reviews.get('substantive_gain_confirmed') is True
    return 1 if gates and meaningful and semantic_confirmed else 2 if meaningful else 3


def metric_table(metrics):
    lines=['| K | 组 | Hit | 宏 Coverage | 微 Coverage | 命中位置 |',
           '| --- | --- | ---: | ---: | ---: | ---: |']
    for k in sorted(metrics,key=int):
        groups=metrics[k]
        for arm in ('A','E2','E3'):
            m=groups[arm]
            lines.append(f"| {k} | {arm} | {m['hit_questions']}/{m['scored_questions']} | "
                         f"{a.pct(m['macro_coverage_at_k'])} | {a.pct(m['micro_coverage_at_k'])} | "
                         f"{m['matched_locations']}/{m['annotated_locations']} |")
    return lines


def render_report(comparison,summary,perf,reviews,e2,e3,selection,impacts):
    cm=p.read(comparison/'run_manifest.json'); params=cm['parameters']
    lines=['# E3 细粒度切块控制变量实验', '',f"建议：**方案{reviews['recommendation']}**。{reviews['decision_reason']}", '',
        '结论仅限当前BGE-small-zh-v1.5、256 token文档预算、冻结V2语料、110题与本机CPU环境。'
        '来源位置命中、实际论据支持、最终LLM正确分别判断；本轮未运行最终回答实验。', '',
        '## 配置与输入身份', '',
        f"模型revision：`{p.read(e3/'index.json')['encoder']['revision']}`。模型能力仍为512 token，查询编码未改。",
        'CPU FP32、CLS、512维、L2、无重叠、精确扫描、Max子块分数聚合、返回完整父块；'
        'PyTorch intra-op 2/inter-op 1、BLAS 2；文档batch=8、在线query batch=1。', '',
        f"语料SHA-256：`{p.sha(Path(params['corpus']))}`；题库：`{p.sha(Path(params['questions']))}`。",
        f"分类文件SHA-256：`{p.sha(comparison/'classifications.json')}`；协议指纹：`{p.digest(PROTOCOL)}`。", '',
        f"A/E2排名和查询复用：`{params['reference_run']}`；固定分类：`{params['analysis_run']}`。"
        'r009完整汇总复现，没有执行BM25、E1、融合或重建E2。', '',
        '## 执行前判据', '',
        'Top5宏Coverage至少增加5个百分点且Hit不降；因果与综合均不退化且至少一组增加5个百分点；'
        '必须确认具体论据收益。向量文件≤2倍、在线P95≤1.25倍、查询前USS增量≤256MiB。'
        '逐轮跨P95门槛视为不确定。此为研究筛选预算，不是产品性能承诺。', '',
        '固定7题加每主类型最大改善、最大退化、同覆盖异来源，优先Top5再20/100，归一化差值及题号确定，'
        '题号去重后最多22题；重复入选保留全部K。', '', '## 总体检索', '']
    lines+=metric_table(summary['overall'])
    lines+=['','| K | E3较E2改善／退化／持平 | 宏差（百分点） |','| --- | ---: | ---: |']
    for k in sorted(summary['overall'],key=int):
        m=summary['overall'][k]
        c=m['comparison']
        lines.append(f"| {k} | {c['improved_questions']}／{c['regressed_questions']}／{c['tied_questions']} | "
                     f"{c['e3_minus_e2']['macro_coverage_at_k']*100:+.3f} |")
    ci=summary['top5_paired_macro_bootstrap']
    lines+=['',f"Top5宏差配对bootstrap 95%区间：[{ci['lower']*100:+.3f}, {ci['upper']*100:+.3f}]个百分点；"
            f"10,000次、固定种子{ci['seed']}。题目并非随机总体抽样，区间仅作样本稳健性诊断。", '',
            f"位置分母{summary['availability']['annotated_locations']}，可映射{summary['availability']['reachable_locations']}。"
            '018体裁字段、098迁移未决台词保留原统计口径；不等于两题整题缺证据。']
    for target,title,labels in (('by_primary','主类型',a.PRIMARY),('by_tag','辅助标签',a.TAGS),
                                ('by_corpus_status','来源可达性',{})):
        lines+=['',f'## {title}']
        ordered=[(name,summary[target][name]) for name in labels] if labels else summary[target].items()
        for name,group in ordered:
            lines+=['',f"### {labels.get(name,name)} · {group['question_count']}题",'']+metric_table(group['metrics'])
    lines+=['','## 索引构建与资源','','| 组 | 父块 | 子块／向量 | Token P50/P90/P95/P99/Max | 向量MiB | 实际编码／复用 | 构建秒 |',
            '| --- | ---: | ---: | --- | ---: | ---: | ---: |']
    build_notes=[]
    for arm,directory in (('E2',e2),('E3',e3)):
        s=p.read(directory/'summary.json'); l=s['lengths']
        lines.append(f"| {arm} | {s['parents']} | {s['children']} | "+'/'.join(str(l[k]) for k in ('p50','p90','p95','p99','max'))+
            f" | {s['vector_file_bytes']/1024**2:.2f} | {s.get('newly_encoded_vectors',s['children'])}／{s.get('reused_vectors',0)} | {s['full_build_seconds']:.2f} |")
        counts=list(Counter(c['parent_id'] for c in p.jsonl(directory/'children.jsonl')).values())
        build_notes+=['',f"{arm}阶段秒：导入{s['imports_seconds']:.3f}、加载{s['model_load_seconds']:.3f}、"
            f"来源核验{s['source_validation_seconds']:.3f}、切块{s['chunk_seconds']:.3f}、"
            f"编码及复用{s['encode_seconds']:.3f}、写向量{s['save_seconds']:.3f}。",
            f"{arm}每父块子块数分布：`{p.distribution(counts)}`；映射文件{(directory/'children.jsonl').stat().st_size}字节。",
            f"{arm}构建资源：`{p.read(directory/'build-resources.json')['process']}`。"]
    lines+=build_notes
    lines+=['','E2构建为历史实测；E3为复用后的实际构建，不是从零构建耗时。数据阶段不含清单封存，'
            '完整区间以各manifest起止时间为准。子块长度、父块子块数和映射体积见索引统计附件。', '',
            '## 同环境在线性能']
    timing=p.read(comparison/'performance/summary.json')
    lines+=['',f"环境：`{p.read(comparison/'performance/environment.json')}`。"]
    lines+=['','| 组 | P50/P95/Max ms | 编码P50 ms | 扫描P50 ms | 聚合P50 ms | RSS/USS MiB |',
            '| --- | --- | ---: | ---: | ---: | --- |']
    resource_notes=[]
    for arm in ('E2','E3'):
        s=timing['arms'][arm]['steady']; mem=perf['query_before_medians'][arm]
        lines.append(f"| {arm} | "+'/'.join(f"{s['total_seconds'][k]*1000:.3f}" for k in ('p50','p95','max'))+
            f" | {s['query_encode_seconds']['p50']*1000:.3f} | {s['vector_scan_seconds']['p50']*1000:.3f} | "
            f"{s['parent_aggregation_seconds']['p50']*1000:.3f} | {mem['rss_bytes']/1024**2:.2f}/{mem['uss_bytes']/1024**2:.2f} |")
        resource=p.read(comparison/'performance'/('resources-'+arm)/'online-resources.json')['process']
        resource_notes+=['',f"{arm}独立资源轮：`{resource}`。"]
    lines+=resource_notes
    lines+=['',f"合并P95比{perf['p95_ratio']:.4f}；逐轮P95比`{perf['round_p95_ratios']}`；"
        f"USS增量{perf['uss_delta_bytes']/1024**2:.2f}MiB；向量文件比{perf['vector_file_ratio']:.4f}。",
        f"在线Top5与质量结果不一致记录数：{len(perf['online_top5_mismatches'])}。",
        '5轮×110题，每组独立进程，交替顺序；首次、预热与稳态分开，资源轮不计入延迟。'
        '进程重启不保证文件缓存冷；没有游戏或其他模型共存实验。所有逐次、逐轮与阶段P95/Max见performance附件。', '',
        '## 切块与排序诊断', '',
        f"父块分组：`{p.read(comparison/'chunk-impact.json')['parent_buckets']}`。",
        '| 父块分组 | 标注候选配对数 | E2/E3 Top5标注候选 | E2/E3 Top5未匹配标注候选 |',
        '| --- | ---: | ---: | ---: |']
    for bucket,impact in impacts.items():
        lines.append(f"| {bucket} | {impact.get('annotated_location_candidate_pairs',0)} | "
            f"{impact.get('E2_top5_annotated_location',0)}/{impact.get('E3_top5_annotated_location',0)} | "
            f"{impact.get('E2_top5_no_annotated_match',0)}/{impact.get('E3_top5_no_annotated_match',0)} |")
    lines+=['',
        '未改变输入的父块也可能因其他候选变化而移动。未匹配标注的候选不能自动判为错误，'
        '每题Top100并集、来源首命中、子块数量、获胜子块及位置交集见rank-changes.json。'
        '子块数与排名的关联不证明Max聚合偏置的独立因果作用；本轮没有调整聚合。', '',
        '## 实际论据核对', '', reviews['independence_limitation']]
    for case in reviews['cases']:
        selected=next(s for s in selection if s['question_id']==case['question_id'])
        lines+=['',f"### {case['question_id']} · {case['judgment']} · K={selected['ks']}", '',case['reason'], '',
            '完整父块：'+case['parent_assessment'], '获胜子块：'+case['child_assessment'],
            '上下文：'+case['context_assessment'], '', '| criterion | E2 | E3 | 依据 |','| --- | --- | --- | --- |']
        for criterion in case['criteria']:
            lines.append('| '+' | '.join(str(criterion[k]).replace('|','／').replace('\n',' ') for k in ('criterion','E2','E3','reason'))+' |')
        for k,criteria in case.get('criteria_by_k',{}).items():
            lines+=['',f'诊断K={k}：','','| criterion | E2 | E3 | 依据 |','| --- | --- | --- | --- |']
            for criterion in criteria:
                lines.append('| '+' | '.join(str(criterion[f]).replace('|','／').replace('\n',' ') for f in ('criterion','E2','E3','reason'))+' |')
        for ev in case['evidence']:
            lines+=['',f"`{ev['parent_id']}` · `{ev['file']}#{ev['pointer']}` · 原文字段{ev['span']} · "
                    f"排名{ev['ranks']} · 获胜子块含引文{ev['winning_child_contains_quote']}", '',
                    '\n'.join('> '+line for line in ev['quote'].splitlines())]
    lines+=['','## H2、维护成本与工程建议','',reviews['hypothesis_assessment'],'',reviews['maintenance_assessment'],'',
            reviews['decision_reason'],'','## 验证、异常与限制','',reviews['validation_summary'],'',
            '完整原文核对仅覆盖预定代表题；位置命中不是论据充分，AI抽查不是用户验收或LLM回答质量。'
            '没有参数搜索、模型替换或产品默认变更；结论不外推所有Embedding模型。', '',
            f"比较产物：`{comparison}`；E2索引：`{e2}`；E3索引：`{e3}`。",
            '本报告的case-reviews.json、decision.json、impact-summary.json及run_manifest.json保留完整身份。']
    return '\n'.join(lines)+'\n'
