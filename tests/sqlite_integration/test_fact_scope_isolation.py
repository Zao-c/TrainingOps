# -*- coding: utf-8 -*-
"""最后一个窄任务：训练事实的读取与使用结束的权限收紧。

验收指出的三个缺陷（都在「先查后验」上）：
  1. 使用查询未继承可信作用域，无归属键时仍全表查询；
  2. 学生无匹配领取时，核验查询回落到「按班级+版本取一条」→ 读到同班别人；
  3. 独立的使用结束接口只校验班级，同班同学可结束别人的使用。

本文件用**真正同班的两名学生**建立真实使用与核验事实，逐条验证隔离。
不用另一班的学生充数——那只能证明跨班，证明不了同班隔离。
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
from src.business.booking import BookingService
from src.contracts import (
    ContractError, CreateLessonInput, CreateTaskInput, TrustedContext,
)
from src.contracts.enums import Role
from src.persistence.db import init_db, make_engine, make_session_factory
from src.persistence.seed import SYN, seed_synthetic_p01
from src.tasks.claim import ClaimService
from src.tasks.publish import PublishService
from src.tasks.review import ReviewService
from src.teaching.lesson import LessonService
from src.teaching.student_facts import StudentFactsService

C1 = SYN["class_1"]
C2 = SYN["class_2"]
EQUIP = "EQ-SYN-BUS-001"

#: 同班两名不同学生（都在 C1-SYN）。
STU_A = "U-SYN-A"
STU_B = "U-SYN-B"


def _student_a():
    return TrustedContext.from_session(STU_A, Role.STUDENT, SYN["tenant"],
                                       [C1], "TRC-N1", "REQ-N1")


def _student_b():
    return TrustedContext.from_session(STU_B, Role.STUDENT, SYN["tenant"],
                                       [C1], "TRC-N2", "REQ-N2")


def _teacher():
    return TrustedContext.from_session(SYN["teacher"], Role.TEACHER,
                                       SYN["tenant"], [C1], "TRC-N3", "REQ-N3")


@pytest.fixture()
def env(tmp_path):
    core_url = "sqlite:///" + str(tmp_path / "core.db")
    bus_url = "sqlite:///" + str(tmp_path / "bus.db")
    ce = make_engine(core_url)
    core_sf = make_session_factory(ce)
    init_db(ce, seed_synthetic_p01)
    be = biz_engine(bus_url)
    bus_sf = biz_factory(be)
    init_biz(be, seed_business)
    t = _teacher()
    lessons = LessonService(core_sf)
    lesson = lessons.create_lesson(t, CreateLessonInput(
        class_id=C1, course_code="ROB-OFL", project_title="工业机器人",
        lesson_title="下周二班", sequence_no=2))
    publish = PublishService(core_sf)
    draft = publish.create_task(t, CreateTaskInput(
        class_id=C1, title="搬运训练", goal="练习搬运",
        steps=[{"title": "检查工位", "detail": "安全"},
               {"title": "试运行", "detail": "低速"}]),
        operation_id="OP-N-DRAFT")
    published = publish.publish_task(t, draft["task_id"],
                                     operation_id="OP-N-PUB",
                                     lesson_id=lesson["lesson_id"])
    tv = published["task_version_id"]
    return {"core_sf": core_sf, "bus_sf": bus_sf, "teacher": t,
            "tv": tv, "lessons": lessons, "publish": publish,
            "claims": ClaimService(core_sf),
            "review": ReviewService(core_sf),
            "bookings": BookingService(bus_sf),
            "tree": ResourceTreeService(bus_sf),
            "facts": StudentFactsService(core_sf, bus_sf)}


def _own_booking(env, ctx, op, date="2026-12-20", start="08:00", end="10:00"):
    """以**该学生本人**身份建一笔预约并由教师批准（归属才是对的）。

    为什么必须用学生身份建：`bookings.student_user_id` 是归属的事实来源。
    用教师建，预约就属于教师，后续「本人才能读自己的使用」必然不成立——
    那不是权限收紧的 bug，是夹具把自己写进了错误的前提。
    """
    t = env["teacher"]
    out = env["tree"].create_resource_booking(
        ctx, {"operation_id": op, "resource_id": EQUIP,
              "date": date, "start": start, "end": end,
              "purpose": "窄任务测试"})
    bid = out.record_id
    env["bookings"].approve_booking(t, bid, "approved")
    return bid


def _student_full_flow(env, ctx, tag, start="08:00", end="10:00"):
    """学生领取 -> 提交。返回 (run_id, booking_id)。"""
    tv = env["tv"]
    claim = env["claims"].claim(ctx, tv, operation_id="OP-N-CLAIM-" + tag)
    run_id = claim["training_run_id"]
    bid = _own_booking(env, ctx, "OP-N-BK-" + tag, start=start, end=end)
    env["claims"].record_progress(ctx, tv, step_no=1, event="step_done",
                                  note="ok", operation_id="OP-N-P1-" + tag)
    env["claims"].submit(ctx, tv, operation_id="OP-N-SUBMIT-" + tag)
    return run_id, bid


def test_same_class_students_see_only_their_own(env):
    """A 和 B 都在 C1，各自领取并提交；A 读不到 B 的记录。"""
    a = _student_a()
    b = _student_b()
    run_a, bk_a = _student_full_flow(env, a, "A", "08:00", "10:00")
    run_b, bk_b = _student_full_flow(env, b, "B", "10:00", "12:00")
    assert run_a != run_b, "两名学生应是不同的训练运行"

    fa = env["facts"].collect(a, env["tv"], training_run_id=run_a)
    sub_a = fa["facts"]["student_submission"]
    assert sub_a is not None
    assert sub_a["training_run_id"] == run_a

    with pytest.raises(ContractError) as exc:
        env["facts"].collect(a, env["tv"], training_run_id=run_b)
    assert exc.value.fail_code.value == "FAIL_AUTHZ"

    with pytest.raises(ContractError) as exc2:
        env["facts"].collect(a, env["tv"], booking_id=bk_b)
    assert exc2.value.fail_code.value == "FAIL_AUTHZ"


def test_review_is_scoped_to_own_claim(env):
    """A 被核验后，B 读四类事实不得看到 A 的核验结论。"""
    a = _student_a()
    b = _student_b()
    run_a, bk_a = _student_full_flow(env, a, "A", "08:00", "10:00")
    run_b, bk_b = _student_full_flow(env, b, "B", "10:00", "12:00")

    from src.persistence.models import TaskClaimRow
    with env["core_sf"]() as s:
        row = s.execute(select(TaskClaimRow).where(
            TaskClaimRow.user_id == STU_A,
            TaskClaimRow.task_version_id == env["tv"])).scalars().first()
    claim_a = row.claim_id
    env["review"].submit_batch(
        env["teacher"], [{"claim_id": claim_a, "verdict": "verified",
                          "comment": "A verified"}], operation_id="OP-N-REV-A")

    fa = env["facts"].collect(a, env["tv"], training_run_id=run_a)
    rev_a = fa["facts"]["teacher_review"]
    assert rev_a is not None
    assert rev_a["is_teacher_verified"] is True

    fb = env["facts"].collect(b, env["tv"], training_run_id=run_b)
    rev_b = fb["facts"]["teacher_review"]
    if rev_b is not None:
        assert rev_b["claim_id"] != claim_a, "B 不得读到 A 的核验"


def test_only_owner_or_teacher_can_close_usage(env):
    """同班学生 B 不能结束 A 的使用记录。"""
    a = _student_a()
    b = _student_b()
    run_a, bk_a = _student_full_flow(env, a, "A")
    t = env["teacher"]
    env["bookings"].start_training(t, {
        "booking_id": bk_a, "operation_id": "OP-N-START-A",
        "training_run_id": run_a})
    usage = env["facts"].list_usage(env["bus_sf"], training_run_id=run_a)
    assert usage, "正式上机必须产生使用记录"
    uid = usage[0]["usage_id"]

    with pytest.raises(ContractError) as exc:
        env["facts"].close_usage(b, uid)
    assert exc.value.fail_code.value == "FAIL_AUTHZ"

    ok = env["facts"].close_usage(t, uid)
    assert ok["status"] == "released"
    assert ok["ended_at"]


def test_teacher_must_name_subject(env):
    """教师不指定学生也不给预约时，不得猜一个学生读回。"""
    with pytest.raises(ContractError) as exc:
        env["facts"].collect(env["teacher"], env["tv"])
    assert exc.value.fail_code.value in ("FAIL_SCHEMA", "FAIL_AUTHZ")


def test_unclaimed_student_has_no_training_facts(env):
    run_id, booking_id = _student_full_flow(env, _student_a(), "A")
    env["bookings"].start_training(env["teacher"], {
        "booking_id": booking_id, "operation_id": "OP-N-SCOPED-START",
        "training_run_id": run_id})
    unclaimed = env["facts"].collect(_student_b(), env["tv"])
    assert all(value is None for value in unclaimed["facts"].values())
    with pytest.raises(ContractError) as exc:
        env["facts"].collect(_student_b(), env["tv"], training_run_id=run_id)
    assert exc.value.fail_code.value == "FAIL_AUTHZ"


def test_teacher_fact_read_is_bound_to_authorized_claim(env):
    run_a, _ = _student_full_flow(env, _student_a(), "A")
    run_b, _ = _student_full_flow(env, _student_b(), "B", "10:00", "12:00")
    teacher = env["teacher"]
    facts = env["facts"].collect(teacher, env["tv"], student_user_id=STU_A)
    assert facts["facts"]["student_submission"]["training_run_id"] == run_a
    with pytest.raises(ContractError) as exc:
        env["facts"].collect(teacher, env["tv"], student_user_id=STU_A,
                             training_run_id=run_b)
    assert exc.value.fail_code.value == "FAIL_AUTHZ"
    other_class = TrustedContext.from_session(
        teacher.user_id, Role.TEACHER, SYN["tenant"], [C2], "T", "R")
    facts = env["facts"].collect(other_class, env["tv"], student_user_id=STU_A)
    assert all(value is None for value in facts["facts"].values())


def test_usage_read_requires_booking_and_training_to_agree(env):
    run_a, booking_a = _student_full_flow(env, _student_a(), "A")
    _, booking_b = _student_full_flow(env, _student_b(), "B", "10:00", "12:00")
    env["bookings"].start_training(env["teacher"], {
        "booking_id": booking_a, "operation_id": "OP-N-LINKED-START",
        "training_run_id": run_a})
    facts = env["facts"].collect(_student_a(), env["tv"])
    assert facts["facts"]["booking"]["booking_id"] == booking_a
    assert facts["facts"]["equipment_usage"]["count"] == 1
    with pytest.raises(ContractError) as exc:
        env["facts"].collect(env["teacher"], env["tv"], student_user_id=STU_A,
                             training_run_id=run_a, booking_id=booking_b)
    assert exc.value.fail_code.value == "FAIL_AUTHZ"


def test_cross_class_student_is_rejected(env):
    """异班学生读不到本班事实。"""
    a = _student_a()
    run_a, bk_a = _student_full_flow(env, a, "A")
    outsider = TrustedContext.from_session(STU_B, Role.STUDENT, SYN["tenant"],
                                          [C2], "T", "R")
    with pytest.raises(ContractError) as exc:
        env["facts"].collect(outsider, env["tv"], booking_id=bk_a)
    assert exc.value.fail_code.value == "FAIL_AUTHZ"


def test_normal_readback_still_works(env):
    """正常路径不受收紧影响：自己的四类事实仍能读回。"""
    a = _student_a()
    run_a, bk_a = _student_full_flow(env, a, "A")
    t = env["teacher"]
    env["bookings"].start_training(t, {
        "booking_id": bk_a, "operation_id": "OP-N-START-OK",
        "training_run_id": run_a})
    facts = env["facts"].collect(a, env["tv"], training_run_id=run_a,
                                 booking_id=bk_a)
    assert facts["facts"]["booking"] is not None
    assert facts["facts"]["equipment_usage"] is not None
    assert facts["facts"]["student_submission"] is not None

    # 正式释放后使用记录闭合。
    env["bookings"].finish_training(t, {
        "booking_id": bk_a, "operation_id": "OP-N-FIN"})
    env["bookings"].release_equipment(t, {
        "booking_id": bk_a, "operation_id": "OP-N-REL"})
    usage = env["facts"].list_usage(env["bus_sf"], booking_id=bk_a)
    assert usage and usage[0]["status"] == "released"
    assert usage[0]["ended_at"]
