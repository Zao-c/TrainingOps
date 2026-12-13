# -*- coding: utf-8 -*-
"""TA-02: publish consistency on REAL PostgreSQL.

Why this file is mandatory
--------------------------
The unit-level concurrency test runs on SQLite, whose write transactions are
already serialised. A green there proves "the serialised outcome is correct",
NOT "concurrent writers are mutually exclusive". TA-01 was accepted on SQLite-
only evidence and that is exactly how the orphan-revision defect survived.

Run (skipped entirely when the DSNs are absent):
    V2_PG_CORE_DSN=postgresql://user@host:port/db \
    V2_PG_BIZ_DSN=... V2_PG_CKPT_DSN=... \
    .venv/Scripts/python.exe -m pytest tests/integration/test_ta02_publish_pg.py -q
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
    ContractError, CreateLessonInput, CreateTaskInput, TaskStepInput,
    TrustedContext,
)
from src.persistence import init_db, make_engine, make_session_factory
from src.persistence.models import LessonTaskVersionRow, PublishedTaskRow
from src.tasks.publish import PublishService
from src.teaching.lesson import LessonService

pytestmark = pytest.mark.integration

TENANT, C1 = "TEN-TA02", "C1-SYN"


def _scratch(name):
    """Create a throwaway database on the configured PG; return its URL."""
    import psycopg

    raw = (os.environ.get("V2_PG_CORE_DSN") or "").strip()
    raw = raw.replace("postgresql+psycopg://", "postgresql://")
    _head, _sep, rest = raw.partition("://")
    path_part, sep, query = rest.partition("?")
    host_part, _slash, _old = path_part.rpartition("/")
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
    name = "ta02_" + uuid.uuid4().hex[:12]
    url = _scratch(name)
    eng = make_engine(url)
    info = assert_real_postgres(eng, label="ta02-publish")
    init_db(eng)
    sf = make_session_factory(eng)
    yield {"sf": sf, "engine": eng, "db": info["database"]}
    try:
        eng.dispose()
    except Exception:
        pass


def teacher(user="U-TA02-T1"):
    return TrustedContext.from_session(user, "teacher", TENANT, [C1], "TRC", "REQ")


def lesson(svc, title):
    return svc.create_lesson(teacher(), CreateLessonInput(
        class_id=C1, course_code="ROB-OFL", project_title="proj",
        lesson_title=title, sequence_no=1))


def draft(pub, title, user="U-TA02-T1"):
    return pub.create_task(teacher(user), CreateTaskInput(
        class_id=C1, course_code="ROB-OFL", title=title, goal="g",
        steps=[TaskStepInput(title="check", detail="safety")]))


def _force_interleave():
    """Force two publishes to overlap exactly at the read/write boundary.

    A plain thread barrier is NOT enough: the second thread usually issues its
    SELECT after the first one COMMITs, in which case the code is merely
    serialised and the test passes even against buggy code. That was verified
    by mutation: with the guard removed the barrier-only test stayed green.

    The implementation reads the draft, computes, then writes. This injects a
    barrier into src.tasks.publish._now, which is called between those steps,
    so both transactions pause AFTER reading `draft` and BEFORE writing -- the
    exact interleaving that produced orphan revisions.

    Returns a restore callable. Production code never imports this.
    """
    import src.tasks.publish as P

    bar = threading.Barrier(2)
    real = P._now

    def paused():
        try:
            bar.wait(timeout=10)
        except Exception:
            pass
        return real()

    P._now = paused

    def restore():
        P._now = real

    return restore


def _run_parallel(fns, timeout=30):
    """Run fns in threads released by a barrier; return {tag: (kind, value)}."""
    bar = threading.Barrier(len(fns))
    out = {}

    def wrap(tag, fn):
        try:
            bar.wait(timeout=10)
        except Exception:
            pass
        try:
            out[tag] = ("OK", fn())
        except ContractError as exc:
            out[tag] = ("ERR", exc.fail_code)
        except Exception as exc:  # noqa: BLE001
            out[tag] = ("ERR", repr(exc)[:120])

    ts = [threading.Thread(target=wrap, args=(i, fn))
          for i, fn in enumerate(fns)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=timeout)
    return out


def test_same_draft_to_two_lessons_only_one_wins(pg):
    """P1-A: one draft fired at two lessons concurrently -> exactly one wins."""
    sf = pg["sf"]
    pub, les = PublishService(sf), LessonService(sf)
    la, lb = lesson(les, "PG-A"), lesson(les, "PG-B")
    d = draft(pub, "PG same draft two lessons")

    restore = _force_interleave()
    try:
        out = _run_parallel([
            lambda: PublishService(sf).publish_task(
                teacher(), d["task_id"], lesson_id=la["lesson_id"]),
            lambda: PublishService(sf).publish_task(
                teacher(), d["task_id"], lesson_id=lb["lesson_id"]),
        ])
    finally:
        restore()
    ok = [v for v in out.values() if v[0] == "OK"]
    assert len(ok) == 1, "exactly one publish must succeed, got: %r" % (out,)

    with sf() as s:
        revs = s.execute(select(LessonTaskVersionRow)).scalars().all()
        assert len(revs) == 1
        for r in revs:
            body = s.execute(select(PublishedTaskRow).where(
                PublishedTaskRow.task_version_id == r.task_version_id)).scalars().first()
            assert body is not None, "revision has no content: " + r.task_version_id
            assert body.status == "published"


def test_same_class_concurrent_publishes_have_distinct_versions(pg):
    """Concurrent publishes in one class -> class-wide versions never repeat."""
    sf = pg["sf"]
    pub, les = PublishService(sf), LessonService(sf)
    la, lb = lesson(les, "PG-V1"), lesson(les, "PG-V2")
    da, db = draft(pub, "PG draft A"), draft(pub, "PG draft B")

    restore = _force_interleave()
    try:
        out = _run_parallel([
            lambda: PublishService(sf).publish_task(
                teacher(), da["task_id"], lesson_id=la["lesson_id"]),
            lambda: PublishService(sf).publish_task(
                teacher(), db["task_id"], lesson_id=lb["lesson_id"]),
        ])
    finally:
        restore()
    with sf() as s:
        rows = s.execute(select(PublishedTaskRow).where(
            PublishedTaskRow.status == "published")).scalars().all()
        versions = [int(r.version) for r in rows]
    assert len(versions) == len(set(versions)), (
        "duplicate class version: %r (results %r)" % (versions, out))


def test_retry_receipt_is_stable_on_pg(pg):
    """Retry receipt is byte-identical on real PG."""
    sf = pg["sf"]
    pub, les = PublishService(sf), LessonService(sf)
    lid = lesson(les, "PG-receipt")["lesson_id"]
    d = draft(pub, "PG receipt draft")

    first = pub.publish_task(teacher(), d["task_id"],
                             operation_id="OP-PG-REPLAY", lesson_id=lid)
    retry = pub.publish_task(teacher(), d["task_id"],
                             operation_id="OP-PG-REPLAY", lesson_id=lid)
    assert retry["created"] is False
    for f in ("lesson_id", "revision_no", "version", "task_version_id"):
        assert retry[f] == first[f], "retry lost field: " + f
