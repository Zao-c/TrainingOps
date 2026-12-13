# -*- coding: utf-8 -*-
"""V2-D04-AUTH-RBAC / Agent A：身份认证模块验收测试。

覆盖（对应任务卡的 13 项）
-------------------------
 1. 正确登录
 2. 错误密码
 3. 不存在用户
 4. 禁用账号
 5. 连续失败限流
 6. 正常 logout
 7. logout 幂等
 8. 会话过期（注入 now）
 9. 会话撤销
10. validate 返回的 role / class_ids 正确
11. 密码哈希不可逆（不出现明文）
12. token 摘要 != 明文
13. 并发会话（同一用户多 token 并存）

额外安全断言（本轮铁律的机械证明）
---------------------------------
* 账号不存在 / 密码错 / 禁用 / 锁定 四条路径对外**完全等价**（同一个 FailCode
  同一句话），不泄露账号存在性；
* 服务端存的 token 是摘要，不是明文；库里找不到明文 token；
* 审计不落明文 user_id（actor_hash），日志不含明文 token；
* demo 模式下的 login 行为；
* config 模式闸门（prod+demo 启动即失败）。

测试口径说明（不伪造）
--------------------
全部在 SQLite :memory: + 合成身份上跑，**不是** PostgreSQL 证据，也**不是**
真实账号体系的证据。真实 PostgreSQL 与浏览器端 Cookie/CSRF 场景标记为
NOT PERFORMED（见 tests 末尾的 test_not_performed_* 显式跳过并说明原因）。
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from src.auth import config as AUTH_CONFIG
from src.auth import passwords as PW
from src.auth import tokens as TOK
from src.auth.models import AuthLoginAttemptRow, AuthSessionRow, UserRow
from src.auth.service import (
    ACTION_LOGIN,
    ACTION_LOGIN_FAILED,
    ACTION_LOGOUT,
    ACTION_SESSION_REVOKED,
    REASON_ACCOUNT_MISSING,
    REASON_BAD_PASSWORD,
    REASON_DISABLED,
    REASON_LOCKED,
    AuthService,
    iso,
    utc_now,
)
from src.contracts import FailCode, Role
from src.persistence import init_db, make_engine, make_session_factory, seed_synthetic_p01
from src.persistence.models import AuditRecordRow, EnrollmentRow

#: 合成测试身份（无真实凭据）。
SYN_TENANT = "TEN-SYN"
PASSWORD = "synthetic-pass-123"
NOW = datetime(2026, 11, 13, 0, 0, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------
@pytest.fixture()
def session_factory():
    """一个干净的 :memory: 库（已 seed 班级关系）。"""
    engine = make_engine("sqlite:///:memory:")
    init_db(engine, seed_synthetic_p01)
    return make_session_factory(engine)


@pytest.fixture()
def service(session_factory):
    """明确的限流参数，避免测试依赖环境变量。"""
    return AuthService(session_factory, ttl_seconds=3600,
                       max_failed_attempts=5, lock_window_seconds=300)


def make_user(session_factory, *, user_id="U-SYN-T1", username="teacher1",
              role="teacher", status="active", password=PASSWORD):
    """建一个合成账号。密码只存哈希。"""
    with session_factory() as s:
        row = UserRow(
            user_id=user_id,
            username=username,
            password_hash=PW.hash_password(password),
            role=role,
            tenant_id=SYN_TENANT,
            status=status,
            display_name="合成教师",
            created_at=iso(NOW),
        )
        s.add(row)
        s.commit()
    return user_id


# ---------------------------------------------------------------------------
# 1. 正确登录
# ---------------------------------------------------------------------------
def test_01_login_success(service, session_factory):
    make_user(session_factory)
    result = service.login("teacher1", PASSWORD, now=NOW)

    assert result.ok is True
    assert result.fail_code is None
    assert result.token, "login must return a token"
    assert result.session_id.startswith("SES-")
    # 会话行确实落库，且存的是摘要
    with session_factory() as s:
        row = s.execute(select(AuthSessionRow)).scalars().one()
        assert row.user_id == "U-SYN-T1"
        assert row.revoked_at is None
        assert row.token_hash == TOK.token_digest(result.token)
    # 审计：AUTH_LOGIN 写了一条
    with session_factory() as s:
        actions = [r.action for r in s.execute(select(AuditRecordRow)).scalars().all()]
        assert ACTION_LOGIN in actions


def test_01b_login_token_is_not_the_username_or_password(service, session_factory):
    """token 必须是不可猜的随机串，不能与任何输入相关。"""
    make_user(session_factory)
    a = service.login("teacher1", PASSWORD, now=NOW)
    b = service.login("teacher1", PASSWORD, now=NOW)
    assert a.token != b.token, "每次登录必须轮换新 token（防会话固定）"
    assert PASSWORD not in a.token
    assert "teacher1" not in a.token
    # 256 bit 熵 -> token_urlsafe(32) 是 43 字符
    assert len(a.token) >= 43


# ---------------------------------------------------------------------------
# 2. 错误密码
# ---------------------------------------------------------------------------
def test_02_login_wrong_password(service, session_factory):
    make_user(session_factory)
    result = service.login("teacher1", "wrong-password-999", now=NOW)

    assert result.ok is False
    assert result.token == ""
    assert result.fail_code is FailCode.FAIL_AUTHZ
    assert result.reason == REASON_BAD_PASSWORD
    # 不泄露"密码错了"这种可用信息：对外文案统一
    assert result.message == "invalid username or password"
    # 不建会话
    with session_factory() as s:
        assert s.execute(select(AuthSessionRow)).scalars().all() == []


# ---------------------------------------------------------------------------
# 3. 不存在用户（且不泄露存在性）
# ---------------------------------------------------------------------------
def test_03_login_unknown_user(service, session_factory):
    result = service.login("nobody-here", PASSWORD, now=NOW)
    assert result.ok is False
    assert result.fail_code is FailCode.FAIL_AUTHZ
    assert result.reason == REASON_ACCOUNT_MISSING
    assert result.message == "invalid username or password"


def test_03b_failure_messages_are_indistinguishable(service, session_factory):
    """账号不存在 / 密码错 / 禁用 三条路径对外必须完全等价。

    这是"不泄露用户是否存在"的机械证明：比较 (ok, fail_code, message)。
    只有内部 reason 不同（且 reason 绝不进响应体）。
    """
    make_user(session_factory, user_id="U-SYN-A", username="exists", role="student")
    make_user(session_factory, user_id="U-SYN-B", username="disabled_u",
              role="student", status="disabled")

    missing = service.login("does-not-exist", PASSWORD, now=NOW)
    bad_pw = service.login("exists", "wrong-password-99", now=NOW)
    disabled = service.login("disabled_u", PASSWORD, now=NOW)

    triple = {(r.ok, r.fail_code, r.message) for r in (missing, bad_pw, disabled)}
    assert triple == {(False, FailCode.FAIL_AUTHZ, "invalid username or password")}
    # 内部 reason 仍然是可区分的（给运维诊断用，但不回客户端）
    assert {missing.reason, bad_pw.reason, disabled.reason} == {
        REASON_ACCOUNT_MISSING, REASON_BAD_PASSWORD, REASON_DISABLED}


# ---------------------------------------------------------------------------
# 4. 禁用账号
# ---------------------------------------------------------------------------
def test_04_disabled_account_cannot_login(service, session_factory):
    make_user(session_factory, status="disabled")
    result = service.login("teacher1", PASSWORD, now=NOW)
    assert result.ok is False
    assert result.fail_code is FailCode.FAIL_AUTHZ
    assert result.reason == REASON_DISABLED


def test_04b_disable_takes_effect_immediately_for_live_session(service, session_factory):
    """禁用必须**立即**生效：不等会话过期。"""
    make_user(session_factory)
    login = service.login("teacher1", PASSWORD, now=NOW)
    assert service.validate(login.token, now=NOW) is not None

    # 管理侧禁用账号（模拟 B 的 CLI 动作：改状态 + 撤销会话）
    with session_factory() as s:
        row = s.execute(select(UserRow).where(UserRow.username == "teacher1")).scalars().one()
        row.status = "disabled"
        s.commit()

    # 即使会话还没过期、也还没被撤销，validate 也必须立刻拒绝
    assert service.validate(login.token, now=NOW) is None


# ---------------------------------------------------------------------------
# 5. 连续失败限流
# ---------------------------------------------------------------------------
def test_05_lockout_after_max_failed_attempts(service, session_factory):
    make_user(session_factory)
    # 前 5 次：都是普通的密码错误
    for i in range(5):
        r = service.login("teacher1", "wrong-password-%d" % i, now=NOW)
        assert r.ok is False
        assert r.reason == REASON_BAD_PASSWORD

    # 第 6 次：即使密码正确也必须被锁定拒绝
    blocked = service.login("teacher1", PASSWORD, now=NOW)
    assert blocked.ok is False
    assert blocked.fail_code is FailCode.FAIL_AUTHZ
    assert blocked.reason == REASON_LOCKED
    assert blocked.locked_until
    # 锁定也返回统一文案，不告诉攻击者"你被锁了"还是"密码错"
    assert blocked.message == "invalid username or password"


def test_05b_lockout_expires_after_window(service, session_factory):
    make_user(session_factory)
    for i in range(5):
        service.login("teacher1", "wrong-password-%d" % i, now=NOW)
    assert service.login("teacher1", PASSWORD, now=NOW).ok is False

    # 窗口过去之后可以正常登录
    later = NOW + timedelta(seconds=301)
    ok = service.login("teacher1", PASSWORD, now=later)
    assert ok.ok is True


def test_05c_success_resets_the_failure_streak(service, session_factory):
    """成功登录必须清零"连续失败"计数，历史失败不该拖累后续。"""
    make_user(session_factory)
    for i in range(4):
        service.login("teacher1", "wrong-password-%d" % i, now=NOW)
    assert service.login("teacher1", PASSWORD, now=NOW).ok is True
    # 再失败 4 次仍不该锁（因为前面已被成功清零）
    for i in range(4):
        r = service.login("teacher1", "wrong-again-%d" % i, now=NOW)
        assert r.reason == REASON_BAD_PASSWORD
    # 第 5 次失败后才会锁
    service.login("teacher1", "wrong-final", now=NOW)
    assert service.login("teacher1", PASSWORD, now=NOW).reason == REASON_LOCKED


def test_05d_lockout_applies_to_unknown_usernames_too(service, session_factory):
    """不存在的用户名**也**要被限流——否则换用户名就绕过。

    这正是"限流用独立表而不是 users 列"的原因：没有 users 行可写。
    """
    for i in range(5):
        service.login("ghost-user", "wrong-%d" % i, now=NOW)
    blocked = service.login("ghost-user", "wrong-6", now=NOW)
    assert blocked.reason == REASON_LOCKED
    # 且这不能泄露"ghost-user 不存在"：文案仍统一
    assert blocked.message == "invalid username or password"


# ---------------------------------------------------------------------------
# 6/7. logout 与幂等
# ---------------------------------------------------------------------------
def test_06_logout_revokes_session(service, session_factory):
    make_user(session_factory)
    login = service.login("teacher1", PASSWORD, now=NOW)
    assert service.validate(login.token, now=NOW) is not None

    assert service.logout(login.token, now=NOW) is True
    assert service.validate(login.token, now=NOW) is None

    with session_factory() as s:
        row = s.execute(select(AuthSessionRow)).scalars().one()
        assert row.revoked_at is not None
        actions = [r.action for r in s.execute(select(AuditRecordRow)).scalars().all()]
        assert ACTION_LOGOUT in actions


def test_07_logout_is_idempotent(service, session_factory):
    make_user(session_factory)
    login = service.login("teacher1", PASSWORD, now=NOW)

    first = service.logout(login.token, now=NOW)
    second = service.logout(login.token, now=NOW)
    third = service.logout(login.token, now=NOW)

    assert first is True
    assert second is False and third is False
    # 幂等不报错：第二次不重复写审计
    with session_factory() as s:
        logout_audits = [r for r in s.execute(select(AuditRecordRow)).scalars().all()
                         if r.action == ACTION_LOGOUT]
        assert len(logout_audits) == 1

    # 完全未知的 token 也不报错
    assert service.logout("not-a-real-token", now=NOW) is False
    assert service.logout("", now=NOW) is False


# ---------------------------------------------------------------------------
# 8. 会话过期（注入 now）
# ---------------------------------------------------------------------------
def test_08_session_expires(service, session_factory):
    make_user(session_factory)
    login = service.login("teacher1", PASSWORD, now=NOW)
    # TTL=3600s
    assert service.validate(login.token, now=NOW + timedelta(seconds=3599)) is not None
    assert service.validate(login.token, now=NOW + timedelta(seconds=3601)) is None


def test_08b_expiry_is_judged_by_server_clock_not_client(service, session_factory):
    """过期判定只认服务端时钟：客户端无法通过任何输入延长会话。"""
    make_user(session_factory)
    login = service.login("teacher1", PASSWORD, now=NOW)
    with session_factory() as s:
        row = s.execute(select(AuthSessionRow)).scalars().one()
        # 服务端记录的绝对过期时刻就是 NOW + ttl
        expected = NOW + timedelta(seconds=3600)
        stored = row.expires_at
    assert stored == iso(expected)
    # 把库里的过期时间篡改成很远以后 —— validate 仍应基于该值判定，
    # 但**没有任何客户端入参**能影响它（validate 只接受 token）。
    assert service.validate(login.token, now=expected + timedelta(seconds=1)) is None


# ---------------------------------------------------------------------------
# 9. 会话撤销（revoke_all_for_user）
# ---------------------------------------------------------------------------
def test_09_revoke_all_for_user(service, session_factory):
    make_user(session_factory)
    a = service.login("teacher1", PASSWORD, now=NOW)
    b = service.login("teacher1", PASSWORD, now=NOW)
    c = service.login("teacher1", PASSWORD, now=NOW)

    revoked = service.revoke_all_for_user("U-SYN-T1", now=NOW)
    assert revoked == 3
    for res in (a, b, c):
        assert service.validate(res.token, now=NOW) is None

    with session_factory() as s:
        actions = [r.action for r in s.execute(select(AuditRecordRow)).scalars().all()]
        # 用**前缀**统计：真实值是 "AUTH_SESSION_REVOKED:<reason>"
        revoked_actions = [a for a in actions if a.startswith(ACTION_SESSION_REVOKED)]
        assert len(revoked_actions) == 3
        assert all(a == ACTION_SESSION_REVOKED + ":unspecified" for a in revoked_actions)
        # 批量撤销与用户自助登出必须可区分（S19 对账）
        assert ACTION_LOGOUT not in actions

    # 幂等：再撤销一次是 0 条
    assert service.revoke_all_for_user("U-SYN-T1", now=NOW) == 0


def test_09c_revoke_reason_distinguishes_admin_disable_from_password_change(
        service, session_factory):
    """审计必须能区分"管理员禁用"与"改密"导致的批量撤销（S19 对账）。

    对账口径：总数用 action LIKE 'AUTH_SESSION_REVOKED%' 统计，
    明细用后缀区分；AUTH_LOGOUT 是用户自助动作，单独计数。
    """
    from src.auth.service import (
        REVOKE_ADMIN_DISABLE, REVOKE_PASSWORD_CHANGE, REVOKE_SECURITY, REVOKE_UNSPECIFIED)

    make_user(session_factory)
    service.login("teacher1", PASSWORD, now=NOW)
    service.login("teacher1", PASSWORD, now=NOW)

    assert service.revoke_all_for_user(
        "U-SYN-T1", now=NOW, reason=REVOKE_ADMIN_DISABLE) == 2

    service.login("teacher1", PASSWORD, now=NOW)
    assert service.revoke_all_for_user(
        "U-SYN-T1", now=NOW, reason=REVOKE_PASSWORD_CHANGE) == 1

    service.login("teacher1", PASSWORD, now=NOW)
    assert service.revoke_all_for_user(
        "U-SYN-T1", now=NOW, reason=REVOKE_SECURITY) == 1

    # 非法 reason 不猜测，落到 unspecified
    service.login("teacher1", PASSWORD, now=NOW)
    assert service.revoke_all_for_user(
        "U-SYN-T1", now=NOW, reason="whatever-random") == 1

    with session_factory() as s:
        actions = [r.action for r in s.execute(select(AuditRecordRow)).scalars().all()]

    by_reason = {}
    for a in actions:
        if a.startswith(ACTION_SESSION_REVOKED + ":"):
            by_reason[a.split(":", 1)[1]] = by_reason.get(a.split(":", 1)[1], 0) + 1
    assert by_reason[REVOKE_ADMIN_DISABLE] == 2
    assert by_reason[REVOKE_PASSWORD_CHANGE] == 1
    assert by_reason[REVOKE_SECURITY] == 1
    assert by_reason[REVOKE_UNSPECIFIED] == 1
    # 恒等式：撤销审计条数 == 被撤销的会话数
    assert sum(by_reason.values()) == 5


def test_09b_revoke_does_not_touch_other_users(service, session_factory):
    make_user(session_factory, user_id="U-SYN-T1", username="teacher1", role="teacher")
    make_user(session_factory, user_id="U-SYN-A", username="student_a", role="student")
    t = service.login("teacher1", PASSWORD, now=NOW)
    s1 = service.login("student_a", PASSWORD, now=NOW)

    service.revoke_all_for_user("U-SYN-T1", now=NOW)
    assert service.validate(t.token, now=NOW) is None
    assert service.validate(s1.token, now=NOW) is not None, "别的用户的会话不能被连带撤销"


# ---------------------------------------------------------------------------
# 10. validate 返回的 role / class_ids 正确
# ---------------------------------------------------------------------------
def test_10_validate_returns_correct_role_and_classes(service, session_factory):
    # 学生甲：种子 enrollment 是 C1-SYN / student
    make_user(session_factory, user_id="U-SYN-A", username="student_a", role="student")
    login = service.login("student_a", PASSWORD, now=NOW)
    principal = service.validate(login.token, now=NOW)

    assert principal is not None
    assert principal.user_id == "U-SYN-A"
    assert principal.role is Role.STUDENT
    assert principal.class_scope_ids == ("C1-SYN",)
    assert principal.tenant_id == SYN_TENANT

    # 教师：C1-SYN / teacher
    make_user(session_factory, user_id="U-SYN-T1", username="teacher1", role="teacher")
    t = service.login("teacher1", PASSWORD, now=NOW)
    tp = service.validate(t.token, now=NOW)
    assert tp.role is Role.TEACHER
    assert tp.class_scope_ids == ("C1-SYN",)


def test_10b_class_scope_comes_from_enrollments_not_client_input(service, session_factory):
    """班级作用域由 enrollments 派生；没有任何客户端入参能扩大它。"""
    make_user(session_factory, user_id="U-SYN-B", username="student_b", role="student")
    login = service.login("student_b", PASSWORD, now=NOW)
    principal = service.validate(login.token, now=NOW)
    # 学生乙在种子里只属于 C2-SYN
    assert principal.class_scope_ids == ("C2-SYN",)
    assert "C1-SYN" not in principal.class_scope_ids


def test_10c_invalid_role_fails_closed_to_student(session_factory, service):
    """role 列被写坏时降级为最小权限，绝不升级成 teacher/admin。"""
    make_user(session_factory, user_id="U-SYN-X", username="broken_role", role="superuser")
    login = service.login("broken_role", PASSWORD, now=NOW)
    principal = service.validate(login.token, now=NOW)
    assert principal.role is Role.STUDENT


# ---------------------------------------------------------------------------
# 11. 密码哈希不可逆
# ---------------------------------------------------------------------------
def test_11_password_hash_does_not_contain_plaintext(service, session_factory):
    make_user(session_factory)
    with session_factory() as s:
        row = s.execute(select(UserRow)).scalars().one()
        stored = row.password_hash

    assert stored != PASSWORD
    assert PASSWORD not in stored
    # 带算法前缀，便于将来迁移
    assert stored.startswith(PW.ARGON2_PREFIX) or stored.startswith(PW.SCRYPT_PREFIX)
    # 能验证，且错密码不能通过
    assert PW.verify_password(stored, PASSWORD) is True
    assert PW.verify_password(stored, PASSWORD + "x") is False


def test_11b_hash_is_salted(service, session_factory):
    """同一个密码两次哈希必须不同（有 salt），否则可被彩虹表。"""
    h1 = PW.hash_password(PASSWORD)
    h2 = PW.hash_password(PASSWORD)
    assert h1 != h2
    assert PW.verify_password(h1, PASSWORD) and PW.verify_password(h2, PASSWORD)


def test_11c_password_never_appears_in_audit_or_session_tables(service, session_factory):
    """全表扫描：任何列都不得出现明文密码。"""
    make_user(session_factory)
    service.login("teacher1", PASSWORD, now=NOW)
    service.login("teacher1", "wrong-password-xyz", now=NOW)

    with session_factory() as s:
        for table in (UserRow, AuthSessionRow, AuthLoginAttemptRow, AuditRecordRow):
            for row in s.execute(select(table)).scalars().all():
                for col in table.__table__.columns:
                    value = getattr(row, col.name, None)
                    if isinstance(value, str):
                        assert PASSWORD not in value, (table.__name__, col.name)
                        assert "wrong-password-xyz" not in value, (table.__name__, col.name)


# ---------------------------------------------------------------------------
# 12. token 摘要 != 明文
# ---------------------------------------------------------------------------
def test_12_token_digest_differs_from_token(service, session_factory):
    make_user(session_factory)
    login = service.login("teacher1", PASSWORD, now=NOW)
    digest = TOK.token_digest(login.token)

    assert digest != login.token
    assert len(digest) == 64          # sha256 hex
    assert login.token not in digest

    # 库里存的必须是摘要，**明文 token 不能出现在库里任何地方**
    with session_factory() as s:
        row = s.execute(select(AuthSessionRow)).scalars().one()
        assert row.token_hash == digest
        for col in AuthSessionRow.__table__.columns:
            value = getattr(row, col.name, None)
            if isinstance(value, str):
                assert value != login.token, ("plaintext token in column", col.name)


def test_12b_token_digest_is_deterministic_and_stable():
    """摘要必须确定：同一 token 永远映射到同一会话行。"""
    token = TOK.new_token()
    assert TOK.token_digest(token) == TOK.token_digest(token)
    assert TOK.token_digest("") == ""
    assert TOK.token_digest(None) == ""
    # 两个不同 token 撞同一摘要的概率可忽略
    assert TOK.token_digest(TOK.new_token()) != TOK.token_digest(TOK.new_token())


def test_12c_fingerprint_is_log_safe():
    """日志用的指印只有 8 位，不能反推 token。"""
    token = TOK.new_token()
    fp = TOK.token_fingerprint(token)
    assert len(fp) == TOK.FINGERPRINT_CHARS
    assert fp == TOK.token_digest(token)[:8]
    assert token not in fp


def test_12d_logs_never_contain_plaintext_token_or_password(
        service, session_factory, caplog):
    """服务层与 handler 都不得把明文 token / 密码写进日志。"""
    make_user(session_factory)
    with caplog.at_level(logging.DEBUG):
        result = service.login("teacher1", PASSWORD, now=NOW)
        service.validate(result.token, now=NOW)
        service.logout(result.token, now=NOW)
        service.login("teacher1", "wrong-password-zzz", now=NOW)

    text = caplog.text
    assert result.token not in text
    assert PASSWORD not in text
    assert "wrong-password-zzz" not in text


# ---------------------------------------------------------------------------
# 13. 并发会话（同一用户多 token 并存）
# ---------------------------------------------------------------------------
def test_13_concurrent_sessions_coexist(service, session_factory):
    make_user(session_factory)
    a = service.login("teacher1", PASSWORD, now=NOW)
    b = service.login("teacher1", PASSWORD, now=NOW)

    assert a.token != b.token
    assert a.session_id != b.session_id
    # 两个 token 同时有效（多端登录是特性，不是缺陷）
    assert service.validate(a.token, now=NOW) is not None
    assert service.validate(b.token, now=NOW) is not None

    # 撤销其中一个，不影响另一个
    assert service.logout(a.token, now=NOW) is True
    assert service.validate(a.token, now=NOW) is None
    assert service.validate(b.token, now=NOW) is not None

    with session_factory() as s:
        rows = s.execute(select(AuthSessionRow)).scalars().all()
        assert len(rows) == 2


def test_13b_new_login_rotates_and_does_not_invalidate_old(service, session_factory):
    """登录轮换 = 每次都发新 token；但**不**自动杀掉其它端（多端是特性）。"""
    make_user(session_factory)
    tokens = [service.login("teacher1", PASSWORD, now=NOW).token for _ in range(3)]
    assert len(set(tokens)) == 3
    for t in tokens:
        assert service.validate(t, now=NOW) is not None


# ---------------------------------------------------------------------------
# 额外：身份字段注入、审计脱敏、config 闸门、passwords 回退
# ---------------------------------------------------------------------------
def test_extra_identity_injection_is_rejected_by_routes(session_factory):
    """请求体带身份字段 -> 400 FAIL_SCHEMA（并且 detail 标记 authz 企图）。

    契约形态（Lead 最终版）：dispatch_unauthenticated() **返回** (status, body)，
    不向装配层抛异常 —— 装配层拿到什么就返回什么。
    """
    from src.api.auth_routes import AuthHandlers

    h = AuthHandlers(session_factory, mode="real")
    status, payload = h.dispatch_unauthenticated(
        "POST", "/api/auth/login", {},
        b'{"username":"a","password":"b","user_id":"U-SYN-T1"}')
    assert status == 400
    assert payload["fail_code"] == FailCode.FAIL_SCHEMA.value
    assert payload["detail"]["leaked_identity_fields"] == ["user_id"]


def test_extra_login_rejects_extra_fields(session_factory):
    """登录体只接受 username/password 白名单。"""
    from src.api.auth_routes import AuthHandlers

    h = AuthHandlers(session_factory, mode="real")
    status, payload = h.dispatch_unauthenticated(
        "POST", "/api/auth/login", {},
        b'{"username":"a","password":"b","remember_me":true}')
    assert status == 400
    assert payload["fail_code"] == FailCode.FAIL_SCHEMA.value
    assert payload["detail"]["unexpected_fields"] == ["remember_me"]


def test_extra_demo_mode_refuses_password_login(session_factory):
    """demo 模式下 login 明确拒绝（不出现两套并行身份源）。"""
    from src.api.auth_routes import DEMO_LOGIN_REFUSED, AuthHandlers

    h = AuthHandlers(session_factory, mode="demo")
    status, payload = h.dispatch_unauthenticated(
        "POST", "/api/auth/login", {},
        b'{"username":"teacher1","password":"whatever-123"}')
    assert status == 400
    assert payload["fail_code"] == FailCode.FAIL_SCHEMA.value
    assert payload["message"] == DEMO_LOGIN_REFUSED


def test_extra_login_failure_is_401_not_403(session_factory):
    """认证失败必须是 **401**（凭据无效），不是 403（已登录但无权）。

    403 的语义是"你已登录但权限不足"。登录失败时用户根本没有身份，
    用 403 会让前端在密码错时提示"权限不足"，是误导性文案。
    FailCode 不变（仍复用冻结的 FAIL_AUTHZ），只有 HTTP 状态码更准确。
    """
    from src.api.auth_routes import AuthHandlers

    make_user(session_factory)
    h = AuthHandlers(session_factory, mode="real")

    status, payload = h.dispatch_unauthenticated(
        "POST", "/api/auth/login", {},
        b'{"username":"teacher1","password":"definitely-wrong"}')
    assert status == 401
    assert payload["fail_code"] == FailCode.FAIL_AUTHZ.value
    assert payload["message"] == "invalid username or password"

    # 不存在的用户同样是 401，且响应完全一致
    status2, payload2 = h.dispatch_unauthenticated(
        "POST", "/api/auth/login", {},
        b'{"username":"ghost","password":"definitely-wrong"}')
    assert status2 == 401
    assert (payload2["fail_code"], payload2["message"]) == (
        payload["fail_code"], payload["message"])


def test_extra_logout_works_before_identity_and_is_idempotent(session_factory):
    """logout 必须在身份解析**之前**处理，否则幂等语义不成立。

    场景：第一次 logout 已撤销会话 -> 第二次请求的 token 无效 ->
    若 logout 走"需要身份"的路径，第二次会在 resolve() 处被拦掉，永远到不了
    handler。正确语义是：让已失效的 token 再失效一次，结果仍是失效，所以 200。
    """
    from src.api.auth_routes import AuthHandlers

    make_user(session_factory)
    service = AuthService(session_factory, ttl_seconds=3600)
    login = service.login("teacher1", PASSWORD, now=NOW)
    h = AuthHandlers(session_factory, mode="real")

    headers = {"X-Session-Token": login.token}
    s1, p1 = h.dispatch_unauthenticated(
        "POST", "/api/auth/logout", {}, b"{}", headers=headers)
    assert s1 == 200 and p1["ok"] is True
    assert service.validate(login.token, now=NOW) is None, "会话必须真的被撤销"

    # 第二次：token 已失效，仍然是 200（幂等）
    s2, p2 = h.dispatch_unauthenticated(
        "POST", "/api/auth/logout", {}, b"{}", headers=headers)
    assert s2 == 200 and p2["ok"] is True

    # 完全未知的 token 也是 200，且响应体**不区分**会话是否存在
    # （若区分，就成了会话存在性探针）
    s3, p3 = h.dispatch_unauthenticated(
        "POST", "/api/auth/logout", {}, b"{}",
        headers={"X-Session-Token": "totally-bogus-token"})
    assert s3 == 200
    assert p3 == p2, "logout 响应不得泄露 token 是否有效"

    # 没有 token 也是 200（不泄露任何信息）
    s4, p4 = h.dispatch_unauthenticated("POST", "/api/auth/logout", {}, b"{}", headers={})
    assert s4 == 200
    assert p4 == p2


def test_extra_login_response_has_no_password_hash(session_factory):
    """登录响应绝不含 password_hash。"""
    from src.api.auth_routes import AuthHandlers

    make_user(session_factory)
    h = AuthHandlers(session_factory, mode="real")
    status, payload = h.dispatch_unauthenticated(
        "POST", "/api/auth/login", {},
        ('{"username":"teacher1","password":"%s"}' % PASSWORD).encode("utf-8"))

    assert status == 200
    assert payload["ok"] is True
    assert payload["header"] == "X-Session-Token"
    assert payload["token"]
    blob = repr(payload)
    assert "password_hash" not in blob
    assert "$argon2" not in blob and "$scrypt" not in blob
    assert PASSWORD not in blob
    # 身份视图含脱敏 hash
    assert payload["identity"]["user_hash"]
    # V2-D04 契约更正（Lead 裁定）：**登录响应**可以包含 user_id / username。
    #
    # 原断言  assert "user_id" not in payload["identity"]  反映的是早期设计：
    # 所有身份视图统一只给 user_hash。但那是错的边界划分 —— 脱敏的目的是
    # "不要把别人 的学号暴露给我"，而登录响应的接收者就是本人
    # （他刚输入了自己的用户名密码）。此时藏起 user_id/username 没有安全收益，
    # 却导致前端无法显示"你好，teacher_a"、也无法刷新后恢复界面。
    #
    # 独立安全审查（Agent C）的 E2E 断言 user.user_id == "U-TEACH-A" 拿到 None，
    # 暴露的正是这个真实可用性缺陷。
    #
    # 其它接口（/api/auth/me、看板、核验）仍然只给 user_hash —— 那才是
    # "我可能在看不属于我的数据"的场景。见 test_extra_me_view_is_masked。
    assert payload["identity"]["user_id"] == "U-SYN-T1"
    assert payload["identity"]["username"] == "teacher1"
    # 但**绝不能**出现密码哈希 —— 这是本测试的原意，保持不变
    assert "password_hash" not in repr(payload["identity"])
    # user 与 identity 是同一份数据的两个键（契约 §3.1）
    assert payload["user"] == payload["identity"]


def test_extra_audit_never_stores_plaintext_user_id(service, session_factory):
    make_user(session_factory)
    service.login("teacher1", PASSWORD, now=NOW)
    with session_factory() as s:
        for row in s.execute(select(AuditRecordRow)).scalars().all():
            assert row.actor_hash != "U-SYN-T1"
            assert len(row.actor_hash) == 12


def test_extra_config_gate_prod_plus_demo_raises():
    """生产环境 + demo 必须在**启动期**（解析配置时）失败。"""
    with pytest.raises(AUTH_CONFIG.AuthConfigError):
        AUTH_CONFIG.resolve_auth_mode({"V2_AUTH_MODE": "demo", "V2_ENV": "production"})


def test_extra_config_default_is_real():
    assert AUTH_CONFIG.resolve_auth_mode({}) == AUTH_CONFIG.AUTH_MODE_REAL


def test_extra_config_rejects_unknown_mode():
    with pytest.raises(AUTH_CONFIG.AuthConfigError):
        AUTH_CONFIG.resolve_auth_mode({"V2_AUTH_MODE": "reall"})


def test_extra_scrypt_fallback_roundtrip():
    """零依赖回退：scrypt 哈希可验证、可识别前缀、needs_rehash 会要求升级。"""
    stored = PW._scrypt_hash(PASSWORD)
    assert stored.startswith(PW.SCRYPT_PREFIX)
    assert PW.verify_password(stored, PASSWORD) is True
    assert PW.verify_password(stored, "wrong") is False
    assert PW.verify_password(stored, "") is False
    assert PW.needs_rehash(stored) is True   # argon2 可用时应升级


def test_extra_malformed_hash_fails_closed():
    """畸形哈希一律 False，绝不异常穿透成"通过"。"""
    for bad in ("", None, "not-a-hash", "$argon2id$broken", "$scrypt$ln=x"):
        assert PW.verify_password(bad, PASSWORD) is False


def test_extra_dummy_verify_returns_false():
    """假哈希校验恒 False —— 调用方不得用返回值做判断。"""
    assert PW.verify_dummy_password(PASSWORD) is False


# ---------------------------------------------------------------------------
# 集成：身份 -> 权限的唯一推导点（A 与 B 的接缝）
# ---------------------------------------------------------------------------
def test_integration_role_mismatch_scope_only_from_matching_role(session_factory):
    """错配数据（C1 是 student、C2 是 teacher）-> scope 只含 C2。

    这是 Lead 裁定的 ADR-D04-8 的机械证明：
    授权作用域只由 rbac.resolve_class_scope() 按 role 推导，
    而 AuthService._class_scope() 仅供展示、不区分 role。
    """
    from src.auth.rbac import build_trusted_context, resolve_class_scope

    # 同一个用户：在 C1 是学生、在 C2 是教师（数据错配）
    with session_factory() as s:
        s.add_all([
            EnrollmentRow(user_id="U-SYN-DUAL", class_id="C1-SYN",
                          role="student", tenant_id=SYN_TENANT),
            EnrollmentRow(user_id="U-SYN-DUAL", class_id="C2-SYN",
                          role="teacher", tenant_id=SYN_TENANT),
        ])
        s.commit()

    make_user(session_factory, user_id="U-SYN-DUAL", username="dual_user",
              role="teacher")

    with session_factory() as s:
        user = s.execute(select(UserRow).where(
            UserRow.username == "dual_user")).scalars().one()

        # 授权作用域：只认 role='teacher' 的 C2
        scope = resolve_class_scope(s, user)
        assert scope == ["C2-SYN"], "teacher 的授权作用域只能来自 role='teacher' 的行"
        assert "C1-SYN" not in scope

        ctx = build_trusted_context(s, user, "TRC-TEST", "REQ-TEST")
        assert list(ctx.class_scope_ids) == ["C2-SYN"]
        assert ctx.is_teacher() is True

    # 对照：AuthService 的展示用 scope 不区分 role，会包含两个班。
    # 这**不是**授权依据，只用于 Principal 展示/日志。
    service = AuthService(session_factory, ttl_seconds=3600,
                          max_failed_attempts=5, lock_window_seconds=300)
    login = service.login("dual_user", PASSWORD, now=NOW)
    principal = service.validate(login.token, now=NOW)
    assert set(principal.class_scope_ids) == {"C1-SYN", "C2-SYN"}, (
        "Principal.class_scope_ids 是展示视图（不分 role）；授权请用 rbac")


def test_integration_student_role_mismatch_mirror(session_factory):
    """镜像用例：C1 是 teacher、C2 是 student 的学生账号 -> scope 只含 C2。"""
    from src.auth.rbac import build_trusted_context

    with session_factory() as s:
        s.add_all([
            EnrollmentRow(user_id="U-SYN-MIX", class_id="C1-SYN",
                          role="teacher", tenant_id=SYN_TENANT),
            EnrollmentRow(user_id="U-SYN-MIX", class_id="C2-SYN",
                          role="student", tenant_id=SYN_TENANT),
        ])
        s.commit()
    make_user(session_factory, user_id="U-SYN-MIX", username="mix_user", role="student")

    with session_factory() as s:
        user = s.execute(select(UserRow).where(UserRow.username == "mix_user")).scalars().one()
        ctx = build_trusted_context(s, user, "TRC-T2", "REQ-T2")
        assert list(ctx.class_scope_ids) == ["C2-SYN"]
        assert ctx.is_teacher() is False


# ---------------------------------------------------------------------------
# NOT PERFORMED（诚实标记，不伪造证据）
# ---------------------------------------------------------------------------
@pytest.mark.skip(reason="NOT PERFORMED: no real PostgreSQL DSN in this environment; "
                         "auth tables were only exercised on SQLite :memory:")
def test_not_performed_postgresql_auth_tables():
    pass


@pytest.mark.skip(reason="NOT PERFORMED: browser Cookie/CSRF flow is deliberately not "
                         "implemented (X-Session-Token only); no browser E2E here")
def test_not_performed_cookie_csrf_flow():
    pass
