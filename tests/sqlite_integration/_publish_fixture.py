# -*- coding: utf-8 -*-
"""DELIVERY-01 / D6：测试用的「任务发布注册表」建表辅助。

为什么需要它
------------
D6 修复后，真实库路径的**课次绑定问答**必须由真实发布记录 `published_tasks`
核实（fail closed：查不到就拒绝）。而单元测试里的「迷你库」（`src.library.db
.init_db` 建出来的资产库）**只有课件表**，从来没有 `published_tasks`。

于是那些「构造迷你库 + 直接调 RealLibraryRAGService.search(tv)」的测试，
在修复后会因 fail closed 全部转红。这**不是**生产回归 —— 它们原本测的是
「没有发布注册表也能检索」这个错误前提。

正确做法（Lead 裁决，方案 A）：给迷你库补一张真实的发布注册表，
让测试表达「这个课次确实已发布给这个班」，从而在更真实的形状下验证授权。

诚实声明
--------
本模块只在**测试的迷你库**上建表插行，绝不接触 `assets/real/library.db`
（生产资产库只读）。生产库的发布行由真实业务流程写入。
"""
from __future__ import annotations

import sqlite3
from typing import Any, Dict, Iterable, Optional, Sequence, Tuple

#: 默认给 C1-SYN 发布的主课次（与生产演示数据一致）。
DEFAULT_C1_VERSION = "TV-SYN-001"
DEFAULT_C1_PUBLISHED_ID = "PT-SYN-001"
DEFAULT_CLASS = "C1-SYN"

#: DELIVERY-01 / D7：C2-SYN 的**合法**课次（与负例 TV-SYN-OTHER-CLASS 分离）。
C2_VERSION = "TV-SYN-C2-001"
C2_PUBLISHED_ID = "PT-SYN-C2-001"
C2_CLASS = "C2-SYN"

#: D7 负例：仅作「错误课次」，**绝不**在这里发布。
WRONG_VERSION = "TV-SYN-OTHER-CLASS"
SHARED_DOC = "doc_publish_fixture_shared"


def build_searchable_library(db_path: str) -> str:
    """Create scoped synthetic content using the real library schema and FTS."""
    from contextlib import closing
    from src.library.db import init_db
    from src.library.search import expand_for_fts

    docs = (
        ("doc_publish_fixture_c1", "电子技术", "ELEC", "示教器与实训步骤"),
        ("doc_publish_fixture_c2", "工业机器人操作与编程", "ROB-OP", "示教器与轨迹规划"),
        (SHARED_DOC, "电子技术", "ELEC", "第1周 教师讲稿 电子技术"),
    )
    with closing(init_db(db_path)) as conn, conn:
        for doc, root, course, title in docs:
            body = title + "。用起点、过渡点和终点记录轨迹规划。"
            conn.execute(
                "INSERT INTO documents(doc_id,source_root,rel_path,abs_path,sha256,"
                "course_code,title,extract_status,sensitive_status) "
                "VALUES(?,?,?,?,?,?,?,'indexed','SAFE')",
                (doc, root, doc + ".pdf", "/fixtures/" + doc + ".pdf", doc, course, title),
            )
            conn.execute(
                "INSERT INTO contexts(context_id,doc_id,unit_index,unit_kind,heading,body_text) "
                "VALUES(?,?,1,'page',?,?)", (doc + "-1", doc, title, body),
            )
            conn.execute(
                "INSERT INTO assets_fts(doc_id,unit_index,heading,body,notes,kp,label) "
                "VALUES(?,1,?,?,'','','')", (doc, expand_for_fts(title), expand_for_fts(body)),
            )
    return db_path

_PUBLISHED_TASKS_DDL = (
    "CREATE TABLE IF NOT EXISTS published_tasks ("
    " id INTEGER NOT NULL PRIMARY KEY,"
    " task_version_id VARCHAR(64) NOT NULL,"
    " published_task_id VARCHAR(64) NOT NULL,"
    " class_id VARCHAR(64) NOT NULL,"
    " goal TEXT NOT NULL,"
    " steps_json TEXT NOT NULL,"
    " material_refs_json TEXT NOT NULL,"
    " version INTEGER NOT NULL,"
    " UNIQUE (task_version_id))"
)


def ensure_published_tasks(
    db_path: str,
    rows: Optional[Iterable[Any]] = None,
) -> Dict[str, Any]:
    """给迷你库建 published_tasks 表并按 rows 插入发布行（幂等）。

    参数
    ----
    db_path: 迷你库路径（sqlite 文件）。
    rows: 发布行。每一项可以是
            * 字符串 -> 视为 task_version_id，class_id 取 DEFAULT_CLASS，
              published_task_id 自动派生 "PT-<version>"；
            * (task_version_id, class_id) 二元组；
            * (task_version_id, class_id, published_task_id) 三元组；
            * dict，可带 task_version_id / class_id / published_task_id /
              goal / steps_json / material_refs_json / version。
          默认（None）= 只发布 C1 主课次（向后兼容，绝大多数用例只需要它）。

    返回 {"db": path, "published": [...], "table_created": bool}。
    """
    if rows is None:
        rows = (DEFAULT_C1_VERSION,)
    con = sqlite3.connect(str(db_path))
    try:
        con.execute(_PUBLISHED_TASKS_DDL)
        published = []
        for item in rows:
            spec = _normalise(item)
            con.execute(
                "insert or ignore into published_tasks"
                "(task_version_id, published_task_id, class_id, goal,"
                " steps_json, material_refs_json, version)"
                " values(?,?,?,?,?,?,?)",
                (spec["task_version_id"], spec["published_task_id"],
                 spec["class_id"], spec["goal"], spec["steps_json"],
                 spec["material_refs_json"], spec["version"]))
            published.append(spec["task_version_id"])
        con.commit()
        return {"db": str(db_path), "published": published,
                "table_created": True}
    finally:
        con.close()


def _normalise(item: Any) -> Dict[str, Any]:
    """把各种简写形式规范化成完整发布行。"""
    if isinstance(item, dict):
        tv = str(item["task_version_id"])
        return {
            "task_version_id": tv,
            "published_task_id": str(item.get("published_task_id") or ("PT-" + tv)),
            "class_id": str(item.get("class_id") or DEFAULT_CLASS),
            "goal": str(item.get("goal") or "合成测试课次"),
            "steps_json": str(item.get("steps_json") or "[]"),
            "material_refs_json": str(item.get("material_refs_json") or "[]"),
            "version": int(item.get("version") or 1),
        }
    if isinstance(item, str):
        tv, cl, pid = item, DEFAULT_CLASS, "PT-" + item
    elif isinstance(item, (tuple, list)):
        if len(item) == 2:
            tv, cl = str(item[0]), str(item[1])
            pid = "PT-" + tv
        elif len(item) >= 3:
            tv, cl, pid = str(item[0]), str(item[1]), str(item[2])
        else:
            raise ValueError("row tuple must have 2 or 3 items")
    else:
        raise TypeError("unsupported published_tasks row spec: %r" % (item,))
    return {
        "task_version_id": tv,
        "published_task_id": pid,
        "class_id": cl,
        "goal": "合成测试课次",
        "steps_json": "[]",
        "material_refs_json": "[]",
        "version": 1,
    }


def ensure_two_class_publish(db_path: str) -> Dict[str, Any]:
    """一次发布 C1 主课次 + C2 合法课次（D7 分离后的标准形状）。

    负例 TV-SYN-OTHER-CLASS **故意不发布** —— 它必须保持「未发布 / 错误课次」
    语义，这正是 D7 要锁住的对照面。
    """
    return ensure_published_tasks(db_path, (
        (DEFAULT_C1_VERSION, DEFAULT_CLASS, DEFAULT_C1_PUBLISHED_ID),
        (C2_VERSION, C2_CLASS, C2_PUBLISHED_ID),
    ))
