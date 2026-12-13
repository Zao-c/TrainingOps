# -*- coding: utf-8 -*-
"""V2-D04-A：身份认证表（users / auth_sessions / auth_login_attempts）。

为什么复用 src/persistence/db.py 的 Base（而不是独立 Base）
-----------------------------------------------------------
1. **迁移轨道唯一**：`src/persistence/migrate.py` 的 core 轨对
   `Base.metadata` 做 create_all()/upgrade()。独立 Base 会成为一个没有任何
   迁移脚本管理的"影子 schema"——生产库升级时它永远不会被创建。
2. **事务一致性**：登录成功要在**同一事务**里写 `auth_sessions` +
   `audit_records`（后者属 core 域）。同 Base = 同 session = 同 commit，
   不可能出现"会话建好了但审计丢了"。跨 Base 需要两阶段，没有收益。
3. **跨库外键不存在**：本项目其余表同样不做跨上下文 FK（见 models.py 注释），
   所以复用 Base 不会带来被别的域耦合的风险。
代价：本模块 import `src.persistence.models` 是**单向**依赖，persistence
不反向 import auth，不产生循环。Lead 合并时只需把下面三个类搬进
`src/persistence/models.py` 或保留在本文件并确保它被 import 过一次
（`src/auth/service.py` 顶部 import 本模块即可，create_all 就能看见它们）。

表设计要点
==========
users
-----
* `username` UNIQUE：登录名是全局唯一的自然键。
* `password_hash` 存带前缀的哈希串（$argon2id$ / $scrypt$），**绝不存明文**。
* `status`：active / disabled。**禁用立即生效**——validate() 每次请求都查
  这一列，不依赖会话过期；revoke_all_for_user() 同时把在线会话杀掉。
* `role`：账号的**全局角色**（student/teacher/admin），复用冻结的 Role 枚举。
  注意与 `enrollments.role` 区分：后者是"班级内角色"，两者不是一回事。
* 不做外键到 enrollments：班级授权仍由 enrollments 派生（ADR-D04-6）。

auth_sessions
-------------
* `token_hash` UNIQUE：服务端**只存 sha256 摘要**。唯一索引让鉴权是
  O(1) 索引查找，同时也是"同一 token 不可能有两条会话"的物理保证。
* `expires_at` / `revoked_at`：过期与撤销是两个独立事实，都必须在服务端判定。
  保留 revoked_at 而不是删除行，是为了留下审计痕迹。
* `session_id`：对外可见的会话标识（日志/排障用，**不是**凭据）。
* 登录成功总是 INSERT 新行（不 UPDATE 既有 token），这就是防会话固定的
  轮换语义：旧 token 要么被显式撤销，要么自然过期。

auth_login_attempts（限流为何用独立表，而非 users 上的列）
----------------------------------------------------------
选择：**独立表**。论证见 `docs`/报告，要点：
  1. 只读账号不存在时也要计数——陌生用户名没有 users 行可写，
     用列实现就只能对"存在的账号"限流，攻击者换用户名即可绕过；
     且"是否存在的用户名被锁定"本身会泄露账号存在性。
  2. 计数是**事件**不是属性：需要保留失败时间以便按时间窗口滑动，
     一列 `failed_count` 只能做固定窗口，且无法审计"什么时候被谁撞库"。
  3. 写热点隔离：暴力破解会高频写这张表；放在 users 上会让同一行被反复
     UPDATE，与"改密码/禁用"争锁，还可能把 `updated_at` 污染。
  4. 可清理：尝试行可以按时间批量删除；users 行不能。
* `username` 做索引（不 UNIQUE）：同一用户名会有多条失败记录。
* `succeeded` 记录成功事件，用于"成功后清零窗口"的判定与审计。

时间列一律 `String(32)` 存 ISO-8601，与既有表（TaskClaimRow.created_at 等）
保持一致：SQLite/PostgreSQL 都能等值比较与字典序比较，且避免时区类型差异。
"""
from __future__ import annotations

from sqlalchemy import Index, Integer, String, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from ..persistence.db import Base

#: 账号状态冻结取值。
USER_STATUS_ACTIVE = "active"
USER_STATUS_DISABLED = "disabled"
USER_STATUSES = (USER_STATUS_ACTIVE, USER_STATUS_DISABLED)


class UserRow(Base):
    """账号。密码只存哈希；禁用立即生效。"""

    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    #: 业务主键（U-SYN-* / 未来真实学工号），全库唯一。
    user_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    #: 登录名，全库唯一（大小写规范化在服务层做，落库前已 lower()）。
    username: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    #: 带算法前缀的密码哈希（$argon2id$... / $scrypt$...）。绝不含明文。
    password_hash: Mapped[str] = mapped_column(String(256), nullable=False)
    #: 全局角色：student / teacher / admin（复用冻结的 Role 枚举取值）。
    role: Mapped[str] = mapped_column(String(32), nullable=False,
                                      server_default=text("'student'"))
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False)
    #: active / disabled。禁用立即生效，不等会话过期。
    status: Mapped[str] = mapped_column(String(32), nullable=False,
                                        server_default=text("'active'"))
    #: 显示名（脱敏页面用；不含凭据）。
    display_name: Mapped[str] = mapped_column(String(128), nullable=True)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(32), nullable=True)
    #: 密码最后修改时间；改密后旧会话应被撤销（服务层负责）。
    password_changed_at: Mapped[str] = mapped_column(String(32), nullable=True)
    __table_args__ = (
        Index("ix_user_tenant", "tenant_id"),
        Index("ix_user_status", "status"),
    )

    def is_active(self) -> bool:
        return self.status == USER_STATUS_ACTIVE


class AuthSessionRow(Base):
    """服务端会话。只存 token 的 SHA-256 摘要，绝不存明文 token。"""

    __tablename__ = "auth_sessions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    #: 对外可见的会话标识（排障用，不是凭据，不能用来鉴权）。
    session_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    #: 服务端存储的凭据 = sha256(token) 的 hex。UNIQUE 是鉴权 O(1) 与
    #: "一个 token 只能有一条会话"的物理保证。
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False)
    #: 登录时快照的角色；validate() 以 users.role 为准，此列用于审计对照。
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    #: 服务端判定的绝对过期时刻（ISO-8601）。绝不信任客户端时间。
    expires_at: Mapped[str] = mapped_column(String(32), nullable=False)
    #: 撤销时刻；非空 = 已撤销（保留行以留审计痕迹）。
    revoked_at: Mapped[str] = mapped_column(String(32), nullable=True)
    #: 最近一次成功校验的时间（滑动续期预留位，本轮不做滑动）。
    last_seen_at: Mapped[str] = mapped_column(String(32), nullable=True)
    #: 登录来源提示（IP/UA 的前缀或哈希，由调用方决定；不强制）。
    client_hint: Mapped[str] = mapped_column(String(128), nullable=True)
    __table_args__ = (
        Index("ix_auth_session_user", "user_id"),
        Index("ix_auth_session_expires", "expires_at"),
    )


class AuthLoginAttemptRow(Base):
    """登录尝试（限流与审计的数据源）。

    为什么独立表而不是 users 上的计数列：见模块 docstring。核心是
    "不存在的用户也要限流"——没有 users 行，列方案直接失效。
    """

    __tablename__ = "auth_login_attempts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    attempt_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    #: 提交的登录名（已小写规范化）。**不 UNIQUE**：同一名会有多条记录。
    username: Mapped[str] = mapped_column(String(128), nullable=False)
    #: 该用户名上次成功登录的时间（若本次成功则等于本次时间）。
    succeeded: Mapped[int] = mapped_column(Integer, nullable=False,
                                           server_default=text("0"))
    #: 失败原因分类（account_missing / bad_password / disabled / locked / ok）。
    #: 只用于内部诊断与审计，**绝不**回给客户端（否则泄露账号存在性）。
    reason: Mapped[str] = mapped_column(String(32), nullable=False,
                                        server_default=text("''"))
    #: 来源提示（调用方传入，可为空）。
    client_hint: Mapped[str] = mapped_column(String(128), nullable=True)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    __table_args__ = (
        # 限流查询是 "WHERE username=? AND created_at>=?" -> 复合索引。
        Index("ix_auth_attempt_user_time", "username", "created_at"),
        Index("ix_auth_attempt_time", "created_at"),
    )


__all__ = [
    "UserRow", "AuthSessionRow", "AuthLoginAttemptRow",
    "USER_STATUS_ACTIVE", "USER_STATUS_DISABLED", "USER_STATUSES",
]
