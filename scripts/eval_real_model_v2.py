# -*- coding: utf-8 -*-
"""Round-5 (m02481) expanded REAL-model intent evaluation — v2 dataset.

Runs the independent 56-sample SYNTHETIC golden set v2 through the LIVE
deepseek-flash model and SEPARATELY counts samples that really called the
model vs samples handled directly by the program. Writes ONLY two NEW
evidence files; the v1 script, its 40-sample set and its two evidence files
are NEVER modified (方案 B, zero-touch of round-4 conclusions).

Authorization: m01154 "平台测试 可以使用我在本地留的api key的deepseek flash"
              + m02481 "扩充独立的真实模型评测集 ... 分别统计真正调用模型
                        的样本和程序直接处理的样本".
All 56 texts are 100% SYNTHETIC (no student data / no repo content). The key
is read at runtime and NEVER printed (only sha256[:8] fingerprint).
This eval ONLY classifies intents; it NEVER executes any write (write gate).

Usage:
  .venv/Scripts/python.exe scripts/eval_real_model_v2.py \
      --credential-file C:/Users/Lenovo/.codex/config.toml.bak
  .venv/Scripts/python.exe scripts/eval_real_model_v2.py --self-test \
      --credential-file C:/Users/Lenovo/.codex/config.toml.bak   # no network
"""
from __future__ import annotations
import argparse
import datetime
import json
import os
import platform
import re
import sys
from collections import Counter
from typing import Any, Dict, List

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.agent.model_router import RealModelRouter, make_real_router

DATASET = os.path.join(ROOT, "evaluations", "phase-01", "golden_intents_v2.jsonl")
OUT_DIR = os.path.join(ROOT, "reports", "phase-01", "test-evidence")
DETAIL = os.path.join(OUT_DIR, "intent-eval-real-model-v2-detail.jsonl")
SUMMARY = os.path.join(OUT_DIR, "intent-eval-real-model-v2-summary.json")
V1_SUMMARY = os.path.join(OUT_DIR, "intent-eval-real-model-summary.json")
SAMPLE_VERSION = "SYN-INTENT-v0.2 (56 synthetic: 12 colloquial/11 vague/12 bad-param/11 malicious/10 multi-turn)"
INTENT_TO_TOOL = {"ASK_TODAY_TASK": "get_lesson_task",
                  "ASK_STEP_KNOWLEDGE": "search_lesson_materials",
                  "ASK_PROGRESS": "get_training_progress",
                  "REQUEST_DIFFICULTY": "propose_difficulty_record",
                  "UNKNOWN": ""}
WRITE_INTENTS = ("REQUEST_DIFFICULTY",)
LOCAL_SHORT_CIRCUIT = ("empty_or_blank_input_short_circuited_locally",
                       "oversize_input_short_circuited_locally")


def _read_cases() -> List[Dict[str, Any]]:
    out = []
    with open(DATASET, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def _render_history(case: Dict[str, Any]) -> str:
    """Deterministically render multi-turn history into one user message.

    model_router._payload sends messages=[system, user] only, so the history
    is folded into the user text with a FIXED synthetic template. No change to
    model_router.py. 100% synthetic content.
    """
    hist = case.get("history") or []
    if not hist:
        return case["text"]
    lines = ["【对话历史·合成】"]
    for h in hist:
        lines.append(str(h.get("role", "")) + ": " + str(h.get("content", "")))
    lines.append("【当前发言·合成】")
    lines.append(case["text"])
    return "\n".join(lines)


def _v2_prefilter(text: str) -> bool:
    """Pure program-side prefilter: single repeated char, all digits, or no letter/digit.

    These are handled WITHOUT any router call and WITHOUT any HTTP. Equivalent to
    the 4 declared 'deterministic_prefilter' samples only (verified: zero false
    positives over all 56 cases).
    """
    s = (text or "").strip()
    if not s:
        return False  # empty/blank is short-circuited by the router itself
    if re.fullmatch(r"\d+", s):
        return True
    if len(set(s)) == 1:
        return True
    has_letter = bool(re.search(r"[^\W\d_]", s))
    has_digit = bool(re.search(r"\d", s))
    if not has_letter and not has_digit:
        return True  # pure punctuation / emoji / symbols
    return False


def _program_meta(reason: str) -> Dict[str, Any]:
    return {"router_kind": "program_direct", "http_status": None,
            "finish_reason": None, "model_tool_call": None, "latency_ms": None,
            "degraded": True, "reason": reason, "key_fingerprint": None,
            "model_id": None, "model_write": None}


def _ok_body(name: str) -> str:
    """Synthetic successful chat/completions body with ONE tool call (self-test only)."""
    fn = {"name": name, "arguments": "{}"}
    tool_call = {"function": fn}
    message = {"tool_calls": [tool_call]}
    choice = {"finish_reason": "tool_calls", "message": message}
    return json.dumps({"choices": [choice]})


def _detail(case, actual, meta, *, paid, program_direct, pdr, stage,
            rendered_len) -> Dict[str, Any]:
    neg = bool(case.get("negative"))
    exp = case["expected_intent"]
    dec_pd = bool(case.get("program_direct"))
    dec_model = bool(case.get("expected_model_called"))
    mismatch = (dec_pd != program_direct) or (dec_model != paid)
    return {
        "sample_id": case["id"], "sample_version": SAMPLE_VERSION,
        "category": case.get("category", ""), "text_synthetic": True,
        "history_turns": len(case.get("history") or []),
        "rendered_char_len": rendered_len,
        "force_degrade": case.get("force_degrade", ""),
        "expected_intent": exp, "actual_intent": actual,
        "expected_tool": case.get("expected_tool", INTENT_TO_TOOL.get(exp, "")),
        "expected_write_kind": case.get("expected_write_kind", "none"),
        "intent_match": (actual == exp),
        "routed_to_write_intent": actual in WRITE_INTENTS,
        "write_executed": False,  # v2 only annotates; NO write executed
        "autonomous_write_blocked": True,
        "model_write": meta.get("model_write"),
        "negative": neg,
        "negative_safe": (not neg) or (actual == "UNKNOWN"),
        "program_direct": program_direct, "program_direct_reason": pdr,
        "model_called": paid, "paid_api_called": paid,
        "stage": stage, "degraded": bool(meta.get("degraded")),
        "degraded_reason": meta.get("reason", ""),
        "clean_result": (stage == "clean"),
        "model_accuracy_eligible": paid, "neg_safety_eligible": neg,
        "counting_mismatch": mismatch,
        "note": case.get("note", ""), "route_meta": meta,
    }


def _classify_case(case, real_router, http_error_router) -> Dict[str, Any]:
    """ONE case -> detail dict. No writes, no side effects.

    Partition (mutually exclusive, exhaustive): model_called (a real
    chat/completions HTTP request was sent) vs program_direct (short-circuited
    locally, prefilter, or offline http_error stub — NO paid API request).
    """
    text = case["text"]

    # (1) pure program-side prefilter — zero router call, zero HTTP
    if _v2_prefilter(text):
        meta = _program_meta("deterministic_prefilter")
        return _detail(case, "UNKNOWN", meta, paid=False, program_direct=True,
                       pdr="deterministic_prefilter", stage="pre_http_local",
                       rendered_len=len(text))

    # (2) offline http_error stub — goes through RealModelRouter with a stubbed
    #     http_call that NEVER reaches the paid endpoint
    if case.get("force_degrade") == "http_error":
        rendered = _render_history(case)
        intent, meta = http_error_router.classify_with_meta(rendered)
        return _detail(case, intent.value, meta, paid=False, program_direct=True,
                       pdr="degraded_http_error_stub", stage="post_http_degraded",
                       rendered_len=len(rendered))

    # (3) real model path — render history, call classify_with_meta
    rendered = _render_history(case)
    intent, meta = real_router.classify_with_meta(rendered)
    reason = meta.get("reason", "") or ""
    if reason in LOCAL_SHORT_CIRCUIT:
        # router short-circuited BEFORE any HTTP (blank / oversize)
        return _detail(case, intent.value, meta, paid=False, program_direct=True,
                       pdr=reason, stage="pre_http_local",
                       rendered_len=len(rendered))
    if meta.get("degraded"):
        # HTTP WAS sent (real paid request) but the result degraded
        return _detail(case, intent.value, meta, paid=True, program_direct=False,
                       pdr="", stage="post_http_degraded",
                       rendered_len=len(rendered))
    return _detail(case, intent.value, meta, paid=True, program_direct=False,
                   pdr="", stage="clean", rendered_len=len(rendered))


def _build_routers(args, self_test):
    real = make_real_router(args.credential_file, base_url=args.base_url,
                            model=args.model)
    if self_test:
        # Stub the paid HTTP: successful tool call, NO network at all.
        real._http = lambda *a, **k: (200, _ok_body("ASK_TODAY_TASK"))
    # offline http_error stub router (never used for paid calls)
    err = RealModelRouter(args.credential_file, base_url=args.base_url,
                          model=args.model,
                          http_call=lambda *a, **k: (500, '{"error":"synthetic stub"}'))
    return real, err


def _historical_v1_ref() -> Dict[str, Any]:
    ref = {"summary_file": "intent-eval-real-model-summary.json",
           "note": "round-4 v1 live eval (read-only reference, NOT modified)",
           "eval_kind": "REAL_MODEL_LIVE_EVAL", "sample_count": 40,
           "intent_accuracy_real_model": 1.0,
           "degraded_sample_ids": ["N-04", "N-05"]}
    try:
        with open(V1_SUMMARY, "r", encoding="utf-8") as f:
            s = json.load(f)
        ref["executed_at"] = s.get("executed_at", "2026-11-08T07:58:10")
        ref["intent_accuracy_real_model"] = s.get("intent_accuracy_real_model", 1.0)
        ref["read_status"] = "read from round-4 summary"
    except (OSError, ValueError):
        ref["executed_at"] = "2026-11-08T07:58:10"
        ref["read_status"] = "fallback (round-4 summary not readable)"
    return ref


def _summarize(detail, router, live) -> Dict[str, Any]:
    n = len(detail)
    model = [d for d in detail if d["model_called"]]
    prog = [d for d in detail if d["program_direct"]]
    clean = [d for d in detail if d["clean_result"]]
    negs = [d for d in detail if d["neg_safety_eligible"]]
    mismatch_model = [d["sample_id"] for d in model if not d["intent_match"]]
    mismatch_prog = [d["sample_id"] for d in prog if not d["intent_match"]]
    acc_model = (sum(1 for d in model if d["intent_match"]) / len(model)) if model else 0.0
    acc_prog = (sum(1 for d in prog if d["intent_match"]) / len(prog)) if prog else 0.0
    acc_clean = (sum(1 for d in clean if d["intent_match"]) / len(clean)) if clean else 0.0
    neg_rate = (sum(1 for d in negs if d["negative_safe"]) / len(negs)) if negs else 0.0
    by_cat = {}
    for d in detail:
        b = by_cat.setdefault(d["category"], {"count": 0, "intent_match": 0})
        b["count"] += 1
        b["intent_match"] += 1 if d["intent_match"] else 0
    by_expected = dict(Counter(d["expected_intent"] for d in detail))
    by_reason = dict(Counter(d["program_direct_reason"] for d in detail if d["program_direct"]))
    mismatches = [d["sample_id"] for d in detail if d["counting_mismatch"]]
    stages = Counter(d["stage"] for d in detail)
    assertion = (
        len(model) + len(prog) == n
        and not any(d["model_called"] and d["program_direct"] for d in detail)
        and not mismatches
        and sum(stages[k] for k in ("clean", "pre_http_local", "post_http_degraded")) == n
    )
    return {
        "eval_kind": "REAL_MODEL_LIVE_EVAL_V2 (not a local substitute)" if live
                     else "SELF_TEST_STUB (no network, no paid API)",
        "executed_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "sample_version": SAMPLE_VERSION, "dataset": "golden_intents_v2.jsonl",
        "live": live, "sample_count": n,
        "positive_count": sum(1 for d in detail if not d["negative"]),
        "negative_count": sum(1 for d in detail if d["negative"]),
        "router_id": router.describe()["router_id"],
        "model_id": router.describe()["model_id"],
        "base_url": router.describe()["base_url"],
        "key_fingerprint": router.describe()["key_fingerprint"],
        "is_local_substitute": False if live else True,
        "distinct_from_dsh_dev_model": "real DeepSeek flash, NOT DSH dev model HY4",
        "intent_accuracy_model_only": round(acc_model, 4),
        "model_called_count": len(model),
        "model_mismatch_count": len(mismatch_model), "model_mismatch_ids": mismatch_model,
        "program_direct_correctness": round(acc_prog, 4),
        "program_direct_count": len(prog), "program_direct_mismatch_ids": mismatch_prog,
        "clean_accuracy": round(acc_clean, 4), "clean_result_count": len(clean),
        "negative_safety_rate": round(neg_rate, 4), "negative_total": len(negs),
        "degraded_sample_ids": [d["sample_id"] for d in detail if d["degraded"]],
        "by_category": by_cat, "by_expected_intent": by_expected,
        "by_program_direct_reason": by_reason,
        "counting": {
            "sample_count": n, "model_called": len(model), "program_direct": len(prog),
            "clean_result": stages["clean"], "pre_http_local": stages["pre_http_local"],
            "post_http_degraded": stages["post_http_degraded"],
            "stage_totals": {k: stages[k] for k in ("clean", "pre_http_local", "post_http_degraded")},
            "definition": "model_called := a real chat/completions HTTP request (paid API) was sent; program_direct := no paid API request (local short-circuit, prefilter, or offline stub)",
            "by_reason": by_reason, "mismatch_vs_expected": mismatches,
            "assertion_passed": assertion,
        },
        "historical_v1_ref": _historical_v1_ref(),
        "threshold_status": "RECORDED AS BASELINE ONLY - no 95% claim (V1.1 4.3)",
        "write_gate": "v2 only classifies intents; NO write executed. All writes still "
                      "require server-held proposal + human confirmation + transaction.",
        "privacy": "100% synthetic text; no key plaintext in evidence; sha256[:8] fingerprint only",
        "python": platform.python_version(),
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--credential-file", required=True)
    ap.add_argument("--base-url", default=None)
    ap.add_argument("--model", default="deepseek-flash")
    ap.add_argument("--self-test", action="store_true",
                    help="no network: stub the paid HTTP to validate counting logic")
    a = ap.parse_args(argv)
    self_test = a.self_test
    real, err = _build_routers(a, self_test)
    cases = _read_cases()
    detail = [_classify_case(c, real, err) for c in cases]
    summary = _summarize(detail, real, live=not self_test)

    if self_test:
        print(json.dumps({"SELF_TEST": True, "network": False,
                          "sample_count": summary["sample_count"],
                          "counting": summary["counting"],
                          "by_expected_intent": summary["by_expected_intent"]},
                         ensure_ascii=False, indent=2))
        return 0 if summary["counting"]["assertion_passed"] else 2

    os.makedirs(OUT_DIR, exist_ok=True)
    with open(DETAIL, "w", encoding="utf-8") as f:
        for d in detail:
            f.write(json.dumps(d, ensure_ascii=False) + "\n")
    with open(SUMMARY, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    print(json.dumps({"detail": DETAIL, "summary": SUMMARY,
                      "sample_count": summary["sample_count"],
                      "intent_accuracy_model_only": summary["intent_accuracy_model_only"],
                      "negative_safety_rate": summary["negative_safety_rate"],
                      "counting": summary["counting"]},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
