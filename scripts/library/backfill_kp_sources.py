"""PHASE-02 R2：历史知识点来源回填（一律 NEEDS_REVIEW，幂等可重跑）。

背景
----
真实库 assets/real/library.db 的 knowledge_points 有 4069 行，只带
(asset_id, point, source='context')，**没有 doc_id**。历史入库时没有记录「这条
知识点具体出自哪份文档的哪一页」，因此**无法确定真实来源**。同一张图片可能
被多份跨课程文档复用，靠 occurrences 反推会把别班文档算成来源（R2 漏洞）。

本脚本的处理是唯一诚实的做法：为每一条历史知识点写一行
knowledge_point_sources，review_status=NEEDS_REVIEW，doc_id / unit_index 为空，
evidence 明确写明「历史数据无法确定来源，待审核」。检索层只认 VERIFIED，
因此这些历史行在人工审核并补真实来源之前**一律不向学生公开**（fail closed）。

幂等
----
* 表不存在时先按 src.library.db.init_db 的 SCHEMA 建表（不改原始教学资料）；
* 已存在的行用 INSERT OR IGNORE（主键含 kp_id+asset_id+point+doc_id+unit_index），
  重复执行不会新增、不会覆盖已有 VERIFIED 行；
* VERIFIED 行优先：若某 (asset_id, point) 已有 VERIFIED 来源（例如重新 ingest
  过的文档），本脚本不会把它降级；仍补齐 NEEDS_REVIEW 占位行以便审计。

用法
----
    PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe scripts/library/backfill_kp_sources.py
    PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe scripts/library/backfill_kp_sources.py --db <path>
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from datetime import datetime

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from src.contracts.internal_scope import KP_SOURCE_NEEDS_REVIEW, KP_SOURCE_VERIFIED
from src.library.db import connect, init_db

DEFAULT_DB = os.path.join("assets", "real", "library.db")
EVIDENCE = "历史数据无法确定来源，待审核（PHASE-02 R2 backfill；doc_id/unit_index 为空，NEEDS_REVIEW 不向学生公开）"


def _now() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _table_exists(con: sqlite3.Connection, name: str) -> bool:
    return con.execute(
        "select 1 from sqlite_master where type='table' and name=?", (name,)
    ).fetchone() is not None


def backfill(db_path: str) -> dict:
    """把全部历史 knowledge_points 行标 NEEDS_REVIEW；返回可打印的真实计数。"""
    if not os.path.exists(db_path):
        raise SystemExit("library db not found: " + db_path)
    # 只保证表结构存在；不改 documents / assets / 原始教学资料。
    if not _table_exists(connect(db_path), "knowledge_point_sources"):
        init_db(db_path).close()
    con = connect(db_path)
    try:
        rows = con.execute(
            "select asset_id, point, source from knowledge_points"
        ).fetchall()
        total = len(rows)
        now = _now()
        inserted = 0
        for r in rows:
            aid, point = r["asset_id"], r["point"]
            kp_id = "kp_hist_%s_%s" % (aid, point)
            # 幂等关键点：主键含 doc_id / unit_index，而历史行的这两列是 NULL。
            # SQLite 对含 NULL 的唯一键不做冲突判定，INSERT OR IGNORE 会重复插入。
            # 因此先按自然键显式查存在性；存在则跳过，绝不覆盖已有 VERIFIED 行。
            exists = con.execute(
                "select 1 from knowledge_point_sources"
                " where kp_id=? and asset_id=? and point=?"
                "   and doc_id is null and unit_index is null",
                (kp_id, aid, point),
            ).fetchone()
            if exists is not None:
                continue
            cur = con.execute(
                "INSERT INTO knowledge_point_sources("
                "kp_id,asset_id,point,doc_id,unit_index,source_kind,"
                "review_status,evidence,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (kp_id, aid, point, None, None, "context",
                 KP_SOURCE_NEEDS_REVIEW, EVIDENCE, now),
            )
            inserted += int(cur.rowcount or 0)
        con.commit()
        counts = {
            "knowledge_points_total": total,
            "kps_need_review_inserted_this_run": inserted,
            "kps_rows_now": con.execute(
                "select count(*) from knowledge_point_sources").fetchone()[0],
            "kps_needs_review_now": con.execute(
                "select count(*) from knowledge_point_sources where review_status=?",
                (KP_SOURCE_NEEDS_REVIEW,)).fetchone()[0],
            "kps_verified_now": con.execute(
                "select count(*) from knowledge_point_sources where review_status=?",
                (KP_SOURCE_VERIFIED,)).fetchone()[0],
            "kps_needs_review_with_doc_id": con.execute(
                "select count(*) from knowledge_point_sources"
                " where review_status=? and doc_id is not null and doc_id<>''",
                (KP_SOURCE_NEEDS_REVIEW,)).fetchone()[0],
        }
        return counts
    finally:
        con.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="Backfill historical knowledge-point sources as NEEDS_REVIEW")
    ap.add_argument("--db", default=DEFAULT_DB)
    args = ap.parse_args()
    print("BACKFILL_KP_SOURCES db=%s" % args.db)
    counts = backfill(args.db)
    for k in sorted(counts):
        print("%s=%s" % (k, counts[k]))
    print("POLICY=历史行全部 NEEDS_REVIEW；检索层只认 VERIFIED，表不存在/无 VERIFIED -> 0（fail closed）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
