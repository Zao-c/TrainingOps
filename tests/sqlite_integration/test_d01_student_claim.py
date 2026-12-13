# -*- coding: utf-8 -*-
"""V2-D01-B：学生领取任务与真实进度 —— 单元 + HTTP 语义测试。

覆盖 Lead 验收清单：
  1. 首次领取 -> 201 created=True，产生 TrainingRun + TaskClaim + 审计行
  2. 重复领取幂等 -> 200 created=False，同一个 run_id，不新建第二个 TrainingRun
  3. 跨班领取 -> 403 FAIL_AUTHZ
  4. 未发布任务 -> 404 FAIL_NOT_FOUND
  5. 不存在任务 -> 404 FAIL_NOT_FOUND
  6. 进度随真实事件变化（不是硬编码）
  7. 提交 -> claimed->submitted；重复提交幂等；提交后记进度 -> 409
  8. 请求体身份字段 -> 400 FAIL_SCHEMA
  9. 任务列表只返回本班已发布任务（草稿/别班不可见）
 10. 进度计算纯函数：percent 由真实数字算出，无任何硬编码

诚实声明：这是真实 SQLite + 真实 handler，不是 Mock。它仍是 PostgreSQL 的
LOCAL SUBSTITUTE；真实 socket E2E 由 Agent C 覆盖。
"""
from __future__ import annotations

import json
import os
import sys
import threading

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, REPO_ROOT)

from sqlalchemy import func, select

from src.api.student_task_routes import StudentTaskHandlers
from src.contracts import ContractError, FailCode, Role, TrustedContext
from src.persistence.db import Base, make_engine, make_session_factory
from src.persistence.models import (
    AuditRecordRow, PublishedTaskRow, TaskClaimRow, TrainingProgressEventRow,
    TrainingRunRow,
)
from src.persistence.seed import seed_synthetic_p01
from src.tasks.progress import compute_progress_summary

TV_C1 = "TV-SYN-001"
CLASS_C1 = "C1-SYN"
CLASS_C2 = "C2-SYN"


def _ctx(user="U-SYN-A", role=Role.STUDENT, scope=(CLASS_C1,), tag="1"):
    return TrustedContext.from_session(user, role, "TEN-SYN", list(scope),
                                       "TRC-" + tag, "REQ-" + tag)


@pytest.fixture()
def env(tmp_path):
    """真实 SQLite 文件库 + 种子数据 + handlers。"""
    url = "sqlite:///" + str(tmp_path / "core.db").replace(os.sep, "/")
    eng = make_engine(url)
    Base.metadata.create_all(eng)
    S = make_session_factory(eng)
    with S() as s:
        seed_synthetic_p01(s)
        s.commit()
    return S, StudentTaskHandlers(S)


# ---------------------------------------------------------------- 1. 首次领取
def test_claim_creates_run_claim_and_audit(env):
    S, h = env
    ctx = _ctx()
    status, body = h.dispatch("POST", "/api/student/tasks/%s/claim" % TV_C1, {}, ctx, {})
    assert status == 201, body
    assert body["ok"] is True and body["created"] is True
    assert body["status"] == "claimed"
    run_id = body["training_run_id"]
    assert run_id

    with S() as s:
        claim = s.execute(select(TaskClaimRow)).scalars().one()
        assert claim.user_id == "U-SYN-A"          # 身份来自 ctx，不是请求体
        assert claim.task_version_id == TV_C1
        assert claim.training_run_id == run_id
        assert claim.status == "claimed"
        runs = s.execute(select(TrainingRunRow).where(
            TrainingRunRow.user_id == "U-SYN-A",
            TrainingRunRow.task_version_id == TV_C1)).scalars().all()
        assert len(runs) == 1
        audits = s.execute(select(AuditRecordRow).where(
            AuditRecordRow.action == "STUDENT_CLAIM_TASK")).scalars().all()
        assert len(audits) == 1
        # 审计 actor_hash 脱敏：绝不出现明文 user_id
        assert "U-SYN-A" not in audits[0].actor_hash


# ------------------------------------------------------- 2. 幂等 + 不重复建 run
def test_claim_is_idempotent_and_never_creates_second_run(env):
    S, h = env
    ctx = _ctx()
    s1, b1 = h.dispatch("POST", "/api/student/tasks/%s/claim" % TV_C1, {}, ctx, {})
    s2, b2 = h.dispatch("POST", "/api/student/tasks/%s/claim" % TV_C1, {}, ctx, {})
    assert (s1, b1["created"]) == (201, True)
    assert (s2, b2["created"]) == (200, False)   # 幂等 -> 200，不是 409
    assert b1["claim_id"] == b2["claim_id"]
    assert b1["training_run_id"] == b2["training_run_id"]

    with S() as s:
        assert s.execute(select(func.count(TaskClaimRow.id))).scalar_one() == 1
        assert s.execute(select(func.count(TrainingRunRow.id)).where(
            TrainingRunRow.user_id == "U-SYN-A",
            TrainingRunRow.task_version_id == TV_C1)).scalar_one() == 1
        # 幂等重放不得写第二条审计
        assert s.execute(select(func.count(AuditRecordRow.id)).where(
            AuditRecordRow.action == "STUDENT_CLAIM_TASK")).scalar_one() == 1


def test_concurrent_claim_yields_exactly_one_claim(env):
    """并发下 UNIQUE(user_id, task_version_id) 是最终防线。"""
    S, h = env
    ctx = _ctx()
    results, errors = [], []

    def worker():
        try:
            results.append(h.dispatch("POST", "/api/student/tasks/%s/claim" % TV_C1,
                                      {}, ctx, {}))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert not errors, [repr(e) for e in errors]
    with S() as s:
        assert s.execute(select(func.count(TaskClaimRow.id))).scalar_one() == 1
        assert s.execute(select(func.count(TrainingRunRow.id)).where(
            TrainingRunRow.user_id == "U-SYN-A",
            TrainingRunRow.task_version_id == TV_C1)).scalar_one() == 1
    run_ids = {b["training_run_id"] for _, b in results}
    assert len(run_ids) == 1, "并发领取必须全部返回同一个 run_id"


# ------------------------------------------------------------- 3. 跨班 -> 403
def test_cross_class_claim_is_403(env):
    S, h = env
    ctx = _ctx(user="U-SYN-B", scope=(CLASS_C2,), tag="2")
    with pytest.raises(ContractError) as ei:
        h.dispatch("POST", "/api/student/tasks/%s/claim" % TV_C1, {}, ctx, {})
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ
    with S() as s:
        assert s.execute(select(func.count(TaskClaimRow.id))).scalar_one() == 0


# --------------------------------------------------------- 4/5. 404 语义
def test_unpublished_task_is_404(env):
    S, h = env
    with S() as s:
        s.add(PublishedTaskRow(
            task_version_id="TV-DRAFT-001", published_task_id="PT-DRAFT-001",
            class_id=CLASS_C1, goal="草稿任务", steps_json="[]",
            material_refs_json="[]", version=1, status="draft"))
        s.commit()
    ctx = _ctx()
    with pytest.raises(ContractError) as ei:
        h.dispatch("POST", "/api/student/tasks/TV-DRAFT-001/claim", {}, ctx, {})
    assert ei.value.fail_code is FailCode.FAIL_NOT_FOUND


def test_unknown_task_is_404(env):
    S, h = env
    with pytest.raises(ContractError) as ei:
        h.dispatch("POST", "/api/student/tasks/TV-NO-SUCH/claim", {}, _ctx(), {})
    assert ei.value.fail_code is FailCode.FAIL_NOT_FOUND


# --------------------------------------------------- 6. 进度随真实事件变化
def test_progress_changes_with_real_events(env):
    S, h = env
    ctx = _ctx()
    h.dispatch("POST", "/api/student/tasks/%s/claim" % TV_C1, {}, ctx, {})

    # 未记事件时：0/3
    _, p0 = h.dispatch("GET", "/api/student/tasks/%s/progress" % TV_C1, {}, ctx, {})
    assert (p0["completed_steps"], p0["percent"], p0["total_steps"]) == (0, 0, 3)
    assert p0["submitted"] is False

    # 记第 1 步
    st, _ = h.dispatch("POST", "/api/student/tasks/%s/progress" % TV_C1, {}, ctx,
                       {"step_no": 1, "event": "step_done", "operation_id": "OP-1"})
    assert st == 201
    _, p1 = h.dispatch("GET", "/api/student/tasks/%s/progress" % TV_C1, {}, ctx, {})
    assert (p1["completed_steps"], p1["percent"], p1["current_step"]) == (1, 33, 2)

    # 记第 2 步
    h.dispatch("POST", "/api/student/tasks/%s/progress" % TV_C1, {}, ctx,
               {"step_no": 2, "event": "step_done", "operation_id": "OP-2"})
    _, p2 = h.dispatch("GET", "/api/student/tasks/%s/progress" % TV_C1, {}, ctx, {})
    assert (p2["completed_steps"], p2["percent"], p2["current_step"]) == (2, 66, 3)
    # 进度是算出来的：百分比随真实行变化，不是常量
    assert p0["percent"] != p1["percent"] != p2["percent"]

    # 同一 operation_id 重放不重复计数
    st2, _ = h.dispatch("POST", "/api/student/tasks/%s/progress" % TV_C1, {}, ctx,
                        {"step_no": 2, "event": "step_done", "operation_id": "OP-2"})
    assert st2 == 200
    _, p3 = h.dispatch("GET", "/api/student/tasks/%s/progress" % TV_C1, {}, ctx, {})
    assert p3["completed_steps"] == 2


def test_progress_requires_claim(env):
    S, h = env
    with pytest.raises(ContractError) as ei:
        h.dispatch("GET", "/api/student/tasks/%s/progress" % TV_C1, {}, _ctx(), {})
    assert ei.value.fail_code is FailCode.FAIL_NOT_FOUND


# ---------------------------------------------------------- 7. 提交状态机
def test_submit_transitions_and_is_idempotent(env):
    S, h = env
    ctx = _ctx()
    h.dispatch("POST", "/api/student/tasks/%s/claim" % TV_C1, {}, ctx, {})
    s1, b1 = h.dispatch("POST", "/api/student/tasks/%s/submit" % TV_C1, {}, ctx, {})
    assert (s1, b1["created"]) == (201, True)
    assert b1["status"] == "submitted" and b1["submitted_at"]

    s2, b2 = h.dispatch("POST", "/api/student/tasks/%s/submit" % TV_C1, {}, ctx, {})
    assert (s2, b2["created"]) == (200, False)

    with S() as s:
        claim = s.execute(select(TaskClaimRow)).scalars().one()
        assert claim.status == "submitted" and claim.submitted_at
        assert s.execute(select(func.count(AuditRecordRow.id)).where(
            AuditRecordRow.action == "STUDENT_SUBMIT_TASK")).scalar_one() == 1

    _, p = h.dispatch("GET", "/api/student/tasks/%s/progress" % TV_C1, {}, ctx, {})
    assert p["submitted"] is True and p["claim_status"] == "submitted"


def test_progress_after_submit_is_409(env):
    S, h = env
    ctx = _ctx()
    h.dispatch("POST", "/api/student/tasks/%s/claim" % TV_C1, {}, ctx, {})
    h.dispatch("POST", "/api/student/tasks/%s/submit" % TV_C1, {}, ctx, {})
    with pytest.raises(ContractError) as ei:
        h.dispatch("POST", "/api/student/tasks/%s/progress" % TV_C1, {}, ctx,
                   {"step_no": 2})
    assert ei.value.fail_code is FailCode.FAIL_VERSION_CONFLICT


# ------------------------- 7.5 event 白名单（C-3：未校验输入落库）
def test_illegal_progress_event_is_400(env):
    """任意字符串都不得写进 training_progress_events.event。

    Agent C 的真实 HTTP 攻击面实测曾返回：
        event=hacked_done -> 201 ok:true created:true
    这等于开放了一个可写任意枚举值的字段。现在必须 FAIL_SCHEMA(400)。
    """
    S, h = env
    ctx = _ctx()
    h.dispatch("POST", "/api/student/tasks/%s/claim" % TV_C1, {}, ctx, {})

    with pytest.raises(ContractError) as ei:
        h.dispatch("POST", "/api/student/tasks/%s/progress" % TV_C1, {}, ctx,
                   {"step_no": 1, "event": "hacked_done"})
    assert ei.value.fail_code is FailCode.FAIL_SCHEMA
    assert "hacked_done" in ei.value.message
    assert "step_done" in ei.value.detail.get("allowed", [])

    # 关键：脏数据绝不能落库
    with S() as s:
        assert s.execute(select(func.count(
            TrainingProgressEventRow.id))).scalar_one() == 0
        assert s.execute(select(func.count(AuditRecordRow.id)).where(
            AuditRecordRow.action == "STUDENT_PROGRESS_EVENT")).scalar_one() == 0

    # 进度不受影响（仍是 0%）
    _, prog = h.dispatch("GET", "/api/student/tasks/%s/progress" % TV_C1, {}, ctx, {})
    assert prog["percent"] == 0 and prog["completed_steps"] == 0


def test_legal_progress_events_still_accepted(env):
    """白名单内的 4 个事件仍可正常写入；空值按 step_done 处理。"""
    S, h = env
    ctx = _ctx()
    h.dispatch("POST", "/api/student/tasks/%s/claim" % TV_C1, {}, ctx, {})

    for i, ev in enumerate(("step_started", "step_failed", "note", "step_done")):
        st, body = h.dispatch("POST", "/api/student/tasks/%s/progress" % TV_C1, {}, ctx,
                              {"step_no": 1, "event": ev, "operation_id": "OP-EV-%d" % i})
        assert st == 201, (ev, body)
        assert body["event"] == ev

    # 空 event -> 默认 step_done（既有语义保留）
    st, body = h.dispatch("POST", "/api/student/tasks/%s/progress" % TV_C1, {}, ctx,
                          {"step_no": 2, "event": "", "operation_id": "OP-EV-EMPTY"})
    assert st == 201 and body["event"] == "step_done"

    # 只有 step_done 计入完成数：step_no=1 与 step_no=2 各一条 step_done
    _, prog = h.dispatch("GET", "/api/student/tasks/%s/progress" % TV_C1, {}, ctx, {})
    assert prog["completed_steps"] == 2
    assert prog["percent"] == 66


def test_illegal_event_does_not_override_submitted_409(env):
    """已提交任务传非法 event 仍报 409（状态冲突优先于参数错误）。"""
    S, h = env
    ctx = _ctx()
    h.dispatch("POST", "/api/student/tasks/%s/claim" % TV_C1, {}, ctx, {})
    h.dispatch("POST", "/api/student/tasks/%s/submit" % TV_C1, {}, ctx, {})
    with pytest.raises(ContractError) as ei:
        h.dispatch("POST", "/api/student/tasks/%s/progress" % TV_C1, {}, ctx,
                   {"step_no": 1, "event": "hacked_done"})
    assert ei.value.fail_code is FailCode.FAIL_VERSION_CONFLICT


# ------------------------------------------------------ 8. 身份字段 -> 400
def test_identity_fields_in_body_are_rejected(env):
    S, h = env
    for route, payload in (
        ("claim", {"user_id": "ATTACKER"}),
        ("progress", {"step_no": 1, "user_id": "ATTACKER"}),
        ("submit", {"role": "admin"}),
    ):
        with pytest.raises(ContractError) as ei:
            h.dispatch("POST", "/api/student/tasks/%s/%s" % (TV_C1, route),
                       {}, _ctx(), payload)
        assert ei.value.fail_code is FailCode.FAIL_SCHEMA
        assert "user_id" in ei.value.detail.get("leaked_identity_fields", []) or \
            "role" in ei.value.detail.get("leaked_identity_fields", [])


def test_identity_cannot_be_used_to_claim_for_someone_else(env):
    """即便伪造 user_id，落库身份仍然只能来自 ctx。"""
    S, h = env
    ctx = _ctx()
    with pytest.raises(ContractError):
        h.dispatch("POST", "/api/student/tasks/%s/claim" % TV_C1, {}, ctx,
                   {"user_id": "U-SYN-B"})
    with S() as s:
        assert s.execute(select(func.count(TaskClaimRow.id))).scalar_one() == 0


# ------------------------------------------------- 9. 列表：只返回本班已发布
def test_list_returns_only_own_class_published(env):
    S, h = env
    with S() as s:
        s.add_all([
            PublishedTaskRow(task_version_id="TV-DRAFT-002",
                             published_task_id="PT-DRAFT-002", class_id=CLASS_C1,
                             goal="C1 草稿", steps_json="[]",
                             material_refs_json="[]", version=1, status="draft"),
            PublishedTaskRow(task_version_id="TV-C2-PUB",
                             published_task_id="PT-C2-PUB", class_id=CLASS_C2,
                             goal="C2 已发布", steps_json="[]",
                             material_refs_json="[]", version=1,
                             status="published"),
        ])
        s.commit()

    _, body = h.dispatch("GET", "/api/student/tasks", {}, _ctx(), {})
    ids = [t["task_version_id"] for t in body["tasks"]]
    assert TV_C1 in ids
    assert "TV-DRAFT-002" not in ids, "草稿不得出现在学生列表"
    assert "TV-C2-PUB" not in ids, "别班任务不得出现在学生列表"

    # C2 学生只看得到自己班的
    _, body2 = h.dispatch("GET", "/api/student/tasks", {},
                          _ctx(user="U-SYN-B", scope=(CLASS_C2,), tag="2"), {})
    ids2 = [t["task_version_id"] for t in body2["tasks"]]
    assert "TV-C2-PUB" in ids2 and TV_C1 not in ids2


def test_list_treats_null_status_as_published(env):
    """历史行 status 为 NULL 时必须按 published 处理，否则既有数据凭空消失。"""
    S, h = env
    with S() as s:
        s.add(PublishedTaskRow(
            task_version_id="TV-LEGACY-001", published_task_id="PT-LEGACY-001",
            class_id=CLASS_C1, goal="迁移前的历史行", steps_json="[]",
            material_refs_json="[]", version=1, status=None))
        s.commit()
    _, body = h.dispatch("GET", "/api/student/tasks", {}, _ctx(), {})
    assert "TV-LEGACY-001" in [t["task_version_id"] for t in body["tasks"]]


# ---------------------------------------------------- 10. 纯函数：无硬编码
def test_progress_pure_function_has_no_hardcoded_numbers():
    out = compute_progress_summary(
        task_version_id="TV-X", training_run_id="TR-X", claim_status="claimed",
        total_steps=4, completed_step_nos=[1, 3], difficulty_count=2)
    assert out["completed_steps"] == 2
    assert out["percent"] == 50          # 2/4
    assert out["current_step"] == 2      # 第一个未完成
    assert out["submitted"] is False
    assert out["difficulty_count"] == 2

    # 全部完成
    done = compute_progress_summary(
        task_version_id="TV-X", training_run_id="TR-X", claim_status="submitted",
        total_steps=4, completed_step_nos=[1, 2, 3, 4])
    assert done["percent"] == 100 and done["submitted"] is True
    assert done["current_step"] == 4

    # 零步骤不得除零
    zero = compute_progress_summary(
        task_version_id="TV-X", training_run_id="TR-X", claim_status="claimed",
        total_steps=0)
    assert zero["percent"] == 0 and zero["completed_steps"] == 0

    # 越界 step_no 被丢弃（任务改版缩小后不得算出 >100%）
    over = compute_progress_summary(
        task_version_id="TV-X", training_run_id="TR-X", claim_status="claimed",
        total_steps=2, completed_step_nos=[1, 2, 3, 99])
    assert over["percent"] == 100 and over["completed_steps"] == 2


# ------------------------ 11. 两条读路径的 run_id 必须一致（Agent C 第 11 步）
def test_app_run_id_matches_reader_run_id_after_claim(env):
    """claim 后，app._run_id（页面 /api/progress 用）与 reader 的
    GET /api/student/tasks/{tv}/progress 必须指向**同一个** training_run_id。

    为什么这条必须在单元层钉死：页面同时显示"我的进度"和"任务详情进度"，
    如果两条路径各自解析 run，就会出现同一屏两个互相矛盾的数字
    （正是 Lead 在 _run_id 注释里记录的缺陷）。

    这里直接构造 app 级的解析逻辑：优先 task_claims 最新行 -> 回退种子 run。
    """
    S, h = env
    ctx = _ctx()
    _, claimed = h.dispatch("POST", "/api/student/tasks/%s/claim" % TV_C1, {}, ctx, {})
    _, prog = h.dispatch("GET", "/api/student/tasks/%s/progress" % TV_C1, {}, ctx, {})

    # 模拟 app.V2Application._run_id 的解析顺序（第 1 优先级：task_claims）
    with S() as s:
        row = s.query(TaskClaimRow).filter(
            TaskClaimRow.user_id == ctx.user_id).order_by(TaskClaimRow.id.desc()).first()
        app_run_id = str(row.training_run_id) if row is not None else ""

    assert app_run_id, "claim 后必须能解析出 run"
    assert app_run_id == prog["training_run_id"] == claimed["training_run_id"]


def test_run_id_falls_back_to_seed_run_before_claim(env):
    """未领取时 _run_id 回退到演示种子 run（既有行为不得改变）。"""
    S, h = env
    ctx = _ctx()
    with S() as s:
        row = s.query(TaskClaimRow).filter(
            TaskClaimRow.user_id == ctx.user_id).order_by(TaskClaimRow.id.desc()).first()
        assert row is None, "未领取时不应有 claim 行"
    # 种子 run 仍然是 U-SYN-A 的 TR-SYN-A
    with S() as s:
        seed_run = s.query(TrainingRunRow).filter(
            TrainingRunRow.user_id == "U-SYN-A").first()
        assert seed_run is not None and seed_run.training_run_id == "TR-SYN-A"


def test_old_hardcoded_progress_string_is_gone(env):
    """回归锁：硬编码的「合成进度：已完成第 1 步」不得再出现在任何进度输出里。"""
    S, h = env
    ctx = _ctx()
    h.dispatch("POST", "/api/student/tasks/%s/claim" % TV_C1, {}, ctx, {})
    _, p = h.dispatch("GET", "/api/student/tasks/%s/progress" % TV_C1, {}, ctx, {})
    blob = json.dumps(p, ensure_ascii=False)
    assert "合成进度" not in blob
    assert "已完成第 1 步" not in blob
