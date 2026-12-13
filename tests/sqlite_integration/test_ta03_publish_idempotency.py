# -*- coding: utf-8 -*-
"""TA-03：发布可靠性的三条复验条件（SQLite 可跑部分）。

对应 TA-02 独立验收的三个阻断项中不依赖真实 PG 的两个半：
  阻断 2  旧库升级（见 test_ta03_old_database_upgrade.py，本文件不重复）；
  阻断 3  幂等键的目标绑定、在途重试、换草稿/换课次/换入口。

阻断 1（同班两份草稿并发死锁）本质是并发问题，SQLite 无法复现；
它的证据在 tests/integration/test_ta03_publish_pg.py 与
scripts/ta03_publish_deadlock.py（已做变异验证）。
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
from src.persistence import init_db, make_engine, make_session_factory
from src.persistence.models import (
    AuditRecordRow, PublishOperationRow, PublishedTaskRow,
)
from src.shared.hashing import user_hash
from src.tasks.publish import PublishService
from src.teaching.lesson import LessonService


@pytest.fixture()
def env(tmp_path):
    url = "sqlite:///" + str(tmp_path / "ta03.db").replace(os.sep, "/")
    eng = make_engine(url)
    init_db(eng)
    return make_session_factory(eng)


def teacher(user="U-TA03-T1", classes=None):
    return TrustedContext.from_session(user, "teacher", "TEN-TA03",
                                       classes or ["C1-SYN"], "TRC", "REQ")


def make_lesson(les, title):
    return les.create_lesson(teacher(), CreateLessonInput(
        class_id="C1-SYN", course_code="ROB-OFL", project_title="proj",
        lesson_title=title, sequence_no=1))


def make_draft(pub, title, user="U-TA03-T1", cls="C1-SYN"):
    return pub.create_task(teacher(user), CreateTaskInput(
        class_id=cls, course_code="ROB-OFL", title=title, goal="g",
        steps=[TaskStepInput(title="check", detail="safety")]))


# ---------------------------------------------------------------------------
# 阻断 3-a：同一键用于**另一条草稿**必须被拒
# ---------------------------------------------------------------------------
def test_same_operation_key_cannot_publish_another_draft(env):
    """同一 operation_id 绑定一条草稿后，不能拿去发布另一条。"""
    pub = PublishService(env)
    d1 = make_draft(pub, "draft 1")
    d2 = make_draft(pub, "draft 2")

    pub.publish_task(teacher(), d1["task_id"], operation_id="OP-SAME")
    with pytest.raises(ContractError) as ei:
        pub.publish_task(teacher(), d2["task_id"], operation_id="OP-SAME")
    assert ei.value.fail_code is FailCode.FAIL_VERSION_CONFLICT

    with env() as s:
        # 第二条草稿必须仍是 draft：不得因复用键而被发布。
        row = s.execute(select(PublishedTaskRow).where(
            PublishedTaskRow.task_id == d2["task_id"])).scalars().first()
        assert (row.status or "") == "draft"
        # 成功发布审计只能有一条（d1 的那条）。
        audits = s.execute(select(AuditRecordRow).where(
            AuditRecordRow.action == "TEACHER_PUBLISH_TASK")).scalars().all()
        assert len(audits) == 1
        # 幂等键只绑定 d1。
        bound = s.execute(select(PublishOperationRow)).scalars().all()
        assert len(bound) == 1 and bound[0].task_id == d1["task_id"]


# ---------------------------------------------------------------------------
# 阻断 3-b：带课次的操作改走无课次入口，不得静默成功
# ---------------------------------------------------------------------------
def test_same_key_cannot_switch_from_lesson_to_no_lesson(env):
    """原带课次的键改走无课次入口 -> 明确冲突，不回空课次的成功回执。"""
    pub, les = PublishService(env), LessonService(env)
    lid = make_lesson(les, "L1")["lesson_id"]
    d = make_draft(pub, "draft")

    first = pub.publish_task(teacher(), d["task_id"],
                             operation_id="OP-MIX", lesson_id=lid)
    assert first["lesson_id"] == lid

    with pytest.raises(ContractError) as ei:
        pub.publish_task(teacher(), d["task_id"], operation_id="OP-MIX")
    assert ei.value.fail_code is FailCode.FAIL_VERSION_CONFLICT


def test_same_key_cannot_switch_lesson_target(env):
    """同一键换到另一个课次 -> 明确冲突。"""
    pub, les = PublishService(env), LessonService(env)
    la, lb = make_lesson(les, "LA"), make_lesson(les, "LB")
    d = make_draft(pub, "draft")

    pub.publish_task(teacher(), d["task_id"],
                     operation_id="OP-SWITCH", lesson_id=la["lesson_id"])
    with pytest.raises(ContractError) as ei:
        pub.publish_task(teacher(), d["task_id"],
                         operation_id="OP-SWITCH", lesson_id=lb["lesson_id"])
    assert ei.value.fail_code is FailCode.FAIL_VERSION_CONFLICT


def test_legacy_no_lesson_publish_still_replays(env):
    """历史无课次发布的合法重试必须保留（D01 契约）。"""
    pub = PublishService(env)
    d = make_draft(pub, "legacy")
    first = pub.publish_task(teacher(), d["task_id"], operation_id="OP-LEGACY")
    again = pub.publish_task(teacher(), d["task_id"], operation_id="OP-LEGACY")
    assert again["created"] is False
    assert again["task_version_id"] == first["task_version_id"]
    assert again["version"] == first["version"]
    assert again["lesson_id"] == "" and again["revision_no"] == 0


# ---------------------------------------------------------------------------
# 同轮收口：作者与发布人是两个身份
# ---------------------------------------------------------------------------
def test_author_is_preserved_while_receipt_names_publisher(env):
    """甲建草稿、乙发布：created_by 仍是甲，回执的发布人是乙。"""
    pub, les = PublishService(env), LessonService(env)
    drafter, publisher = "U-AUTHOR", "U-PUBLISHER"
    lid = make_lesson(les, "L")["lesson_id"]
    d = make_draft(pub, "draft", user=drafter)

    out = pub.publish_task(teacher(publisher), d["task_id"],
                           operation_id="OP-IDENT", lesson_id=lid)
    assert out["published_by_hash"] == user_hash(publisher)
    assert out["published_by_hash"] != user_hash(drafter)

    with env() as s:
        row = s.execute(select(PublishedTaskRow).where(
            PublishedTaskRow.task_id == d["task_id"])).scalars().first()
        assert row.created_by == drafter, "作者归属不得被发布人覆盖"
        assert row.tenant_id == "TEN-TA03"

    retry = pub.publish_task(teacher(publisher), d["task_id"],
                             operation_id="OP-IDENT", lesson_id=lid)
    assert retry["published_by_hash"] == out["published_by_hash"]


def test_receipt_replay_never_returns_author_as_publisher(env):
    """无课次重放同样不能用作者冒充发布人。"""
    pub = PublishService(env)
    drafter, publisher = "U-A2", "U-P2"
    d = make_draft(pub, "draft", user=drafter)
    out = pub.publish_task(teacher(publisher), d["task_id"],
                           operation_id="OP-A2P2")
    assert out["published_by_hash"] == user_hash(publisher)
    again = pub.publish_task(teacher(publisher), d["task_id"],
                             operation_id="OP-A2P2")
    assert again["published_by_hash"] == user_hash(publisher)
