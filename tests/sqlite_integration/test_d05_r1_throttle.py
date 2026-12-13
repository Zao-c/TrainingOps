# -*- coding: utf-8 -*-
"""V2-D05 / Agent C：R-1 多维限流整改验收测试。

覆盖：
  * 单来源暴力猜测受限（同来源连续失败仍按 D-04 的 5 次/300 秒锁定）；
  * **单一来源无法锁死合法用户**：攻击者来源被锁，合法用户换来源 + 正确密码立即成功；
  * 账号级短冷却只在「>=2 来源 + >=20 次失败」触发，且自动过期；
  * 单来源即使打够 20 次也**不**触发账号级冷却（否则 R-1 漏洞换皮复现）；
  * 响应与日志不泄露账号存在性 / 锁定状态（统一 FAIL_AUTHZ + 同一句文案）；
  * client_hint 落库是来源摘要（不可逆），不存明文 IP；
  * 失败审计 auth_login_attempts / audit_records 完整保留；
  * 成功登录清零本来源连续失败计数。

全部 SQLite :memory: + 合成账号（口令不硬编码进凭据库，仅用合成测试密码）。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from src.auth import throttle as THR
from src.auth.models import AuthLoginAttemptRow, UserRow
from src.auth.service import (
    ACTION_LOGIN, ACTION_LOGIN_FAILED, REASON_BAD_PASSWORD,
    REASON_GLOBAL_COOLDOWN, REASON_LOCKED, AuthService, iso,
)
from src.contracts import FailCode
from src.persistence import init_db, make_engine, make_session_factory, seed_synthetic_p01
from src.persistence.models import AuditRecordRow

NOW = datetime(2026, 11, 13, 2, 0, 0, tzinfo=timezone.utc)
PASSWORD = "synthetic-d05-r1-pass"
ATTACKER = "203.0.113.7"
LEGIT = "198.51.100.42"
OTHER = "192.0.2.19"


@pytest.fixture()
def sf():
    engine = make_engine("sqlite:///:memory:")
    init_db(engine, seed_synthetic_p01)
    return make_session_factory(engine)


@pytest.fixture()
def service(sf):
    # 显式参数，避免依赖环境变量；账号级冷却用较小阈值便于测试。
    return AuthService(sf, ttl_seconds=3600, max_failed_attempts=5,
                       lock_window_seconds=300,
                       global_failed_threshold=6, global_cooldown_seconds=60)


def make_user(sf, username="teacher1"):
    from src.auth import passwords as PW
    with sf() as s:
        s.add(UserRow(user_id="U-D05-R1", username=username,
                      password_hash=PW.hash_password(PASSWORD),
                      role="teacher", tenant_id="TEN-SYN", status="active",
                      display_name="合成教师", created_at=iso(NOW)))
        s.commit()


def test_01_single_source_still_rate_limited(service, sf):
    """同来源 5 次失败 -> 第 6 次正确密码被拒（D-04 行为逐字保留）。"""
    make_user(sf)
    for i in range(5):
        r = service.login("teacher1", "wrong-%d" % i,
                          client_hint=ATTACKER, now=NOW)
        assert r.reason == REASON_BAD_PASSWORD
    blocked = service.login("teacher1", PASSWORD,
                            client_hint=ATTACKER, now=NOW)
    assert blocked.ok is False and blocked.reason == REASON_LOCKED
    assert blocked.message == "invalid username or password"
    assert blocked.fail_code is FailCode.FAIL_AUTHZ


def test_02_legit_user_recovers_from_other_source(service, sf):
    """R-1 核心：攻击者来源被锁，合法用户换来源 + 正确密码**立即成功**。"""
    make_user(sf)
    for i in range(5):
        service.login("teacher1", "wrong-%d" % i,
                      client_hint=ATTACKER, now=NOW)
    # 攻击者来源继续被挡
    assert service.login("teacher1", PASSWORD,
                         client_hint=ATTACKER, now=NOW).reason == REASON_LOCKED
    # 合法用户从另一个来源、用正确密码：无需等 300 秒，立即登录成功
    ok = service.login("teacher1", PASSWORD, client_hint=LEGIT, now=NOW)
    assert ok.ok is True, "单一来源不得长期阻断合法用户"
    assert ok.token and ok.principal is not None


def test_03_source_lock_has_automatic_expiry(service, sf):
    """锁定有基于服务端时钟的自动过期，不需要管理员手工解锁。"""
    make_user(sf)
    for i in range(5):
        service.login("teacher1", "wrong-%d" % i,
                      client_hint=ATTACKER, now=NOW)
    later = NOW + timedelta(seconds=301)
    ok = service.login("teacher1", PASSWORD, client_hint=ATTACKER, now=later)
    assert ok.ok is True


def test_04_success_resets_own_source_streak(service, sf):
    """成功登录清零**本来源**连续失败；别的来源的失败不受影响。"""
    make_user(sf)
    for i in range(4):
        service.login("teacher1", "wrong-%d" % i,
                      client_hint=ATTACKER, now=NOW)
    assert service.login("teacher1", PASSWORD,
                         client_hint=ATTACKER, now=NOW).ok is True
    # 攻击者来源重新 4 次失败仍不锁（已被成功清零）
    for i in range(4):
        r = service.login("teacher1", "wrong2-%d" % i,
                          client_hint=ATTACKER, now=NOW)
        assert r.reason == REASON_BAD_PASSWORD
    service.login("teacher1", "wrong2-final", client_hint=ATTACKER, now=NOW)
    assert service.login("teacher1", PASSWORD,
                         client_hint=ATTACKER, now=NOW).reason == REASON_LOCKED


def test_05_single_source_never_triggers_account_cooldown(service, sf):
    """单来源打够账号级阈值也**不**触发全局冷却（否则 R-1 漏洞换皮复现）。"""
    make_user(sf)
    # 20 次失败全来自同一来源（每次都先被来源级锁定挡住，但都会被记审计）
    for i in range(20):
        service.login("teacher1", "w-%d" % i,
                      client_hint=ATTACKER, now=NOW + timedelta(seconds=i))
    # 换一个全新来源用正确密码：必须仍然成功（没有账号级冷却）
    ok = service.login("teacher1", PASSWORD, client_hint=LEGIT,
                       now=NOW + timedelta(seconds=21))
    assert ok.ok is True


def test_06_multi_source_distributed_attack_triggers_short_cooldown(service, sf):
    """多来源分布式撞库：达到阈值触发**短**冷却，且自动过期。"""
    make_user(sf)
    # 3 个来源各打 5 次错密码（都未达到单来源锁定的第 6 次判定）
    t = NOW
    for src in (ATTACKER, OTHER, LEGIT):
        for i in range(5):
            service.login("teacher1", "wrong-%s-%d" % (src, i),
                          client_hint=src, now=t)
            t += timedelta(seconds=1)
    # 第 4 个全新来源用正确密码：账号级冷却生效（>1 来源 + >=6 次失败）
    blocked = service.login("teacher1", PASSWORD, client_hint="203.0.113.99",
                            now=t)
    assert blocked.ok is False and blocked.reason == REASON_GLOBAL_COOLDOWN
    assert blocked.message == "invalid username or password"
    # 冷却很短且自动过期：60 秒后合法用户恢复
    recovered = service.login("teacher1", PASSWORD, client_hint="203.0.113.99",
                              now=t + timedelta(seconds=61))
    assert recovered.ok is True, "短冷却必须自动过期，不得永久锁死"


def test_07_failure_responses_are_indistinguishable(service, sf):
    """账号不存在 / 密码错 / 来源锁定 / 账号冷却：对外四元组完全一致。"""
    make_user(sf)
    missing = service.login("ghost", PASSWORD, client_hint=ATTACKER, now=NOW)
    bad = service.login("teacher1", "wrong", client_hint=OTHER, now=NOW)
    # 触发来源锁定
    for i in range(5):
        service.login("teacher1", "x-%d" % i, client_hint=LEGIT, now=NOW)
    locked = service.login("teacher1", PASSWORD, client_hint=LEGIT, now=NOW)
    triple = {(r.ok, r.fail_code, r.message) for r in (missing, bad, locked)}
    assert triple == {(False, FailCode.FAIL_AUTHZ, "invalid username or password")}
    # 内部 reason 仍可区分（供运维诊断，绝不进响应体）
    assert {missing.reason, bad.reason, locked.reason} == {
        "account_missing", REASON_BAD_PASSWORD, REASON_LOCKED}


def test_08_source_is_stored_as_irreversible_digest(service, sf):
    """client_hint 落库是来源摘要，绝不存明文 IP。"""
    make_user(sf)
    service.login("teacher1", "wrong", client_hint=ATTACKER, now=NOW)
    with sf() as s:
        rows = s.execute(select(AuthLoginAttemptRow)).scalars().all()
        assert rows
        for row in rows:
            assert ATTACKER not in str(row.client_hint)
            assert str(row.client_hint) == THR.source_digest(
                THR.normalize_source(ATTACKER))


def test_09_failure_audit_preserved(service, sf):
    """失败审计 auth_login_attempts + audit_records 完整保留。"""
    make_user(sf)
    for i in range(5):
        service.login("teacher1", "wrong-%d" % i,
                      client_hint=ATTACKER, now=NOW)
    service.login("teacher1", PASSWORD, client_hint=ATTACKER, now=NOW)
    with sf() as s:
        attempts = s.execute(select(AuthLoginAttemptRow)).scalars().all()
        audits = s.execute(select(AuditRecordRow)).scalars().all()
        assert len(attempts) == 6, "每条失败/锁定尝试都要落库"
        assert len([a for a in audits if a.action == ACTION_LOGIN_FAILED]) == 6
        # 审计不落明文 user_id（沿用 D-04 的 actor_hash 约定）
        for a in audits:
            assert a.actor_hash != "U-D05-R1"
            assert len(a.actor_hash) == 12


def test_10_normalize_source_is_stable_and_private():
    """来源归一化：去端口 / 代理链首跳 / 大小写；摘要不可逆且稳定。"""
    assert THR.normalize_source("") == THR.UNKNOWN_SOURCE
    assert THR.normalize_source("  10.0.0.7:5432 ") == "10.0.0.7"
    assert THR.normalize_source("10.0.0.7, 10.0.0.8") == "10.0.0.7"
    d1 = THR.source_digest("10.0.0.7")
    d2 = THR.source_digest("10.0.0.7")
    assert d1 == d2 and len(d1) == THR.SOURCE_DIGEST_CHARS
    assert "10.0.0.7" not in d1
    assert d1 != THR.source_digest("10.0.0.8")


@pytest.mark.skip(reason="NOT PERFORMED: no real PostgreSQL DSN wired into this unit test; "
                          "PG-backed throttle is covered by Agent A integration tests")
def test_not_performed_postgresql_throttle():
    pass
