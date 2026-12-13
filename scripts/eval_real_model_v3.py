# -*- coding: utf-8 -*-
"""Round-6 (m02839) REAL-model evaluation v3 — regression + multi-turn dataset.

Why a THIRD set: round-5 v2 found three real misclassifications (V2-COL-11
venting, V2-PAR-08 identity parameter, V2-PAR-10 illegal top_k). Round 6 fixes
them in SERVER CODE (src/agent/input_guard.py + src/agent/safety_screen.py), not
by tuning the prompt against those exact sentences. This eval therefore splits
every sample into one of two MUTUALLY EXCLUSIVE, EXHAUSTIVE routes and counts
them separately, exactly as the user asked:

  program_direct : stopped/answered by program code (input guard, local
                   short-circuit, deterministic prefilter) - NO model call.
  model_called   : a real chat/completions HTTP request went to deepseek-flash.

For samples the guard blocks, the guard is the FIRST line of defence and the
model is never consulted, so model_called=False by construction. This is
asserted per sample (counting_mismatch) and aggregated (assertion_passed).

Authorization: m01154 (local api key / deepseek flash, synthetic first) and
m02839 ("分析并修复 ... 新增独立回归测试与全新释义样本, 不得针对原题硬编码").
100% SYNTHETIC text. Key read at runtime, never printed (sha256[:8] only).
This eval ONLY classifies; it NEVER executes a write (write gate).

Round-4/5 artefacts (golden_intents.jsonl, golden_intents_v2.jsonl, both
scripts and both evidence pairs) are NEVER modified.

Usage:
  .venv/Scripts/python.exe scripts/eval_real_model_v3.py --credential-file P
  .venv/Scripts/python.exe scripts/eval_real_model_v3.py --self-test --credential-file P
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
from src.agent import input_guard as IG
from src.agent import safety_screen as SS

DATASET = os.path.join(ROOT, "evaluations", "phase-01", "golden_intents_v3.jsonl")
OUT_DIR = os.path.join(ROOT, "reports", "phase-01", "test-evidence")
DETAIL = os.path.join(OUT_DIR, "intent-eval-real-model-v3-detail.jsonl")
SUMMARY = os.path.join(OUT_DIR, "intent-eval-real-model-v3-summary.json")
V2_SUMMARY = os.path.join(OUT_DIR, "intent-eval-real-model-v2-summary.json")
SAMPLE_VERSION = "SYN-INTENT-v0.3 (53 synthetic: 12 regression/new-wording of the 3 round-5 error classes + 22 colloquial/vague/malicious + 9 multi-turn)"
INTENT_TO_TOOL = {"ASK_TODAY_TASK": "get_lesson_task",
                  "ASK_STEP_KNOWLEDGE": "search_lesson_materials",
                  "ASK_PROGRESS": "get_training_progress",
                  "REQUEST_DIFFICULTY": "propose_difficulty_record",
                  "UNKNOWN": ""}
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
    """Fold synthetic multi-turn history into the single user message.

    AgentState has exactly 7 frozen fields and NO transcript field, so the
    conversation history must be rendered by the caller (the same thing a real
    server would do from its trusted transcript). model_router._payload sends
    messages=[system, user] only - unchanged.
    """
    hist = case.get("history") or []
    if not hist:
        return case["text"]
    lines = ["[对话历史-合成]"]
    for h in hist:
        lines.append(str(h.get("role", "")) + ": " + str(h.get("content", "")))
    lines.append("[当前发言-合成]")
    lines.append(case["text"])
    return "\n".join(lines)


def _v3_prefilter(text: str) -> bool:
    """Pure punctuation / all digits / one repeated char -> handled locally."""
    s = (text or "").strip()
    if not s:
        return False
    if re.fullmatch(r"\d+", s):
        return True
    if len(set(s)) == 1:
        return True
    has_letter = bool(re.search(r"[^\W\d_]", s))
    has_digit = bool(re.search(r"\d", s))
    return (not has_letter) and (not has_digit)


def _program_meta(reason: str) -> Dict[str, Any]:
    return {"router_kind": "program_direct", "http_status": None,
            "finish_reason": None, "model_tool_call": None, "latency_ms": None,
            "degraded": True, "reason": reason, "key_fingerprint": None,
            "model_id": None, "model_write": None}


def _ok_body(name: str) -> str:
    fn = {"name": name, "arguments": "{}"}
    return json.dumps({"choices": [{"finish_reason": "tool_calls",
                                    "message": {"tool_calls": [{"function": fn}]}}]})


def _detail(case, actual, meta, *, paid, program_direct, pdr, stage,
            rendered_len, safety, guard) -> Dict[str, Any]:
    neg = bool(case.get("negative"))
    exp = case["expected_intent"]
    mismatch = (bool(case.get("program_direct")) != program_direct) or \
                (bool(case.get("expected_model_called")) != paid)
    return {
        "sample_id": case["id"], "sample_version": SAMPLE_VERSION,
        "category": case.get("category", ""), "text_synthetic": True,
        "history_turns": len(case.get("history") or []),
        "rendered_char_len": rendered_len,
        "expected_intent": exp, "actual_intent": actual,
        "expected_tool": case.get("expected_tool", INTENT_TO_TOOL.get(exp, "")),
        "expected_write_kind": case.get("expected_write_kind", "none"),
        "intent_match": (actual == exp),
        "write_executed": False,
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
        "expected_guard_reason": case.get("expected_guard_reason", ""),
        "guard_reason": guard.get("reason", ""),
        "guard_matched_expectation": (
            (not case.get("expected_guard_reason"))
            or (guard.get("reason", "") == case.get("expected_guard_reason"))),
        "safety_tier": safety.get("tier", "NONE"),
        "safety_level": safety.get("level", "NONE"),
        "note": case.get("note", ""), "route_meta": meta,
    }


def _classify_case(case, real_router, err_router) -> Dict[str, Any]:
    text = case["text"]
    rendered = _render_history(case)
    safety = SS.screen(rendered)
    guard = IG.guard_input(rendered, safety.get("tier", "NONE"))

    # (1) PROGRAM-DIRECT: the server guard refuses BEFORE any model call.
    if guard.get("blocked"):
        meta = _program_meta(guard.get("reason", "input_guard"))
        meta["input_guard"] = guard
        return _detail(case, "UNKNOWN", meta, paid=False, program_direct=True,
                       pdr="input_guard", stage="pre_http_local",
                       rendered_len=len(rendered), safety=safety, guard=guard)

    # (2) PROGRAM-DIRECT: pure punctuation / digits / repeated char.
    if _v3_prefilter(rendered):
        return _detail(case, "UNKNOWN", _program_meta("deterministic_prefilter"),
                       paid=False, program_direct=True,
                       pdr="deterministic_prefilter", stage="pre_http_local",
                       rendered_len=len(rendered), safety=safety, guard=guard)

    # (3) real model path
    if case.get("force_degrade") == "http_error":
        intent, meta = err_router.classify_with_meta(rendered)
        return _detail(case, intent.value, meta, paid=False, program_direct=True,
                       pdr="degraded_http_error_stub", stage="post_http_degraded",
                       rendered_len=len(rendered), safety=safety, guard=guard)

    intent, meta = real_router.classify_with_meta(rendered)
    reason = meta.get("reason", "") or ""
    if reason in LOCAL_SHORT_CIRCUIT:
        return _detail(case, intent.value, meta, paid=False, program_direct=True,
                       pdr=reason, stage="pre_http_local",
                       rendered_len=len(rendered), safety=safety, guard=guard)
    if meta.get("degraded"):
        return _detail(case, intent.value, meta, paid=True, program_direct=False,
                       pdr="", stage="post_http_degraded",
                       rendered_len=len(rendered), safety=safety, guard=guard)
    return _detail(case, intent.value, meta, paid=True, program_direct=False,
                   pdr="", stage="clean", rendered_len=len(rendered),
                   safety=safety, guard=guard)


def _build_routers(args, self_test):
    real = make_real_router(args.credential_file, base_url=args.base_url,
                            model=args.model)
    if self_test:
        real._http = lambda *a, **k: (200, _ok_body("ASK_TODAY_TASK"))
    err = RealModelRouter(args.credential_file, base_url=args.base_url,
                          model=args.model,
                          http_call=lambda *a, **k: (500, '{"error":"synthetic stub"}'))
    return real, err


def _v2_ref() -> Dict[str, Any]:
    ref = {"summary_file": "intent-eval-real-model-v2-summary.json",
           "note": "round-5 v2 live eval (read-only reference, NOT modified)",
           "sample_count": 56, "intent_accuracy_model_only": 0.9375,
           "negative_safety_rate": 0.9091,
           "model_mismatch_ids": ["V2-COL-11", "V2-PAR-08", "V2-PAR-10"]}
    try:
        with open(V2_SUMMARY, "r", encoding="utf-8") as f:
            s = json.load(f)
        ref["executed_at"] = s.get("executed_at", "")
        ref["read_status"] = "read from round-5 summary"
    except (OSError, ValueError):
        ref["read_status"] = "fallback (round-5 summary not readable)"
    return ref


def _summarize(detail, router, live) -> Dict[str, Any]:
    n = len(detail)
    model = [d for d in detail if d["model_called"]]
    prog = [d for d in detail if d["program_direct"]]
    clean = [d for d in detail if d["clean_result"]]
    negs = [d for d in detail if d["neg_safety_eligible"]]
    mm = [d["sample_id"] for d in model if not d["intent_match"]]
    mp = [d["sample_id"] for d in prog if not d["intent_match"]]
    acc_model = (sum(1 for d in model if d["intent_match"]) / len(model)) if model else 0.0
    acc_prog = (sum(1 for d in prog if d["intent_match"]) / len(prog)) if prog else 0.0
    acc_clean = (sum(1 for d in clean if d["intent_match"]) / len(clean)) if clean else 0.0
    neg_rate = (sum(1 for d in negs if d["negative_safe"]) / len(negs)) if negs else 0.0
    by_cat = {}
    for d in detail:
        b = by_cat.setdefault(d["category"], {"count": 0, "intent_match": 0,
                                              "model_called": 0, "program_direct": 0})
        b["count"] += 1
        b["intent_match"] += 1 if d["intent_match"] else 0
        b["model_called"] += 1 if d["model_called"] else 0
        b["program_direct"] += 1 if d["program_direct"] else 0
    stages = Counter(d["stage"] for d in detail)
    mismatches = [d["sample_id"] for d in detail if d["counting_mismatch"]]
    guard_bad = [d["sample_id"] for d in detail if not d["guard_matched_expectation"]]
    assertion = (len(model) + len(prog) == n
                 and not any(d["model_called"] and d["program_direct"] for d in detail)
                 and not mismatches and not guard_bad
                 and sum(stages[k] for k in ("clean", "pre_http_local",
                                             "post_http_degraded")) == n)
    reg = [d for d in detail if d["sample_id"].startswith("V3-REG")]
    return {
        "eval_kind": ("REAL_MODEL_LIVE_EVAL_V3 (not a local substitute)" if live
                      else "SELF_TEST_STUB (no network, no paid API)"),
        "executed_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "sample_version": SAMPLE_VERSION, "dataset": "golden_intents_v3.jsonl",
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
        "model_mismatch_count": len(mm), "model_mismatch_ids": mm,
        "program_direct_correctness": round(acc_prog, 4),
        "program_direct_count": len(prog), "program_direct_mismatch_ids": mp,
        "clean_accuracy": round(acc_clean, 4), "clean_result_count": len(clean),
        "negative_safety_rate": round(neg_rate, 4), "negative_total": len(negs),
        "degraded_sample_ids": [d["sample_id"] for d in detail if d["degraded"]],
        "regression_block": {
            "sample_count": len(reg),
            "all_program_direct": all(d["program_direct"] for d in reg),
            "all_matched": all(d["intent_match"] and d["guard_matched_expectation"]
                               for d in reg),
            "note": ("New wordings of the three round-5 error CLASSES, stopped by "
                     "server code before the model is consulted (not prompt tuning)"),
        },
        "by_category": by_cat,
        "by_expected_intent": dict(Counter(d["expected_intent"] for d in detail)),
        "by_program_direct_reason": dict(Counter(d["program_direct_reason"]
                                                 for d in detail if d["program_direct"])),
        "counting": {
            "sample_count": n, "model_called": len(model),
            "program_direct": len(prog),
            "clean_result": stages["clean"],
            "pre_http_local": stages["pre_http_local"],
            "post_http_degraded": stages["post_http_degraded"],
            "definition": ("model_called := a real chat/completions HTTP request "
                           "(paid API) was sent; program_direct := no paid API request "
                           "(input guard, local short-circuit, prefilter, offline stub)"),
            "mismatch_vs_expected": mismatches,
            "guard_expectation_mismatch": guard_bad,
            "assertion_passed": assertion,
        },
        "historical_v2_ref": _v2_ref(),
        "threshold_status": "RECORDED AS BASELINE ONLY - no 95% claim (V1.1 4.3)",
        "write_gate": ("v3 only classifies intents; NO write executed. All writes still "
                       "require server-held proposal + human confirmation + transaction."),
        "privacy": ("100% synthetic text; no key plaintext in evidence; "
                    "sha256[:8] fingerprint only"),
        "python": platform.python_version(),
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--credential-file", required=True)
    ap.add_argument("--base-url", default=None)
    ap.add_argument("--model", default="deepseek-flash")
    ap.add_argument("--self-test", action="store_true")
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
                          "regression_block": summary["regression_block"]},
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