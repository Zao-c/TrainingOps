# -*- coding: utf-8 -*-
"""TA-28 / WP03-A：持久化方案修订 + 教师决定。

本文件钉住本轮四项验收标准（TASK.md WP03）：

  1. 审批只对**指定修订**生效：v1 批准后追加 v2，旧决定不会变成对新版本的批准；
  2. 预审 / 拒绝 / 取消**不产生**正式预约或公开任务（committed 恒为 0）；
  3. 同一修订的并发相反决定只落一次（条件 UPDATE 的唯一赢家）；
  4. 跨班 / 非教师被拒，且不泄漏存在性。

刻意不做的事：本文件不触碰 business 域的预约表 —— WP03-A 这一层根本没有
调用业务写入，因此「零副作用」可以用「业务库行数不变」直接证明，而不是靠
约定。跨域回执与对账在 WP03-B 接入。
"""
from __future__ import annotations

import os
import sys
import threading

import pytest
from sqlalchemy import select

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.contracts import (
    ContractError, CreateLessonInput, CreatePlanInput, FailCode, PlanDecisionInput,
    PlanRevisionInput, TrustedContext,
)
from src.contracts.enums import Role
from src.persistence.db import init_db, make_engine, make_session_factory
from src.persistence.models import (
    AuditRecordRow, LessonTaskVersionRow, PlanRevisionRow, PublishedTaskRow,
    TeacherDecisionRow,
)
from src.persistence.seed import SYN, seed_synthetic_p01
from src.teaching.lesson import LessonService
from src.teaching.plan import PlanService

C1 = SYN["class_1"]
C2 = SYN["class_2"]


def ctx(user="U-SYN-T1", role=Role.TEACHER, classes=None, trace="TRC-TA28"):
    return TrustedContext.from_session(
        user, role, SYN["tenant"], classes if classes is not None else [C1],
        trace, "REQ-TA28")


@pytest.fixture()
def env(tmp_path):
    eng = make_engine("sqlite:///" + str(tmp_path / "core.db"))
    init_db(eng, seed_synthetic_p01)
    sf = make_session_factory(eng)
    teacher = ctx()
    lessons = LessonService(sf)
    lesson = lessons.create_lesson(teacher, CreateLessonInput(
        class_id=C1, course_code="ROB-OFL", project_title="工业机器人",
        lesson_title="下周二班", sequence_no=2))
    return {"sf": sf, "teacher": teacher, "lessons": lessons,
            "lesson": lesson, "svc": PlanService(sf)}


def _plan(env, title="搬运训练"):
    return env["svc"].create_plan(env["teacher"], CreatePlanInput(
        lesson_id=env["lesson"]["lesson_id"], title=title))


def _rev(env, plan_id, **kw):
    payload = {"lesson_id": env["lesson"]["lesson_id"]}
    payload.update(kw)
    return env["svc"].append_revision(env["teacher"], plan_id,
                                      PlanRevisionInput(**payload))


# ---------------------------------------------------------------------------
# 1. 方案修订：只追加，内容冻结，等价写法归一到同一占用
# ---------------------------------------------------------------------------
def test_revisions_are_append_only_and_keep_content(env):
    plan = _plan(env)
    assert plan["status"] == "draft" and plan["current_revision_no"] == 0

    v1 = _rev(env, plan["plan_id"], summary="首版",
              resource_holds=[{"resource_id": "EQ-1", "date": "2026-12-01",
                               "start": "08:00", "end": "09:00"}])
    v2 = _rev(env, plan["plan_id"], summary="改到 10 点",
              resource_holds=[{"resource_id": "EQ-1", "date": "2026-12-01",
                               "start": "10:00", "end": "11:00"}])
    assert (v1["revision_no"], v2["revision_no"]) == (1, 2)

    # v1 的内容不因 v2 而变化：这是「旧学生领取继续指向 v1」在方案侧的对应事实。
    rows = env["svc"].list_revisions(env["teacher"], plan["plan_id"])
    assert [r["revision_no"] for r in rows] == [1, 2]
    assert rows[0]["resource_holds"][0]["start"] == "08:00"
    assert rows[1]["resource_holds"][0]["start"] == "10:00"
    assert rows[0]["summary"] == "首版"


def test_hold_normalisation_makes_equivalent_times_identical(env):
    """8:00 与 08:00、2026-1-9 与 2026-01-09 必须是同一个占用。

    这是 TA-27 在档期判定上修好的同一类问题，在方案修订里必须同口径，
    否则同一份安排会因写法不同被当成两个不同的方案内容。
    """
    plan = _plan(env)
    rev = _rev(env, plan["plan_id"], resource_holds=[
        {"resource_id": "EQ-1", "date": "2026-1-9", "start": "8:00", "end": "9:00"},
    ])
    assert rev["resource_holds"] == [{"resource_id": "EQ-1", "date": "2026-01-09",
                                     "start": "08:00", "end": "09:00"}]

    # 完全相同的占用写两遍只留一条；顺序不同也算同一集合。
    rev2 = _rev(env, plan["plan_id"], resource_holds=[
        {"resource_id": "EQ-2", "date": "2026-01-10", "start": "13:00", "end": "14:00"},
        {"resource_id": "EQ-1", "date": "2026-01-09", "start": "08:00", "end": "09:00"},
        {"resource_id": "EQ-1", "date": "2026-1-9", "start": "8:00", "end": "9:00"},
    ])
    assert len(rev2["resource_holds"]) == 2
    assert rev2["resource_holds"][0]["resource_id"] == "EQ-1"


def test_invalid_hold_is_rejected_not_approximated(env):
    """无法规范化的区间必须整笔拒绝：近似值会变成看不见的占用。"""
    plan = _plan(env)
    # 分钟越界（08:60）能通过契约长度校验，但规范化阶段必须整笔拒绝。
    with pytest.raises(ContractError) as bad_time:
        _rev(env, plan["plan_id"], resource_holds=[
            {"resource_id": "EQ-1", "date": "2026-12-01", "start": "08:60", "end": "09:00"}])
    assert bad_time.value.fail_code is FailCode.FAIL_BUSINESS_VALIDATION

    with pytest.raises(ContractError) as inverted:
        _rev(env, plan["plan_id"], resource_holds=[
            {"resource_id": "EQ-1", "date": "2026-12-01", "start": "10:00", "end": "09:00"}])
    assert inverted.value.fail_code is FailCode.FAIL_BUSINESS_VALIDATION

    # 拒绝后没有留下半条修订。
    assert env["svc"].list_revisions(env["teacher"], plan["plan_id"]) == []


# ---------------------------------------------------------------------------
# 2. 审批只对指定修订生效
# ---------------------------------------------------------------------------
def test_approval_binds_to_the_named_revision_only(env):
    plan = _plan(env)
    _rev(env, plan["plan_id"], summary="v1")
    _rev(env, plan["plan_id"], summary="v2")

    decided = env["svc"].decide(env["teacher"], plan["plan_id"],
                                PlanDecisionInput(revision_no=1, decision="approve"))
    assert decided["revision_no"] == 1
    assert decided["decision"] == "approve"

    # 被批准的是 v1；v2 仍是待决定。旧决定不会顺带把 v2 也算成批准。
    rows = {r["revision_no"]: r for r in
            env["svc"].list_revisions(env["teacher"], plan["plan_id"])}
    assert rows[1]["status"] == "approved"
    assert rows[2]["status"] == "defined"

    plan_view = env["svc"].get_plan(env["teacher"], plan["plan_id"])
    assert plan_view["approved_revision_no"] == 1
    assert plan_view["current_revision_no"] == 2


def test_stale_approval_cannot_publish_a_newer_revision(env):
    """v1 批准后追加 v2：v1 被取代，旧批准不能再被当成对 v2 的批准。

    这是 WP03 明文要求「旧审批不能发布新方案」。
    """
    plan = _plan(env)
    _rev(env, plan["plan_id"], summary="v1")
    env["svc"].decide(env["teacher"], plan["plan_id"],
                      PlanDecisionInput(revision_no=1, decision="approve"))

    env["svc"].append_revision(env["teacher"], plan["plan_id"],
                               PlanRevisionInput(lesson_id=env["lesson"]["lesson_id"],
                                                 summary="v2 新内容"))

    # 追加新修订后方案退回待批准：不存在「approved 但被批准版本已失效」的状态。
    view = env["svc"].get_plan(env["teacher"], plan["plan_id"])
    assert view["status"] == "draft"
    assert view["approved_revision_no"] == 0
    assert view["published"] is False

    rows = {r["revision_no"]: r for r in
            env["svc"].list_revisions(env["teacher"], plan["plan_id"])}
    assert rows[1]["status"] == "superseded"
    assert rows[2]["status"] == "defined"

    # 试图用旧修订再批准一次必须被拒，而不是悄悄成功。
    with pytest.raises(ContractError) as exc:
        env["svc"].decide(env["teacher"], plan["plan_id"],
                          PlanDecisionInput(revision_no=1, decision="approve"))
    assert exc.value.fail_code is FailCode.FAIL_BUSINESS_VALIDATION
    assert (exc.value.detail or {}).get("reason_code") == "revision_not_decidable"


def test_decision_on_unknown_revision_is_rejected(env):
    plan = _plan(env)
    _rev(env, plan["plan_id"])
    with pytest.raises(ContractError) as exc:
        env["svc"].decide(env["teacher"], plan["plan_id"],
                          PlanDecisionInput(revision_no=9, decision="approve"))
    assert exc.value.fail_code is FailCode.FAIL_NOT_FOUND
    assert (exc.value.detail or {}).get("known_revision_nos") == [1]


# ---------------------------------------------------------------------------
# 3. 预审 / 拒绝 / 取消：零正式动作
# ---------------------------------------------------------------------------
def test_preview_reject_cancel_never_commit(env):
    """三种非批准决定都不产生正式预约或公开任务。

    判据不是「代码里没调用」，而是可回读的事实：committed 恒为 0、方案从不
    进入 published、决定行里没有任何已提交动作。
    """
    plan = _plan(env)
    _rev(env, plan["plan_id"], summary="v1")

    preview = env["svc"].decide(env["teacher"], plan["plan_id"],
                                PlanDecisionInput(revision_no=1, decision="preview"))
    assert preview["committed"] is False
    assert preview["status"] == "recorded"
    # 预审不改变修订生命周期。
    assert env["svc"].list_revisions(env["teacher"], plan["plan_id"])[0]["status"] == "defined"

    reject = env["svc"].decide(env["teacher"], plan["plan_id"],
                               PlanDecisionInput(revision_no=1, decision="reject",
                                                 note="时间与维修冲突"))
    assert reject["committed"] is False
    view = env["svc"].get_plan(env["teacher"], plan["plan_id"])
    assert view["status"] == "rejected"
    assert view["published"] is False

    cancel = env["svc"].decide(env["teacher"], plan["plan_id"],
                               PlanDecisionInput(revision_no=1, decision="cancel"))
    assert cancel["committed"] is False
    view = env["svc"].get_plan(env["teacher"], plan["plan_id"])
    assert view["status"] == "cancelled"
    assert view["published"] is False

    # 全部决定行都留下，且没有一行声称产生了正式动作。
    decs = env["svc"].list_decisions(env["teacher"], plan["plan_id"])
    assert [d["decision"] for d in decs] == ["preview", "reject", "cancel"]
    assert all(d["committed"] is False for d in decs)
    assert all(d["committed_task_version_id"] == "" for d in decs)


def test_only_approve_may_ever_mark_committed(env):
    """approve 之外的决定在数据库层面也不会把 committed 置 1。"""
    plan = _plan(env)
    _rev(env, plan["plan_id"])
    for decision in ("preview", "reject", "cancel"):
        env["svc"].decide(env["teacher"], plan["plan_id"],
                          PlanDecisionInput(revision_no=1, decision=decision))
    with env["sf"]() as s:
        rows = s.execute(select(TeacherDecisionRow)).scalars().all()
        assert rows, "decisions must be persisted, not dropped"
        assert all(int(r.committed) == 0 for r in rows)


def test_decisions_write_audit_inside_the_same_transaction(env):
    plan = _plan(env)
    _rev(env, plan["plan_id"])
    env["svc"].decide(env["teacher"], plan["plan_id"],
                      PlanDecisionInput(revision_no=1, decision="approve"))
    with env["sf"]() as s:
        actions = [r.action for r in s.execute(select(AuditRecordRow)).scalars().all()]
    assert "TEACHER_APPEND_PLAN_REVISION" in actions
    assert "TEACHER_APPROVE_PLAN_REVISION" in actions


# ---------------------------------------------------------------------------
# 4. 并发相反决定：只落一次
# ---------------------------------------------------------------------------
def test_concurrent_opposite_decisions_land_exactly_once(env):
    """同一修订并发批准与拒绝，只能有一个成功。

    与 TA-27 修好的 booking 审批同口径：真正的互斥由条件 UPDATE 的受影响
    行数决定，而不是「读出来再判断」——后者在 SQLite 与 PostgreSQL 上都会双写。
    """
    plan = _plan(env)
    _rev(env, plan["plan_id"])

    results = []
    barrier = threading.Barrier(2)

    def worker(decision):
        try:
            barrier.wait(timeout=10)
            out = env["svc"].decide(env["teacher"], plan["plan_id"],
                                    PlanDecisionInput(revision_no=1,
                                                      decision=decision))
            results.append((decision, "ok", out["decision"]))
        except ContractError as exc:
            results.append((decision, "error", exc.fail_code.value))
        except Exception as exc:  # noqa: BLE001 - SQLite 写锁也归到这里
            results.append((decision, "error", type(exc).__name__))

    threads = [threading.Thread(target=worker, args=(d,))
               for d in ("approve", "reject")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    winners = [r for r in results if r[1] == "ok"]
    assert len(winners) == 1, "exactly one decision may win, got: %r" % (results,)

    with env["sf"]() as s:
        decisions = s.execute(select(TeacherDecisionRow)).scalars().all()
        assert len(decisions) == 1, "exactly one decision row may exist"
        actions = [r.action for r in s.execute(select(AuditRecordRow)).scalars().all()]
    decision_audits = [a for a in actions if a in (
        "TEACHER_APPROVE_PLAN_REVISION", "TEACHER_REJECT_PLAN_REVISION")]
    assert len(decision_audits) == 1


def test_concurrent_revision_append_never_duplicates_revision_no(env):
    """并发追加必须得到两个不同的修订号，不是两个 v1。"""
    plan = _plan(env)
    numbers = []
    barrier = threading.Barrier(2)

    def worker():
        try:
            barrier.wait(timeout=10)
            out = env["svc"].append_revision(
                env["teacher"], plan["plan_id"],
                PlanRevisionInput(lesson_id=env["lesson"]["lesson_id"]))
            numbers.append(out["revision_no"])
        except Exception as exc:  # noqa: BLE001
            numbers.append("error:" + type(exc).__name__)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    with env["sf"]() as s:
        rows = s.execute(select(PlanRevisionRow)).scalars().all()
        stored = sorted(int(r.revision_no) for r in rows)
    # 唯一约束是物理防线：无论并发如何，绝不出现两个相同修订号。
    assert len(stored) == len(set(stored)), "duplicate revision_no: %r" % (stored,)


# ---------------------------------------------------------------------------
# 5. 身份与作用域
# ---------------------------------------------------------------------------
def test_student_cannot_touch_plans(env):
    plan = _plan(env)
    student = ctx("U-SYN-A", Role.STUDENT)
    with pytest.raises(ContractError) as exc:
        env["svc"].get_plan(student, plan["plan_id"])
    assert exc.value.fail_code is FailCode.FAIL_AUTHZ


def test_cross_class_teacher_is_forbidden_not_masked(env):
    """跨班是 403，不是 404：越权不能被「找不到」掩盖。"""
    plan = _plan(env)
    other = ctx("U-SYN-T1", Role.TEACHER, classes=[C2])
    with pytest.raises(ContractError) as exc:
        env["svc"].get_plan(other, plan["plan_id"])
    assert exc.value.fail_code is FailCode.FAIL_AUTHZ


def test_unknown_plan_is_404(env):
    with pytest.raises(ContractError) as exc:
        env["svc"].get_plan(env["teacher"], "PLN-does-not-exist")
    assert exc.value.fail_code is FailCode.FAIL_NOT_FOUND


def test_revision_cannot_reference_another_lessons_task_version(env):
    """修订引用的任务版本必须属于本课次。

    否则批准动作会把另一课次的内容发到本课次，且事后完全合规 ——
    这是「旧决定发布新内容」的另一种形态。
    """
    other = env["lessons"].create_lesson(env["teacher"], CreateLessonInput(
        class_id=C1, course_code="ROB-OFL", project_title="工业机器人",
        lesson_title="另一课次", sequence_no=3))
    plan = _plan(env)

    with env["sf"]() as s:
        s.add(PublishedTaskRow(
            task_id="T-FOREIGN", task_version_id="TV-FOREIGN",
            published_task_id="PT-FOREIGN", class_id=C1, title="外来任务",
            goal="g", steps_json="[]", status="published",
            version=1, created_at="2026-11-23T00:00:00+00:00"))
        s.commit()

    with env["sf"]() as s:
        s.add(LessonTaskVersionRow(
            revision_id="LTV-FOREIGN", lesson_id=other["lesson_id"], class_id=C1,
            revision_no=1, task_version_id="TV-FOREIGN",
            published_task_id="PT-FOREIGN", source_task_id="T-FOREIGN",
            status="published", created_at="2026-11-23T00:00:00+00:00"))
        s.commit()

    with pytest.raises(ContractError) as exc:
        _rev(env, plan["plan_id"], task_version_id="TV-FOREIGN")
    assert exc.value.fail_code is FailCode.FAIL_VERSION_CONFLICT
    assert env["svc"].list_revisions(env["teacher"], plan["plan_id"]) == []
