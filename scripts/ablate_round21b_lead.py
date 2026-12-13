# -*- coding: utf-8 -*-
"""Round-21B Lead 独立消融实验（绕开 service.search() 的判据，直接取原始候选）。

为什么需要独立实现
------------------
teammate-b 的 run_ablation.py 有致命缺陷：
    res = svc.search(...)      # search() 内部已调 assess_evidence 并清空 citations
    a = assess(query, hits)    # 对空列表再判定 -> 永远 NO_CANDIDATES
导致 B/C 组判据根本没生效（两组结果完全相同）。

本脚本的做法：
    1. 自己实现 raw_search()：只做 FTS + 授权过滤 + 去重，**不调 assess_evidence**
    2. 拿到原始候选后，各组用不同的判据判定
    3. 这样 BASE/A/B/C 四组基于**同一批原始候选**，只有判据不同 -> 真正单变量

运行：PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe scripts/ablate_round21b_lead.py
"""
from __future__ import annotations

import json
import os
import re
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

REAL_DB = os.path.join(ROOT, "assets", "real", "library.db")
DATASET = os.path.join(ROOT, "evaluations", "round20", "round20_multi_question.jsonl")
OUT = os.path.join(ROOT, "reports", "phase-01", "round21b-lead-ablation.json")

# ---------------- 参数级证据判据（B 组） ----------------
DIMENSIONS = (
    '数量上限', '上限', '下限', '个数', '条数', '根数',
    '带宽', '采样率', '采样频率', '频率', '转速', '扭矩', '力矩', '转矩',
    '额定负载', '功率', '电流', '电压', '压降', '阻值',
    '线宽', '直径', '厚度', '精度',
    '寿命', '周期', '时长', '课时', '学分', '权重', '占比',
    '温度', '阈值', '门限', '真空度', '压力', '流量', '容量',
    '型号', '版本', '通道数', '轴数', '节拍', '速度',
)
VALUE_CUES = (
    '多少', '多大', '多高', '多长', '多重', '几个', '几条', '几根',
    '是多少', '什么值', '上限是', '下限是', '范围是', '等于多少',
)


def extract_dims(q):
    q = str(q or '')
    found = [t for t in DIMENSIONS if t in q]
    out = []
    for t in sorted(found, key=len, reverse=True):
        if not any(t != o and t in o for o in out):
            out.append(t)
    return out


def asks_value(q):
    return any(c in str(q or '') for c in VALUE_CUES)


def dim_covered(q, hits):
    """候选正文是否覆盖查询的限定维度。"""
    dims = extract_dims(q)
    if not dims or not asks_value(q):
        return {'applies': False, 'pass': True, 'dims': dims, 'missing': []}
    text = ' '.join(
        str(h.get('heading') or '') + ' ' + str(h.get('body_text') or '')
        for h in hits).lower()
    covered = [d for d in dims if d.lower() in text]
    missing = [d for d in dims if d not in covered]
    return {'applies': True, 'pass': bool(covered), 'dims': dims,
            'covered': covered, 'missing': missing}


NOVEL_MAX = 6


def novel_spans_capped(q, corpus_df):
    """novel-term 修复：给跨度加长度上限。"""
    from src.rag import retrieval as RET
    try:
        spans = RET.find_novel_term_spans(q, corpus_df=corpus_df)
    except Exception:
        return []
    return [s for s in spans if len(s) <= NOVEL_MAX]


def main() -> int:
    os.environ["V2_LIBRARY_DB"] = REAL_DB
    os.environ.pop("V2_RAG_SOURCE", None)

    import sqlite3
    from src.rag import retrieval as RET
    from src.authz import resolve_material_scope
    from src.api.app import DEMO_SESSIONS, V2Application
    from src.contracts import TrustedContext
    from src.rag import CourseRAGService, build_syn_index
    from src.library.search import Library, scope_conditions

    samples = [json.loads(l) for l in open(DATASET, encoding="utf-8")]
    subs = []
    for s in samples:
        for a in s["subs"]:
            subs.append({
                "sample_id": s["id"], "sub_id": a["sub_id"],
                "query": a["sub_query"],
                "answerable": bool(a["expected_answerable"]),
                "expected": list(a.get("expected_evidence") or []),
                "identity": list(s.get("identity") or ["C1-SYN"]),
                "course": s.get("course_code"),
            })

    app = V2Application(os.path.join(ROOT, "reports", "phase-01", "r21b-lead.db"),
                        os.path.join(ROOT, "reports", "phase-01", "r21b-lead-ck.db"),
                        os.path.join(ROOT, "reports", "phase-01", "r21b-lead.jsonl"))

    # 身份 -> (scope, task_version)
    ident = {}
    for tok in ("demo-student-a", "demo-student-b"):
        sd = DEMO_SESSIONS[tok]
        ctx = TrustedContext.from_session(sd["user_id"], sd["role"], "TENANT-SYN",
                                          sd["class_scope_ids"], "T", "R")
        with app.Session() as ss:
            sc = resolve_material_scope(ss, ctx)
        tv = sorted(CourseRAGService(build_syn_index(), ctx)
                    .derive_allowed_task_versions())[0]
        ident[tuple(sd["class_scope_ids"])] = (sc, tv)
    ident[("C1-SYN",)] = ident[("C1-SYN",)]

    lib = Library(REAL_DB)

    # corpus_df 必须与服务层**同源**（FTS + 授权范围），否则判据行为会漂移。
    # 真实踩坑：初版用 `body_text like %tok%` 全表扫描，比服务层的 FTS 统计更宽，
    # 导致多放行 2 条（谐波减速器设计寿命 / 雾化器转速），BASE 误答变成 25/35 而非 22/35。
    _df_cache = {}

    def corpus_df(tok, scope=None):
        """按授权范围统计 token 的 DF，口径与服务层 _corpus_df 一致。"""
        key = (str(tok), id(scope))
        if key in _df_cache:
            return _df_cache[key]
        try:
            from src.rag.library_service import _SQL_HEAD  # noqa: F401
        except Exception:
            pass
        frag, sp = scope_conditions(scope, "d") if scope is not None else ("", [])
        sql = ("select count(*) from assets_fts f "
               " join documents d on d.doc_id=f.doc_id "
               " join contexts c on c.doc_id=d.doc_id "
               "   and c.unit_index=f.unit_index "
               " where assets_fts match ? "
               "   and d.sensitive_status='SAFE' and d.extract_status='indexed' "
               + frag)
        try:
            row = lib.con.execute(sql, [str(tok), *sp]).fetchone()
            v = int(row[0]) if row else 0
        except Exception:
            v = 0
        _df_cache[key] = v
        return v

    def raw_search(query, scope, top_k):
        """只做 FTS + 授权 + 去重，不调 assess_evidence。返回原始候选。"""
        from src.rag.library_service import _scoped_sql, AUTHORIZED_ROOTS
        expr, _ = RET.baseline_fts_query(query)
        if not expr:
            return []
        sql, sp = _scoped_sql(scope)
        params = [expr, *AUTHORIZED_ROOTS, *sp, max(int(top_k) * 4, 20)]
        out, seen = [], set()
        for r in lib.con.execute(sql, params).fetchall():
            key = (r["doc_id"], r["unit_index"])
            if key in seen:
                continue
            seen.add(key)
            out.append({"chunk_id": "REAL-%s-%s" % (r["doc_id"], r["unit_index"]),
                        "heading": r["heading"], "body_text": r["body_text"],
                        "doc_id": r["doc_id"], "unit_index": r["unit_index"]})
            if len(out) >= max(1, int(top_k)):
                break
        return out

    def judge(variant, query, hits, scope=None):
        """四组判据。corpus_df 绑定当前 scope，保证与生产同源。"""
        df = (lambda t: corpus_df(t, scope)) if scope is not None else corpus_df
        base = RET.assess_evidence(query, hits, corpus_df=df,
                                   corpus_units=98466)
        if variant in ("BASE", "A", "A5"):
            return base
        # B/C: 先原判据，再参数级判据
        if base.get("abstain"):
            # C 组：若因 NOVEL_TERM 拒答，用带长度上限的版本重判
            if variant == "C" and base.get("code") == RET.EVIDENCE_CODE_NOVEL_TERM:
                spans = novel_spans_capped(query, df)
                if spans:
                    return base
                # 无有效新词 -> 判据放行，但**仍须走参数级判据**（不能直接 return）。
                # 真实 bug（B 发现）：初版在这里直接 return，导致 C 组跳过了维度检查，
                # 「液氮杜瓦瓶真空度」这类真无答案被 novel-term 修复放行后就没人拦了。
                base = {"abstain": False, "reason": "HAS_EVIDENCE",
                        "code": "NOVEL_FIX_PASS", "n_hits": len(hits)}
            else:
                return base
        dc = dim_covered(query, hits)
        if dc["applies"] and not dc["pass"]:
            return {"abstain": True, "reason": "INSUFFICIENT_EVIDENCE",
                    "code": "DIMENSION_NOT_IN_CANDIDATES",
                    "dimension_check": dc, "n_hits": len(hits)}
        out = dict(base)
        out["dimension_check"] = dc
        return out

    VARIANTS = {"BASE": 3, "A5": 5, "A": 10, "B": 10, "C": 10}
    result = {"n_subs": len(subs), "variants": {}}

    for name, k in VARIANTS.items():
        rows, lats = [], []
        for s in subs:
            scope, tv = ident.get(tuple(s["identity"]), ident[("C1-SYN",)])
            t0 = time.perf_counter()
            hits = raw_search(s["query"], scope, k)
            dt = (time.perf_counter() - t0) * 1000.0
            lats.append(dt)
            a = judge(name, s["query"], hits, scope)
            passed = not a.get("abstain")
            cits = hits if passed else []
            ids = {c["chunk_id"] for c in cits}
            exp = set(s["expected"])
            rows.append({
                "sample_id": s["sample_id"], "sub_id": s["sub_id"],
                "query": s["query"], "answerable": s["answerable"],
                "n_cand": len(hits), "n_cit": len(cits),
                "abstain": bool(a.get("abstain")), "code": a.get("code"),
                "reason": a.get("reason"),
                "evidence_hit": bool(exp & ids) if exp else False,
                "dim": a.get("dimension_check"),
                "latency_ms": dt,
            })
        ans = [r for r in rows if r["answerable"]]
        noa = [r for r in rows if not r["answerable"]]
        gt_hit = sum(1 for r in ans if r["evidence_hit"])
        final_ok = sum(1 for r in ans if r["evidence_hit"] and not r["abstain"])
        rej = sum(1 for r in ans if r["abstain"])
        mis = sum(1 for r in noa if not r["abstain"])
        lats.sort()

        def pct(p):
            return lats[int(len(lats) * p)] if lats else 0.0

        result["variants"][name] = {
            "top_k": k, "rows": rows,
            "gt_hit": gt_hit, "gt_hit_rate": round(gt_hit / len(ans), 4),
            "final_correct": final_ok,
            "final_correct_rate": round(final_ok / len(ans), 4),
            "rejected": rej, "reject_rate": round(rej / len(ans), 4),
            "misanswered": mis, "misanswer_rate": round(mis / len(noa), 4),
            "p50_ms": round(pct(0.5), 1), "p95_ms": round(pct(0.95), 1),
            "avg_cand": round(sum(r["n_cand"] for r in rows) / len(rows), 2),
        }
        v = result["variants"][name]
        print("%-5s k=%-2d GT命中=%d/%d(%.4f) 最终正确=%d(%.4f) 误拒=%d(%.4f) "
              "误答=%d/%d(%.4f) p50=%.1fms avg_cand=%.1f"
              % (name, k, gt_hit, len(ans), gt_hit / len(ans), final_ok,
                 final_ok / len(ans), rej, rej / len(ans), mis, len(noa),
                 mis / len(noa), pct(0.5), v["avg_cand"]), flush=True)

    # 3 条 novel-term 反例
    targets = [("R20-D-028", "S1"), ("R20-D-003", "S2"), ("R20-D-023", "S2")]
    print("\n--- 3 条 novel-term 反例 ---", flush=True)
    for t in targets:
        line = []
        for name in ("BASE", "A", "B", "C"):
            r = next((x for x in result["variants"][name]["rows"]
                      if (x["sample_id"], x["sub_id"]) == t), None)
            line.append("%s:n=%d,hit=%s" % (name, r["n_cit"] if r else -1,
                                            r["evidence_hit"] if r else "?"))
        print("  %s/%s  %s" % (t[0], t[1], "  ".join(line)), flush=True)

    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=1)
    print("WROTE " + OUT, flush=True)
    lib.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
