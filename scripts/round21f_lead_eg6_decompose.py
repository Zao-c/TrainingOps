# -*- coding: utf-8 -*-
"""Round 21-F / Lead: E-G6 = 33/69 的四段式精确拆解。

把 47.83% 拆成四个互斥桶，每一桶对应不同的修复方向：
  B1 答案取材于 GT 资料                     -> 正确
  B2 GT 已被引用，但答案文本取自其它 chunk   -> 组装层选错 chunk（新发现，可修）
  B3 引用了同文档其它 unit                   -> 检索粒度/排序
  B4 引用了完全不同的文档                    -> 召回或语料覆盖
  B5 无引用                                  -> 证据不足
"""
from __future__ import annotations
import json, os, sqlite3, sys
sys.stdout.reconfigure(encoding="utf-8")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(ROOT, "assets", "real", "library.db")
ART = os.path.join(ROOT, "reports", "phase-05", "round21e-lead-answers-v2-grounded.json")
OUT = os.path.join(ROOT, "reports", "phase-05", "round21f-lead-eg6-decomposition.json")
MIN_CHARS = 12


def parse(cid):
    s = str(cid or "")
    b = s[5:] if s.startswith("REAL-") else s
    if "-" not in b:
        return None, None
    doc, unit = b.rsplit("-", 1)
    try:
        return doc, int(unit)
    except ValueError:
        return doc, None


def norm(s):
    return "".join(str(s or "").split())


def ctx_text(con, cids):
    parts = []
    for cid in cids:
        doc, unit = parse(cid)
        if doc is None or unit is None:
            continue
        r = con.execute(
            "select body_text, notes_text from contexts where doc_id=? and unit_index=?",
            (doc, unit)).fetchone()
        if r:
            parts.append(norm((r[0] or "") + (r[1] or "")))
    return parts


def answer_in_gt(body, gt_ctxs):
    """官方口径：答案正文存在 >=12 字连续片段出现在 GT 上下文中。"""
    nb = norm(body)
    if not nb or not gt_ctxs:
        return False
    for ctx in gt_ctxs:
        for i in range(0, max(0, len(nb) - MIN_CHARS + 1)):
            if nb[i:i + MIN_CHARS] in ctx:
                return True
    return False


def main():
    d = json.load(open(ART, encoding="utf-8"))
    rows = [r for r in d["rows"] if r["answerable"]]
    con = sqlite3.connect(DB)

    buckets = {"B1_answer_from_gt": [], "B2_gt_cited_answer_elsewhere": [],
               "B3_same_doc_other_unit": [], "B4_different_doc": [], "B5_no_citation": []}
    for r in rows:
        cits = [c for c in (r.get("citation_ids") or []) if c]
        gts = [g for g in (r.get("gt") or []) if g]
        body = r.get("body") or ""
        item = {"sample_id": r["sample_id"], "sub_id": r["sub_id"], "q": r.get("q")}

        gt_in = bool(gts) and any(g in cits for g in gts)
        official = answer_in_gt(body, ctx_text(con, gts))

        if official:
            buckets["B1_answer_from_gt"].append(item)
        elif gt_in:
            buckets["B2_gt_cited_answer_elsewhere"].append(item)
        elif not cits:
            buckets["B5_no_citation"].append(item)
        else:
            gt_docs = {parse(g)[0] for g in gts if parse(g)[0]}
            cit_docs = {parse(c)[0] for c in cits if parse(c)[0]}
            if gt_docs & cit_docs:
                buckets["B3_same_doc_other_unit"].append(item)
            else:
                buckets["B4_different_doc"].append(item)
    con.close()

    n = len(rows)
    counts = {k: len(v) for k, v in buckets.items()}
    out = {
        "generated_for": "Round 21-F / RAG-ANSWER-QUALITY-06 (Lead)",
        "official_metric": {"name": "gt_support_rate (E-G6)",
                            "value": 33, "denominator": n,
                            "rate": round(33 / n, 4),
                            "definition": "答案正文存在 >=12 字连续片段出现在 GT 上下文"},
        "buckets": counts,
        "rates": {k: round(v / n, 4) for k, v in counts.items()},
        "meaning": {
            "B1_answer_from_gt": "答案取材于 GT 资料（正确，占总分母的 47.83%）",
            "B2_gt_cited_answer_elsewhere": "GT 已被引用，但答案文本取自其它 chunk —— 组装层选错来源",
            "B3_same_doc_other_unit": "引用了同文档其它 unit —— 检索粒度/排序问题",
            "B4_different_doc": "引用了完全不同文档 —— 召回或语料覆盖问题",
            "B5_no_citation": "无引用",
        },
        "actionable": {
            "B2": "优先修：GT 在引用里却没被用来生成答案，属于答案组装层可改进项",
            "B3+B4": "检索质量：需要更好的排序/召回（与 top_k 截断、22/35 误答同源）",
        },
        "detail": buckets,
    }
    json.dump(out, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    print("=== E-G6 = 33/69 四段式拆解（分母 %d） ===" % n)
    for k in ("B1_answer_from_gt", "B2_gt_cited_answer_elsewhere",
              "B3_same_doc_other_unit", "B4_different_doc", "B5_no_citation"):
        print("  %-32s %3d  (%.2f%%)" % (k, counts[k], 100.0 * counts[k] / n))
    print()
    print("  校验：B1 应等于官方 33 =", counts["B1_answer_from_gt"])
    print("saved:", OUT)


if __name__ == "__main__":
    main()
