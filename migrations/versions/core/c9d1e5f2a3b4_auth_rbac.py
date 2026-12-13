# -*- coding: utf-8 -*-
"""V2-D04-AUTH-RBAC: users / auth_sessions / auth_login_attempts.

身份认证三表（详见 docs/specs/D-04-IDENTITY-CONTRACT.md §4 与
docs/D-04-ARCHITECTURE-AUDIT.md）。

为什么这三张表放在 core 轨
--------------------------
它们与 audit_records 必须**同事务**提交（登录成功 = 会话行 + 审计行）。
同一 DeclarativeBase、同一 Alembic 历史，才可能保证这个原子性；
拆到 business 轨会引入两阶段提交问题，且本项目没有分布式事务设施。

可迁移性
--------
* 全部是 **create_table**，不改任何既有表 -> 老库升级不影响既有数据。
* users.username / user_id、auth_sessions.session_id / token_hash、
  auth_login_attempts.attempt_id 都是 UNIQUE，是幂等与幂等重放的物理防线
  （与 task_claims / task_review_records 同一套思路）。
* downgrade 按"先索引后表、逆序"删除，可干净回滚。

Revision ID: c9d1e5f2a3b4
Revises: b8f4c2e61a07  (D-03 teacher review)
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "c9d1e5f2a3b4"
down_revision = "b8f4c2e61a07"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ---------------- users ----------------
    op.create_table(
        "users",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.String(length=64), nullable=False),
        sa.Column("username", sa.String(length=128), nullable=False),
        sa.Column("password_hash", sa.String(length=256), nullable=False),
        sa.Column("role", sa.String(length=32), nullable=False,
                  server_default=sa.text("'student'")),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False,
                  server_default=sa.text("'active'")),
        sa.Column("display_name", sa.String(length=128), nullable=True),
        sa.Column("created_at", sa.String(length=32), nullable=False),
        sa.Column("updated_at", sa.String(length=32), nullable=True),
        sa.Column("password_changed_at", sa.String(length=32), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", name="uq_users_user_id"),
        sa.UniqueConstraint("username", name="uq_users_username"),
    )
    op.create_index("ix_user_tenant", "users", ["tenant_id"], unique=False)
    op.create_index("ix_user_status", "users", ["status"], unique=False)

    # ---------------- auth_sessions ----------------
    op.create_table(
        "auth_sessions",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("session_id", sa.String(length=64), nullable=False),
        # 只存 sha256(token) 的 hex；明文 token 永不落库。
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("user_id", sa.String(length=64), nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("role", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.String(length=32), nullable=False),
        sa.Column("expires_at", sa.String(length=32), nullable=False),
        sa.Column("revoked_at", sa.String(length=32), nullable=True),
        sa.Column("last_seen_at", sa.String(length=32), nullable=True),
        sa.Column("client_hint", sa.String(length=128), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("session_id", name="uq_auth_sessions_session_id"),
        sa.UniqueConstraint("token_hash", name="uq_auth_sessions_token_hash"),
    )
    op.create_index("ix_auth_session_user", "auth_sessions", ["user_id"], unique=False)
    op.create_index("ix_auth_session_expires", "auth_sessions", ["expires_at"], unique=False)

    # ---------------- auth_login_attempts ----------------
    op.create_table(
        "auth_login_attempts",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("attempt_id", sa.String(length=64), nullable=False),
        # 不 UNIQUE：同一用户名会有多条失败记录（这是限流的数据源）。
        sa.Column("username", sa.String(length=128), nullable=False),
        sa.Column("succeeded", sa.Integer(), nullable=False,
                  server_default=sa.text("0")),
        sa.Column("reason", sa.String(length=32), nullable=False,
                  server_default=sa.text("''")),
        sa.Column("client_hint", sa.String(length=128), nullable=True),
        sa.Column("created_at", sa.String(length=32), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("attempt_id", name="uq_auth_login_attempts_attempt_id"),
    )
    op.create_index("ix_auth_attempt_user_time", "auth_login_attempts",
                    ["username", "created_at"], unique=False)
    op.create_index("ix_auth_attempt_time", "auth_login_attempts",
                    ["created_at"], unique=False)


def downgrade() -> None:
    # 逆序：先索引后表。三张表都是新增的，删掉不影响任何业务数据。
    op.drop_index("ix_auth_attempt_time", table_name="auth_login_attempts")
    op.drop_index("ix_auth_attempt_user_time", table_name="auth_login_attempts")
    op.drop_table("auth_login_attempts")

    op.drop_index("ix_auth_session_expires", table_name="auth_sessions")
    op.drop_index("ix_auth_session_user", table_name="auth_sessions")
    op.drop_table("auth_sessions")

    op.drop_index("ix_user_status", table_name="users")
    op.drop_index("ix_user_tenant", table_name="users")
    op.drop_table("users")
