# -*- coding: utf-8 -*-
"""TA-33：预约精确归属、取消与公开提交的先后、两库各自提交后中断的恢复。

钉住 TA-32 独立验收的四处 P1：

  P1-1 取消获准后核心公开写入仍可发生；
  P1-2 核心已发布、回执落库前中断，重建服务后无法确认正式版本；
  P1-3 预约已占位、回执写入前中断，补偿误报完成；
  P1-4 预约读回混入另一方案（共同前缀键）。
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
    PlanDecisionInput, PlanRevisionInput, TrustedContext,
)
from src.contracts.enums import Role
from src.persistence.db import init_db, make_engine, make_session_factory
from src.persistence.models import (
    LessonTaskVersionRow, PlanPublishReceiptRow, PublishedTaskRow,
)
from src.persistence.seed import SYN, seed_synthetic_p01
from src.tasks.publish import PublishService
from src.teaching.lesson import LessonService
from src.teaching.plan import PlanService
from src.teaching.plan_publish import (
    PlanPublishCoordinator, RECEIPT_COMMITTED, RECEIPT_COMPENSATED, RECEIPT_PARTIAL,
)

C1 = SYN["class_1"]


def _ctx():
    return TrustedContext.from_session("U-SYN-T1", Role.TEACHER, SYN["tenant"],
                                       [C1], "TRC-TA33", "REQ-TA33")


@pytest.fixture()
def env(tmp_path):
    core_url = "sqlite:///" + str(tmp_path / "core.db")
    bus_url = "sqlite:///" + str(tmp_path / "bus.db")
    core_sf = make_session_factory(make_engine(core_url))
    init_db(make_engine(core_url), seed_synthetic_p01)
    bus_sf = biz_factory(biz_engine(bus_url))
    init_biz(biz_engine(bus_url), seed_business)

    teacher = _ctx()
    lessons = LessonService(core_sf)
    lesson = lessons.create_lesson(teacher, CreateLessonInput(
        class_id=C1, course_code="ROB-OFL", project_title="工业机器人",
        lesson_title="下周二班", sequence_no=2))
    publish = PublishService(core_sf)
    return {"core_sf": core_sf, "bus_sf": bus_sf, "teacher": teacher,
            "lesson": lesson, "lessons": lessons, "publish": publish,
            "plans": PlanService(core_sf),
            "coord": PlanPublishCoordinator(core_sf, ResourceTreeService(bus_sf),
                                            lessons, publish_service=publish)}


def _hold(date):
    return {"resource_id": SYN_BUS["equipment_1"], "date": date,
            "start": "08:00", "end": "09:00"}


def _approved(env, date, task_version_id=""):
    pid = env["plans"].create_plan(env["teacher"], CreatePlanInput(
        lesson_id=env["lesson"]["lesson_id"]))["plan_id"]
    env["plans"].append_revision(env["teacher"], pid, PlanRevisionInput(
        lesson_id=env["lesson"]["lesson_id"], resource_holds=[_hold(date)],
        task_version_id=task_version_id))
    d = env["plans"].decide(env["teacher"], pid,
                            PlanDecisionInput(revision_no=1, decision="approve"))
    return pid, d


def _bookings(env):
    with env["bus_sf"]() as s:
        return s.execute(select(BookingRow)).scalars().all()


# ---------------------------------------------------------------------------
# P1-4 精确归属：共同前缀键不得混入
# ---------------------------------------------------------------------------
def test_prefix_sharing_operation_ids_do_not_mix_bookings(env):
    """短键 `OPX` 与长键 `OPX-ALT` 各自只能看到自己的预约。"""
    p2, d2 = _approved(env, "2026-12-02")
    out2 = env["coord"].publish_approved_revision(
        env["teacher"], p2, 1, decision_id=d2["decision_id"], operation_id="OPX-ALT")
    assert out2["status"] == RECEIPT_COMMITTED

    p1, d1 = _approved(env, "2026-12-01")
    out1 = env["coord"].publish_approved_revision(
        env["teacher"], p1, 1, decision_id=d1["decision_id"], operation_id="OPX")
    assert out1["status"] == RECEIPT_COMMITTED

    rec1 = env["coord"].get_receipt(env["teacher"], "OPX")
    rec2 = env["coord"].get_receipt(env["teacher"], "OPX-ALT")
    assert len(rec1["booking_ids"]) == 1, rec1["booking_ids"]
    assert len(rec2["booking_ids"]) == 1, rec2["booking_ids"]
    assert set(rec1["booking_ids"]).isdisjoint(set(rec2["booking_ids"]))

    # 只撤销第一份并补偿：第二份的预约必须保持 pending。
    env["plans"].decide(env["teacher"], p1,
                        PlanDecisionInput(revision_no=1, decision="cancel"))
    env["coord"].compensate(env["teacher"], "OPX")

    with env["bus_sf"]() as s:
        rows = {r.booking_id: r.status for r in s.execute(select(BookingRow)).scalars().all()}
    assert rows[rec1["booking_ids"][0]] == "cancelled"
    assert rows[rec2["booking_ids"][0]] == "pending", "another plan's booking must stay intact"


def test_reconcile_does_not_pick_up_other_plans_bookings(env):
    """对账重算归属时同样只认本方案的精确子键。"""
    p2, d2 = _approved(env, "2026-12-04")
    out2 = env["coord"].publish_approved_revision(
        env["teacher"], p2, 1, decision_id=d2["decision_id"], operation_id="OPR-ALT")
    assert out2["status"] == RECEIPT_COMMITTED

    p1, d1 = _approved(env, "2026-12-03")
    out1 = env["coord"].publish_approved_revision(
        env["teacher"], p1, 1, decision_id=d1["decision_id"], operation_id="OPR")
    rec = env["coord"].reconcile(env["teacher"], "OPR")
    assert rec["status"] == RECEIPT_COMMITTED
    assert len(rec["booking_ids"]) == 1


# ---------------------------------------------------------------------------
# P1-1 取消与核心公开提交的先后
# ---------------------------------------------------------------------------
def test_cancel_before_core_publish_creates_no_public_version(env):
    """业务预约已写、核心未写时取消：核心**不得**新增正式课次版本。"""
    draft = env["publish"].create_task(env["teacher"], CreateTaskInput(
        class_id=C1, title="中途取消", goal="g",
        steps=[{"title": "s", "detail": "d"}]), operation_id="OP-TA33-DRAFT")
    pid, d = _approved(env, "2026-12-05", task_version_id=draft["task_version_id"])

    with pytest.raises(ContractError):
        env["coord"].publish_approved_revision(
            env["teacher"], pid, 1, decision_id=d["decision_id"],
            operation_id="OP-TA33-CANCEL", fault="after_booking")

    env["plans"].decide(env["teacher"], pid,
                        PlanDecisionInput(revision_no=1, decision="cancel"))

    with pytest.raises(ContractError) as exc:
        env["coord"].reconcile(env["teacher"], "OP-TA33-CANCEL")
    assert exc.value.detail["reason_code"] == "plan_cancelled"

    # 核心库没有任何正式课次版本，草稿仍私有。
    with env["core_sf"]() as s:
        ltv = s.execute(select(LessonTaskVersionRow)).scalars().all()
        task = s.execute(select(PublishedTaskRow).where(
            PublishedTaskRow.task_id == draft["task_id"])).scalars().first()
    assert ltv == [], "cancelled publish must not register a lesson revision"
    assert task.status == "draft", "cancelled publish must not expose the task"

    view = env["plans"].get_plan(env["teacher"], pid)
    assert view["status"] == "cancelled" and view["published"] is False


# ---------------------------------------------------------------------------
# P1-2 核心已发布、回执未落库：重建后必须收敛
# ---------------------------------------------------------------------------
def test_recovery_after_core_commit_but_before_receipt(env):
    """核心已提交正式版本、回执尚未记录：重建协调器后对账必须收敛到该版本。"""
    draft = env["publish"].create_task(env["teacher"], CreateTaskInput(
        class_id=C1, title="恢复用例", goal="g",
        steps=[{"title": "s", "detail": "d"}]), operation_id="OP-TA33-REC")
    pid, d = _approved(env, "2026-12-06", task_version_id=draft["task_version_id"])

    # 让发布在"核心已写、回执未写步骤"处中断。
    with pytest.raises(ContractError):
        env["coord"].publish_approved_revision(
            env["teacher"], pid, 1, decision_id=d["decision_id"],
            operation_id="OP-TA33-REC", fault="after_publish")

    # 模拟回执没有记录核心步骤与版本号（真实中断形态）。
    with env["core_sf"]() as s:
        row = s.execute(select(PlanPublishReceiptRow).where(
            PlanPublishReceiptRow.operation_id == "OP-TA33-REC")).scalars().first()
        row.steps_json = "[]"
        row.published_task_version_id = ""
        s.commit()
        real_version = s.execute(select(LessonTaskVersionRow)).scalars().first().task_version_id

    # 重建协调器（模拟服务重启），再对账。
    rebuilt = PlanPublishCoordinator(env["core_sf"],
                                     ResourceTreeService(env["bus_sf"]),
                                     env["lessons"], publish_service=env["publish"])
    out = rebuilt.reconcile(env["teacher"], "OP-TA33-REC")
    assert out["status"] == RECEIPT_COMMITTED, out
    assert out["published_task_version_id"] == real_version

    # 学生侧只有一版，不因恢复而重复发布。
    with env["core_sf"]() as s:
        all_ltv = s.execute(select(LessonTaskVersionRow)).scalars().all()
    assert len(all_ltv) == 1


# ---------------------------------------------------------------------------
# P1-3 预约已占位、回执缺 ID 时的补偿
# ---------------------------------------------------------------------------
def test_compensate_recovers_bookings_missing_from_receipt(env):
    """回执没有记下预约 ID 时，补偿仍必须按精确归属找回并释放。"""
    pid, d = _approved(env, "2026-12-07")
    out = env["coord"].publish_approved_revision(
        env["teacher"], pid, 1, decision_id=d["decision_id"], operation_id="OP-TA33-MISS")
    assert out["booking_ids"]

    # 模拟"预约已提交、ID 未写进回执"。
    with env["core_sf"]() as s:
        row = s.execute(select(PlanPublishReceiptRow).where(
            PlanPublishReceiptRow.operation_id == "OP-TA33-MISS")).scalars().first()
        row.booking_ids_json = "[]"
        s.commit()

    env["plans"].decide(env["teacher"], pid,
                        PlanDecisionInput(revision_no=1, decision="cancel"))
    comp = env["coord"].compensate(env["teacher"], "OP-TA33-MISS")

    # 系统找回了归属并真的释放了，才允许报 compensated。
    assert comp["released_booking_ids"], "must recover ownership from exact keys"
    assert comp["status"] == RECEIPT_COMPENSATED
    with env["bus_sf"]() as s:
        rows = s.execute(select(BookingRow)).scalars().all()
    assert rows and all(r.status == "cancelled" for r in rows)
