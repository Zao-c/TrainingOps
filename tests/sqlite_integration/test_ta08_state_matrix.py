# -*- coding: utf-8 -*-
"""TA-08: 用真实形状夹具回归发布路径的升级语义。

这些用例的夹具来自 `_legacy_shape_fixture.build_legacy()`，它写出的三张表记录
与 TA-01/TA-02 真实旧代码**逐字段一致**（尤其：补登记修订的 operation_id 为
NULL，审计操作是 OP-LESSON-* 前缀）。TA-05 曾用手工夹具填 OP-ADOPT，绕过了
真实缺陷分支，这里不再重复那个错误。
"""
from __future__ import annotations

import os
import sys

import pytest
from sqlalchemy import select

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tests.sqlite_integration._legacy_shape_fixture import (
    HASH, assert_matches_real_shape, build_legacy,
)
from src.contracts import TrustedContext
from src.persistence import make_engine, make_session_factory
from src.persistence import migrate as MIG
from src.persistence.models import PublishOperationRow
from src.tasks.publish import PublishService

BASE_REV = "c4e9f6a81b32"      # 建立绑定表、尚未回填
TA05_REV = "f7b28c9e4a65"


def teacher(user="U-NEW-T"):
    return TrustedContext.from_session(user, "teacher", "TEN", ["C1-SYN"],
                                       "TRC", "REQ")


def _legacy_db(tmp_path, name, style):
    """建库 -> 用真实形状写入 -> 停在「未回填」状态，模拟待升级的旧库。"""
    url = "sqlite:///" + str(tmp_path / name).replace(os.sep, "/")
    MIG.upgrade("core", url, "head")
    eng = make_engine(url)
    sf = make_session_factory(eng)
    data = build_legacy(sf, style=style)
    assert_matches_real_shape(sf)          # 夹具必须先自证符合真实形状
    eng.dispose()
    MIG.downgrade("core", url, BASE_REV)   # 清掉绑定，模拟升级前
    MIG.upgrade("core", url, BASE_REV)
    return url, data


@pytest.mark.parametrize("style", ["ta01", "ta02"])
def test_lesson_publish_rebinds_to_its_lesson(tmp_path, style):
    """带课次的历史发布，升级后必须绑定到它自己的课次。"""
    url, data = _legacy_db(tmp_path, "lesson_%s.db" % style, style)
    MIG.upgrade("core", url)

    eng = make_engine(url)
    try:
        sf = make_session_factory(eng)
        with sf() as s:
            b = s.execute(select(PublishOperationRow).where(
                PublishOperationRow.operation_id == data["lesson"]["op"])
            ).scalars().first()
        assert b is not None, "带课次的历史发布必须被回填"
        assert b.target_lesson_id == data["lesson"]["lesson_id"], (
            "必须绑定到自己的课次，实际: %r" % (b.target_lesson_id,))
    finally:
        eng.dispose()


@pytest.mark.parametrize("style", ["ta01", "ta02"])
def test_adoption_never_becomes_the_original_target(tmp_path, style):
    """补登记（形状 C）不得被当成原无课次发布的目标。"""
    url, data = _legacy_db(tmp_path, "adopt_%s.db" % style, style)
    MIG.upgrade("core", url)

    eng = make_engine(url)
    try:
        sf = make_session_factory(eng)
        with sf() as s:
            b = s.execute(select(PublishOperationRow).where(
                PublishOperationRow.operation_id == data["standalone"]["op"])
            ).scalars().first()
        assert b is not None
        assert (b.target_lesson_id or "") == "", (
            "原无课次发布不得被改绑到补登记课次，实际: %r" % (b.target_lesson_id,))
        out = PublishService(sf).publish_task(
            teacher(), data["standalone"]["task_id"],
            operation_id=data["standalone"]["op"])
        assert out["lesson_id"] == ""
        assert out["task_version_id"] == data["standalone"]["tv"]
    finally:
        eng.dispose()


@pytest.mark.parametrize("style", ["ta01", "ta02"])
def test_historical_receipt_keeps_the_original_hash(tmp_path, style):
    """历史回执的发布者必须是当初那个哈希，不是现算的假值。"""
    url, data = _legacy_db(tmp_path, "hash_%s.db" % style, style)
    MIG.upgrade("core", url)

    eng = make_engine(url)
    try:
        sf = make_session_factory(eng)
        out = PublishService(sf).publish_task(
            teacher(), data["standalone"]["task_id"],
            operation_id=data["standalone"]["op"])
        assert out["published_by_hash"] == HASH, (
            "实际: %r" % (out["published_by_hash"],))
    finally:
        eng.dispose()


def test_fixture_fails_loudly_if_the_shape_drifts(tmp_path):
    """夹具自检：若有人给补登记修订填了 operation_id，必须立刻报错。"""
    url = "sqlite:///" + str(tmp_path / "drift.db").replace(os.sep, "/")
    MIG.upgrade("core", url, "head")
    eng = make_engine(url)
    sf = make_session_factory(eng)
    build_legacy(sf, style="ta02")

    from src.persistence.models import LessonTaskVersionRow
    with sf() as s:
        r = s.execute(select(LessonTaskVersionRow).where(
            LessonTaskVersionRow.revision_id == "LTV-LEG-C")).scalars().first()
        r.operation_id = "OP-ADOPT"      # 模拟 TA-05 犯过的错
        s.commit()
    with pytest.raises(AssertionError, match="operation_id 为 NULL"):
        assert_matches_real_shape(sf)
    eng.dispose()
