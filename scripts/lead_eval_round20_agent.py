# -*- coding: utf-8 -*-
"""Round-20 Lead 独立评测：走 Agent 路径衡量拆分效果（对照 B 的检索层基线）。

为什么单独写这个
----------------
teammate-b 的 scripts/eval_round20.py 直接调用 RealLibraryRAGService.search(整句)，
**绕过了拆分逻辑**（拆分在 src/agent/nodes.py + src/agent/multi_question.py）。
用它衡量「多问句能力」会得到与拆分前完全相同的数字，无法证明拆分有效。

本脚本走**真实 Agent 路径**，读响应里的 sub_questions 字段，逐子问题判定：
  * 有答案子问题：answerable=True 且 chunk_ids 非空且引用命中标注证据
  * 无答案子问题：answerable=False 且 chunk_ids 为空
这样才真正衡量「部分回答」能力。

运行：
  cd training-ai-platform-v2 && PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe scripts/lead_eval_round20_agent.py
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REAL_DB = os.path.join(ROOT, "assets", "real", "library.db")
DATASET = os.path.join(ROOT, "evaluations", "round20", "round20_multi_question.jsonl")
EV = os.path.join(ROOT, "reports", "phase-01", "test-evidence")


def emit(step, obj):
    payload = {"step": step}
    payload.update(obj if isinstance(obj, dict) else {"items": obj})
    print(json.dumps(payload, ensure_ascii=False), flush=True)


def norm(s):
    return "".join(ch for ch in str(s or "") if not ch.isspace()).lower()


def main() -> int:
    os.makedirs(EV, exist_ok=True)
    if not os.path.exists(DATASET):
        emit("FATAL", {"error": "dataset missing"})
        return 2
    os.environ["V2_LIBRARY_DB"] = REAL_DB
    os.environ.pop("V2_RAG_SOURCE", None)
    os.environ["V2_LIBRARY_EXPORTS"] = os.path.join(EV, "lead-r20-eval-exports")

    import httpx
    from src.api.app import V2Application, make_server

    samples = [json.loads(l) for l in open(DATASET, encoding="utf-8")]
    stamp = "lead-r20-agent-%d" % int(time.time() * 1000)
    app = V2Application(os.path.join(EV, stamp + ".db"),
                        os.path.join(EV, stamp + "-ckpt.db"),
                        os.path.join(EV, stamp + "-trace.jsonl"))
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:" + str(srv.server_address[1])

    token_of = {"C1-SYN": "demo-student-a", "C2-SYN": "demo-student-b"}
    per_sample = []
    try:
        with httpx.Client(base_url=base, timeout=120.0) as c:
            for s in samples:
                tok = token_of.get((s.get("identity") or ["C1-SYN"])[0],
                                   "demo-student-a")
                tid = "r20eval-%s-%d" % (s["id"], int(time.time() * 1000000))
                try:
                    r = c.post("/api/agent/turn", headers={"X-Session-Token": tok},
                               json={"mode": "start", "thread_id": tid,
                                     "message": s["query"]})
                    j = r.json()
                except Exception as exc:  # noqa: BLE001
                    j = {"_error": str(exc)}
                got = j.get("sub_questions") or []
                got_norm = [norm(x.get("sub_query")) for x in got]
                ann = s["subs"]
                # 逐子问题匹配：按标注 sub_query 在识别结果里找最相似项
                matched = []
                for a in ann:
                    target = norm(a["sub_query"])
                    best, best_i = None, -1
                    used = [m[1] for m in matched]
                    # 匹配策略：先严格包含，再退化为「字符集重叠率」。
                    # 真实拆分与标注常因标点/助词差异（「时，同步」vs「时同步」、
                    # 「应该按」vs「按」）无法严格包含，用重叠率才测得准。
                    for i, g in enumerate(got_norm):
                        if i in used:
                            continue
                        if g and (g in target or target in g):
                            best, best_i = g, i
                            break
                    if best_i < 0:
                        # 退化匹配：按 2-gram 重叠率找最相似且未被占用的一段
                        def _bg(s):
                            return {s[k:k + 2] for k in range(len(s) - 1)} if len(s) > 1 else {s}
                        tb = _bg(target)
                        best_score, best_i2 = 0.0, -1
                        for i, g in enumerate(got_norm):
                            if i in used or not g:
                                continue
                            gb = _bg(g)
                            if not tb or not gb:
                                continue
                            score = len(tb & gb) / float(len(tb | gb))
                            if score > best_score:
                                best_score, best_i2 = score, i
                        if best_i2 >= 0 and best_score >= 0.5:
                            best, best_i = got_norm[best_i2], best_i2
                    if best_i >= 0:
                        matched.append((a, best_i))
                sub_results = []
                for a in ann:
                    hit = next((m[1] for m in matched if m[0]["sub_id"] == a["sub_id"]), -1)
                    if hit < 0:
                        sub_results.append({"sub_id": a["sub_id"],
                                            "detected": False,
                                            "answerable": None,
                                            "n_ids": 0,
                                            "expect_answerable": a["expected_answerable"],
                                            "evidence_hit": False})
                        continue
                    g = got[hit]
                    ids = list(g.get("chunk_ids") or [])
                    exp = list(a.get("expected_evidence") or [])
                    ev_hit = any(e in ids for e in exp) if exp else False
                    sub_results.append({"sub_id": a["sub_id"], "detected": True,
                                        "answerable": bool(g.get("answerable")),
                                        "n_ids": len(ids),
                                        "expect_answerable": a["expected_answerable"],
                                        "evidence_hit": ev_hit})
                per_sample.append({"id": s["id"], "case": s["case"],
                                   "n_annot": len(ann),
                                   "n_detected": len(got),
                                   "sub_results": sub_results,
                                   "answer_head": str(j.get("answer") or "")[:300]})
    finally:
        try:
            srv.shutdown()
        except Exception:
            pass

    # ---- 7 项指标 ----
    n_samp = len(per_sample)
    n_annot = sum(p["n_annot"] for p in per_sample)
    n_detected = sum(p["n_detected"] for p in per_sample)
    n_matched = sum(sum(1 for x in p["sub_results"] if x["detected"]) for p in per_sample)
    ans_total = ans_answered = ans_rejected = ans_correct = 0
    noans_total = noans_misanswered = 0
    cited_total = cited_ok = 0
    all_ok_samples = 0
    for p in per_sample:
        ok_all = True
        for x in p["sub_results"]:
            if x["expect_answerable"]:
                ans_total += 1
                if not x["detected"] or x["answerable"] is not True:
                    ans_rejected += 1
                    ok_all = False
                    continue
                ans_answered += 1
                cited_total += 1
                if x["evidence_hit"]:
                    ans_correct += 1
                    cited_ok += 1
                else:
                    ok_all = False
            else:
                noans_total += 1
                if x["detected"] and x["answerable"] is True:
                    noans_misanswered += 1
                    ok_all = False
                if x["detected"] and x["n_ids"]:
                    ok_all = False
        if ok_all:
            all_ok_samples += 1

    def ratio(a, b):
        return round(a / b, 4) if b else 0.0

    metrics = {
        "1_sub_recognition_accuracy": ratio(n_matched, n_detected),
        "2_sub_recall_completeness": ratio(n_matched, n_annot),
        "3_answerable_correct_rate": ratio(ans_correct, ans_total),
        "4_noanswer_misanswer_rate": ratio(noans_misanswered, noans_total),
        "5_answerable_falsereject_rate": ratio(ans_rejected, ans_total),
        "6_citation_accuracy": ratio(cited_ok, cited_total),
        "7_overall_completion": ratio(all_ok_samples, n_samp),
    }
    by_case = {}
    for case in ("all", "part", "none"):
        ps = [p for p in per_sample if p["case"] == case]
        if not ps:
            continue
        ok = 0
        for p in ps:
            good = True
            for x in p["sub_results"]:
                if x["expect_answerable"]:
                    if not (x["detected"] and x["answerable"] is True and x["evidence_hit"]):
                        good = False
                else:
                    if x["detected"] and (x["answerable"] is True or x["n_ids"]):
                        good = False
            if good:
                ok += 1
        by_case[case] = {"n": len(ps), "overall_completion": ratio(ok, len(ps))}

    out = {"dataset": DATASET, "n_samples": n_samp, "n_annotated_subs": n_annot,
           "n_detected_subs": n_detected, "metrics": metrics,
           "by_case": by_case, "per_sample": per_sample}
    print("=" * 70, flush=True)
    print("Round-20 Lead 独立评测（真实 Agent 路径，读 sub_questions）", flush=True)
    print("=" * 70, flush=True)
    for k, v in metrics.items():
        print("%-34s = %.4f" % (k, v), flush=True)
    for case, d in by_case.items():
        print("CASE %-5s n=%-3d 整体完成率=%.4f"
              % (case, d["n"], d["overall_completion"]), flush=True)
    failed = [p["id"] for p in per_sample
              if any((x["expect_answerable"] and not (x["detected"]
                      and x["answerable"] is True and x["evidence_hit"]))
                     or ((not x["expect_answerable"]) and x["detected"]
                         and (x["answerable"] is True or x["n_ids"]))
                     for x in p["sub_results"])]
    print("n_failures=%d" % len(failed), flush=True)
    print("failure_ids=%r" % failed, flush=True)
    out["n_failures"] = len(failed)
    out["failure_ids"] = failed
    path = os.path.join(EV, "lead-r20-agent-eval.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=1)
    print("WROTE " + path, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
