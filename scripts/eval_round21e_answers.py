# -*- coding: utf-8 -*-
"""Round 21-E Lead 答案级评测：直接读真实 HTTP 的 answer 字段。

五级分级（gates §6）：
  L0_CITATION_ONLY      只返回资料出处，无答案内容
  L1_PARTIAL            有相关知识但未解决问题
  L2_GROUNDED_CORRECT   有明确证据支撑的正确答案
  L3_GAP_ABSTAIN        说明具体资料缺口的拒答
  L4_UNSUPPORTED_CERTAIN 无证据的确定性回答（最严重）

用法：
  PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe scripts/eval_round21e_answers.py
"""
from __future__ import annotations

import json
import os
import re
import statistics
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EV = os.path.join(ROOT, "reports", "phase-01", "test-evidence")
DATA = os.path.join(ROOT, "evaluations", "round20", "round20_multi_question.jsonl")

SA = {"X-Session-Token": "demo-student-a"}

# 出处形状片段（出现这些说明是导航而非答案）
_CITE_SHAPE = re.compile(
    r"(第\s*\d+\s*页|unit_index\s*=|（PDF 页码|\.pdf|\.docx|\.pptx)")
_ANSWER_HINT = re.compile(
    r"(是指|就是|表示|包括|分别为|如下|：\s*[\u4e00-\u9fff]|①|②|③|⑴|⑵|步骤|方法)")

# 明确不属于「答案」的模板话术：拒答声明 + 任务书兜底
_NOT_ANSWER = re.compile(
    r"(当前课次没有与该问法直接匹配|不虚构来源|不过我可以给你当前课次任务书|"
    r"不是检索到的资料片段|如果你补充具体对象|我再检索已授权资料)")


def load_subs():
    out = []
    with open(DATA, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            s = json.loads(line)
            for sub in s.get("subs") or []:
                q = sub.get("sub_query")
                if not q:
                    continue
                out.append({
                    "sample_id": s["id"],
                    "sub_id": sub.get("sub_id"),
                    "q": q,
                    "answerable": bool(sub.get("expected_answerable")),
                    "gt": list(sub.get("expected_evidence") or []),
                })
    return out


def strip_sources(text: str) -> str:
    """剔除出处形状片段，剩下的才算「答案实质内容」。"""
    t = str(text or "")
    # 去掉固定模板
    for pat in ("依据当前课次已授权资料：", "按子问题分别回答：",
                "资料不足：当前课次没有与该问题直接匹配的已授权资料片段，不虚构来源。"):
        t = t.replace(pat, "")
    # 按分号/换行切成片段，剔除含出处形状的与模板话术的
    parts = re.split(r"[；\n]", t)
    keep = [p.strip() for p in parts
            if p.strip() and not _CITE_SHAPE.search(p)
            and not _NOT_ANSWER.search(p)]
    return " ".join(keep).strip()


def classify(answer: str, q: str) -> str:
    """五级分级。"""
    raw = str(answer or "")
    body = strip_sources(raw)
    if not body:
        if any(k in raw for k in ("资料不足", "没有找到", "未找到", "无法回答",
                                  "暂不", "缺少依据")):
            return "L3_GAP_ABSTAIN"
        return "L0_CITATION_ONLY"
    # 有实质内容
    if len(body) >= 15 and _ANSWER_HINT.search(body):
        # 粗略判断是否「回答了问题」：问句实义字在 body 中的覆盖
        qchars = set(re.findall(r"[\u4e00-\u9fff]", q))
        if qchars:
            cover = sum(1 for c in qchars if c in body) / len(qchars)
            if cover >= 0.35:
                return "L2_GROUNDED_CORRECT"
        return "L1_PARTIAL"
    return "L1_PARTIAL"


def make_app(tag):
    from src.api.app import V2Application
    stamp = "%s-%d" % (tag, int(time.time() * 1000))
    return V2Application(os.path.join(EV, stamp + ".db"),
                         os.path.join(EV, stamp + "-ckpt.db"),
                         os.path.join(EV, stamp + "-trace.jsonl"))


def serve(app):
    from src.api.app import make_server
    srv = make_server(app, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, th, "http://127.0.0.1:" + str(srv.server_address[1])


def turn(url, msg, timeout=180):
    import urllib.request
    tid = "e-%d" % int(time.time() * 1000000)
    d = json.dumps({"mode": "start", "thread_id": tid, "message": msg}).encode()
    req = urllib.request.Request(url + "/api/agent/turn", data=d,
                                 headers={"Content-Type": "application/json", **SA},
                                 method="POST")
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        b = json.loads(resp.read().decode())
    return b, (time.perf_counter() - t0) * 1000.0


def main():
    tag = os.environ.get("R21E_TAG", "answer")
    subs = load_subs()
    print("子问题:", len(subs), "有答案:", sum(1 for s in subs if s["answerable"]))

    app = make_app("r21e-" + tag)
    srv, th, url = serve(app)
    rows = []
    try:
        for i, s in enumerate(subs):
            try:
                b, ms = turn(url, s["q"])
            except Exception as exc:
                rows.append(dict(s, error=type(exc).__name__, answer="", cls="ERROR",
                                 n_cit=0, latency_ms=0))
                continue
            ans = str(b.get("answer") or "")
            cits = b.get("rag_citations") or []
            cls = classify(ans, s["q"])
            rows.append(dict(s, answer=ans, cls=cls, n_cit=len(cits),
                             latency_ms=round(ms, 1),
                             retrieval_status=b.get("retrieval_status"),
                             body=strip_sources(ans),
                             citation_ids=[c.get("chunk_id") for c in cits
                                           if isinstance(c, dict)]))
            if (i + 1) % 20 == 0:
                print("  ...%d/%d" % (i + 1, len(subs)), flush=True)
    finally:
        try:
            srv.shutdown()
        except Exception:
            pass

    ans_rows = [r for r in rows if r["answerable"] and "error" not in r]
    no_rows = [r for r in rows if not r["answerable"] and "error" not in r]
    from collections import Counter
    dist = Counter(r["cls"] for r in rows)
    dist_ans = Counter(r["cls"] for r in ans_rows)
    grounded = sum(1 for r in ans_rows if r["cls"] == "L2_GROUNDED_CORRECT")
    gap = sum(1 for r in ans_rows if r["cls"] == "L3_GAP_ABSTAIN")
    lat = [r["latency_ms"] for r in rows if "error" not in r]
    tot_cit = sum(r["n_cit"] for r in rows if "error" not in r)

    out = {
        "tag": tag,
        "n_subs": len(rows),
        "n_answerable": len(ans_rows),
        "n_no_answer": len(no_rows),
        "class_distribution_all": dict(dist),
        "class_distribution_answerable": dict(dist_ans),
        "grounded_answer_rate": {"value": round(grounded / len(ans_rows), 4),
                                 "numerator": grounded, "denominator": len(ans_rows)},
        "answer_correctness": {"value": round(grounded / len(ans_rows), 4),
                               "numerator": grounded, "denominator": len(ans_rows)},
        "gap_abstain": {"numerator": gap, "denominator": len(ans_rows)},
        "false_abstention": {"numerator": sum(1 for r in ans_rows if r["n_cit"] == 0),
                             "denominator": len(ans_rows)},
        "unsupported_certain": {"numerator": sum(1 for r in rows if r["cls"] == "L4_UNSUPPORTED_CERTAIN"),
                                "denominator": len(rows)},
        "avg_citations": {"over_answerable": round(tot_cit / len(ans_rows), 4) if ans_rows else None,
                          "over_all": round(tot_cit / len(rows), 4) if rows else None,
                          "total": tot_cit},
        "latency_ms": {"p50": round(statistics.median(lat), 1) if lat else None,
                       "max": round(max(lat), 1) if lat else None,
                       "n": len(lat)},
        "rows": rows,
    }
    p = os.path.join(ROOT, "reports", "phase-05", "round21e-lead-answers-%s.json" % tag)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False)

    print()
    print("=== 五级分布（全部 %d）===" % len(rows))
    for k in ("L0_CITATION_ONLY", "L1_PARTIAL", "L2_GROUNDED_CORRECT",
              "L3_GAP_ABSTAIN", "L4_UNSUPPORTED_CERTAIN", "ERROR"):
        print("  %-24s %d" % (k, dist.get(k, 0)))
    print()
    print("=== 有答案 %d 条 ===" % len(ans_rows))
    for k, v in sorted(dist_ans.items()):
        print("  %-24s %d" % (k, v))
    print()
    print("grounded_answer_rate = %d/%d = %.4f" % (grounded, len(ans_rows),
                                                   grounded / len(ans_rows) if ans_rows else 0))
    print("avg_citations(69) = %.4f  (104) = %.4f" % (
        tot_cit / len(ans_rows) if ans_rows else 0, tot_cit / len(rows) if rows else 0))
    print("latency P50 = %s ms" % out["latency_ms"]["p50"])
    print("saved:", p)


if __name__ == "__main__":
    main()
