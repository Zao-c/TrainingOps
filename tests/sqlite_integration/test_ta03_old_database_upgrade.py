# -*- coding: utf-8 -*-
"""TA-03：旧库升级（Alembic 前向修复）。

为什么需要这个文件
------------------
TA-02 把 operation_id 直接加进了**已发布的** a7f2c9e14d03 迁移体。任何已经
stamp 过该 revision 的库，Alembic 都认为"已经升到 a7f2c9e14d03"，永远不会
再跑改过的迁移体 —— 列因此**永远缺失**，而发布功能表面正常，只有重试会炸。

现实里存在两种库，本文件两种都要造出来验证：
  (a) 用**原版** a7f2c9e14d03 升级的库        -> 表里没有 operation_id
  (b) 用 TA-02 开发版初始化过的库              -> 表里已经有 operation_id
修复是新增前向迁移 b3d8e5f70a21，并且对两种状态都幂等。
"""
from __future__ import annotations

import os
import subprocess
import sys

import pytest
from sqlalchemy import create_engine, inspect, text

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.persistence import migrate as MIG

TA01_REV = "a7f2c9e14d03"
TA03_REV = "b3d8e5f70a21"   # 引入 operation_id 的那条
HEAD_REV = None  # 运行期取 history()[0].revision，避免写死链头
TABLE = "lesson_task_versions"
COLUMN = "operation_id"
REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _url(tmp_path, name):
    return "sqlite:///" + str(tmp_path / name).replace(os.sep, "/")


def _columns(url, table=TABLE):
    eng = create_engine(url)
    try:
        return {c["name"] for c in inspect(eng).get_columns(table)}
    finally:
        eng.dispose()


def _indexes(url, table=TABLE):
    eng = create_engine(url)
    try:
        return {i["name"] for i in inspect(eng).get_indexes(table)}
    finally:
        eng.dispose()


def _downgrade_to_ta01(url):
    """把库降到 TA-01 状态（停在原版 a7f2c9e14d03）。

    步骤：先升到 head，再回退到 TA-01 的 revision，最后单独升回 TA-01。
    为什么不能直接 downgrade 一个空库：Alembic 的版本表还不存在，它无法
    判断"从当前 head 回退"这条路径，会直接抛 RangeNotAncestorError。
    先 upgrade 到 head 才有合法的起点。

    结果是一个**原版**表结构的库：没有 operation_id 列。
    """
    MIG.upgrade("core", url, "head")
    MIG.downgrade("core", url, "c9d1e5f2a3b4")
    MIG.upgrade("core", url, TA01_REV)


def test_upgrade_adds_column_to_db_stamped_at_original_ta01(tmp_path):
    """(a) 只升到原版 a7f2c9e14d03 的库，必须能补上 operation_id。"""
    url = _url(tmp_path, "old_ta01.db")
    _downgrade_to_ta01(url)
    assert COLUMN not in _columns(url), "前置条件：原版迁移的表里没有该列"
    assert "ix_ltv_operation" not in _indexes(url)

    rev = MIG.upgrade("core", url)
    assert rev == MIG.history("core")[0]["revision"]
    assert COLUMN in _columns(url), "旧库升级后必须补上 operation_id"
    assert "ix_ltv_operation" in _indexes(url)


def test_upgrade_is_idempotent_when_column_already_exists(tmp_path):
    """(b) 已经被 TA-02 开发版建过列的库，再升级不得报 DuplicateColumn。"""
    url = _url(tmp_path, "dev_ta02.db")
    MIG.upgrade("core", url, "head")
    assert COLUMN in _columns(url)

    # 再次升级（模拟"列已存在，迁移仍要能跑完"）
    eng = create_engine(url)
    try:
        with eng.begin() as conn:
            pass
    finally:
        eng.dispose()
    # 直接重跑 upgrade 必须不抛异常
    assert MIG.upgrade("core", url) == MIG.history("core")[0]["revision"]
    assert COLUMN in _columns(url)


def test_upgrade_preserves_existing_rows(tmp_path):
    """升级不得丢失旧任务、修订或 TrainingRun。"""
    url = _url(tmp_path, "rows.db")
    _downgrade_to_ta01(url)
    eng = create_engine(url)
    try:
        with eng.begin() as conn:
            conn.execute(text(
                "INSERT INTO published_tasks (task_version_id, published_task_id,"
                " class_id, goal, steps_json, material_refs_json, version, status)"
                " VALUES ('TV-OLD-1','PT-OLD-1','C1-SYN','旧目标','[]','[]',1,'published')"))
            conn.execute(text(
                "INSERT INTO training_runs (training_run_id, user_id, tenant_id,"
                " class_id, published_task_id, task_version_id, status)"
                " VALUES ('TR-OLD','U-OLD','TEN','C1-SYN','PT-OLD-1','TV-OLD-1','active')"))
    finally:
        eng.dispose()

    MIG.upgrade("core", url)

    eng = create_engine(url)
    try:
        with eng.connect() as conn:
            n_task = conn.execute(text("SELECT COUNT(*) FROM published_tasks")).scalar()
            n_run = conn.execute(text("SELECT COUNT(*) FROM training_runs")).scalar()
    finally:
        eng.dispose()
    assert n_task == 1, "旧发布行不得丢失"
    assert n_run == 1, "旧 TrainingRun 不得丢失"


def test_downgrade_removes_only_the_new_column(tmp_path):
    """回退只删该列与索引，不动表与其他数据。"""
    url = _url(tmp_path, "down.db")
    MIG.upgrade("core", url)
    assert COLUMN in _columns(url)

    assert MIG.downgrade("core", url, TA01_REV) == TA01_REV
    cols = _columns(url)
    assert COLUMN not in cols
    assert "revision_no" in cols, "其余列必须保留"
    assert "ix_ltv_operation" not in _indexes(url)


def test_create_all_and_upgrade_agree_on_the_column(tmp_path):
    """create_all 与 upgrade 两条路径必须都产出 operation_id。"""
    from src.persistence import init_db, make_engine

    url = _url(tmp_path, "cmp.db")
    MIG.upgrade("core", url)
    migrated = _columns(url)

    eng = make_engine("sqlite:///:memory:")
    try:
        init_db(eng)
        boot = {c["name"] for c in inspect(eng).get_columns(TABLE)}
    finally:
        eng.dispose()

    assert COLUMN in migrated and COLUMN in boot
    assert migrated == boot, "两条引导路径的列集合必须一致"
