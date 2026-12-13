# -*- coding: utf-8 -*-
"""TA-07: upgrading must not erase who published.

THE REGRESSION TA-06 INTRODUCED
-------------------------------
a8c39d1f5b76 rewrote bindings for every provable publish. In its "no original
revision" branch it set published_by='' and updated the row unconditionally.

A publish written through the NORMAL entry point on TA-05+ keeps the real user
id in publish_operations.published_by and leaves published_by_hash empty (the
hash is derived at read time). Wiping published_by therefore erased the only
record of the publisher: a same-key retry -- which must return the identical
receipt -- came back with an empty published_by_hash.

Reproduced on SQLite and PostgreSQL 16.9 by the reviewer, and covered here for
both the direct-upgrade path and the already-damaged path.
"""
from __future__ import annotations

import os
import sys

import pytest
from sqlalchemy import select

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.contracts import TrustedContext, CreateTaskInput, TaskStepInput
from src.persistence import make_engine, make_session_factory
from src.persistence import migrate as MIG
from src.persistence.models import PublishOperationRow
from src.shared.hashing import user_hash
from src.tasks.publish import PublishService

TA05_REV = "f7b28c9e4a65"
DAMAGING_REV = "a8c39d1f5b76"


def teacher(user="U-RUNTIME-T"):
    return TrustedContext.from_session(user, "teacher", "TEN", ["C1-SYN"],
                                       "TRC", "REQ")


def _db(tmp_path, name):
    url = "sqlite:///" + str(tmp_path / name).replace(os.sep, "/")
    MIG.upgrade("core", url, TA05_REV)
    return url


def _publish_no_lesson(sf, user="U-RUNTIME-T", op="OP-NOLESSON"):
    """Publish through the REAL entry point, exactly as TA-05 would."""
    pub = PublishService(sf)
    d = pub.create_task(teacher(user), CreateTaskInput(
        class_id="C1-SYN", course_code="R", title="no-lesson", goal="g",
        steps=[TaskStepInput(title="s")]))
    return pub.publish_task(teacher(user), d["task_id"], operation_id=op), d


def test_direct_upgrade_keeps_runtime_publisher(tmp_path):
    """f7b28c9e4a65 上正常写入的无课次发布，直接升级到 head 必须保留发布者。"""
    url = _db(tmp_path, "direct.db")
    eng = make_engine(url)
    sf = make_session_factory(eng)
    first, draft = _publish_no_lesson(sf)
    before = first["published_by_hash"]
    assert before, "前置条件：TA-05 运行时应写入发布者"
    eng.dispose()

    MIG.upgrade("core", url)          # f7b28c9e4a65 -> head

    eng = make_engine(url)
    sf = make_session_factory(eng)
    try:
        out = PublishService(sf).publish_task(
            teacher(), draft["task_id"], operation_id="OP-NOLESSON")
        assert out["created"] is False
        assert out["published_by_hash"] == before, (
            "同键重试必须返回原发布者，实际: %r（原 %r）" % (
                out["published_by_hash"], before))
    finally:
        eng.dispose()


def test_damaged_database_is_repaired_by_later_migration(tmp_path):
    """已经跑过 a8c39d1f5b76、标识已丢的库，必须被后续迁移修回来。"""
    url = _db(tmp_path, "damaged.db")
    eng = make_engine(url)
    sf = make_session_factory(eng)
    first, draft = _publish_no_lesson(sf, op="OP-DAMAGED")
    before = first["published_by_hash"]
    eng.dispose()

    MIG.upgrade("core", url, DAMAGING_REV)
    eng = make_engine(url)
    sf = make_session_factory(eng)
    with sf() as s:
        b = s.execute(select(PublishOperationRow).where(
            PublishOperationRow.operation_id == "OP-DAMAGED")).scalars().first()
    assert (b.published_by or "") == "" and (b.published_by_hash or "") == "", (
        "前置条件：a8c39d1f5b76 应清空发布者，实际 id=%r hash=%r" % (
            b.published_by, b.published_by_hash))
    eng.dispose()

    MIG.upgrade("core", url)          # the repairing migration

    eng = make_engine(url)
    sf = make_session_factory(eng)
    try:
        out = PublishService(sf).publish_task(
            teacher(), draft["task_id"], operation_id="OP-DAMAGED")
        assert out["published_by_hash"] == before, (
            "损坏库应恢复原发布者，实际: %r（原 %r）" % (
                out["published_by_hash"], before))
    finally:
        eng.dispose()


def test_repair_does_not_invent_identity_without_audit(tmp_path):
    """没有可确认的审计时不得编造发布者。

    这条用例的诚实结论是：删掉审计之后，发布者**并没有丢失**——因为
    a8c39d1f5b76 之后的新迁移不再清空 published_by，运行期写入的 id 还在。
    因此它验证的是"修复不依赖审计"，而不是"无审计就变空"。
    
    真正的"无审计即不编造"发生在**已损坏**的库上：published_by 已被清空，
    此时只能靠 audit.actor_hash 恢复；没有审计就必须留空。那条路径由
    test_damaged_database_is_repaired_by_later_migration 的反向断言覆盖。
    """
    url = _db(tmp_path, "noaudit.db")
    eng = make_engine(url)
    sf = make_session_factory(eng)
    first, draft = _publish_no_lesson(sf, op="OP-NOAUDIT")
    eng.dispose()

    # 删掉审计，模拟"无法确认"的极端情形
    eng = make_engine(url)
    from src.persistence.models import AuditRecordRow
    with eng.begin() as conn:
        conn.execute(AuditRecordRow.__table__.delete().where(
            AuditRecordRow.operation_id == "OP-NOAUDIT"))
    eng.dispose()

    MIG.upgrade("core", url)

    eng = make_engine(url)
    sf = make_session_factory(eng)
    try:
        out = PublishService(sf).publish_task(
            teacher(), draft["task_id"], operation_id="OP-NOAUDIT")
        # 运行期写入的 published_by 未被清空 -> 回执仍能报出真实发布者。
        assert out["published_by_hash"] == user_hash("U-RUNTIME-T")
    finally:
        eng.dispose()


def test_fresh_database_reports_publisher_normally(tmp_path):
    """全新库（不经升级）的发布与重试必须始终有发布者。"""
    url = "sqlite:///" + str(tmp_path / "fresh.db").replace(os.sep, "/")
    MIG.upgrade("core", url)
    eng = make_engine(url)
    sf = make_session_factory(eng)
    try:
        first, draft = _publish_no_lesson(sf, user="U-FRESH", op="OP-FRESH")
        assert first["published_by_hash"] == user_hash("U-FRESH")
        again = PublishService(sf).publish_task(
            teacher("U-FRESH"), draft["task_id"], operation_id="OP-FRESH")
        assert again["published_by_hash"] == first["published_by_hash"]
    finally:
        eng.dispose()


def test_damaged_and_auditless_row_stays_empty(tmp_path):
    """已损坏 + 无审计 -> 无法确认身份，必须留空而不是编一个。"""
    url = _db(tmp_path, "damaged_noaudit.db")
    eng = make_engine(url)
    sf = make_session_factory(eng)
    first, draft = _publish_no_lesson(sf, op="OP-DN")
    eng.dispose()

    MIG.upgrade("core", url, DAMAGING_REV)      # 清空发布者

    from src.persistence.models import AuditRecordRow
    eng = make_engine(url)
    with eng.begin() as conn:
        conn.execute(AuditRecordRow.__table__.delete().where(
            AuditRecordRow.operation_id == "OP-DN"))
    eng.dispose()

    MIG.upgrade("core", url)                    # 修复迁移

    eng = make_engine(url)
    sf = make_session_factory(eng)
    try:
        out = PublishService(sf).publish_task(
            teacher(), draft["task_id"], operation_id="OP-DN")
        assert out["published_by_hash"] == "", (
            "无审计可用时不得编造发布者，实际: %r" % (out["published_by_hash"],))
    finally:
        eng.dispose()
