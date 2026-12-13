# -*- coding: utf-8 -*-
"""TA-30：有效修订、批准决定与发布回执的统一定义。

逐条钉住 TA-29 独立验收的六项缺陷：

  P1-1 同一方案可有两个有效批准版本；
  P1-2 待审批方案无法绑定真实任务草稿；
  P1-3 对账继续写入已取消 / 已被取代的修订；
  P1-4 发布请求与回执未绑定同一个决定与目标；
  P1-5 多资源部分成功在回执中丢失；
  P2-1 纯任务发布已写入却永久停在 partial。
"""
from __future__ import annotations

import os
import sys

import pytest
from sqlalchemy import select

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.business import (
    BookingRow, ResourceTreeService, init_db as init_biz, make_engine as biz_engine,
    make_session_factory as biz_factory, seed_business, SYN_BUS,
)
from src.contracts import (
    ContractError, CreateLessonInput, CreatePlanInput, CreateTaskInput,
    FailCode, PlanDecisionInput, PlanRevisionInput, TrustedContext,
)
from src.contracts.enums import Role
from src.persistence.db import init_db, make_engine, make_session_factory
from src.persistence.models import PublishedTaskRow, TeacherDecisionRow
from src.persistence.seed import SYN, seed_synthetic_p01
from src.tasks.publish import PublishService
from src.teaching.lesson import LessonService
from src.teaching.plan import PlanService
from src.teaching.plan_publish import (
    PlanPublishCoordinator, RECEIPT_COMMITTED, RECEIPT_FAILED, RECEIPT_PARTIAL,
)

C1 = SYN["class_1"]


def _ctx():
    return TrustedContext.from_session("U-SYN-T1", Role.TEACHER, SYN["tenant"],
                                       [C1], "TRC-TA30", "REQ-TA30")


@pytest.fixture()
def env(tmp_path):
    core_url = "sqlite:///" + str(tmp_path / "core.db")
    biz_url = "sqlite:///" + str(tmp_path / "bus.db")
    core_eng = make_engine(core_url)
    init_db(core_eng, seed_synthetic_p01)
    core_sf = make_session_factory(core_eng)
    bus_eng = biz_engine(biz_url)
    init_biz(bus_eng, seed_business)
    bus_sf = biz_factory(bus_eng)

    teacher = _ctx()
    lessons = LessonService(core_sf)
    lesson = lessons.create_lesson(teacher, CreateLessonInput(
        class_id=C1, course_code="ROB-OFL", project_title="工业机器人",
        lesson_title="下周二班", sequence_no=2))
    with core_sf() as s:
        s.add(PublishedTaskRow(
            task_id="T-PLAN", task_version_id="TV-PLAN", published_task_id="PT-PLAN",
            class_id=C1, title="搬运训练", goal="完成搬运", steps_json="[]",
            status="published", version=1,
            created_at="2026-11-23T00:00:00+00:00"))
        s.commit()

    return {"core_sf": core_sf, "bus_sf": bus_sf, "teacher": teacher,
            "lesson": lesson, "lessons": lessons,
            "plans": PlanService(core_sf), "publish": PublishService(core_sf),
            "biz": ResourceTreeService(bus_sf),
            "coord": PlanPublishCoordinator(core_sf, ResourceTreeService(bus_sf),
                                            lessons)}


def _hold(eq=None, start="08:00", end="09:00", date="2026-12-01"):
    return {"resource_id": eq or SYN_BUS["equipment_1"], "date": date,
            "start": start, "end": end}


def _plan(env):
    return env["plans"].create_plan(env["teacher"], CreatePlanInput(
        lesson_id=env["lesson"]["lesson_id"]))


def _rev(env, plan_id, **kw):
    body = {"lesson_id": env["lesson"]["lesson_id"]}
    body.update(kw)
    return env["plans"].append_revision(env["teacher"], plan_id,
                                        PlanRevisionInput(**body))


# ---------------------------------------------------------------------------
# P1-1 同一方案只能有一个有效批准
# ---------------------------------------------------------------------------
def test_only_one_effective_approval_per_plan(env):
    """v1、v2 分别批准后，旧批准必须失效，不能两条都是 approved。"""
    pid = _plan(env)["plan_id"]
    _rev(env, pid, summary="v1")
    _rev(env, pid, summary="v2")

    env["plans"].decide(env["teacher"], pid,
                        PlanDecisionInput(revision_no=1, decision="approve"))
    env["plans"].decide(env["teacher"], pid,
                        PlanDecisionInput(revision_no=2, decision="approve"))

    rows = {r["revision_no"]: r for r in env["plans"].list_revisions(env["teacher"], pid)}
    approved = [n for n, r in rows.items() if r["status"] == "approved"]
    assert approved == [2], "only the latest approved revision may stay effective"
    assert rows[1]["status"] == "superseded"

    view = env["plans"].get_plan(env["teacher"], pid)
    assert view["approved_revision_no"] == 2


def test_stale_revision_cannot_be_published_after_newer_approval(env):
    pid = _plan(env)["plan_id"]
    _rev(env, pid, summary="v1", resource_holds=[_hold()])
    _rev(env, pid, summary="v2", resource_holds=[_hold()])
    env["plans"].decide(env["teacher"], pid,
                        PlanDecisionInput(revision_no=1, decision="approve"))
    env["plans"].decide(env["teacher"], pid,
                        PlanDecisionInput(revision_no=2, decision="approve"))

    with pytest.raises(ContractError) as exc:
        env["coord"].publish_approved_revision(env["teacher"], pid, 1,
                                               operation_id="OP-STALE-1")
    assert exc.value.fail_code is FailCode.FAIL_BUSINESS_VALIDATION
    assert exc.value.detail["reason_code"] in (
        "revision_not_approved", "revision_not_effective")
    with env["bus_sf"]() as s:
        assert s.execute(select(BookingRow)).scalars().all() == []


# ---------------------------------------------------------------------------
# P1-3 取消 / 取代后对账不得继续写入
# ---------------------------------------------------------------------------
def test_reconcile_refuses_after_plan_cancelled(env):
    """半成功回执 + 方案取消：对账必须停止补写，且已留下的占用仍可查。"""
    pid = _plan(env)["plan_id"]
    _rev(env, pid, summary="v1", resource_holds=[_hold()])
    decision = env["plans"].decide(env["teacher"], pid,
                                   PlanDecisionInput(revision_no=1, decision="approve"))
    with pytest.raises(ContractError):
        env["coord"].publish_approved_revision(
            env["teacher"], pid, 1, decision_id=decision["decision_id"],
            operation_id="OP-CANCEL-1", fault="after_booking")

    env["plans"].decide(env["teacher"], pid,
                        PlanDecisionInput(revision_no=1, decision="cancel"))

    with pytest.raises(ContractError) as exc:
        env["coord"].reconcile(env["teacher"], "OP-CANCEL-1")
    assert exc.value.detail["reason_code"] == "plan_cancelled"

    receipt = env["coord"].get_receipt(env["teacher"], "OP-CANCEL-1")
    assert receipt["status"] == RECEIPT_FAILED
    # 已经写下的占用仍然可查：它是事实，不能因为方案取消就当没发生。
    assert receipt["booking_ids"], "held bookings must remain visible for compensation"
    assert env["plans"].get_plan(env["teacher"], pid)["published"] is False


def test_reconcile_refuses_after_revision_superseded(env):
    pid = _plan(env)["plan_id"]
    _rev(env, pid, summary="v1", resource_holds=[_hold()])
    decision = env["plans"].decide(env["teacher"], pid,
                                   PlanDecisionInput(revision_no=1, decision="approve"))
    with pytest.raises(ContractError):
        env["coord"].publish_approved_revision(
            env["teacher"], pid, 1, decision_id=decision["decision_id"],
            operation_id="OP-SUPER-1", fault="after_booking")

    _rev(env, pid, summary="v2")
    with pytest.raises(ContractError) as exc:
        env["coord"].reconcile(env["teacher"], "OP-SUPER-1")
    assert exc.value.detail["reason_code"] in (
        "revision_not_approved", "revision_not_effective")


# ---------------------------------------------------------------------------
# P1-4 操作键与决定必须绑定同一目标
# ---------------------------------------------------------------------------
def test_operation_id_cannot_be_reused_for_another_plan(env):
    """两份方案的发布复用同一个 operation_id：第二份必须被拒，不能拿到别人的回执。"""
    pid1 = _plan(env)["plan_id"]
    _rev(env, pid1, summary="v1", resource_holds=[_hold()])
    d1 = env["plans"].decide(env["teacher"], pid1,
                             PlanDecisionInput(revision_no=1, decision="approve"))
    first = env["coord"].publish_approved_revision(
        env["teacher"], pid1, 1, decision_id=d1["decision_id"], operation_id="OP-SHARED")
    assert first["status"] == RECEIPT_COMMITTED

    pid2 = _plan(env)["plan_id"]
    _rev(env, pid2, summary="v2", resource_holds=[_hold(start="13:00", end="14:00")])
    d2 = env["plans"].decide(env["teacher"], pid2,
                             PlanDecisionInput(revision_no=1, decision="approve"))
    with pytest.raises(ContractError) as exc:
        env["coord"].publish_approved_revision(
            env["teacher"], pid2, 1, decision_id=d2["decision_id"],
            operation_id="OP-SHARED")
    assert exc.value.detail["reason_code"] == "operation_id_target_mismatch"

    # 第二份方案没有多出预约，回执仍指向第一份。
    with env["bus_sf"]() as s:
        assert len(s.execute(select(BookingRow)).scalars().all()) == 1
    assert env["coord"].get_receipt(env["teacher"], "OP-SHARED")["plan_id"] == pid1


def test_preview_decision_cannot_be_used_to_publish(env):
    """拿预审的 decision_id 去发布：必须拒绝，且预审记录绝不能被标成已提交。"""
    pid = _plan(env)["plan_id"]
    _rev(env, pid, summary="v1", resource_holds=[_hold()])
    env["plans"].decide(env["teacher"], pid,
                        PlanDecisionInput(revision_no=1, decision="preview"))
    approved = env["plans"].decide(env["teacher"], pid,
                                   PlanDecisionInput(revision_no=1, decision="approve"))
    preview = [d for d in env["plans"].list_decisions(env["teacher"], pid)
               if d["decision"] == "preview"][0]

    with pytest.raises(ContractError) as exc:
        env["coord"].publish_approved_revision(
            env["teacher"], pid, 1, decision_id=preview["decision_id"],
            operation_id="OP-PREVIEW-1")
    assert exc.value.detail["reason_code"] == "decision_mismatch"

    with env["core_sf"]() as s:
        row = s.execute(select(TeacherDecisionRow).where(
            TeacherDecisionRow.decision_id == preview["decision_id"])).scalars().first()
        assert int(row.committed) == 0
    # 正确的批准决定仍可发布。
    ok = env["coord"].publish_approved_revision(
        env["teacher"], pid, 1, decision_id=approved["decision_id"],
        operation_id="OP-PREVIEW-2")
    assert ok["status"] == RECEIPT_COMMITTED


# ---------------------------------------------------------------------------
# P1-5 部分成功不得丢失
# ---------------------------------------------------------------------------
def test_partial_booking_success_is_visible_in_receipt(env):
    """两笔占用中第二笔失败：第一笔已占位，回执必须能看到它。"""
    pid = _plan(env)["plan_id"]
    _rev(env, pid, summary="v1",
         resource_holds=[_hold(), _hold("EQ-DOES-NOT-EXIST", "10:00", "11:00")])
    decision = env["plans"].decide(env["teacher"], pid,
                                   PlanDecisionInput(revision_no=1, decision="approve"))

    with pytest.raises(ContractError):
        env["coord"].publish_approved_revision(
            env["teacher"], pid, 1, decision_id=decision["decision_id"],
            operation_id="OP-PARTIAL-1")

    receipt = env["coord"].get_receipt(env["teacher"], "OP-PARTIAL-1")
    with env["bus_sf"]() as s:
        held = s.execute(select(BookingRow)).scalars().all()
    # 数据库里确有一条占位预约，回执必须如实报告它。
    assert len(held) == 1
    assert receipt["booking_ids"] == [held[0].booking_id]
    assert receipt["status"] == RECEIPT_PARTIAL, \
        "a real hold exists, so this is partial rather than a clean failure"


# ---------------------------------------------------------------------------
# P2-1 纯任务方案按实际必需步骤判定
# ---------------------------------------------------------------------------
def test_task_only_plan_commits_when_registered(env):
    """没有资源占用的纯任务方案：核心域已登记版本即应 committed。"""
    from src.persistence.models import LessonTaskVersionRow
    with env["core_sf"]() as s:
        s.add(LessonTaskVersionRow(
            revision_id="LTV-T30", lesson_id=env["lesson"]["lesson_id"],
            class_id=C1, revision_no=1, task_version_id="TV-PLAN",
            published_task_id="PT-PLAN", source_task_id="T-PLAN",
            status="published", created_at="2026-11-23T00:00:00+00:00"))
        s.commit()

    pid = _plan(env)["plan_id"]
    _rev(env, pid, summary="纯任务", task_version_id="TV-PLAN")
    decision = env["plans"].decide(env["teacher"], pid,
                                   PlanDecisionInput(revision_no=1, decision="approve"))
    out = env["coord"].publish_approved_revision(
        env["teacher"], pid, 1, decision_id=decision["decision_id"],
        operation_id="OP-TASKONLY-1")
    assert out["status"] == RECEIPT_COMMITTED
    assert out["published_task_version_id"] == "TV-PLAN"
    assert out["booking_ids"] == []


# ---------------------------------------------------------------------------
# P1-2 草稿可以进方案，内容变化必须重新审批
# ---------------------------------------------------------------------------
def test_draft_task_can_be_bound_to_a_plan(env):
    """教师先审阅草稿、批准后才发布 —— 这是 WP03 的主场景。"""
    draft = env["publish"].create_task(env["teacher"], CreateTaskInput(
        class_id=C1, title="草稿任务", goal="练习搬运",
        steps=[{"title": "检查工位", "detail": "确认安全"}]), operation_id="OP-DRAFT-1")
    assert draft["status"] == "draft"

    pid = _plan(env)["plan_id"]
    rev = _rev(env, pid, summary="绑定草稿", task_version_id=draft["task_version_id"])
    assert rev["task_version_id"] == draft["task_version_id"]
    assert env["plans"].get_plan(env["teacher"], pid)["published"] is False


def test_changed_draft_requires_reapproval(env):
    """批准后草稿被改写：发布必须拒绝，不能把改动后的内容当成已批准内容。"""
    from sqlalchemy import update as sql_update
    draft = env["publish"].create_task(env["teacher"], CreateTaskInput(
        class_id=C1, title="草稿任务", goal="练习搬运",
        steps=[{"title": "检查工位", "detail": "确认安全"}]), operation_id="OP-DRAFT-2")

    pid = _plan(env)["plan_id"]
    _rev(env, pid, summary="绑定草稿", task_version_id=draft["task_version_id"])
    decision = env["plans"].decide(env["teacher"], pid,
                                   PlanDecisionInput(revision_no=1, decision="approve"))

    # 批准之后改写草稿内容。
    with env["core_sf"]() as s:
        s.execute(sql_update(PublishedTaskRow).where(
            PublishedTaskRow.task_version_id == draft["task_version_id"]).values(
            goal="被偷偷改成别的内容"))
        s.commit()

    with pytest.raises(ContractError) as exc:
        env["coord"].publish_approved_revision(
            env["teacher"], pid, 1, decision_id=decision["decision_id"],
            operation_id="OP-DRIFT-1")
    assert exc.value.detail["reason_code"] == "bound_content_changed"
    with env["bus_sf"]() as s:
        assert s.execute(select(BookingRow)).scalars().all() == []
