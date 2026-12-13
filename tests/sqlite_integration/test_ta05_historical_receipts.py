# -*- coding: utf-8 -*-
"""TA-05: historical receipts must survive an upgrade unchanged.

Measured defects on real pre-upgrade databases (reviewer evidence), all now
covered here:

  P1-A1  TA-01 published WITH a lesson, but TA-01 revisions carry no
         operation_id. After upgrade the replay lost lesson_id and revision_no.
  P1-A2  The receipt rendered sha256(\'\')[:12] because the backfill stored an
         empty publisher. It must present the ORIGINAL audit hash instead.
  P1-A3  A later adopt_legacy_task re-pointed the ORIGINAL no-lesson publish at
         the adopted lesson, so replaying it became a version conflict.
  P1-B   An ambiguous key was left unbound, which made it look unused, so it
         could be spent a THIRD time (success audits 2 -> 3).
"""
from __future__ import annotations

import os
import sys

import pytest
from sqlalchemy import select

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.contracts import ContractError, FailCode, TrustedContext
from src.persistence import make_engine, make_session_factory
from src.persistence import migrate as MIG
from src.persistence.models import (
    AuditRecordRow, LessonTaskVersionRow, PublishOperationRow, PublishedTaskRow,
)
from src.shared.hashing import user_hash
from src.tasks.publish import PublishService

ACTION_PUBLISH = "TEACHER_PUBLISH_TASK"
AT = "2026-11-01T00:00:00+00:00"


def teacher(user="U-NEW-T"):
    return TrustedContext.from_session(user, "teacher", "TEN", ["C1-SYN"], "TRC", "REQ")


def _db(tmp_path, name):
    url = "sqlite:///" + str(tmp_path / name).replace(os.sep, "/")
    MIG.upgrade("core", url, "head")
    return url


def _seed(sf, *, task_id, tv, pt, op, lesson="", rev_op=None,
          actor="U-OLD-T", class_id="C1-SYN", status="published"):
    """Write exactly what a pre-upgrade publish left behind."""
    with sf() as s:
        s.add(PublishedTaskRow(
            task_id=task_id, task_version_id=tv, published_task_id=pt,
            class_id=class_id, goal="g", title="t", steps_json="[]",
            material_refs_json="[]", version=1, status=status,
            created_by=actor, tenant_id="TEN", created_at=AT, published_at=AT))
        s.add(AuditRecordRow(record_id=task_id, operation_id=op,
                             actor_hash=user_hash(actor), action=ACTION_PUBLISH,
                             trace_id="TRC", created_at=AT))
        if lesson:
            rev_id = "LTV-" + task_id + lesson
            s.add(LessonTaskVersionRow(
                revision_id=rev_id, lesson_id=lesson,
                class_id=class_id, revision_no=1, task_version_id=tv,
                published_task_id=pt, source_task_id=task_id,
                operation_id=rev_op, status="published", published_by=actor,
                published_at=AT, created_at=AT))
            # 真实旧版会给每条修订写一条审计（record_id = revision_id）。
            # 没有它，回填无从判断这条修订是原发布还是补登记。
            s.add(AuditRecordRow(
                record_id=rev_id,
                operation_id="OP-LESSON-PUBLISH-" + task_id,
                actor_hash=user_hash(actor),
                action="TEACHER_PUBLISH_LESSON_REVISION",
                trace_id="TRC", created_at=AT))
        s.commit()


def _upgrade_again(url):
    """Re-run the backfill revisions, exactly as an upgrade would."""
    MIG.downgrade("core", url, "c4e9f6a81b32")
    MIG.upgrade("core", url)


# ---------------------------------------------------------------------------
# P1-A1 / P1-A2: TA-01 receipt keeps lesson, revision and publisher
# ---------------------------------------------------------------------------
def test_ta01_lesson_receipt_keeps_lesson_and_revision(tmp_path):
    """TA-01 写修订时还没有 operation_id，回执仍须还原课次与修订号。"""
    url = _db(tmp_path, "a1.db")
    eng = make_engine(url)
    sf = make_session_factory(eng)
    _seed(sf, task_id="T-A1", tv="TV-A1", pt="PT-A1", op="OP-A1",
          lesson="LSN-A1", rev_op=None)      # TA-01: no operation_id on revision
    eng.dispose()

    _upgrade_again(url)

    eng = make_engine(url)
    sf2 = make_session_factory(eng)
    try:
        out = PublishService(sf2).publish_task(
            teacher(), "T-A1", operation_id="OP-A1", lesson_id="LSN-A1")
        assert out["lesson_id"] == "LSN-A1", "历史带课次回执不得丢失课次"
        assert out["revision_no"] == 1, "历史带课次回执不得丢失修订号"
        assert out["task_version_id"] == "TV-A1"
    finally:
        eng.dispose()


def test_historical_receipt_reports_original_publisher_hash(tmp_path):
    """发布者必须呈现当年审计里的那个哈希，而不是 sha256(空串)。"""
    url = _db(tmp_path, "a2.db")
    eng = make_engine(url)
    sf = make_session_factory(eng)
    # 无课次的历史发布：没有修订行可借，发布者只能来自审计哈希。
    _seed(sf, task_id="T-A2", tv="TV-A2", pt="PT-A2", op="OP-A2")
    eng.dispose()

    _upgrade_again(url)

    eng = make_engine(url)
    sf2 = make_session_factory(eng)
    try:
        out = PublishService(sf2).publish_task(
            teacher(), "T-A2", operation_id="OP-A2")
        expected = user_hash("U-OLD-T")
        assert out["published_by_hash"] == expected, (
            "回执应呈现原始审计哈希，实际: %r" % (out["published_by_hash"],))
        assert out["published_by_hash"] != user_hash(""), (
            "不得用空 id 现算一个假哈希")
    finally:
        eng.dispose()


# ---------------------------------------------------------------------------
# P1-A3: later adoption must not rewrite the original target
# ---------------------------------------------------------------------------
def test_adoption_does_not_rebind_original_lessonless_publish(tmp_path):
    """先无课次发布、后被 adopt 到某课次：原键的原目标必须仍是"无课次"。"""
    url = _db(tmp_path, "a3.db")
    eng = make_engine(url)
    sf = make_session_factory(eng)
    _seed(sf, task_id="T-A3", tv="TV-A3", pt="PT-A3", op="OP-A3")
    # 后来补登记：**只新增一条修订**（adopt_legacy_task 就是这么做的），
    # 同一 source task、同一 task_version，但属于另一个操作键。
    with sf() as s:
        s.add(LessonTaskVersionRow(
            revision_id="LTV-ADOPT-A3", lesson_id="LSN-ADOPTED",
            class_id="C1-SYN", revision_no=1, task_version_id="TV-A3",
            published_task_id="PT-A3", source_task_id="T-A3",
            operation_id="OP-ADOPT", status="published",
            published_by="U-ADOPTER", published_at=AT, created_at=AT))
        s.commit()
    eng.dispose()

    _upgrade_again(url)

    eng = make_engine(url)
    sf2 = make_session_factory(eng)
    try:
        with sf2() as s:
            b = s.execute(select(PublishOperationRow).where(
                PublishOperationRow.operation_id == "OP-A3")).scalars().first()
        assert b is not None
        assert (b.target_lesson_id or "") == "", (
            "补登记不得被当作原发布目标，实际: %r" % (b.target_lesson_id,))

        out = PublishService(sf2).publish_task(
            teacher(), "T-A3", operation_id="OP-A3")
        assert out["lesson_id"] == "", "原无课次回执必须仍是无课次"
    finally:
        eng.dispose()


# ---------------------------------------------------------------------------
# P1-B: ambiguous keys are quarantined, not merely unbound
# ---------------------------------------------------------------------------
def test_ambiguous_key_is_recorded_as_pending(tmp_path):
    """歧义键必须显式登记为待处理，而不是看起来"从没用过"。"""
    url = _db(tmp_path, "b1.db")
    eng = make_engine(url)
    sf = make_session_factory(eng)
    _seed(sf, task_id="T-B1", tv="TV-B1", pt="PT-B1", op="OP-AMB")
    _seed(sf, task_id="T-B2", tv="TV-B2", pt="PT-B2", op="OP-AMB")
    eng.dispose()

    _upgrade_again(url)

    eng = make_engine(url)
    sf2 = make_session_factory(eng)
    try:
        with sf2() as s:
            b = s.execute(select(PublishOperationRow).where(
                PublishOperationRow.operation_id == "OP-AMB")).scalars().first()
        assert b is not None, "歧义键必须有一行登记"
        assert b.resolution == "pending_review"
        assert (b.target_lesson_id or "") == "", "不得伪造目标"
    finally:
        eng.dispose()


def test_ambiguous_key_cannot_publish_a_third_time(tmp_path):
    """歧义键被再次使用时必须明确拒绝，且不产生任何新写入。"""
    url = _db(tmp_path, "b2.db")
    eng = make_engine(url)
    sf = make_session_factory(eng)
    _seed(sf, task_id="T-B3", tv="TV-B3", pt="PT-B3", op="OP-AMB2")
    _seed(sf, task_id="T-B4", tv="TV-B4", pt="PT-B4", op="OP-AMB2")
    with sf() as s:
        s.add(PublishedTaskRow(
            task_id="T-B5", task_version_id="TV-DRAFT-T-B5",
            published_task_id="PT-DRAFT-T-B5", class_id="C1-SYN", goal="g",
            title="t", steps_json="[]", material_refs_json="[]", version=0,
            status="draft", created_by="U-NEW-T", tenant_id="TEN",
            created_at=AT))
        s.commit()
    eng.dispose()

    _upgrade_again(url)

    eng = make_engine(url)
    sf2 = make_session_factory(eng)
    try:
        with sf2() as s:
            audits_before = len(s.execute(select(AuditRecordRow)).scalars().all())
        with pytest.raises(ContractError) as ei:
            PublishService(sf2).publish_task(
                teacher(), "T-B5", operation_id="OP-AMB2")
        assert ei.value.fail_code is FailCode.FAIL_VERSION_CONFLICT

        with sf2() as s:
            audits_after = len(s.execute(select(AuditRecordRow)).scalars().all())
            row = s.execute(select(PublishedTaskRow).where(
                PublishedTaskRow.task_id == "T-B5")).scalars().first()
            revs = len(s.execute(select(LessonTaskVersionRow)).scalars().all())
        assert audits_after == audits_before, "歧义键不得产生第三条成功审计"
        assert (row.status or "") == "draft", "草稿不得被发布"
        assert revs == 0, "不得产生正式修订"
    finally:
        eng.dispose()


# ---------------------------------------------------------------------------
# 非阻断收口：失败路径必须立即归还外部连接
# ---------------------------------------------------------------------------
def test_failed_publish_releases_the_connection(tmp_path):
    """发布失败后连接必须立刻回到池里，而不是等 GC。"""
    from src.contracts import CreateLessonInput, CreateTaskInput, TaskStepInput
    from src.persistence import init_db
    from src.teaching.lesson import LessonService

    url = "sqlite:///" + str(tmp_path / "pool.db").replace(os.sep, "/")
    eng = make_engine(url)
    init_db(eng)
    sf = make_session_factory(eng)
    svc, les = PublishService(sf), LessonService(sf)
    lid = les.create_lesson(teacher(), CreateLessonInput(
        class_id="C1-SYN", course_code="R", project_title="p",
        lesson_title="L", sequence_no=1))["lesson_id"]
    d = svc.create_task(teacher(), CreateTaskInput(
        class_id="C1-SYN", course_code="R", title="a", goal="g",
        steps=[TaskStepInput(title="s")]))
    try:
        svc.publish_task(teacher(), d["task_id"], lesson_id=lid)
        assert eng.pool.checkedout() == 0

        with pytest.raises(ContractError):
            svc.publish_task(teacher(), "T-DOES-NOT-EXIST", lesson_id=lid)
        assert eng.pool.checkedout() == 0, (
            "失败路径不得留下借出连接：池会随发布次数耗尽")
    finally:
        eng.dispose()
