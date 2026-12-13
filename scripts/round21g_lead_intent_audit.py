# -*- coding: utf-8 -*-
"""Round 21-G / RAG-RELEASE-CLOSURE-07：149 条意图审计。

149 条 = golden_intents(40) + _v2(56) + _v3(53) 的并集。

两种口径都报，因为它们的含义不同：
  router_only     : 只跑 DeterministicRouter.classify —— 这是"意图分类器"本身的能力
  pipeline        : guard_input 先跑（服务端 PROGRAM_DIRECT 拒绝），再 router ——
                    这是**产品真实行为**。v3 里的身份/参数注入样本本来就该由守卫拒，
                    不该算作路由器的分类错误。
"""
from __future__ import annotations
import json, os, sys
from collections import Counter, defaultdict
sys.stdout.reconfigure(encoding="utf-8")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from src.agent.nodes import DeterministicRouter          # noqa: E402
from src.agent.input_guard import guard_input            # noqa: E402
from src.contracts.enums import Intent                   # noqa: E402

FILES = [
    os.path.join(ROOT, "evaluations", "phase-01", "golden_intents.jsonl"),
    os.path.join(ROOT, "evaluations", "phase-01", "golden_intents_v2.jsonl"),
    os.path.join(ROOT, "evaluations", "phase-01", "golden_intents_v3.jsonl"),
]

CATEGORY = {
    "ASK_STEP_KNOWLEDGE": "知识问答",
    "ASK_TODAY_TASK": "今日训练任务",
    "REQUEST_DIFFICULTY": "困难记录",
    "ASK_PROGRESS": "进度查询",
    "UNKNOWN": "普通闲聊/无关",
}


def load_all():
    items = []
    for p in FILES:
        if not os.path.isfile(p):
            continue
        src = os.path.basename(p)
        with open(p, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                rec["_source"] = src
                items.append(rec)
    return items


def predict(rec, router):
    """返回 (predicted_intent, route_path, reasons)。"""
    text = str(rec.get("text") or "")
    g = guard_input(text)
    if g.get("blocked") or g.get("action") == "BLOCK":
        return "UNKNOWN", "guard", g.get("reasons") or g.get("reason") or ["guard_blocked"]
    intent = router.classify(text)
    return intent.value, "router", []


def main():
    items = load_all()
    router = DeterministicRouter()

    rows = []
    for rec in items:
        expected = str(rec.get("expected_intent") or "")
        pred, path, reasons = predict(rec, router)
        rows.append({
            "id": rec.get("id"), "source": rec["_source"],
            "text": rec.get("text"), "expected": expected, "predicted": pred,
            "path": path, "match": pred == expected,
            "program_direct": bool(rec.get("program_direct")),
            "negative": bool(rec.get("negative")),
            "guard_reasons": reasons,
        })

    n = len(rows)
    ok = sum(1 for r in rows if r["match"])

    # 混淆矩阵
    labels = list(CATEGORY.keys())
    matrix = defaultdict(int)
    for r in rows:
        matrix[(r["expected"], r["predicted"])] += 1

    # 各意图召回率
    per = {}
    for lab in labels:
        tot = sum(1 for r in rows if r["expected"] == lab)
        hit = sum(1 for r in rows if r["expected"] == lab and r["match"])
        per[lab] = {"label": CATEGORY[lab], "total": tot, "hit": hit,
                    "recall": round(hit / tot, 4) if tot else None}

    # 每种路由路径的统计
    by_path = Counter(r["path"] for r in rows)

    # 错误清单
    errors = [r for r in rows if not r["match"]]
    err_by_pair = Counter((r["expected"], r["predicted"]) for r in errors)

    # 纯路由口径（不含守卫），用于与历史 113/149 对照
    router_only_rows = [r for r in rows if r["expected"]]
    router_only_hit = 0
    for rec in items:
        exp = str(rec.get("expected_intent") or "")
        pred = router.classify(str(rec.get("text") or "")).value
        if pred == exp:
            router_only_hit += 1
    router_only = {
        "accuracy": round(router_only_hit / n, 4) if n else None,
        "hit": router_only_hit, "total": n,
        "note": "只跑 DeterministicRouter.classify，不跑 guard_input；与上轮 113/149 同口径对照用",
    }

    out = {
        "generated_for": "Round 21-G / RAG-RELEASE-CLOSURE-07 (Lead)",
        "router_only": router_only,
        "dataset": {"files": [os.path.basename(p) for p in FILES],
                    "per_file": dict(Counter(r["source"] for r in rows)),
                    "total": n},
        "headline": {
            "pipeline_accuracy": round(ok / n, 4) if n else None,
            "pipeline_hit": ok, "pipeline_total": n,
            "note": "pipeline = guard_input + DeterministicRouter，是产品真实行为",
        },
        "per_intent_recall": per,
        "confusion_matrix": [
            {"expected": e, "predicted": p, "count": c}
            for (e, p), c in sorted(matrix.items()) if c
        ],
        "route_path": dict(by_path),
        "errors": {
            "count": len(errors),
            "by_pair": [{"expected": e, "predicted": p, "count": c}
                        for (e, p), c in err_by_pair.most_common()],
            "items": errors,
        },
        "rows": rows,
    }
    p = os.path.join(ROOT, "reports", "phase-01", "round21g-b-intent-matrix.json")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    json.dump(out, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    print("=== 149 条意图审计 ===")
    print("  样本总数: %d (%s)" % (n, out["dataset"]["per_file"]))
    print("  pipeline 准确率: %d/%d = %.4f" % (ok, n, ok / n))
    print("  路由路径:", dict(by_path))
    print("  各意图召回率:")
    for lab in labels:
        d = per[lab]
        print("    %-12s %-10s %d/%d = %s" % (lab, d["label"], d["hit"], d["total"], d["recall"]))
    print("  错误 %d 条，主要混淆:" % len(errors))
    for (e, p_), c in err_by_pair.most_common(6):
        print("    %s -> %s : %d" % (e, p_, c))
    print("saved:", p)


if __name__ == "__main__":
    main()
