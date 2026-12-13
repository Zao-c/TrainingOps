# -*- coding: utf-8 -*-
"""V2-D01-A：教师任务发布模块的验收测试（单元 + 真实 HTTP）。

覆盖 Lead 逐条验收的硬性规则：
  1. 教师创建草稿 -> status=draft，学生不可见
  2. 发布 -> 本班学生 GET /api/lesson 立即可见（复用 get_lesson_task 三段式）
  3. 跨班教师创建/发布 -> 403 FAIL_AUTHZ
  4. 重复发布同一 task -> 409 FAIL_VERSION_CONFLICT
  5. 不存在的 task_id -> 404 FAIL_NOT_FOUND
  6. 创建/发布各写一条 audit_records（同事务，action 名冻结）
  7. operation_id 幂等：重复提交返回既有结果，不二次 INSERT、不写第二条审计
  8. 请求体出现身份字段 -> FAIL_SCHEMA(400)
  9. 完成情况：领取/提交/完成率由真实行计算
 10. 真实 HTTP：make_server + X-Session-Token 跑通教师发布链路

测试全部使用临时目录里的真实 SQLite 库（create_all 建表），不触碰 v2.db。
"""
from __future__ import annotations

import json
import os
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from sqlalchemy import func, select

from src.contracts import (
    ContractError, CreateTaskInput, FailCode, TaskStepInput, TrustedContext,
)
from src.persistence import (
    TrainingRepository, init_db, make_engine, make_session_factory, seed_synthetic_p01,
)
from src.persistence.models import (
    AuditRecordRow, PublishedTaskRow, TaskClaimRow, TrainingProgressEventRow,
)
from src.persistence.seed import SYN
from src.tasks.publish import (
    ACTION_CREATE, ACTION_PUBLISH, STATUS_DRAFT, STATUS_PUBLISHED, PublishService,
)


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------
@pytest.fixture()
def repo(tmp_path):
    """真实 SQLite 库 + 合成种子（C1 已有一条 TV-SYN-001 发布行）。"""
    eng = make_engine("sqlite:///" + str(tmp_path / "biz.db"))
    init_db(eng, seed_synthetic_p01)
    sf = make_session_factory(eng)
    return PublishService(sf), TrainingRepository(sf), sf


def teacher_ctx(class_id=None, user=None):
    return TrustedContext.from_session(
        user or SYN["teacher"], "teacher", SYN["tenant"],
        [class_id or SYN["class_1"]], "TRC-T", "REQ-T")


def student_ctx(class_id=None, user=None):
    return TrustedContext.from_session(
        user or SYN["student_a"], "student", SYN["tenant"],
        [class_id or SYN["class_1"]], "TRC-S", "REQ-S")


def make_payload(**kw):
    base = dict(class_id=SYN["class_1"], course_code="ROB-OFL",
                title="轨迹规划练习", goal="完成工业机器人轨迹规划",
                steps=[TaskStepInput(title="读取任务书", detail="确认工件坐标系"),
                       TaskStepInput(title="轨迹规划", detail="绘制路径")],
                requirements="提交程序文件", deadline="2026-12-31")
    base.update(kw)
    return CreateTaskInput(**base)


def audit_count(sf, action=None):
    with sf() as s:
        q = select(func.count(AuditRecordRow.id))
        if action:
            q = q.where(AuditRecordRow.action == action)
        return int(s.execute(q).scalar_one())


# ---------------------------------------------------------------------------
# 1) 创建草稿：落库为 draft，且学生不可见
# ---------------------------------------------------------------------------
def test_create_task_writes_draft_row(repo):
    svc, _repo, sf = repo
    out = svc.create_task(teacher_ctx(), make_payload())
    assert out["status"] == STATUS_DRAFT
    assert out["created"] is True
    assert out["task_id"].startswith("T-")
    with sf() as s:
        row = s.execute(select(PublishedTaskRow).where(
            PublishedTaskRow.task_id == out["task_id"])).scalars().first()
        assert row is not None
        assert row.status == STATUS_DRAFT
        assert row.title == "轨迹规划练习"
        assert row.course_code == "ROB-OFL"
        assert row.created_by == SYN["teacher"]
        assert row.tenant_id == SYN["tenant"]


def test_draft_is_not_visible_to_student(repo):
    """草稿对同班学生等价于不存在（get_lesson_task 第零段草稿隔离）。"""
    svc, rp, _sf = repo
    draft = svc.create_task(teacher_ctx(), make_payload(title="未发布草稿"))
    # 学生默认路径仍拿到种子里已发布的 TV-SYN-001，绝不是草稿
    out = rp.get_lesson_task(student_ctx())
    assert out.task_version_id != draft["task_version_id"]
    assert out.task_version_id == SYN["task_version"]


# ---------------------------------------------------------------------------
# 2) 发布：本班学生立即可见（Lead 验收第 1 条）
# ---------------------------------------------------------------------------
def test_publish_makes_task_visible_to_own_class(repo):
    svc, rp, _sf = repo
    draft = svc.create_task(teacher_ctx(), make_payload())
    pub = svc.publish_task(teacher_ctx(), draft["task_id"])
    assert pub["status"] == STATUS_PUBLISHED
    assert pub["created"] is True
    assert pub["task_version_id"].startswith("TV-")
    assert pub["version"] >= 2  # 种子行 version=1，新任务必须更高

    out = rp.get_lesson_task(student_ctx())
    assert out.task_version_id == pub["task_version_id"]
    assert out.goal == "完成工业机器人轨迹规划"
    assert len(out.steps) == 2


def test_publish_keeps_other_class_unaffected(repo):
    """发布到 C1 不得打断 C2（D5 三段式语义不能被破坏）。"""
    svc, rp, sf = repo
    # 给 C2 造一条已发布行
    with sf() as s:
        s.add(PublishedTaskRow(
            task_version_id="TV-SYN-C2-001", published_task_id="PT-SYN-C2-001",
            class_id=SYN["class_2"], goal="C2 任务",
            steps_json=json.dumps([{"step_no": 1, "title": "读", "detail": ""}],
                                  ensure_ascii=False),
            material_refs_json="[]", version=1, status="published"))
        s.commit()
    draft = svc.create_task(teacher_ctx(), make_payload())
    svc.publish_task(teacher_ctx(), draft["task_id"])

    c2 = TrustedContext.from_session(SYN["student_b"], "student", SYN["tenant"],
                                     [SYN["class_2"]], "T", "R")
    assert rp.get_lesson_task(c2).task_version_id == "TV-SYN-C2-001"


# ---------------------------------------------------------------------------
# 3) 跨班 -> 403
# ---------------------------------------------------------------------------
def test_create_cross_class_is_403(repo):
    svc, _repo, _sf = repo
    other = teacher_ctx(class_id=SYN["class_2"], user="U-SYN-T2")
    with pytest.raises(ContractError) as ei:
        svc.create_task(other, make_payload(class_id=SYN["class_1"]))
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ


def test_publish_cross_class_is_403(repo):
    svc, _repo, _sf = repo
    draft = svc.create_task(teacher_ctx(), make_payload())
    other = teacher_ctx(class_id=SYN["class_2"], user="U-SYN-T2")
    with pytest.raises(ContractError) as ei:
        svc.publish_task(other, draft["task_id"])
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ


def test_student_cannot_create_task(repo):
    svc, _repo, _sf = repo
    with pytest.raises(ContractError) as ei:
        svc.create_task(student_ctx(), make_payload())
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ


# ---------------------------------------------------------------------------
# 4) 重复发布 -> 409；不存在 -> 404
# ---------------------------------------------------------------------------
def test_republish_same_task_is_409(repo):
    svc, _repo, _sf = repo
    draft = svc.create_task(teacher_ctx(), make_payload())
    svc.publish_task(teacher_ctx(), draft["task_id"])
    with pytest.raises(ContractError) as ei:
        svc.publish_task(teacher_ctx(), draft["task_id"])
    assert ei.value.fail_code is FailCode.FAIL_VERSION_CONFLICT


def test_publish_unknown_task_is_404(repo):
    svc, _repo, _sf = repo
    with pytest.raises(ContractError) as ei:
        svc.publish_task(teacher_ctx(), "T-DOES-NOT-EXIST")
    assert ei.value.fail_code is FailCode.FAIL_NOT_FOUND


# ---------------------------------------------------------------------------
# 5) 审计：创建/发布各一条，同事务
# ---------------------------------------------------------------------------
def test_create_and_publish_write_audit_rows(repo):
    svc, _repo, sf = repo
    before_c = audit_count(sf, ACTION_CREATE)
    before_p = audit_count(sf, ACTION_PUBLISH)
    draft = svc.create_task(teacher_ctx(), make_payload())
    svc.publish_task(teacher_ctx(), draft["task_id"])
    assert audit_count(sf, ACTION_CREATE) == before_c + 1
    assert audit_count(sf, ACTION_PUBLISH) == before_p + 1
    with sf() as s:
        a = s.execute(select(AuditRecordRow).where(
            AuditRecordRow.action == ACTION_CREATE,
            AuditRecordRow.record_id == draft["task_id"])).scalars().first()
        assert a is not None
        assert a.actor_hash and len(a.actor_hash) == 12  # 脱敏，非明文 user_id
        assert SYN["teacher"] not in a.actor_hash


# ---------------------------------------------------------------------------
# 6) 幂等：operation_id 重复提交不二次 INSERT
# ---------------------------------------------------------------------------
def test_operation_id_idempotency(repo):
    svc, _repo, sf = repo
    with sf() as s:
        tasks_before = int(s.execute(select(func.count(PublishedTaskRow.id))).scalar_one())
    audits_before = audit_count(sf)

    a = svc.create_task(teacher_ctx(), make_payload(), operation_id="OP-IDEM-A")
    b = svc.create_task(teacher_ctx(), make_payload(), operation_id="OP-IDEM-A")
    assert a["created"] is True and b["created"] is False
    assert a["task_id"] == b["task_id"]

    p1 = svc.publish_task(teacher_ctx(), a["task_id"], operation_id="OP-IDEM-P")
    p2 = svc.publish_task(teacher_ctx(), a["task_id"], operation_id="OP-IDEM-P")
    assert p1["created"] is True and p2["created"] is False
    assert p1["task_version_id"] == p2["task_version_id"]

    with sf() as s:
        tasks_after = int(s.execute(select(func.count(PublishedTaskRow.id))).scalar_one())
    assert tasks_after == tasks_before + 1, "幂等重放不得多插任务行"
    assert audit_count(sf) == audits_before + 2, "幂等重放不得多写审计行"


# ---------------------------------------------------------------------------
# 7) 身份字段 -> FAIL_SCHEMA（HTTP 层行为，这里锁 handler）
# ---------------------------------------------------------------------------
def test_identity_fields_in_body_rejected_by_handler():
    from src.api.teacher_task_routes import TeacherTaskHandlers
    h = TeacherTaskHandlers(session_factory=None)
    with pytest.raises(ContractError) as ei:
        h.dispatch("POST", "/api/teacher/tasks", {}, teacher_ctx(),
                   {"user_id": "U-EVIL", "class_id": SYN["class_1"],
                    "title": "x", "goal": "y"})
    assert ei.value.fail_code is FailCode.FAIL_SCHEMA


# ---------------------------------------------------------------------------
# 8) 列表与完成情况
# ---------------------------------------------------------------------------
def test_list_tasks_includes_draft_and_published(repo):
    svc, _repo, _sf = repo
    d1 = svc.create_task(teacher_ctx(), make_payload(title="草稿一"))
    d2 = svc.create_task(teacher_ctx(), make_payload(title="草稿二"))
    svc.publish_task(teacher_ctx(), d2["task_id"])
    rows = svc.list_tasks(teacher_ctx(), SYN["class_1"])
    ids = {r["task_id"] for r in rows}
    assert d1["task_id"] in ids and d2["task_id"] in ids
    assert any(r["status"] == STATUS_PUBLISHED for r in rows)
    assert any(r["status"] == STATUS_DRAFT for r in rows)


def test_completions_counts_real_claims(repo):
    svc, _repo, sf = repo
    draft = svc.create_task(teacher_ctx(), make_payload())
    pub = svc.publish_task(teacher_ctx(), draft["task_id"])

    # 真实写入一条 claim + 一个已完成步骤
    with sf() as s:
        s.add(TaskClaimRow(
            claim_id="CLM-T1", operation_id="OP-CLM-T1",
            user_id=SYN["student_a"], tenant_id=SYN["tenant"],
            class_id=SYN["class_1"], task_version_id=pub["task_version_id"],
            published_task_id=pub["published_task_id"],
            training_run_id=SYN["run_a"], status="submitted",
            claimed_at="2026-11-12T00:00:00+00:00",
            submitted_at="2026-11-12T01:00:00+00:00"))
        s.add(TrainingProgressEventRow(
            event_id="EVT-T1", operation_id="OP-EVT-T1",
            training_run_id=SYN["run_a"], user_id=SYN["student_a"],
            task_version_id=pub["task_version_id"], step_no=1,
            event="step_done", note="", created_at="2026-11-12T00:30:00+00:00"))
        s.commit()

    out = svc.completions(teacher_ctx(), draft["task_id"])
    assert out["claimed_count"] == 1
    assert out["submitted_count"] == 1
    assert out["rows"][0]["completed_steps"] == 1
    assert out["rows"][0]["total_steps"] == 2
    assert out["rows"][0]["percent"] == 50


def test_completions_cross_class_is_403(repo):
    svc, _repo, _sf = repo
    draft = svc.create_task(teacher_ctx(), make_payload())
    other = teacher_ctx(class_id=SYN["class_2"], user="U-SYN-T2")
    with pytest.raises(ContractError) as ei:
        svc.completions(other, draft["task_id"])
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ


# ---------------------------------------------------------------------------
# 9) 真实 HTTP：make_server + X-Session-Token 跑通教师发布链路
# ---------------------------------------------------------------------------
@pytest.fixture()
def server(tmp_path):
    from src.api.app import V2Application, make_server
    app = V2Application(str(tmp_path / "biz.db"), str(tmp_path / "ckpt.db"),
                        str(tmp_path / "trace.jsonl"))
    srv = make_server(app, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield "http://127.0.0.1:" + str(srv.server_address[1]), app
    srv.shutdown()
    srv.server_close()
    th.join(timeout=5)


def test_http_teacher_publish_flow(server):
    """真实 HTTP：创建 -> 发布 -> 学生立即可见 -> 完成情况。"""
    import httpx
    base, _app = server
    H = {"X-Session-Token": "demo-teacher-1"}
    S = {"X-Session-Token": "demo-student-a"}
    with httpx.Client(base_url=base, timeout=20) as c:
        r = c.post("/api/teacher/tasks", headers=H, json={
            "class_id": SYN["class_1"], "course_code": "ROB-OFL",
            "title": "HTTP 发布任务", "goal": "HTTP 链路验证",
            "steps": [{"title": "第一步", "detail": "d1"}],
            "requirements": "r", "deadline": "2026-12-31"})
        assert r.status_code == 201, r.text
        body = r.json()
        task_id = body["task_id"]
        assert body["status"] == STATUS_DRAFT

        r2 = c.post("/api/teacher/tasks/" + task_id + "/publish", headers=H, json={})
        assert r2.status_code == 201, r2.text
        pub = r2.json()
        tv = pub["task_version_id"]

        # 本班学生 GET /api/lesson 立即看到刚发布的任务
        r3 = c.get("/api/lesson", headers=S)
        assert r3.status_code == 200, r3.text
        assert r3.json()["data"]["task_version_id"] == tv

        # 教师列表包含它
        r4 = c.get("/api/teacher/tasks", headers=H,
                   params={"class_id": SYN["class_1"]})
        assert r4.status_code == 200, r4.text
        assert any(t["task_id"] == task_id for t in r4.json()["tasks"])

        # 完成情况可查（尚无领取）
        r5 = c.get("/api/teacher/tasks/" + task_id + "/completions", headers=H)
        assert r5.status_code == 200, r5.text
        assert r5.json()["claimed_count"] == 0


def test_http_cross_class_publish_is_403(server):
    """demo-admin-1 的 scope 是 C1，用它发布 C2 的任务必须 403。"""
    import httpx
    base, app = server
    # 先用 C1 教师建一条 C1 草稿
    H = {"X-Session-Token": "demo-teacher-1"}
    with httpx.Client(base_url=base, timeout=20) as c:
        r = c.post("/api/teacher/tasks", headers=H, json={
            "class_id": SYN["class_1"], "title": "C1 任务", "goal": "g",
            "steps": [{"title": "s"}], "requirements": "", "deadline": ""})
        assert r.status_code == 201, r.text
        task_id = r.json()["task_id"]

        # 直接构造一个只含 C2 的教师会话，验证跨班 403
        from src.api import app as appmod
        appmod.DEMO_SESSIONS["demo-teacher-c2"] = {
            "user_id": "U-SYN-T2", "role": "teacher",
            "class_scope_ids": [SYN["class_2"]],
            "training_run_id": "", "task_version_id": SYN["task_version"],
            "label": "C2 教师（测试注入）"}
        try:
            r2 = c.post("/api/teacher/tasks/" + task_id + "/publish",
                        headers={"X-Session-Token": "demo-teacher-c2"}, json={})
            assert r2.status_code == 403, r2.text
            assert r2.json()["fail_code"] == "FAIL_AUTHZ"
        finally:
            appmod.DEMO_SESSIONS.pop("demo-teacher-c2", None)


def test_http_republish_is_409(server):
    import httpx
    base, _app = server
    H = {"X-Session-Token": "demo-teacher-1"}
    with httpx.Client(base_url=base, timeout=20) as c:
        r = c.post("/api/teacher/tasks", headers=H, json={
            "class_id": SYN["class_1"], "title": "重复发布", "goal": "g",
            "steps": [{"title": "s"}], "requirements": "", "deadline": ""})
        task_id = r.json()["task_id"]
        assert c.post("/api/teacher/tasks/" + task_id + "/publish",
                      headers=H, json={}).status_code == 201
        r2 = c.post("/api/teacher/tasks/" + task_id + "/publish", headers=H, json={})
        assert r2.status_code == 409, r2.text
        assert r2.json()["fail_code"] == "FAIL_VERSION_CONFLICT"


def test_http_identity_field_in_body_is_400(server):
    import httpx
    base, _app = server
    with httpx.Client(base_url=base, timeout=20) as c:
        r = c.post("/api/teacher/tasks",
                   headers={"X-Session-Token": "demo-teacher-1"},
                   json={"class_id": SYN["class_1"], "title": "x", "goal": "y",
                         "user_id": "U-EVIL"})
        assert r.status_code == 400, r.text
        assert r.json()["fail_code"] == "FAIL_SCHEMA"


def test_http_unknown_token_is_403(server):
    import httpx
    base, _app = server
    with httpx.Client(base_url=base, timeout=20) as c:
        r = c.post("/api/teacher/tasks", headers={"X-Session-Token": "no-such"},
                   json={"class_id": SYN["class_1"], "title": "x", "goal": "y"})
        assert r.status_code == 403, r.text
