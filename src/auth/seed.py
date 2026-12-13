# -*- coding: utf-8 -*-
"""V2-D04-B / Agent B：合成测试身份种子（**仅 development / test**）。

建立任务书 §9 要求的五个身份（全部合成，无任何真实个人信息）：

  | 用户名      | user_id      | 全局角色 | 班级关系                      |
  |------------|--------------|---------|------------------------------|
  | admin_a     | U-ADMIN-A    | admin   | 无（admin 的 scope 由能力推导） |
  | teacher_a   | U-TEACH-A    | teacher | C1-SYN (enrollments.role=teacher) |
  | teacher_b   | U-TEACH-B    | teacher | C2-SYN (enrollments.role=teacher) |
  | student_a   | U-STUD-A     | student | C1-SYN (enrollments.role=student) |
  | student_b   | U-STUD-B     | student | C2-SYN (enrollments.role=student) |

密码是**固定合成密码**，仅用于本地/CI 测试，写死在报告与本文档中：

  admin_a / teacher_a / teacher_b / student_a / student_b  ->  "Test-Passw0rd!2026"

为什么密码可以写进仓库
--------------------
这不是真实凭据：它只存在于合成测试库（SQLite 临时文件 / :memory:），
不连接任何外部系统，也没有任何真实账号使用它。刻意写成固定值，是为了让
E2E 脚本（Agent C）与单元测试可复现 —— 随机密码会让"同一个测试跑两次结果
不同"，也会逼着测试把密码写回文件里，反而更糟。

生产环境绝不允许调用本种子：seed_test_identities() 在 production 下直接抛错
（见 _assert_not_production），并且它只创建合成身份，不创建任何业务数据。

幂等性
------
按 username / (user_id, class_id) 的自然键 check-before-insert：
重复调用不会多建用户，也不会重复插入 enrollment，更不会重置已有密码哈希
（重置密码哈希会让已经登录的会话语义变得难以推理）。
"""
from __future__ import annotations
from src.shared.timeutil import now_iso_utc

import os
from typing import Any, Dict, List, Optional

from sqlalchemy import select

from ..contracts.class_ids import canonical
from ..contracts.enums import Role
from ..persistence.models import EnrollmentRow

try:  # Agent A 的模型（契约 §4.1 冻结了列名）
    from .models import UserRow
except Exception:  # pragma: no cover - 集成前的明确失败
    UserRow = None  # type: ignore[assignment]

try:  # Agent A 的密码哈希
    from .passwords import hash_password
except Exception:  # pragma: no cover - 集成前的明确失败
    hash_password = None  # type: ignore[assignment]

#: 合成租户（与既有 src/persistence/seed.py 的 SYN["tenant"] 保持一致）。
SEED_TENANT = "TEN-SYN"

#: **仅测试用**固定密码。任何真实部署都不得使用。
SEED_PASSWORD = "Test-Passw0rd!2026"

#: 环境变量：显式允许在非测试环境执行种子（默认不允许）。
SEED_ALLOW_ENV = "V2_ALLOW_TEST_IDENTITY_SEED"

#: 权威身份定义：(username, user_id, role, class_id, enrollment_role)。
SEED_IDENTITIES: tuple = (
    ("admin_a", "U-ADMIN-A", Role.ADMIN.value, None, None),
    ("teacher_a", "U-TEACH-A", Role.TEACHER.value, "C1-SYN", "teacher"),
    ("teacher_b", "U-TEACH-B", Role.TEACHER.value, "C2-SYN", "teacher"),
    ("student_a", "U-STUD-A", Role.STUDENT.value, "C1-SYN", "student"),
    ("student_b", "U-STUD-B", Role.STUDENT.value, "C2-SYN", "student"),
)


class SeedRefused(RuntimeError):
    """在没有明确许可的环境里执行测试身份种子。"""


def _assert_not_production() -> None:
    """生产环境拒绝种测试身份（fail closed，而不是"看情况"）。

    判定口径**唯一来自** src/auth/config.py::is_production()。此前这里手写了
    ("production", "prod") 双值列表，漏掉 config 认可的 "live"，导致
    V2_ENV=live 时仍能注入共享测试密码的合成账号。延迟导入是为了避免
    auth 包内部循环依赖（config 是模式解析，本模块是数据写入）。
    """
    from .config import is_production

    allowed = str(os.environ.get(SEED_ALLOW_ENV) or "").strip() in ("1", "true", "yes")
    if is_production() and not allowed:
        raise SeedRefused(
            "refusing to seed synthetic test identities in production "
            "(set %s=1 only for an explicitly disposable demo deployment)"
            % SEED_ALLOW_ENV)


def _require_backend() -> None:
    """确保 A 的模型与哈希函数已可用（否则给出可执行的修复提示）。"""
    if UserRow is None:
        raise RuntimeError(
            "src/auth/models.py (UserRow) is unavailable; Agent A must land it "
            "before seed_test_identities() can run")
    if hash_password is None:
        raise RuntimeError(
            "src/auth/passwords.py (hash_password) is unavailable; Agent A must "
            "land it before seed_test_identities() can run")


def _now_iso() -> str:
    # W1: 同一语义、同一格式，实现收归 src.shared.timeutil。
    return now_iso_utc()


def _find_user(session, username: str) -> Optional[Any]:
    stmt = select(UserRow).where(UserRow.username == username)
    return session.execute(stmt).scalars().first()


def _ensure_user(session, username: str, user_id: str, role: str) -> Any:
    """按 username 幂等创建用户；已存在则只校正角色与租户，不重置密码。"""
    row = _find_user(session, username)
    if row is not None:
        # 身份定义是权威的：角色/租户以种子为准（便于修好被手工改坏的测试库）。
        if str(getattr(row, "role", "")) != role:
            row.role = role
        if str(getattr(row, "tenant_id", "")) != SEED_TENANT:
            row.tenant_id = SEED_TENANT
        return row

    now = _now_iso()
    row = UserRow(
        user_id=user_id,
        username=username,
        password_hash=hash_password(SEED_PASSWORD),
        role=role,
        status="active",
        tenant_id=SEED_TENANT,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    session.flush()
    return row


def _ensure_enrollment(session, user_id: str, class_id: str, role: str) -> bool:
    """幂等写入一条班级关系；返回是否新建。

    (user_id, class_id) 有 UNIQUE 约束，因此先查后插即可；
    canonical() 保证落库只会产生一种班级编号（见 class_ids 规则 2）。
    """
    cid = canonical(str(class_id))
    existing = session.execute(
        select(EnrollmentRow).where(
            EnrollmentRow.user_id == user_id,
            EnrollmentRow.class_id == cid,
        )).scalars().first()
    if existing is not None:
        if str(existing.role) != role:
            existing.role = role
        return False
    session.add(EnrollmentRow(
        user_id=user_id, class_id=cid, role=role, tenant_id=SEED_TENANT))
    return True


def seed_test_identities(session, *, commit: bool = True,
                         identities=SEED_IDENTITIES) -> Dict[str, int]:
    """建立五个合成身份（幂等）。

    返回统计：created_users / created_enrollments / total_identities。
    调用方负责建表（Base.metadata.create_all）；本函数只管数据。
    """
    _assert_not_production()
    _require_backend()

    created_users = 0
    created_enrollments = 0
    for username, user_id, role, class_id, enroll_role in identities:
        before = _find_user(session, username)
        user = _ensure_user(session, username, user_id, role)
        if before is None:
            created_users += 1
        if class_id and enroll_role:
            if _ensure_enrollment(session, user_id, class_id, enroll_role):
                created_enrollments += 1

    if commit:
        session.commit()
    return {
        "created_users": created_users,
        "created_enrollments": created_enrollments,
        "total_identities": len(identities),
    }


def describe_seed() -> Dict[str, Any]:
    """非敏感自描述：给出身份清单与**测试专用**密码，供报告引用。

    明确返回 password 是有意为之：这是合成测试身份，报告必须写明它，
    否则 E2E 脚本无法复现。同时用 "test_only": True 标注用途。
    """
    return {
        "tenant": SEED_TENANT,
        "password": SEED_PASSWORD,
        "test_only": True,
        "identities": [
            {"username": u, "user_id": i, "role": r,
             "class_id": canonical(c) if c else None,
             "enrollment_role": e}
            for (u, i, r, c, e) in SEED_IDENTITIES
        ],
    }
