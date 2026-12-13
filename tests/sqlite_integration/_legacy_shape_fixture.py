# -*- coding: utf-8 -*-
"""TA-08: build legacy publish fixtures with the REAL old shapes, not by hand.

WHY THIS EXISTS
---------------
TA-05 hand-wrote an "adopted revision" and gave it operation_id="OP-ADOPT".
The real TA-01/TA-02 code never writes that, so the fixture passed while the
true path was broken. The reviewer used a snapshot of the old sources instead,
which is exactly why they caught what our tests missed.

THE THREE HISTORIC SHAPES (measured on the reviewer real databases)
-------------------------------------------------------------------
  A. original publish WITH a lesson
       revision.operation_id = <key> (TA-02) or NULL (TA-01)
       revision audit op     = OP-LESSON-PUBLISH-*
  B. original publish WITHOUT a lesson  -> no revision at all
  C. later adopt_legacy_task on B       -> new revision over the SAME
       task_version_id, operation_id = NULL, audit op = OP-LESSON-*
         TA-01: action PUBLISH_LESSON_REVISION (borrowed)
         TA-02: action ADOPT_LEGACY_TASK     (dedicated)

Shape C is what broke TA-05/TA-06: identical to A on every column except the
audit operation prefix.
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from sqlalchemy import select

from src.persistence.models import (
    AuditRecordRow, LessonTaskVersionRow, PublishedTaskRow,
)

ACTION_PUBLISH = "TEACHER_PUBLISH_TASK"
ACTION_REVISION = "TEACHER_PUBLISH_LESSON_REVISION"
ACTION_ADOPT = "TEACHER_ADOPT_LEGACY_TASK"

AT = "2026-11-01T00:00:00+00:00"
HASH = "3277a6c47684"


def build_legacy(sf, style="ta02"):
    """按旧代码的形状写入三类记录，返回可断言的标识。"""
    assert style in ("ta01", "ta02")
    suffix = style.upper()
    out = {}
    with sf() as s:
        s.add(PublishedTaskRow(
            task_id="T-LEG-A", task_version_id="TV-LEG-A",
            published_task_id="PT-LEG-A", class_id="C1-SYN", goal="g",
            title="legacy lesson publish", steps_json="[]",
            material_refs_json="[]", version=1, status="published",
            created_by="U-OLD-T1", tenant_id="TEN", created_at=AT,
            published_at=AT))
        s.add(AuditRecordRow(record_id="T-LEG-A",
                             operation_id="TA03-OLD-LESSON-" + suffix,
                             actor_hash=HASH, action=ACTION_PUBLISH,
                             trace_id="TRC", created_at=AT))
        s.add(LessonTaskVersionRow(
            revision_id="LTV-LEG-A", lesson_id="LSN-LEG-A",
            class_id="C1-SYN", revision_no=1, task_version_id="TV-LEG-A",
            published_task_id="PT-LEG-A", source_task_id="T-LEG-A",
            operation_id=(None if style == "ta01" else "TA03-OLD-LESSON-" + suffix),
            status="published", published_by="U-OLD-T1",
            published_at=AT, created_at=AT))
        s.add(AuditRecordRow(record_id="LTV-LEG-A",
                             operation_id="OP-LESSON-PUBLISH-" + suffix.lower(),
                             actor_hash=HASH, action=ACTION_REVISION,
                             trace_id="TRC", created_at=AT))
        s.add(PublishedTaskRow(
            task_id="T-LEG-B", task_version_id="TV-LEG-B",
            published_task_id="PT-LEG-B", class_id="C1-SYN", goal="g",
            title="legacy standalone publish", steps_json="[]",
            material_refs_json="[]", version=2, status="published",
            created_by="U-OLD-T1", tenant_id="TEN", created_at=AT,
            published_at=AT))
        s.add(AuditRecordRow(record_id="T-LEG-B",
                             operation_id="TA04-OLD-ADOPTED-" + suffix,
                             actor_hash=HASH, action=ACTION_PUBLISH,
                             trace_id="TRC", created_at=AT))
        s.add(LessonTaskVersionRow(
            revision_id="LTV-LEG-C", lesson_id="LSN-LEG-C",
            class_id="C1-SYN", revision_no=1, task_version_id="TV-LEG-B",
            published_task_id="PT-LEG-B", source_task_id="T-LEG-B",
            operation_id=None, status="published", published_by="U-OLD-T1",
            published_at=AT, created_at=AT))
        s.add(AuditRecordRow(
            record_id="LTV-LEG-C",
            operation_id="OP-LESSON-" + suffix.lower(),
            actor_hash=HASH,
            action=(ACTION_ADOPT if style == "ta02" else ACTION_REVISION),
            trace_id="TRC", created_at=AT))
        s.commit()
        out["lesson"] = {"task_id": "T-LEG-A", "tv": "TV-LEG-A",
                         "op": "TA03-OLD-LESSON-" + suffix,
                         "lesson_id": "LSN-LEG-A"}
        out["standalone"] = {"task_id": "T-LEG-B", "tv": "TV-LEG-B",
                             "op": "TA04-OLD-ADOPTED-" + suffix}
        out["adopted"] = {"lesson_id": "LSN-LEG-C"}
    return out


def assert_matches_real_shape(sf):
    """断言夹具与真实旧库形状一致，防止再次「比真实更整齐」。"""
    with sf() as s:
        revs = s.execute(select(LessonTaskVersionRow)).scalars().all()
        adopted = [r for r in revs if r.revision_id == "LTV-LEG-C"]
        assert len(adopted) == 1
        assert adopted[0].operation_id is None, (
            "真实旧代码的补登记修订 operation_id 为 NULL；"
            "给它填值会让测试绕过真实缺陷分支")
