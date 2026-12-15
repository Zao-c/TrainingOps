# -*- coding: utf-8 -*-
"""TA-35：取消与发布的两个窗口、对账的发布操作身份、旧预约补偿归属。

钉住 TA-34 独立验收的三组 P1：

  P1-1 正式写入前 / 回执收尾前的取消都可能被覆盖（SQLite 尤其）；
  P1-2 对账把另一条独立发布记成当前方案的成果；
  P1-3 旧预约补偿既误取消独立预约，也漏掉本方案的多笔预约。
"""
from __future__ import annotations

import os
import sys

import pytest
from sqlalchemy import select, update as sql_update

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
    LessonTaskVersionRow, PlanPublishReceiptRow, PlanRow, PublishedTaskRow,
    TeacherDecisionRow,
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
                                       [C1], "TRC-TA35", "REQ-TA35")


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


def _approved(env, date, task_version_id=""):
    pid = env["plans"].create_plan(env["teacher"], CreatePlanInput(
        lesson_id=env["lesson"]["lesson_id"]))["plan_id"]
    env["plans"].append_revision(env["teacher"], pid, PlanRevisionInput(
        lesson_id=env["lesson"]["lesson_id"], resource_holds=[_hold(date)],
        task_version_id=task_version_id))
    d = env["plans"].decide(env["teacher"], pid,
                            PlanDecisionInput(revision_no=1, decision="approve"))
    return pid, d


def _draft(env, title):
    return env["publish"].create_task(env["teacher"], CreateTaskInput(
        class_id=C1, title=title, goal="练习搬运",
        steps=[{"title": "检查工位", "detail": "确认安全"}]),
        operation_id="OP-TA35-" + title)


def _versions(env):
    with env["core_sf"]() as s:
        return s.execute(select(LessonTaskVersionRow)).scalars().all()


# ---------------------------------------------------------------------------
# P1-1 取消与发布的两个窗口
# ---------------------------------------------------------------------------
def test_cancel_before_formal_write_stays_cancelled(env):
    """正式写入之前取消成功：零正式版本，方案保持 cancelled。"""
    draft = _draft(env, "写入前取消")
    pid, d = _approved(env, "2026-12-20", task_version_id=draft["task_version_id"])

    with pytest.raises(ContractError):
        env["coord"].publish_approved_revision(
            env["teacher"], pid, 1, decision_id=d["decision_id"],
            operation_id="OP-TA35-W1", fault="after_booking")

    env["plans"].decide(env["teacher"], pid,
                        PlanDecisionInput(revision_no=1, decision="cancel"))

    with pytest.raises(ContractError) as exc:
        env["coord"].reconcile(env["teacher"], "OP-TA35-W1")
    assert exc.value.detail["reason_code"] == "plan_cancelled"

    assert _versions(env) == [], "no formal version after a winning cancel"
    assert env["plans"].get_plan(env["teacher"], pid)["status"] == "cancelled"


def test_finalize_does_not_overwrite_cancel(env):
    """正式版本已提交、回执收尾前取消：方案必须保持 cancelled，批准保持 revoked。"""
    draft = _draft(env, "收尾前取消")
    pid, d = _approved(env, "2026-12-21", task_version_id=draft["task_version_id"])

    # 先正常发布到 committed。然后模拟"收尾前取消"：把方案取消，再重放收尾。
    out = env["coord"].publish_approved_revision(
        env["teacher"], pid, 1, decision_id=d["decision_id"], operation_id="OP-TA35-W2")
    assert out["status"] == RECEIPT_COMMITTED
    assert len(_versions(env)) == 1

    env["plans"].decide(env["teacher"], pid,
                        PlanDecisionInput(revision_no=1, decision="cancel"))
    view = env["plans"].get_plan(env["teacher"], pid)
    assert view["status"] == "cancelled"

    # 再跑一次收尾（幂等重试路径）：不得把 cancelled 改回 published。
    env["coord"].receipts.mark_committed("OP-TA35-W2", out["booking_ids"],
                                 out["published_task_version_id"])

    after = env["plans"].get_plan(env["teacher"], pid)
    assert after["status"] == "cancelled", "finalize must not resurrect a cancelled plan"
    with env["core_sf"]() as s:
        dec = s.execute(select(TeacherDecisionRow).where(
            TeacherDecisionRow.decision_id == d["decision_id"])).scalars().first()
    assert dec.status == "revoked", "finalize must not un-revoke the approval"
    # 已提交的版本事实保留（它确实写进过核心库）。
    assert len(_versions(env)) == 1


# ---------------------------------------------------------------------------
# P1-2 对账不得认领另一条发布
# ---------------------------------------------------------------------------
def test_reconcile_does_not_claim_another_publish(env):
    """同一草稿被另一操作键独立发布后，中断的方案不得认领那次发布。"""
    draft = _draft(env, "他人发布")
    pid, d = _approved(env, "2026-12-22", task_version_id=draft["task_version_id"])

    # 方案停在"预约已写、正式版本未写"。
    with pytest.raises(ContractError):
        env["coord"].publish_approved_revision(
            env["teacher"], pid, 1, decision_id=d["decision_id"],
            operation_id="OP-TA35-OWN", fault="after_booking")

    # 教师走正常任务发布入口，用**另一个**操作键把同一草稿发到同一课次。
    other = env["publish"].publish_task(
        env["teacher"], draft["task_id"], operation_id="OP-TA35-OTHER",
        lesson_id=env["lesson"]["lesson_id"])
    assert other["task_version_id"]

    # 恢复中断的方案：不得把别人的发布记成自己的成果。
    try:
        rec = env["coord"].reconcile(env["teacher"], "OP-TA35-OWN")
    except ContractError:
        # 抛错也是可接受的"保留未完成"表现。
        rec = env["coord"].get_receipt(env["teacher"], "OP-TA35-OWN")
    assert rec["status"] != RECEIPT_COMMITTED, \
        "must not claim another operation's publish as committed"


# ---------------------------------------------------------------------------
# P1-3 旧格式预约的补偿归属
# ---------------------------------------------------------------------------
def test_legacy_key_does_not_cancel_another_plans_booking(env):
    """旧键与另一份方案的键共享前缀：不得取消另一份方案的预约。

    这是验收描述的"误取消"形态：两笔预约的键**不同**（OPX-0 与
    OPX-ALT-0），但按前缀会被误认为同一发布。归属必须靠内容核对。
    """
    # 另一份方案：键 OP-TA35-L1-ALT，预约另一天。
    p2, d2 = _approved(env, "2026-12-24")
    out2 = env["coord"].publish_approved_revision(
        env["teacher"], p2, 1, decision_id=d2["decision_id"],
        operation_id="OP-TA35-L1-ALT")
    assert out2["status"] == RECEIPT_COMMITTED

    # 本方案：键 OP-TA35-L1，预约 2026-12-23。
    p1, d1 = _approved(env, "2026-12-23")
    out1 = env["coord"].publish_approved_revision(
        env["teacher"], p1, 1, decision_id=d1["decision_id"],
        operation_id="OP-TA35-L1")
    bid1 = out1["booking_ids"][0]

    # 把本方案的预约与回执改成历史形态（旧键 + 空 ID）。
    with env["bus_sf"]() as s:
        s.execute(sql_update(BookingRow).where(BookingRow.booking_id == bid1).values(
            operation_id="OP-TA35-L1-0")); s.commit()
    with env["core_sf"]() as s:
        row = s.execute(select(PlanPublishReceiptRow).where(
            PlanPublishReceiptRow.operation_id == "OP-TA35-L1")).scalars().first()
        row.booking_ids_json = "[]"; s.commit()

    env["plans"].decide(env["teacher"], p1,
                        PlanDecisionInput(revision_no=1, decision="cancel"))
    env["coord"].compensate(env["teacher"], "OP-TA35-L1")

    # 另一份方案的预约无论如何必须保持 pending。
    with env["bus_sf"]() as s:
        other = s.execute(select(BookingRow).where(
            BookingRow.booking_id == out2["booking_ids"][0])).scalars().first()
    assert other.status == "pending", \
        "another plan's booking must not be cancelled by prefix-shaped legacy key"


def test_two_legacy_bookings_are_not_reported_as_compensated(env):
    """两笔旧格式预约都在占位：不得报 compensated。"""
    pid = env["plans"].create_plan(env["teacher"], CreatePlanInput(
        lesson_id=env["lesson"]["lesson_id"]))["plan_id"]
    env["plans"].append_revision(env["teacher"], pid, PlanRevisionInput(
        lesson_id=env["lesson"]["lesson_id"],
        resource_holds=[_hold("2026-12-25", "08:00", "09:00"),
                        _hold("2026-12-25", "10:00", "11:00")]))
    d = env["plans"].decide(env["teacher"], pid,
                            PlanDecisionInput(revision_no=1, decision="approve"))
    out = env["coord"].publish_approved_revision(
        env["teacher"], pid, 1, decision_id=d["decision_id"], operation_id="OP-TA35-L2")
    assert len(out["booking_ids"]) == 2

    # 两笔都改成旧格式键，清空回执 ID。
    with env["bus_sf"]() as s:
        for i, bid in enumerate(out["booking_ids"]):
            s.execute(sql_update(BookingRow).where(BookingRow.booking_id == bid).values(
                operation_id="OP-TA35-L2-%d" % i))
        s.commit()
    with env["core_sf"]() as s:
        row = s.execute(select(PlanPublishReceiptRow).where(
            PlanPublishReceiptRow.operation_id == "OP-TA35-L2")).scalars().first()
        row.booking_ids_json = "[]"; s.commit()

    env["plans"].decide(env["teacher"], pid,
                        PlanDecisionInput(revision_no=1, decision="cancel"))
    comp = env["coord"].compensate(env["teacher"], "OP-TA35-L2")

    with env["bus_sf"]() as s:
        still = s.execute(select(BookingRow).where(
            BookingRow.status.in_(("pending", "approved", "in_use")))).scalars().all()
    if comp["status"] == RECEIPT_COMPENSATED:
        assert not still, "must not report compensated while bookings still hold"
    else:
        assert comp["status"] == RECEIPT_PARTIAL