# -*- coding: utf-8 -*-
"""TA-02 / WP01-B：发布一致性修复的公开回归。

为什么需要这个文件
------------------
TA-01 的 22 项测试全部通过，但独立验收用更刁钻的时序证明发布路径仍有缺陷：
同一草稿跨课次并发发布会产生**无正文修订**，重试回执丢失课次信息。因此这里的
用例不是"再测一遍正常路径"，而是把**失败时序**钉成可判定的断言。

三条被测不变量
--------------
1. **一份草稿只完成一次发布**（并发下也一样），且落败方不留下修订或成功审计；
2. **每条正式修订都能回读正文**（task_version_id 必须在 published_tasks 里存在）；
3. **重试返回同一份回执**：课次、修订号、版本逐字段一致；越权或换目标的重试
   都不得拿到成功回执。

关于并发测试的诚实说明
----------------------
SQLite 的写事务本身串行，因此 SQLite 上**无法**真正制造出交错。本文件用两个
PublishService 实例 + 显式栅栏尽量逼近，但它证明的是"串行化后结论正确"，
不是"并发下互斥"。真实并发证据由 tests/integration/test_ta02_publish_pg.py
在真实 PostgreSQL 上给出（需 DSN，否则跳过）。
"""
from __future__ import annotations

import os
import sys
import threading

import pytest
from sqlalchemy import select

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.contracts import (
    ContractError, CreateLessonInput, CreateTaskInput, FailCode, TaskStepInput,
    TrustedContext,
)
from src.persistence import init_db, make_engine, make_session_factory, seed_synthetic_p01
from src.persistence.models import (
    AuditRecordRow, LessonTaskVersionRow, PublishedTaskRow,
)
from src.persistence.seed import SYN
from src.shared.hashing import user_hash
from src.tasks.publish import ACTION_PUBLISH, PublishService
from src.teaching.lesson import LessonService

ACTION_PUBLISH_REVISION = "TEACHER_PUBLISH_LESSON_REVISION"


@pytest.fixture()
def env(tmp_path):
    url = "sqlite:///" + str(tmp_path / "ta02.db").replace(os.sep, "/")
    eng = make_engine(url)
    init_db(eng, seed_synthetic_p01)
    return make_session_factory(eng)


def teacher(user=None, classes=None):
    return TrustedContext.from_session(
        user or SYN["teacher"], "teacher", SYN["tenant"],
        classes or [SYN["class_1"]], "TRC-T", "REQ-T")


def make_lesson(svc, title, class_id=None):
    return svc.create_lesson(teacher(), CreateLessonInput(
        class_id=class_id or SYN["class_1"], course_code="ROB-OFL",
        project_title="工业机器人操作与编程", lesson_title=title, sequence_no=1))


def make_draft(pub, title="搬运训练", class_id=None, user=None):
    return pub.create_task(teacher(user=user), CreateTaskInput(
        class_id=class_id or SYN["class_1"], course_code="ROB-OFL",
        title=title, goal="完成搬运训练",
        steps=[TaskStepInput(title="检查工位", detail="确认安全防护")]))


def revisions(sf):
    with sf() as s:
        return s.execute(select(LessonTaskVersionRow)).scalars().all()


def content_of(sf, task_version_id):
    with sf() as s:
        return s.execute(select(PublishedTaskRow).where(
            PublishedTaskRow.task_version_id == task_version_id)).scalars().first()


def audits(sf, action):
    with sf() as s:
        return s.execute(select(AuditRecordRow).where(
            AuditRecordRow.action == action)).scalars().all()


# ---------------------------------------------------------------------------
# 1. 同一草稿只能发布一次（顺序 + 逼近并发）
# ---------------------------------------------------------------------------
def test_same_draft_cannot_be_published_twice_sequentially(env):
    """同一草稿发布到 A 课次后，再发布到 B 课次必须被拒，且不留第二个修订。"""
    pub, les = PublishService(env), LessonService(env)
    la, lb = make_lesson(les, "A课"), make_lesson(les, "B课")
    d = make_draft(pub)

    first = pub.publish_task(teacher(), d["task_id"], lesson_id=la["lesson_id"])
    assert first["revision_no"] == 1

    with pytest.raises(ContractError) as ei:
        pub.publish_task(teacher(), d["task_id"], lesson_id=lb["lesson_id"])
    assert ei.value.fail_code is FailCode.FAIL_VERSION_CONFLICT

    revs = revisions(env)
    assert len(revs) == 1, "落败方不得留下修订"
    assert revs[0].lesson_id == la["lesson_id"]
    assert content_of(env, revs[0].task_version_id) is not None
    assert len(audits(env, ACTION_PUBLISH)) == 1
    assert len(audits(env, ACTION_PUBLISH_REVISION)) == 1


def test_concurrent_publish_of_same_draft_yields_one_success(env):
    """两个线程同时发布同一草稿到不同课次：恰好一个成功。"""
    pub, les = PublishService(env), LessonService(env)
    la, lb = make_lesson(les, "并发A"), make_lesson(les, "并发B")
    d = make_draft(pub, "并发草稿")

    bar = threading.Barrier(2)
    out = {}

    def worker(tag, lid):
        try:
            bar.wait(timeout=10)
        except Exception:
            pass
        try:
            got = PublishService(env).publish_task(
                teacher(), d["task_id"], lesson_id=lid)
            out[tag] = ("OK", got["task_version_id"])
        except ContractError as exc:
            out[tag] = ("ERR", exc.fail_code)

    ts = [threading.Thread(target=worker, args=("A", la["lesson_id"])),
          threading.Thread(target=worker, args=("B", lb["lesson_id"]))]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=30)

    ok = [v for v in out.values() if v[0] == "OK"]
    assert len(ok) == 1, "恰好一次发布成功，实际: %r" % (out,)
    revs = revisions(env)
    assert len(revs) == 1
    assert content_of(env, revs[0].task_version_id) is not None


def test_all_revisions_resolve_to_real_content(env):
    """跨多个课次连续发版后，每一条修订都能读回正文（无孤儿）。"""
    pub, les = PublishService(env), LessonService(env)
    for i in range(3):
        lid = make_lesson(les, "课次%d" % i)["lesson_id"]
        d = make_draft(pub, "草稿%d" % i)
        pub.publish_task(teacher(), d["task_id"], lesson_id=lid)

    revs = revisions(env)
    assert len(revs) == 3
    for r in revs:
        assert content_of(env, r.task_version_id) is not None, (
            "修订 %s 指向的正文不存在" % r.task_version_id)


# ---------------------------------------------------------------------------
# 2. 重试回执：同目标同回执
# ---------------------------------------------------------------------------
def test_retry_returns_identical_receipt(env):
    """同一 operation_id 重试：课次、修订号、版本、正文逐字段一致。"""
    pub, les = PublishService(env), LessonService(env)
    lid = make_lesson(les, "回执课")["lesson_id"]
    d = make_draft(pub, "回执草稿")

    first = pub.publish_task(teacher(), d["task_id"],
                             operation_id="OP-REPLAY", lesson_id=lid)
    retry = pub.publish_task(teacher(), d["task_id"],
                             operation_id="OP-REPLAY", lesson_id=lid)

    assert retry["created"] is False
    for field in ("lesson_id", "revision_no", "version",
                  "task_version_id", "published_task_id", "published_at"):
        assert retry[field] == first[field], "重试丢失字段: " + field
    assert retry["lesson_id"] == lid
    assert retry["revision_no"] == 1
    assert len(revisions(env)) == 1
    assert len(audits(env, ACTION_PUBLISH)) == 1
    assert len(audits(env, ACTION_PUBLISH_REVISION)) == 1


def test_retry_into_different_lesson_is_rejected(env):
    """同一 operation_id 换目标 -> 不得返回成功回执。"""
    pub, les = PublishService(env), LessonService(env)
    la, lb = make_lesson(les, "目标1"), make_lesson(les, "目标2")
    d = make_draft(pub, "换目标草稿")

    pub.publish_task(teacher(), d["task_id"],
                     operation_id="OP-SWITCH", lesson_id=la["lesson_id"])
    with pytest.raises(ContractError) as ei:
        pub.publish_task(teacher(), d["task_id"],
                         operation_id="OP-SWITCH", lesson_id=lb["lesson_id"])
    assert ei.value.fail_code is FailCode.FAIL_VERSION_CONFLICT
    assert len(revisions(env)) == 1


def test_retry_is_rejected_before_result_for_unauthorised_caller(env):
    """越权重试不得在授权之前拿到回执（旧实现的重放分支漏了这一步）。"""
    pub, les = PublishService(env), LessonService(env)
    lid = make_lesson(les, "越权课")["lesson_id"]
    d = make_draft(pub, "越权草稿")
    pub.publish_task(teacher(), d["task_id"],
                     operation_id="OP-AUTHZ", lesson_id=lid)

    outsider = TrustedContext.from_session(
        "U-SYN-T2", "teacher", SYN["tenant"], [SYN["class_2"]], "T", "R")
    with pytest.raises(ContractError) as ei:
        pub.publish_task(outsider, d["task_id"],
                         operation_id="OP-AUTHZ", lesson_id=lid)
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ


def test_replay_without_lesson_keeps_legacy_contract(env):
    """不带课次的发布（D01 历史语义）重放仍返回同一份回执，但课次为空。"""
    pub = PublishService(env)
    d = make_draft(pub, "无课次草稿")
    first = pub.publish_task(teacher(), d["task_id"], operation_id="OP-NOLESSON")
    retry = pub.publish_task(teacher(), d["task_id"], operation_id="OP-NOLESSON")
    assert retry["created"] is False
    assert retry["task_version_id"] == first["task_version_id"]
    assert retry["version"] == first["version"]
    assert retry["lesson_id"] == "" and retry["revision_no"] == 0


# ---------------------------------------------------------------------------
# 3. 同轮收口：班级版次与发布主体
# ---------------------------------------------------------------------------
def test_versions_are_unique_within_a_class(env):
    """同班连续发布（不同课次）不得产生重复的班级版次。"""
    pub, les = PublishService(env), LessonService(env)
    seen = []
    for i in range(3):
        lid = make_lesson(les, "版次课%d" % i)["lesson_id"]
        d = make_draft(pub, "版次草稿%d" % i)
        seen.append(pub.publish_task(teacher(), d["task_id"],
                                     lesson_id=lid)["version"])
    assert len(seen) == len(set(seen)), "班级版次重复: %r" % (seen,)


def test_receipt_reports_the_publisher_not_the_drafter(env):
    """甲建草稿、乙发布 -> 回执的 published_by_hash 必须是乙。"""
    pub, les = PublishService(env), LessonService(env)
    drafter, publisher = "U-SYN-T1", "U-TA02-PUB2"
    lid = make_lesson(les, "主体课")["lesson_id"]
    d = make_draft(pub, "主体草稿", user=drafter)

    out = pub.publish_task(teacher(user=publisher), d["task_id"],
                           operation_id="OP-WHO", lesson_id=lid)
    assert out["published_by_hash"] == user_hash(publisher)
    assert out["published_by_hash"] != user_hash(drafter)

    retry = pub.publish_task(teacher(user=publisher), d["task_id"],
                             operation_id="OP-WHO", lesson_id=lid)
    assert retry["published_by_hash"] == out["published_by_hash"], (
        "重试回执的发布主体必须与首次一致")


# ---------------------------------------------------------------------------
# 4. 历史任务显式登记（同轮收口：单事务 + 专属审计）
# ---------------------------------------------------------------------------
def test_adopt_legacy_task_uses_its_own_audit_action(env):
    """历史登记与常规发版必须留下**不同**的审计动作，事后可区分。"""
    pub, les = PublishService(env), LessonService(env)
    lid = make_lesson(les, "历史课")["lesson_id"]
    d = make_draft(pub, "历史任务")
    legacy = pub.publish_task(teacher(), d["task_id"])   # 先作为普通发布存在

    out = les.adopt_legacy_task(teacher(), lid, d["task_id"])
    assert out["lesson_id"] == lid and out["revision_no"] == 1
    assert len(audits(env, "TEACHER_ADOPT_LEGACY_TASK")) == 1
    assert len(audits(env, ACTION_PUBLISH_REVISION)) == 0, (
        "历史登记不应写普通发版审计")


def test_adopt_legacy_task_refuses_when_lesson_already_has_revisions(env):
    """课次已有修订时，历史登记必须被拒（前提在写入事务内复核）。"""
    pub, les = PublishService(env), LessonService(env)
    lid = make_lesson(les, "非空课")["lesson_id"]
    d1 = make_draft(pub, "第一版")
    pub.publish_task(teacher(), d1["task_id"], lesson_id=lid)

    d2 = make_draft(pub, "历史待登记")
    pub.publish_task(teacher(), d2["task_id"])

    with pytest.raises(ContractError) as ei:
        les.adopt_legacy_task(teacher(), lid, d2["task_id"])
    assert ei.value.fail_code is FailCode.FAIL_VERSION_CONFLICT
    assert len(revisions(env)) == 1, "拒绝时不得多挂一条修订"
