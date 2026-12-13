# -*- coding: utf-8 -*-
"""TO-05：教师审核提交详情只读接口与全量待办先筛后分页。

覆盖两条 P0/P1 缺陷（任务单 .tmp/ASTRA_REMEDIATION_TASKS.md §TO-05）：

  PRD-01  教师只能看摘要，看不到学生提交的两步实训原文，也看不到"学生当初领取的
          是哪一版任务"。本文件构造：学生提交两步实训文字（带专属标记）并写私人
          阅读笔记 -> 教师发布同名任务第 2 版 -> 教师按原 claim_id 回读详情。
          断言：看到的仍是第 1 版的步骤与两条实训文字；私人笔记绝不出现；
          非任课教师 / 跨租户被拒。

  PRD-02  201 笔领取（最早 1 笔未审，后 200 笔已审）时，工作台待审数此前被算成 0。
          本文件断言 pending_total 精确等于 1、可分页精准定位到最早那条、审完归 0。

测试使用临时目录里的真实 SQLite 库，全部经真实 HTTP 分发（X-Session-Token），
不触碰 v2.db、不触碰 assets/real/library.db。
"""
from __future__ import annotations

import json
import os
import sys
from uuid import uuid4

import pytest
from sqlalchemy import select

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from scripts.seed_learning_demo import seed_learning_demo
from src.api.app import V2Application
from src.auth.seed import SEED_PASSWORD, SEED_TENANT
from src.contracts import ContractError, FailCode, TrustedContext
from src.contracts.schemas import CreateTaskInput
from src.persistence.learning_models import ReadingRow
from src.persistence.models import (
    PublishedTaskRow, TaskClaimRow, TaskReviewRow, TrainingProgressEventRow,
)
from src.tasks.claim import ClaimService, task_steps
from src.tasks.publish import PublishService
from src.tasks.reader import TeacherSubmissionReader
from src.tasks.review import ReviewService

#: 学生两步实训文字的专属标记：只要响应体里出现其中之一，就说明详情接口把
#: 学生提交原文读出来了；私人笔记的标记则必须**永不**出现。
MARK_STEP_1 = "TRAIN-TEXT-STEP1-机器人回零校准完成"
MARK_STEP_2 = "TRAIN-TEXT-STEP2-安全围栏复位并记录"
MARK_NOTE = "PRIVATE-NOTE-只写给自己看的读书笔记"

C1 = "C1-SYN"


# ---------------------------------------------------------------------------
# 夹具与工具
# ---------------------------------------------------------------------------
@pytest.fixture
def app(tmp_path, monkeypatch):
    """真实应用 + 合成学习种子（C1 有 teacher_a / student_a）。"""
    monkeypatch.setenv("V2_ENV", "development")
    monkeypatch.setenv("V2_AUTH_MODE", "real")
    application = V2Application(str(tmp_path / "core.db"), str(tmp_path / "ckpt.db"),
                                str(tmp_path / "trace.jsonl"), rag_source="none")
    seed_learning_demo(application.Session)
    return application


def call(app, path, token="", data=None):
    status, _, body = app.dispatch(
        "GET" if data is None else "POST", path, {"X-Session-Token": token},
        json.dumps(data).encode() if data is not None else b"")
    return status, json.loads(body)


def login(app, name):
    status, output = call(app, "/api/auth/login",
                          data={"username": name, "password": SEED_PASSWORD})
    assert status == 200, output
    return output["token"]


def ctx(user_id, role, classes=None, tenant=SEED_TENANT):
    return TrustedContext.from_session(user_id, role, tenant,
                                       classes or [C1], "TRC-TO05", "REQ-TO05")


def rob201_first_task(session_factory):
    """种子里的第一课任务（C1 / ROB-201 / 第 1 课次）。"""
    with session_factory() as s:
        return s.execute(select(PublishedTaskRow).where(
            PublishedTaskRow.class_id == C1,
            PublishedTaskRow.course_code == "ROB-201",
            PublishedTaskRow.status == "published",
        ).order_by(PublishedTaskRow.version.asc(), PublishedTaskRow.id.asc())).scalars().first()


def claim_of(session_factory, task_version_id):
    with session_factory() as s:
        return s.execute(select(TaskClaimRow).where(
            TaskClaimRow.task_version_id == task_version_id)).scalars().first()


def add_step_records(session_factory, claim, texts):
    """直接落库实训文字（模拟学生提交前的各步骤记录）。

    为什么直接写行而不走 ClaimService.record_progress：种子里的 claim 已经
    submitted，record_progress 对已提交任务会 409（这是刻意的终态保护）。
    本测试要验证的是**读取侧**能否读回学生提交的文字，因此按表结构写入与
    record_progress 完全一致的字段。
    """
    with session_factory() as s:
        for index, text in enumerate(texts, start=1):
            s.add(TrainingProgressEventRow(
                event_id="EVT-TO05-%s-%d" % (claim.claim_id, index),
                operation_id="OP-TO05-%s-%d" % (claim.claim_id, index),
                training_run_id=claim.training_run_id,
                user_id=claim.user_id,
                task_version_id=claim.task_version_id,
                step_no=index, event="step_done", note=text,
                created_at="2026-12-01T0%d:00:00+00:00" % index))
        s.commit()


def add_private_note(session_factory, lesson_id, text):
    """写一条学生私人阅读笔记（learning_reading.notes）。"""
    with session_factory() as s:
        s.add(ReadingRow(tenant_id=SEED_TENANT, user_id="U-STUD-A",
                         lesson_id=lesson_id, page=1, visited=[1],
                         notes={"p1": text}, revision=1,
                         updated_at="2026-12-01T00:00:00+00:00"))
        s.commit()


def lesson_id_of(session_factory, task_version_id):
    with session_factory() as s:
        row = s.execute(select(PublishedTaskRow).where(
            PublishedTaskRow.task_version_id == task_version_id)).scalars().first()
        return row.published_task_id


# ---------------------------------------------------------------------------
# PRD-01：提交详情只读接口
# ---------------------------------------------------------------------------
def test_detail_returns_locked_version_texts_and_missing_steps(app):
    """教师按 claim_id 读回：锁定版本 + 两步实训原文 + 缺项标记。"""
    teacher = login(app, "teacher_a")
    task = rob201_first_task(app.Session)
    claim = claim_of(app.Session, task.task_version_id)
    assert claim is not None and claim.status == "submitted"

    add_step_records(app.Session, claim, [MARK_STEP_1, MARK_STEP_2])
    add_private_note(app.Session, lesson_id_of(app.Session, task.task_version_id), MARK_NOTE)

    status, body = call(app, "/api/teacher/submissions/" + claim.claim_id, teacher)
    assert status == 200, body

    # 锁定的版本快照必须就是学生领取的那一版。
    assert body["claim_id"] == claim.claim_id
    assert body["task_version_id"] == task.task_version_id
    assert body["version_no"] == int(task.version)
    assert body["class_id"] == C1
    # 两步实训文字逐字读回，且时间戳随行返回。
    texts = [r["note"] for step in body["steps"] for r in step["records"]]
    assert MARK_STEP_1 in texts and MARK_STEP_2 in texts
    assert body["steps"][0]["submitted"] is True
    assert body["steps"][1]["submitted"] is True
    assert body["steps"][0]["records"][0]["created_at"]
    # 两步都交了 -> 没有缺项。
    assert body["missing_steps"] == []
    assert body["complete"] is True
    # 未判定前 review 为 None（"未核验"不是"核验未通过"）。
    assert body["review"] is None


def test_detail_flags_missing_steps_when_student_skipped_one(app):
    """只交第一步时，第二步必须被明确标成缺项。"""
    teacher = login(app, "teacher_a")
    task = rob201_first_task(app.Session)
    claim = claim_of(app.Session, task.task_version_id)
    add_step_records(app.Session, claim, [MARK_STEP_1])

    status, body = call(app, "/api/teacher/submissions/" + claim.claim_id, teacher)
    assert status == 200, body
    assert body["missing_steps"] == [2]
    assert body["complete"] is False
    assert body["steps"][1]["submitted"] is False
    assert body["steps"][1]["records"] == []


def test_detail_still_shows_version_1_after_teacher_publishes_version_2(app):
    """改版后回读原 claim_id，仍精准看到第 1 版的步骤（PRD-01 核心）。"""
    teacher_token = login(app, "teacher_a")
    teacher_ctx = ctx("U-TEACH-A", "teacher")
    task = rob201_first_task(app.Session)
    claim = claim_of(app.Session, task.task_version_id)
    add_step_records(app.Session, claim, [MARK_STEP_1, MARK_STEP_2])
    original_steps = [st.title for st in task_steps(task)]
    original_tv = task.task_version_id

    # 教师发布同名任务的第 2 版：标题相同、步骤标题不同。
    publish = PublishService(app.Session)
    draft = publish.create_task(teacher_ctx, CreateTaskInput(
        class_id=C1, course_code="ROB-201", title=task.title,
        goal="第二版实训目标",
        steps=[{"title": "第二版步骤A", "detail": "改版后的要求"},
               {"title": "第二版步骤B", "detail": "改版后的要求"}],
    ), operation_id=uuid4().hex)
    second = publish.publish_task(teacher_ctx, draft["task_id"],
                                  operation_id=uuid4().hex)
    assert second["task_version_id"] != original_tv

    status, body = call(app, "/api/teacher/submissions/" + claim.claim_id, teacher_token)
    assert status == 200, body
    # 关键：仍是第 1 版，不是最新发布的第 2 版。
    assert body["task_version_id"] == original_tv
    assert body["version_no"] == int(task.version)
    assert [step["title"] for step in body["steps"]] == original_steps
    assert "第二版步骤A" not in [step["title"] for step in body["steps"]]
    texts = [r["note"] for step in body["steps"] for r in step["records"]]
    assert MARK_STEP_1 in texts and MARK_STEP_2 in texts


def test_detail_never_leaks_private_reading_notes(app):
    """学生的私人阅读笔记绝不出现（TO-05 硬性红线）。"""
    teacher = login(app, "teacher_a")
    task = rob201_first_task(app.Session)
    claim = claim_of(app.Session, task.task_version_id)
    add_step_records(app.Session, claim, [MARK_STEP_1, MARK_STEP_2])
    add_private_note(app.Session, lesson_id_of(app.Session, task.task_version_id), MARK_NOTE)

    # 先证明笔记确实在库里（否则"没泄露"可能只是因为压根没写进去）。
    with app.Session() as s:
        stored = s.execute(select(ReadingRow)).scalars().all()
        assert any(MARK_NOTE in json.dumps(r.notes, ensure_ascii=False) for r in stored)

    status, body = call(app, "/api/teacher/submissions/" + claim.claim_id, teacher)
    assert status == 200, body
    raw = json.dumps(body, ensure_ascii=False)
    assert MARK_NOTE not in raw
    assert "notes" not in raw
    # 也不泄露明文学生 id（只给脱敏 hash）。
    assert claim.user_id not in raw
    assert body["student"]["user_hash"]


def test_detail_rejects_non_owning_teacher_and_cross_tenant(app):
    """非任课教师 / 跨租户一律 403，且不泄露 claim 是否存在。"""
    other_teacher = login(app, "teacher_b")   # C2 的教师
    student = login(app, "student_a")
    task = rob201_first_task(app.Session)
    claim = claim_of(app.Session, task.task_version_id)
    path = "/api/teacher/submissions/" + claim.claim_id

    # 跨班教师 403；学生 403（学生根本不该调这个接口）。
    assert call(app, path, other_teacher)[0] == 403
    assert call(app, path, student)[0] == 403

    # 跨租户：同 user_id 但不同租户 -> 403（不是 404，也不是 200）。
    alien = ctx("U-TEACH-A", "teacher", tenant="TEN-OTHER")
    reader = TeacherSubmissionReader(app.Session)
    with pytest.raises(ContractError) as info:
        reader.submission_detail(alien, claim.claim_id)
    assert info.value.fail_code == FailCode.FAIL_AUTHZ

    # 不存在的 claim_id -> 404（存在性判定与权限判定分开）。
    assert call(app, "/api/teacher/submissions/CL-NOT-EXIST", login(app, "teacher_a"))[0] == 404


def test_detail_is_read_only(app):
    """详情接口只读：调用前后相关表的行数与内容完全不变。"""
    teacher = login(app, "teacher_a")
    task = rob201_first_task(app.Session)
    claim = claim_of(app.Session, task.task_version_id)
    add_step_records(app.Session, claim, [MARK_STEP_1])

    def snapshot():
        with app.Session() as s:
            return (
                tuple(s.execute(select(TaskClaimRow.status, TaskClaimRow.submitted_at)
                                .where(TaskClaimRow.claim_id == claim.claim_id)).first()),
                len(s.execute(select(TaskReviewRow)).scalars().all()),
                len(s.execute(select(TrainingProgressEventRow)).scalars().all()),
            )

    before = snapshot()
    assert call(app, "/api/teacher/submissions/" + claim.claim_id, teacher)[0] == 200
    assert snapshot() == before


# ---------------------------------------------------------------------------
# PRD-02：201 笔积压的先筛后分页
# ---------------------------------------------------------------------------
def _review_all(app, teacher_ctx, claim_ids):
    """把给定 claim 全部核验通过。

    必须分批：ReviewService 的单批上限是 MAX_BATCH_ITEMS=100，一次塞 200 条会
    被 FAIL_SCHEMA 拒绝（那是刻意的背压保护，本测试不改它）。
    """
    review_service = ReviewService(app.Session)
    done = 0
    for start in range(0, len(claim_ids), 100):
        chunk = claim_ids[start:start + 100]
        out = review_service.submit_batch(
            teacher_ctx,
            [{"claim_id": c, "verdict": "verified", "comment": "已审"} for c in chunk],
            operation_id=uuid4().hex)
        done += out["success"]
    return done


def _sweep(app, base, teacher, limit=50):
    """按页遍历整个队列，返回 (有序 claim_id 列表, 页数)。

    这是比"某一条落在第几页"更强的断言：稳定排序 + 正确分页意味着**全量翻页
    既不重复也不遗漏**，而任何一条记录都必然恰好出现一次。
    """
    ids, offset, pages = [], 0, 0
    while True:
        status, page = call(app, base + "&limit=%d&offset=%d" % (limit, offset), teacher)
        assert status == 200, page
        ids.extend(row["claim_id"] for row in page["submissions"])
        pages += 1
        if not page["has_more"] or not page["submissions"]:
            break
        offset += limit
        assert pages < 100, "分页未收敛"
    return ids, pages


def _pending_ids(app, teacher_ctx):
    """当前 C1 里所有待审 claim_id（用于把种子自带的那条也算进来）。"""
    reader = TeacherSubmissionReader(app.Session)
    page = reader.submission_backlog(teacher_ctx, expand_classes(C1),
                                     status="pending", limit=200, offset=0)
    return [row["claim_id"] for row in page["submissions"]]


def expand_classes(class_id):
    from src.contracts.class_ids import expand
    return expand(class_id)


def _make_backlog(app, *, total=201):
    """造 total 笔已提交领取：第 1 笔未审，其余已审（复现 PRD-02 现场）。

    先把种子自带的待审提交归一化（核验掉），否则 pending_total 里会混进一条
    与本次场景无关的历史记录，无法精确断言"待审数 == 1"。
    返回 (task_version_id, 本次创建的 claim_id 列表, 归一化前的已审基线数)。
    """
    teacher_ctx = ctx("U-TEACH-A", "teacher")
    pre_existing = _pending_ids(app, teacher_ctx)
    if pre_existing:
        _review_all(app, teacher_ctx, pre_existing)
    # 基线必须在**归一化之后**采样：归一化本身会把种子自带的待审提交变成已审，
    # 在它之前采样会让后续断言多算或少算那一条。
    with app.Session() as s:
        baseline_reviewed = len(s.execute(select(TaskReviewRow)).scalars().all())

    publish = PublishService(app.Session)
    claimer = ClaimService(app.Session)
    draft = publish.create_task(teacher_ctx, CreateTaskInput(
        class_id=C1, course_code="ROB-201", title="积压回归任务",
        goal="构造 201 笔提交",
        steps=[{"title": "第一步", "detail": ""}, {"title": "第二步", "detail": ""}],
    ), operation_id=uuid4().hex)
    task = publish.publish_task(teacher_ctx, draft["task_id"], operation_id=uuid4().hex)
    tv = task["task_version_id"]

    claims = []
    for index in range(total):
        student_ctx = ctx("U-BULK-%03d" % index, "student")
        claimed = claimer.claim(student_ctx, tv, operation_id=uuid4().hex)
        claimer.submit(student_ctx, tv, operation_id=uuid4().hex)
        claims.append(claimed["claim_id"])

    # 最早那一笔（第 1 笔）保持未审；其余 total-1 笔写入核验行。
    assert _review_all(app, teacher_ctx, claims[1:]) == total - 1
    return tv, claims, baseline_reviewed


def test_backlog_pending_total_counts_past_the_200_window(app):
    """201 笔里只有最早 1 笔未审：待审数必须是 1，不是 0。"""
    teacher = login(app, "teacher_a")
    tv, claims, baseline = _make_backlog(app, total=201)
    oldest = claims[0]

    status, body = call(app, "/api/teacher/workbench?class_id=" + C1, teacher)
    assert status == 200, body

    # 核心断言：旧实现在这里会返回 0（最早那条掉出 200 条窗口）。
    assert body["pending_total"] == 1
    # reviewed_total = 归一化掉的历史记录 + 本次 200 笔
    assert body["reviewed_total"] == baseline + 200
    # 待审那条必须能被直接读出，而不是"总数说有、列表里找不到"。
    # 它是最早提交的那一条，按 submitted_at 倒序时落在最后一页 —— 这是分页的
    # 正确行为；"能读到"由 status=pending 这个筛选口径保证，与页大小无关。
    status, only_pending = call(app, "/api/teacher/workbench?class_id=" + C1
                                + "&status=pending", teacher)
    assert status == 200, only_pending
    assert [row["claim_id"] for row in only_pending["submissions"]] == [oldest]
    # 全量翻页：既不重复也不遗漏，且待审那条恰好出现一次。
    ids, pages = _sweep(app, "/api/teacher/workbench?class_id=" + C1, teacher)
    assert len(ids) == body["total"] == len(set(ids))
    assert ids.count(oldest) == 1
    assert pages == (body["total"] + 49) // 50


def test_backlog_status_filter_and_pagination_are_stable(app):
    """status=pending/reviewed/all 三个口径与分页都要自洽。"""
    teacher = login(app, "teacher_a")
    tv, claims, baseline = _make_backlog(app, total=201)
    oldest = claims[0]
    base = "/api/teacher/workbench?class_id=" + C1

    # 默认（不传 status）= all：分页取第 1 页。
    status, page1 = call(app, base + "&limit=50&offset=0", teacher)
    assert status == 200, page1
    assert page1["status"] == "all"
    assert page1["returned"] == 50
    # 口径自洽：total 必须等于待审数 + 已审数，不存在第三种提交。
    assert page1["total"] == page1["pending_total"] + page1["reviewed_total"]
    assert page1["total"] == baseline + 201
    assert page1["has_more"] is True

    status, page2 = call(app, base + "&limit=50&offset=50", teacher)
    assert status == 200
    # 翻页不重叠：两页的 claim_id 交集必须为空。
    ids1 = {row["claim_id"] for row in page1["submissions"]}
    ids2 = {row["claim_id"] for row in page2["submissions"]}
    assert not (ids1 & ids2)

    # 只看待审：只有那 1 条，且能一页读完。
    status, only_pending = call(app, base + "&status=pending", teacher)
    assert status == 200
    assert only_pending["pending_total"] == 1
    assert only_pending["total"] == 1
    assert [row["claim_id"] for row in only_pending["submissions"]] == [oldest]
    assert only_pending["has_more"] is False
    # 全量翻页自洽：无重复、无遗漏、待审那条恰好一次。
    ids, pages = _sweep(app, base, teacher)
    assert len(ids) == page1["total"] == len(set(ids))
    assert ids.count(oldest) == 1

    # 只看已审的完整翻页：恰好 baseline+200 条，且不含待审那条。
    reviewed_ids, reviewed_pages = _sweep(app, base + "&status=reviewed", teacher)
    assert len(reviewed_ids) == baseline + 200 == len(set(reviewed_ids))
    assert oldest not in reviewed_ids

    # 只看已审：越过末页（offset >= 总数）必须返回空且 has_more=False，
    # 而不是把最后一页再吐一遍。
    status, reviewed = call(app, base + "&status=reviewed&limit=50&offset="
                            + str(baseline + 200), teacher)
    assert status == 200, reviewed
    assert reviewed["reviewed_total"] == baseline + 200
    assert reviewed["returned"] == 0
    assert reviewed["has_more"] is False
    status, reviewed_first = call(app, base + "&status=reviewed&limit=50", teacher)
    assert reviewed_first["returned"] == 50 and reviewed_first["has_more"] is True


def test_backlog_pending_drops_to_zero_after_review(app):
    """审完那唯一一条待审后，待审数必须归 0。"""
    teacher = login(app, "teacher_a")
    tv, claims, baseline = _make_backlog(app, total=201)
    base = "/api/teacher/workbench?class_id=" + C1
    assert call(app, base, teacher)[1]["pending_total"] == 1

    status, out = call(app, "/api/teacher/reviews/batch", teacher, {
        "operation_id": uuid4().hex,
        "items": [{"claim_id": claims[0], "verdict": "rejected", "comment": "退回重做"}],
    })
    assert status == 200 and out["items"][0]["result"] == "success", out

    status, body = call(app, base, teacher)
    assert status == 200, body
    assert body["pending_total"] == 0
    assert body["reviewed_total"] == baseline + 201
    assert [row for row in body["submissions"] if row["review"] is None] == []


def test_backlog_rejects_invalid_status_limit_and_offset(app):
    """非法过滤参数一律 400，绝不静默退化成 all / 默认页大小。"""
    teacher = login(app, "teacher_a")
    base = "/api/teacher/workbench?class_id=" + C1
    assert call(app, base + "&status=bogus", teacher)[0] == 400
    assert call(app, base + "&limit=0", teacher)[0] == 400
    assert call(app, base + "&limit=999", teacher)[0] == 400
    assert call(app, base + "&limit=abc", teacher)[0] == 400
    assert call(app, base + "&offset=-1", teacher)[0] == 400


def test_backlog_keeps_backward_compatible_row_shape(app):
    """向后兼容：既有 submissions 行字段与类型保持不变。"""
    teacher = login(app, "teacher_a")
    status, body = call(app, "/api/teacher/workbench?class_id=" + C1, teacher)
    assert status == 200, body
    # 新增字段（增量扩展）。
    for key in ("pending_total", "reviewed_total", "total", "returned",
                "limit", "offset", "has_more", "status"):
        assert key in body, key
    # 旧字段一个都不能少。
    rows = body["submissions"]
    assert rows
    for row in rows:
        for key in ("claim_id", "version", "title", "student", "submitted_at", "review"):
            assert key in row, key


def test_backlog_excludes_unsubmitted_claims(app):
    """只领取未提交的记录不进教师队列（教师只关心交上来的）。"""
    teacher = login(app, "teacher_a")
    teacher_ctx = ctx("U-TEACH-A", "teacher")
    publish = PublishService(app.Session)
    claimer = ClaimService(app.Session)
    draft = publish.create_task(teacher_ctx, CreateTaskInput(
        class_id=C1, course_code="ROB-201", title="未提交不应出现",
        goal="只领取不提交", steps=[{"title": "第一步", "detail": ""}],
    ), operation_id=uuid4().hex)
    task = publish.publish_task(teacher_ctx, draft["task_id"], operation_id=uuid4().hex)
    claimed = claimer.claim(ctx("U-LAZY-1", "student"), task["task_version_id"],
                            operation_id=uuid4().hex)

    status, body = call(app, "/api/teacher/workbench?class_id=" + C1, teacher)
    assert status == 200, body
    assert claimed["claim_id"] not in {row["claim_id"] for row in body["submissions"]}

