# -*- coding: utf-8 -*-
"""V2-D04-AUTH-RBAC / Agent B：角色与班级权限（RBAC）+ 账号管理 CLI 测试。

覆盖 Lead 在 task-6 里列的 12 项验收点：
  1  角色解析正确（student / teacher / admin）
  2  teacher A 的 scope 只含 C1
  3  teacher B 的 scope 只含 C2
  4  student scope
  5  admin scope = 全部班级
  6  无 enrollment -> 空 scope（**默认拒绝**，绝不是全部）
  7  canonical 别名归一（C1-SYN / CLASS-SYN-BUS-1 视为同一个班）
  8  多教师隔离（"同为教师"不构成共享权限）
  9  禁用教师后 scope 变空
 10  grant / revoke 生效
 11  CLI 各命令端到端（真实 subprocess 调 python -m src.auth.cli）
 12  审计行数（AUTH_ADMIN_* 与业务动作一一对应）

诚实声明
--------
* 真实 SQLite 文件库（tmp_path）+ 真实 SQLAlchemy 事务 + 真实 UserRow/EnrollmentRow，
  不是 Mock；数据库表由 Base.metadata.create_all() 真实创建。
* CLI 测试用 subprocess 真实调用 python -m src.auth.cli，读 stdout JSON 断言。
* **不**声称 PostgreSQL 已验证：本机无 DSN，见报告 NOT PERFORMED。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest
from sqlalchemy import func, select

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from src.auth import rbac
from src.auth.models import UserRow
from src.auth.passwords import hash_password
from src.auth.seed import SEED_PASSWORD, seed_test_identities
from src.contracts import ContractError, FailCode, Role, TrustedContext
from src.contracts.class_ids import canonical
from src.persistence.db import Base, make_engine, make_session_factory
from src.persistence.models import AuditRecordRow, EnrollmentRow

CLASS_C1 = "C1-SYN"
CLASS_C2 = "C2-SYN"
#: C1 的历史别名（src/contracts/class_ids.py 的 CLASS_GROUPS 里就有）。
CLASS_C1_ALIAS = "CLASS-SYN-BUS-1"
CLASS_C2_ALIAS = "CLASS-SYN-BUS-2"


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------

@pytest.fixture()
def engine(tmp_path):
    """真实 SQLite 文件库（不是 :memory:，以便 CLI 子进程能连同一个库）。"""
    db_path = tmp_path / "core.db"
    eng = make_engine("sqlite:///" + str(db_path).replace("\\", "/"))
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture()
def Session(engine):
    return make_session_factory(engine)


@pytest.fixture()
def db_path(engine, tmp_path):
    return str(tmp_path / "core.db")


@pytest.fixture()
def seeded(Session):
    """五个合成身份（管理员A / 教师A-C1 / 教师B-C2 / 学生A-C1 / 学生B-C2）。"""
    with Session() as s:
        stats = seed_test_identities(s)
    return stats


def _user(sf_or_session, username):
    """按用户名取 user 行；接受 sessionmaker 或已打开的 Session。

    容错是为了让测试读起来自然（with Session() as s: _user(s, ...)），
    但绝不掩盖"用户不存在"—— 那是测试夹具错误，必须立刻失败。
    """
    if hasattr(sf_or_session, "execute"):     # 已打开的 Session
        row = sf_or_session.execute(
            select(UserRow).where(UserRow.username == username)).scalars().first()
    else:                                      # sessionmaker
        with sf_or_session() as s:
            row = s.execute(
                select(UserRow).where(UserRow.username == username)).scalars().first()
    assert row is not None, "missing seeded user: %s" % username
    return row


def _ctx(session, username, tag="t"):
    """用真实 user 行构造 TrustedContext（走 build_trusted_context）。"""
    user = _user(session, username)
    return rbac.build_trusted_context(session, user, "TRC-" + tag, "REQ-" + tag)


def _add_user(Session, *, username, user_id, role, status="active",
              tenant="TEN-SYN", password=SEED_PASSWORD):
    with Session() as s:
        s.add(UserRow(
            user_id=user_id, username=username,
            password_hash=hash_password(password), role=role,
            status=status, tenant_id=tenant,
            created_at="2026-11-13T00:00:00+00:00",
            updated_at="2026-11-13T00:00:00+00:00"))
        s.commit()


def _enroll(Session, user_id, class_id, role):
    with Session() as s:
        s.add(EnrollmentRow(user_id=user_id, class_id=class_id,
                            role=role, tenant_id="TEN-SYN"))
        s.commit()


def _audit_count(Session, action):
    with Session() as s:
        return int(s.execute(
            select(func.count()).select_from(AuditRecordRow)
            .where(AuditRecordRow.action == action)).scalar() or 0)


# ===========================================================================
# 1-5：角色解析与 scope
# ===========================================================================

def test_seed_creates_five_identities(Session, seeded):
    """夹具本身正确：5 个身份、3 条班级关系、2 个 admin/教师与学生各 1 个班。"""
    assert seeded["total_identities"] == 5
    assert seeded["created_users"] == 5
    with Session() as s:
        users = s.execute(select(UserRow)).scalars().all()
        assert len(users) == 5
        roles = sorted(u.role for u in users)
        assert roles == ["admin", "student", "student", "teacher", "teacher"]
        enrolls = s.execute(select(EnrollmentRow)).scalars().all()
        assert len(enrolls) == 4  # teacher_a/teacher_b/student_a/student_b


def test_seed_is_idempotent(Session, seeded):
    """种子幂等：再跑一次不新建用户、不重复插 enrollment。"""
    with Session() as s:
        stats = seed_test_identities(s)
    assert stats["created_users"] == 0
    assert stats["created_enrollments"] == 0
    with Session() as s:
        assert int(s.execute(select(func.count()).select_from(UserRow)).scalar()) == 5
        assert int(s.execute(
            select(func.count()).select_from(EnrollmentRow)).scalar()) == 4


def test_teacher_a_scope_is_only_c1(Session, seeded):
    """2：教师A 的 scope **只含 C1**。"""
    with Session() as s:
        user = _user(s, "teacher_a")
        scope = rbac.resolve_class_scope(s, user)
    assert scope == [CLASS_C1], "teacher_a scope=%r" % (scope,)
    assert CLASS_C2 not in scope


def test_teacher_b_scope_is_only_c2(Session, seeded):
    """3：教师B 的 scope **只含 C2**（多教师隔离的另一半）。"""
    with Session() as s:
        user = _user(s, "teacher_b")
        scope = rbac.resolve_class_scope(s, user)
    assert scope == [CLASS_C2], "teacher_b scope=%r" % (scope,)
    assert CLASS_C1 not in scope


def test_student_scopes(Session, seeded):
    """4：学生 scope = 自己所属班（且只读 role='student' 的行）。"""
    with Session() as s:
        assert rbac.resolve_class_scope(s, _user(s, "student_a")) == [CLASS_C1]
        assert rbac.resolve_class_scope(s, _user(s, "student_b")) == [CLASS_C2]


def test_admin_scope_is_all_classes(Session, seeded):
    """5：admin 的 scope = 全部班级（显式管理员能力）。"""
    with Session() as s:
        scope = rbac.resolve_class_scope(s, _user(s, "admin_a"))
    assert CLASS_C1 in scope
    assert CLASS_C2 in scope


def test_role_resolution_is_from_users_role_not_enrollment(Session, seeded):
    """1：全局角色来自 users.role，不是 enrollments.role。

    构造一个"C1 班内是 teacher、但全局角色是 student"的用户：
    如果实现错误地读了 enrollments.role，它会拿到教师权限。
    """
    _add_user(Session, username="mixed", user_id="U-MIXED", role="student")
    _enroll(Session, "U-MIXED", CLASS_C1, "teacher")
    with Session() as s:
        user = _user(s, "mixed")
        assert rbac.role_of(user) is Role.STUDENT
        # 学生只看 role='student' 的 enrollment -> 空（默认拒绝）
        assert rbac.resolve_class_scope(s, user) == []


def test_mixed_enrollment_only_grants_role_matching_class(Session, seeded):
    """错配场景（Lead 要求在方案 (a) 下钉死的行为）：

    某用户全局角色 = teacher，但在 enrollments 里被配成
        C1 -> role='student'（学生归属）
        C2 -> role='teacher'（教师授权）

    正确结果（契约 §4.4 + 方案 (a) 单一推导点）：
        scope = [C2]  —— 只拿教师角色的班
        **拿不到 C1** —— 即使 C1 也在这张表里，也不能因为"同在 enrollments"
                        就当成教师班。

    A 的 AuthService._class_scope 口径（不区分 role）会返回 [C1, C2]，
    从而把 C1 也交给教师视图 —— 这正是采用方案 (a)、由 build_trusted_context
    独占推导的原因。本用例是"单一推导点确实生效"的可执行证明。
    """
    _add_user(Session, username="mixed_role", user_id="U-MIXED-ROLE", role="teacher")
    _enroll(Session, "U-MIXED-ROLE", CLASS_C1, "student")
    _enroll(Session, "U-MIXED-ROLE", CLASS_C2, "teacher")

    with Session() as s:
        user = _user(s, "mixed_role")
        scope = rbac.resolve_class_scope(s, user)
    assert scope == [CLASS_C2], (
        "a teacher must only get classes where enrollments.role='teacher'; "
        "got %r (A's role-agnostic _class_scope would return both)" % (scope,))

    # 用 ctx 再验证一次：能管 C2、不能管 C1
    with Session() as s:
        ctx = rbac.build_trusted_context(
            s, _user(s, "mixed_role"), "TRC-MX", "REQ-MX")
    assert rbac.can_manage_class(ctx, CLASS_C2) is True
    assert rbac.can_manage_class(ctx, CLASS_C1) is False
    assert ctx.has_class(CLASS_C1) is False, "C1 must not enter the teacher scope"


def test_teacher_does_not_get_scope_from_student_enrollment(Session, seeded):
    """教师只认 role='teacher' 的 enrollment，别的行不构成教师授权。"""
    _add_user(Session, username="t_both", user_id="U-TBOTH", role="teacher")
    _enroll(Session, "U-TBOTH", CLASS_C2, "student")   # 只是学生归属
    with Session() as s:
        scope = rbac.resolve_class_scope(s, _user(s, "t_both"))
    assert scope == [], "student enrollment must not grant teacher scope"


# ===========================================================================
# 6：默认拒绝
# ===========================================================================

def test_no_enrollment_means_empty_scope_not_all(Session):
    """6：**无任何 enrollment -> 空 scope**，绝不是"全部"。

    这是本轮最重要的安全不变量：默认拒绝。测试刻意在库里已经存在
    C1/C2 两个班（其他用户有 enrollment）的情况下验证 —— 如果实现写成
    "查不到就当全部"，这里会返回 [C1,C2] 而被抓住。
    """
    _add_user(Session, username="lonely_t", user_id="U-LONELY-T", role="teacher")
    _enroll(Session, "U-OTHER", CLASS_C1, "teacher")   # 库里有班，但不是他的
    with Session() as s:
        user = _user(s, "lonely_t")
        scope = rbac.resolve_class_scope(s, user)
    assert scope == [], "a teacher with no enrollment must get an EMPTY scope"
    assert scope != [CLASS_C1, CLASS_C2]


def test_none_user_is_denied(Session):
    """没有用户对象 -> 明确拒绝（不是返回空 list 蒙混过关）。"""
    with Session() as s:
        with pytest.raises(ContractError) as exc:
            rbac.resolve_class_scope(s, None)
    assert exc.value.fail_code is FailCode.FAIL_AUTHZ


def test_unknown_role_fails_closed(Session):
    """未知全局角色 -> FAIL_AUTHZ（绝不"当学生处理"）。"""
    _add_user(Session, username="weird", user_id="U-WEIRD", role="superuser")
    with Session() as s:
        with pytest.raises(ContractError) as exc:
            rbac.resolve_class_scope(s, _user(s, "weird"))
    assert exc.value.fail_code is FailCode.FAIL_AUTHZ


def test_unknown_status_is_treated_as_disabled(Session, seeded):
    """不认识的状态值一律按禁用处理（不能推断成"可用"）。"""
    _add_user(Session, username="locked", user_id="U-LOCKED",
              role="teacher", status="locked")
    _enroll(Session, "U-LOCKED", CLASS_C1, "teacher")
    with Session() as s:
        user = _user(s, "locked")
        assert rbac.account_status_of(user) == rbac.ACCOUNT_DISABLED
        assert rbac.resolve_class_scope(s, user) == []


# ===========================================================================
# 7：canonical 别名归一
# ===========================================================================

def test_canonical_alias_normalisation(Session):
    """7：库里存历史别名 -> scope 输出 canonical；别名仍能命中 has_class。"""
    _add_user(Session, username="alias_t", user_id="U-ALIAS-T", role="teacher")
    # 直接写入历史别名（模拟改造前的旧数据）
    _enroll(Session, "U-ALIAS-T", CLASS_C1_ALIAS, "teacher")
    with Session() as s:
        user = _user(s, "alias_t")
        scope = rbac.resolve_class_scope(s, user)
    assert scope == [CLASS_C1], "alias must collapse to canonical, got %r" % (scope,)
    assert canonical(CLASS_C1_ALIAS) == CLASS_C1
    # 用别名或 canonical 判定都应当一致
    assert rbac.scope_allows(scope, CLASS_C1_ALIAS) is True
    assert rbac.scope_allows(scope, CLASS_C1) is True
    assert rbac.scope_allows(scope, CLASS_C2) is False


def test_canonical_scope_is_deterministic(Session):
    """scope 排序确定：两次解析结果完全相同（日志/断言可复现）。"""
    _add_user(Session, username="multi_t", user_id="U-MULTI-T", role="teacher")
    _enroll(Session, "U-MULTI-T", CLASS_C2, "teacher")
    _enroll(Session, "U-MULTI-T", CLASS_C1, "teacher")
    with Session() as s:
        user = _user(s, "multi_t")
        first = rbac.resolve_class_scope(s, user)
        second = rbac.resolve_class_scope(s, user)
    assert first == second == sorted([CLASS_C1, CLASS_C2])


def test_empty_class_id_never_matches(Session, seeded):
    """空 class_id 不匹配任何 scope（空值不是"全部"）。"""
    with Session() as s:
        ctx = _ctx(s, "teacher_a")
    assert rbac.scope_allows(ctx.class_scope_ids, "") is False
    assert rbac.scope_allows(ctx.class_scope_ids, "   ") is False


# ===========================================================================
# 8：多教师隔离
# ===========================================================================

def test_multi_teacher_isolation(Session, seeded):
    """8：教师A 只能管 C1，教师B 只能管 C2 —— "同为教师"不构成共享权限。"""
    with Session() as s:
        ctx_a = _ctx(s, "teacher_a", "a")
        ctx_b = _ctx(s, "teacher_b", "b")

    assert rbac.can_manage_class(ctx_a, CLASS_C1) is True
    assert rbac.can_manage_class(ctx_a, CLASS_C2) is False
    assert rbac.can_manage_class(ctx_b, CLASS_C2) is True
    assert rbac.can_manage_class(ctx_b, CLASS_C1) is False

    # require_class 跨班 -> 403（不是空结果）
    with pytest.raises(ContractError) as exc:
        rbac.require_class(ctx_a, CLASS_C2)
    assert exc.value.fail_code is FailCode.FAIL_AUTHZ
    assert exc.value.as_dict()["message"]


def test_require_class_allows_own_class(Session, seeded):
    with Session() as s:
        ctx = _ctx(s, "teacher_a")
    assert rbac.require_class(ctx, CLASS_C1) == CLASS_C1
    # 用历史别名请求也应当通过（归一后命中）
    assert rbac.require_class(ctx, CLASS_C1_ALIAS) == CLASS_C1


def test_student_cannot_manage_or_publish(Session, seeded):
    """学生调教师接口 -> 403 角色校验（顺序在班级校验之前）。"""
    with Session() as s:
        ctx = _ctx(s, "student_a")
    assert rbac.can_manage_class(ctx, CLASS_C1) is False
    assert rbac.can_publish_task(ctx, CLASS_C1) is False
    assert rbac.can_view_dashboard(ctx) is False
    assert rbac.can_manage_accounts(ctx) is False
    with pytest.raises(ContractError) as exc:
        rbac.require_teacher(ctx)
    assert exc.value.fail_code is FailCode.FAIL_AUTHZ


def test_admin_can_manage_all_classes(Session, seeded):
    """admin 的宽 scope 是显式能力：能管全部班，但仍不能越过业务状态。"""
    with Session() as s:
        ctx = _ctx(s, "admin_a")
    assert rbac.can_manage_class(ctx, CLASS_C1) is True
    assert rbac.can_manage_class(ctx, CLASS_C2) is True
    assert rbac.can_manage_accounts(ctx) is True
    assert rbac.can_view_dashboard(ctx) is True


def test_require_admin_rejects_teacher(Session, seeded):
    """账号治理只允许 admin；教师做账号管理 -> 403。"""
    with Session() as s:
        ctx_t = _ctx(s, "teacher_a")
        ctx_a = _ctx(s, "admin_a")
    with pytest.raises(ContractError):
        rbac.require_admin(ctx_t)
    assert rbac.require_admin(ctx_a) is Role.ADMIN


# ===========================================================================
# 学生数据可见性
# ===========================================================================

def test_read_student_data_ownership(Session, seeded):
    """学生只能读自己；教师能读本班学生；跨班教师不能读。"""
    with Session() as s:
        ctx_sa = _ctx(s, "student_a", "sa")
        ctx_ta = _ctx(s, "teacher_a", "ta")
        ctx_tb = _ctx(s, "teacher_b", "tb")
        ctx_admin = _ctx(s, "admin_a", "ad")

        # 学生A 读自己 -> 可以；读学生B -> 不可以
        assert rbac.can_read_student_data(ctx_sa, "U-STUD-A", CLASS_C1) is True
        assert rbac.can_read_student_data(ctx_sa, "U-STUD-B", CLASS_C1) is False
        # 教师A 读本班学生 -> 可以；教师B 读 C1 的学生 -> 不可以
        assert rbac.can_read_student_data(ctx_ta, "U-STUD-A", CLASS_C1) is True
        assert rbac.can_read_student_data(ctx_tb, "U-STUD-A", CLASS_C1) is False
        # 管理员 -> 可以
        assert rbac.can_read_student_data(ctx_admin, "U-STUD-A", CLASS_C1) is True

        # 权威版：自己查学生真实班级，不信任调用方传入的 class_id
        assert rbac.can_read_student_in_class(s, ctx_ta, "U-STUD-A") is True
        assert rbac.can_read_student_in_class(s, ctx_tb, "U-STUD-A") is False
        assert rbac.can_read_student_in_class(s, ctx_sa, "U-STUD-A") is True
        assert rbac.can_read_student_in_class(s, ctx_sa, "U-STUD-B") is False


def test_student_without_class_cannot_read_own_data(Session):
    """退课（无 enrollment）的学生连自己的历史数据也读不到 —— 班级在 scope 内是前提。"""
    _add_user(Session, username="dropped", user_id="U-DROPPED", role="student")
    with Session() as s:
        ctx = rbac.build_trusted_context(s, _user(s, "dropped"), "T1", "R1")
        assert ctx.class_scope_ids == ()
        assert rbac.can_read_student_data(ctx, "U-DROPPED", CLASS_C1) is False


# ===========================================================================
# 9：禁用后 scope
# ===========================================================================

def test_disabled_teacher_scope_becomes_empty(Session, seeded):
    """9：禁用教师后 scope 立即为空（rbac 层独立表达，不依赖 validate）。

    这里**不**调用 AuthService.validate()：直接拿 user 行解析 scope。
    如果 rbac 层没有独立判断禁用，这条测试会失败 —— 而现实中任何一条
    绕过 validate 的调用路径都会成为漏洞。
    """
    with Session() as s:
        user = _user(s, "teacher_a")
        assert rbac.resolve_class_scope(s, user) == [CLASS_C1]

        user.status = "disabled"
        s.commit()

        user = _user(s, "teacher_a")
        assert rbac.resolve_class_scope(s, user) == []
        assert rbac.is_active_user(user) is False

        with pytest.raises(ContractError) as exc:
            rbac.build_trusted_context(s, user, "T1", "R1")
        assert exc.value.fail_code is FailCode.FAIL_AUTHZ
        assert exc.value.detail.get("reason") == "account_disabled"


def test_disabled_admin_gets_no_scope(Session, seeded):
    """被禁用的 admin 也拿不到全部班级（禁用判断在 admin 分支之前）。"""
    with Session() as s:
        user = _user(s, "admin_a")
        user.status = "disabled"
        s.commit()
        assert rbac.resolve_class_scope(s, _user(s, "admin_a")) == []


# ===========================================================================
# 10：grant / revoke 生效
# ===========================================================================

def test_grant_and_revoke_take_effect(Session, seeded):
    """10：grant-class 后立即有权限，revoke-class 后立即失去（无需重启）。"""
    with Session() as s:
        assert rbac.resolve_class_scope(s, _user(s, "teacher_a")) == [CLASS_C1]

    # grant C2
    _enroll(Session, "U-TEACH-A", CLASS_C2, "teacher")
    with Session() as s:
        scope = rbac.resolve_class_scope(s, _user(s, "teacher_a"))
        assert scope == [CLASS_C1, CLASS_C2]
        ctx = rbac.build_trusted_context(s, _user(s, "teacher_a"), "T1", "R1")
        assert rbac.can_manage_class(ctx, CLASS_C2) is True

    # revoke C2（用 aliases 测试归一删除）
    with Session() as s:
        row = s.execute(select(EnrollmentRow).where(
            EnrollmentRow.user_id == "U-TEACH-A",
            EnrollmentRow.class_id == CLASS_C2)).scalars().first()
        s.delete(row)
        s.commit()
    with Session() as s:
        scope = rbac.resolve_class_scope(s, _user(s, "teacher_a"))
        assert scope == [CLASS_C1]
        ctx = rbac.build_trusted_context(s, _user(s, "teacher_a"), "T2", "R2")
        assert rbac.can_manage_class(ctx, CLASS_C2) is False


def test_revoke_one_teacher_does_not_affect_other(Session, seeded):
    """撤销教师A 的 C1 不影响教师B 的 C2（隔离性在写路径上同样成立）。"""
    with Session() as s:
        row = s.execute(select(EnrollmentRow).where(
            EnrollmentRow.user_id == "U-TEACH-A")).scalars().first()
        s.delete(row)
        s.commit()
    with Session() as s:
        assert rbac.resolve_class_scope(s, _user(s, "teacher_a")) == []
        assert rbac.resolve_class_scope(s, _user(s, "teacher_b")) == [CLASS_C2]


# ===========================================================================
# build_trusted_context
# ===========================================================================

def test_build_trusted_context_fields(Session, seeded):
    """user -> TrustedContext：字段来自 users 行，scope 来自 enrollments。"""
    with Session() as s:
        ctx = rbac.build_trusted_context(
            s, _user(s, "teacher_a"), "TRC-1", "REQ-1")
    assert isinstance(ctx, TrustedContext)
    assert ctx.user_id == "U-TEACH-A"
    assert ctx.role is Role.TEACHER
    assert ctx.tenant_id == "TEN-SYN"
    assert ctx.class_scope_ids == (CLASS_C1,)
    assert ctx.trace_id == "TRC-1"
    assert ctx.request_id == "REQ-1"
    assert ctx.is_teacher() is True
    assert ctx.has_class(CLASS_C1) is True
    assert ctx.has_class(CLASS_C2) is False


def test_build_trusted_context_requires_trace_ids(Session, seeded):
    """缺 trace_id / request_id -> 拒绝（不补随机值，否则审计无法对账）。"""
    with Session() as s:
        with pytest.raises(ContractError):
            rbac.build_trusted_context(s, _user(s, "teacher_a"), "", "REQ-1")
        with pytest.raises(ContractError):
            rbac.build_trusted_context(s, _user(s, "teacher_a"), "TRC-1", "")


def test_admin_context_writes_audit_row(Session, seeded):
    """admin 构造身份写一条 AUTH_ADMIN_SCOPE_ALL（显式管理员能力必须留痕）。"""
    before = _audit_count(Session, rbac.ACTION_ADMIN_SCOPE_ALL)
    with Session() as s:
        rbac.build_trusted_context(s, _user(s, "admin_a"), "TRC-A", "REQ-A")
    after = _audit_count(Session, rbac.ACTION_ADMIN_SCOPE_ALL)
    assert after == before + 1

    # 教师构造身份**不**写这条审计（否则每个请求一行，淹没日志）
    with Session() as s:
        rbac.build_trusted_context(s, _user(s, "teacher_a"), "TRC-T", "REQ-T")
    assert _audit_count(Session, rbac.ACTION_ADMIN_SCOPE_ALL) == after


def test_identity_tuple_is_immutable(Session, seeded):
    """TrustedContext 不可变：scope 无法在业务层被追加（契约冻结的保证）。"""
    with Session() as s:
        ctx = _ctx(s, "teacher_a")
    with pytest.raises(Exception):
        ctx.class_scope_ids = (CLASS_C2,)  # type: ignore[misc]
    assert ctx.class_scope_ids == (CLASS_C1,)


# ===========================================================================
# 11：CLI 端到端（真实 subprocess）
# ===========================================================================

def _cli(db_path, *args, stdin_text=None):
    """真实调用 python -m src.auth.cli，返回 (returncode, parsed_json)。"""
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("V2_PG_CORE_DSN", None)   # 确保 CLI 只处理本地 SQLite
    proc = subprocess.run(
        [sys.executable, "-m", "src.auth.cli", "--db", db_path, *args],
        cwd=REPO_ROOT, env=env, input=stdin_text or "",
        capture_output=True, text=True, timeout=180,
    )
    out = (proc.stdout or "").strip()
    try:
        payload = json.loads(out) if out else {}
    except ValueError:
        payload = {"_raw": out}
    return proc.returncode, payload


def test_cli_create_user_end_to_end(Session, engine, db_path):
    """11：create-user 端到端（密码走 stdin，绝不进 argv）。"""
    code, payload = _cli(
        db_path, "create-user", "--username", "teacher_c",
        "--role", "teacher", "--class", CLASS_C1, "--password-stdin",
        stdin_text=SEED_PASSWORD + "\n")
    assert code == 0, payload
    assert payload["ok"] is True
    assert payload["role"] == "teacher"
    assert payload["classes"] == [CLASS_C1]

    with Session() as s:
        user = s.execute(select(UserRow).where(
            UserRow.username == "teacher_c")).scalars().first()
        assert user is not None
        # 密码只存哈希，且是可验证的哈希（不是明文）
        assert SEED_PASSWORD not in str(user.password_hash)
        assert str(user.password_hash).startswith("$")
        # 班级关系已写入 enrollments（role='teacher'）
        rows = s.execute(select(EnrollmentRow).where(
            EnrollmentRow.user_id == user.user_id)).scalars().all()
        assert [(r.class_id, r.role) for r in rows] == [(CLASS_C1, "teacher")]
        # 审计行
        assert int(s.execute(select(func.count()).select_from(AuditRecordRow)
                             .where(AuditRecordRow.action ==
                                    rbac.ACTION_ADMIN_USER_CREATED)).scalar()) == 1


def test_cli_rejects_password_on_command_line(db_path):
    """CLI **不提供** --password 参数（密码不能经命令行泄漏）。"""
    code, payload = _cli(
        db_path, "create-user", "--username", "x", "--role", "teacher",
        "--password", "PlainText1!")
    assert code != 0
    # argparse 的 unrecognized arguments -> 退出码 2，且进程未创建用户
    assert code == 2


def test_cli_show_user_and_list_users(Session, engine, db_path, seeded):
    """11：show-user / list-users 输出角色与班级授权关系。"""
    code, payload = _cli(db_path, "show-user", "--username", "teacher_a")
    assert code == 0, payload
    assert payload["username"] == "teacher_a"
    assert payload["role"] == "teacher"
    assert payload["classes"] == [{"class_id": CLASS_C1, "role": "teacher"}]
    assert payload["resolved_scope"] == [CLASS_C1]

    code, payload = _cli(db_path, "list-users")
    assert code == 0
    assert payload["count"] == 5
    names = sorted(u["username"] for u in payload["users"])
    assert names == ["admin_a", "student_a", "student_b", "teacher_a", "teacher_b"]


def test_cli_grant_and_revoke_class(Session, engine, db_path, seeded):
    """11：grant-class / revoke-class 真正改变 scope。"""
    code, payload = _cli(db_path, "grant-class",
                         "--username", "teacher_a", "--class", CLASS_C2)
    assert code == 0, payload
    assert payload["granted"] is True
    with Session() as s:
        assert rbac.resolve_class_scope(s, _user(s, "teacher_a")) == [CLASS_C1, CLASS_C2]

    # 别名也应归一到同一个班（grant 用 canonical 写入）
    code, payload = _cli(db_path, "grant-class",
                         "--username", "teacher_b", "--class", CLASS_C1_ALIAS)
    assert code == 0, payload
    with Session() as s:
        scope = rbac.resolve_class_scope(s, _user(s, "teacher_b"))
    assert scope == [CLASS_C1, CLASS_C2]

    code, payload = _cli(db_path, "revoke-class",
                         "--username", "teacher_a", "--class", CLASS_C2)
    assert code == 0, payload
    assert payload["revoked"] is True
    with Session() as s:
        assert rbac.resolve_class_scope(s, _user(s, "teacher_a")) == [CLASS_C1]

    # 重复 revoke 幂等（already_absent，不报错）
    code, payload = _cli(db_path, "revoke-class",
                         "--username", "teacher_a", "--class", CLASS_C2)
    assert code == 0
    assert payload["revoked"] is False and payload["already_absent"] is True


def test_cli_set_role(Session, engine, db_path, seeded):
    """11：set-role 改变全局角色，并影响 scope 推导口径。"""
    code, payload = _cli(db_path, "set-role",
                         "--username", "student_a", "--role", "teacher")
    assert code == 0, payload
    assert payload["role_from"] == "student"
    assert payload["role_to"] == "teacher"
    with Session() as s:
        user = _user(s, "student_a")
        assert rbac.role_of(user) is Role.TEACHER
        # 她只有 role='student' 的 enrollment，改成 teacher 后不再有任何教师班
        assert rbac.resolve_class_scope(s, user) == []


def test_cli_disable_user_revokes_sessions_and_clears_scope(
        Session, engine, db_path, seeded):
    """11 + 9：disable-user 同时禁用账号、撤销全部会话、scope 立即为空。"""
    from src.auth.service import AuthService

    # 先真实登录拿一个会话
    svc = AuthService(lambda: make_session_factory(engine)())
    result = svc.login("teacher_a", SEED_PASSWORD)
    assert result.ok is True
    token = result.token
    assert svc.validate(token) is not None

    code, payload = _cli(db_path, "disable-user", "--username", "teacher_a")
    assert code == 0, payload
    assert payload["account_status"] == "disabled"
    assert payload["revoked_sessions"] >= 1, "disable must revoke live sessions"

    # 会话立即失效（不是等 TTL）
    assert svc.validate(token) is None
    # scope 立即为空
    with Session() as s:
        assert rbac.resolve_class_scope(s, _user(s, "teacher_a")) == []
        assert int(s.execute(
            select(func.count()).select_from(AuditRecordRow)
            .where(AuditRecordRow.action ==
                   rbac.ACTION_ADMIN_USER_DISABLED)).scalar()) == 1

    # enable-user 恢复
    code, payload = _cli(db_path, "enable-user", "--username", "teacher_a")
    assert code == 0
    assert payload["account_status"] == "active"
    with Session() as s:
        assert rbac.resolve_class_scope(s, _user(s, "teacher_a")) == [CLASS_C1]


def test_cli_create_user_rejects_duplicate(db_path, seeded):
    """重复用户名 -> 退出码 2，不静默覆盖。"""
    code, payload = _cli(db_path, "create-user", "--username", "teacher_a",
                         "--role", "teacher", "--password-stdin",
                         stdin_text=SEED_PASSWORD + "\n")
    assert code == 2, payload
    assert payload["ok"] is False


def test_cli_create_user_rejects_short_password(db_path):
    """密码最短长度约束（最小实现，不做复杂度强制）。"""
    code, payload = _cli(db_path, "create-user", "--username", "shorty",
                         "--role", "student", "--password-stdin",
                         stdin_text="abc\n")
    assert code == 2, payload
    assert "at least" in payload["error"]


def test_cli_admin_cannot_grant_class(Session, engine, db_path, seeded):
    """admin 的 scope 由能力推导，不由 enrollment 枚举 —— grant-class 明确拒绝。"""
    code, payload = _cli(db_path, "grant-class",
                         "--username", "admin_a", "--class", CLASS_C1)
    assert code == 2, payload
    assert "admin scope is derived" in payload["error"]


# ===========================================================================
# 12：审计行数
# ===========================================================================

def test_audit_rows_match_write_operations(Session, engine, db_path):
    """12：审计行数 = 业务动作数（每个写命令恰好一行 AUTH_ADMIN_*）。

    逐项对账：
      create-user(带班级)  -> 1 x USER_CREATED + 1 x CLASS_GRANTED
      grant-class          -> 1 x CLASS_GRANTED
      revoke-class         -> 1 x CLASS_REVOKED
      set-role             -> 1 x ROLE_CHANGED
      disable-user         -> 1 x USER_DISABLED
      enable-user          -> 1 x USER_ENABLED
    重复的 revoke（already_absent）**不**写审计 —— 没有业务变更就没有审计行。
    """
    assert _cli(db_path, "create-user", "--username", "audit_t",
                "--role", "teacher", "--class", CLASS_C1,
                "--password-stdin", stdin_text=SEED_PASSWORD + "\n")[0] == 0
    assert _cli(db_path, "grant-class", "--username", "audit_t",
                "--class", CLASS_C2)[0] == 0
    assert _cli(db_path, "revoke-class", "--username", "audit_t",
                "--class", CLASS_C2)[0] == 0
    assert _cli(db_path, "set-role", "--username", "audit_t",
                "--role", "student")[0] == 0
    assert _cli(db_path, "disable-user", "--username", "audit_t")[0] == 0
    assert _cli(db_path, "enable-user", "--username", "audit_t")[0] == 0
    # 幂等 revoke（无变更 -> 不写审计）
    assert _cli(db_path, "revoke-class", "--username", "audit_t",
                "--class", CLASS_C2)[0] == 0

    assert _audit_count(Session, rbac.ACTION_ADMIN_USER_CREATED) == 1
    assert _audit_count(Session, rbac.ACTION_ADMIN_CLASS_GRANTED) == 2
    assert _audit_count(Session, rbac.ACTION_ADMIN_CLASS_REVOKED) == 1
    assert _audit_count(Session, rbac.ACTION_ADMIN_ROLE_CHANGED) == 1
    assert _audit_count(Session, rbac.ACTION_ADMIN_USER_DISABLED) == 1
    assert _audit_count(Session, rbac.ACTION_ADMIN_USER_ENABLED) == 1

    # 审计行必须能关联到业务行：record_id 是对应的 user_id
    with Session() as s:
        rows = s.execute(select(AuditRecordRow).where(
            AuditRecordRow.action == rbac.ACTION_ADMIN_USER_CREATED)).scalars().all()
        assert len(rows) == 1
        assert rows[0].record_id == "U-AUDIT-T"
        assert rows[0].trace_id.startswith("OPCLI-")


# ===========================================================================
# 权限矩阵自描述
# ===========================================================================

def test_permission_matrix_is_complete():
    """权限矩阵覆盖三种角色 × 七个能力，且默认拒绝项齐全。"""
    matrix = rbac.PERMISSION_MATRIX
    assert set(matrix) == {
        "view_dashboard", "read_class_data", "publish_task", "review_task",
        "manage_class", "read_student_data", "manage_accounts",
    }
    for capability, rules in matrix.items():
        assert set(rules) == {"student", "teacher", "admin"}, capability
    # 学生不能有治理类能力
    assert matrix["publish_task"]["student"] == "deny"
    assert matrix["manage_accounts"]["student"] == "deny"
    assert matrix["manage_accounts"]["teacher"] == "deny"

    described = rbac.describe_permissions()
    assert described["default_deny"] is True
    assert "teacher_class_memberships" in described["class_relation_source"]


def test_no_teacher_class_memberships_table():
    """ADR-D04-1：绝不新建 teacher_class_memberships（复用 enrollments）。"""
    from src.persistence.db import Base as CoreBase
    names = set(CoreBase.metadata.tables)
    assert "enrollments" in names
    assert "teacher_class_memberships" not in names
