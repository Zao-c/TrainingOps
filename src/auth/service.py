# -*- coding: utf-8 -*-
"""V2-D04-A：AuthService —— 登录 / 登出 / 校验 / 撤销的唯一写入口。

唯一入口的意义
--------------
身份只能从这里产生。handler、CLI、E2E 脚本都必须调用它，不允许自己
读 users 表拼一个身份出来，否则"禁用立即生效""会话可撤销"这些不变量
会立刻被绕开。

对外接口
--------
    AuthService(session_factory, *, ttl_seconds=None, max_failed_attempts=None,
                lock_window_seconds=None)
    .login(username, password, *, client_hint="", now=None) -> LoginResult
    .logout(token, *, now=None) -> bool
    .validate(token, *, now=None) -> Optional[Principal]
    .revoke_all_for_user(user_id, *, now=None) -> int      # B 的禁用流程要用
    .issue_session(user, *, now=None) -> LoginResult        # CLI/seed 直接发会话

设计裁决（都写在代码旁的理由注释里）
====================================
1. 失败统一 FAIL_AUTHZ，不泄露账号是否存在
   账号不存在 / 密码错 / 账号禁用 / 已锁定 -> 对外都是同一个 FAIL_AUTHZ。
   内部 reason 只写进 auth_login_attempts 供运维诊断，**绝不**回给客户端。

2. 限流用独立表 auth_login_attempts（论证见 models.py docstring）
   关键点：不存在的用户名也要计数，否则换个用户名就绕过。
   锁定回哪一个 FailCode：**FAIL_AUTHZ**（不是 FAIL_PERMISSION_EXPIRED）。
   V2-D05 / R-1：连续失败按 **(username, 来源)** 分桶，单来源无法锁死他人账号；
   账号级只保留一个很短的、自动过期的全局冷却，详见 throttle.py。
   理由：FAIL_PERMISSION_EXPIRED 的语义是"授权已过期"，用来描述"密码错了
   太多次"会让调用方误判成"重新登录一下就好"；而且它和 FAIL_AUTHZ 都是
   403，对外不可区分，选语义更准确的那个。锁定详情写进审计，不回客户端。

3. 时序攻击：用户不存在时也跑一次真实哈希
   passwords.verify_dummy_password() 让两条路径耗时同阶。
   注意比"耗时相同"更严格的一点：锁定时也照样跑一次哈希，避免"被锁定"
   比"密码错"返回更快而泄露账号存在性。

4. 会话轮换（防会话固定）
   登录成功永远 INSERT 新会话行，绝不复用/改写旧的 token。
   同时把该用户**当前仍在活动**的旧会话选择性地保留（多端并发是有意支持的），
   因此"轮换"指"每次登录都是全新 token + 全新行"，而不是"杀掉旧的"。

5. 禁用立即生效
   validate() **每次**都 join users 查 status，不缓存、不信会话里的角色快照。
   会话行里的 role 只作审计对照，不是鉴权依据。

6. 服务端判定过期，绝不信任客户端
   now 参数仅为**测试注入**存在；生产代码路径永远传 None -> 用服务端时钟。
   expires_at 是绝对时刻字符串（ISO-8601 UTC），字典序即时间序。

7. 审计
   成功登录写 AUTH_LOGIN，登出写 AUTH_LOGOUT，失败写 AUTH_LOGIN_FAILED，
   轮换/撤销写 AUTH_SESSION_REVOKED。写进既有 audit_records 表（同事务）。
   actor_hash 用 sha256(user_id)[:12]，与 TrustedContext.user_hash() 同算法，
   因此可以跨表关联而**不落明文 user_id**。
"""
from __future__ import annotations
from src.shared.ids import new_business_id

import hashlib
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import and_, select

from ..contracts.enums import FailCode, Role
from ..persistence.models import AuditRecordRow, EnrollmentRow
from . import config as AUTH_CONFIG
from . import passwords as PW
from . import tokens as TOK
from . import throttle as THR
from .models import (
    USER_STATUS_ACTIVE,
    AuthLoginAttemptRow,
    AuthSessionRow,
    UserRow,
)

#: 审计动作名（冻结；报告与测试引用）。
ACTION_LOGIN = "AUTH_LOGIN"
ACTION_LOGIN_FAILED = "AUTH_LOGIN_FAILED"
#: 用户主动登出（自助动作）。
ACTION_LOGOUT = "AUTH_LOGOUT"
#: 批量撤销动作的**稳定前缀**。真实落库值是 "AUTH_SESSION_REVOKED:<reason>"。
#: S19 审计对账请用前缀匹配（action LIKE 'AUTH_SESSION_REVOKED%'）统计总数，
#: 用后缀区分原因；不要用精确等值匹配总数。
ACTION_SESSION_REVOKED = "AUTH_SESSION_REVOKED"

#: 批量撤销的原因（写入 action 后缀，供审计对账区分"谁因为什么被踢下线"）。
REVOKE_ADMIN_DISABLE = "admin_disable"
REVOKE_PASSWORD_CHANGE = "password_change"
REVOKE_SECURITY = "security"
REVOKE_UNSPECIFIED = "unspecified"
REVOKE_REASONS = (REVOKE_ADMIN_DISABLE, REVOKE_PASSWORD_CHANGE,
                  REVOKE_SECURITY, REVOKE_UNSPECIFIED)

#: 内部失败原因（**只落库**，绝不回客户端）。
REASON_OK = "ok"
REASON_ACCOUNT_MISSING = "account_missing"
REASON_BAD_PASSWORD = "bad_password"
REASON_DISABLED = "disabled"
REASON_LOCKED = "locked"
#: 账号级全局冷却（多来源分布式撞库）触发的失败原因（仅内部诊断）。
REASON_GLOBAL_COOLDOWN = "global_cooldown"


def utc_now() -> datetime:
    """服务端时钟（UTC，秒精度）。生产路径唯一的时间来源。"""
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso(dt: datetime) -> str:
    """datetime -> ISO-8601 UTC 字符串（字典序 == 时间序）。"""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def actor_hash(user_id: str) -> str:
    """与 TrustedContext.user_hash() 同算法：跨表可关联但不落明文 user_id。"""
    return hashlib.sha256(str(user_id).encode("utf-8")).hexdigest()[:12]


def normalize_username(username: Any) -> str:
    """登录名规范化：去首尾空白 + 小写。落库前必须调用。"""
    return str(username or "").strip().lower()


@dataclass(frozen=True)
class Principal:
    """validate() 的产出：构造 TrustedContext 所需的全部事实。

    刻意**不**叫 TrustedContext：契约层归契约层，这里只是"已认证的事实"，
    由装配层（app.resolve）翻译成 TrustedContext。这样 auth 包不依赖 api 层。
    """

    user_id: str
    username: str
    role: Role
    tenant_id: str
    class_scope_ids: Tuple[str, ...]
    session_id: str
    display_name: str = ""
    expires_at: str = ""

    def masked(self) -> Dict[str, Any]:
        """非敏感视图（不含 username 之外的凭据；不含 token/哈希）。"""
        return {
            "user_hash": actor_hash(self.user_id),
            "role": self.role.value,
            "tenant_id": self.tenant_id,
            "class_scope_ids": list(self.class_scope_ids),
            "session_id": self.session_id,
            "display_name": self.display_name or "",
            "expires_at": self.expires_at,
        }


@dataclass
class LoginResult:
    """login() 的返回值。

    失败时 result.ok=False 且 fail_code 统一是 FAIL_AUTHZ；
    reason 是**内部**诊断值，handler 必须**不要**把它放进响应体。
    """

    ok: bool
    token: str = ""
    principal: Optional[Principal] = None
    fail_code: Optional[FailCode] = None
    message: str = ""
    reason: str = ""
    session_id: str = ""
    expires_at: str = ""
    locked_until: str = ""
    extra: Dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "fail_code": self.fail_code.value if self.fail_code else None,
            "message": self.message,
            "reason": self.reason,
            "session_id": self.session_id,
            "expires_at": self.expires_at,
            "locked_until": self.locked_until,
            "extra": dict(self.extra),
        }


class AuthService:
    """一个实例 = 一个 sessionmaker。无内部可变状态，可跨线程复用。"""

    def __init__(self, session_factory, *, ttl_seconds: Optional[int] = None,
                 max_failed_attempts: Optional[int] = None,
                 lock_window_seconds: Optional[int] = None,
                 global_failed_threshold: Optional[int] = None,
                 global_cooldown_seconds: Optional[int] = None):
        self.Session = session_factory
        # 参数：显式 > 环境变量 > 默认值。环境非法时 config 抛 AuthConfigError
        # （进程级错误），这是刻意的：配置错了要在启动时炸，而不是运行时漂移。
        self.ttl_seconds = (int(ttl_seconds) if ttl_seconds is not None
                            else AUTH_CONFIG.session_ttl_seconds())
        self.max_failed_attempts = (int(max_failed_attempts)
                                    if max_failed_attempts is not None
                                    else AUTH_CONFIG.max_failed_attempts())
        self.lock_window_seconds = (int(lock_window_seconds)
                                    if lock_window_seconds is not None
                                    else AUTH_CONFIG.lock_window_seconds())
        # V2-D05 / R-1：账号级全局冷却参数（显式 > 环境变量 > 默认值）。
        self.global_failed_threshold = (int(global_failed_threshold)
                                        if global_failed_threshold is not None
                                        else THR.global_failed_threshold())
        self.global_cooldown_seconds = (int(global_cooldown_seconds)
                                        if global_cooldown_seconds is not None
                                        else THR.global_cooldown_seconds())

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------
    @staticmethod
    def _session_id() -> str:
        return "SES-" + uuid.uuid4().hex[:16]

    @staticmethod
    def _attempt_id() -> str:
        return "ATT-" + uuid.uuid4().hex[:16]

    def _audit(self, session, *, user_id: str, action: str,
               operation_id: str, now: datetime) -> None:
        """写一条审计（与业务行同事务，由调用方 commit）。

        动作名约定：
          * 自助登出         -> "AUTH_LOGOUT"
          * 批量撤销（他人） -> "AUTH_SESSION_REVOKED:<reason>"
        两者因此在对账时可以清晰分开：前者是用户自己点的"退出"，
        后者是管理员禁用/改密等**外力**动作。audit_records 没有 detail 列，
        所以原因直接编码进 action 后缀，避免再开一张表的成本。
        """
        session.add(AuditRecordRow(
            record_id="AUD-" + uuid.uuid4().hex[:16],
            operation_id=operation_id,
            actor_hash=actor_hash(user_id),
            action=action,
            trace_id=new_business_id("TRC-"),
            created_at=iso(now),
        ))

    def _record_attempt(self, session, *, username: str, succeeded: bool,
                        reason: str, client_hint: str, now: datetime) -> None:
        """写一条登录尝试。

        V2-D05 / R-1：client_hint 列存的是**来源摘要**而不是明文 IP/标签，
        避免把 PII 落库；来源分桶的判定由 _attempt_source() 统一做。
        """
        session.add(AuthLoginAttemptRow(
            attempt_id=self._attempt_id(),
            username=normalize_username(username),
            succeeded=1 if succeeded else 0,
            reason=reason,
            client_hint=THR.source_digest(THR.normalize_source(client_hint)),
            created_at=iso(now),
        ))

    @staticmethod
    def _attempt_source(client_hint: str) -> str:
        """归一化来源桶（空 -> unknown）。"""
        return THR.normalize_source(client_hint)

    @staticmethod
    def _attempt_matches_source(row: AuthLoginAttemptRow, source: str) -> bool:
        """历史行（D-04 存原始 hint）与本行来源是否同一桶。

        兼容：旧数据/直接构造的行里 client_hint 可能是明文或空串，
        统一按「能否解释为同一个桶」判定，避免升级后出现绕过。
        """
        raw = str(row.client_hint or "")
        want = THR.source_digest(source)
        if raw == want:
            return True
        return THR.normalize_source(raw) == source

    def _failure_streak(self, session, username: str,
                        now: datetime, source: str = THR.UNKNOWN_SOURCE) -> List[AuthLoginAttemptRow]:
        """窗口内**连续**失败记录（按时间升序）；成功一次即清零。

        为什么不能"只数最近 N 条失败"
        -----------------------------
        那样会让成功登录完全无法重置计数：用户改对密码登录成功后，
        历史失败仍然在表里，紧接着的 4 次误输就会把他锁在门外。
        这既是可用性缺陷，也让"连续失败"这个词名不副实。

        规则：取窗口内**最近一次成功**之后的失败；窗口内没有成功记录时，
        取窗口内全部失败。锁定与计数共用这一个判定，避免两处逻辑分叉。

        V2-D05 / R-1：只统计**同一来源桶**的失败。D-04 单测不传
        client_hint，全部落在 unknown 桶，因此既有断言逐字保持成立。
        """
        window_start = iso(now - timedelta(seconds=self.lock_window_seconds))
        rows = session.execute(
            select(AuthLoginAttemptRow)
            .where(and_(AuthLoginAttemptRow.username == normalize_username(username),
                        AuthLoginAttemptRow.created_at >= window_start))
            .order_by(AuthLoginAttemptRow.created_at.asc())
        ).scalars().all()
        # 只保留同一来源桶的行（成功行也按来源过滤，防止别的来源的
        # 成功把本来源的连续失败清零 —— 那会形成一个免费绕过）。
        rows = [r for r in rows if self._attempt_matches_source(r, source)]
        last_success_idx = -1
        for idx, row in enumerate(rows):
            if row.succeeded:
                last_success_idx = idx
        return [r for r in rows[last_success_idx + 1:] if not r.succeeded]

    def _recent_failures(self, session, username: str, now: datetime,
                         source: str = THR.UNKNOWN_SOURCE) -> int:
        """窗口内连续失败次数（成功一次即清零）。"""
        return len(self._failure_streak(session, username, now, source))

    def _locked_until(self, session, username: str, now: datetime,
                      source: str = THR.UNKNOWN_SOURCE) -> Optional[datetime]:
        """若当前处于锁定窗口内，返回解锁时刻；否则 None。

        锁定时刻 = 「达到阈值的那次失败」+ 窗口长度。取第 N 次失败
        （而非最新一次）是为了不让攻击者的后续请求无限顺延锁定，
        也让"窗口过去即可重试"这个语义可预测。
        """
        streak = self._failure_streak(session, username, now, source)
        if len(streak) < self.max_failed_attempts:
            return None
        nth = streak[self.max_failed_attempts - 1]
        unlock = _parse_iso(nth.created_at) + timedelta(seconds=self.lock_window_seconds)
        return unlock if unlock > now else None

    def _global_cooldown_until(self, session, username: str,
                               now: datetime) -> Optional[datetime]:
        """V2-D05 / R-1：账号级**短**冷却（压制分布式撞库）。

        触发条件（两个都要满足，缺一不触发）：
          1. 窗口内该账号的失败次数 >= global_failed_threshold；
          2. 这些失败来自 **>= 2 个不同来源桶**。

        为什么必须有"多来源"这一条
        --------------------------
        单一来源的暴力猜测已经由 _locked_until() 处理（5 次/300 秒，只锁该来源）。
        若这里不要求多来源，一个来源打够阈值就会把**整个账号**冷却，
        等于把 R-1 的锁死漏洞从"按 username"改成"按 username+阈值"重新引入。

        触发后冷却很短（默认 60 秒，上限 600 秒）且**基于服务端时钟自动过期**，
        没有管理员手工解锁、没有永久状态。合法用户最坏等一个冷却窗口即可恢复；
        而单来源攻击者永远无法触发它。

        与 _failure_streak 同口径：窗口内最近一次**成功**之后的失败才计入，
        成功登录会清零账号级计数，历史攻击不会拖累之后的正常登录。
        """
        window_start = iso(now - timedelta(seconds=self.lock_window_seconds))
        rows = session.execute(
            select(AuthLoginAttemptRow)
            .where(and_(AuthLoginAttemptRow.username == normalize_username(username),
                        AuthLoginAttemptRow.created_at >= window_start))
            .order_by(AuthLoginAttemptRow.created_at.asc())
        ).scalars().all()
        last_success_idx = -1
        for idx, row in enumerate(rows):
            if row.succeeded:
                last_success_idx = idx
        failures = [r for r in rows[last_success_idx + 1:] if not r.succeeded]
        if len(failures) < self.global_failed_threshold:
            return None
        # 来源桶 = client_hint 列里已存的不可逆摘要（历史明文行按其原值）。
        sources = {str(r.client_hint or "") for r in failures}
        if len(sources) < 2:
            return None
        nth = failures[self.global_failed_threshold - 1]
        until = _parse_iso(nth.created_at) + timedelta(
            seconds=self.global_cooldown_seconds)
        return until if until > now else None

    def _class_scope(self, session, user_id: str) -> Tuple[str, ...]:
        """该用户在 enrollments 里的全部授班（**不区分 role**）。

        ⚠️ 授权边界声明（ADR-D04-8，Lead 裁定）
        ------------------------------------
        **本方法仅供 Principal 展示与日志用途，不是授权依据。**
        它故意不区分 role（把该用户在 enrollments 里的所有行都取出来），
        因此可能出现「在 C1 是学生、在 C2 是教师」的账号同时看到两个班。

        授权作用域的唯一推导点是 `src/auth/rbac.py:resolve_class_scope()`
        （Agent B 维护，按 role 分别读 role='teacher' / role='student'），
        由 `build_trusted_context()` 产出最终的 TrustedContext.class_scope_ids。

        为什么身份->权限只能有一份实现：两份实现哪怕今天结果相同，
        也会在将来某次改动时分叉，而分叉时两边都不会报错——那是最难查的一类越权。
        顺序稳定（按 class_id 升序），保证同一身份两次调用得到完全相同的元组。
        """
        rows = session.execute(
            select(EnrollmentRow.class_id)
            .where(EnrollmentRow.user_id == user_id)
            .order_by(EnrollmentRow.class_id.asc())
        ).scalars().all()
        seen: List[str] = []
        for cid in rows:
            c = str(cid or "")
            if c and c not in seen:
                seen.append(c)
        return tuple(seen)

    def _principal(self, session, user: UserRow, sess: AuthSessionRow) -> Principal:
        return Principal(
            user_id=str(user.user_id),
            username=str(user.username),
            role=_coerce_role(user.role),
            tenant_id=str(user.tenant_id),
            class_scope_ids=self._class_scope(session, str(user.user_id)),
            session_id=str(sess.session_id),
            display_name=str(user.display_name or ""),
            expires_at=str(sess.expires_at),
        )

    # ------------------------------------------------------------------
    # login
    # ------------------------------------------------------------------
    def login(self, username: str, password: str, *, client_hint: str = "",
              now: Optional[datetime] = None) -> LoginResult:
        """用户名 + 密码 -> 新会话。失败统一 FAIL_AUTHZ（不泄露账号存在性）。"""
        if now is None:
            now = utc_now()
        name = normalize_username(username)
        # V2-D05 / R-1：来源归一化。空 client_hint（D-04 单测 / CLI）
        # 全部折叠到 unknown 桶，保持既有"同一来源连续失败"语义。
        source = self._attempt_source(client_hint)

        with self.Session() as s:
            # ---- 1. 锁定检查（在验证密码之前，避免被当成"密码错"续命）----
            # 只锁**本来源**：攻击者的来源被挡住，合法用户换来源即可登录。
            locked_until = self._locked_until(s, name, now, source)
            if locked_until is not None:
                # 即便被锁定也跑一次假哈希：让"锁定"与"密码错"耗时同阶。
                PW.verify_dummy_password(password)
                self._record_attempt(s, username=name, succeeded=False,
                                     reason=REASON_LOCKED, client_hint=client_hint,
                                     now=now)
                self._audit(s, user_id="", action=ACTION_LOGIN_FAILED,
                            operation_id=new_business_id("AUTH-LOCKED-"), now=now)
                s.commit()
                return LoginResult(
                    ok=False, fail_code=FailCode.FAIL_AUTHZ,
                    message="invalid username or password",
                    reason=REASON_LOCKED, locked_until=iso(locked_until),
                    extra={"retry_after_seconds": max(
                        0, int((locked_until - now).total_seconds())),
                        "scope": "source"})

            # ---- 1b. 账号级短冷却（V2-D05 / R-1）----
            # 仅在「多来源 + 高失败量」的分布式撞库下触发；单来源攻击者
            # 永远到不了这里。冷却很短且自动过期，响应与上面完全同构，
            # 不泄露"账号正处于冷却"这一事实（对外仍是同一句 + FAIL_AUTHZ）。
            cooldown_until = self._global_cooldown_until(s, name, now)
            if cooldown_until is not None:
                PW.verify_dummy_password(password)
                self._record_attempt(s, username=name, succeeded=False,
                                     reason=REASON_GLOBAL_COOLDOWN,
                                     client_hint=client_hint, now=now)
                self._audit(s, user_id="", action=ACTION_LOGIN_FAILED,
                            operation_id=new_business_id("AUTH-COOLDOWN-"),
                            now=now)
                s.commit()
                return LoginResult(
                    ok=False, fail_code=FailCode.FAIL_AUTHZ,
                    message="invalid username or password",
                    reason=REASON_GLOBAL_COOLDOWN, locked_until=iso(cooldown_until),
                    extra={"retry_after_seconds": max(
                        0, int((cooldown_until - now).total_seconds())),
                        "scope": "account"})

            user = s.execute(
                select(UserRow).where(UserRow.username == name)
            ).scalars().first()

            # ---- 2. 账号不存在：跑假哈希，避免时序枚举 ----
            if user is None:
                PW.verify_dummy_password(password)
                self._record_attempt(s, username=name, succeeded=False,
                                     reason=REASON_ACCOUNT_MISSING,
                                     client_hint=client_hint, now=now)
                self._audit(s, user_id="", action=ACTION_LOGIN_FAILED,
                            operation_id=new_business_id("AUTH-FAIL-"), now=now)
                s.commit()
                return self._fail(REASON_ACCOUNT_MISSING)

            # ---- 3. 账号禁用：仍然跑一次哈希，再统一失败 ----
            if not user.is_active():
                PW.verify_dummy_password(password)
                self._record_attempt(s, username=name, succeeded=False,
                                     reason=REASON_DISABLED,
                                     client_hint=client_hint, now=now)
                self._audit(s, user_id=str(user.user_id),
                            action=ACTION_LOGIN_FAILED,
                            operation_id=new_business_id("AUTH-FAIL-"), now=now)
                s.commit()
                return self._fail(REASON_DISABLED)

            # ---- 4. 验证密码（argon2 内部恒定时间 / scrypt 用 compare_digest）----
            if not PW.verify_password(str(user.password_hash), password):
                self._record_attempt(s, username=name, succeeded=False,
                                     reason=REASON_BAD_PASSWORD,
                                     client_hint=client_hint, now=now)
                self._audit(s, user_id=str(user.user_id),
                            action=ACTION_LOGIN_FAILED,
                            operation_id=new_business_id("AUTH-FAIL-"), now=now)
                s.commit()
                return self._fail(REASON_BAD_PASSWORD)

            # ---- 5. 成功：必要时升级哈希参数（顺手迁移，不打断登录）----
            if PW.needs_rehash(str(user.password_hash)):
                try:
                    user.password_hash = PW.hash_password(password)
                    user.password_changed_at = iso(now)
                except ValueError:
                    pass  # 历史弱密码：升级失败不影响本次登录

            # ---- 6. 轮换：永远 INSERT 新会话（绝不复用旧 token）----
            sess, token = self._new_session_row(user, now=now,
                                                client_hint=client_hint)
            s.add(sess)
            self._record_attempt(s, username=name, succeeded=True, reason=REASON_OK,
                                 client_hint=client_hint, now=now)
            self._audit(s, user_id=str(user.user_id), action=ACTION_LOGIN,
                        operation_id="AUTH-LOGIN-" + str(sess.session_id), now=now)
            s.commit()

            principal = self._principal(s, user, sess)
            return LoginResult(ok=True, token=token, principal=principal,
                               session_id=str(sess.session_id),
                               expires_at=str(sess.expires_at))

    # ------------------------------------------------------------------
    # issue_session（CLI / seed / 测试直接发会话）
    # ------------------------------------------------------------------
    def issue_session(self, user: UserRow, *, now: Optional[datetime] = None,
                      client_hint: str = "") -> LoginResult:
        """给一个已存在的 UserRow 直接签发会话（不校验密码）。

        **只允许**管理侧调用（CLI 建号后自测、seed 生成合成身份、测试）。
        绝不把它接进 HTTP 路由 —— 那会绕过密码验证。
        """
        if now is None:
            now = utc_now()
        with self.Session() as s:
            # 重新取一次，避免调用方持有 detach 的对象。
            row = s.execute(select(UserRow).where(
                UserRow.user_id == user.user_id)).scalars().first()
            if row is None:
                return self._fail(REASON_ACCOUNT_MISSING)
            if not row.is_active():
                return self._fail(REASON_DISABLED)
            sess, token = self._new_session_row(row, now=now,
                                                client_hint=client_hint)
            s.add(sess)
            s.commit()
            principal = self._principal(s, row, sess)
            return LoginResult(ok=True, token=token, principal=principal,
                               session_id=str(sess.session_id),
                               expires_at=str(sess.expires_at))

    def _new_session_row(self, user: UserRow, *, now: datetime,
                         client_hint: str = "") -> Tuple[AuthSessionRow, str]:
        """生成「新 token + 新会话行」。token 明文只在此刻存在于内存。"""
        token = TOK.new_token()
        sess = AuthSessionRow(
            session_id=self._session_id(),
            token_hash=TOK.token_digest(token),
            user_id=str(user.user_id),
            tenant_id=str(user.tenant_id),
            role=str(user.role),
            created_at=iso(now),
            expires_at=iso(now + timedelta(seconds=self.ttl_seconds)),
            revoked_at=None,
            last_seen_at=None,
            client_hint=str(client_hint or "")[:128],
        )
        return sess, token

    # ------------------------------------------------------------------
    # logout
    # ------------------------------------------------------------------
    def logout(self, token: Optional[str], *, now: Optional[datetime] = None) -> bool:
        """撤销会话。**幂等**：重复 logout、未知 token 都返回 False 而不报错。

        返回 True 表示"本次确实撤销了一条活动会话"，False 表示"本来就没有
        需要撤销的东西"。handler 对两者都回 200（幂等语义）。
        """
        if now is None:
            now = utc_now()
        digest = TOK.token_digest(token)
        if not digest:
            return False
        with self.Session() as s:
            row = s.execute(select(AuthSessionRow).where(
                AuthSessionRow.token_hash == digest)).scalars().first()
            if row is None:
                return False
            if row.revoked_at:
                return False  # 已撤销：幂等，不重复写审计
            row.revoked_at = iso(now)
            self._audit(s, user_id=str(row.user_id), action=ACTION_LOGOUT,
                        operation_id="AUTH-LOGOUT-" + str(row.session_id), now=now)
            s.commit()
            return True

    # ------------------------------------------------------------------
    # validate
    # ------------------------------------------------------------------
    def validate(self, token: Optional[str], *,
                 now: Optional[datetime] = None,
                 record_activity: bool = True) -> Optional[Principal]:
        """token -> Principal；任何一项不满足都返回 None（由调用方转 FAIL_AUTHZ）。

        检查链（顺序即契约，全部失败关闭）：
          1. token 非空、摘要能算出来
          2. 会话行存在（按 token_hash 唯一索引查）
          3. 未撤销（revoked_at IS NULL）
          4. 未过期（服务端时钟，绝不信任客户端）
          5. 账号仍存在且 status=active（**禁用立即生效**）
          6. 角色以 users.role 为准（不信会话里的快照）
        默认更新 last_seen_at（失败不影响鉴权结果）。只读入口可跳过这次写入。
        """
        if now is None:
            now = utc_now()
        digest = TOK.token_digest(token)
        if not digest:
            return None
        with self.Session() as s:
            sess = s.execute(select(AuthSessionRow).where(
                AuthSessionRow.token_hash == digest)).scalars().first()
            if sess is None:
                return None
            if sess.revoked_at:
                return None
            try:
                if _parse_iso(str(sess.expires_at)) <= now:
                    return None
            except ValueError:
                return None  # 畸形过期时间：失败关闭
            user = s.execute(select(UserRow).where(
                UserRow.user_id == sess.user_id)).scalars().first()
            if user is None or not user.is_active():
                return None
            # last_seen_at 是观测字段：写失败不得影响鉴权结论。
            if record_activity:
                try:
                    sess.last_seen_at = iso(now)
                    s.commit()
                except Exception:  # noqa: BLE001 - 观测失败不影响安全判定
                    s.rollback()
            return self._principal(s, user, sess)

    # ------------------------------------------------------------------
    # revoke_all_for_user（Agent B 的禁用账号流程依赖它）
    # ------------------------------------------------------------------
    def revoke_all_for_user(self, user_id: str, *,
                            now: Optional[datetime] = None,
                            reason: str = REVOKE_UNSPECIFIED) -> int:
        """撤销该用户**全部**活动会话，返回被撤销的条数。

        用于：禁用账号（reason=admin_disable）、改密（password_change）、
        检测到凭据泄漏（security）。与 users.status='disabled' 配合才完整 ——
        本方法让"在线会话"立刻失效，status 让"新登录"立刻失败。

        reason 的用途（S19 审计对账）
        ---------------------------
        每条撤销写一条 audit_records，action = "AUTH_SESSION_REVOKED:<reason>"。
        这样对账时能区分：
          * AUTH_LOGOUT                     用户自己登出
          * AUTH_SESSION_REVOKED:admin_disable   管理员禁用导致的批量踢下线
          * AUTH_SESSION_REVOKED:password_change 改密导致的批量失效
        未给 reason 时记 "unspecified"，**不猜测**调用方意图。

        注意：本方法只审计"会话被撤销"这件事。**账号被禁用**这个动作本身
        应由调用方（B 的 CLI）自己写审计 —— 否则禁用行为在零会话时无痕迹。
        """
        if now is None:
            now = utc_now()
        reason_value = str(reason or REVOKE_UNSPECIFIED)
        if reason_value not in REVOKE_REASONS:
            reason_value = REVOKE_UNSPECIFIED
        action = ACTION_SESSION_REVOKED + ":" + reason_value
        with self.Session() as s:
            rows = s.execute(
                select(AuthSessionRow).where(and_(
                    AuthSessionRow.user_id == str(user_id),
                    AuthSessionRow.revoked_at.is_(None)))
            ).scalars().all()
            count = 0
            for row in rows:
                row.revoked_at = iso(now)
                # operation_id 保持稳定可复现，便于重放排查。
                self._audit(s, user_id=str(user_id), action=action,
                            operation_id="AUTH-REVOKE-" + str(row.session_id), now=now)
                count += 1
            s.commit()
            return count

    # ------------------------------------------------------------------
    def _fail(self, reason: str) -> LoginResult:
        """统一失败结果。reason 内部用，客户端只看到一句话。"""
        return LoginResult(
            ok=False,
            fail_code=FailCode.FAIL_AUTHZ,
            message="invalid username or password",
            reason=reason,
        )


def _coerce_role(value: Any) -> Role:
    """字符串/枚举 -> 冻结的 Role。非法值**不猜**：按最小权限降为 student。

    绝不因为 role 写错就升级成 teacher/admin（失败关闭到最低权限）。
    """
    try:
        return value if isinstance(value, Role) else Role(str(value))
    except ValueError:
        return Role.STUDENT


def _parse_iso(value: str) -> datetime:
    """ISO-8601 -> aware datetime。无时区按 UTC 解释。"""
    text = str(value or "").strip()
    if not text:
        raise ValueError("empty timestamp")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


__all__ = [
    "AuthService", "Principal", "LoginResult",
    "ACTION_LOGIN", "ACTION_LOGIN_FAILED", "ACTION_LOGOUT", "ACTION_SESSION_REVOKED",
    "REVOKE_ADMIN_DISABLE", "REVOKE_PASSWORD_CHANGE", "REVOKE_SECURITY",
    "REVOKE_UNSPECIFIED", "REVOKE_REASONS",
    "REASON_ACCOUNT_MISSING", "REASON_BAD_PASSWORD", "REASON_DISABLED",
    "REASON_LOCKED", "REASON_GLOBAL_COOLDOWN", "REASON_OK",
    "utc_now", "iso", "actor_hash", "normalize_username",
]
