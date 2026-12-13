# -*- coding: utf-8 -*-
"""TA-04: upgrading an OLD database must not lose publish idempotency.

The reviewer created databases with the real TA-01 and TA-02 sources, published
(with and without a lesson), then upgraded with TA-03 code. Result:

  * publish_operations was empty;
  * retrying the SAME old operation returned FAIL_VERSION_CONFLICT;
  * the SAME old key could publish ANOTHER draft, leaving two success audits.

This file builds exactly that shape: write the pre-upgrade facts by hand (audit
row + published row + revision row, as those versions wrote them), then run the
upgrade and assert:

  1. the binding is reconstructed for each provable publish;
  2. retrying the old key on the SAME target returns that receipt;
  3. the old key CANNOT publish a different draft;
  4. an ambiguous key (two success audits) is left unbound rather than guessed.
"""
from __future__ import annotations

import os
import sys

import pytest
from sqlalchemy import create_engine, inspect, select, text

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.contracts import (
    ContractError, FailCode, TrustedContext,
)
from src.persistence import init_db, make_engine, make_session_factory
from src.persistence import migrate as MIG
from src.persistence.models import (
    AuditRecordRow, LessonTaskVersionRow, PublishOperationRow, PublishedTaskRow,
)
from src.tasks.publish import PublishService

ACTION_PUBLISH = "TEACHER_PUBLISH_TASK"
TA01_REV = "a7f2c9e14d03"


def teacher(user="U-TA04-T1", classes=("C1-SYN",)):
    return TrustedContext.from_session(user, "teacher", "TEN-TA04", list(classes),
                                       "TRC", "REQ")


def _url(tmp_path, name):
    return "sqlite:///" + str(tmp_path / name).replace(os.sep, "/")


def _seed_old_publish(sf, *, task_id, tv, pt, class_id, op, lesson_id="",
                      actor="U-OLD-T", published_at="2026-11-01T00:00:00+00:00"):
    """Write exactly what a pre-upgrade publish left behind."""
    with sf() as s:
        s.add(PublishedTaskRow(
            task_id=task_id, task_version_id=tv, published_task_id=pt,
            class_id=class_id, goal="旧目标", title="旧任务",
            steps_json="[]", material_refs_json="[]", version=1,
            status="published", created_by=actor, tenant_id="TEN-TA04",
            created_at=published_at, published_at=published_at))
        s.add(AuditRecordRow(record_id=task_id, operation_id=op,
                             actor_hash="0123456789ab", action=ACTION_PUBLISH,
                             trace_id="TRC-OLD", created_at=published_at))
        if lesson_id:
            s.add(LessonTaskVersionRow(
                revision_id="LTV-" + task_id, lesson_id=lesson_id,
                class_id=class_id, revision_no=1, task_version_id=tv,
                published_task_id=pt, source_task_id=task_id,
                operation_id=op, status="published", published_by=actor,
                published_at=published_at, created_at=published_at))
        s.commit()


def _legacy_db(tmp_path, name):
    """A database shaped like TA-01 (no operation_id column yet), then upgraded."""
    url = _url(tmp_path, name)
    MIG.upgrade("core", url, "head")
    eng = make_engine(url)
    sf = make_session_factory(eng)
    return url, eng, sf


def test_backfill_binds_lesson_and_lessonless_operations(tmp_path):
    """两种历史发布（带课次 / 无课次）都要被回填，且目标正确。"""
    url, eng, sf = _legacy_db(tmp_path, "backfill.db")
    _seed_old_publish(sf, task_id="T-OLD-1", tv="TV-OLD-1", pt="PT-OLD-1",
                      class_id="C1-SYN", op="OP-OLD-LESSON",
                      lesson_id="LSN-OLD")
    _seed_old_publish(sf, task_id="T-OLD-2", tv="TV-OLD-2", pt="PT-OLD-2",
                      class_id="C1-SYN", op="OP-OLD-PLAIN")
    eng.dispose()

    # Re-running the upgrade chain must backfill (this is the upgrade path).
    MIG.downgrade("core", url, "c4e9f6a81b32")
    MIG.upgrade("core", url)

    eng = make_engine(url)
    sf2 = make_session_factory(eng)
    try:
        with sf2() as s:
            ops = {r.operation_id: r
                   for r in s.execute(select(PublishOperationRow)).scalars().all()}
        assert "OP-OLD-LESSON" in ops, "带课次的历史操作必须被回填"
        assert ops["OP-OLD-LESSON"].target_lesson_id == "LSN-OLD"
        assert ops["OP-OLD-LESSON"].task_id == "T-OLD-1"
        assert "OP-OLD-PLAIN" in ops, "无课次的历史操作也必须被回填"
        assert ops["OP-OLD-PLAIN"].target_lesson_id == ""
    finally:
        eng.dispose()


def test_old_key_can_be_replayed_after_upgrade(tmp_path):
    """升级后，原键在同一目标上重试必须拿到**回执**，而不是版本冲突。"""
    url, eng, sf = _legacy_db(tmp_path, "replay.db")
    _seed_old_publish(sf, task_id="T-R1", tv="TV-R1", pt="PT-R1",
                      class_id="C1-SYN", op="OP-R1", lesson_id="LSN-R1")
    _seed_old_publish(sf, task_id="T-R2", tv="TV-R2", pt="PT-R2",
                      class_id="C1-SYN", op="OP-R2")
    eng.dispose()

    MIG.downgrade("core", url, "c4e9f6a81b32")
    MIG.upgrade("core", url)

    eng = make_engine(url)
    sf2 = make_session_factory(eng)
    try:
        pub = PublishService(sf2)
        # 带课次的历史操作：同一目标重试
        out = pub.publish_task(teacher(), "T-R1", operation_id="OP-R1",
                               lesson_id="LSN-R1")
        assert out["created"] is False
        assert out["task_version_id"] == "TV-R1"
        assert out["lesson_id"] == "LSN-R1"
        assert out["revision_no"] == 1

        # 无课次的历史操作：同一目标重试
        out2 = pub.publish_task(teacher(), "T-R2", operation_id="OP-R2")
        assert out2["created"] is False
        assert out2["task_version_id"] == "TV-R2"
        assert out2["lesson_id"] == ""
    finally:
        eng.dispose()


def test_old_key_cannot_publish_another_draft_after_upgrade(tmp_path):
    """升级后，旧键不得再被用来发布另一份草稿。"""
    url, eng, sf = _legacy_db(tmp_path, "reuse.db")
    _seed_old_publish(sf, task_id="T-R3", tv="TV-R3", pt="PT-R3",
                      class_id="C1-SYN", op="OP-R3")
    # 另一份"本班合成草稿"，发布后应被拒绝
    with sf() as s:
        s.add(PublishedTaskRow(
            task_id="T-NEW", task_version_id="TV-DRAFT-T-NEW",
            published_task_id="PT-DRAFT-T-NEW", class_id="C1-SYN",
            goal="新草稿", title="新草稿", steps_json="[]",
            material_refs_json="[]", version=0, status="draft",
            created_by="U-TA04-T1", tenant_id="TEN-TA04",
            created_at="2026-11-02T00:00:00+00:00"))
        s.commit()
    eng.dispose()

    MIG.downgrade("core", url, "c4e9f6a81b32")
    MIG.upgrade("core", url)

    eng = make_engine(url)
    sf2 = make_session_factory(eng)
    try:
        pub = PublishService(sf2)
        with pytest.raises(ContractError) as ei:
            pub.publish_task(teacher(), "T-NEW", operation_id="OP-R3")
        assert ei.value.fail_code is FailCode.FAIL_VERSION_CONFLICT
        with sf2() as s:
            audits = s.execute(select(AuditRecordRow).where(
                AuditRecordRow.operation_id == "OP-R3")).scalars().all()
            assert len(audits) == 1, "旧键不得产生第二条成功审计"
            row = s.execute(select(PublishedTaskRow).where(
                PublishedTaskRow.task_id == "T-NEW")).scalars().first()
            assert (row.status or "") == "draft", "新草稿不得被发布"
    finally:
        eng.dispose()


def test_ambiguous_key_is_left_unbound_not_guessed(tmp_path):
    """同一键有两条成功审计 -> 证据不唯一，绝不猜测目标。

    TA-05 更新：歧义键现在**必须有一行**登记（resolution=pending_review），
    原因见 test_ta05_historical_receipts.py::test_ambiguous_key_is_recorded_as_pending
    —— 只把"不绑定"当作"从没用过"会让它被第三次消费。
    "不猜"约束的是 target_lesson_id，而不是行是否存在。
    """
    url, eng, sf = _legacy_db(tmp_path, "ambig.db")
    _seed_old_publish(sf, task_id="T-A1", tv="TV-A1", pt="PT-A1",
                      class_id="C1-SYN", op="OP-AMBIG")
    _seed_old_publish(sf, task_id="T-A2", tv="TV-A2", pt="PT-A2",
                      class_id="C1-SYN", op="OP-AMBIG")
    eng.dispose()

    MIG.downgrade("core", url, "c4e9f6a81b32")
    MIG.upgrade("core", url)

    eng = make_engine(url)
    sf2 = make_session_factory(eng)
    try:
        with sf2() as s:
            ops = [r for r in s.execute(select(PublishOperationRow)).scalars().all()
                   if r.operation_id == "OP-AMBIG"]
        assert len(ops) == 1, "歧义键必须有一行待处理登记"
        assert ops[0].resolution == "pending_review"
        assert (ops[0].target_lesson_id or "") == "", "歧义键不得被猜出一个目标"
    finally:
        eng.dispose()


# ---------------------------------------------------------------------------
# 收口：冲突响应只返回请求者有权查看的信息
# ---------------------------------------------------------------------------
def test_conflict_detail_hidden_when_binding_is_outside_caller_scope(tmp_path):
    """旧绑定属于另一个班时，冲突响应不得回显它的任务/课次 ID。"""
    url, eng, sf = _legacy_db(tmp_path, 'scope.db')
    _seed_old_publish(sf, task_id='T-C2', tv='TV-C2', pt='PT-C2',
                      class_id='C2-SYN', op='OP-SCOPE', lesson_id='LSN-C2')
    # 本班（C1）的另一份草稿，试图复用 C2 的旧键
    with sf() as s:
        s.add(PublishedTaskRow(
            task_id='T-C1D', task_version_id='TV-DRAFT-T-C1D',
            published_task_id='PT-DRAFT-T-C1D', class_id='C1-SYN',
            goal='草稿', title='草稿', steps_json='[]', material_refs_json='[]',
            version=0, status='draft', created_by='U-TA04-T1',
            tenant_id='TEN-TA04', created_at='2026-11-03T00:00:00+00:00'))
        s.commit()
    eng.dispose()

    MIG.downgrade("core", url, "c4e9f6a81b32")
    MIG.upgrade("core", url)

    eng = make_engine(url)
    sf2 = make_session_factory(eng)
    try:
        pub = PublishService(sf2)
        with pytest.raises(ContractError) as ei:
            pub.publish_task(teacher(), 'T-C1D', operation_id='OP-SCOPE')
        detail = ei.value.detail or {}
        assert 'bound_task_id' not in detail, (
            '不得向无权查看该班的调用方回显旧绑定的任务 ID')
        assert 'bound_lesson_id' not in detail
        # 通用语义仍在，调用方能判断发生了什么
        assert detail.get('operation_id') == 'OP-SCOPE'
    finally:
        eng.dispose()


def test_conflict_detail_visible_when_binding_is_in_caller_scope(tmp_path):
    """旧绑定属于本班时，可以返回详细信息帮助排障。"""
    url, eng, sf = _legacy_db(tmp_path, 'scope2.db')
    _seed_old_publish(sf, task_id='T-S1', tv='TV-S1', pt='PT-S1',
                      class_id='C1-SYN', op='OP-SCOPE2', lesson_id='LSN-S1')
    with sf() as s:
        s.add(PublishedTaskRow(
            task_id='T-S2', task_version_id='TV-DRAFT-T-S2',
            published_task_id='PT-DRAFT-T-S2', class_id='C1-SYN',
            goal='草稿', title='草稿', steps_json='[]', material_refs_json='[]',
            version=0, status='draft', created_by='U-TA04-T1',
            tenant_id='TEN-TA04', created_at='2026-11-04T00:00:00+00:00'))
        s.commit()
    eng.dispose()

    MIG.downgrade("core", url, "c4e9f6a81b32")
    MIG.upgrade("core", url)

    eng = make_engine(url)
    sf2 = make_session_factory(eng)
    try:
        pub = PublishService(sf2)
        with pytest.raises(ContractError) as ei:
            pub.publish_task(teacher(), 'T-S2', operation_id='OP-SCOPE2')
        detail = ei.value.detail or {}
        assert detail.get('bound_task_id') == 'T-S1'
        assert detail.get('bound_lesson_id') == 'LSN-S1'
    finally:
        eng.dispose()
