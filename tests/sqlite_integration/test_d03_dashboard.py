# -*- coding: utf-8 -*-
"""V2-D03-A：教师工作台看板 API 的验收测试。

覆盖 Lead 冻结的 D-03 看板契约（docs/specs/D-03-DASHBOARD-CONTRACT.md v1）：
  1. 非教师（学生 token）-> 403 FAIL_AUTHZ
  2. 跨班 class_id / 跨班任务 -> 403 FAIL_AUTHZ（**绝不**退化成空列表/404）
  3. 空数据库 -> 所有计数为 0，且不是伪造的 0（每个指标都带 metrics 声明）
  4. 指标与**手写行**逐项一致（分子分母由测试自己数一遍）
  5. 领取率 / 提交率 / 完成率 / 核验率 四个率分母不同，绝不混用
  6. task_review_records 不存在 -> verified_source="not_available" 且值 0
     （契约反模式 #5：静默 0 是不允许的）
  7. task_review_records 存在 -> verified_source="database" 且真实计数
  8. 逾期：deadline 为空不算逾期；UTC 比较不能偏移 8 小时
  9. 非法 status / 非法日期 -> 400 FAIL_SCHEMA
 10. 响应体绝不出现明文 user_id（只给 sha256[:12]）
 11. 真实 HTTP：V2Application + X-Session-Token 跑通 5 个接口

测试全部使用临时目录里的真实 SQLite 库（create_all 建表），不触碰 v2.db、
不触碰 assets/real/library.db。
"""
from __future__ import annotations

import os
import sys
import threading
from datetime import datetime, timezone
from hashlib import sha256

import pytest
from sqlalchemy import select, text

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.contracts import ContractError, FailCode, TrustedContext
from src.persistence import init_db, make_engine, make_session_factory, seed_synthetic_p01
from src.persistence.models import (
    EnrollmentRow, PublishedTaskRow, TaskClaimRow, TrainingProgressEventRow,
)
from src.persistence.seed import SYN
from src.tasks.teacher_dashboard import (
    CONTRACT_VERSION, VERIFIED_SOURCE_TABLE, VERIFIED_SOURCE_UNAVAILABLE,
    TeacherDashboardService, parse_utc, user_hash,
)

C1 = SYN["class_1"]          # C1-SYN
C2 = SYN["class_2"]          # C2-SYN
TENANT = SYN["tenant"]

#: 契约 §3 规定的指标声明块**必填**字段（缺一不可，Agent C 会逐项核对）。
METRIC_FIELDS = {"name", "numerator", "denominator", "rate",
                 "status_definition", "rule", "source_table", "scope"}

#: 本轮加固新增的**附加**字段（Lead 复核后要求，契约 v1.1 将记录）。
#: 只允许出现在比率型指标上；计数型指标不应带这两个键。
RATE_EXTRA_FIELDS = {"over_100", "note"}

#: 比率型指标名（会出现"分子/分母"的才有 over_100 语义）。
RATE_METRIC_NAMES = {"M4_claim_rate", "M6_submitted", "M8_completion_rate"}

#: task_review_records 由 Agent B 的 TaskReviewRow 定义，init_db 会自动建表。
#: 测试里「表缺失」的场景用 drop_review_table() 主动构造（见该函数说明）。


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------
@pytest.fixture()
def db(tmp_path):
    """真实 SQLite 库 + 合成种子（C1 有 1 名学生 + 1 名教师）。"""
    eng = make_engine("sqlite:///" + str(tmp_path / "biz.db"))
    init_db(eng, seed_synthetic_p01)
    return eng, make_session_factory(eng)


@pytest.fixture()
def empty_db(tmp_path):
    """只有表结构、没有任何业务行 —— 用于验证"空数据全 0 不伪造"。"""
    eng = make_engine("sqlite:///" + str(tmp_path / "empty.db"))
    init_db(eng)  # 无 seed_fn：建表但不插行
    return eng, make_session_factory(eng)


@pytest.fixture()
def svc(db):
    _eng, sf = db
    return TeacherDashboardService(sf)


def teacher_ctx(class_ids=None, user=None):
    return TrustedContext.from_session(
        user or SYN["teacher"], "teacher", TENANT,
        class_ids or [C1], "TRC-T", "REQ-T")


def student_ctx(class_id=None, user=None):
    return TrustedContext.from_session(
        user or SYN["student_a"], "student", TENANT,
        [class_id or C1], "TRC-S", "REQ-S")


# ---------------------------------------------------------------------------
# 造数工具（测试自己手写行，再拿服务返回去对账）
# ---------------------------------------------------------------------------
def add_task(sf, *, tv, class_id=C1, tid="T-1", title="轨迹规划", status="published",
             deadline="", published_at="2026-11-01T00:00:00+00:00",
             steps=3):
    with sf() as s:
        s.add(PublishedTaskRow(
            task_version_id=tv, published_task_id="PT-" + tv, class_id=class_id,
            goal=title, task_id=tid, title=title, course_code="ROB-OFL",
            requirements="", deadline=deadline, status=status,
            created_at=published_at, published_at=published_at,
            steps_json=_steps_json(steps), material_refs_json="[]", version=1,
            created_by=SYN["teacher"], tenant_id=TENANT))
        s.commit()


def _steps_json(n):
    import json
    return json.dumps([{"step_no": i + 1, "title": "步骤%d" % (i + 1), "detail": ""}
                       for i in range(n)], ensure_ascii=False)


def add_enrollment(sf, user_id, class_id=C1, role="student"):
    with sf() as s:
        s.add(EnrollmentRow(user_id=user_id, class_id=class_id, role=role,
                            tenant_id=TENANT))
        s.commit()


def add_claim(sf, *, claim_id, user_id, tv, class_id=C1, status="claimed",
              claimed_at="2026-11-02T00:00:00+00:00", submitted_at=""):
    with sf() as s:
        s.add(TaskClaimRow(
            claim_id=claim_id, operation_id="OP-" + claim_id, user_id=user_id,
            tenant_id=TENANT, class_id=class_id, task_version_id=tv,
            published_task_id="PT-" + tv, training_run_id="TR-" + claim_id,
            status=status, claimed_at=claimed_at,
            submitted_at=submitted_at or None))
        s.commit()


def add_events(sf, run_id, tv, user_id, step_nos):
    with sf() as s:
        for i, n in enumerate(step_nos):
            s.add(TrainingProgressEventRow(
                event_id="EV-%s-%d" % (run_id, n), operation_id="OPE-%s-%d" % (run_id, n),
                training_run_id=run_id, user_id=user_id, task_version_id=tv,
                step_no=n, event="step_done", note="",
                created_at="2026-11-02T01:00:00+00:00"))
        s.commit()


def drop_review_table(eng):
    """删掉核验表，模拟「Agent B 尚未迁移」的旧库。

    为什么需要这个：Agent B 的 TaskReviewRow 已合入 models.py，init_db
    现在会自动建表。因此「表不存在」必须**主动构造**，否则无法证明
    verified_source="not_available" 这条契约要求真的成立。
    """
    with eng.begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS task_review_records"))


def add_review(sf, *, claim_id, tv, user_id, verdict="verified", class_id=C1):
    """用 Agent B 的真实 ORM 写一条核验判定行。"""
    from src.persistence.models import TaskReviewRow
    with sf() as s:
        s.add(TaskReviewRow(
            review_id="RV-" + claim_id, operation_id="OPR-" + claim_id,
            batch_id="BT-1", claim_id=claim_id, class_id=class_id,
            task_version_id=tv, user_id=user_id, verdict=verdict, comment="",
            reviewer_user_id=SYN["teacher"],
            reviewer_hash=user_hash(SYN["teacher"]),
            created_at="2026-11-03T00:00:00+00:00"))
        s.commit()


def by_name(metrics):
    """metrics[] -> {name: metric}，便于逐项断言。"""
    return {m["name"]: m for m in metrics}


# ---------------------------------------------------------------------------
# 1) 权限：非教师 -> 403
# ---------------------------------------------------------------------------
def test_student_cannot_read_dashboard(svc):
    """学生 token 调用任意看板接口都必须 403，且不是 404。"""
    for call in (
        lambda: svc.classes(student_ctx()),
        lambda: svc.tasks(student_ctx()),
        lambda: svc.task_detail(student_ctx(), "TASK-SYN-001"),
        lambda: svc.pending(student_ctx()),
        lambda: svc.student(student_ctx(), user_hash(SYN["student_a"])),
    ):
        with pytest.raises(ContractError) as ei:
            call()
        assert ei.value.fail_code is FailCode.FAIL_AUTHZ


def test_non_teacher_403_even_with_empty_db(empty_db):
    """空库也不能让非教师"看起来没数据"而放行。"""
    _eng, sf = empty_db
    with pytest.raises(ContractError) as ei:
        TeacherDashboardService(sf).tasks(student_ctx())
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ


# ---------------------------------------------------------------------------
# 2) 跨班 -> 403（绝不退化成空列表或 404）
# ---------------------------------------------------------------------------
def test_cross_class_filter_is_403(svc):
    """教师只授权 C1；用 C2 过滤必须 403，返回空列表是不可接受的降级。"""
    for call in (
        lambda: svc.tasks(teacher_ctx([C1]), class_id=C2),
        lambda: svc.pending(teacher_ctx([C1]), class_id=C2),
        lambda: svc.student(teacher_ctx([C1]), user_hash(SYN["student_a"]), class_id=C2),
    ):
        with pytest.raises(ContractError) as ei:
            call()
        assert ei.value.fail_code is FailCode.FAIL_AUTHZ


def test_cross_class_task_detail_is_403(db):
    """C2 的任务对只授权 C1 的教师 -> 403（任务存在，但越权）。"""
    eng, sf = db
    add_task(sf, tv="TV-C2-X", class_id=C2, tid="T-C2-X")
    with pytest.raises(ContractError) as ei:
        TeacherDashboardService(sf).task_detail(teacher_ctx([C1]), "T-C2-X")
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ


def test_unknown_task_is_404_not_403(svc):
    """不存在 -> 404；存在但跨班 -> 403。两者语义必须分开。"""
    with pytest.raises(ContractError) as ei:
        svc.task_detail(teacher_ctx([C1]), "T-NOT-EXIST")
    assert ei.value.fail_code is FailCode.FAIL_NOT_FOUND


def test_cross_class_attack_sweep_is_403(db):
    """跨班攻击全扫：教师只授权 C1，任何指向 C2 的入口都必须 403。

    对应 Lead 明确要求的自测：
      * GET /tasks?class_id=C2-SYN                       -> 403
      * GET /classes 响应体里**不得出现** C2-SYN          -> 不泄露别班存在性
      * GET /pending?class_id=C2-SYN                     -> 403
      * GET /students/{C2 学生 hash}?class_id=C2-SYN      -> 403
    绝不允许"返回空列表"这种降级：空列表会让教师误以为该班没有数据。
    """
    eng, sf = db
    svc = TeacherDashboardService(sf)
    ctx = teacher_ctx([C1])          # 只授权 C1

    # 1) tasks?class_id=C2 -> 403
    with pytest.raises(ContractError) as ei:
        svc.tasks(ctx, class_id=C2)
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ

    # 2) classes 里不得出现 C2（哪怕库里 C2 有种子任务）
    cls = svc.classes(ctx)
    dumped = str(cls)
    assert C2 not in dumped, "C2-SYN 泄露进了 C1 教师的班级列表"
    assert [c["class_id"] for c in cls["classes"]] == [C1]

    # 3) pending?class_id=C2 -> 403
    with pytest.raises(ContractError) as ei:
        svc.pending(ctx, class_id=C2)
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ

    # 4) 用 C2 学生 hash + class_id=C2 -> 403（而不是 404 / 空）
    with pytest.raises(ContractError) as ei:
        svc.student(ctx, user_hash(SYN["student_b"]), class_id=C2)
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ

    # 5) 别名写法也不能绕过：CLASS-SYN-BUS-2 属于 C2 组 -> 403
    with pytest.raises(ContractError) as ei:
        svc.tasks(ctx, class_id="CLASS-SYN-BUS-2")
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ


def test_scope_narrowing_still_works_inside_scope(db):
    """收窄到本班是**允许**的（403 只拦越权，不拦正常筛选）。"""
    eng, sf = db
    svc = TeacherDashboardService(sf)
    # 教师授权 C1 + C2 时，class_id=C2 是合法收窄
    ctx = teacher_ctx([C1, C2])
    out = svc.tasks(ctx, class_id=C2)
    assert out["ok"] is True
    assert out["filters"]["class_id"] == C2


def test_classes_only_returns_injected_scope(svc):
    """M1：班级列表只来自 ctx，不来自数据库里"有哪些班"。"""
    out = svc.classes(teacher_ctx([C1]))
    assert out["class_count"] == 1
    assert [c["class_id"] for c in out["classes"]] == [C1]
    # 即使 C2 的种子行存在于库里，也绝不出现在授权班级列表里。
    assert C2 not in [c["class_id"] for c in out["classes"]]


# ---------------------------------------------------------------------------
# 3) 空数据：全部为 0，且每个指标都带声明块
# ---------------------------------------------------------------------------
def test_empty_db_all_zero(empty_db):
    """空库：班级数 0、任务 0、待核验 0，且响应结构完整（不是 500）。"""
    _eng, sf = empty_db
    svc = TeacherDashboardService(sf)
    ctx = teacher_ctx([C1])

    cls = svc.classes(ctx)
    assert cls["class_count"] == 1          # 授权来自 ctx，不是数据库
    assert cls["classes"][0]["student_count"] == 0
    assert cls["classes"][0]["task_count"] == 0
    assert cls["classes"][0]["overdue_count"] == 0

    tasks = svc.tasks(ctx)
    assert tasks["totals"]["task_count"] == 0
    assert tasks["tasks"] == []
    # Agent B 的 TaskReviewRow 已在 models.py 中，init_db 建出了核验表；
    # 空库只说明"没有核验行"，不说明"核验表不可用"。
    assert tasks["verified_source"] == VERIFIED_SOURCE_TABLE

    pending = svc.pending(ctx)
    assert pending["total"] == 0
    assert pending["records"] == []
    assert pending["verified_source"] == VERIFIED_SOURCE_TABLE


def test_every_metric_declares_all_contract_fields(db):
    """契约 §3：metrics[] 每项必须含八个必填字段，一个都不能少。

    允许出现本轮新增的附加字段（over_100 / note），但它们**只能**挂在
    比率型指标上——计数型指标带一个空的 over_100 只会干扰 Agent C 核对。
    """
    _eng, sf = db
    svc = TeacherDashboardService(sf)
    ctx = teacher_ctx([C1])
    blocks = [svc.classes(ctx)["metrics"], svc.tasks(ctx)["metrics"],
              svc.pending(ctx)["metrics"],
              svc.tasks(ctx)["tasks"][0]["metrics"]]
    for block in blocks:
        assert block, "metrics 声明块不能为空"
        for m in block:
            keys = set(m.keys())
            # 必填字段必须是子集（缺一不可）
            assert METRIC_FIELDS <= keys, (m.get("name"), METRIC_FIELDS - keys)
            # 附加字段只允许在比率型指标上出现
            extra = keys - METRIC_FIELDS
            if extra:
                assert m["name"] in RATE_METRIC_NAMES, (m["name"], extra)
                assert extra <= RATE_EXTRA_FIELDS, (m["name"], extra)
                assert isinstance(m.get("over_100"), bool)
                assert isinstance(m.get("note"), str)
            assert m["name"] and m["rule"] and m["source_table"] and m["scope"]


# ---------------------------------------------------------------------------
# 4) 指标与手写行一致（测试自己数一遍再对账）
# ---------------------------------------------------------------------------
def test_task_metrics_match_handwritten_rows(db):
    """C1 手工造：2 名学生、2 条 claim（1 claimed + 1 submitted）、3 步任务。

    期望：应参与=2 / 已领取=2 / 进行中=1 / 已提交=1 /
          领取率=100 / 提交率=50 / 完成率=50 / 核验率=0（无核验表）
    """
    _eng, sf = db
    add_enrollment(sf, "U-SYN-C")                     # 第 2 名学生（C1）
    add_task(sf, tv="TV-T1", tid="T-1", steps=3)
    add_claim(sf, claim_id="CLM-1", user_id=SYN["student_a"], tv="TV-T1",
              status="claimed")
    add_claim(sf, claim_id="CLM-2", user_id="U-SYN-C", tv="TV-T1",
              status="submitted", submitted_at="2026-11-02T05:00:00+00:00")

    detail = TeacherDashboardService(sf).task_detail(teacher_ctx([C1]), "T-1")
    t = detail["task"]
    assert t["total_students"] == 2
    assert t["claimed_count"] == 2
    assert t["in_progress_count"] == 1
    assert t["submitted_count"] == 1
    assert t["verified_count"] == 0
    assert t["completed_count"] == 1        # 完成 = 已提交（核验不是完成条件）
    assert t["claim_rate"] == 100           # 2/2
    assert t["submit_rate"] == 50           # 1/2
    assert t["completion_rate"] == 50       # 1/2
    assert t["verify_rate"] == 0            # 0/1（分母是已提交数）
    # 核验表由 Agent B 的模型提供，存在但无核验行 -> database + 计数 0
    assert t["verified_source"] == VERIFIED_SOURCE_TABLE

    m = by_name(t["metrics"])
    # 分子分母必须与响应里的数字**同源**，不能是两套算法。
    assert m["M4_claim_rate"]["numerator"] == 2
    assert m["M4_claim_rate"]["denominator"] == 2
    assert m["M6_submitted"]["numerator"] == 1
    assert m["M6_submitted"]["denominator"] == 2
    assert m["M7_verified"]["denominator"] == 1      # 核验率分母 = 已提交数
    assert m["M8_completion_rate"]["numerator"] == 1
    assert m["M8_completion_rate"]["denominator"] == 2


def test_zero_denominator_is_zero_not_hundred(empty_db):
    """M4/M6/M8：应参与学生数为 0 时，三个率都必须是 0（不是 100，不是 NULL）。"""
    _eng, esf = empty_db
    add_task(esf, tv="TV-Z", tid="T-Z", steps=1)
    add_claim(esf, claim_id="CLM-Z", user_id="U-X", tv="TV-Z", status="submitted")
    t = TeacherDashboardService(esf).task_detail(teacher_ctx([C1]), "T-Z")["task"]
    assert t["total_students"] == 0          # 分母为 0
    assert t["claimed_count"] == 1
    assert t["submit_rate"] == 0             # 1/0 -> 0，绝不 100
    assert t["claim_rate"] == 0
    assert t["completion_rate"] == 0
    # 核验率的分母是"已提交数"=1，核验数 0 -> 0/1 = 0
    assert t["verify_rate"] == 0
    m = by_name(t["metrics"])
    assert m["M4_claim_rate"]["denominator"] == 0
    assert m["M4_claim_rate"]["rate"] == 0


def test_numerator_exceeding_denominator_is_capped_and_flagged(empty_db):
    """Lead 复核发现的真实缺陷回归：2 个 claim / 1 个 enrollment。

    场景真实性：学生退课/转班后 enrollments 行被删、插班生、历史数据漂移，
    都会出现"领取记录比在册学生多"。

    期望（三条同时成立，缺一不可）：
      1. rate **封顶 100** —— 绝不能给教师看 200% 完成率；
      2. 原始分子分母**如实返回** 2 / 1 —— 篡改会掩盖数据不一致；
      3. 带 over_100 告警标记 + note 说明原因，教师能据此去核对名册。
    """
    _eng, sf = empty_db
    add_task(sf, tv="TV-OV", tid="T-OV")
    # 刻意只建 1 条 enrollment，却有 2 条 claim（模拟名册与记录漂移）
    add_enrollment(sf, "U-ONLY-ONE")
    add_claim(sf, claim_id="CLM-OV1", user_id="U-ONLY-ONE", tv="TV-OV",
              status="submitted", submitted_at="2026-11-02T05:00:00+00:00")
    add_claim(sf, claim_id="CLM-OV2", user_id="U-DROPPED", tv="TV-OV",
              status="submitted", submitted_at="2026-11-02T06:00:00+00:00")

    t = TeacherDashboardService(sf).task_detail(teacher_ctx([C1]), "T-OV")["task"]

    # 3) 原始值如实返回：分子 2 > 分母 1
    assert t["claimed_count"] == 2
    assert t["total_students"] == 1
    assert t["submitted_count"] == 2

    # 1) rate 封顶 100（不是 200）
    assert t["claim_rate"] == 100
    assert t["submit_rate"] == 100
    assert t["completion_rate"] == 100

    # 3) 告警标记确实下发
    assert t["data_inconsistent"] is True
    m = by_name(t["metrics"])
    for name in ("M4_claim_rate", "M6_submitted", "M8_completion_rate"):
        assert m[name]["over_100"] is True, name
        assert "不一致" in m[name]["note"], name
        # 原始分子分母仍然是 2 / 1，没有被"修正"成 1/1
        assert m[name]["numerator"] == 2, name
        assert m[name]["denominator"] == 1, name
        assert m[name]["rate"] == 100, name

    # 列表汇总也要暴露不一致的任务数
    totals = TeacherDashboardService(sf).tasks(teacher_ctx([C1]))["totals"]
    assert totals["inconsistent_task_count"] == 1


def test_no_over_100_flag_when_data_is_consistent(db):
    """数据正常时不得误报：over_100=False 且 note 为空。"""
    _eng, sf = db
    add_task(sf, tv="TV-OK", tid="T-OK")
    add_claim(sf, claim_id="CLM-OK", user_id=SYN["student_a"], tv="TV-OK",
              status="submitted", submitted_at="2026-11-02T05:00:00+00:00")
    t = TeacherDashboardService(sf).task_detail(teacher_ctx([C1]), "T-OK")["task"]
    # 种子里 C1 有 1 名学生，1 条 claim -> 100%，一致
    assert t["total_students"] == 1
    assert t["claim_rate"] == 100
    assert t["data_inconsistent"] is False
    m = by_name(t["metrics"])
    assert m["M4_claim_rate"]["over_100"] is False
    assert m["M4_claim_rate"]["note"] == ""


def test_rejected_and_reviewed_counts_are_explicit(db):
    """核验三态：verified / rejected / reviewed 都要显式计数。

    Lead 要求：教师必须能看到"我退回了多少条"。核验不改写 claim.status，
    所以退回数只能从核验表的 verdict 读出来。
    """
    _eng, sf = db
    add_enrollment(sf, "U-SYN-C")
    add_enrollment(sf, "U-SYN-D")
    add_task(sf, tv="TV-RJ", tid="T-RJ")
    for cid, uid in (("CLM-RJ1", SYN["student_a"]),
                     ("CLM-RJ2", "U-SYN-C"),
                     ("CLM-RJ3", "U-SYN-D")):
        add_claim(sf, claim_id=cid, user_id=uid, tv="TV-RJ",
                  status="submitted", submitted_at="2026-11-02T05:00:00+00:00")
    add_review(sf, claim_id="CLM-RJ1", tv="TV-RJ",
               user_id=SYN["student_a"], verdict="verified")
    add_review(sf, claim_id="CLM-RJ2", tv="TV-RJ", user_id="U-SYN-C",
               verdict="rejected")

    t = TeacherDashboardService(sf).task_detail(teacher_ctx([C1]), "T-RJ")["task"]
    assert t["submitted_count"] == 3
    assert t["verified_count"] == 1          # 只算 verified
    assert t["rejected_count"] == 1          # 退回也显式可见
    assert t["reviewed_count"] == 2          # 全部核验行 = verified + rejected
    assert t["verified_count"] + t["rejected_count"] == t["reviewed_count"]
    # 核验率仍只按 verified / submitted 算（rejected 不算通过）
    assert t["verify_rate"] == 33            # 1/3

    # 待核验只剩没有核验行的那条
    p = TeacherDashboardService(sf).pending(teacher_ctx([C1]))
    assert p["total"] == 1
    assert [r["claim_id"] for r in p["records"]] == ["CLM-RJ3"]

    # 列表汇总同步
    totals = TeacherDashboardService(sf).tasks(teacher_ctx([C1]))["totals"]
    assert totals["verified_count"] == 1
    assert totals["rejected_count"] == 1
    assert totals["reviewed_count"] == 2


def test_claims_are_not_double_counted(db):
    """反模式 #3：同一 claim 只算一次；任务版本隔离也不能串。"""
    _eng, sf = db
    add_task(sf, tv="TV-A", tid="T-A")
    add_task(sf, tv="TV-B", tid="T-B")
    add_claim(sf, claim_id="CLM-A1", user_id=SYN["student_a"], tv="TV-A")
    add_claim(sf, claim_id="CLM-B1", user_id=SYN["student_a"], tv="TV-B")
    a = TeacherDashboardService(sf).task_detail(teacher_ctx([C1]), "T-A")["task"]
    assert a["claimed_count"] == 1          # 不是 2
    assert a["total_students"] == 1


# ---------------------------------------------------------------------------
# 5) 核验数据源：缺失 vs 存在（契约 M7 的硬要求）
# ---------------------------------------------------------------------------
def test_verified_source_not_available_when_table_missing(db):
    """表不存在 -> verified_source="not_available"，值 0，且 rule 里写明原因。

    Agent B 的模型已合入，init_db 会自动建表；因此这里**主动删表**模拟
    一个还没执行迁移的旧库，用来证明降级路径真的走通（契约 M7 + 反模式 #5）。
    """
    eng, sf = db
    drop_review_table(eng)
    add_task(sf, tv="TV-N", tid="T-N")
    add_claim(sf, claim_id="CLM-N", user_id=SYN["student_a"], tv="TV-N",
              status="submitted", submitted_at="2026-11-02T05:00:00+00:00")
    out = TeacherDashboardService(sf).task_detail(teacher_ctx([C1]), "T-N")
    t = out["task"]
    assert t["verified_source"] == VERIFIED_SOURCE_UNAVAILABLE
    assert t["verified_count"] == 0
    m = by_name(t["metrics"])["M7_verified"]
    assert "not_available" in m["rule"] or "不存在" in m["rule"]
    assert "unavailable" in m["source_table"]
    # 待核验侧同样必须标注
    p = TeacherDashboardService(sf).pending(teacher_ctx([C1]))
    assert p["verified_source"] == VERIFIED_SOURCE_UNAVAILABLE


def test_verified_counts_when_table_exists(db):
    """表存在 -> verified_source="database"，核验数来自真实行。

    注意：Agent B 的 TaskReviewRow 已在 models.py 中，init_db 会建表，
    因此**不需要**手工建表 —— 这同时也在验证「第一层 ORM 探测命中」路径。
    """
    _eng, sf = db
    add_enrollment(sf, "U-SYN-C")
    add_task(sf, tv="TV-R", tid="T-R")
    add_claim(sf, claim_id="CLM-R1", user_id=SYN["student_a"], tv="TV-R",
              status="submitted", submitted_at="2026-11-02T05:00:00+00:00")
    add_claim(sf, claim_id="CLM-R2", user_id="U-SYN-C", tv="TV-R",
              status="submitted", submitted_at="2026-11-02T06:00:00+00:00")
    add_review(sf, claim_id="CLM-R1", tv="TV-R", user_id=SYN["student_a"],
               verdict="verified")
    add_review(sf, claim_id="CLM-R2", tv="TV-R", user_id="U-SYN-C",
               verdict="rejected")

    out = TeacherDashboardService(sf).task_detail(teacher_ctx([C1]), "T-R")
    t = out["task"]
    assert t["verified_source"] == VERIFIED_SOURCE_TABLE
    assert t["submitted_count"] == 2
    assert t["verified_count"] == 1          # 只有 CLM-R1 是 verified
    assert t["verify_rate"] == 50            # 1/2（分母=已提交）
    assert t["completion_rate"] == 100       # 2/2 已提交（核验不是完成条件）
    assert t["completed_count"] == 2

    # 两条都已核验 -> 待核验为 0（rejected 也算"有核验行"）
    p = TeacherDashboardService(sf).pending(teacher_ctx([C1]))
    assert p["total"] == 0
    assert p["verified_source"] == VERIFIED_SOURCE_TABLE


def test_pending_excludes_reviewed_records(db):
    """M10：待核验 = submitted 且无任何核验行（rejected 也算已核验过）。"""
    _eng, sf = db
    add_enrollment(sf, "U-SYN-C")
    add_task(sf, tv="TV-P", tid="T-P")
    add_claim(sf, claim_id="CLM-P1", user_id=SYN["student_a"], tv="TV-P",
              status="submitted", submitted_at="2026-11-02T05:00:00+00:00")
    add_claim(sf, claim_id="CLM-P2", user_id="U-SYN-C", tv="TV-P",
              status="submitted", submitted_at="2026-11-02T06:00:00+00:00")
    add_review(sf, claim_id="CLM-P1", tv="TV-P", user_id=SYN["student_a"])

    p = TeacherDashboardService(sf).pending(teacher_ctx([C1]))
    assert p["total"] == 1
    assert [r["claim_id"] for r in p["records"]] == ["CLM-P2"]
    assert by_name(p["metrics"])["M10_pending_review"]["numerator"] == 1


# ---------------------------------------------------------------------------
# 6) 逾期：deadline 为空不算逾期；UTC 比较不能偏移 8 小时
# ---------------------------------------------------------------------------
def test_overdue_requires_deadline_and_published(db):
    """M9：只有 status='published' 且 deadline 已过才算逾期。"""
    _eng, sf = db
    svc = TeacherDashboardService(sf)
    add_task(sf, tv="TV-OD", tid="T-OD", deadline="2020-01-01")
    add_task(sf, tv="TV-OD2", tid="T-OD2", deadline="2999-01-01")
    add_task(sf, tv="TV-NO", tid="T-NO", deadline="")
    add_task(sf, tv="TV-DR", tid="T-DR", deadline="2020-01-01", status="draft")

    tasks = svc.tasks(teacher_ctx([C1]))["tasks"]
    o = {t["task_id"]: t for t in tasks}
    assert o["T-OD"]["is_overdue"] is True          # 过期 + published
    assert o["T-OD2"]["is_overdue"] is False        # 未到期
    assert o["T-NO"]["is_overdue"] is False         # 未设期限 != 逾期
    assert o["T-DR"]["is_overdue"] is False         # 草稿不算逾期
    assert svc.tasks(teacher_ctx([C1]))["totals"]["overdue_count"] == 1


def test_overdue_compares_in_utc_not_local(db):
    """反模式 #8：deadline 带 +08:00 时必须换算成 UTC 再比较。

    "2026-11-13T00:00:00+08:00" == 2026-11-12T16:00:00Z。
    取 now = 2026-11-12T15:00:00Z -> 尚未到期（若误按本地时间比较会判成逾期）。
    """
    _eng, sf = db
    svc = TeacherDashboardService(sf)
    now = datetime(2026, 11, 12, 15, 0, tzinfo=timezone.utc)

    row = PublishedTaskRow(task_version_id="TV-U", published_task_id="PT-U",
                           class_id=C1, goal="g", steps_json="[]",
                           material_refs_json="[]", version=1,
                           deadline="2026-11-13T00:00:00+08:00", status="published")
    is_od, deadline_utc, _days = svc._overdue(row, now=now)
    assert deadline_utc == "2026-11-12T16:00:00+00:00"
    assert is_od is False

    # 越过 16:00Z 才逾期
    later = datetime(2026, 11, 12, 17, 0, tzinfo=timezone.utc)
    assert svc._overdue(row, now=later)[0] is True


def test_parse_utc_treats_naive_as_utc():
    """无时区字符串一律按 UTC 解释（绝不按本机时区）。"""
    assert parse_utc("2026-11-12T00:00:00") == datetime(2026, 11, 12, 0, 0,
                                                        tzinfo=timezone.utc)
    assert parse_utc("2026-11-12T00:00:00Z") == datetime(2026, 11, 12, 0, 0,
                                                         tzinfo=timezone.utc)
    assert parse_utc("2026-11-12T08:00:00+08:00") == datetime(2026, 11, 12, 0, 0,
                                                              tzinfo=timezone.utc)
    assert parse_utc("not-a-date") is None
    assert parse_utc("") is None


# ---------------------------------------------------------------------------
# 7) 参数校验：非法 status / 非法日期 -> 400
# ---------------------------------------------------------------------------
def test_invalid_status_filter_is_400(svc):
    with pytest.raises(ContractError) as ei:
        svc.tasks(teacher_ctx([C1]), status="done")
    assert ei.value.fail_code is FailCode.FAIL_SCHEMA


def test_invalid_date_filter_is_400(svc):
    for kw in ({"date_from": "2026-13-45"}, {"date_to": "yesterday"},
               {"date_from": "2026-12-01", "date_to": "2026-01-01"}):
        with pytest.raises(ContractError) as ei:
            svc.tasks(teacher_ctx([C1]), **kw)
        assert ei.value.fail_code is FailCode.FAIL_SCHEMA


def test_date_filter_is_inclusive(db):
    """日期区间**含端点**：from == to == 任务发布日期时，该任务必须被选中。"""
    _eng, sf = db
    svc = TeacherDashboardService(sf)
    # 刻意避开种子里 TASK-SYN-001 的 2026-11-01，让区间只可能命中 D1。
    add_task(sf, tv="TV-D1", tid="T-D1", published_at="2026-12-05T00:00:00+00:00")
    add_task(sf, tv="TV-D2", tid="T-D2", published_at="2026-12-20T00:00:00+00:00")
    got = svc.tasks(teacher_ctx([C1]), date_from="2026-12-05",
                    date_to="2026-12-05")["tasks"]
    assert [t["task_id"] for t in got] == ["T-D1"]
    # 区间外（12-20 的任务）不得出现
    assert "T-D2" not in [t["task_id"] for t in got]
    # 放开上界后两者都在
    both = svc.tasks(teacher_ctx([C1]), date_from="2026-12-05",
                     date_to="2026-12-20")["tasks"]
    assert {"T-D1", "T-D2"} <= {t["task_id"] for t in both}


def test_status_filter_selects_only_that_status(db):
    _eng, sf = db
    svc = TeacherDashboardService(sf)
    add_task(sf, tv="TV-PU", tid="T-PU", status="published")
    add_task(sf, tv="TV-DR", tid="T-DR", status="draft")
    only_draft = svc.tasks(teacher_ctx([C1]), status="draft")["tasks"]
    assert [t["task_id"] for t in only_draft] == ["T-DR"]


# ---------------------------------------------------------------------------
# 8) 脱敏：响应体不得出现明文 user_id
# ---------------------------------------------------------------------------
def test_no_plaintext_user_id_in_responses(db):
    """契约 §1 / 反模式 #7：只给 sha256[:12]。"""
    _eng, sf = db
    add_task(sf, tv="TV-S", tid="T-S")
    add_claim(sf, claim_id="CLM-S", user_id=SYN["student_a"], tv="TV-S",
              status="submitted", submitted_at="2026-11-02T05:00:00+00:00")
    svc = TeacherDashboardService(sf)
    ctx = teacher_ctx([C1])
    blobs = [
        str(svc.classes(ctx)),
        str(svc.tasks(ctx)),
        str(svc.task_detail(ctx, "T-S")),
        str(svc.pending(ctx)),
        str(svc.student(ctx, user_hash(SYN["student_a"]))),
    ]
    for blob in blobs:
        assert SYN["student_a"] not in blob
        assert SYN["teacher"] not in blob
    # 但脱敏 ID 必须可用（学生查询能命中）
    out = svc.student(ctx, user_hash(SYN["student_a"]))
    assert out["user_hash"] == user_hash(SYN["student_a"])


def test_student_history_uses_progress_single_source(db):
    """M11：个人进度复用 compute_progress_summary，3 步完成 2 步 = 66%。"""
    _eng, sf = db
    add_task(sf, tv="TV-H", tid="T-H", steps=3)
    add_claim(sf, claim_id="CLM-H", user_id=SYN["student_a"], tv="TV-H",
              status="claimed")
    add_events(sf, "TR-CLM-H", "TV-H", SYN["student_a"], [1, 2])
    out = TeacherDashboardService(sf).student(
        teacher_ctx([C1]), user_hash(SYN["student_a"]))
    h = out["history"][0]
    assert h["total_steps"] == 3
    assert h["completed_steps"] == 2
    assert h["percent"] == 66            # 2*100//3
    assert h["current_step"] == 3
    assert out["summary"]["task_count"] == 1


def test_student_of_other_class_is_404(db):
    """跨班学生的 hash 在 C1 教师的班里查不到 -> 404（不泄露存在性）。"""
    _eng, sf = db
    with pytest.raises(ContractError) as ei:
        TeacherDashboardService(sf).student(
            teacher_ctx([C1]), user_hash(SYN["student_b"]))
    assert ei.value.fail_code is FailCode.FAIL_NOT_FOUND


# ---------------------------------------------------------------------------
# 9) handler 层：路由分发与身份字段拒绝
# ---------------------------------------------------------------------------
def test_handler_routes_and_prefix(svc):
    from src.api.teacher_dashboard_routes import TeacherDashboardHandlers
    sf = svc.Session
    h = TeacherDashboardHandlers(sf)
    ctx = teacher_ctx([C1])
    # 非本前缀 -> None（不抢别人的路由）
    assert h.dispatch("GET", "/api/teacher/tasks", {}, ctx, {}) is None
    # 非 GET -> None
    assert h.dispatch("POST", "/api/teacher/dashboard/classes", {}, ctx, {}) is None
    # 5 个接口都路由到 200
    for path, q in (("/api/teacher/dashboard/classes", {}),
                    ("/api/teacher/dashboard/tasks", {}),
                    ("/api/teacher/dashboard/tasks/TASK-SYN-001", {}),
                    ("/api/teacher/dashboard/pending", {}),
                    ("/api/teacher/dashboard/students/" + user_hash(SYN["student_a"]), {})):
        status, obj = h.dispatch("GET", path, q, ctx, {})
        assert status == 200
        assert obj["ok"] is True
        assert obj["contract_version"] == CONTRACT_VERSION


def test_handler_rejects_identity_fields_in_body(svc):
    """P01-F11：请求体出现身份字段 -> 400 FAIL_SCHEMA。"""
    from src.api.teacher_dashboard_routes import TeacherDashboardHandlers
    h = TeacherDashboardHandlers(svc.Session)
    with pytest.raises(ContractError) as ei:
        h.dispatch("GET", "/api/teacher/dashboard/classes", {},
                   teacher_ctx([C1]), {"user_id": "U-EVIL"})
    assert ei.value.fail_code is FailCode.FAIL_SCHEMA


def test_handler_invalid_limit_is_400(svc):
    from src.api.teacher_dashboard_routes import TeacherDashboardHandlers
    h = TeacherDashboardHandlers(svc.Session)
    with pytest.raises(ContractError) as ei:
        h.dispatch("GET", "/api/teacher/dashboard/pending", {"limit": "abc"},
                   teacher_ctx([C1]), {})
    assert ei.value.fail_code is FailCode.FAIL_SCHEMA


# ---------------------------------------------------------------------------
# 10) 真实 HTTP：V2Application + X-Session-Token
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


def _http_ready(server):
    """看板路由是否已被 Lead 接线；未接线时跳过（不把接线工作误报成失败）。"""
    import httpx
    base, _app = server
    with httpx.Client(base_url=base, timeout=20) as c:
        r = c.get("/api/teacher/dashboard/classes",
                  headers={"X-Session-Token": "demo-teacher-1"})
    return r.status_code


def test_http_dashboard_endpoints(server):
    import httpx
    base, _app = server
    code = _http_ready(server)
    if code == 404:
        pytest.skip("app.py 尚未接线 teacher_dashboard（Lead 负责），跳过 HTTP 断言")
    H = {"X-Session-Token": "demo-teacher-1"}
    with httpx.Client(base_url=base, timeout=20) as c:
        r = c.get("/api/teacher/dashboard/classes", headers=H)
        assert r.status_code == 200, r.text
        assert r.json()["class_count"] == 1

        r = c.get("/api/teacher/dashboard/tasks", headers=H,
                  params={"class_id": C1})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["totals"]["task_count"] >= 1
        assert body["verified_source"] in (VERIFIED_SOURCE_TABLE,
                                           VERIFIED_SOURCE_UNAVAILABLE)

        r = c.get("/api/teacher/dashboard/tasks/TASK-SYN-001", headers=H)
        assert r.status_code == 200, r.text
        assert r.json()["task"]["total_students"] == 1

        r = c.get("/api/teacher/dashboard/pending", headers=H)
        assert r.status_code == 200, r.text

        r = c.get("/api/teacher/dashboard/students/"
                  + user_hash(SYN["student_a"]), headers=H)
        assert r.status_code == 200, r.text
        assert r.json()["user_hash"] == user_hash(SYN["student_a"])


def test_http_student_token_is_403(server):
    import httpx
    base, _app = server
    if _http_ready(server) == 404:
        pytest.skip("app.py 尚未接线 teacher_dashboard（Lead 负责）")
    with httpx.Client(base_url=base, timeout=20) as c:
        r = c.get("/api/teacher/dashboard/classes",
                  headers={"X-Session-Token": "demo-student-a"})
        assert r.status_code == 403, r.text
        assert r.json()["fail_code"] == "FAIL_AUTHZ"


def test_http_cross_class_is_403(server):
    """demo-teacher-1 只授权 C1；请求 C2 必须 403 而不是空列表。"""
    import httpx
    base, _app = server
    if _http_ready(server) == 404:
        pytest.skip("app.py 尚未接线 teacher_dashboard（Lead 负责）")
    with httpx.Client(base_url=base, timeout=20) as c:
        r = c.get("/api/teacher/dashboard/tasks",
                  headers={"X-Session-Token": "demo-teacher-1"},
                  params={"class_id": C2})
        assert r.status_code == 403, r.text
        assert r.json()["fail_code"] == "FAIL_AUTHZ"
