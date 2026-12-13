# -*- coding: utf-8 -*-
"""TA-06: adoption provenance — a later adopt must never become the original target.

WHY THIS FILE EXISTS (and why TA-05's fixture missed it)
--------------------------------------------------------
TA-05 treated "revision.operation_id is empty" as proof of "written by the
original publish". Real TA-01 and TA-02 databases break that assumption:
*both* leave operation_id NULL on adopted revisions too, so the backfill bound
an original NO-LESSON publish to the lesson it was later adopted into.

TA-05's public fixture hand-filled OP-ADOPT on the adopted revision, which the
real versions never do. That is why the suite was green while the real path was
broken. This file therefore builds the shape the REAL code leaves behind, and
drives it through the real migration chain.

The provenance signal that actually works (verified on both real legacy files):

    original publish -> revision audit OP-LESSON-PUBLISH-*  (any action)
    TA-01 adoption   -> revision audit OP-LESSON-*         (borrowed action)
    TA-02 adoption   -> revision audit OP-LESSON-* + TEACHER_ADOPT_LEGACY_TASK
"""
from __future__ import annotations

import os
import sys

import pytest
from sqlalchemy import select

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.contracts import TrustedContext
from src.persistence import make_engine, make_session_factory
from src.persistence import migrate as MIG
from src.persistence.models import (
    AuditRecordRow, LessonTaskVersionRow, PublishOperationRow, PublishedTaskRow,
)
from src.tasks.publish import PublishService

AT = "2026-11-01T00:00:00+00:00"
TENANT = "TEN-SYN"
OP_PUBLISH = "TA04-OLD-LATER-ADOPTION"


def teacher(user="U-NEW-T"):
    return TrustedContext.from_session(user, "teacher", TENANT, ["C1-SYN"],
                                       "TRC", "REQ")


def _db(tmp_path, name):
    url = "sqlite:///" + str(tmp_path / name).replace(os.sep, "/")
    MIG.upgrade("core", url, "head")
    return url


def _legacy_shape(sf, *, adoption_style, adopt_action=None, adopt_op_prefix="OP-LESSON-"):
    """Write exactly what TA-01 / TA-02 leave behind.

    adoption_style: "ta01" | "ta02"
      ta01 -> adoption audit uses TEACHER_PUBLISH_LESSON_REVISION, operation
              OP-LESSON-*
      ta02 -> adoption audit uses TEACHER_ADOPT_LEGACY_TASK, operation OP-LESSON-*
    """
    task_id, tv, pt = "T-AD1", "TV-AD1", "PT-AD1"
    with sf() as s:
        s.add(PublishedTaskRow(
            task_id=task_id, task_version_id=tv, published_task_id=pt,
            class_id="C1-SYN", goal="g", title="t", steps_json="[]",
            material_refs_json="[]", version=3, status="published",
            created_by="U-OLD", tenant_id=TENANT, created_at=AT, published_at=AT))
        # 1) the ORIGINAL publish: NO lesson (that is the whole point)
        s.add(AuditRecordRow(record_id=task_id, operation_id=OP_PUBLISH,
                             actor_hash="hash12chars", action="TEACHER_PUBLISH_TASK",
                             trace_id="TRC", created_at=AT))
        # 2) a later adopt_legacy_task: new revision, lesson, operation_id NULL
        rev_id = "LTV-ADOPT1"
        s.add(LessonTaskVersionRow(
            revision_id=rev_id, lesson_id="LSN-ADOPTED", class_id="C1-SYN",
            revision_no=1, task_version_id=tv, published_task_id=pt,
            source_task_id=task_id, operation_id=None, status="published",
            published_by="U-ADOPTER", published_at=AT, created_at=AT))
        # 3) the revision audit row records provenance
        action = adopt_action or (
            "TEACHER_ADOPT_LEGACY_TASK" if adoption_style == "ta02"
            else "TEACHER_PUBLISH_LESSON_REVISION")
        s.add(AuditRecordRow(record_id=rev_id, operation_id=adopt_op_prefix + "abc123",
                             actor_hash="hash12chars", action=action,
                             trace_id="TRC", created_at=AT))
        s.commit()


def _assert_original_is_lessonless(url):
    eng = make_engine(url)
    try:
        sf = make_session_factory(eng)
        with sf() as s:
            b = s.execute(select(PublishOperationRow).where(
                PublishOperationRow.operation_id == OP_PUBLISH)).scalars().first()
        assert b is not None, "原发布必须有一行绑定"
        assert (b.target_lesson_id or "") == "", (
            "补登记不得被当作原发布目标，实际: %r" % (b.target_lesson_id,))
        assert b.resolution == "published"

        out = PublishService(sf).publish_task(
            teacher(), "T-AD1", operation_id=OP_PUBLISH)
        assert out["lesson_id"] == "", "原键重试必须回到无课次原回执"
        assert out["version"] == 3
    finally:
        eng.dispose()


@pytest.mark.parametrize("style", ["ta01", "ta02"])
def test_adoption_is_not_the_original_target(tmp_path, style):
    """TA-01 与 TA-02 两种补登记写法，都不得改写原发布目标。"""
    url = _db(tmp_path, "adopt_%s.db" % style)
    eng = make_engine(url)
    sf = make_session_factory(eng)
    _legacy_shape(sf, adoption_style=style)
    eng.dispose()

    # Re-run the backfill revisions exactly as an upgrade would.
    MIG.downgrade("core", url, "c4e9f6a81b32")
    MIG.upgrade("core", url)
    _assert_original_is_lessonless(url)


@pytest.mark.parametrize("style", ["ta01", "ta02"])
def test_already_migrated_database_is_corrected(tmp_path, style):
    """已经升到 f7b28c9e4a65、持有错误绑定的库，必须被后续迁移修正。"""
    url = _db(tmp_path, "correct_%s.db" % style)
    eng = make_engine(url)
    sf = make_session_factory(eng)
    _legacy_shape(sf, adoption_style=style)
    eng.dispose()

    MIG.downgrade("core", url, "c4e9f6a81b32")
    MIG.upgrade("core", url, "f7b28c9e4a65")   # the WRONG-binding state
    eng = make_engine(url)
    sf = make_session_factory(eng)
    with sf() as s:
        b = s.execute(select(PublishOperationRow).where(
            PublishOperationRow.operation_id == OP_PUBLISH)).scalars().first()
    wrong = (b.target_lesson_id or "")
    eng.dispose()

    MIG.upgrade("core", url)                   # the corrective migration
    assert wrong == "LSN-ADOPTED", (
        "前置条件：f7b28c9e4a65 应留下错误绑定，实际: %r" % (wrong,))
    _assert_original_is_lessonless(url)


def test_genuine_lesson_publish_still_binds_the_lesson(tmp_path):
    """真·带课次发布不能被"修正"成无课次（防过度纠正）。"""
    url = _db(tmp_path, "genuine.db")
    eng = make_engine(url)
    sf = make_session_factory(eng)
    task_id, tv, pt = "T-G1", "TV-G1", "PT-G1"
    with sf() as s:
        s.add(PublishedTaskRow(
            task_id=task_id, task_version_id=tv, published_task_id=pt,
            class_id="C1-SYN", goal="g", title="t", steps_json="[]",
            material_refs_json="[]", version=1, status="published",
            created_by="U-OLD", tenant_id=TENANT, created_at=AT, published_at=AT))
        s.add(AuditRecordRow(record_id=task_id, operation_id="OP-GENUINE",
                             actor_hash="hash12chars", action="TEACHER_PUBLISH_TASK",
                             trace_id="TRC", created_at=AT))
        s.add(LessonTaskVersionRow(
            revision_id="LTV-G1", lesson_id="LSN-G1", class_id="C1-SYN",
            revision_no=1, task_version_id=tv, published_task_id=pt,
            source_task_id=task_id, operation_id="OP-GENUINE",
            status="published", published_by="U-OLD",
            published_at=AT, created_at=AT))
        # 原发布自己的修订审计：OP-LESSON-PUBLISH-*
        s.add(AuditRecordRow(record_id="LTV-G1",
                             operation_id="OP-LESSON-PUBLISH-xyz",
                             actor_hash="hash12chars",
                             action="TEACHER_PUBLISH_LESSON_REVISION",
                             trace_id="TRC", created_at=AT))
        s.commit()
    eng.dispose()

    MIG.downgrade("core", url, "c4e9f6a81b32")
    MIG.upgrade("core", url)

    eng = make_engine(url)
    try:
        sf = make_session_factory(eng)
        with sf() as s:
            b = s.execute(select(PublishOperationRow).where(
                PublishOperationRow.operation_id == "OP-GENUINE")).scalars().first()
        assert (b.target_lesson_id or "") == "LSN-G1", (
            "真·带课次发布必须绑定到它的课次，实际: %r" % (b.target_lesson_id,))
        out = PublishService(sf).publish_task(
            teacher(), "T-G1", operation_id="OP-GENUINE", lesson_id="LSN-G1")
        assert out["lesson_id"] == "LSN-G1"
        assert out["revision_no"] == 1
    finally:
        eng.dispose()
