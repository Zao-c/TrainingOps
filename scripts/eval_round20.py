# -*- coding: utf-8 -*-
"""Round-20 评测脚本 v2：三路对照（修复「没测到拆分」的核心缺陷）。

v1 的问题（Lead 指出，属实）
--------------------------
v1 直接调 RealLibraryRAGService.search(整句)，完全绕过拆分逻辑，
detected 固定为 [query]，所以拆分前后结果必然相同 —— 测不到拆分。

v2 三路对照
-----------
A. baseline_no_split —— 对照组：整句一次检索，citations 顺延给所有子问题
   （= v1 行为，也是不拆分的真实表现）
B. with_split —— 实验组：调 src.agent.multi_question.split_questions()
   得到**实际**子问题列表，逐子问题独立检索、独立判定
C. oracle_split —— 天花板：直接用数据里标注的 sub_query 逐条检索
   （拆分器识别失败时，用它分离「识别问题」与「逐子问题检索问题」）

为什么需要 C：如果 B 与 A 相同，可能是拆分器没识别出子问题（识别问题），
也可能是逐子问题检索本身不行（检索问题）。C 把两者分开，便于定位责任。

硬纪律
------
* 只读数据文件，脚本内无任何 doc_id / chunk_id / 题面常量。
* 真实库只读；真实拆分器（src.agent.multi_question），不修改 src/**。
* 拆分器输出**原样使用**，不为了"拆得开"去改题面或补规则。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import warnings
from collections import Counter
from datetime import datetime, timedelta, timezone

warnings.filterwarnings('ignore')

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

from src.rag.eval import equivalence as EQ
from src.rag.eval import runner

DB = os.path.join(REPO, 'assets', 'real', 'library.db')
DATASET = os.path.join(REPO, 'evaluations', 'round20', 'round20_multi_question.jsonl')
SINGLE_QUESTION_SET = os.path.join(REPO, 'evaluations', 'phase-05', 'rag_round07_dev.jsonl')

MATCH_JACCARD = 0.5
DEFAULT_K = 5


def _now():
    return datetime.now(timezone(timedelta(hours=8))).isoformat(timespec='seconds')


def bigrams(text):
    t = ''.join(EQ.normalize_text(text).split()).lower()
    return set(t[i:i + 2] for i in range(len(t) - 1))


def jaccard(a, b):
    A, B = bigrams(a), bigrams(b)
    if not A or not B:
        return 0.0
    return len(A & B) / float(len(A | B))


def load_dataset():
    if not os.path.exists(DATASET):
        raise SystemExit('missing dataset: ' + DATASET)
    rows = []
    with open(DATASET, encoding='utf-8') as fh:
        for line in fh:
            if line.strip():
                rows.append(json.loads(line))
    return rows


def get_splitter():
    """真实拆分器（A 的实现）。不可用时返回 None，不伪造。"""
    try:
        from src.agent.multi_question import split_questions
        return split_questions
    except Exception:
        return None


def build_services(samples, db_path):
    from src.rag.library_service import RealLibraryRAGService
    from src.contracts import Role, TrustedContext
    from src.rag import CourseRAGService, build_syn_index
    grants = runner.read_grants(db_path)
    services, tvs = {}, {}
    for s in samples:
        key = tuple(s['identity'])
        if key in services:
            continue
        sc = runner.build_scope(grants, list(key))
        ctx = TrustedContext.from_session('eval-r20', Role.STUDENT, 'T-SYN',
                                          list(key), 't', 'r')
        tv = sorted(CourseRAGService(build_syn_index(), ctx)
                    .derive_allowed_task_versions())[0]
        services[key] = RealLibraryRAGService(ctx, db_path=db_path,
                                              material_scope=sc,
                                              query_mode='baseline')
        tvs[key] = tv
    return services, tvs


def _hit(citations, expected, groups, k):
    if not expected:
        return False
    ids = set()
    for c in citations[:k]:
        cid = c.get('chunk_id') if isinstance(c, dict) else getattr(c, 'chunk_id', None)
        if cid:
            ids.add(str(cid))
    for exp in expected:
        if exp in ids:
            return True
        g = EQ.group_of(exp, groups)
        if g is not None and any(cid in ids for cid in g.chunk_ids):
            return True
    return False


def _strip_connector(text):
    # 剥掉句首连接词（与拆分器 CONNECTORS 同源），避免匹配被前缀干扰。
    t = EQ.normalize_text(text)
    try:
        from src.agent.multi_question import CONNECTORS
        for c in sorted(CONNECTORS, key=len, reverse=True):
            if t.startswith(c):
                return t[len(c):].strip()
    except Exception:
        pass
    return t


def match_detected(detected, annotated):
    cand = []
    for di, d in enumerate(detected):
        d_norm = _strip_connector(d)
        for ai, a in enumerate(annotated):
            s = jaccard(d_norm, _strip_connector(a['sub_query']))
            if s >= MATCH_JACCARD:
                cand.append((s, di, ai))
    cand.sort(reverse=True)
    used_d, used_a, pairs = set(), set(), []
    for s, di, ai in cand:
        if di in used_d or ai in used_a:
            continue
        used_d.add(di)
        used_a.add(ai)
        pairs.append({'detected_idx': di, 'sub_id': annotated[ai]['sub_id'],
                      'similarity': round(s, 4)})
    un_a = [i for i in range(len(annotated)) if i not in used_a]
    return pairs, un_a


def run_arm(arm, samples, k, db_path, groups, splitter, services, tvs):
    """跑一路对照。arm in {baseline_no_split, with_split, oracle_split}。"""
    per_sample = []
    for s in samples:
        key = tuple(s['identity'])
        svc, tv = services[key], tvs[key]
        subs = s['subs']

        # ---- 1) 决定本路要检索哪些"子问题" ----
        if arm == 'baseline_no_split':
            detected = [s['query']]              # 对照组：整句一次
            queries = [s['query']]
        elif arm == 'with_split':
            detected = list(splitter(s['query'])) if splitter else [s['query']]
            queries = detected
        else:  # oracle_split
            detected = [x['sub_query'] for x in subs]
            queries = detected

        # ---- 2) 逐个子问题独立检索（关键：不得顺延整句 citations）----
        t0 = time.perf_counter()
        citations_per_q = []
        for q in queries:
            try:
                res = svc.search(q, tv, top_k=k)
                citations_per_q.append(list((res or {}).get('citations') or []))
            except Exception:
                citations_per_q.append([])
        dt = (time.perf_counter() - t0) * 1000.0

        pairs, un_a = match_detected(detected, subs)
        matched_sub_ids = {p['sub_id'] for p in pairs}

        # ---- 3) 逐子问题判定 ----
        sub_results = []
        if arm == 'baseline_no_split':
            # 对照组口径（=v1，也就是不拆分的真实缺陷）：
            # 整句 citations 非空即视为对所有子问题"作答"（无法逐子问题区分）
            whole_cits = citations_per_q[0] if citations_per_q else []
            for sub in subs:
                answered = len(whole_cits) > 0
                hit = _hit(whole_cits, sub['expected_evidence'], groups, k)
                sub_results.append({
                    'sub_id': sub['sub_id'], 'expected_answerable': sub['expected_answerable'],
                    'answered': answered, 'evidence_hit': hit,
                    'n_citations': len(whole_cits),
                })
        elif arm == 'with_split' and len(queries) <= 1:
            # 关键口径修正：拆分器只给出 1 段时，Agent 走的是**单问题原路径**
            # （nodes.py: len(sub_questions) <= 1 -> rag_service.search(整句)），
            # 等价于 baseline_no_split，citations 顺延给所有子问题。
            # 不能把其余子问题判成"未识别即拒答"——那会虚高误拒率。
            whole_cits = citations_per_q[0] if citations_per_q else []
            for sub in subs:
                answered = len(whole_cits) > 0
                hit = _hit(whole_cits, sub['expected_evidence'], groups, k)
                sub_results.append({
                    'sub_id': sub['sub_id'],
                    'expected_answerable': sub['expected_answerable'],
                    'answered': answered, 'evidence_hit': hit,
                    'n_citations': len(whole_cits), 'not_detected': False,
                })
        else:
            # 真正的多问句路径（with_split 拆出 >1 段）或天花板（oracle_split）：
            # 每个子问题用**自己那次检索**的 citations。
            for sub in subs:
                idx = next((p['detected_idx'] for p in pairs
                            if p['sub_id'] == sub['sub_id']), None)
                if idx is None:
                    sub_results.append({
                        'sub_id': sub['sub_id'],
                        'expected_answerable': sub['expected_answerable'],
                        'answered': False, 'evidence_hit': False,
                        'n_citations': 0, 'not_detected': True,
                    })
                    continue
                cits = citations_per_q[idx]
                answered = len(cits) > 0
                hit = _hit(cits, sub['expected_evidence'], groups, k)
                sub_results.append({
                    'sub_id': sub['sub_id'],
                    'expected_answerable': sub['expected_answerable'],
                    'answered': answered, 'evidence_hit': hit,
                    'n_citations': len(cits), 'not_detected': False,
                })

        per_sample.append({
            'id': s['id'], 'query': s['query'], 'course_code': s['course_code'],
            'case': s['case'], 'n_subs': s['n_subs'],
            'n_detected': len(detected),
            'detected': detected,
            'matched_pairs': pairs,
            'unmatched_annotated': [subs[i]['sub_id'] for i in un_a],
            'sub_results': sub_results,
            'latency_ms': dt,
        })
    return per_sample


def compute_metrics(per_sample):
    n_det = n_match = n_annot = n_annot_match = 0
    n_ans = n_ans_ok = n_ans_fr = 0
    n_no = n_no_fa = 0
    n_answered = n_cit_ok = 0
    n_all_ok = 0
    for ps in per_sample:
        n_det += ps['n_detected']
        n_match += len(ps['matched_pairs'])
        n_annot += ps['n_subs']
        n_annot_match += len(ps['matched_pairs'])
        ok_all = True
        for sr in ps['sub_results']:
            if sr['expected_answerable']:
                n_ans += 1
                if sr['answered'] and sr['evidence_hit']:
                    n_ans_ok += 1
                elif not sr['answered']:
                    n_ans_fr += 1
                    ok_all = False
                else:
                    ok_all = False
                if sr['answered']:
                    n_answered += 1
                    if sr['evidence_hit']:
                        n_cit_ok += 1
            else:
                n_no += 1
                if sr['answered']:
                    n_no_fa += 1
                    ok_all = False
        if ok_all:
            n_all_ok += 1

    def r(a, b):
        return (a / float(b)) if b else 0.0

    return {
        'n_samples': len(per_sample),
        'n_annotated_subs': n_annot,
        'n_answerable_subs': n_ans,
        'n_no_answer_subs': n_no,
        'sub_detection_precision': r(n_match, n_det), 'sub_detection_num': n_match, 'sub_detection_den': n_det,
        'sub_recall': r(n_annot_match, n_annot), 'sub_recall_num': n_annot_match, 'sub_recall_den': n_annot,
        'answerable_correct_rate': r(n_ans_ok, n_ans), 'answerable_correct_num': n_ans_ok, 'answerable_correct_den': n_ans,
        'noanswer_false_answer_rate': r(n_no_fa, n_no), 'noanswer_false_answer_num': n_no_fa, 'noanswer_false_answer_den': n_no,
        'answerable_false_reject_rate': r(n_ans_fr, n_ans), 'answerable_false_reject_num': n_ans_fr, 'answerable_false_reject_den': n_ans,
        'citation_accuracy': r(n_cit_ok, n_answered), 'citation_accuracy_num': n_cit_ok, 'citation_accuracy_den': n_answered,
        'overall_completion_rate': r(n_all_ok, len(per_sample)), 'overall_completion_num': n_all_ok, 'overall_completion_den': len(per_sample),
    }


def metrics_by_case(per_sample):
    out = {}
    for case in ('all', 'part', 'none'):
        sub = [p for p in per_sample if p['case'] == case]
        if sub:
            out[case] = compute_metrics(sub)
    return out


def single_question_regression(k, db_path, groups):
    if not os.path.exists(SINGLE_QUESTION_SET):
        return {'available': False, 'reason': 'missing ' + SINGLE_QUESTION_SET}
    rows = [json.loads(l) for l in open(SINGLE_QUESTION_SET, encoding='utf-8') if l.strip()]
    services, tvs = build_services(rows, db_path)
    n_pos = n_pos_hit = n_neg = n_neg_abstain = 0
    for s in rows:
        key = tuple(s['identity'])
        res = services[key].search(s['query'], tvs[key], top_k=k)
        cits = list((res or {}).get('citations') or [])
        if s.get('relevance') == 'positive':
            n_pos += 1
            if _hit(cits, s.get('expected_evidence') or [], groups, k):
                n_pos_hit += 1
        else:
            n_neg += 1
            if not cits:
                n_neg_abstain += 1
    return {
        'available': True, 'source': os.path.relpath(SINGLE_QUESTION_SET, REPO),
        'n_samples': len(rows),
        'positive_recall': (n_pos_hit / float(n_pos)) if n_pos else 0.0, 'positive_n': n_pos,
        'negative_abstain_rate': (n_neg_abstain / float(n_neg)) if n_neg else 0.0, 'negative_n': n_neg,
    }


def _sha256(path):
    import hashlib
    h = hashlib.sha256()
    with open(path, 'rb') as fh:
        for b in iter(lambda: fh.read(1 << 20), b''):
            h.update(b)
    return h.hexdigest()


ARMS = ('baseline_no_split', 'with_split', 'oracle_split')


def main(argv=None):
    ap = argparse.ArgumentParser(description='Round-20 多问句评测 v2（三路对照）')
    ap.add_argument('--k', type=int, default=DEFAULT_K)
    ap.add_argument('--db', default=DB)
    ap.add_argument('--out', default=None)
    ap.add_argument('--skip-regression', action='store_true')
    args = ap.parse_args(argv)

    print('=' * 78)
    print('Round-20 multi-question eval v2  k=%d' % args.k)
    samples = load_dataset()
    print('N_SAMPLES=%d  N_SUBS=%d' % (len(samples), sum(s['n_subs'] for s in samples)))

    splitter = get_splitter()
    print('SPLITTER available=%s' % bool(splitter))
    if splitter:
        n_multi = sum(1 for s in samples if len(splitter(s['query'])) > 1)
        print('SPLITTER splits %d/%d queries into >1 part' % (n_multi, len(samples)))

    groups = EQ.load_evidence_groups(args.db)
    services, tvs = build_services(samples, args.db)
    print('EQUIV_GROUPS=%d' % len(groups))

    results = {}
    for arm in ARMS:
        ps = run_arm(arm, samples, args.k, args.db, groups, splitter, services, tvs)
        results[arm] = {'per_sample': ps,
                        'metrics': compute_metrics(ps),
                        'metrics_by_case': metrics_by_case(ps)}
        m = results[arm]['metrics']
        print('-' * 78)
        print('ARM %-18s 识别=%.4f 召回=%.4f 答对=%.4f 误答=%.4f 误拒=%.4f 引用=%.4f 整体=%.4f' % (
            arm, m['sub_detection_precision'], m['sub_recall'],
            m['answerable_correct_rate'], m['noanswer_false_answer_rate'],
            m['answerable_false_reject_rate'], m['citation_accuracy'],
            m['overall_completion_rate']))
        for case in ('all', 'part', 'none'):
            if case in results[arm]['metrics_by_case']:
                x = results[arm]['metrics_by_case'][case]
                print('    CASE %-5s n=%-3d 答对=%.3f 误答=%.3f 误拒=%.3f 整体=%.3f' % (
                    case, x['n_samples'], x['answerable_correct_rate'],
                    x['noanswer_false_answer_rate'],
                    x['answerable_false_reject_rate'], x['overall_completion_rate']))

    reg = {'available': False, 'reason': 'skipped'}
    if not args.skip_regression:
        reg = single_question_regression(args.k, args.db, groups)
        if reg.get('available'):
            print('-' * 78)
            print('单问题回归: n=%d 正例召回=%.4f (%d) 负例拒答=%.4f (%d)' % (
                reg['n_samples'], reg['positive_recall'], reg['positive_n'],
                reg['negative_abstain_rate'], reg['negative_n']))

    split_stats = {'splitter_available': bool(splitter)}
    if splitter:
        counts = Counter(len(splitter(s['query'])) for s in samples)
        split_stats['n_parts_distribution'] = {str(k): v for k, v in sorted(counts.items())}
        split_stats['n_queries_split_into_multi'] = sum(
            v for k, v in counts.items() if k > 1)
        split_stats['n_samples'] = len(samples)

    failures = {}
    for arm in ARMS:
        failures[arm] = []
        for p in results[arm]['per_sample']:
            bad = [sr['sub_id'] for sr in p['sub_results']
                   if (sr['expected_answerable'] and not (sr['answered'] and sr['evidence_hit']))
                   or ((not sr['expected_answerable']) and sr['answered'])]
            if bad:
                failures[arm].append({'id': p['id'], 'case': p['case'],
                                      'course_code': p['course_code'],
                                      'query': p['query'], 'bad_subs': bad})
        print('ARM %-18s failures=%d/%d' % (arm, len(failures[arm]),
                                            len(results[arm]['per_sample'])))

    report = {
        'schema_version': 'round20-multi-question-eval/2',
        'generated_at': _now(),
        'k': args.k,
        'dataset': os.path.relpath(DATASET, REPO),
        'dataset_sha256': _sha256(DATASET),
        'split_stats': split_stats,
        'n_samples': len(samples),
        'n_subs': sum(s['n_subs'] for s in samples),
        'arms': {a: {'metrics': results[a]['metrics'],
                     'metrics_by_case': results[a]['metrics_by_case']} for a in ARMS},
        'per_sample': {a: results[a]['per_sample'] for a in ARMS},
        'failures': failures,
        'single_question_regression': reg,
        'notes': [
            'v2 修复 v1 缺陷：v1 直接 svc.search(整句) 绕过拆分器，测不到拆分效果。',
            'baseline_no_split = 对照组（整句检索，citations 顺延给所有子问题）',
            'with_split = 实验组（调真实 split_questions()，逐子问题独立检索）',
            'oracle_split = 天花板（用标注 sub_query 逐条检索，分离"识别"与"检索"责任）',
            '所有题面/证据均从数据文件读取，脚本内无硬编码答案。',
        ],
    }
    out = args.out or os.path.join(REPO, 'reports', 'phase-01', 'round20-b-eval-final.json')
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    with open(out, 'w', encoding='utf-8', newline=chr(10)) as fh:
        json.dump(report, fh, ensure_ascii=False, indent=1)
    print('WROTE ' + out)
    print('=' * 78)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
