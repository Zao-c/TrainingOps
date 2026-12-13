# -*- coding: utf-8 -*-
"""TA-09: 学生读侧接入课次 —— WP01 的最后一块。

WP01 的验收条件写着「学生只可读取本班已发布版本」。此前课次层虽然建好了，
但学生读路径仍只看 `published_tasks.version` 最大值，课次这一层没被用上。

本文件固定接入后的行为，同时固定**兼容**边界：

  1. 有生效课次修订 -> 学生拿到该修订对应的任务；
  2. 没有课次修订（历史任务） -> 完全退回原逻辑，行为逐字节不变；
  3. 跨班 -> 仍然 403（D5 契约，绝不因为新分支退化成 404）；
  4. 草稿 -> 仍然不可见。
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
from src.persistence import init_db, make_engine, make_session_factory, seed_synthetic_p01
from src.persistence.repository import TrainingRepository
from src.persistence.seed import SYN
from src.tasks.publish import PublishService
from src.teaching.lesson import LessonService


def teacher():
    return TrustedContext.from_session(SYN["teacher"], "teacher", SYN["tenant"],
                                       [SYN["class_1"]], "TRC-T", "REQ-T")


def student(class_ids=None, user=None):
    return TrustedContext.from_session(
        user or SYN["student_a"], "student", SYN["tenant"],
        class_ids or [SYN["class_1"]], "TRC-S", "REQ-S")


@pytest.fixture()
def env(tmp_path):
    url = "sqlite:///" + str(tmp_path / "read.db").replace(os.sep, "/")
    eng = make_engine(url)
    init_db(eng, seed_synthetic_p01)
    sf = make_session_factory(eng)
    yield sf, TrainingRepository(sf), PublishService(sf), LessonService(sf)
    eng.dispose()


def _publish_into(sf, lid, title, op):
    pub = PublishService(sf)
    d = pub.create_task(teacher(), CreateTaskInput(
        class_id=SYN["class_1"], course_code="ROB-OFL", title=title, goal="g",
        steps=[TaskStepInput(title="s")]))
    return pub.publish_task(teacher(), d["task_id"], lesson_id=lid,
                            operation_id=op)


def test_student_gets_the_lesson_current_revision(env):
    """有课次修订时，学生拿到该修订对应的任务 —— 即使它的 version 更小。

    为什么必须制造 version 与修订号"不一致"：如果 v2 恰好也是 version 最大，
    "取课次当前修订"与"取 version 最大"结果相同，测试**无法区分**两条规则。
    这里让课次先发 v1（version 较大），再发 v2（version 较小），两条规则就
    会给出不同答案。
    """
    sf, repo, _pub, les = env
    lid = les.create_lesson(teacher(), CreateLessonInput(
        class_id=SYN["class_1"], course_code="ROB-OFL",
        project_title="p", lesson_title="L", sequence_no=1))["lesson_id"]

    # v1：课次第一版，version 会被分配成较大值
    v1 = _publish_into(sf, lid, "v1", "OP-R1")
    # v2：课次第二版（当前生效）
    v2 = _publish_into(sf, lid, "v2", "OP-R2")
    assert v2["revision_no"] == 2

    # 人为把 v2 的 version 改小，使"version 最大"指向 v1、而"课次当前修订"指向 v2
    from src.persistence.models import PublishedTaskRow
    with sf() as s:
        r2 = s.execute(select(PublishedTaskRow).where(
            PublishedTaskRow.task_version_id == v2["task_version_id"])).scalars().first()
        r2.version = 0          # 比 v1 和种子行都小
        s.commit()

    out = repo.get_lesson_task(student())
    assert out.task_version_id == v2["task_version_id"], (
        "必须按**课次当前修订**取到 v2，而不是按 version 最大取到 v1；"
        "实际: %s" % out.task_version_id)

def test_historical_task_without_lesson_is_unchanged(env):
    """没有课次修订的历史任务：行为必须与接入前一致。"""
    sf, repo, _pub, _les = env
    out = repo.get_lesson_task(student())
    assert out.task_version_id == SYN["task_version"], (
        "历史任务（种子 TV-SYN-001）必须仍走原路径")


def test_cross_class_still_403_after_wiring(env):
    """接入新分支后，跨班仍必须是 403，不得退化成 404。"""
    sf, repo, _pub, les = env
    lid = les.create_lesson(teacher(), CreateLessonInput(
        class_id=SYN["class_1"], course_code="ROB-OFL",
        project_title="p", lesson_title="L", sequence_no=1))["lesson_id"]
    v1 = _publish_into(sf, lid, "v1", "OP-X1")

    outsider = TrustedContext.from_session(
        SYN["student_b"], "student", SYN["tenant"], [SYN["class_2"]], "T", "R")
    with pytest.raises(ContractError) as ei:
        repo.get_lesson_task(outsider, v1["published_task_id"])
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ


def test_draft_is_still_invisible_to_student(env):
    """草稿仍然不可见（第零段隔离不能被新分支绕过）。"""
    sf, repo, pub, les = env
    lid = les.create_lesson(teacher(), CreateLessonInput(
        class_id=SYN["class_1"], course_code="ROB-OFL",
        project_title="p", lesson_title="L", sequence_no=1))["lesson_id"]
    draft = pub.create_task(teacher(), CreateTaskInput(
        class_id=SYN["class_1"], course_code="ROB-OFL", title="draft", goal="g",
        steps=[TaskStepInput(title="s")]))

    out = repo.get_lesson_task(student())
    assert out.task_version_id != draft["task_version_id"]
