# -*- coding: utf-8 -*-
"""Round 21-H / Agent B: quantify what the hardcoded identity actually cost.

The defect being fixed is that `eval_round21e_answers_v2.py` answered ALL 104
sub-questions as C1-SYN. This script isolates the 20 C2-SYN sub-questions
(10 samples, course ROB-OP) and answers each one TWICE on the same isolated
server:

    AS-C1  demo-student-a  <- exactly what round-21-E did
    AS-C2  demo-student-b  <- the sample's own declared identity

Everything else is held constant (same DB, same server, same scoring functions
imported from eval_round21e_answers_v2), so the delta is attributable to the
identity alone and nothing else.

Why it matters: C1-SYN holds NO grant for ROB-OP, so answering a ROB-OP
question as C1 cannot retrieve the material it asks about. The resulting
"citation only / no answer" was previously counted as an answer-quality miss.

Run:
    .venv/Scripts/python.exe scripts/round21h_ablate_identity.py
    V2_RAG_ANSWER_MODE=grounded .venv/Scripts/python.exe scripts/round21h_ablate_identity.py
"""
from __future__ import annotations

import json
import os
import statistics
import sys
import threading
import time
from collections import Counter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from scripts import round21h_seed_c2_task as SEED  # noqa: E402
from scripts.eval_round21e_answers_v2 import classify, support_overlap  # noqa: E402
from scripts.eval_round21h_answers import (  # noqa: E402
    DATA, ISOLATED, OUT_DIR, load_samples, serve, turn,
)

TARGET_IDENTITY = "C2-SYN"
AS_C1 = "demo-student-a"   # the round-21-E behaviour
AS_C2 = "demo-student-b"   # the sample's own identity


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    tag = os.environ.get("R21H_ABLATE_TAG", "v1")

    samples = [s for s in load_samples(DATA) if s["identity"] == TARGET_IDENTITY]
    print("C2-SYN sub-questions under test: %d" % len(samples))

    from src.api.app import V2Application
    os.makedirs(ISOLATED, exist_ok=True)
    stamp = "ablate-%s-%d" % (tag, int(time.time() * 1000))
    app = V2Application(
        os.path.join(ISOLATED, stamp + ".db"),
        os.path.join(ISOLATED, stamp + "-ckpt.db"),
        os.path.join(ISOLATED, stamp + "-trace.jsonl"))
    SEED.publish_c2_task(app.Session)

    srv, url = serve(app)
    rows = []
    try:
        for s in samples:
            row = dict(s)
            for label, token in (("AS_C1", AS_C1), ("AS_C2", AS_C2)):
                try:
                    body, ms = turn(url, s["q"], token)
                    ans = str(body.get("answer") or "")
                    cits = body.get("rag_citations") or []
                    row[label] = {
                        "cls": classify(ans),
                        "n_cit": len(cits),
                        "citation_ids": [c.get("chunk_id") for c in cits
                                         if isinstance(c, dict)],
                        "latency_ms": round(ms, 1),
                        "answer": ans,
                        "support": (support_overlap(ans, s["gt"])
                                    if s["answerable"] else None),
                    }
                except Exception as exc:  # noqa: BLE001
                    row[label] = {"cls": "ERROR", "n_cit": 0, "citation_ids": [],
                                  "latency_ms": 0, "answer": "",
                                  "error": type(exc).__name__}
            rows.append(row)
    finally:
        try:
            srv.shutdown()
        except Exception:
            pass

    def _stats(key):
        rs = [r[key] for r in rows if "error" not in r[key]]
        ans = [r for r, rr in zip(rows, rs) if r["answerable"]]
        ans_keys = [r[key] for r in rows if r["answerable"] and "error" not in r[key]]
        grounded = sum(1 for x in ans_keys if x["cls"] == "L2_GROUNDED_CORRECT")
        supported = sum(1 for x in ans_keys
                        if x.get("support") and x["support"].get("supported"))
        return {
            "n": len(rs),
            "n_answerable": len(ans_keys),
            "class_distribution": dict(Counter(x["cls"] for x in rs)),
            "grounded_answer_rate": dict(
                value=round(grounded / len(ans_keys), 4) if ans_keys else None,
                numerator=grounded, denominator=len(ans_keys)),
            "gt_support_rate": dict(
                value=round(supported / len(ans_keys), 4) if ans_keys else None,
                numerator=supported, denominator=len(ans_keys)),
            "total_citations": sum(x["n_cit"] for x in rs),
            "avg_citations_per_sub": round(
                sum(x["n_cit"] for x in rs) / len(rs), 4) if rs else None,
            "latency_p50": (round(statistics.median(
                [x["latency_ms"] for x in rs]), 1) if rs else None),
        }

    out = {
        "tag": tag,
        "target_identity": TARGET_IDENTITY,
        "n_subs": len(rows),
        "answer_mode": os.environ.get("V2_RAG_ANSWER_MODE", "citation_only"),
        "as_c1": _stats("AS_C1"),
        "as_c2": _stats("AS_C2"),
        "delta": {},
        "rows": rows,
    }
    for k in ("grounded_answer_rate", "gt_support_rate"):
        a = out["as_c1"][k]["value"]
        b = out["as_c2"][k]["value"]
        out["delta"][k] = dict(as_c1=a, as_c2=b,
                               delta=(round(b - a, 4) if a is not None
                                      and b is not None else None))

    os.makedirs(OUT_DIR, exist_ok=True)
    p = os.path.join(OUT_DIR, "round21h-b-ablation-identity-%s.json" % tag)
    with open(p, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=2)

    print()
    print("=== 同一批 %d 个 C2 子问题，只换身份（其余全同）===" % len(rows))
    for label, name in (("as_c1", "按 round-21-E 旧做法（C1-SYN）"),
                        ("as_c2", "按样本自身 identity（C2-SYN）")):
        s = out[label]
        print("  %s" % name)
        print("    五级分布: %r" % s["class_distribution"])
        print("    grounded=%s  gt_support=%s  平均引用=%.2f"
              % (s["grounded_answer_rate"]["value"],
                 s["gt_support_rate"]["value"],
                 s["avg_citations_per_sub"] or 0))
    print("=== 差值（C2 合法身份 - 旧 C1 身份）===")
    for k, v in out["delta"].items():
        print("  %-22s %s -> %s  (delta %+0.4f)"
              % (k, v["as_c1"], v["as_c2"], v["delta"] or 0))
    print("saved:", p)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
