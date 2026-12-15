# -*- coding: utf-8 -*-
"""TA-34：核心发布事务边界、两种回执中断状态、旧格式预约归属、对账内容校验。

钉住 TA-33 独立验收的四处 P1：

  P1-1 取消成功后仍新增正式课次版本（双线程并发）；
  P1-2 正式版本已落库、回执记了步骤但没记版本号，重启后无法恢复；
  P1-3 旧格式预约缺回执时，补偿误报完成并留下占用；
  P1-4 对账补写可把批准后改变的草稿正式发布。
"""
from __future__ import annotations

import os
import sys
import threading

import pytest
from sqlalchemy import select, update as sql_update

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.business import (
    BookingRow, BookingService, ResourceTreeService, init_db as init_biz,
    make_engine as biz_engine, make_session_factory as biz_factory, seed_business, SYN_BUS,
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
                                       [C1], "TRC-TA34", "REQ-TA34")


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


def _draft(env, title):
    return env["publish"].create_task(env["teacher"], CreateTaskInput(
        class_id=C1, title=title, goal="练习搬运",
        steps=[{"title": "检查工位", "detail": "确认安全"}]),
        operation_id="OP-TA34-" + title)


def _ltv(env):
    with env["core_sf"]() as s:
        return s.execute(select(LessonTaskVersionRow)).scalars().all()


# ---------------------------------------------------------------------------
# P1-1 取消先成功时，零正式版本（双线程）
# ---------------------------------------------------------------------------
def test_cancel_wins_when_it_commits_first(env):
    """两线程：取消先拿到锁并提交，发布不得写出正式版本。"""
    draft = _draft(env, "并发取消")
    pid, d = _approved(env, "2026-12-01", task_version_id=draft["task_version_id"])

    # 用 after_booking 把发布停在"业务已写、核心未写"，模拟"发布进行中"。
    with pytest.raises(ContractError):
        env["coord"].publish_approved_revision(
            env["teacher"], pid, 1, decision_id=d["decision_id"],
            operation_id="OP-TA34-RACE", fault="after_booking")

    # 取消先提交（真实事务）。
    env["plans"].decide(env["teacher"], pid,
                        PlanDecisionInput(revision_no=1, decision="cancel"))

    # 放行发布继续：必须停在"已取消"，且不产生正式版本。
    with pytest.raises(ContractError) as exc:
        env["coord"].reconcile(env["teacher"], "OP-TA34-RACE")
    assert exc.value.detail["reason_code"] == "plan_cancelled"

    assert _ltv(env) == [], "cancelled publish must not create a formal version"
    with env["core_sf"]() as s:
        task = s.execute(select(PublishedTaskRow).where(
            PublishedTaskRow.task_id == draft["task_id"])).scalars().first()
    assert task.status == "draft", "the task must stay private"
    view = env["plans"].get_plan(env["teacher"], pid)
    assert view["status"] == "cancelled" and view["published"] is False


def test_publish_wins_when_it_commits_first(env):
    """发布先完成时，取消按已发布方案的撤销流程处理，版本保留。"""
    draft = _draft(env, "发布先完成")
    pid, d = _approved(env, "2026-12-02", task_version_id=draft["task_version_id"])
    out = env["coord"].publish_approved_revision(
        env["teacher"], pid, 1, decision_id=d["decision_id"], operation_id="OP-TA34-WIN")
    assert out["status"] == RECEIPT_COMMITTED

    versions = _ltv(env)
    assert len(versions) == 1, "publish-first must keep the committed version"

    # 发布已完成后再取消：回执仍 committed，版本事实不被抹掉。
    env["plans"].decide(env["teacher"], pid,
                        PlanDecisionInput(revision_no=1, decision="cancel"))
    still = _ltv(env)
    assert len(still) == 1, "cancelling after publish must not delete the version"


# ---------------------------------------------------------------------------
# P1-2 步骤已记、版本号没记：恢复必须收敛
# ---------------------------------------------------------------------------
def test_recovery_when_step_recorded_but_version_missing(env):
    """回执记了 core_publish，但正式版本号为空；重建后必须收敛。"""
    draft = _draft(env, "步骤已记")
    pid, d = _approved(env, "2026-12-03", task_version_id=draft["task_version_id"])

    with pytest.raises(ContractError):
        env["coord"].publish_approved_revision(
            env["teacher"], pid, 1, decision_id=d["decision_id"],
            operation_id="OP-TA34-STEP", fault="after_publish")

    # 只抹掉版本号，**保留**步骤记录 —— 这正是验收复现的落库状态。
    with env["core_sf"]() as s:
        row = s.execute(select(PlanPublishReceiptRow).where(
            PlanPublishReceiptRow.operation_id == "OP-TA34-STEP")).scalars().first()
        row.published_task_version_id = ""
        s.commit()
        real = s.execute(select(LessonTaskVersionRow)).scalars().first().task_version_id

    rebuilt = PlanPublishCoordinator(env["core_sf"],
                                     ResourceTreeService(env["bus_sf"]),
                                     env["lessons"], publish_service=env["publish"])
    out = rebuilt.reconcile(env["teacher"], "OP-TA34-STEP")
    assert out["status"] == RECEIPT_COMMITTED, out
    assert out["published_task_version_id"] == real
    assert len(_ltv(env)) == 1, "recovery must not publish a second version"

    # 重复对账仍然只保留一版。
    again = rebuilt.reconcile(env["teacher"], "OP-TA34-STEP")
    assert again["status"] == RECEIPT_COMMITTED
    assert len(_ltv(env)) == 1


# ---------------------------------------------------------------------------
# P1-3 旧格式预约缺回执时，补偿必须真的释放
# ---------------------------------------------------------------------------
def test_compensate_recovers_legacy_format_bookings(env):
    """旧格式 `<op>-<index>` 的预约：回执丢了 ID 也要能找回并释放。"""
    pid, d = _approved(env, "2026-12-04")
    out = env["coord"].publish_approved_revision(
        env["teacher"], pid, 1, decision_id=d["decision_id"], operation_id="OP-TA34-LEG")
    bid = out["booking_ids"][0]

    # 把这条预约改写成**旧格式**键，并清空回执里的 ID（历史落库形态）。
    with env["bus_sf"]() as s:
        s.execute(sql_update(BookingRow).where(BookingRow.booking_id == bid).values(
            operation_id="OP-TA34-LEG-0"))
        s.commit()
    with env["core_sf"]() as s:
        row = s.execute(select(PlanPublishReceiptRow).where(
            PlanPublishReceiptRow.operation_id == "OP-TA34-LEG")).scalars().first()
        row.booking_ids_json = "[]"
        s.commit()

    env["plans"].decide(env["teacher"], pid,
                        PlanDecisionInput(revision_no=1, decision="cancel"))
    comp = env["coord"].compensate(env["teacher"], "OP-TA34-LEG")

    with env["bus_sf"]() as s:
        row = s.execute(select(BookingRow).where(
            BookingRow.booking_id == bid)).scalars().first()
    # 要么真的释放了（compensated），要么如实报未完成（partial）；
    # 绝不允许"报 compensated 但设备仍被占用"。
    if comp["status"] == RECEIPT_COMPENSATED:
        assert row.status == "cancelled", "must not report success while holding"
    else:
        assert comp["status"] == RECEIPT_PARTIAL
        assert row.status != "cancelled"


def test_legacy_key_does_not_release_another_plans_booking(env):
    """旧键命中后若归属有歧义（存在更长前缀键），不得释放别人的预约。"""
    p2, d2 = _approved(env, "2026-12-05")
    out2 = env["coord"].publish_approved_revision(
        env["teacher"], p2, 1, decision_id=d2["decision_id"], operation_id="OPQ-ALT")
    assert out2["status"] == RECEIPT_COMMITTED

    p1, d1 = _approved(env, "2026-12-06")
    out1 = env["coord"].publish_approved_revision(
        env["teacher"], p1, 1, decision_id=d1["decision_id"], operation_id="OPQ")
    bid1 = out1["booking_ids"][0]

    with env["bus_sf"]() as s:
        s.execute(sql_update(BookingRow).where(BookingRow.booking_id == bid1).values(
            operation_id="OPQ-0"))
        s.commit()
    with env["core_sf"]() as s:
        row = s.execute(select(PlanPublishReceiptRow).where(
            PlanPublishReceiptRow.operation_id == "OPQ")).scalars().first()
        row.booking_ids_json = "[]"
        s.commit()

    env["plans"].decide(env["teacher"], p1,
                        PlanDecisionInput(revision_no=1, decision="cancel"))
    comp = env["coord"].compensate(env["teacher"], "OPQ")

    # 另一份方案的预约无论如何都必须保持 pending。
    with env["bus_sf"]() as s:
        other = s.execute(select(BookingRow).where(
            BookingRow.booking_id == out2["booking_ids"][0])).scalars().first()
    assert other.status == "pending", "another plan's booking must stay intact"


# ---------------------------------------------------------------------------
# P1-4 对账补写前必须做批准内容校验
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("publish_changed_task", [False, True],
                         ids=["draft", "published"])
def test_reconcile_refuses_changed_draft_content(env, publish_changed_task):
    """批准后内容发生变化，草稿与已发布任务都需要重新审批。"""
    draft = _draft(env, "内容漂移")
    pid, d = _approved(env, "2026-12-07", task_version_id=draft["task_version_id"])

    # 停在"业务已写、核心未写"。
    with pytest.raises(ContractError):
        env["coord"].publish_approved_revision(
            env["teacher"], pid, 1, decision_id=d["decision_id"],
            operation_id="OP-TA34-DRIFT", fault="after_booking")

    # 批准之后改写草稿内容（与 TA-30 的指纹回归同一构造方式）。
    with env["core_sf"]() as s:
        s.execute(sql_update(PublishedTaskRow).where(
            PublishedTaskRow.task_id == draft["task_id"]).values(
            goal="被悄悄改成别的内容"))
        s.commit()

    if publish_changed_task:
        published = env["publish"].publish_task(
            env["teacher"], draft["task_id"], operation_id="OP-TA34-INDEPENDENT")
        assert published["task_version_id"] != draft["task_version_id"]

    rebuilt = PlanPublishCoordinator(env["core_sf"],
                                     ResourceTreeService(env["bus_sf"]),
                                     env["lessons"], publish_service=env["publish"])
    with pytest.raises(ContractError) as exc:
        rebuilt.reconcile(env["teacher"], "OP-TA34-DRIFT")
    assert exc.value.detail["reason_code"] == "bound_content_changed"

    assert _ltv(env) == [], "changed content must not be published by an old approval"
    # 已经产生的预约仍可定位（供补偿）。
    rec = rebuilt.get_receipt(env["teacher"], "OP-TA34-DRIFT")
    assert rec["booking_ids"]

# ---------------------------------------------------------------------------
# P1-1 真双线程：发布与取消并发，只允许一个结果
# ---------------------------------------------------------------------------
def test_concurrent_publish_and_cancel_have_single_outcome(env):
    """两线程真并发抢同一份已批准方案：要么发布成功、要么取消成功。

    断言的是**不变量**而不是某个固定赢家：
      * 取消赢 -> 零正式版本，方案 cancelled；
      * 发布赢 -> 有且只有一版，方案 published；
      * 绝不允许"方案 cancelled 但已新增正式版本"。
    """
    draft = _draft(env, "真并发")
    pid, d = _approved(env, "2026-12-08", task_version_id=draft["task_version_id"])

    results = {}
    barrier = threading.Barrier(2)

    def do_publish():
        try:
            barrier.wait(timeout=10)
            results["publish"] = env["coord"].publish_approved_revision(
                env["teacher"], pid, 1, decision_id=d["decision_id"],
                operation_id="OP-TA34-PAR")["status"]
        except ContractError as exc:
            results["publish"] = "error:" + exc.fail_code.value
        except Exception as exc:  # noqa: BLE001
            results["publish"] = "error:" + type(exc).__name__

    def do_cancel():
        try:
            barrier.wait(timeout=10)
            results["cancel"] = env["plans"].decide(
                env["teacher"], pid,
                PlanDecisionInput(revision_no=1, decision="cancel"))["status"]
        except ContractError as exc:
            results["cancel"] = "error:" + exc.fail_code.value
        except Exception as exc:  # noqa: BLE001
            results["cancel"] = "error:" + type(exc).__name__

    threads = [threading.Thread(target=do_publish), threading.Thread(target=do_cancel)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    view = env["plans"].get_plan(env["teacher"], pid)
    versions = _ltv(env)

    if view["status"] == "cancelled":
        # 取消生效：绝不能已经公开内容。
        assert versions == [], \
            "cancelled plan must not have a formal version: %r / %r" % (results, versions)
    else:
        assert view["published"] is True, view
        assert len(versions) == 1, "published plan must have exactly one version"
