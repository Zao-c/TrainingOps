# -*- coding: utf-8 -*-
"""阶段 3：多角色运营看板的定向回归。

三个角色的边界：
  教师 —— 只看 ctx.class_scope_ids 内的班级；跨班 403。
  管理员 —— 本租户内**能确认归属**的全部班级（租户汇总）。
  学生 —— 403。

租户归属的关键事实：业务库 12 张表都没有 tenant_id，只有 class_id。
因此管理员范围经核心库 enrollments.tenant_id 反查——这是现有数据里
唯一可信的归属链。本文件把这个事实钉住，避免以后有人以为业务表带租户。

只跑这一个文件：
    python -m pytest -o addopts= -q tests/unit/test_ops_roles.py
"""
from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from src.contracts import ContractError, FailCode, TrustedContext  # noqa: E402
from src.contracts.enums import Role  # noqa: E402
from src.persistence.seed import SYN  # noqa: E402
from src.contracts.class_ids import canonical as canonical_c  # noqa: E402
from src.tasks.ops_dashboard import OpsDashboardService  # noqa: E402


def _ctx(role, classes, user):
    return TrustedContext.from_session(user, role, SYN["tenant"],
                                       list(classes), "TRC-R", "REQ-R")


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "generate_semester", os.path.join(ROOT, "scripts", "generate_semester.py"))
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    base = tmp_path_factory.mktemp("roles")
    core = str(base / "core.db")
    biz = str(base / "core.db-bus.db")
    gen.generate(core, biz, gen.DEFAULT_START, gen.DEFAULT_WEEKS,
                 gen.DEFAULT_COURSE, source_mode="semester")
    from src.persistence.db import make_engine as ce, make_session_factory as cf
    from src.business import make_engine as be, make_session_factory as bf
    svc = OpsDashboardService(cf(ce("sqlite:///" + core.replace(os.sep, "/"))),
                              bf(be("sqlite:///" + biz.replace(os.sep, "/"))))
    admin_ctx = TrustedContext.from_session(
        "U-SYN-ADMIN", Role.ADMIN, SYN["tenant"], [SYN["class_1"]], "T", "R")
    return {"svc": svc, "core": core, "biz": biz, "admin_ctx": admin_ctx,
            "core_sf": cf(ce("sqlite:///" + core.replace(os.sep, "/"))),
            "biz_sf": bf(be("sqlite:///" + biz.replace(os.sep, "/")))}


# ---------------------------------------------------------------------------
# 教师
# ---------------------------------------------------------------------------
def test_teacher_sees_only_authorized_class(built):
    ctx = _ctx(Role.TEACHER, [SYN["class_1"]], SYN["teacher"])
    out = built["svc"].equipment_usage(ctx)
    ids = out["scope"]["class_ids"]
    assert SYN["class_1"] in ids
    assert SYN["class_2"] not in ids


def test_teacher_cross_class_is_denied(built):
    ctx = _ctx(Role.TEACHER, [SYN["class_1"]], SYN["teacher"])
    with pytest.raises(ContractError) as exc:
        built["svc"].equipment_usage(ctx, class_id=SYN["class_2"])
    assert exc.value.fail_code == FailCode.FAIL_AUTHZ


def test_teacher_is_not_treated_as_admin(built):
    """教师不能读租户汇总：那是管理员能力。"""
    ctx = _ctx(Role.TEACHER, [SYN["class_1"]], SYN["teacher"])
    with pytest.raises(ContractError) as exc:
        built["svc"].tenant_scope(ctx)
    assert exc.value.fail_code == FailCode.FAIL_AUTHZ


# ---------------------------------------------------------------------------
# 管理员
# ---------------------------------------------------------------------------
def test_admin_scope_covers_whole_tenant(built):
    """管理员范围 = 本租户内有学籍的全部班级，而不只是自己的 scope。"""
    admin = _ctx(Role.ADMIN, [SYN["class_1"]], "U-SYN-ADMIN")
    out = built["svc"].equipment_usage(admin)
    ids = out["scope"]["class_ids"]
    assert SYN["class_1"] in ids
    assert SYN["class_2"] in ids, (
        "管理员应覆盖本租户全部有学籍的班：%r" % (ids,))


def test_admin_tenant_scope_records_provenance(built):
    """租户汇总必须说明归属来源与排除规则。"""
    admin = _ctx(Role.ADMIN, [SYN["class_1"]], "U-SYN-ADMIN")
    scope = built["svc"].tenant_scope(admin)
    assert scope["tenant_id"] == SYN["tenant"]
    # 归属证据来源已扩展到历史表（学籍会变，历史不会消失）。
    assert "enrollments" in scope["source"]
    assert "course_projects" in scope["source"]
    assert "training_runs" in scope["source"]
    # note 现在讲的是「归属不明就排除」，比原先「业务表没有 tenant_id」
    # 更贴近使用者真正需要知道的事。
    assert "排除" in scope["note"]
    assert "ambiguous_classes" in scope
    assert SYN["class_2"] in scope["class_ids"]


def test_admin_can_narrow_to_one_tenant_class(built):
    admin = _ctx(Role.ADMIN, [SYN["class_1"]], "U-SYN-ADMIN")
    out = built["svc"].equipment_usage(admin, class_id=SYN["class_2"])
    assert out["scope"]["class_id_filter"] == SYN["class_2"]
    for x in out["scope"]["class_ids"]:
        assert x in (SYN["class_2"], "CLASS-SYN-BUS-2")


def test_admin_cannot_reach_other_tenant_class(built):
    """不在本租户学籍里的班级，管理员也不能查。"""
    admin = _ctx(Role.ADMIN, [SYN["class_1"]], "U-SYN-ADMIN")
    with pytest.raises(ContractError) as exc:
        built["svc"].equipment_usage(admin, class_id="C9-SYN")
    assert exc.value.fail_code == FailCode.FAIL_AUTHZ


def test_admin_aggregate_is_at_least_teacher_aggregate(built):
    """租户汇总覆盖的班级是教师的超集，数字不应变小。"""
    teacher = _ctx(Role.TEACHER, [SYN["class_1"]], SYN["teacher"])
    admin = _ctx(Role.ADMIN, [SYN["class_1"]], "U-SYN-ADMIN")
    t = built["svc"].equipment_usage(teacher)["totals"]
    a = built["svc"].equipment_usage(admin)["totals"]
    assert a["bookings"] >= t["bookings"]
    assert a["usage"] >= t["usage"]
    t2 = built["svc"].task_completion(teacher)["metrics"][0]
    a2 = built["svc"].task_completion(admin)["metrics"][0]
    assert a2["denominator"] >= t2["denominator"]


# ---------------------------------------------------------------------------
# 学生
# ---------------------------------------------------------------------------
def test_student_is_denied_everywhere(built):
    ctx = _ctx(Role.STUDENT, [SYN["class_1"]], SYN["student_a"])
    for call in (
        lambda: built["svc"].equipment_usage(ctx),
        lambda: built["svc"].task_completion(ctx),
        lambda: built["svc"].anomaly_tickets(ctx),
        lambda: built["svc"].tenant_scope(ctx),
    ):
        with pytest.raises(ContractError) as exc:
            call()
        assert exc.value.fail_code == FailCode.FAIL_AUTHZ


# ---------------------------------------------------------------------------
# 归属事实：业务表没有 tenant_id
# ---------------------------------------------------------------------------
def test_shared_class_id_is_excluded_for_both_tenants(built):
    """同一班号被两个租户共用时，业务行对两边都不可见。

    这是独立复验抓到的真实缺陷：班号归一后，两个租户的管理员会看到
    同一批业务记录。业务行只带 class_id，没有任何字段能区分租户，
    所以正确做法是**两边都排除**，而不是挑一个租户给它。

    这里替代了原先「业务表缺少 tenant_id」的结构断言——
    那个断言只能说明现状，不能证明行为安全。
    """
    from src.persistence.models import EnrollmentRow

    # 基线：单租户时能看到数据
    own_before = built["svc"].class_ownership(built["admin_ctx"])
    assert own_before["ambiguous"] == []
    before = built["svc"].equipment_usage(built["admin_ctx"])
    assert before["totals"]["bookings"] >= 1
    assert before["scope"]["partial"] is False

    # 另一个租户也登记同一个班号 -> 该班业务行归属不明
    with built["core_sf"]() as s:
        s.add(EnrollmentRow(user_id="U-OTHER-X", class_id=SYN["class_1"],
                            role="student", tenant_id="TEN-OTHER"))
        s.commit()

    own = built["svc"].class_ownership(built["admin_ctx"])
    assert [a["class_id"] for a in own["ambiguous"]] == [SYN["class_1"]]
    assert SYN["class_1"] not in [canonical_c(c) for c in own["confirmed"]]

    # 两个租户的管理员都看不到该班的业务行
    mine = built["svc"].equipment_usage(built["admin_ctx"])
    assert mine["scope"]["partial"] is True
    other_ctx = TrustedContext.from_session(
        "U-ADMIN-OTHER", Role.ADMIN, "TEN-OTHER", [SYN["class_1"]], "T", "R")
    theirs = built["svc"].equipment_usage(other_ctx)
    assert theirs["scope"]["partial"] is True
    assert mine["totals"]["bookings"] == theirs["totals"]["bookings"] == 0
    assert mine["totals"]["usage"] == theirs["totals"]["usage"] == 0


def test_explicit_ambiguous_class_is_refused(built):
    """明确指定歧义班：拒绝，而不是猜一个租户。"""
    with pytest.raises(ContractError) as exc:
        built["svc"].equipment_usage(built["admin_ctx"], class_id=SYN["class_1"])
    assert exc.value.fail_code == FailCode.FAIL_AUTHZ
    assert (exc.value.detail or {}).get("reason") == "ambiguous_ownership"


def test_teacher_also_respects_ownership(built):
    """教师查询同样走归属判定，同时保留会话授予的班级约束。"""
    ctx = _ctx(Role.TEACHER, [SYN["class_1"]], SYN["teacher"])
    with pytest.raises(ContractError) as exc:
        built["svc"].equipment_usage(ctx, class_id=SYN["class_1"])
    assert exc.value.fail_code == FailCode.FAIL_AUTHZ
    assert (exc.value.detail or {}).get("reason") == "ambiguous_ownership"


def test_enrollments_do_carry_tenant(built):
    """核心库学籍确实带租户——这是归属链的支点。"""
    import sqlite3
    c = sqlite3.connect(built["core"])
    try:
        cols = [r[1] for r in c.execute("pragma table_info(enrollments)")]
        rows = c.execute("select distinct tenant_id from enrollments").fetchall()
    finally:
        c.close()
    assert "tenant_id" in cols
    assert rows and rows[0][0] == SYN["tenant"]


# ---------------------------------------------------------------------------
# L2 返工：历史证据归属 + 提示限授权范围
# ---------------------------------------------------------------------------
def test_history_keeps_ownership_after_enrollment_removed(built):
    """原租户撤掉学籍后，历史证据仍须让该班号保持歧义。

    返工前：归属只看当前学籍。撤掉原租户学籍后，班号只剩一个租户，
    被判为 confirmed——另一租户于是重新看到原租户的 5 笔预约。

    现在把课程项目/课次/任务/领取/运行等**仍保留的租户证据**都算上：
    原租户虽无学籍，但这些历史行仍在，班号仍是歧义，两边都排除。
    """
    from src.persistence.models import EnrollmentRow

    core_sf = built["core_sf"]
    admin_ctx = built["admin_ctx"]

    # 1) 他租户登记同班号 -> 歧义
    with core_sf() as s:
        s.add(EnrollmentRow(user_id="U-OTHER-H", class_id=SYN["class_1"],
                            role="student", tenant_id="TEN-OTHER"))
        s.commit()
    own1 = built["svc"].class_ownership(admin_ctx)
    assert [a["class_id"] for a in own1["ambiguous"]] == [SYN["class_1"]]

    # 2) 撤掉本租户全部学籍（历史业务与课次/任务仍在）
    with core_sf() as s:
        s.query(EnrollmentRow).filter(
            EnrollmentRow.tenant_id == SYN["tenant"]).delete()
        s.commit()

    own2 = built["svc"].class_ownership(admin_ctx)
    assert [a["class_id"] for a in own2["ambiguous"]] == [SYN["class_1"]], (
        "撤学籍后歧义消失了——归属判定又只看当前学籍：%r" % (own2,))
    assert SYN["class_1"] not in [canonical_c(c) for c in own2["confirmed"]]

    mine = built["svc"].equipment_usage(admin_ctx)
    other = built["svc"].equipment_usage(
        TrustedContext.from_session("U-OTHER-A", Role.ADMIN, "TEN-OTHER",
                                    [SYN["class_1"]], "T", "R"))
    assert mine["totals"]["bookings"] == 0
    assert other["totals"]["bookings"] == 0
    assert other["totals"]["usage"] == 0


def test_teacher_hint_does_not_leak_unauthorized_class(built):
    """教师只授权一班时，提示里不能出现未授权班级的歧义信息。

    返工前：归属提示返回全租户的 ambiguous，教师能看到「C2 也存在且归属
    不清」——那是未授权信息，错误详情不能成为绕过授权的侧信道。
    """
    from src.persistence.models import EnrollmentRow

    teacher = TrustedContext.from_session(
        SYN["teacher"], Role.TEACHER, SYN["tenant"], [SYN["class_1"]], "T", "R")
    with pytest.raises(ContractError) as normal:
        built["svc"].equipment_usage(teacher, class_id=SYN["class_2"])

    core_sf = built["core_sf"]
    # 让 C2 变成歧义班（他租户也登记 C2）
    with core_sf() as s:
        s.add(EnrollmentRow(user_id="U-T2-H", class_id=SYN["class_2"],
                            role="student", tenant_id="TEN-OTHER"))
        s.add(EnrollmentRow(user_id="U-OPS-FILTER-H", class_id="C-OPS-FILTER",
                            role="student", tenant_id=SYN["tenant"]))
        s.commit()

    with pytest.raises(ContractError) as conflicting:
        built["svc"].equipment_usage(teacher, class_id=SYN["class_2"])
    assert conflicting.value.fail_code == normal.value.fail_code == FailCode.FAIL_AUTHZ
    assert conflicting.value.detail == normal.value.detail
    assert str(conflicting.value) == str(normal.value)
    out = built["svc"].equipment_usage(teacher)
    leaked = [a for a in out["scope"]["ambiguous_classes"]
              if canonical_c(a["class_id"]) == canonical_c(SYN["class_2"])]
    assert leaked == [], "教师提示泄漏了未授权班级：%r" % (leaked,)

    # 管理员范围本就是全租户，应能看到
    admin_out = built["svc"].equipment_usage(built["admin_ctx"])
    assert any(canonical_c(a["class_id"]) == canonical_c(SYN["class_2"])
               for a in admin_out["scope"]["ambiguous_classes"])
    detail = built["svc"].booking_detail(built["admin_ctx"], class_id="C-OPS-FILTER")
    assert detail["scope"]["ambiguous_classes"] == []
    assert not detail["scope"]["partial"]


def test_ownership_evidence_includes_history_tables(built):
    """归属证据来源必须覆盖历史表，而不只是学籍。"""
    own = built["svc"].class_ownership(built["admin_ctx"])
    src_text = own["source"]
    for table in ("enrollments", "course_projects", "lessons",
                  "published_tasks", "task_claims", "training_runs"):
        assert table in src_text, "归属证据缺少 %s：%r" % (table, src_text)
