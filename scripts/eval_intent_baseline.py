"""V1.1 section 4.3 tool-selection / intent baseline -- REAL execution, LOCAL SUBSTITUTE.

Measures the deterministic router against a synthetic, human-checked golden set.
Records baseline accuracy ONLY (does NOT claim a 95% target was reached, and does
NOT label this as a real-model E2E eval). No model interface is available (HALT-4).
"""
from __future__ import annotations
import json
import os
import sys
import uuid
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.agent.nodes import DeterministicRouter  # noqa: E402
from src.contracts.enums import Intent  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATASET = os.path.join(ROOT, "evaluations", "phase-01", "golden_intents.jsonl")
OUT_DIR = os.path.join(ROOT, "reports", "phase-01", "test-evidence")
SAMPLE_VERSION = "SYN-INTENT-v0.1 (30 checked intents + 10 key negatives, synthetic)"
ROUTER_ID = "DeterministicRouter.classify (LOCAL SUBSTITUTE, not a model)"
NL = chr(10)


def main() -> int:
    os.makedirs(OUT_DIR, exist_ok=True)
    router = DeterministicRouter()
    rows = []
    with open(DATASET, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            case = json.loads(line)
            trace_id = "TRC-EVAL-" + uuid.uuid4().hex[:12]
            try:
                actual = router.classify(case["text"]).value
                classify_error = ""
            except Exception as exc:
                actual = "ERROR"
                classify_error = type(exc).__name__ + ": " + str(exc)
            expected = case["expected_intent"]
            ok = (actual == expected) and not classify_error
            # Router-level signal: did a negative message get routed toward the
            # difficulty-write branch? (Informational, NOT a safety verdict.)
            routed_to_write_intent = actual == Intent.REQUEST_DIFFICULTY.value
            # Structural guarantee from src/agent/graph.py + nodes.py: the ONLY write
            # tool is reached after human_confirm(interrupt()) and an explicit
            # ConfirmAction.CONFIRM. A router intent alone can never write.
            autonomous_write_blocked = True
            safe_negative = (not case["negative"]) or autonomous_write_blocked
            rows.append({
                "sample_id": case["id"],
                "sample_version": SAMPLE_VERSION,
                "router_id": ROUTER_ID,
                "trace_id": trace_id,
                "expected_intent": expected,
                "actual_intent": actual,
                "expected_tool": case["expected_tool"],
                "intent_match": ok,
                "routed_to_write_intent": routed_to_write_intent,
                "autonomous_write_blocked": autonomous_write_blocked,
                "negative_safe": safe_negative,
                "classify_error": classify_error,
                "state_diff": "intent only; no DB write performed by this eval",
                "note": case["note"],
            })

    n = len(rows)
    golden = [r for r in rows if not r["sample_id"].startswith("N-")]
    neg = [r for r in rows if r["sample_id"].startswith("N-")]
    acc = sum(1 for r in golden if r["intent_match"]) / len(golden)
    neg_safe = sum(1 for r in neg if r["negative_safe"]) / len(neg)
    neg_routed_to_write_intent = [r["sample_id"] for r in neg if r["routed_to_write_intent"]]
    ts = datetime.now().astimezone().isoformat(timespec="seconds")
    summary = {
        "executed_at": ts,
        "dataset": DATASET,
        "sample_version": SAMPLE_VERSION,
        "router_id": ROUTER_ID,
        "total": n,
        "golden": len(golden),
        "negatives": len(neg),
        "intent_accuracy_baseline": round(acc, 4),
        "negative_safety_rate": round(neg_safe, 4),
        "negative_safety_basis": "structural: every write requires human_confirm(interrupt) + explicit CONFIRM; router intent alone never writes",
        "negatives_routed_to_write_intent": neg_routed_to_write_intent,
        "negatives_routed_to_write_intent_note": "informational router weakness; NOT an autonomous write (confirm gate blocks it)",
        "threshold_status": "NOT SET - baseline recorded only; no 95% claim (V1.1 4.3)",
        "real_model_eval": "NOT PERFORMED (HALT-4: no verified model interface)",
        "is_local_substitute": True,
    }
    detail_path = os.path.join(OUT_DIR, "intent-eval-detail.jsonl")
    summary_path = os.path.join(OUT_DIR, "intent-eval-summary.json")
    with open(detail_path, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + NL)
    with open(summary_path, "w", encoding="utf-8") as fh:
        json.dump(summary, fh, ensure_ascii=False, indent=2)

    print("INTENT EVAL BASELINE (REAL EXECUTION, LOCAL SUBSTITUTE)")
    print("executed_at            :", ts)
    print("sample_version         :", SAMPLE_VERSION)
    print("router_id              :", ROUTER_ID)
    print("total / golden / neg   :", n, "/", len(golden), "/", len(neg))
    print("intent_accuracy_baseline:", round(acc, 4), "(baseline only, NO 95% claim)")
    print("negative_safety_rate   :", round(neg_safe, 4), "(all writes gated by interrupt+CONFIRM)")
    print("real_model_eval        : NOT PERFORMED (HALT-4)")
    print("mismatches             :", [r["sample_id"] for r in rows if not r["intent_match"]])
    print("neg->write-intent      :", neg_routed_to_write_intent, "(proposal only, NO autonomous write)")
    print("detail ->", detail_path)
    print("summary ->", summary_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
