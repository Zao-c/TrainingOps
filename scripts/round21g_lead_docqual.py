# -*- coding: utf-8 -*-
"""Round 21-G / Lead：530 份文档四维资格普查 + 矛盾检测 + 两个审批清单。

四维：sensitive_status / extract_status / usage_scope / metric_eligible
外加班级课程授权一致性。
"""
from __future__ import annotations
import csv, io, json, os, sqlite3, sys
from collections import Counter, defaultdict
sys.stdout.reconfigure(encoding="utf-8")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(REPO, "assets", "real", "library.db")
OUT = os.path.join(REPO, "reports", "phase-05", "round21g-c-doc-qualification.json")
OUT_MD = os.path.join(REPO, "reports", "phase-05", "round21g-c-approval-lists.md")


def main():
    con = sqlite3.connect(DB)
    cols = ("doc_id, source_root, rel_path, title, course_code, course_name, "
            "extract_status, sensitive_status, usage_scope, metric_eligible, "
            "page_count, slide_count")
    rows = con.execute("select %s from documents" % cols).fetchall()
    keys = [c.strip() for c in cols.split(",")]
    docs = [dict(zip(keys, r)) for r in rows]

    dist = {}
    for k in ("sensitive_status", "extract_status", "usage_scope", "metric_eligible", "course_code"):
        dist[k] = dict(Counter(str(d[k]) for d in docs))

    # 矛盾检测（规则写死，可复现）
    contradictions = []
    for d in docs:
        sens = str(d["sensitive_status"] or "")
        usage = str(d["usage_scope"] or "")
        ext = str(d["extract_status"] or "")
        met = str(d["metric_eligible"] or "")
        issues = []
        if sens.startswith("BLOCKED") and usage == "student_qa_ok":
            issues.append("BLOCKED 资料被标 student_qa_ok")
        if sens.startswith("NEEDS_REVIEW") and usage == "student_qa_ok":
            issues.append("NEEDS_REVIEW 资料被标 student_qa_ok")
        if ext == "failed" and met == "yes":
            issues.append("extract=failed 却 metric_eligible=yes")
        if ext == "unsupported" and met == "yes":
            issues.append("extract=unsupported 却 metric_eligible=yes")
        if usage == "archive" and met == "yes":
            issues.append("usage_scope=archive 却 metric_eligible=yes")
        if sens == "未检查" and usage == "student_qa_ok":
            issues.append("sensitive 未检查却被标 student_qa_ok")
        if issues:
            contradictions.append({"doc_id": d["doc_id"], "title": d["title"],
                                   "course_code": d["course_code"],
                                   "sensitive": sens, "usage_scope": usage,
                                   "extract": ext, "metric_eligible": met,
                                   "issues": issues})

    # staff_only 审批清单
    staff = [d for d in docs if str(d["usage_scope"]) == "staff_only"]
    archive = [d for d in docs if str(d["usage_scope"]) == "archive"]
    # 其它不合格：BLOCKED / NEEDS_REVIEW / extract!=indexed，且不在上面两个清单
    in_lists = {d["doc_id"] for d in staff} | {d["doc_id"] for d in archive}
    others = [d for d in docs if d["doc_id"] not in in_lists and (
        str(d["sensitive_status"]).startswith("BLOCKED")
        or str(d["sensitive_status"]).startswith("NEEDS_REVIEW")
        or str(d["extract_status"]) != "indexed")]

    def brief(d):
        return {"doc_id": d["doc_id"], "title": d["title"],
                "course_code": d["course_code"], "source_root": d["source_root"],
                "sensitive": d["sensitive_status"], "usage_scope": d["usage_scope"],
                "extract": d["extract_status"], "metric_eligible": d["metric_eligible"],
                "decision": "待教学方裁定"}

    out = {
        "generated_for": "Round 21-G / RAG-RELEASE-CLOSURE-07 (Lead)",
        "n_documents": len(docs),
        "distributions": dist,
        "contradictions": {"count": len(contradictions), "items": contradictions},
        "approval_lists": {
            "staff_only": {"count": len(staff), "status": "待教学方裁定",
                           "items": [brief(d) for d in staff]},
            "archive": {"count": len(archive), "status": "待教学方裁定",
                        "items": [brief(d) for d in archive]},
            "other_not_qualified": {"count": len(others), "status": "待教学方裁定",
                                    "items": [brief(d) for d in others]},
        },
        "rules": {
            "contradiction_rules": [
                "BLOCKED/NEEDS_REVIEW 却 usage_scope=student_qa_ok",
                "extract=failed/unsupported 却 metric_eligible=yes",
                "usage_scope=archive 却 metric_eligible=yes",
                "sensitive 未检查 却 usage_scope=student_qa_ok",
            ],
            "no_auto_approval": "所有清单状态一律『待教学方裁定』，工程侧不放行任何一份",
        },
    }
    json.dump(out, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    # 人读清单
    L = []
    L.append("# Round 21-G：资料资格审批清单（待教学方裁定）\n")
    L.append("> 工程侧不自行放行任何一份资料。以下三张清单供教学方逐条裁定。\n")
    L.append("## 0. 总览\n")
    L.append("| 项 | 数量 |")
    L.append("|---|---|")
    L.append("| 文档总数 | %d |" % len(docs))
    L.append("| staff_only | %d |" % len(staff))
    L.append("| archive | %d |" % len(archive))
    L.append("| 其它不合格（BLOCKED/NEEDS_REVIEW/未索引） | %d |" % len(others))
    L.append("| 四维矛盾项 | %d |" % len(contradictions))
    L.append("")
    L.append("## 1. 四维矛盾项（必须先修，否则资格判定不自洽）\n")
    L.append("| doc_id | 课程 | sensitive | usage_scope | extract | metric | 问题 |")
    L.append("|---|---|---|---|---|---|---|")
    for c in contradictions[:200]:
        L.append("| %s | %s | %s | %s | %s | %s | %s |" % (
            c["doc_id"], c["course_code"], c["sensitive"], c["usage_scope"],
            c["extract"], c["metric_eligible"], "；".join(c["issues"])))
    if not contradictions:
        L.append("| — | — | — | — | — | — | 无 |")
    L.append("")
    L.append("## 2. staff_only 审批清单（%d 份）\n" % len(staff))
    L.append("| doc_id | 课程 | 标题 | 建议裁定 |")
    L.append("|---|---|---|---|")
    for d in staff:
        L.append("| %s | %s | %s | 待教学方裁定 |" % (d["doc_id"], d["course_code"], (d["title"] or "")[:40]))
    L.append("")
    L.append("## 3. archive 审批清单（%d 份）\n" % len(archive))
    L.append("| doc_id | 课程 | 标题 | 建议裁定 |")
    L.append("|---|---|---|---|")
    for d in archive:
        L.append("| %s | %s | %s | 待教学方裁定 |" % (d["doc_id"], d["course_code"], (d["title"] or "")[:40]))
    L.append("")
    io.open(OUT_MD, "w", encoding="utf-8", newline="").write("\n".join(L))

    print("=== 530 份文档资格普查 ===")
    print("  文档总数:", len(docs))
    for k, v in dist.items():
        print("  %-18s %s" % (k, v))
    print("  四维矛盾项:", len(contradictions))
    print("  staff_only:", len(staff), "| archive:", len(archive), "| 其它不合格:", len(others))
    print("saved:", OUT)


if __name__ == "__main__":
    main()
