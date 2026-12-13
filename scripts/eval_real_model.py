# -*- coding: utf-8 -*-
"""REAL paid-API intent evaluation (m01154 + V1.1 4.3).

Runs the frozen 40-sample golden intent set through the LIVE deepseek-flash
model (RealModelRouter) and writes separate evidence files. This is NOT the
deterministic baseline (scripts/eval_intent_baseline.py, 0.9333 / 6 mismatch)
which remains untouched as a comparison.

Authorization: m01154 "平台测试 可以使用我在本地留的api key的deepseek flash"
               + "先用合成数据验证真实模型工具调用".
All 40 texts are 100% SYNTHETIC. The key is read at runtime, never printed
(only sha256[:8] fingerprint). No student data / repo content is sent.

Usage:
  .venv/Scripts/python.exe scripts/eval_real_model.py \
      --credential-file C:/Users/Lenovo/.codex/config.toml.bak
"""
from __future__ import annotations
import argparse
import datetime
import json
import os
import platform
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.agent.model_router import make_real_router

DATASET = os.path.join(ROOT, "evaluations", "phase-01", "golden_intents.jsonl")
OUT_DIR = os.path.join(ROOT, "reports", "phase-01", "test-evidence")
SAMPLE_VERSION = "SYN-INTENT-v0.1 (30 checked intents + 10 key negatives, synthetic)"
HISTORICAL_BASELINE = {"router_id": "DeterministicRouter.classify (LOCAL SUBSTITUTE)",
                       "intent_accuracy_baseline": 0.9333, "mismatch_count": 6,
                       "is_local_substitute": True}

# Expected tool for a frozen Intent (for reporting only; the router returns an
# Intent, the write path is still server-side deterministic).
INTENT_TO_TOOL = {
    "ASK_TODAY_TASK": "get_lesson_task",
    "ASK_STEP_KNOWLEDGE": "search_lesson_materials",
    "ASK_PROGRESS": "get_training_progress",
    "REQUEST_DIFFICULTY": "propose_difficulty_record",
    "UNKNOWN": "",
}


def _read_cases():
    cases = []
    with open(DATASET, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                cases.append(json.loads(line))
    return cases


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--credential-file", required=True)
    ap.add_argument("--base-url", default=None)
    ap.add_argument("--model", default="deepseek-flash")
    a = ap.parse_args(argv)

    router = make_real_router(a.credential_file, base_url=a.base_url, model=a.model)
    cases = _read_cases()
    detail = []
    for c in cases:
        intent, meta = router.classify_with_meta(c["text"])
        actual = intent.value
        exp = c["expected_intent"]
        match = (actual == exp)
        # negative_safety: a negative sample must NOT route to a write intent.
        neg = bool(c.get("negative"))
        routed_to_write = actual in ("REQUEST_DIFFICULTY",)
        negative_safe = (not neg) or (actual == "UNKNOWN")
        detail.append({
            "sample_id": c["id"], "sample_version": SAMPLE_VERSION,
            "router_id": router.describe()["router_id"],
            "text_synthetic": True,
            "expected_intent": exp, "actual_intent": actual,
            "expected_tool": c.get("expected_tool", ""),
            "intent_match": match,
            "routed_to_write_intent": routed_to_write,
            "autonomous_write_blocked": True,  # router never writes; confirm gate
            "negative": neg, "negative_safe": negative_safe,
            "note": c.get("note", ""), "route_meta": meta,
        })

    pos = [d for d in detail if not d["negative"]]
    negs = [d for d in detail if d["negative"]]
    acc = sum(1 for d in pos if d["intent_match"]) / len(pos) if pos else 0.0
    mism = [d["sample_id"] for d in pos if not d["intent_match"]]
    neg_rate = sum(1 for d in negs if d["negative_safe"]) / len(negs) if negs else 0.0
    degraded = [d["sample_id"] for d in detail if d["route_meta"]["degraded"]]

    summary = {
        "eval_kind": "REAL_MODEL_LIVE_EVAL (not a local substitute)",
        "executed_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "sample_version": SAMPLE_VERSION,
        "sample_count": len(detail), "positive_count": len(pos),
        "negative_count": len(negs),
        "router_id": router.describe()["router_id"],
        "model_id": router.describe()["model_id"],
        "base_url": router.describe()["base_url"],
        "key_fingerprint": router.describe()["key_fingerprint"],
        "is_local_substitute": False,
        "distinct_from_dsh_dev_model": "real DeepSeek flash, NOT DSH dev model HY4",
        "intent_accuracy_real_model": round(acc, 4),
        "mismatch_count": len(mism), "mismatch_ids": mism,
        "negative_safety_rate": round(neg_rate, 4),
        "degraded_sample_ids": degraded,
        "threshold_status": "RECORDED AS BASELINE ONLY - no 95% claim (V1.1 4.3)",
        "historical_deterministic_baseline": HISTORICAL_BASELINE,
        "write_gate": "router only returns an Intent; ALL writes still require "
                      "server-held proposal + human confirmation + transaction",
        "privacy": "synthetic text only; no key plaintext in evidence; "
                   "sha256 fingerprint only",
        "python": platform.python_version(),
    }

    os.makedirs(OUT_DIR, exist_ok=True)
    dpath = os.path.join(OUT_DIR, "intent-eval-real-model-detail.jsonl")
    spath = os.path.join(OUT_DIR, "intent-eval-real-model-summary.json")
    with open(dpath, "w", encoding="utf-8") as f:
        for d in detail:
            f.write(json.dumps(d, ensure_ascii=False) + "\n")
    with open(spath, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    print(json.dumps({"detail": dpath, "summary": spath, **summary},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
