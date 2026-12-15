# -*- coding: utf-8 -*-
"""TA-40 的最小公开回归：预约恢复的三个业务现象（P1-1 / P1-2 / P2）。

TA-40 独立验收指出的三个缺陷，其原始补测文件位于
`var/teaching-agent-mvp/TA-40/`，该目录已随证据缺失。本文件按报告描述的
**业务行为**重建公开回归，只用仓库已有的合成种子与协调器入口，不复制私有夹具：

  P1-1 两笔占用在「首笔写入前 / 首笔提交后」中断，重建协调器对账应补齐缺失项；
       反复对账后每条占用只出现一次（子键幂等）。
  P1-2 预约提交后中断、教师再取消该预约；对账不得把已释放的预约当作发布
       所需占用，正式课次版本保持不可见；历史归属仍可查。
  P2   发布/对账失败后的重试保留已知的待核查 ID；补偿只处理可信归属，
       无法安全处理的记录保留在回执里。
"""
from __future__ import annotations

import os
import sys

import pytest
from sqlalchemy import select, delete as sql_delete

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.business import (
    BookingRow, ResourceTreeService, init_db as init_biz,
    make_engine as biz_engine, make_session_factory as biz_factory, seed_business,
    SYN_BUS,
)
from src.business.booking import BookingService
from src.business.models import BookingOriginRow
from src.business.resource_tree import ResourceBookingInput
from src.contracts import (
    ContractError, CreateLessonInput, CreatePlanInput, CreateTaskInput,
    PlanDecisionInput, PlanRevisionInput, TrustedContext,
)
from src.contracts.enums import Role
from src.persistence.db import init_db, make_engine, make_session_factory
from src.persistence.models import (
    LessonTaskVersionRow, PlanPublishReceiptRow,
    PublishedTaskRow,
)
from src.persistence.seed import SYN, seed_synthetic_p01
from src.tasks.publish import PublishService
from src.teaching.lesson import LessonService
from src.teaching.plan import PlanService
from src.teaching.plan_publish import (
    PlanPublishCoordinator, RECEIPT_COMMITTED, RECEIPT_PARTIAL, STEP_BOOKING,
)

C1 = SYN["class_1"]


def _ctx():
    return TrustedContext.from_session("U-SYN-T1", Role.TEACHER, SYN["tenant"],
                                       [C1], "TRC-TA40", "REQ-TA40")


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


def _hold(date, start="08:00", end="09:00"):
    return {"resource_id": SYN_BUS["equipment_1"], "date": date,
            "start": start, "end": end}


def _rebuilt(env):
    """重建协调器：等价于「进程退出后新起一个服务」。"""
    return PlanPublishCoordinator(env["core_sf"], ResourceTreeService(env["bus_sf"]),
                                  env["lessons"], publish_service=env["publish"])


def _plan(env, holds, task_version_id=""):
    pid = env["plans"].create_plan(env["teacher"], CreatePlanInput(
        lesson_id=env["lesson"]["lesson_id"]))["plan_id"]
    env["plans"].append_revision(env["teacher"], pid, PlanRevisionInput(
        lesson_id=env["lesson"]["lesson_id"], resource_holds=holds,
        task_version_id=task_version_id))
    return pid


def _approve(env, pid):
    d = env["plans"].decide(env["teacher"], pid,
                            PlanDecisionInput(revision_no=1, decision="approve"))
    return d["decision_id"]


def _origin_count(env, op):
    with env["bus_sf"]() as s:
        return len(s.execute(select(BookingOriginRow).where(
            BookingOriginRow.operation_id == op)).scalars().all())


# ---------------------------------------------------------------------------
# P1-1 首笔写入前中断：回执已建、一笔占用都没有 -> 对账必须幂等补写
# ---------------------------------------------------------------------------
def test_reconcile_backfills_when_no_booking_was_written(env):
    """首笔预约从未写入时，对账要在归属守卫之前先补写，而不是报缺归属。

    状态构造：登记回执（steps=[]、booking_ids=[]），业务库一笔预约都没有。
    这就是「进程在第一笔写入之前退出」在库里的样子。
    """
    pid = _plan(env, [_hold("2026-12-08"), _hold("2026-12-08", "10:00", "11:00")])
    did = _approve(env, pid)
    op = "OP-TA40-EMPTY"

    with pytest.raises(ContractError) as exc:
        env["coord"].publish_approved_revision(
            env["teacher"], pid, 1, decision_id=did,
            operation_id=op, fault="before_first_booking")
    assert exc.value.fail_code.value == "FAIL_DB"
    before = env["coord"].get_receipt(env["teacher"], op)
    assert before["status"] == "failed"
    assert before["steps"] == []
    assert before["booking_ids"] == []

    with env["bus_sf"]() as s:
        assert s.execute(select(BookingRow)).scalars().all() == []

    rebuilt = _rebuilt(env)
    out = rebuilt.reconcile(env["teacher"], op)
    assert out["status"] == RECEIPT_COMMITTED, out
    assert len(out["booking_ids"]) == 2, out["booking_ids"]
    assert _origin_count(env, op) == 2


def test_reconcile_is_idempotent_on_repeated_calls(env):
    """补写之后反复对账：每条占用只出现一次，不产生第二组预约。"""
    pid = _plan(env, [_hold("2026-12-09"), _hold("2026-12-09", "10:00", "11:00")])
    did = _approve(env, pid)
    op = "OP-TA40-IDEM"

    with pytest.raises(ContractError):
        env["coord"].publish_approved_revision(
            env["teacher"], pid, 1, decision_id=did,
            operation_id=op, fault="after_first_booking")

    partial = env["coord"].get_receipt(env["teacher"], op)
    assert partial["status"] == RECEIPT_PARTIAL
    assert len(partial["booking_ids"]) == 1
    first_booking_id = partial["booking_ids"][0]
    assert _origin_count(env, op) == 1

    rebuilt = _rebuilt(env)
    first = rebuilt.reconcile(env["teacher"], op)
    assert first["status"] == RECEIPT_COMMITTED, first
    assert len(first["booking_ids"]) == 2
    assert first["booking_ids"][0] == first_booking_id
    ids_after_first = sorted(first["booking_ids"])

    for _ in range(3):
        again = rebuilt.reconcile(env["teacher"], op)
        assert sorted(again["booking_ids"]) == ids_after_first

    with env["bus_sf"]() as s:
        rows = s.execute(select(BookingRow)).scalars().all()
    assert len(rows) == 2, "重复对账不得产生第二组预约"
    with env["bus_sf"]() as session:
        origins = session.execute(
            select(BookingOriginRow)
            .where(BookingOriginRow.operation_id == op)
            .order_by(BookingOriginRow.hold_index)
        ).scalars().all()
        assert [origin.booking_id for origin in origins] == first["booking_ids"]
        assert [origin.hold_index for origin in origins] == [0, 1]
        assert all(origin.class_id == C1 for origin in origins)
        assert all(origin.revision_id == partial["revision_id"] for origin in origins)


@pytest.mark.parametrize("step_recorded", [False, True],
                         ids=["interrupted", "stale-receipt"])
def test_reconcile_waits_for_conflicting_hold(env, step_recorded):
    """恢复时第二笔占用被其他预约占据，直到释放资源才可正式发布。"""
    draft = env["publish"].create_task(env["teacher"], CreateTaskInput(
        class_id=C1, title="恢复发布", goal="练习搬运",
        steps=[{"title": "检查工位", "detail": "确认安全"}]),
        operation_id="OP-TA40-CONFLICT-DRAFT")
    second_hold = _hold("2026-12-13", "10:00", "11:00")
    pid = _plan(env, [_hold("2026-12-13"), second_hold],
                task_version_id=draft["task_version_id"])
    did = _approve(env, pid)
    op = "OP-TA40-CONFLICT"

    with pytest.raises(ContractError):
        env["coord"].publish_approved_revision(
            env["teacher"], pid, 1, decision_id=did,
            operation_id=op, fault="after_first_booking")
    before = env["coord"].get_receipt(env["teacher"], op)
    assert before["status"] == RECEIPT_PARTIAL
    assert STEP_BOOKING not in before["steps"]
    assert len(before["booking_ids"]) == 1

    if step_recorded:
        # 模拟恢复的历史回执与业务库进度不一致。
        with env["core_sf"]() as session:
            receipt = session.execute(select(PlanPublishReceiptRow).where(
                PlanPublishReceiptRow.operation_id == op)).scalars().one()
            receipt.steps_json = '["business_booking"]'
            session.commit()

    competitor = ResourceTreeService(env["bus_sf"]).create_resource_booking(
        env["teacher"], ResourceBookingInput(
            operation_id="OP-TA40-COMPETING", **second_hold), class_id=C1)

    rebuilt = _rebuilt(env)
    blocked = rebuilt.reconcile(env["teacher"], op)
    assert blocked["status"] == RECEIPT_PARTIAL
    assert blocked["booking_ids"] == before["booking_ids"]
    assert blocked["published_task_version_id"] == ""
    assert "missing=[1]" in blocked["last_error"]
    assert _origin_count(env, op) == 1
    with env["core_sf"]() as session:
        task = session.execute(select(PublishedTaskRow).where(
            PublishedTaskRow.task_id == draft["task_id"])).scalars().one()
        assert task.status == "draft"
        assert session.execute(select(LessonTaskVersionRow).where(
            LessonTaskVersionRow.lesson_id == env["lesson"]["lesson_id"]
        )).scalars().all() == []

    BookingService(env["bus_sf"]).cancel_booking(env["teacher"], {
        "booking_id": competitor.record_id, "operation_id": "OP-TA40-RELEASE"})
    recovered = rebuilt.reconcile(env["teacher"], op)
    assert recovered["status"] == RECEIPT_COMMITTED
    assert len(recovered["booking_ids"]) == 2
    assert recovered["booking_ids"][0] == before["booking_ids"][0]
    assert competitor.record_id not in recovered["booking_ids"]
    assert STEP_BOOKING in recovered["steps"]
    assert recovered["published_task_version_id"]
    assert _origin_count(env, op) == 2
    with env["core_sf"]() as session:
        versions = session.execute(select(LessonTaskVersionRow).where(
            LessonTaskVersionRow.lesson_id == env["lesson"]["lesson_id"]
        )).scalars().all()
        assert [version.task_version_id for version in versions] == [
            recovered["published_task_version_id"]]


# ---------------------------------------------------------------------------
# P1-2 预约提交后中断、再取消：不得把已释放的预约当作发布所需占用
# ---------------------------------------------------------------------------
def test_cancelled_booking_cannot_unlock_formal_publish(env):
    """已取消的预约仍保留归属（历史可查），但不能让发布成功。"""
    draft = env["publish"].create_task(env["teacher"], CreateTaskInput(
        class_id=C1, title="搬运训练", goal="练习搬运",
        steps=[{"title": "检查工位", "detail": "确认安全"}]),
        operation_id="OP-TA40-DRAFT")
    tv = draft["task_version_id"]
    pid = _plan(env, [_hold("2026-12-10")], task_version_id=tv)
    did = _approve(env, pid)
    op = "OP-TA40-CANCEL"

    # 业务域已写入、核心域之前中断。
    with pytest.raises(ContractError):
        env["coord"].publish_approved_revision(
            env["teacher"], pid, 1, decision_id=did,
            operation_id=op, fault="after_booking")

    rec = env["coord"].get_receipt(env["teacher"], op)
    assert rec["status"] == RECEIPT_PARTIAL
    bid = rec["booking_ids"][0]

    # 教师用现有取消服务释放这笔预约。
    BookingService(env["bus_sf"]).cancel_booking(
        env["teacher"], {"booking_id": bid, "operation_id": "CANCEL-" + bid})
    with env["bus_sf"]() as s:
        row = s.execute(select(BookingRow).where(
            BookingRow.booking_id == bid)).scalars().first()
    assert row.status == "cancelled"

    rebuilt = _rebuilt(env)
    out = rebuilt.reconcile(env["teacher"], op)
    assert out["status"] != RECEIPT_COMMITTED, out
    assert out["status"] == RECEIPT_PARTIAL
    # 回执不得拿到新的正式版本号。
    assert not out.get("published_task_version_id"), out

    # 正式课次版本对学生仍不可见（没有为该课次登记正式修订）。
    with env["core_sf"]() as s:
        vers = s.execute(select(LessonTaskVersionRow).where(
            LessonTaskVersionRow.lesson_id == env["lesson"]["lesson_id"],
            LessonTaskVersionRow.status == "published")).scalars().all()
    assert vers == [], "已取消的预约不得让正式版本落地"

    # 历史归属仍可查。
    assert _origin_count(env, op) == 1


# ---------------------------------------------------------------------------
# P2 重试保留待核查 ID；补偿只处理可信归属
# ---------------------------------------------------------------------------
def test_publish_retry_keeps_unverified_ids(env):
    """缺归属的那笔在失败重试后仍留在回执里，不被已验证子集覆盖。"""
    pid = _plan(env, [_hold("2026-12-11"), _hold("2026-12-11", "10:00", "11:00")])
    did = _approve(env, pid)
    op = "OP-TA40-KEEP"

    with pytest.raises(ContractError):
        env["coord"].publish_approved_revision(
            env["teacher"], pid, 1, decision_id=did,
            operation_id=op, fault="after_booking")

    before = env["coord"].get_receipt(env["teacher"], op)["booking_ids"]
    assert len(before) == 2

    # 抹掉第二笔的归属登记（模拟「写了但没登记上」）。
    with env["bus_sf"]() as s:
        origins = s.execute(select(BookingOriginRow).where(
            BookingOriginRow.operation_id == op)).scalars().all()
        second = [o for o in origins if int(o.hold_index) == 1][0]
        orphan = second.booking_id
        s.execute(sql_delete(BookingOriginRow).where(
            BookingOriginRow.booking_id == orphan))
        s.commit()

    with pytest.raises(ContractError) as exc:
        env["coord"].publish_approved_revision(
            env["teacher"], pid, 1, decision_id=did, operation_id=op)
    assert exc.value.detail["reason_code"] == "booking_ownership_unverified"

    after = env["coord"].get_receipt(env["teacher"], op)
    assert after["status"] == RECEIPT_PARTIAL
    assert orphan in after["booking_ids"], \
        "待核查 ID 必须保留，不能被已验证子集覆盖"


def test_compensation_keeps_untrusted_records(env):
    """补偿只释放可信归属；待核查的记录保留在回执里。"""
    pid = _plan(env, [_hold("2026-12-12"), _hold("2026-12-12", "10:00", "11:00")])
    did = _approve(env, pid)
    op = "OP-TA40-COMP"

    out = env["coord"].publish_approved_revision(
        env["teacher"], pid, 1, decision_id=did, operation_id=op)
    assert out["status"] == RECEIPT_COMMITTED
    ids = list(out["booking_ids"])
    assert len(ids) == 2

    with env["bus_sf"]() as s:
        origins = s.execute(select(BookingOriginRow).where(
            BookingOriginRow.operation_id == op)).scalars().all()
        second = [o for o in origins if int(o.hold_index) == 1][0]
        untrusted = second.booking_id
        s.execute(sql_delete(BookingOriginRow).where(
            BookingOriginRow.booking_id == untrusted))
        s.commit()

    env["plans"].decide(env["teacher"], pid,
                        PlanDecisionInput(revision_no=1, decision="cancel"))
    comp = env["coord"].compensate(env["teacher"], op)
    assert comp["status"] == RECEIPT_PARTIAL
    assert untrusted in comp["unverified_booking_ids"]

    # 待核查的那笔必须仍是 pending（没有被越权释放）。
    with env["bus_sf"]() as s:
        row = s.execute(select(BookingRow).where(
            BookingRow.booking_id == untrusted)).scalars().first()
    assert row.status == "pending"

    # 再补偿一次：待核查 ID 仍在。
    comp2 = env["coord"].compensate(env["teacher"], op)
    assert untrusted in comp2["unverified_booking_ids"]
