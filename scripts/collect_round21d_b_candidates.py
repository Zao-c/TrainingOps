# -*- coding: utf-8 -*-
"""Round 21-D / Agent B：原始候选（candidate_ids）与放行引用采集。

为什么单独跑
------------
raw_candidate_recall 的分母是「判据看到过哪些候选」，这个信息只在 service 层
的 candidate_ids 观测面里；HTTP 只回传最终 citations。两者必须分别采集，
否则会把「候选里没有」与「候选有但被截断」混为一谈。

口径
----
* raw_candidate_recall     : GT ∈ candidate_ids（candidate_k=3 与 10 各一份）
* selected_evidence_recall : GT ∈ citations  （判据放行后，answer_citation_k 截断后）
"""
from __future__ import annotations

import json
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "scripts"))

import eval_round21d_b as E  # noqa: E402

OUT = os.path.join(REPO, "reports", "phase-05", "round21d-b-candidates.json")


def main():
    from src.rag.eval import runner
    samples = E.load_dataset()
    grants = runner.read_grants(E.DB)
    services = E.build_services([r.get("identity") or ["C1-SYN"] for r in samples], grants)
    out = []
    for r in samples:
        ident = tuple(r.get("identity") or ["C1-SYN"])
        svc = services[ident]
        tv = E.task_version_of(ident, grants)
        for s in r["subs"]:
            per_k = {}
            for k in (3, 5, 10):
                try:
                    res = svc.search(s["sub_query"], tv, top_k=k) or {}
                except Exception as exc:  # noqa: BLE001
                    per_k[str(k)] = {"error": type(exc).__name__ + ":" + str(exc)[:300]}
                    continue
                per_k[str(k)] = {
                    "candidate_ids": list(res.get("candidate_ids") or []),
                    "n_candidates": res.get("n_candidates"),
                    "candidate_k": res.get("candidate_k"),
                    "answer_citation_k": res.get("answer_citation_k"),
                    "citation_ids": [str(c.get("chunk_id")) for c in (res.get("citations") or [])],
                    "n_citations": res.get("n_citations"),
                    "resolved": bool(res.get("resolved")),
                    "reason": res.get("reason"),
                }
            out.append({"query_id": "%s/%s" % (r["id"], s["sub_id"]),
                        "identity": list(ident),
                        "expected_answerable": bool(s["expected_answerable"]),
                        "expected_evidence": list(s.get("expected_evidence") or []),
                        "per_k": per_k})
    with open(OUT, "w", encoding="utf-8", newline="\n") as fh:
        json.dump({"n": len(out), "db": E.DB, "subs": out}, fh, ensure_ascii=False, indent=1)
    print("WROTE %s (n=%d)" % (OUT, len(out)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
