# -*- coding: utf-8 -*-
"""TA-08: 钉住 PUBLISH-STATE.md 第七节列出的「未定义组合」的当前行为。

这些格子在代码里没有显式分支，属于潜在缺陷。先写测试把**当前行为**固定下来，
修好后再把断言改成**期望行为** —— 这样矩阵与代码始终可对照，不会出现
「文档写的和代码做的不是一回事」。

对应文档：docs/teaching-agent-mvp/PUBLISH-STATE.md 第七节。
"""
from __future__ import annotations

import os
import sys

import pytest
from sqlalchemy import select

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.contracts import (
    ContractError, CreateLessonInput, CreateTaskInput, FailCode, TaskStepInput,
    TrustedContext,
)
from src.persistence import make_engine, make_session_factory
from src.persistence import migrate as MIG
from src.persistence.models import LessonTaskVersionRow, PublishOperationRow
from src.tasks.publish import PublishService
from src.teaching.lesson import LessonService


def teacher(user="U-UX"):
    return TrustedContext.from_session(user, "teacher", "TEN", ["C1-SYN"],
                                       "TRC", "REQ")


@pytest.fixture()
def env(tmp_path):
    url = "sqlite:///" + str(tmp_path / "u.db").replace(os.sep, "/")
    MIG.upgrade("core", url)
    eng = make_engine(url)
    yield make_session_factory(eng)
    eng.dispose()


def _publish_with_lesson(sf, op="OP-U"):
    pub, les = PublishService(sf), LessonService(sf)
    lid = les.create_lesson(teacher(), CreateLessonInput(
        class_id="C1-SYN", course_code="R", project_title="p",
        lesson_title="L", sequence_no=1))["lesson_id"]
    d = pub.create_task(teacher(), CreateTaskInput(
        class_id="C1-SYN", course_code="R", title="t", goal="g",
        steps=[TaskStepInput(title="s")]))
    out = pub.publish_task(teacher(), d["task_id"], lesson_id=lid, operation_id=op)
    return pub, lid, d, out


def test_U3_unknown_resolution_is_rejected(env):
    """U3：绑定行的 resolution 若是未知值，必须**拒绝**。

    TA-08 记录的是当时行为（被当作正常放行）。TA-09 改成白名单后，此用例
    断言期望行为：只允许 `published` 继续，其余一律 FAIL_VERSION_CONFLICT。
    """
    sf = env
    pub, lid, d, _ = _publish_with_lesson(sf, op="OP-U3")
    with sf() as s:
        b = s.execute(select(PublishOperationRow).where(
            PublishOperationRow.operation_id == "OP-U3")).scalars().first()
        b.resolution = "garbage_state"
        s.commit()

    with pytest.raises(ContractError) as ei:
        pub.publish_task(teacher(), d["task_id"], lesson_id=lid,
                         operation_id="OP-U3")
    assert ei.value.fail_code is FailCode.FAIL_VERSION_CONFLICT
    assert "unrecognised resolution" in str(ei.value)

def test_U5_revision_unique_makes_stale_receipt_unreachable(env):
    """U5 复核：`task_version_id` 唯一 -> 回执不可能指向"另一条"过期修订。

    TA-08 曾把 U5 记为中风险（回执可指向已被取代的修订）。TA-09 复核发现：
    回执取修订时总会带上 `bound.task_version_id`，而该列在修订表上有 UNIQUE，
    因此最多命中一条 —— 「指向过期修订」在正常数据下不可达。

    本用例固定这个事实：同一版本的修订不可能有两条，所以真正的风险不在回执，
    而在**学生读侧按课次取当前版本**（另有专门切片）。
    """
    sf = env
    pub, lid, d1, v1 = _publish_with_lesson(sf, op="OP-U5V1")
    d2 = pub.create_task(teacher(), CreateTaskInput(
        class_id="C1-SYN", course_code="R", title="v2", goal="g",
        steps=[TaskStepInput(title="s")]))
    v2 = pub.publish_task(teacher(), d2["task_id"], lesson_id=lid,
                          operation_id="OP-U5V2")
    assert v2["revision_no"] == 2

    # 同一 task_version_id 只能有一条修订（表约束保证）
    with sf() as s:
        same = s.execute(select(LessonTaskVersionRow).where(
            LessonTaskVersionRow.task_version_id == v1["task_version_id"]
        )).scalars().all()
    assert len(same) == 1, "task_version_id 在修订表上必须唯一"

    # 重放 v1 的原操作：回执稳定指向 v1，不因课次已有 v2 而漂移
    out = pub.publish_task(teacher(), d1["task_id"], lesson_id=lid,
                           operation_id="OP-U5V1")
    assert out["revision_no"] == v1["revision_no"]
    assert out["task_version_id"] == v1["task_version_id"]

def test_matrix_draft_with_pending_review_is_rejected(env):
    """主矩阵：draft + 同键 pending_review -> 必须拒绝（要求换键）。"""
    sf = env
    pub, les = PublishService(sf), LessonService(sf)
    lid = les.create_lesson(teacher(), CreateLessonInput(
        class_id="C1-SYN", course_code="R", project_title="p",
        lesson_title="L", sequence_no=1))["lesson_id"]
    d = pub.create_task(teacher(), CreateTaskInput(
        class_id="C1-SYN", course_code="R", title="t", goal="g",
        steps=[TaskStepInput(title="s")]))

    # 人为放一条 pending_review 绑定（模拟歧义键回填后的状态）
    from src.persistence.models import PublishOperationRow
    with sf() as s:
        s.add(PublishOperationRow(
            operation_id="OP-PENDING", task_id=d["task_id"],
            target_lesson_id="", class_id="C1-SYN",
            status="published", published_by="", published_by_hash="",
            task_version_id="", created_at="2026-11-01T00:00:00+00:00",
            resolution="pending_review"))
        s.commit()

    with pytest.raises(ContractError) as ei:
        pub.publish_task(teacher(), d["task_id"], operation_id="OP-PENDING",
                         lesson_id=lid)
    assert "pending_review" in str(ei.value) or "cannot be reused" in str(ei.value)