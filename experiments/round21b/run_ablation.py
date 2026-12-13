# -*- coding: utf-8 -*-
"""Round-21B 四组隔离实验运行器（单变量消融）。

用法：
  .venv/Scripts/python.exe experiments/round21b/run_ablation.py
  .venv/Scripts/python.exe experiments/round21b/run_ablation.py --only BASE,A
"""
from __future__ import annotations

import argparse, json, os, statistics, sys, time, warnings
warnings.filterwarnings('ignore')

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, 'experiments', 'round21b'))

from src.rag.eval import runner
import variants as V
from raw_search import raw_search, make_df_probes_by_scope

DB = os.path.join(REPO, 'assets', 'real', 'library.db')
DATA = os.path.join(REPO, 'evaluations', 'round20', 'round20_multi_question.jsonl')
OUT = os.path.join(REPO, 'reports', 'phase-01')


def load_subs():
    rows = [json.loads(l) for l in open(DATA, encoding='utf-8') if l.strip()]
    subs = []
    for r in rows:
        for s in r['subs']:
            subs.append({'sample_id': r['id'], 'case': r['case'],
                         'course': r['course_code'], 'identity': r['identity'],
                         'sub_id': s['sub_id'], 'sub_query': s['sub_query'],
                         'answerable': s['expected_answerable'],
                         'expected': s['expected_evidence'] or []})
    return subs


def build_services(subs, db_path):
    from src.rag.library_service import RealLibraryRAGService
    from src.contracts import Role, TrustedContext
    from src.rag import CourseRAGService, build_syn_index
    grants = runner.read_grants(db_path)
    services, tvs = {}, {}
    for s in subs:
        key = tuple(s['identity'])
        if key in services:
            continue
        sc = runner.build_scope(grants, list(key))
        ctx = TrustedContext.from_session('ablate-r21b', Role.STUDENT, 'T-SYN',
                                          list(key), 't', 'r')
        tv = sorted(CourseRAGService(build_syn_index(), ctx)
                    .derive_allowed_task_versions())[0]
        services[key] = RealLibraryRAGService(ctx, db_path=db_path,
                                              material_scope=sc,
                                              query_mode='baseline')
        tvs[key] = tv
    return services, tvs


def corpus_df_factory(db_path):
    import sqlite3
    con = sqlite3.connect('file:' + db_path + '?mode=ro', uri=True)
    cache = {}
    def df(token):
        if token in cache:
            return cache[token]
        try:
            row = con.execute(
                'select count(*) from assets_fts where assets_fts match ?',
                ('"' + str(token) + '"',)).fetchone()
            v = int(row[0]) if row else 0
        except Exception:
            v = 0
        cache[token] = v
        return v
    def units():
        try:
            return int(con.execute('select count(*) from contexts').fetchone()[0])
        except Exception:
            return 0
    return df, units, con


def run_variant(name, subs, services, tvs, probes, db_path, scopes):
    """跑一个变体。

    关键（Lead 指出的致命缺陷修复）：检索必须用 raw_search 拿原始候选，
    不能走 svc.search() —— 后者内部已调判据，会先把 citations 清空，
    导致后续各变体判据永远看到空列表（B/C 结果完全相同的根因）。
    """
    cfg = V.VARIANTS[name]
    top_k = cfg['top_k']
    assess = cfg['assess']
    rows = []
    lat, assess_ms, n_cands = [], [], []
    for s in subs:
        key = tuple(s['identity'])
        scope = scopes[key]
        df, _units_fn, _probe_con = probes[key]
        n_units = _units_fn()
        t0 = time.perf_counter()
        try:
            cits = raw_search(db_path, scope, s['sub_query'], top_k=top_k)
        except Exception as exc:
            rows.append(dict(s, error=type(exc).__name__, n_cit=0,
                             evidence_hit=False, abstain=True,
                             code='SEARCH_ERROR'))
            continue
        dt = (time.perf_counter() - t0) * 1000.0
        lat.append(dt)
        n_cands.append(len(cits))
        ta = time.perf_counter()
        try:
            a = assess(s['sub_query'], cits, corpus_df=df, corpus_units=n_units)
        except Exception as exc:
            a = {'abstain': True, 'code': 'ASSESS_ERROR:' + type(exc).__name__}
        assess_ms.append((time.perf_counter() - ta) * 1000.0)
        hit_ids = {c.get('chunk_id') for c in cits}
        expected = set(s['expected'] or [])
        evidence_hit = bool(expected & hit_ids) if expected else False
        passed = not a.get('abstain')
        n_out = len(cits) if passed else 0
        rows.append(dict(s,
                        n_cit=len(cits),
                        n_raw=len(cits),
                        n_out=n_out,
                        evidence_hit=evidence_hit,
                        abstain=bool(a.get('abstain')),
                        code=a.get('code'),
                        reason=a.get('reason'),
                        dim=a.get('dimension_check'),
                        novel_fix=a.get('novel_fix'),
                        latency_ms=dt))
    return rows, lat, assess_ms, n_cands


def metrics(rows):
    ans = [r for r in rows if r['answerable']]
    noa = [r for r in rows if not r['answerable']]
    # 两个口径严格分开（Lead 要求，不得混用）：
    #   GT 命中       = 标注证据出现在 citations 中（纯检索层能力）
    #   最终正确回答  = GT 命中 AND 判据放行(abstain=False) AND 有非空引用
    # 前者衡量检索，后者衡量端到端。差集就是「检索到了但被拒」。
    gt_hit = [r for r in ans if r['evidence_hit']]
    final_ok = [r for r in ans if r['evidence_hit'] and not r['abstain'] and r['n_cit'] > 0]
    ans_rej = [r for r in ans if r['abstain']]
    ans_rej_with_gt = [r for r in ans if r['abstain'] and r['evidence_hit']]
    noa_fa = [r for r in noa if not r['abstain']]
    noa_ok = [r for r in noa if r['abstain']]
    answered = [r for r in rows if not r['abstain'] and r['answerable']]
    cit_ok = [r for r in answered if r['evidence_hit']]
    def ratio(a, b):
        return (len(a) / float(len(b))) if b else 0.0
    return {
        'n_ans': len(ans), 'n_noa': len(noa),
        'gt_hit_rate': ratio(gt_hit, ans),
        'n_gt_hit': len(gt_hit),
        'final_correct_rate': ratio(final_ok, ans),
        'n_final_ok': len(final_ok),
        'ans_correct': ratio(final_ok, ans),
        'ans_false_reject': ratio(ans_rej, ans),
        'n_ans_rej': len(ans_rej),
        'n_ans_rej_with_gt': len(ans_rej_with_gt),
        'noa_false_answer': ratio(noa_fa, noa),
        'n_noa_fa': len(noa_fa),
        'noa_abstain_ok': ratio(noa_ok, noa),
        'n_noa_ok': len(noa_ok),
        'citation_accuracy': ratio(cit_ok, answered),
        'n_answered': len(answered), 'n_cit_ok': len(cit_ok),
    }


def perf(lat, assess_ms, n_cands):
    def pct(xs, p):
        if not xs:
            return 0.0
        ys = sorted(xs)
        k = (len(ys) - 1) * p
        lo, hi = int(k), min(int(k) + 1, len(ys) - 1)
        return ys[lo] + (ys[hi] - ys[lo]) * (k - lo)
    return {
        'latency_p50_ms': pct(lat, 0.5), 'latency_p95_ms': pct(lat, 0.95),
        'latency_mean_ms': (sum(lat) / len(lat)) if lat else 0.0,
        'assess_p50_ms': pct(assess_ms, 0.5), 'assess_p95_ms': pct(assess_ms, 0.95),
        'assess_mean_ms': (sum(assess_ms) / len(assess_ms)) if assess_ms else 0.0,
        'avg_candidates': (sum(n_cands) / len(n_cands)) if n_cands else 0.0,
    }


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--only', default='BASE,A5,A,B,C')
    ap.add_argument('--out', default=None)
    args = ap.parse_args(argv)
    names = [x.strip() for x in args.only.split(',') if x.strip()]

    subs = load_subs()
    print('N_SUBS=%d (answerable=%d, no_answer=%d)' % (
        len(subs), sum(1 for s in subs if s['answerable']),
        sum(1 for s in subs if not s['answerable'])))
    services, tvs = build_services(subs, DB)
    from src.rag.eval import runner as _R
    _grants = _R.read_grants(DB)
    scopes = {}
    for s in subs:
        key = tuple(s['identity'])
        if key not in scopes:
            scopes[key] = _R.build_scope(_grants, list(key))
    # 按 identity 分别构造 scope 感知探针（Lead 修复要求：不能共用全库统计）
    probes = make_df_probes_by_scope(DB, scopes)
    for k, (dff, unf, _c) in probes.items():
        print('scope %s corpus_units=%d' % (list(k), unf()))

    allres = {}
    for name in names:
        t0 = time.perf_counter()
        rows, lat, ams, nc = run_variant(name, subs, services, tvs, probes, DB, scopes)
        dur = time.perf_counter() - t0
        m = metrics(rows)
        p = perf(lat, ams, nc)
        allres[name] = {'metrics': m, 'perf': p, 'rows': rows}
        print('-' * 78)
        print('%-5s top_k=%-2d GT命中=%.4f(%d/%d) 最终正确=%.4f(%d/%d) 误拒=%.4f(%d/%d,其中GT已命中%d) 误答=%.4f(%d/%d) 引用=%.4f' % (
            name, V.VARIANTS[name]['top_k'],
            m['gt_hit_rate'], m['n_gt_hit'], m['n_ans'],
            m['final_correct_rate'], m['n_final_ok'], m['n_ans'],
            m['ans_false_reject'], m['n_ans_rej'], m['n_ans'],
            m['n_ans_rej_with_gt'],
            m['noa_false_answer'], m['n_noa_fa'], m['n_noa'],
            m['citation_accuracy']))
        print('      p50=%.1fms p95=%.1fms 平均候选=%.1f assess_p50=%.2fms (总耗时 %.1fs)' % (
            p['latency_p50_ms'], p['latency_p95_ms'], p['avg_candidates'],
            p['assess_p50_ms'], dur))

    for _k, (_d, _u, _c) in probes.items():
        try:
            _c.close()
        except Exception:
            pass
    out = args.out or os.path.join(OUT, 'round21b-b-ablation-raw.json')
    os.makedirs(os.path.dirname(out), exist_ok=True)
    slim = {n: {'metrics': allres[n]['metrics'], 'perf': allres[n]['perf'],
                 'rows': allres[n]['rows']} for n in allres}
    with open(out, 'w', encoding='utf-8', newline=chr(10)) as fh:
        json.dump({'n_subs': len(subs), 'variants': slim}, fh,
                  ensure_ascii=False, indent=1)
    print()
    print('WROTE ' + out)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
