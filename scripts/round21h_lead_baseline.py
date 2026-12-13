# -*- coding: utf-8 -*-
"""Round 21-H / Lead: 质量基线重建（按 C1 / C2 / 整体分口径）。

输入：Agent B 的全量评测产物（逐样本，含身份、任务版本、资料范围、检索候选、
最终引用、最终答案、自动分级、GT 支持）。本脚本**独立重算**所有指标，
不采信 B 自报的数字——Lead 对最终结论负责。

指标口径（与 Round 21-E/F 保持可比）：
  有答案正确回答率    L2_GROUNDED_CORRECT / 有答案子问题
  无答案错误放行率    无答案子问题中 L2（给出了正文）的比例
  有答案误拒率        有答案子问题中 L0/L1/L3（未给出正文）的比例
  GT 取材率           GT 上下文与答案正文有 >=12 字连续重合
  引用忠实度          引用 chunk 的正文片段能在答案正文里找到对应要素
  关键事实支持率      support.supported（GT 原文支持）
  多子问题完成率      多子问题样本中，其全部子问题均 L2 的比例
  数值与单位正确率    答案同时含 GT 数值与单位
  P50 / P95 延迟

用法：
  .venv/Scripts/python.exe scripts/round21h_lead_baseline.py
"""
from __future__ import annotations

import json
import os
import re
import statistics
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

SRC = os.path.join(ROOT, "reports", "phase-05", "round21h-b-answers-v1-grounded.json")
OUT = os.path.join(ROOT, "reports", "phase-05", "round21h-lead-baseline.json")
LIB = os.path.join(ROOT, "assets", "real", "library.db")

_NUM = re.compile(r"\d+(?:\.\d+)?")
_UNIT = re.compile(r"(mA|A|V|mV|Hz|kHz|ms|s|Ω|欧|伏|安|赫|毫秒|秒|度|mm|cm|%|％)")


def pct(num, den):
    return dict(numerator=num, denominator=den,
                value=round(num / den, 4) if den else None)


def chunk_text_map(chunk_ids):
    """把 citation chunk_id 回查到真实 context 正文（真实 SQL，不猜测）。"""
    import sqlite3
    out = {}
    if not chunk_ids:
        return out
    con = sqlite3.connect(LIB)
    try:
        for cid in chunk_ids:
            body = cid[5:] if str(cid).startswith("REAL-") else str(cid)
            if "-" not in body:
                continue
            doc_id, unit = body.rsplit("-", 1)
            try:
                u = int(unit)
            except ValueError:
                continue
            row = con.execute(
                "select c.body_text from contexts c where c.doc_id=? and c.unit_index=?",
                (doc_id, u)).fetchone()
            if row:
                out[cid] = (row[0] or "")[:1200]
    finally:
        con.close()
    return out


def norm(s):
    return re.sub(r"[\s\u3000]+", "", str(s or ""))


def faithfulness(body, chunk_ids, cache):
    """引用忠实度：引用正文里至少有一段 >=12 字连续片段出现在答案正文中。"""
    if not chunk_ids:
        return None
    nb = norm(body)
    if not nb:
        return False
    need = chunk_ids
    got = chunk_text_map([c for c in need if c not in cache])
    cache.update(got)
    hits = 0
    for cid in chunk_ids:
        ctx = norm(cache.get(cid) or "")
        if not ctx:
            continue
        found = False
        for i in range(0, max(0, len(ctx) - 12 + 1)):
            if ctx[i:i + 12] in nb:
                found = True
                break
        if found:
            hits += 1
    return hits >= 1


def numeric_unit_ok(body, gt_ctx):
    """数值与单位正确率：GT 里有数值时，答案要同时出现该数值与一个单位。"""
    nums = _NUM.findall(gt_ctx or "")
    if not nums:
        return None
    nb = str(body or "")
    has_num = any(n in nb for n in nums)
    has_unit = bool(_UNIT.search(nb))
    return bool(has_num and has_unit)


def main() -> int:
    data = json.load(open(SRC, encoding="utf-8"))
    rows = data["rows"]
    cache = {}

    # GT 上下文（用于数值单位指标）：复用评测脚本同口径的 gt_context
    from scripts.eval_round21e_answers_v2 import gt_context  # noqa: E402

    # 多子问题样本分组
    per_sample = {}
    for r in rows:
        per_sample.setdefault(r["sample_id"], []).append(r)

    for r in rows:
        r["_faithful"] = faithfulness(r.get("body") or r.get("answer") or "",
                                      r.get("citation_ids") or [], cache)
        if r.get("answerable") and r.get("gt"):
            ctx = "\n".join(gt_context(r["gt"]))
            r["_numunit"] = numeric_unit_ok(r.get("body") or r.get("answer") or "", ctx)
        else:
            r["_numunit"] = None

    def block(subset, label):
        ans = [r for r in subset if r.get("answerable")]
        noans = [r for r in subset if not r.get("answerable")]
        errs = [r for r in subset if r.get("cls") == "ERROR"]
        l2 = lambda r: r.get("cls") == "L2_GROUNDED_CORRECT"
        l0 = lambda r: r.get("cls") in ("L0_CITATION_ONLY", "L1_PARTIAL", "L3_GAP_ABSTAIN")
        lat = [r["latency_ms"] for r in subset if r.get("latency_ms")]
        lat_sorted = sorted(lat)
        p95 = lat_sorted[min(len(lat_sorted) - 1, int(round(0.95 * (len(lat_sorted) - 1))))] if lat_sorted else None
        # 多子问题完成率：只看"本口径内的子问题"，一个样本的子问题若部分落在别的
        # identity，就不该混进来（否则 C2 的完成率会被 C1 的子问题稀释）。
        ids = {id(r) for r in subset}
        multi = [v for v in per_sample.values()
                 if len(v) > 1 and all(id(x) in ids for x in v)]
        multi_done = sum(1 for v in multi if all(l2(x) for x in v))
        faith = [r["_faithful"] for r in subset if r["_faithful"] is not None]
        numu = [r["_numunit"] for r in subset if r["_numunit"] is not None]
        return dict(
            label=label,
            n_subs=len(subset), n_answerable=len(ans), n_noanswer=len(noans),
            n_error=len(errs),
            answer_correct=pct(sum(1 for r in ans if l2(r)), len(ans)),
            noanswer_false_release=pct(sum(1 for r in noans if l2(r)), len(noans)),
            answer_false_reject=pct(sum(1 for r in ans if l0(r)), len(ans)),
            gt_support=pct(sum(1 for r in ans if (r.get("support") or {}).get("supported")), len(ans)),
            citation_faithfulness=pct(sum(1 for x in faith if x), len(faith)),
            multi_sub_completion=pct(multi_done, len(multi)),
            numeric_unit=pct(sum(1 for x in numu if x), len(numu)),
            latency_p50=round(statistics.median(lat), 1) if lat else None,
            latency_p95=round(p95, 1) if p95 is not None else None,
            avg_citations=round(sum(r.get("n_cit") or 0 for r in subset) / len(subset), 3) if subset else None,
        )

    out = dict(
        generated_for="Round 21-H / Lead quality baseline (recomputed independently)",
        source=os.path.relpath(SRC, ROOT),
        reviewer="lead-ai-assisted",
        reviewer_note="AI 辅助评审；未经真人复核，不得作为对外结论",
        identity_bindings=data.get("identity_bindings"),
        publish=data.get("publish"),
        overall=block(rows, "ALL"),
        by_identity={
            "C1-SYN": block([r for r in rows if r.get("identity") == "C1-SYN"], "C1-SYN"),
            "C2-SYN": block([r for r in rows if r.get("identity") == "C2-SYN"], "C2-SYN"),
        },
        per_sample_rows=rows,
    )
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=1)

    for k in ("overall", "by_identity"):
        if k == "overall":
            print("=== 整体 ===")
            b = out["overall"]
            for key in ("n_subs", "n_answerable", "n_noanswer", "answer_correct",
                        "noanswer_false_release", "answer_false_reject", "gt_support",
                        "citation_faithfulness", "multi_sub_completion", "numeric_unit",
                        "latency_p50", "latency_p95"):
                print("  %-24s %s" % (key, b[key]))
        else:
            for ident, b in out["by_identity"].items():
                print("=== %s ===" % ident)
                for key in ("n_subs", "n_answerable", "n_noanswer", "answer_correct",
                            "noanswer_false_release", "answer_false_reject", "gt_support",
                            "citation_faithfulness", "multi_sub_completion", "numeric_unit",
                            "latency_p50", "latency_p95"):
                    print("  %-24s %s" % (key, b[key]))
    print("\nsaved:", OUT)
    return 0


if __name__ == "__main__":
    sys.exit(main())
