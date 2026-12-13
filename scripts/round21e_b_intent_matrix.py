# -*- coding: utf-8 -*-
"""Round 21-E Agent B: 意图路由基线/回归对照（3 套黄金数据集，只读不写 evidence）。

用法：python scripts/round21e_b_intent_matrix.py [--json out.json]
"""
import os, sys, json
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from src.agent.nodes import _explain_classify

SETS = [
    ("golden_intents.jsonl", os.path.join(ROOT, "evaluations", "phase-01", "golden_intents.jsonl")),
    ("golden_intents_v2.jsonl", os.path.join(ROOT, "evaluations", "phase-01", "golden_intents_v2.jsonl")),
    ("golden_intents_v3.jsonl", os.path.join(ROOT, "evaluations", "phase-01", "golden_intents_v3.jsonl")),
]

def load(path):
    if not os.path.exists(path):
        return []
    rows = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            rows.append(json.loads(line))
    return rows

total_ok = total = 0
detail = {}
for name, path in SETS:
    rows = load(path)
    if not rows:
        print("%-26s MISSING" % name); continue
    ok = 0
    bad = []
    for r in rows:
        if "text" not in r or "expected_intent" not in r:
            continue
        got, _ = _explain_classify(r["text"])
        if got.value == r["expected_intent"]:
            ok += 1
        else:
            bad.append((r.get("id"), r["text"], r["expected_intent"], got.value))
    n = len(rows)
    total_ok += ok; total += n
    detail[name] = {"ok": ok, "n": n, "mismatch": bad}
    print("%-26s %3d/%-3d  %.1f%%" % (name, ok, n, 100.0*ok/n))
    for b in bad:
        print("     MISS %-10s %-40s exp=%-20s got=%s" % (b[0], b[1][:38], b[2], b[3]))
print("-" * 60)
print("TOTAL  %d/%d = %.1f%%" % (total_ok, total, 100.0*total_ok/max(total,1)))
if "--json" in sys.argv:
    out = sys.argv[sys.argv.index("--json")+1]
    with open(out, "w", encoding="utf-8") as fh:
        json.dump({"total_ok": total_ok, "total": total, "detail": detail}, fh, ensure_ascii=False, indent=1)
    print("->", out)
