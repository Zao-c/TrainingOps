# -*- coding: utf-8 -*-
"""TA-10 / WP01-C: 发布时的材料登记与受众校验。

实测发现的缺口（本轮修复前）：
  * 教师填的 material_refs 只落进 published_tasks 的 JSON 列；
  * 没有 MaterialRefRow，于是 search_lesson_materials 对该版本返回 0 条；
  * 也没有任何授权校验。

本文件同时固定两件事：材料确实被登记并可检索，以及未授权材料会让整次发布被拒。
"""
from __future__ import annotations

import os
import sys

import pytest
from sqlalchemy import select

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.contracts import (
    ContractError, CreateTaskInput, FailCode, TaskStepInput, TrustedContext,
)
from src.persistence import init_db, make_engine, make_session_factory, seed_synthetic_p01
from src.persistence.models import MaterialRefRow
from src.persistence.repository import TrainingRepository
from src.persistence.seed import SYN
from src.tasks.publish import PublishService


def teacher():
    return TrustedContext.from_session(SYN["teacher"], "teacher", SYN["tenant"],
                                       [SYN["class_1"]], "TRC-T", "REQ-T")


@pytest.fixture()
def env(tmp_path, publishing_library):
    url = "sqlite:///" + str(tmp_path / "mat.db").replace(os.sep, "/")
    eng = make_engine(url)
    init_db(eng, seed_synthetic_p01)
    sf = make_session_factory(eng)
    yield sf, PublishService(sf), TrainingRepository(sf)
    eng.dispose()


def _publish(sf, course_code="ROB-OFL", refs=None, op=""):
    pub = PublishService(sf)
    d = pub.create_task(teacher(), CreateTaskInput(
        class_id=SYN["class_1"], course_code=course_code, title="t", goal="g",
        steps=[TaskStepInput(title="s")], material_refs=refs or []))
    return pub.publish_task(teacher(), d["task_id"], operation_id=op)


def test_published_materials_are_registered_and_searchable(env):
    """发布带材料的任务后，MaterialRefRow 存在，学生检索能拿到。"""
    sf, _pub, repo = env
    out = _publish(sf, refs=["EV-SYN-001", "EV-SYN-002"])

    with sf() as s:
        rows = s.execute(select(MaterialRefRow).where(
            MaterialRefRow.task_version_id == out["task_version_id"])).scalars().all()
    assert len(rows) == 2, "发布时必须登记 MaterialRefRow，实际 %d 条" % len(rows)
    assert all(r.authorized == 1 for r in rows)

    got = repo.search_lesson_materials(teacher(), out["task_version_id"], "x", 5)
    assert len(got.evidences) == 2, (
        "学生检索必须能拿到已登记材料，实际 %d 条" % len(got.evidences))


def test_same_material_can_belong_to_two_versions(env):
    """同一份材料出现在两个版本里，不得撞 evidence_id 唯一约束。"""
    sf, _pub, _repo = env
    a = _publish(sf, refs=["EV-SYN-001"], op="OP-M1")
    b = _publish(sf, refs=["EV-SYN-001"], op="OP-M2")
    assert a["task_version_id"] != b["task_version_id"]

    with sf() as s:
        rows = s.execute(select(MaterialRefRow).where(
            MaterialRefRow.task_version_id.in_(
                [a["task_version_id"], b["task_version_id"]]))).scalars().all()
    assert len(rows) == 2


def test_publish_without_materials_is_unaffected(env):
    """不带材料的发布不受影响（既有契约）。"""
    sf, _pub, _repo = env
    out = _publish(sf, refs=[])
    assert out["task_version_id"]
    with sf() as s:
        rows = s.execute(select(MaterialRefRow).where(
            MaterialRefRow.task_version_id == out["task_version_id"])).scalars().all()
    assert rows == []


def test_unauthorized_course_rejects_the_publish(env):
    """课程未授权给本班 -> 引用该课程材料时发布必须被拒。"""
    sf, _pub, _repo = env
    with pytest.raises(ContractError) as ei:
        _publish(sf, course_code="NOT-GRANTED", refs=["EV-SYN-001"])
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ
    assert "not authorized" in str(ei.value)


def test_rejected_publish_leaves_no_material_rows(env):
    """被拒的发布不得留下材料登记（原子性）。"""
    sf, _pub, _repo = env
    with pytest.raises(ContractError):
        _publish(sf, course_code="NOT-GRANTED", refs=["EV-SYN-001"], op="OP-REJ")
    with sf() as s:
        rows = s.execute(select(MaterialRefRow)).scalars().all()
    # 种子本身有 3 条（EV-SYN-001 / EV-SYN-002 / EV-SYN-WRONG），只断言没有新增。
    assert len(rows) == 3, (
        "失败的发布不得留下材料行，实际共 %d 条（seed 基线 3）" % len(rows))


def test_unauthorized_document_is_rejected_by_publish(env):
    """不存在的 doc_id 必须被拒（TA-13 / 独立验收 P1）。

    TA-10 时这里断言的是"课程已授权即放行"，用的还是虚构 doc_id —— 那正是
    独立验收指出的缺陷：允许引用空气，并把 locator 登记成 authorized=1。
    """
    sf, _pub, _repo = env
    with pytest.raises(ContractError) as ei:
        _publish(sf, refs=["DOC:doc_does_not_exist_at_all"], op="OP-DOC")
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ


def test_empty_ref_entry_is_rejected(env):
    """空材料引用是 schema 错误，不是静默忽略。"""
    sf, _pub, _repo = env
    with pytest.raises(ContractError) as ei:
        _publish(sf, refs=[""], op="OP-EMPTY")
    assert ei.value.fail_code is FailCode.FAIL_SCHEMA
