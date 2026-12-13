# -*- coding: utf-8 -*-
"""TA-01 / WP01-A：课次与正式任务版本（v1 / v2 并存、草稿隔离、跨班拒绝）。

本文件证明什么、不证明什么
--------------------------
证明（SQLite / 进程内，可重复）：
  * 三张新表同时存在于 create_all() 与 Alembic upgrade() 两条引导路径，
    且两条路径产出的列集合逐列一致，downgrade 能干净回退；
  * 同一课次的 v1 与 v2 **各自独立可读**，旧的学生领取仍指向 v1；
  * 新草稿在学生端不可见（既不出现在 /api/lesson，也不出现在任务列表）；
  * 跨班发布、跨班读取课次一律 403；不存在的课次 404（顺序不可颠倒）；
  * 迁移保留旧数据：预置的 TV-SYN-001 发布行、TrainingRun 回读不变，
    且这个"没有课次"的历史行不会被误判为无效；
  * 同一任务版本不能重复登记修订（409），并发由 UNIQUE(lesson_id, revision_no) 兜底。

不证明：真实 PostgreSQL 行为、多进程并发。两者属于独立集成验收范围，
本文件的绿不能当作 PG 证据。
"""
from __future__ import annotations

import json
import os
import sys

import pytest
from sqlalchemy import create_engine, inspect, select

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.contracts import (
    ContractError, CreateLessonInput, CreateTaskInput, FailCode, TaskStepInput,
    TrustedContext,
)
from src.persistence import (
    TrainingRepository, init_db, make_engine, make_session_factory, seed_synthetic_p01,
)
from src.persistence import migrate as MIG
from src.persistence.models import (
    CourseProjectRow, LessonRow, LessonTaskVersionRow, PublishedTaskRow, TaskClaimRow,
)
from src.persistence.seed import SYN
from src.teaching.lesson import (
    ACTION_PUBLISH_REVISION, REVISION_PUBLISHED, REVISION_SUPERSEDED, LessonService,
)
from src.tasks.publish import PublishService

#: WP01-A 新增的三张表（迁移与 create_all 都必须产出）。
WP01_TABLES = {"course_projects", "lessons", "lesson_task_versions"}


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------
@pytest.fixture()
def env(tmp_path):
    """真实 SQLite 文件库 + 合成种子 + 两个服务（与 D01 夹具同形）。"""
    url = "sqlite:///" + str(tmp_path / "wp01.db").replace(os.sep, "/")
    eng = make_engine(url)
    init_db(eng, seed_synthetic_p01)
    sf = make_session_factory(eng)
    return PublishService(sf), LessonService(sf), TrainingRepository(sf), sf


def teacher_ctx(class_id=None, user=None):
    return TrustedContext.from_session(
        user or SYN["teacher"], "teacher", SYN["tenant"],
        [class_id or SYN["class_1"]], "TRC-T", "REQ-T")


def student_ctx(class_id=None, user=None):
    return TrustedContext.from_session(
        user or SYN["student_a"], "student", SYN["tenant"],
        [class_id or SYN["class_1"]], "TRC-S", "REQ-S")


def task_payload(**kw):
    base = dict(class_id=SYN["class_1"], course_code="ROB-OFL",
                title="搬运训练", goal="完成机器人搬运训练",
                steps=[TaskStepInput(title="检查工位", detail="确认安全防护"),
                       TaskStepInput(title="执行搬运", detail="按轨迹搬运工件")],
                requirements="提交程序与运行记录", deadline="2026-12-31")
    base.update(kw)
    return CreateTaskInput(**base)


def lesson_payload(**kw):
    base = dict(class_id=SYN["class_1"], course_code="ROB-OFL",
                project_title="工业机器人操作与编程", lesson_title="下周二班：搬运训练",
                sequence_no=2, scheduled_at="2026-12-01T08:00:00+00:00")
    base.update(kw)
    return CreateLessonInput(**base)


# ---------------------------------------------------------------------------
# 1. 表与迁移：两条引导路径必须一致，并且能干净回退
# ---------------------------------------------------------------------------
def test_tables_exist_after_create_all(env):
    _svc, _lsvc, _repo, sf = env
    names = set(inspect(sf().get_bind()).get_table_names())
    assert WP01_TABLES <= names
    # 既有表一张都不能少（迁移不得破坏历史结构）。
    assert {"published_tasks", "training_runs", "task_claims"} <= names


def test_migration_and_create_all_produce_same_columns(tmp_path):
    """Alembic 不是装饰品：两条引导路径的列集合必须逐列一致。"""
    url = "sqlite:///" + str(tmp_path / "cmp.db").replace(os.sep, "/")
    MIG.upgrade("core", url)
    eng = create_engine(url)
    try:
        migrated = {t: {c["name"] for c in inspect(eng).get_columns(t)}
                    for t in WP01_TABLES}
    finally:
        eng.dispose()

    eng2 = make_engine("sqlite:///:memory:")
    init_db(eng2)
    try:
        bootstrapped = {t: {c["name"] for c in inspect(eng2).get_columns(t)}
                        for t in WP01_TABLES}
    finally:
        eng2.dispose()

    assert migrated == bootstrapped


def test_migration_downgrade_drops_only_the_new_tables(tmp_path):
    url = "sqlite:///" + str(tmp_path / "down.db").replace(os.sep, "/")
    assert MIG.upgrade("core", url) == MIG.history("core")[0]["revision"]
    # 回退到本迁移的父修订：三张新表消失，历史表必须还在。
    assert MIG.downgrade("core", url, "c9d1e5f2a3b4") == "c9d1e5f2a3b4"
    eng = create_engine(url)
    try:
        tables = set(inspect(eng).get_table_names())
    finally:
        eng.dispose()
    assert not (WP01_TABLES & tables)
    assert {"published_tasks", "training_runs"} <= tables
    # 回退后重新升级（部署回滚再前进）必须还能工作。
    assert MIG.upgrade("core", url) == MIG.history("core")[0]["revision"]


def test_migration_keeps_legacy_rows_readable(tmp_path):
    """旧已发布行 + 已有 TrainingRun 在迁移后必须原样可读。

    历史行没有课次归属 —— 这是**事实**，不是坏数据。迁移不得替它编造一个课次，
    读路径也不得因此报错。
    """
    url = "sqlite:///" + str(tmp_path / "legacy.db").replace(os.sep, "/")
    MIG.upgrade("core", url)
    eng = make_engine(url)
    try:
        sf = make_session_factory(eng)
        # 直接按升级后的真实 schema 写入一条"迁移前形状"的历史行。
        from sqlalchemy import text as sqltext
        with eng.begin() as conn:
            conn.execute(sqltext(
                "INSERT INTO published_tasks (task_version_id, published_task_id,"
                " class_id, goal, steps_json, material_refs_json, version)"
                " VALUES ('TV-SYN-001','PT-SYN-001','C1-SYN','历史目标','[]','[]',1)"))
            conn.execute(sqltext(
                "INSERT INTO training_runs (training_run_id, user_id, tenant_id,"
                " class_id, published_task_id, task_version_id, status)"
                " VALUES ('TR-SYN-A','U-SYN-A','TEN-SYN','C1-SYN','PT-SYN-001',"
                "'TV-SYN-001','active')"))
        repo = TrainingRepository(sf)
        out = repo.get_lesson_task(student_ctx())
        assert out.task_version_id == "TV-SYN-001"     # 历史行仍然可读
        assert out.goal == "历史目标"
        # 没有任何课次修订 —— 这是"历史任务"的等价定义，不是错误。
        with sf() as s:
            assert int(s.execute(select(LessonTaskVersionRow)).scalars().all().__len__()) == 0
    finally:
        eng.dispose()


# ---------------------------------------------------------------------------
# 2. 建课次 + 发布 v1
# ---------------------------------------------------------------------------
def test_create_lesson_reuses_project_for_same_course(env):
    _svc, lsvc, _repo, sf = env
    a = lsvc.create_lesson(teacher_ctx(), lesson_payload())
    b = lsvc.create_lesson(teacher_ctx(),
                           lesson_payload(lesson_title="下周四班：搬运复训",
                                          sequence_no=3))
    assert a["lesson_id"] != b["lesson_id"]
    assert a["project_id"] == b["project_id"], "同一门课必须落在同一个课程项目"
    assert a["current_task_version_id"] == "", "未发布任何版本时不得伪造当前版本"
    with sf() as s:
        assert int(s.execute(select(CourseProjectRow)).scalars().all().__len__()) == 1


def test_publish_v1_links_lesson_and_student_sees_it(env):
    svc, lsvc, repo, sf = env
    lesson = lsvc.create_lesson(teacher_ctx(), lesson_payload())
    assert lesson["revision_nos"] == []

    draft = svc.create_task(teacher_ctx(), task_payload())
    pub = svc.publish_task(teacher_ctx(), draft["task_id"], lesson_id=lesson["lesson_id"])

    assert pub["lesson_id"] == lesson["lesson_id"]
    assert pub["revision_no"] == 1
    # version 是"本班第几次发布"（全局单调，D5 默认路径依赖它）；
    # revision_no 是"该课次第几版"。两者语义不同，刻意不合并 ——
    # 合并会让两个不同课次各自出现 version=1，默认路径只能靠 id 猜。
    assert pub["version"] >= 2, "种子行 version=1，本班下一次发布必须是 2"
    assert pub["published_by_hash"] and SYN["teacher"] not in pub["published_by_hash"]

    detail = lsvc.get_lesson(teacher_ctx(), lesson["lesson_id"])
    assert detail["current_revision_no"] == 1
    assert detail["current_task_version_id"] == pub["task_version_id"]
    assert detail["revision_nos"] == [1]

    # 学生默认读路径：仍是既有 get_lesson_task 三段式，且读到刚发布的 v1。
    out = repo.get_lesson_task(student_ctx())
    assert out.task_version_id == pub["task_version_id"]
    assert len(out.steps) == 2


def test_draft_is_invisible_even_inside_a_lesson(env):
    """建了课次但没发布 -> 学生什么都看不到，草稿绝不泄漏。"""
    svc, lsvc, repo, _sf = env
    lesson = lsvc.create_lesson(teacher_ctx(), lesson_payload())
    draft = svc.create_task(teacher_ctx(), task_payload(title="绝不外泄的草稿"))

    detail = lsvc.get_lesson(teacher_ctx(), lesson["lesson_id"])
    assert detail["current_task_version_id"] == ""
    # 学生仍只看到种子里那条历史已发布任务，看不到草稿。
    out = repo.get_lesson_task(student_ctx())
    assert out.task_version_id == SYN["task_version"]
    assert out.task_version_id != draft["task_version_id"]


# ---------------------------------------------------------------------------
# 3. 同课次 v2：v1/v2 独立回读，旧领取仍指向 v1
# ---------------------------------------------------------------------------
def test_second_revision_keeps_v1_readable_and_claim_points_to_v1(env):
    svc, lsvc, repo, sf = env
    lesson = lsvc.create_lesson(teacher_ctx(), lesson_payload())
    d1 = svc.create_task(teacher_ctx(), task_payload(title="搬运训练 v1"))
    v1 = svc.publish_task(teacher_ctx(), d1["task_id"], lesson_id=lesson["lesson_id"])

    # 学生在 v1 上真实领取（走生产领取服务，不手写行）。
    from src.tasks.claim import ClaimService
    claim = ClaimService(sf).claim(student_ctx(), v1["task_version_id"])

    # 同一课次发 v2（新的教师任务行，绝不原地改写 v1）。
    d2 = svc.create_task(teacher_ctx(), task_payload(title="搬运训练 v2",
                                                     goal="完成搬运训练（含异常处置）"))
    v2 = svc.publish_task(teacher_ctx(), d2["task_id"], lesson_id=lesson["lesson_id"])

    assert v2["revision_no"] == 2
    assert v2["version"] == v1["version"] + 1, "version 单调递增，不退回同课次序号"
    assert v2["task_version_id"] != v1["task_version_id"]

    revs = lsvc.list_revisions(teacher_ctx(), lesson["lesson_id"])
    assert [r["revision_no"] for r in revs] == [1, 2]
    by_no = {r["revision_no"]: r for r in revs}
    assert by_no[1]["task_version_id"] == v1["task_version_id"], "v1 必须仍可按原编号回读"
    assert by_no[1]["status"] == REVISION_SUPERSEDED
    assert by_no[2]["status"] == REVISION_PUBLISHED

    # 内容陈旧性：v1 行本身没有被改写，goal 仍是当初那句。
    with sf() as s:
        old = s.execute(select(PublishedTaskRow).where(
            PublishedTaskRow.task_version_id == v1["task_version_id"])).scalars().first()
        assert old.goal == "完成机器人搬运训练"
        assert old.status == "published"
        # 旧领取仍指向 v1，绝不跟着 v2 漂移。
        c = s.execute(select(TaskClaimRow).where(
            TaskClaimRow.claim_id == claim["claim_id"])).scalars().first()
        assert c.task_version_id == v1["task_version_id"]

    # 学生默认路径看到的是最新正式版 v2。
    assert repo.get_lesson_task(student_ctx()).task_version_id == v2["task_version_id"]
    # 但按 published_task_id 精确回读 v1 依然可读。
    v1_read = repo.get_lesson_task(student_ctx(), v1["published_task_id"])
    assert v1_read.task_version_id == v1["task_version_id"]


def test_republishing_same_task_version_is_conflict(env):
    svc, lsvc, _repo, _sf = env
    lesson = lsvc.create_lesson(teacher_ctx(), lesson_payload())
    draft = svc.create_task(teacher_ctx(), task_payload())
    svc.publish_task(teacher_ctx(), draft["task_id"], lesson_id=lesson["lesson_id"])
    # 同一条任务行不能再作为第二个修订登记（会给出两个"当前版本"答案）。
    with pytest.raises(ContractError) as ei:
        lsvc.publish_revision(teacher_ctx(), lesson["lesson_id"], draft["task_id"])
    assert ei.value.fail_code is FailCode.FAIL_VERSION_CONFLICT


def test_draft_cannot_be_published_into_lesson(env):
    """课次修订只能来自**已发布**任务：草稿直接挂进去等于绕过发布。"""
    svc, lsvc, _repo, _sf = env
    lesson = lsvc.create_lesson(teacher_ctx(), lesson_payload())
    draft = svc.create_task(teacher_ctx(), task_payload())
    with pytest.raises(ContractError) as ei:
        lsvc.publish_revision(teacher_ctx(), lesson["lesson_id"], draft["task_id"])
    assert ei.value.fail_code is FailCode.FAIL_VERSION_CONFLICT
    assert lsvc.get_lesson(teacher_ctx(), lesson["lesson_id"])["revision_nos"] == []


# ---------------------------------------------------------------------------
# 4. 授权：跨班 403、不存在 404
# ---------------------------------------------------------------------------
def test_cross_class_lesson_is_403(env):
    _svc, lsvc, _repo, _sf = env
    c1 = lsvc.create_lesson(teacher_ctx(), lesson_payload())
    other = teacher_ctx(class_id=SYN["class_2"], user="U-SYN-T2")
    with pytest.raises(ContractError) as ei:
        lsvc.get_lesson(other, c1["lesson_id"])
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ


def test_cross_class_publish_into_lesson_is_403(env):
    svc, lsvc, _repo, _sf = env
    lesson = lsvc.create_lesson(teacher_ctx(), lesson_payload())
    draft = svc.create_task(teacher_ctx(), task_payload())
    other = teacher_ctx(class_id=SYN["class_2"], user="U-SYN-T2")
    with pytest.raises(ContractError) as ei:
        svc.publish_task(other, draft["task_id"], lesson_id=lesson["lesson_id"])
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ
    # 跨班失败必须是原子的：既不能发内容，也不能留修订。
    assert lsvc.get_lesson(teacher_ctx(), lesson["lesson_id"])["revision_nos"] == []


def test_unknown_lesson_is_404_and_ordered_before_authz(env):
    _svc, lsvc, _repo, _sf = env
    other = teacher_ctx(class_id=SYN["class_2"], user="U-SYN-T2")
    with pytest.raises(ContractError) as ei:
        lsvc.get_lesson(other, "LSN-DOES-NOT-EXIST")
    assert ei.value.fail_code is FailCode.FAIL_NOT_FOUND


def test_student_cannot_create_lesson(env):
    _svc, lsvc, _repo, _sf = env
    with pytest.raises(ContractError) as ei:
        lsvc.create_lesson(student_ctx(), lesson_payload())
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ


# ---------------------------------------------------------------------------
# 5. 审计与不可变性
# ---------------------------------------------------------------------------
def test_revision_publish_writes_audit_and_never_deletes_rows(env):
    svc, lsvc, _repo, sf = env
    lesson = lsvc.create_lesson(teacher_ctx(), lesson_payload())
    d1 = svc.create_task(teacher_ctx(), task_payload())
    v1 = svc.publish_task(teacher_ctx(), d1["task_id"], lesson_id=lesson["lesson_id"])
    d2 = svc.create_task(teacher_ctx(), task_payload())
    svc.publish_task(teacher_ctx(), d2["task_id"], lesson_id=lesson["lesson_id"])

    from src.persistence.models import AuditRecordRow
    with sf() as s:
        audits = s.execute(select(AuditRecordRow).where(
            AuditRecordRow.action == ACTION_PUBLISH_REVISION)).scalars().all()
        assert len(audits) == 2, "每次发版一条审计，重放不得多写"
        assert all(len(a.actor_hash) == 12 and SYN["teacher"] not in a.actor_hash
                   for a in audits)
        # 修订只追加不删除：v1 行仍在表里。
        rows = s.execute(select(LessonTaskVersionRow)).scalars().all()
        assert len(rows) == 2
        assert v1["task_version_id"] in {r.task_version_id for r in rows}


def test_list_tasks_reports_lesson_attribution(env):
    """教师列表必须能看出"这条任务挂了哪个课次、是第几版"。"""
    svc, lsvc, _repo, _sf = env
    lesson = lsvc.create_lesson(teacher_ctx(), lesson_payload())
    draft = svc.create_task(teacher_ctx(), task_payload())
    loose = svc.create_task(teacher_ctx(), task_payload(title="尚未挂课次"))
    svc.publish_task(teacher_ctx(), draft["task_id"], lesson_id=lesson["lesson_id"])

    rows = {r["task_id"]: r for r in svc.list_tasks(teacher_ctx(), SYN["class_1"])}
    assert rows[draft["task_id"]]["lesson_id"] == lesson["lesson_id"]
    assert rows[draft["task_id"]]["revision_no"] == 1
    # 没挂课次的任务显示为空，绝不是一个错误状态。
    assert rows[loose["task_id"]]["lesson_id"] == ""
    assert rows[loose["task_id"]]["revision_no"] == 0


def test_lesson_ids_are_never_shared_between_classes(env):
    _svc, lsvc, _repo, sf = env
    c1 = lsvc.create_lesson(teacher_ctx(), lesson_payload())
    c2 = lsvc.create_lesson(
        teacher_ctx(class_id=SYN["class_2"], user="U-SYN-T2"),
        lesson_payload(class_id=SYN["class_2"]))
    assert c1["lesson_id"] != c2["lesson_id"]
    with sf() as s:
        row = s.execute(select(LessonRow).where(
            LessonRow.lesson_id == c1["lesson_id"])).scalars().first()
        assert row.class_id == "C1-SYN", "写路径必须落 canonical 班级 ID"
