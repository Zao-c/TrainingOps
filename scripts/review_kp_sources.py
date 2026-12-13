# -*- coding: utf-8 -*-
"""知识点来源人工审核工具（RAG-QUALITY-GATE-05）。

边界（任务硬要求，代码内强制）：
  * 只允许**单条**审核：一次一个 (asset_id, point) + 明确的 doc_id/unit_index；
  * 四项齐全才可 VERIFIED：doc_id 非空、unit_index 非空、evidence 非空、
    reviewer 非空（审核人可追溯）；
  * 禁止按图片共现批量标记：不接受 asset_id 级批量、"把该 asset 所有关联文档
    都当来源"的路径；每个来源必须单独给 unit_index 与 evidence；
  * doc_id/unit_index 必须能在真实库 contexts 表命中，否则拒绝（防假来源）；
  * 默认 dry-run，只打印将要做的变更；--apply 才写库。

用法：
  .venv/Scripts/python.exe scripts/review_kp_sources.py --list-needs-review --limit 20
  .venv/Scripts/python.exe scripts/review_kp_sources.py \
      --asset-id img_xxx --point 二极管 --doc-id doc_xxx --unit-index 5 \
      --evidence "第3周课件第5页正文明确讲二极管单向导电" \
      --reviewer "teacher-zhang" --apply
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DB = os.path.join(REPO_ROOT, "assets", "real", "library.db")

VERIFIED = "VERIFIED"
NEEDS_REVIEW = "NEEDS_REVIEW"


def _connect(path: str) -> sqlite3.Connection:
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    return con


def list_need_review(con: sqlite3.Connection, limit: int) -> list:
    rows = con.execute(
        "select kp_id, asset_id, point, source_kind, review_status, evidence"
        " from knowledge_point_sources where review_status=? order by kp_id limit ?",
        (NEEDS_REVIEW, limit)).fetchall()
    return [dict(r) for r in rows]


def verify_one(con: sqlite3.Connection, *, asset_id: str, point: str,
               doc_id: str, unit_index, evidence: str, reviewer: str,
               apply: bool) -> dict:
    """单条审核。四项齐全 + 真实上下文命中才允许 VERIFIED。"""
    problems = []
    if not (asset_id or "").strip():
        problems.append("asset_id 必填")
    if not (point or "").strip():
        problems.append("point 必填")
    if not (doc_id or "").strip():
        problems.append("doc_id 必填（不允许留空冒充来源）")
    if unit_index is None or str(unit_index).strip() == "":
        problems.append("unit_index 必填")
    if not (evidence or "").strip():
        problems.append("evidence 必填（必须写清原始文档哪一页/段讲了什么）")
    if not (reviewer or "").strip():
        problems.append("reviewer 必填（审核人可追溯）")
    if problems:
        return {"ok": False, "action": "rejected", "problems": problems}

    unit = int(unit_index)
    # 防假来源：doc_id + unit_index 必须真实存在于 contexts
    ctx = con.execute(
        "select heading, body_text from contexts where doc_id=? and unit_index=?",
        (doc_id, unit)).fetchone()
    if ctx is None:
        return {"ok": False, "action": "rejected",
                "problems": ["doc_id/unit_index 在真实库 contexts 中不存在: %s#%s"
                             % (doc_id, unit)]}

    # 必须是表里已有的 (asset_id, point) 行，不能凭审核凭空造知识点
    row = con.execute(
        "select kp_id, review_status from knowledge_point_sources"
        " where asset_id=? and point=? limit 1", (asset_id, point)).fetchone()
    if row is None:
        return {"ok": False, "action": "rejected",
                "problems": ["knowledge_point_sources 中不存在该 (asset_id, point)"]}

    kp_id = row["kp_id"]
    before = row["review_status"]
    # 如果该 (asset_id,point) 已有某个 VERIFIED 来源行，则新增一条独立 VERIFIED
    # 来源行（同一知识点可有多个真实来源），而不是覆盖别人已审的证据。
    # kp_id 必须唯一到 unit_index：同一知识点可在同一文档的多个单元出现（真实库已见）。
    base = kp_id
    while base.startswith("kp_rev_"):
        base = base[len("kp_rev_"):]
    new_kp_id = "kp_rev_%s_%s_u%s" % (base, doc_id, unit)
    action = "upgrade_in_place" if not con.execute(
        "select 1 from knowledge_point_sources where kp_id=?", (new_kp_id,)).fetchone() \
        else "already_reviewed"

    result = {
        "ok": True, "action": action, "kp_id": kp_id, "asset_id": asset_id,
        "point": point, "doc_id": doc_id, "unit_index": unit,
        "before": before, "after": VERIFIED, "reviewer": reviewer,
        "context_heading": (ctx["heading"] or "")[:60],
        "applied": apply,
    }
    if not apply:
        return result

    con.execute(
        "insert into knowledge_point_sources("
        "kp_id,asset_id,point,doc_id,unit_index,source_kind,review_status,"
        "evidence,created_at) values(?,?,?,?,?,?,?,?,datetime('now'))",
        (new_kp_id, asset_id, point, doc_id, unit, "manual_review",
         VERIFIED, "%s | reviewer=%s" % (evidence.strip(), reviewer.strip())))
    con.commit()
    return result


def stats(con: sqlite3.Connection) -> dict:
    total = con.execute("select count(*) from knowledge_point_sources").fetchone()[0]
    by_status = dict(con.execute(
        "select review_status, count(*) from knowledge_point_sources group by 1").fetchall())
    verified_with_doc = con.execute(
        "select count(*) from knowledge_point_sources"
        " where review_status=? and doc_id is not null and unit_index is not null",
        (VERIFIED,)).fetchone()[0]
    return {"total_rows": total, "by_status": by_status,
            "verified_with_doc_and_unit": verified_with_doc}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="知识点来源人工审核（单条、可追溯、默认 dry-run）")
    ap.add_argument("--db", default=os.environ.get("V2_LIBRARY_DB") or DEFAULT_DB)
    ap.add_argument("--list-needs-review", action="store_true")
    ap.add_argument("--limit", type=int, default=20)
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("--asset-id", default="")
    ap.add_argument("--point", default="")
    ap.add_argument("--doc-id", default="")
    ap.add_argument("--unit-index", default=None)
    ap.add_argument("--evidence", default="")
    ap.add_argument("--reviewer", default="")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)

    if not os.path.exists(args.db):
        print("ERROR: db not found: " + args.db, file=sys.stderr)
        return 2
    con = _connect(args.db)
    try:
        if args.stats:
            print("STATS " + str(stats(con)))
        if args.list_needs_review:
            for r in list_need_review(con, args.limit):
                print("NEEDS_REVIEW " + str(r))
        if args.asset_id or args.point:
            res = verify_one(con, asset_id=args.asset_id, point=args.point,
                             doc_id=args.doc_id, unit_index=args.unit_index,
                             evidence=args.evidence, reviewer=args.reviewer,
                             apply=args.apply)
            print("RESULT " + str(res))
            return 0 if res.get("ok") else 1
        return 0
    finally:
        con.close()


if __name__ == "__main__":
    raise SystemExit(main())
