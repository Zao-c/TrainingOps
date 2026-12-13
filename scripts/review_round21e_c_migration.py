# -*- coding: utf-8 -*-
"""Round 21-E / task-28 (Agent C)：四维资格字段 migration（M1-M3）。

**本脚本由 Agent C 编写，但不由 C 执行**（C 的写作用域不含 src/ 与 library.db）。
执行者：Lead 或 Agent A。

用法：
  # 1. 先看会做什么（不写库）
  .venv/Scripts/python.exe scripts/review_round21e_c_migration.py --dry-run

  # 2. 备份后应用
  cp assets/real/library.db assets/real/library.db.bak-r21e
  .venv/Scripts/python.exe scripts/review_round21e_c_migration.py --apply

  # 3. 验证
  .venv/Scripts/python.exe scripts/review_round21e_c_migration.py --verify

  # 4. 回滚（只回滚字段值；SQLite 不支持 DROP COLUMN 的旧版本用重建表）
  .venv/Scripts/python.exe scripts/review_round21e_c_migration.py --rollback

设计原则：
  * M1-M3 全部是**零行为变化**：只加字段、只回填、检索 SQL 不读新字段。
  * 默认值选择保证既有 443 份可检索文档行为不变。
  * 所有取值白名单化，非法值拒绝。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(REPO, "assets", "real", "library.db")

USAGE_SCOPE_VALUES = ("student_qa_ok", "staff_only", "archive")
METRIC_ELIGIBLE_VALUES = ("yes", "no", "pending")

#: 回填规则表：(路径片段, usage_scope, metric_eligible, 理由)
#: 顺序敏感 —— 先匹配者优先。
BACKFILL_RULES = [
    ("/excluded/admin_noise/", "archive", "no",
     "行政噪音（职称通知/实训基地介绍/专业介绍/课程建设方案），非教学内容"),
    ("/excluded/low_text_ppt/", "archive", "no", "低文本量 PPT，无可抽取正文"),
    ("/excluded/temp_files/", "archive", "no", "临时文件"),
    ("/excluded/unrelated/", "staff_only", "pending",
     "上游 triage 标 unrelated，但内容为电子技术课程教材；"
     "需教学方裁定是否可用于学生问答与计入评测"),
    ("/active/core_docs/", "student_qa_ok", "pending",
     "核心课件，上游 active/ 标 'no by itself'；内容可用但评测资格待定"),
    ("/datasets/gold/", "student_qa_ok", "yes", "教师已验收版本"),
    ("/datasets/candidate/", "staff_only", "no", "待教师复核，不得用于学生问答"),
    ("/datasets/reviews/", "staff_only", "no", "人工复核记录，非教学材料"),
    ("/active/", "student_qa_ok", "yes", "本地教学运行语料"),
]


def classify(rel_path: str):
    """按路径推导 (usage_scope, metric_eligible, reason)。"""
    rel = rel_path or ""
    for pat, usage, metric, reason in BACKFILL_RULES:
        if pat in rel:
            return usage, metric, reason
    return ("student_qa_ok", "yes", "默认：已授权根内的常规教学资料")


def finalize(usage: str, metric: str, reason: str,
             sensitive: str, extract: str):
    """附加收紧规则 + D4 联动。

    设计修正（C 自查后调整，理由写清）：
      初版把「非 SAFE 或非 indexed」一律降级为 staff_only/no，
      结果把 100+ 份正常教学课件（RAPID语言概览.pdf、主要上课内容…）误降级。
      那是我把「能否解析」与「业务上该不该用」混为一谈了 —— 正是本轮要区分的两个维度。

    正确规则（**只按业务用途收紧，不按解析状态收紧**）：
      * D1 内容不安全（sensitive_status != 'SAFE'）-> 不得 student_qa_ok
        （这是真实的安全约束，必须有）
      * D2 解析状态不进 D3：未索引的课件仍是教学材料，只是检索不到，
        这是 extract_status 的职责，不应污染 usage_scope
      * metric_eligible 与 usage 联动：archive/staff_only 不可能是 yes
        （评测只能用学生/教师认可的材料，staff_only 是未裁定或内部材料）
    """
    # D1：内容安全是硬约束
    if sensitive != "SAFE" and usage == "student_qa_ok":
        usage = "staff_only"
        reason += "；收紧：内容非 SAFE -> 不得用于学生问答"
    # D4 与 D3 联动
    if usage != "student_qa_ok" and metric == "yes":
        metric = "no"
        reason += "；收紧：非学生可用材料 -> metric_eligible=no"
    # 未索引 -> 无法进入检索，评测资格当然为 no（但不影响 usage_scope）
    if extract != "indexed" and metric == "yes":
        metric = "no"
        reason += "；未索引 -> metric_eligible=no"
    return usage, metric, reason


def _cols(con):
    return [r[1] for r in con.execute("pragma table_info(documents)")]


def plan(con):
    """计算回填计划（不写库）。"""
    docs = list(con.execute(
        "select doc_id, rel_path, sensitive_status, extract_status from documents"))
    rows = []
    for d in docs:
        usage, metric, reason = classify(d[1])
        usage, metric, reason = finalize(usage, metric, reason, d[2], d[3])
        assert usage in USAGE_SCOPE_VALUES, "非法 usage_scope: %s" % usage
        assert metric in METRIC_ELIGIBLE_VALUES, "非法 metric: %s" % metric
        rows.append({"doc_id": d[0], "rel_path": d[1], "usage_scope": usage,
                     "metric_eligible": metric, "reason": reason,
                     "sensitive": d[2], "extract": d[3]})
    return rows


def cmd_dry_run(con):
    cols = _cols(con)
    rows = plan(con)
    print("=== DRY RUN（不写库）===")
    print("documents 现有字段数: %d" % len(cols))
    print("需要新增字段: usage_scope=%s, metric_eligible=%s" % (
        "已存在" if "usage_scope" in cols else "待新增",
        "已存在" if "metric_eligible" in cols else "待新增"))
    print()
    from collections import Counter
    print("usage_scope 回填分布: %r" % dict(Counter(r["usage_scope"] for r in rows)))
    print("metric_eligible 分布: %r" % dict(Counter(r["metric_eligible"] for r in rows)))
    print()
    print("--- 非默认值的文档（会改变观测，但 M1-M3 不改变检索行为）---")
    for r in rows:
        if r["usage_scope"] != "student_qa_ok" or r["metric_eligible"] != "yes":
            print("  %-9s %-8s %s" % (r["usage_scope"], r["metric_eligible"],
                                      os.path.basename(r["rel_path"] or "")[:52]))
    print()
    print("总计 %d 份文档" % len(rows))


def cmd_apply(con):
    cols = _cols(con)
    if "usage_scope" not in cols:
        con.execute("ALTER TABLE documents ADD COLUMN usage_scope TEXT "
                    "DEFAULT 'student_qa_ok'")
        print("[M1] 新增 usage_scope")
    if "metric_eligible" not in cols:
        con.execute("ALTER TABLE documents ADD COLUMN metric_eligible TEXT "
                    "DEFAULT 'yes'")
        print("[M1] 新增 metric_eligible")
    rows = plan(con)
    n = 0
    for r in rows:
        con.execute("UPDATE documents SET usage_scope=?, metric_eligible=? "
                    "WHERE doc_id=?", (r["usage_scope"], r["metric_eligible"],
                                       r["doc_id"]))
        n += 1
    con.commit()
    print("[M2] 回填 %d 份文档" % n)
    print("[M3] 检索 SQL 不改 —— 行为零变化")
    print("完成。回滚命令: --rollback")


def cmd_verify(con):
    cols = _cols(con)
    print("=== VERIFY ===")
    ok = True
    for c in ("usage_scope", "metric_eligible"):
        present = c in cols
        print("  字段 %-16s : %s" % (c, "存在" if present else "**缺失**"))
        ok = ok and present
    if not ok:
        print("结果: FAIL")
        return 1
    from collections import Counter
    d3 = dict(Counter(r[0] for r in con.execute(
        "select usage_scope from documents")))
    d4 = dict(Counter(r[0] for r in con.execute(
        "select metric_eligible from documents")))
    print("  usage_scope 分布      : %r" % d3)
    print("  metric_eligible 分布  : %r" % d4)
    bad = con.execute(
        "select count(*) from documents where usage_scope not in "
        "('student_qa_ok','staff_only','archive') or metric_eligible not in "
        "('yes','no','pending')").fetchone()[0]
    print("  非法取值数            : %d" % bad)
    # 一致性：非 SAFE 不得 student_qa_ok
    viol = con.execute(
        "select count(*) from documents where sensitive_status != 'SAFE' "
        "and usage_scope='student_qa_ok'").fetchone()[0]
    print("  非SAFE 却 student_qa_ok : %d" % viol)
    print("结果: %s" % ("PASS" if bad == 0 and viol == 0 else "FAIL"))
    return 0 if (bad == 0 and viol == 0) else 1


def cmd_rollback(con):
    cols = _cols(con)
    print("=== ROLLBACK ===")
    if "usage_scope" in cols:
        con.execute("UPDATE documents SET usage_scope='student_qa_ok'")
        print("  usage_scope 已重置为默认值 student_qa_ok")
    if "metric_eligible" in cols:
        con.execute("UPDATE documents SET metric_eligible='yes'")
        print("  metric_eligible 已重置为默认值 yes")
    con.commit()
    print("完成。字段保留但全部为默认值 = 与迁移前行为等价。")
    print("（若需彻底删列：SQLite 3.35+ 支持 ALTER TABLE ... DROP COLUMN）")


def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--apply", action="store_true")
    g.add_argument("--verify", action="store_true")
    g.add_argument("--rollback", action="store_true")
    ap.add_argument("--db", default=DB)
    a = ap.parse_args()

    if not os.path.exists(a.db):
        print("DB 不存在: %s" % a.db)
        return 2
    ro = a.dry_run or a.verify
    con = sqlite3.connect(("file:%s?mode=ro" % a.db) if ro else a.db, uri=ro)
    try:
        if a.dry_run:
            cmd_dry_run(con); return 0
        if a.apply:
            return cmd_apply(con) or 0
        if a.verify:
            return cmd_verify(con)
        if a.rollback:
            return cmd_rollback(con) or 0
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
