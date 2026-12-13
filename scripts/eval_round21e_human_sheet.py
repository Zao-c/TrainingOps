# -*- coding: utf-8 -*-
"""Round 21-E 人工审核表生成 + 三轨一致性检查。

人工审核规则（明确、可复核，先固定）：
  评的是「答案文本是否真正回答了学生的问题」，不是引用是否命中。
  判定等级：
    CORRECT      答案文本直接、准确地回答了问题（数值/型号/步骤与资料一致）
    PARTIAL      有相关内容但未完整回答问题（漏了某一子问/只给定义未给结论）
    WRONG        答案与问题无关，或技术事实错误
    GAP_ABSTAIN  明确说明资料缺口，不编造（对缺资料的问题算正确处理）
    CITATION_ONLY 只给出处，无答案内容
  复核依据：读 answer 文本 + 该子问题的 GT 原文 + 引用的 context_text。
  每条留 review_note 说明判据。
"""
import json, os, sys, re, sqlite3
sys.stdout.reconfigure(encoding="utf-8")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(ROOT, "assets", "real", "library.db")

def gt_text(gt_ids):
    con = sqlite3.connect(DB)
    out = []
    try:
        for cid in gt_ids:
            body = cid[5:] if str(cid).startswith("REAL-") else str(cid)
            if "-" not in body: continue
            d, u = body.rsplit("-", 1)
            try: u = int(u)
            except ValueError: continue
            r = con.execute("select c.body_text, c.notes_text from contexts c "
                            "join documents d on d.doc_id=c.doc_id "
                            "where c.doc_id=? and c.unit_index=? "
                            "and d.sensitive_status='SAFE'", (d, u)).fetchone()
            if r: out.append(((r[0] or "") + " " + (r[1] or "")).strip()[:600])
    finally: con.close()
    return " || ".join(out)

def main():
    d = json.load(open(os.path.join(ROOT, "reports", "phase-05",
        "round21e-lead-answers-v2-grounded.json"), encoding="utf-8"))
    rows = [r for r in d["rows"] if r["answerable"] and "error" not in r]
    sheet = []
    for r in rows:
        gt = gt_text(r["gt"])
        ans = str(r["answer"] or "")
        body = str(r.get("body") or "")
        sup = r.get("support") or {}
        # 自动预填（供人工复核，不代替人工）
        if sup.get("supported"):
            pre = "CORRECT_CANDIDATE(has GT overlap)"
        elif len(body) >= 20:
            pre = "NEEDS_HUMAN(content but no GT overlap)"
        else:
            pre = "NEEDS_HUMAN(short/empty)"
        sheet.append({
            "sample_id": r["sample_id"], "sub_id": r["sub_id"],
            "query": r["q"], "gt_evidence": r["gt"],
            "gt_text": gt[:400],
            "actual_answer": ans[:700],
            "answer_body": body[:400],
            "n_citations": r["n_cit"],
            "citation_ids": r.get("citation_ids") or [],
            "auto_level": r["cls"],
            "gt_overlap": bool(sup.get("supported")),
            "gt_frags": (sup.get("sample_frags") or [])[:3],
            "pre_label": pre,
            "human_label": "", "review_note": "", "reviewer": "",
        })
    p = os.path.join(ROOT, "reports", "phase-05", "round21e-lead-human-review-sheet.json")
    json.dump({"rule": "见脚本头部 docstring；评答案文本是否真正回答问题，不评引用命中",
               "n_records": len(sheet), "records": sheet},
              open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print("人工审核表:", p, "记录数:", len(sheet))
    from collections import Counter
    print("自动预填分布:", dict(Counter(x["pre_label"] for x in sheet)))

if __name__ == "__main__": main()

