# -*- coding: utf-8 -*-
"""人工抽检底稿导出：把每个 failure_type 的样本原文导出，供人工逐条复核。

严格区分：
  * reviewer="model-assisted:..."  —— 规则判定（可复核的证据指针）
  * reviewer="human:<name>"        —— 只有人真的读过原文才能填
本脚本只导出**待复核清单**，不代替人工结论。
"""
import json, os, sys, collections
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
d = json.load(open(os.path.join(REPO, "reports", "phase-05", "round21d-b-samples.json"), encoding="utf-8"))
recs = d["records"]["A0"]
by = collections.defaultdict(list)
for r in recs:
    by[r["failure_type"]].append(r)
out = {}
for ft, items in by.items():
    out[ft] = [{
        "query_id": r["query_id"],
        "sub_query": r["sub_query"],
        "expected_answerable": r["expected_answerable"],
        "n_citations": r["n_citations"],
        "selected_citations": r["selected_citations"],
        "actual_answer": r["actual_answer"],
        "expected_answer_head": (r.get("expected_answer") or "")[:400],
        "judge_detail": r.get("judge_detail"),
    } for r in items]
p = os.path.join(REPO, "reports", "phase-05", "round21d-b-review-sheet.json")
json.dump({"by_failure_type": out, "counts": {k: len(v) for k, v in out.items()}},
          open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
print("WROTE", p)
for k, v in sorted(out.items(), key=lambda x: -len(x[1])):
    print("  %-40s %d" % (k, len(v)))
