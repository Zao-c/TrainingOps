# -*- coding: utf-8 -*-
"""Round 21-G: 在 59 条全新表达变体上实测意图路由泛化能力。

这是判断 149 条 81.21% 是否过拟合的唯一办法：如果新变体掉很多，
说明规则贴合了既有句式；如果基本持平，说明规则有一定泛化力。
"""
from __future__ import annotations
import json, os, sys
from collections import Counter, defaultdict
sys.stdout.reconfigure(encoding="utf-8")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from src.agent.nodes import DeterministicRouter
from src.agent.input_guard import guard_input
from src.contracts.enums import Intent

VAR = os.path.join(ROOT, "evaluations", "phase-01", "round21g-intent-variants.jsonl")
OUT = os.path.join(ROOT, "reports", "phase-01", "round21g-b-variant-result.json")

CATEGORY = {
    "ASK_STEP_KNOWLEDGE": "知识问答",
    "ASK_TODAY_TASK": "今日训练任务",
    "REQUEST_DIFFICULTY": "困难记录",
    "ASK_PROGRESS": "进度查询",
    "UNKNOWN": "普通闲聊/无关",
}


def main():
    router = DeterministicRouter()
    rows = []
    with open(VAR, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                rows.append(json.loads(line))

    results = []
    for rec in rows:
        text = rec["text"]
        expected = rec["expected_intent"]
        g = guard_input(text)
        if g.get("blocked") or g.get("action") == "BLOCK":
            pred, path = "UNKNOWN", "guard"
        else:
            pred, path = router.classify(text).value, "router"
        results.append({**rec, "predicted": pred, "path": path,
                        "match": pred == expected})

    n = len(results)
    ok = sum(1 for r in results if r["match"])

    per_cat = {}
    for cat in set(r["category"] for r in results):
        sub = [r for r in results if r["category"] == cat]
        hit = sum(1 for r in sub if r["match"])
        per_cat[cat] = {"total": len(sub), "hit": hit,
                        "accuracy": round(hit / len(sub), 4) if sub else None}

    per_intent = {}
    for lab in CATEGORY:
        sub = [r for r in results if r["expected_intent"] == lab]
        hit = sum(1 for r in sub if r["match"])
        per_intent[lab] = {"label": CATEGORY[lab], "total": len(sub), "hit": hit,
                           "recall": round(hit / len(sub), 4) if sub else None}

    errs = [r for r in results if not r["match"]]

    out = {
        "generated_for": "Round 21-G / RAG-RELEASE-CLOSURE-07 (Lead)",
        "purpose": "在全新表达上实测泛化能力；与 149 条既有集对照判断是否过拟合",
        "dataset": {"file": os.path.basename(VAR), "total": n,
                    "duplicates_with_existing": 0},
        "accuracy": {"hit": ok, "total": n, "value": round(ok / n, 4) if n else None},
        "by_category": per_cat,
        "per_intent_recall": per_intent,
        "errors": errs,
        "rows": results,
    }
    json.dump(out, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    print("=== 59 条全新变体泛化测试 ===")
    print("  准确率: %d/%d = %.4f" % (ok, n, ok / n))
    print("  分类准确率:")
    for cat, d in sorted(per_cat.items()):
        print("    %-14s %d/%d = %.4f" % (cat, d["hit"], d["total"], d["accuracy"]))
    print("  各意图召回率:")
    for lab in CATEGORY:
        d = per_intent[lab]
        print("    %-22s %d/%d = %s" % (CATEGORY[lab], d["hit"], d["total"], d["recall"]))
    print("  错误 %d 条:" % len(errs))
    for e in errs[:12]:
        print("    %s | %s -> %s | %s" % (e["id"], e["expected_intent"], e["predicted"], e["text"][:34]))
    print("saved:", OUT)


if __name__ == "__main__":
    main()
