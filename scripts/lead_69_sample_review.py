# -*- coding: utf-8 -*-
"""Lead 收口：生成 69 条有答案样本逐项复核表（Markdown）。"""
import json, os, sys, sqlite3
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(REPO, "assets", "real", "library.db")

def doc_id_of(cid):
    if not cid or not cid.startswith("REAL-"):
        return None
    return cid[len("REAL-"):].rsplit("-", 1)[0]

def main():
    scope = {}
    con = sqlite3.connect("file:" + DB + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    for r in con.execute("select doc_id, usage_scope, metric_eligible from documents"):
        scope[r["doc_id"]] = dict(r)
    con.close()

    src = os.path.join(REPO, "reports/phase-05/round21e-lead-answers-answer.json")
    d = json.load(open(src, encoding="utf-8"))
    rows = [r for r in (d.get("rows") or []) if r.get("answerable")]
    lines = []
    lines.append("# Round 21-E：69 条有答案样本逐项复核\n")
    lines.append("> 数据来源：`%s`（真实 HTTP，grounded + V2_RAG_STUDENT_QA_ONLY=1）\n" % os.path.basename(src))
    lines.append("> 分级口径：L0 仅出处 / L1 有知识未解决 / L2 有证据正确答案 / L3 说明缺口 / L4 无证据确定回答\n")
    lines.append("\n## 汇总\n")
    from collections import Counter
    dist = Counter(r.get("cls") for r in rows)
    lines.append("| 级别 | 数量 |\n|---|---|")
    for k in ("L2_GROUNDED_CORRECT", "L1_PARTIAL", "L0_CITATION_ONLY", "L3_GAP_ABSTAIN", "L4_UNSUPPORTED_CERTAIN"):
        lines.append("| %s | %d |" % (k, dist.get(k, 0)))
    lines.append("\n**分母 = %d（69 条有答案子问题）**\n" % len(rows))
    lines.append("\n## 逐条明细\n")
    lines.append("| # | 样本/子问题 | 问题 | 级别 | 引用数 | E-G12 | 答案摘要 |\n|---|---|---|---|---|---|---|")
    eg12 = 0
    for i, r in enumerate(rows, 1):
        cids = r.get("citation_ids") or []
        bad = 0
        for cid in cids:
            did = doc_id_of(cid)
            info = scope.get(did) if did else None
            if info and info.get("usage_scope") and info["usage_scope"] != "student_qa_ok":
                bad += 1
        if bad:
            eg12 += 1
        body = (r.get("body") or "").replace("|", "/").replace("\n", " ")[:110]
        q = (r.get("q") or "").replace("|", "/")[:60]
        lines.append("| %d | %s/%s | %s | %s | %d | %s | %s |" % (
            i, r.get("sample_id"), r.get("sub_id"), q, r.get("cls"),
            len(cids), ("违规%d" % bad) if bad else "OK", body))
    lines.append("\n## E-G12 复核\n")
    lines.append("- 违规子问题数：**%d / %d**" % (eg12, len(rows)))
    lines.append("- 判定：%s" % ("PASS" if eg12 == 0 else "FAIL"))
    out = os.path.join(REPO, "reports/phase-05/round21e-lead-69-sample-review.md")
    open(out, "w", encoding="utf-8").write("\n".join(lines))
    print("saved", out)
    print("rows:", len(rows), "dist:", dict(dist), "eg12:", eg12)

if __name__ == "__main__":
    main()
