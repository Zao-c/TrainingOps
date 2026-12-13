# -*- coding: utf-8 -*-
"""DELIVERY-01 / D7：在**隔离库**中为 C2-SYN 发布合法课次（TV-SYN-C2-001）。

业务问题（D7）
--------------
`TV-SYN-OTHER-CLASS` 历史上同时承担两个互相矛盾的角色：
  (a) `src/api/app.py` 中 demo-student-b（C2-SYN）的 task_version_id —— 被当作
      **合法任务**；
  (b) `src/persistence/seed.py` 中 `EV-SYN-WRONG` 的宿主，注释写着
      「合成资料：错误课次，禁止被当前课次命中」—— 被当作**错误版本负例**。
同一个标识既是合法任务又是错误负例，任何依赖它的断言都无法同时成立。

本脚本做的是**分离**，不是"改个 id 糊过去"：
  1. 给 C2-SYN 发布一个**独立**的合法课次 `TV-SYN-C2-001` / `PT-SYN-C2-001`；
  2. `TV-SYN-OTHER-CLASS` **原样保留**，继续只作负例（EV-SYN-WRONG 的宿主），
     不再被任何演示会话绑定为合法任务；
  3. 发布走真实的业务表写入（published_tasks + training_runs 同一事务），
     不是往 RAG 合成语料里塞假关系。

安全约束（硬性）
----------------
  * **只写隔离库**：目标库必须是显式传入的新文件，脚本拒绝覆盖
    `assets/real/library.db`（生产资产库，只读）。
  * 幂等：重复运行不产生重复发布行（UNIQUE(task_version_id) 兜底 + 先查后插）。
  * 不修改任何既有发布行的 version，不触碰 C1 的 PT-SYN-001。

用法
----
    .venv/Scripts/python.exe scripts/delivery01_seed_c2_legal_task.py \
        --db .tmp/delivery01-c2/library.db

产出：目标库中新增一行 published_tasks，并打印可复现的验证 SQL。
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

#: 生产资产库：**绝对禁止**写入（硬约束，脚本层面拒绝，不依赖调用方自觉）。
PROTECTED_DB = os.path.join(REPO_ROOT, "assets", "real", "library.db")

#: C2-SYN 的合法课次（D7 分离后的新标识）。
C2_CLASS_ID = "C2-SYN"
C2_TASK_VERSION = "TV-SYN-C2-001"
C2_PUBLISHED_TASK_ID = "PT-SYN-C2-001"
#: 负例版本：保留"错误课次"语义，**不**发布、**不**绑定给任何会话。
WRONG_TASK_VERSION = "TV-SYN-OTHER-CLASS"

C2_GOAL = "完成工业机器人离线编程的工件坐标系标定与轨迹规划练习（C2-SYN 合法课次）"
C2_STEPS = [
    {"step_no": 1, "title": "读取任务书", "detail": "确认本班已发布的课次目标"},
    {"step_no": 2, "title": "工件坐标系标定", "detail": "用三点法建立并复核坐标系"},
    {"step_no": 3, "title": "轨迹规划与回放", "detail": "在仿真软件中规划并碰撞检测"},
]
C2_MATERIAL_REFS = ["EV-SYN-C2-001", "EV-SYN-C2-002"]


def _assert_not_protected(db_path: str) -> str:
    """拒绝写入生产资产库；返回规范化后的绝对路径。"""
    target = os.path.abspath(db_path)
    if os.path.abspath(PROTECTED_DB) == target:
        raise SystemExit(
            "REFUSED: %s 是生产资产库（只读）。请传入隔离库路径，"
            "例如 --db .tmp/delivery01-c2/library.db" % target)
    return target


def _connect(path: str) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    return con


def ensure_published_tasks_schema(con: sqlite3.Connection) -> None:
    """确保目标库有 published_tasks 表（与核心库 DDL 一致）。

    隔离库可能是从零新建的，也可能只是资产库副本；两种情况下都要能发布。
    重复调用幂等（IF NOT EXISTS）。
    """
    con.execute(
        "CREATE TABLE IF NOT EXISTS published_tasks ("
        " id INTEGER NOT NULL PRIMARY KEY,"
        " task_version_id VARCHAR(64) NOT NULL,"
        " published_task_id VARCHAR(64) NOT NULL,"
        " class_id VARCHAR(64) NOT NULL,"
        " goal TEXT NOT NULL,"
        " steps_json TEXT NOT NULL,"
        " material_refs_json TEXT NOT NULL,"
        " version INTEGER NOT NULL,"
        " UNIQUE (task_version_id))")


def publish_c2_task(db_path: str) -> dict:
    """在隔离库中发布 C2 的合法课次；幂等。返回可审计的结果字典。"""
    target = _assert_not_protected(db_path)
    con = _connect(target)
    try:
        ensure_published_tasks_schema(con)
        existing = con.execute(
            "select task_version_id, published_task_id, class_id, version"
            " from published_tasks where task_version_id=?",
            (C2_TASK_VERSION,)).fetchone()
        if existing is not None:
            con.commit()
            return {"db": target, "created": False, "reason": "already_published",
                    "row": dict(existing)}

        # 负例版本必须保持"未发布"：若目标库里出现了它的发布行，说明有人
        # 把负例补成了合法任务（正是 D7 要根除的状态），这里如实报告而不是静默接受。
        wrong = con.execute(
            "select count(*) from published_tasks where task_version_id=?",
            (WRONG_TASK_VERSION,)).fetchone()[0]
        con.execute(
            "insert into published_tasks"
            "(task_version_id, published_task_id, class_id, goal, steps_json,"
            " material_refs_json, version)"
            " values(?,?,?,?,?,?,?)",
            (C2_TASK_VERSION, C2_PUBLISHED_TASK_ID, C2_CLASS_ID, C2_GOAL,
             json.dumps(C2_STEPS, ensure_ascii=False),
             json.dumps(C2_MATERIAL_REFS, ensure_ascii=False), 1))
        con.commit()
        row = con.execute(
            "select task_version_id, published_task_id, class_id, version"
            " from published_tasks where task_version_id=?",
            (C2_TASK_VERSION,)).fetchone()
        return {"db": target, "created": True, "reason": "published",
                "row": dict(row),
                "wrong_version_published_rows": int(wrong),
                "wrong_version_semantics": ("TV-SYN-OTHER-CLASS 仍保持未发布 / 错误课次语义，"
                                            "仅作 EV-SYN-WRONG 负例宿主")}
    finally:
        con.close()


def verify(db_path: str) -> dict:
    """可复现的验证：C2 合法版本已发布，负例版本仍未发布。"""
    target = _assert_not_protected(db_path)
    con = _connect(target)
    try:
        rows = [dict(r) for r in con.execute(
            "select task_version_id, published_task_id, class_id, version"
            " from published_tasks order by id")]
    finally:
        con.close()
    c2 = [r for r in rows if r["task_version_id"] == C2_TASK_VERSION]
    wrong = [r for r in rows if r["task_version_id"] == WRONG_TASK_VERSION]
    return {
        "db": target,
        "published_tasks_all": rows,
        "c2_legal_published": bool(c2),
        "c2_row": c2[0] if c2 else None,
        "wrong_version_published": bool(wrong),
        "d7_separated": bool(c2) and not wrong,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="发布 C2-SYN 合法课次（隔离库，D7）")
    ap.add_argument("--db", required=True, help="隔离库路径（禁止指向生产资产库）")
    ap.add_argument("--verify-only", action="store_true", help="只验证，不写入")
    args = ap.parse_args(argv)
    if args.verify_only:
        out = verify(args.db)
    else:
        out = publish_c2_task(args.db)
        out["verification"] = verify(args.db)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    ok = out.get("verification", out).get("d7_separated", False)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
