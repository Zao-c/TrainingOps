# -*- coding: utf-8 -*-
"""验证 A 组真实效果：post_abstention_evidence_recall 是否提升。

按 identity 逐样本构造 scope（Round 21-B 教训）。
"""
from __future__ import annotations

import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.authz import MaterialScope, resolve_material_scope
from src.contracts import TrustedContext
from src.rag.library_service import RealLibraryRAGService

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REAL_DB = os.path.join(ROOT, "assets", "real", "library.db")
EVAL = os.path.join(ROOT, "evaluations", "round20", "round20_multi_question.jsonl")

TV_FOR_CLASS = {"C1-SYN": "TV-SYN-001", "C2-SYN": "TV-SYN-OTHER-CLASS"}


def main():
    rows = [json.loads(l) for l in open(EVAL, encoding="utf-8")]
    subs = []
    for r in rows:
        ident = (r.get("identity") or ["C1-SYN"])[0]
        for s in r["subs"]:
            subs.append({
                "identity": ident,
                "answerable": bool(s["expected_answerable"]),
                "query": s["sub_query"],
                "gt": "REAL-%s-%s" % (s.get("evidence_doc_id") or "",
                                      s.get("evidence_unit_index") or ""),
            })

    # 按 identity 建 scope（真实解析）
    import src.api.app as app_def
    scopes = {}
    EV = os.path.join(ROOT, "reports", "phase-01", "test-evidence")
    stamp = "perf21c-%d" % int(time.time() * 1000)
    app = app_def.V2Application(os.path.join(EV, stamp + ".db"),
                                os.path.join(EV, stamp + "-ckpt.db"),
                                os.path.join(EV, stamp + "-trace.jsonl"))
    for tok, cls in (("demo-student-a", "C1-SYN"), ("demo-student-b", "C2-SYN")):
        sd = app_def.DEMO_SESSIONS[tok]
        ctx = TrustedContext.from_session(sd["user_id"], sd["role"], "TENANT-SYN",
                                          sd["class_scope_ids"], "T", "R")
        with app.Session() as ss:
            scopes[cls] = (resolve_material_scope(ss, ctx), ctx)

    ans = [s for s in subs if s["answerable"]]
    print("有答案子问题:", len(ans))
    print()
    print("%-22s %-14s %-14s %-10s" % ("配置", "post_recall", "n_hit", "平均引用"))
    print("-" * 66)
    results = {}
    for ck, ak, label in ((3, 3, "BASE (3/3)"), (10, 3, "A旧 (10/3)"),
                          (10, 10, "A新 (10/10)"), (5, 5, "k5 (5/5)")):
        hit = 0
        cit_total = 0
        for s in ans:
            scope, ctx = scopes[s["identity"]]
            svc = RealLibraryRAGService(ctx, db_path=REAL_DB,
                                        material_scope=scope,
                                        candidate_k=ck, answer_citation_k=ak)
            r = svc.search(s["query"], TV_FOR_CLASS[s["identity"]], top_k=None)
            ids = [c["chunk_id"] for c in (r.get("citations") or [])]
            cit_total += len(ids)
            if s["gt"] in ids:
                hit += 1
        rec = hit / len(ans)
        results[label] = {"hit": hit, "n": len(ans), "recall": round(rec, 4),
                          "avg_cit": round(cit_total / len(ans), 2)}
        print("%-22s %-14.4f %-14s %-10s" % (label, rec, "%d/%d" % (hit, len(ans)),
                                             results[label]["avg_cit"]))
    p = os.path.join(ROOT, "reports", "phase-01", "round21c-a-recall.json")
    json.dump(results, open(p, "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)
    print()
    print("写入:", p)


if __name__ == "__main__":
    main()
