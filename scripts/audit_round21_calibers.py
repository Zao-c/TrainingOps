# -*- coding: utf-8 -*-
"""Round 21-B 审计脚本 4：三口径精确复算（top_k=3 / top_k=5 / 完整 FTS）。

关键：必须用**每条样本自己的 identity** 复算，否则授权范围不同会导致假差异。
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.authz import MaterialScope, resolve_material_scope
from src.contracts import TrustedContext
from src.library.authz import AUTHORIZED_ROOTS
from src.library.search import scope_conditions
from src.rag import retrieval as RET
from src.rag.library_service import RealLibraryRAGService

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
R = os.path.join(ROOT, "reports", "phase-01")
REAL_DB = os.path.join(ROOT, "assets", "real", "library.db")
EVAL = os.path.join(ROOT, "evaluations", "round20", "round20_multi_question.jsonl")
OUT = os.path.join(R, "round21b-a-three-calibers.json")

#: C1 与 C2 各自可用的课程（从真实 scope 解析，见 _scope_for）
_FALLBACK = {"C1-SYN": ("ELEC", "ROB-OFL", "RAG-V1", "PLAN-918"),
             "C2-SYN": ("ELEC", "ROB-OFL", "RAG-V1", "PLAN-918")}

#: 各班**合法**的 task_version_id（授权闸门 fail-closed 会拒绝不匹配的组合）。
#: 重要发现：评测集 48 条统一标注 TV-SYN-001，但 C2-SYN 班用 TV-SYN-001
#: 会被 _authorize 拒绝（FAIL_AUTHZ）→ 返回 0 条。
#: 这不是检索问题，是**评测集标注与授权契约不一致**。
TV_FOR_CLASS = {"C1-SYN": "TV-SYN-001", "C2-SYN": "TV-SYN-OTHER-CLASS"}


def _ctx(class_id):
    return TrustedContext.from_session(
        "u-audit21", "student", "TENANT-SYN", [class_id], "TRC-A21", "REQ-A21")


def _scope_for(class_id):
    """用真实授权解析拿 scope；失败则用兜底（会标注）。"""
    try:
        import src.api.app as app_def
        s = app_def.DEMO_SESSIONS.get(
            "demo-student-a" if class_id == "C1-SYN" else "demo-student-b")
        ctx = TrustedContext.from_session(
            s["user_id"], s["role"], "TENANT-SYN", s["class_scope_ids"], "T", "R")
        import time
        EV = os.path.join(R, "test-evidence")
        stamp = "audit3c-%d" % int(time.time() * 1000)
        app = app_def.V2Application(os.path.join(EV, stamp + ".db"),
                                    os.path.join(EV, stamp + "-ckpt.db"),
                                    os.path.join(EV, stamp + "-trace.jsonl"))
        with app.Session() as ss:
            return resolve_material_scope(ss, ctx), ctx, True
    except Exception:
        return (MaterialScope(course_codes=_FALLBACK[class_id]),
                _ctx(class_id), False)


def load_subs():
    rows = [json.loads(l) for l in open(EVAL, encoding="utf-8")]
    out = []
    for r in rows:
        for s in r["subs"]:
            out.append({
                "sample_id": r["id"], "sub_id": s["sub_id"],
                "query": s["sub_query"],
                "answerable": bool(s["expected_answerable"]),
                "evidence_doc_id": s.get("evidence_doc_id") or "",
                "evidence_unit_index": s.get("evidence_unit_index"),
                "expected_evidence": list(s.get("expected_evidence") or []),
            })
    return out


def main():
    subs = load_subs()
    # identity 从 B 的原始数据取（每条样本自带）
    b = json.load(open(os.path.join(R, "round21-b-evidence-raw.json"),
                       encoding="utf-8"))
    ident = {}
    for r in b["rows"]:
        ident[(r["sample_id"], r["sub_id"])] = (r.get("identity") or ["C1-SYN"])[0]
    print("identity 分布:", dict(Counter(ident.values())))

    con = sqlite3.connect(REAL_DB)
    con.row_factory = sqlite3.Row
    results = []
    try:
        for s in subs:
            k = (s["sample_id"], s["sub_id"])
            class_id = ident.get(k, "C1-SYN")
            scope, ctx, resolved_ok = _scope_for(class_id)
            rec = dict(s)
            rec["identity"] = class_id
            rec["scope_from_real"] = resolved_ok

            tv = TV_FOR_CLASS.get(class_id, "TV-SYN-001")
            rec["task_version_id"] = tv

            if not s["answerable"]:
                # 无答案：只统计各 top_k 下是否返回引用（误答）
                for tk in (3, 5):
                    svc = RealLibraryRAGService(
                        ctx, db_path=REAL_DB, material_scope=scope,
                        query_mode="baseline")
                    try:
                        res = svc.search(s["query"], tv, top_k=tk)
                    except Exception as exc:
                        rec["err_k%d" % tk] = type(exc).__name__
                        rec["n_cit_k%d" % tk] = 0
                        continue
                    rec["n_cit_k%d" % tk] = len(res.get("citations") or [])
                results.append(rec)
                continue

            target = (s["evidence_doc_id"], int(s["evidence_unit_index"]))
            # 完整 FTS 排名（无 limit，用该 identity 的 scope）
            frag, params = scope_conditions(scope, "d")
            expr, _toks = RET.build_fts_query(s["query"])
            sql = ("select f.doc_id, f.unit_index from assets_fts f "
                   " join documents d on d.doc_id=f.doc_id "
                   " where assets_fts match ? "
                   "   and d.sensitive_status='SAFE' and d.extract_status='indexed' "
                   "   and d.source_root in (" +
                   ",".join("?" for _ in AUTHORIZED_ROOTS) + ") " + frag +
                   " order by bm25(assets_fts)")
            rows = con.execute(sql, (expr, *AUTHORIZED_ROOTS, *params)).fetchall()
            fts_rank = None
            for i, row in enumerate(rows, start=1):
                if (row["doc_id"], int(row["unit_index"])) == target:
                    fts_rank = i
                    break
            rec["fts_rank"] = fts_rank
            rec["fts_total"] = len(rows)

            tid = "REAL-%s-%s" % (s["evidence_doc_id"], int(s["evidence_unit_index"]))
            for tk in (3, 5):
                svc = RealLibraryRAGService(
                    ctx, db_path=REAL_DB, material_scope=scope,
                    query_mode="baseline")
                try:
                    res = svc.search(s["query"], tv, top_k=tk)
                except Exception as exc:
                    rec["err_k%d" % tk] = type(exc).__name__
                    rec["hit_k%d" % tk] = False
                    rec["n_cit_k%d" % tk] = 0
                    rec["resolved_k%d" % tk] = False
                    rec["rank_k%d" % tk] = None
                    continue
                ids = [c["chunk_id"] for c in (res.get("citations") or [])]
                rec["hit_k%d" % tk] = tid in ids
                rec["n_cit_k%d" % tk] = len(ids)
                rec["resolved_k%d" % tk] = bool(res.get("resolved"))
                rec["rank_k%d" % tk] = (ids.index(tid) + 1) if tid in ids else None
            results.append(rec)
    finally:
        con.close()

    ans = [r for r in results if r["answerable"]]
    noans = [r for r in results if not r["answerable"]]
    summary = {
        "n_subs": len(results),
        "n_answerable": len(ans),
        "n_noanswer": len(noans),
        "hit_k3": sum(1 for r in ans if r.get("hit_k3")),
        "hit_k5": sum(1 for r in ans if r.get("hit_k5")),
        "fts_rank_le3": sum(1 for r in ans if r.get("fts_rank") and r["fts_rank"] <= 3),
        "fts_rank_le5": sum(1 for r in ans if r.get("fts_rank") and r["fts_rank"] <= 5),
        "fts_rank_le10": sum(1 for r in ans if r.get("fts_rank") and r["fts_rank"] <= 10),
        "fts_rank_none": sum(1 for r in ans if not r.get("fts_rank")),
        "noanswer_mis_k3": sum(1 for r in noans if (r.get("n_cit_k3") or 0) > 0),
        "noanswer_mis_k5": sum(1 for r in noans if (r.get("n_cit_k5") or 0) > 0),
    }
    json.dump({"summary": summary, "results": results},
              open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print()
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    print()
    print("写入:", OUT)


if __name__ == "__main__":
    main()
