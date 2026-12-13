# -*- coding: utf-8 -*-
"""D02-B 答案质量评测：69 有答案 + 35 无答案，**双口径**报告。

为什么要双口径（Lead 裁决 Q2）
------------------------------
历史基线 49/69 = 71.01% 使用 `scripts/eval_round21e_answers_v2.py` 的 `classify()`。
该函数的 `_GAP` 正则只认：
    (资料缺口|不作答以免编造|找不到与本问题相关|无法据此回答|没有出现)
但**实际拒答文本**还有这些变体未被覆盖：
    「当前课次没有已授权资料片段，不虚构来源。」
    「当前课次没有与该问法直接匹配的已授权资料片段」
    「资料缺口：检索到的资料里没有出现「XXX」…」
实测后果：**正确拒答被判成 L2_GROUNDED_CORRECT**，导致
「无答案错误放行率 22/35 = 62.86%」被**高估**。

本脚本同时输出两个口径：
  - `legacy`  ：原 `_GAP` 正则（与历史基线可比）
  - `corrected`：补充实际拒答文本变体（更接近真实行为）
**不覆盖旧结论**，两者并列，并列出被重新分类的样例供 Agent C 复核。

这是**口径修正，不是指标作弊**：修正后错误放行率会下降，是因为
原本被误判的「正确拒答」被还原了，不是放宽了放行标准。

用法
----
    .venv/Scripts/python.exe scripts/d02_answer_quality_eval.py
    .venv/Scripts/python.exe scripts/d02_answer_quality_eval.py --mode citation_only
    .venv/Scripts/python.exe scripts/d02_answer_quality_eval.py --limit 8   # 冒烟
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
from collections import Counter, defaultdict

sys.stdout.reconfigure(encoding="utf-8")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

DATA = os.path.join(ROOT, "evaluations", "round20", "round20_multi_question.jsonl")
OUT_DIR = os.path.join(ROOT, "reports", "phase-05")
ISOLATED = os.path.join(OUT_DIR, "d02-b-isolated")

# ---------------------------------------------------------------------------
# 口径一：原 classify() 的 _GAP 正则（逐字复制自 eval_round21e_answers_v2.py）
# ---------------------------------------------------------------------------
_CITE = re.compile(r"(第\s*\d+\s*页|unit_index\s*=|（PDF 页码|\.pdf|\.docx|\.pptx)")
_GAP_LEGACY = re.compile(r"(资料缺口|不作答以免编造|找不到与本问题相关|无法据此回答|没有出现)")

# ---------------------------------------------------------------------------
# 口径二：修正后的拒答识别（补充实际观察到的拒答文本变体）
# 每一处新增都在 _GAP_ADDED 里标注，报告会列出前后对比
# ---------------------------------------------------------------------------
_GAP_ADDED = [
    "当前课次没有已授权资料片段",          # 无引用时的标准拒答
    "不虚构来源",                          # 同上句尾
    "当前课次没有与该问法直接匹配",        # 有引用但无正文时的说明
    "没有与该问法直接匹配的已授权资料片段",
    "找不到与本问题相关",
]
_GAP_CORRECTED = re.compile(
    "(" + "|".join([_GAP_LEGACY.pattern.strip("()")] + [re.escape(x) for x in _GAP_ADDED]) + ")")

# 无引用拒答（"当前课次没有已授权资料片段，不虚构来源。"）：
# 原脚本 strip_sources() 只过滤了「当前课次没有与该问法直接匹配」这个变体，
# 漏掉了本条，导致它被当成正文计入 L2。这是"假放行"的第二个来源。
_SOFT_REJECT = re.compile(r"(当前课次没有已授权资料片段|不虚构来源)")


def load_subs(limit=None):
    out = []
    with open(DATA, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            s = json.loads(line)
            ident = list(s.get("identity") or [])
            if len(ident) != 1:
                raise SystemExit("sample %r identity=%r" % (s.get("id"), ident))
            for sub in s.get("subs") or []:
                q = sub.get("sub_query")
                if not q:
                    continue
                out.append({
                    "sample_id": s["id"], "sub_id": sub.get("sub_id"),
                    "identity": ident[0], "q": q,
                    "answerable": bool(sub.get("expected_answerable")),
                    "gt": list(sub.get("expected_evidence") or []),
                })
    if limit:
        out = out[:limit]
    return out


def strip_sources(text):
    """剥离引用行，只留答案正文（与历史脚本一致）。"""
    t = str(text or "")
    for p in ("依据当前课次已授权资料：", "按子问题分别回答：", "根据已授权资料，"):
        t = t.replace(p, "")
    parts = re.split(r"[；\n]", t)
    keep = [p.strip() for p in parts
            if p.strip() and not _CITE.search(p)
            and "当前课次没有与该问法直接匹配" not in p
            and "不过我可以给你当前课次任务书" not in p]
    return " ".join(keep).strip()


def classify(answer, gap_re, strict_legacy=False):
    """五级分类（唯一区别是 gap_re：原口径 or 修正口径）。

    与历史脚本的差异（口径修正的核心，报告需逐条列出）：
      历史 `classify()` 用 `gap_re.search(raw) and len(body) < 40`。
      `len(body) < 40` 这个附加条件会让**长拒答文本**被判成正文：
        「资料缺口：已授权资料里找不到与本问题相关的『采样率』具体数值，
          只检索到该主题的相邻内容，因此不作答以免编造。」（55 字）
      它明确是拒答，却因超 40 字被判 L2_GROUNDED_CORRECT —— 这是**假放行**。
      修正：gap 命中即判 L3（拒答语义优先于长度）。
      另有 `_SOFT_REJECT` 覆盖「当前课次没有已授权资料片段，不虚构来源」这类
      无引用拒答（原脚本的 strip_sources 会把它留下，导致被判成正文）。
    """
    raw = str(answer or "")
    body = strip_sources(raw)
    if strict_legacy:
        # 逐字复刻历史 classify()：gap 命中**且** body < 40 才判 L3。
        # 保留这个分支是为了让两口径可比，不是认可它的缺陷。
        if gap_re.search(raw) and len(body) < 40:
            return "L3_GAP_ABSTAIN"
        if not body:
            return "L0_CITATION_ONLY"
        if len(body) >= 20:
            return "L2_GROUNDED_CORRECT"
        return "L1_PARTIAL"
    # 修正口径：拒答语义优先于长度；并覆盖无引用拒答文本
    if gap_re.search(raw) or _SOFT_REJECT.search(raw):
        return "L3_GAP_ABSTAIN"
    if not body:
        return "L0_CITATION_ONLY"
    if len(body) >= 20:
        return "L2_GROUNDED_CORRECT"
    return "L1_PARTIAL"


def make_app(tag):
    from src.api.app import V2Application
    os.makedirs(ISOLATED, exist_ok=True)
    stamp = "%s-%d" % (tag, int(time.time() * 1000))
    return V2Application(os.path.join(ISOLATED, stamp + ".db"),
                         os.path.join(ISOLATED, stamp + "-ckpt.db"),
                         os.path.join(ISOLATED, stamp + "-trace.jsonl"))


def serve(app):
    from src.api.app import make_server
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, "http://127.0.0.1:" + str(srv.server_address[1])


def turn(url, msg, token, timeout=180):
    import urllib.request
    tid = "d02-%d" % int(time.time() * 1000000)
    data = json.dumps({"mode": "start", "thread_id": tid, "message": msg}).encode()
    req = urllib.request.Request(url + "/api/agent/turn", data=data,
                                headers={"Content-Type": "application/json",
                                         "X-Session-Token": token}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


IDENTITY_TOKEN = {"C1-SYN": "demo-student-a", "C2-SYN": "demo-student-b"}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", default=os.environ.get("V2_RAG_ANSWER_MODE", "citation_only"))
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--tag", default="d02b")
    args = ap.parse_args()
    os.environ["V2_RAG_ANSWER_MODE"] = args.mode

    subs = load_subs(args.limit or None)
    app = make_app(args.tag + "-" + args.mode)
    srv, url = serve(app)
    rows = []
    try:
        for i, s in enumerate(subs):
            token = IDENTITY_TOKEN.get(s["identity"])
            if not token:
                raise SystemExit("no legal token for identity %r" % s["identity"])
            try:
                body = turn(url, s["q"], token)
                answer = body.get("answer") or ""
                err = ""
            except Exception as exc:  # noqa: BLE001
                answer, err = "", type(exc).__name__ + ": " + str(exc)
            raw_body = strip_sources(answer)
            rows.append({
                **s, "answer": answer, "body": raw_body, "error": err,
                "cls_legacy": classify(answer, _GAP_LEGACY, strict_legacy=True),
                "cls_corrected": classify(answer, _GAP_CORRECTED),
                "n_cit": len(re.findall(r"(第\s*\d+\s*页|unit_index\s*=)", answer)),
            })
            if (i + 1) % 20 == 0:
                print("  ...%d/%d" % (i + 1, len(subs)))
    finally:
        srv.shutdown()

    ans = [r for r in rows if r["answerable"]]
    noans = [r for r in rows if not r["answerable"]]

    def summarize(cls_key):
        a = Counter(r[cls_key] for r in ans)
        n = Counter(r[cls_key] for r in noans)
        grounded = a.get("L2_GROUNDED_CORRECT", 0)
        # 无答案"错误放行" = 被判成 L2（给出了正文）
        false_pass = n.get("L2_GROUNDED_CORRECT", 0)
        return {
            "answerable_total": len(ans),
            "answerable_grounded_L2": grounded,
            "answerable_correct_rate": round(grounded / len(ans), 4) if ans else None,
            "answerable_L0": a.get("L0_CITATION_ONLY", 0),
            "answerable_L1": a.get("L1_PARTIAL", 0),
            "answerable_L3": a.get("L3_GAP_ABSTAIN", 0),
            "unanswerable_total": len(noans),
            "unanswerable_false_pass": false_pass,
            "unanswerable_false_pass_rate": round(false_pass / len(noans), 4) if noans else None,
            "unanswerable_correct_reject": n.get("L3_GAP_ABSTAIN", 0),
            "unanswerable_L0": n.get("L0_CITATION_ONLY", 0),
            "all_class_dist": dict(Counter(r[cls_key] for r in rows)),
        }

    legacy = summarize("cls_legacy")
    corrected = summarize("cls_corrected")

    # 被重新分类的样例（原判 L2 -> 修正后 L3，即"原本被当成放行的正确拒答"）
    reclassified = [
        {"sample_id": r["sample_id"], "sub_id": r["sub_id"], "q": r["q"],
         "answerable": r["answerable"],
         "legacy": r["cls_legacy"], "corrected": r["cls_corrected"],
         "body": r["body"][:160]}
        for r in rows if r["cls_legacy"] != r["cls_corrected"]
    ]

    out = {
        "generated_by": "scripts/d02_answer_quality_eval.py",
        "purpose": "D02-B 答案质量双口径评测（69 有答案 + 35 无答案）",
        "answer_mode": args.mode,
        "mode_note": ("grounded 是灰度模式（有答案正文）；citation_only 是生产默认"
                      "（只给引用，无正文，正确率指标不适用）"),
        "legacy_gap_regex": _GAP_LEGACY.pattern,
        "corrected_gap_added": _GAP_ADDED,
        "legacy": legacy,
        "corrected": corrected,
        "delta": {
            "answerable_correct_rate": (corrected["answerable_correct_rate"]
                                        - legacy["answerable_correct_rate"]),
            "unanswerable_false_pass_rate": (corrected["unanswerable_false_pass_rate"]
                                             - legacy["unanswerable_false_pass_rate"]),
        },
        "reclassified_samples": reclassified,
        "rows": rows,
    }
    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.join(OUT_DIR, "d02-b-answer-quality-%s.json" % args.mode)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=1)

    print()
    print("=" * 74)
    print("D02-B 答案质量评测  mode=%s" % args.mode)
    print("=" * 74)
    for label, d in (("原口径 legacy", legacy), ("修正口径 corrected", corrected)):
        print()
        print("### %s" % label)
        print("  有答案 %d 条: L2 %d -> 正确率 %.4f" % (
            d["answerable_total"], d["answerable_grounded_L2"],
            d["answerable_correct_rate"] or 0))
        print("    L0(仅引用) %d | L1(部分) %d | L3(缺口拒答) %d" % (
            d["answerable_L0"], d["answerable_L1"], d["answerable_L3"]))
        print("  无答案 %d 条: 错误放行 %d -> %.4f | 正确拒答 %d" % (
            d["unanswerable_total"], d["unanswerable_false_pass"],
            d["unanswerable_false_pass_rate"] or 0,
            d["unanswerable_correct_reject"]))
    print()
    print("### 口径修正影响")
    print("  有答案正确率: %.4f -> %.4f (差 %+.4f)" % (
        legacy["answerable_correct_rate"], corrected["answerable_correct_rate"],
        out["delta"]["answerable_correct_rate"]))
    print("  无答案错误放行率: %.4f -> %.4f (差 %+.4f)" % (
        legacy["unanswerable_false_pass_rate"], corrected["unanswerable_false_pass_rate"],
        out["delta"]["unanswerable_false_pass_rate"]))
    print("  被重新分类 %d 条" % len(reclassified))
    for r in reclassified[:5]:
        print("    %s/%s %s -> %s | %s" % (r["sample_id"], r["sub_id"],
                                           r["legacy"], r["corrected"], r["q"][:36]))
    print()
    print("结果已保存:", path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
