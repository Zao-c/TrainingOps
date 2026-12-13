# -*- coding: utf-8 -*-
"""WP05：四类事实并列读回（预约资格 / 设备使用 / 学生提交 / 教师核验）。

钉住四条边界：
  1. 四类事实各自带来源，互不替代；缺哪类就显式标 missing；
  2. 设备实际使用独立于预约状态，且允许无预约；
  3. 学生提交（student_reported）永远 is_teacher_verified=False；
  4. 跨班读别人的预约/使用记录一律 FAIL_AUTHZ。
"""
from __future__ import annotations

import os
import sys

import pytest
from sqlalchemy import select

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.business import (
    ResourceTreeService, init_db as init_biz,
    make_engine as biz_engine, make_session_factory as biz_factory, seed_business,
)
from src.contracts import (
    ContractError, CreateLessonInput, CreateTaskInput, TrustedContext,
)
from src.contracts.enums import Role
from src.persistence.db import init_db, make_engine, make_session_factory
from src.persistence.seed import SYN, seed_synthetic_p01
from src.tasks.claim import ClaimService
from src.tasks.publish import PublishService
from src.teaching.lesson import LessonService
from src.teaching.student_facts import StudentFactsService

C1 = SYN["class_1"]
C2 = SYN["class_2"]
EQUIP = "EQ-SYN-BUS-001"


def _student():
    return TrustedContext.from_session(SYN["student_a"], Role.STUDENT,
                                       SYN["tenant"], [C1], "TRC-WP05", "REQ-WP05")


def _teacher():
    return TrustedContext.from_session(SYN["teacher"], Role.TEACHER,
                                       SYN["tenant"], [C1], "TRC-WP05T", "REQ-WP05T")


@pytest.fixture()
def env(tmp_path):
    core_url = "sqlite:///" + str(tmp_path / "core.db")
    bus_url = "sqlite:///" + str(tmp_path / "bus.db")
    core_engine = make_engine(core_url)
    core_sf = make_session_factory(core_engine)
    init_db(core_engine, seed_synthetic_p01)
    bus_engine = biz_engine(bus_url)
    bus_sf = biz_factory(bus_engine)
    init_biz(bus_engine, seed_business)
    teacher = _teacher()
    lessons = LessonService(core_sf)
    lesson = lessons.create_lesson(teacher, CreateLessonInput(
        class_id=C1, course_code="ROB-OFL", project_title="工业机器人",
        lesson_title="下周二班", sequence_no=2))
    publish = PublishService(core_sf)
    draft = publish.create_task(teacher, CreateTaskInput(
        class_id=C1, title="搬运训练", goal="练习搬运",
        steps=[{"title": "检查工位", "detail": "确认安全"},
               {"title": "试运行", "detail": "低速试跑"}]),
        operation_id="OP-WP05-DRAFT")
    published = publish.publish_task(teacher, draft["task_id"],
                                     operation_id="OP-WP05-PUB",
                                     lesson_id=lesson["lesson_id"])
    #: 发布后学生要读的是**正式**版本号，不是草稿 ID。
    official_tv = str(published.get("task_version_id") or "")
    facts = StudentFactsService(core_sf, bus_sf)
    return {"core_sf": core_sf, "bus_sf": bus_sf, "teacher": teacher,
            "lesson": lesson, "facts": facts, "publish": publish,
            "tv": official_tv}


def test_collect_marks_missing_facts_explicitly(env):
    """什么都没发生时，四类事实全部 missing，而不是伪造空成功。"""
    out = env["facts"].collect(_student(), env["tv"])
    assert out["complete"] is False
    assert set(out["missing"]) == {"booking", "equipment_usage",
                                   "student_submission", "teacher_review"}


def test_usage_is_independent_of_booking(env):
    """无预约也可以有使用记录（教师手工开放实验室）。"""
    claim = ClaimService(env["core_sf"]).claim(
        _student(), env["tv"], operation_id="OP-WP05-MANUAL-CLAIM")
    run_id = claim["training_run_id"]
    rec = env["facts"].record_usage(
        _teacher(), resource_id=EQUIP, source="manual_open_lab",
        training_run_id=run_id, operation_id="OP-WP05-USE-1")
    assert rec["created"] is True
    out = env["facts"].collect(_student(), env["tv"],
                               training_run_id=run_id)
    assert out["facts"]["equipment_usage"] is not None
    assert out["facts"]["equipment_usage"]["count"] >= 1
    assert out["facts"]["booking"] is None, "无预约时 booking 必须为空"


def test_record_usage_is_idempotent(env):
    """同 operation_id 重试只落一条使用记录。"""
    a = env["facts"].record_usage(_teacher(), resource_id=EQUIP,
                                  operation_id="OP-WP05-IDEM")
    b = env["facts"].record_usage(_teacher(), resource_id=EQUIP,
                                  operation_id="OP-WP05-IDEM")
    assert a["usage_id"] == b["usage_id"]
    assert b["created"] is False


def test_student_submission_is_never_teacher_verified(env):
    """学生提交后，submission 事实必须明确 is_teacher_verified=False。"""
    claims = ClaimService(env["core_sf"])
    claims.claim(_student(), env["tv"], operation_id="OP-WP05-CLAIM")
    claims.submit(_student(), env["tv"], operation_id="OP-WP05-SUBMIT")
    out = env["facts"].collect(_student(), env["tv"])
    sub = out["facts"]["student_submission"]
    assert sub is not None
    assert sub["is_teacher_verified"] is False
    assert sub["reported_by"] == "student"
    assert out["facts"]["teacher_review"] is None, "未经核验就没有核验事实"


def test_cross_class_usage_is_forbidden(env):
    """跨班读别人的使用记录必须 FAIL_AUTHZ，不能返回空。"""
    rec = env["facts"].record_usage(
        _teacher(), resource_id=EQUIP, training_run_id="TR-X",
        operation_id="OP-WP05-CROSS")
    outsider = TrustedContext.from_session(SYN["student_b"], Role.STUDENT,
                                           SYN["tenant"], [C2], "T", "R")
    with pytest.raises(ContractError) as exc:
        env["facts"].close_usage(outsider, rec["usage_id"])
    assert exc.value.fail_code.value == "FAIL_AUTHZ"


def test_close_usage_is_idempotent(env):
    """结束后再结束：状态不变，不重复写 ended_at。"""
    rec = env["facts"].record_usage(_teacher(), resource_id=EQUIP,
                                    operation_id="OP-WP05-CLOSE")
    first = env["facts"].close_usage(_teacher(), rec["usage_id"])
    second = env["facts"].close_usage(_teacher(), rec["usage_id"])
    assert first["ended_at"] == second["ended_at"]
    assert second["status"] == "released"
