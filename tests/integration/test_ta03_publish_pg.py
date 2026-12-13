# -*- coding: utf-8 -*-
"""TA-03: publish reliability on REAL PostgreSQL (deadlock + in-flight retry).

Why these specific cases
------------------------
TA-02 was accepted on a PG test that asserted only "class versions never
repeat". That assertion stays green even when one of the two legal drafts is
aborted by a deadlock -- one published row simply has no duplicate. The
reviewer caught exactly this gap. So every case here asserts on BOTH sides:
both drafts must be published, with distinct versions, and both revisions and
both success audits must be readable.

Run (skipped entirely when the DSNs are absent):
    V2_PG_CORE_DSN=... V2_PG_BIZ_DSN=... V2_PG_CKPT_DSN=... \
    .venv/Scripts/python.exe -m pytest tests/integration/test_ta03_publish_pg.py -q
"""
from __future__ import annotations

import os
import sys
import threading
import uuid

import pytest
from sqlalchemy import select

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tests.integration.pg_support import assert_real_postgres, has_real_postgres

from src.contracts import (
    CreateLessonInput, CreateTaskInput, TaskStepInput, TrustedContext,
)
from src.persistence import init_db, make_engine, make_session_factory
from src.persistence.models import (
    AuditRecordRow, LessonTaskVersionRow, PublishedTaskRow,
)
import src.tasks.publish as P
from src.tasks.publish import PublishService
from src.teaching.lesson import LessonService

pytestmark = pytest.mark.integration

TENANT, C1 = "TEN-TA03", "C1-SYN"
ACTION_PUBLISH = "TEACHER_PUBLISH_TASK"


def _scratch(name):
    import psycopg

    raw = (os.environ.get("V2_PG_CORE_DSN") or "").strip()
    raw = raw.replace("postgresql+psycopg://", "postgresql://")
    _h, _s, rest = raw.partition("://")
    path_part, sep, query = rest.partition("?")
    host_part, _x, _old = path_part.rpartition("/")
    admin = psycopg.connect("postgresql://" + host_part + "/postgres", autocommit=True)
    try:
        admin.cursor().execute("CREATE DATABASE " + name +
                               " ENCODING 'UTF8' TEMPLATE template0")
    finally:
        admin.close()
    tail = ("?" + query) if sep else ""
    return "postgresql+psycopg://" + host_part + "/" + name + tail


@pytest.fixture()
def pg():
    if not has_real_postgres():
        pytest.skip("real PostgreSQL gated: V2_PG_* DSNs not set")
    name = "ta03_" + uuid.uuid4().hex[:12]
    url = _scratch(name)
    eng = make_engine(url)
    info = assert_real_postgres(eng, label="ta03-publish")
    init_db(eng)
    sf = make_session_factory(eng)
    yield {"sf": sf, "engine": eng, "db": info["database"]}
    try:
        eng.dispose()
    except Exception:
        pass


def teacher(user="U-TA03-T1"):
    return TrustedContext.from_session(user, "teacher", TENANT, [C1], "TRC", "REQ")


def lesson(svc, title):
    return svc.create_lesson(teacher(), CreateLessonInput(
        class_id=C1, course_code="ROB-OFL", project_title="proj",
        lesson_title=title, sequence_no=1))


def draft(pub, title):
    return pub.create_task(teacher(), CreateTaskInput(
        class_id=C1, course_code="ROB-OFL", title=title, goal="g",
        steps=[TaskStepInput(title="check", detail="safety")]))


def before_lock_barrier():
    """Align both transactions BEFORE either takes a lock.

    A barrier at _now() is too late: by then the lock is already held, so the
    pair is serialised and the test cannot observe a deadlock. Mutation testing
    confirmed this (with the old lock order the _now-barrier version still
    passed). The hook runs immediately before lock acquisition.
    """
    bar = threading.Barrier(2)
    real = P._TEST_BEFORE_LOCK

    def paused():
        try:
            bar.wait(timeout=15)
        except Exception:
            pass
        return real()

    P._TEST_BEFORE_LOCK = paused

    def restore():
        P._TEST_BEFORE_LOCK = real

    return restore


def run_pair(fns):
    out = {}

    def wrap(tag, fn):
        try:
            out[tag] = ("OK", fn())
        except Exception as exc:  # noqa: BLE001
            out[tag] = ("ERR", repr(exc)[:200])

    ts = [threading.Thread(target=wrap, args=(i, f)) for i, f in enumerate(fns)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=40)
    return out


def test_two_legal_drafts_same_class_both_succeed(pg):
    """阻断 1：同班两份合法草稿并发发版，两条都必须成功、版次不同。"""
    sf = pg["sf"]
    pub, les = PublishService(sf), LessonService(sf)
    la, lb = lesson(les, "DEAD-A"), lesson(les, "DEAD-B")
    da, db = draft(pub, "legal A"), draft(pub, "legal B")

    restore = before_lock_barrier()
    try:
        out = run_pair([
            lambda: PublishService(sf).publish_task(
                teacher(), da["task_id"], lesson_id=la["lesson_id"]),
            lambda: PublishService(sf).publish_task(
                teacher(), db["task_id"], lesson_id=lb["lesson_id"]),
        ])
    finally:
        restore()

    deadlocks = [v for v in out.values() if len(v) > 1 and "Deadlock" in v[1]]
    assert not deadlocks, "deadlock must not occur: %r" % (out,)
    oks = [v for v in out.values() if v[0] == "OK"]
    assert len(oks) == 2, "both legal drafts must publish, got: %r" % (out,)
    assert oks[0][1]["version"] != oks[1][1]["version"], "versions must differ"

    with sf() as s:
        revs = s.execute(select(LessonTaskVersionRow)).scalars().all()
        pubs = s.execute(select(PublishedTaskRow).where(
            PublishedTaskRow.status == "published")).scalars().all()
        audits = s.execute(select(AuditRecordRow).where(
            AuditRecordRow.action == ACTION_PUBLISH)).scalars().all()
        assert len(revs) == 2, "both revisions must be readable"
        assert len(pubs) == 2
        assert len(audits) == 2, "both success audits must exist"
        for r in revs:
            body = s.execute(select(PublishedTaskRow).where(
                PublishedTaskRow.task_version_id == r.task_version_id)).scalars().first()
            assert body is not None, "revision %s has no content" % r.task_version_id


def test_same_draft_concurrent_still_one_winner(pg):
    """同一草稿并发仍只能成功一次（TA-01 的修复不得回退）。"""
    sf = pg["sf"]
    pub, les = PublishService(sf), LessonService(sf)
    la, lb = lesson(les, "ONE-A"), lesson(les, "ONE-B")
    d = draft(pub, "same draft")

    restore = before_lock_barrier()
    try:
        out = run_pair([
            lambda: PublishService(sf).publish_task(
                teacher(), d["task_id"], lesson_id=la["lesson_id"]),
            lambda: PublishService(sf).publish_task(
                teacher(), d["task_id"], lesson_id=lb["lesson_id"]),
        ])
    finally:
        restore()

    oks = [v for v in out.values() if v[0] == "OK"]
    assert len(oks) == 1, "exactly one publish may succeed: %r" % (out,)
    with sf() as s:
        revs = s.execute(select(LessonTaskVersionRow)).scalars().all()
        assert len(revs) == 1
        body = s.execute(select(PublishedTaskRow).where(
            PublishedTaskRow.task_version_id == revs[0].task_version_id)).scalars().first()
        assert body is not None


def test_in_flight_retry_returns_the_same_receipt(pg):
    """阻断 3：两个完全相同请求并发时，后到者应拿到同一份回执。"""
    sf = pg["sf"]
    pub, les = PublishService(sf), LessonService(sf)
    lid = lesson(les, "INFLIGHT")["lesson_id"]
    d = draft(pub, "in-flight draft")

    restore = before_lock_barrier()
    try:
        out = run_pair([
            lambda: PublishService(sf).publish_task(
                teacher(), d["task_id"], operation_id="OP-INFLIGHT",
                lesson_id=lid),
            lambda: PublishService(sf).publish_task(
                teacher(), d["task_id"], operation_id="OP-INFLIGHT",
                lesson_id=lid),
        ])
    finally:
        restore()

    assert all(v[0] == "OK" for v in out.values()), (
        "an in-flight retry must not be reported as a conflict: %r" % (out,))
    receipts = [v[1] for v in out.values()]
    assert receipts[0]["lesson_id"] == receipts[1]["lesson_id"] == lid
    assert receipts[0]["revision_no"] == receipts[1]["revision_no"]
    assert receipts[0]["version"] == receipts[1]["version"]
    with sf() as s:
        revs = s.execute(select(LessonTaskVersionRow)).scalars().all()
        audits = s.execute(select(AuditRecordRow).where(
            AuditRecordRow.action == ACTION_PUBLISH)).scalars().all()
        assert len(revs) == 1, "the retry must not create a second revision"
        assert len(audits) == 1, "the retry must not write a second audit"
