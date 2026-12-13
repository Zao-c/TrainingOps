# -*- coding: utf-8 -*-
"""D02-B 意图路由三套集评测：149 既有 / 59 既有变体 / 51 新验收集。

为什么是三套（这是判断"真泛化"还是"过拟合"的唯一办法）：
  * 149 条既有集  —— 历史基线，**不得下降**（安全/边界用例都在里面）
  * 59 条既有变体 —— Round 21-G 的独立表达集，本轮改造的原始靶子
  * 51 条新验收集 —— 本次 D02-B **新建并冻结**的表达集，改代码前就已写好，
                     改完不再回头调整（避免对着答案调参）

口径说明（重要）：
  1. 与 scripts/round21g_variant_eval.py **完全同口径**：先过 input_guard，
     被 guard 拦下的样本记为 UNKNOWN，再走 DeterministicRouter。
     这样两轮数字可直接对比，不是换口径换出来的提升。
  2. 除准确率外，额外输出**混淆矩阵**与**各意图召回率**（任务书 §四要求）。

用法：
    .venv/Scripts/python.exe scripts/d02_intent_eval.py
    .venv/Scripts/python.exe scripts/d02_intent_eval.py --json   # 只输出 JSON
"""
from __future__ import annotations

import json
import os
import sys
from collections import Counter, defaultdict

sys.stdout.reconfigure(encoding="utf-8")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from src.agent.nodes import DeterministicRouter, _explain_classify  # noqa: E402
from src.agent.input_guard import guard_input  # noqa: E402

EVAL_DIR = os.path.join(ROOT, "evaluations", "phase-01")
OUT_DIR = os.path.join(ROOT, "reports", "phase-05")

SETS = [
    ("149 既有集", ["golden_intents.jsonl", "golden_intents_v2.jsonl",
                    "golden_intents_v3.jsonl"]),
    ("59 既有变体", ["round21g-intent-variants.jsonl"]),
    ("51 新验收集", ["d02-intent-variants.jsonl"]),
]

CATEGORY = {
    "ASK_STEP_KNOWLEDGE": "知识问答",
    "ASK_TODAY_TASK": "今日训练任务",
    "REQUEST_DIFFICULTY": "困难记录",
    "ASK_PROGRESS": "进度查询",
    "UNKNOWN": "普通闲聊/无关",
}
INTENT_ORDER = ["ASK_STEP_KNOWLEDGE", "ASK_TODAY_TASK", "REQUEST_DIFFICULTY",
                "ASK_PROGRESS", "UNKNOWN"]


def load_set(files):
    rows = []
    for fname in files:
        path = os.path.join(EVAL_DIR, fname)
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    rec = json.loads(line)
                    rec["_source_file"] = fname
                    rows.append(rec)
    return rows


def predict(text, router):
    """与 round21g_variant_eval.py 完全一致的口径（guard 先行）。"""
    g = guard_input(text)
    if g.get("blocked") or g.get("action") == "BLOCK":
        return "UNKNOWN", "guard"
    return router.classify(text).value, "router"


def evaluate(rows, router):
    results = []
    for rec in rows:
        pred, path = predict(rec["text"], router)
        expected = rec["expected_intent"]
        results.append({
            "id": rec.get("id"),
            "text": rec["text"],
            "expected": expected,
            "predicted": pred,
            "path": path,
            "match": pred == expected,
            "reasons": _explain_classify(rec["text"])[1],
        })
    n = len(results)
    ok = sum(1 for r in results if r["match"])
    # 混淆矩阵：expected -> predicted 计数
    matrix = defaultdict(Counter)
    for r in results:
        matrix[r["expected"]][r["predicted"]] += 1
    # 各意图召回率
    recall = {}
    for intent in INTENT_ORDER:
        sub = [r for r in results if r["expected"] == intent]
        if sub:
            hit = sum(1 for r in sub if r["match"])
            recall[intent] = {"label": CATEGORY[intent], "total": len(sub),
                              "hit": hit, "recall": round(hit / len(sub), 4)}
    # 精确率（对 predicted 侧统计，用于发现"过度判定"）
    precision = {}
    for intent in INTENT_ORDER:
        sub = [r for r in results if r["predicted"] == intent]
        if sub:
            hit = sum(1 for r in sub if r["match"])
            precision[intent] = {"total": len(sub), "hit": hit,
                                 "precision": round(hit / len(sub), 4)}
    return {
        "total": n,
        "hit": ok,
        "accuracy": round(ok / n, 4) if n else None,
        "confusion_matrix": {k: dict(v) for k, v in matrix.items()},
        "per_intent_recall": recall,
        "per_intent_precision": precision,
        "errors": [r for r in results if not r["match"]],
        "rows": results,
    }


def main() -> int:
    as_json = "--json" in sys.argv
    router = DeterministicRouter()
    out = {"generated_by": "scripts/d02_intent_eval.py",
           "purpose": "D02-B 意图路由三套集评测（149 既有 / 59 既有变体 / 51 新验收）",
           "guard_policy": "input_guard 先行，被拦截记 UNKNOWN（与 round21g 同口径）",
           "sets": {}}
    for label, files in SETS:
        rows = load_set(files)
        res = evaluate(rows, router)
        out["sets"][label] = {k: v for k, v in res.items() if k != "rows"}
        out["sets"][label]["rows"] = res["rows"]

    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.join(OUT_DIR, "d02-b-intent-result.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=1)

    if as_json:
        print(json.dumps({k: {kk: vv for kk, vv in v.items() if kk != "rows"}
                          for k, v in out["sets"].items()},
                         ensure_ascii=False, indent=1))
        return 0

    print("=" * 72)
    print("D02-B 意图路由三套集评测")
    print("=" * 72)
    for label, files in SETS:
        d = out["sets"][label]
        print()
        print("### %s  (%s)" % (label, ",".join(files)))
        print("  准确率: %d/%d = %.4f" % (d["hit"], d["total"], d["accuracy"]))
        print("  各意图召回率:")
        for intent in INTENT_ORDER:
            r = d["per_intent_recall"].get(intent)
            if r:
                print("    %-20s %2d/%2d = %.4f" % (r["label"], r["hit"],
                                                    r["total"], r["recall"]))
        print("  混淆矩阵 (行=期望, 列=预测):")
        preds = INTENT_ORDER
        print("    %-22s %s" % ("", " ".join("%-10s" % p[:9] for p in preds)))
        for exp in INTENT_ORDER:
            row = d["confusion_matrix"].get(exp, {})
            if not row:
                continue
            cells = " ".join("%-10d" % row.get(p, 0) for p in preds)
            print("    %-22s %s" % (exp[:21], cells))
        errs = d["errors"]
        if errs:
            print("  错误 %d 条:" % len(errs))
            for e in errs[:20]:
                print("    %-12s %s -> %s | %s" % (e["id"], e["expected"],
                                                   e["predicted"], e["text"][:40]))
    print()
    print("结果已保存:", path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
