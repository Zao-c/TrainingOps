# -*- coding: utf-8 -*-
"""V2-D04-B / Agent B：安全账号管理 CLI（管理员唯一入口）。

用法
----
  python -m src.auth.cli create-user  --username teacher_c --role teacher --class C1-SYN --password-stdin
  python -m src.auth.cli disable-user --username teacher_c
  python -m src.auth.cli enable-user  --username teacher_c
  python -m src.auth.cli set-role     --username teacher_c --role teacher
  python -m src.auth.cli grant-class  --username teacher_c --class C1-SYN
  python -m src.auth.cli revoke-class --username teacher_c --class C1-SYN
  python -m src.auth.cli list-users
  python -m src.auth.cli show-user    --username teacher_c

为什么密码只能走 stdin（本模块最重要的设计）
--------------------------------------------
命令行参数会同时泄漏到三个地方，且都**不受本程序控制**：
  1. shell history（~/.bash_history、PSReadLine 历史）
  2. 进程列表（ps / Get-Process 能看到完整 argv，同机任意用户可见）
  3. 审计与日志（很多框架会打完整命令行）

因此本 CLI **不提供** --password 参数。密码来源只有两种：
  * --password-stdin    从标准输入读一行（推荐，可管道/可重定向）
  * 交互式 getpass      未指定 --password-stdin 且确有需要时（不回显）

刻意**不实现** --password-env
------------------------------
环境变量比命令行参数好一点（不进 history、不进 ps 的 argv），但它仍会
被子进程继承、被 /proc/<pid>/environ 读到（同用户可读），也常被打进
崩溃报告与容器配置。本项目的账号是管理员手工初始化、量极小，
stdin 已经够顺手，因此不提供更弱的选项 —— 少一个选项就少一条泄漏路径。

安全约束
--------
1. 所有写操作写 audit_records（action=AUTH_ADMIN_*）。
2. disable-user 必须同时调用 AuthService.revoke_all_for_user()，
   让"禁用账号立即生效"不依赖会话自然过期（任务书 §10 / C 的 S20）。
3. 输出绝不包含 password_hash / 明文密码；密码只进不回显。
4. 所有班级写入前 canonical() 收敛。
5. 默认拒绝：create-user 必须显式给 --role；grant-class 必须显式给 --class。

退出码
------
  0 成功；1 业务/参数错误（ContractError、RuntimeError）；
  2 账号不存在或同名冲突等可预期的操作错误。
"""
from __future__ import annotations
from src.shared.timeutil import now_iso_utc

import argparse
import getpass
import json
import os
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import select

from ..contracts.class_ids import canonical
from ..contracts.enums import FailCode, Role
from ..contracts.errors import ContractError
from ..persistence.db import make_engine, make_session_factory
from ..persistence.models import AuditRecordRow, EnrollmentRow
from ..persistence.target import core_url

from . import rbac

try:  # Agent A 的模型与密码哈希
    from .models import UserRow
except Exception:  # pragma: no cover - 集成前明确失败
    UserRow = None  # type: ignore[assignment]

try:
    from .passwords import hash_password
except Exception:  # pragma: no cover
    hash_password = None  # type: ignore[assignment]

try:
    from .service import AuthService
except Exception:  # pragma: no cover - 集成前明确失败
    AuthService = None  # type: ignore[assignment]

#: 默认数据库文件（与既有 app 启动脚本的默认一致；可用 --db 覆盖）。
DEFAULT_DB_PATH = os.environ.get("V2_DB_PATH") or "assets/core.db"

#: 密码最小长度（最小约束，不做复杂度强制 —— 见审计 §12 范围说明）。
MIN_PASSWORD_LENGTH = 8


# ---------------------------------------------------------------------------
# 基础设施
# ---------------------------------------------------------------------------

def _now_iso() -> str:
    # W1: 同一语义、同一格式，实现收归 src.shared.timeutil。
    return now_iso_utc()


def _new_operation_id() -> str:
    """CLI 审计的 operation_id：一次命令一个，便于把多行审计串起来。"""
    import uuid
    return "OPCLI-" + uuid.uuid4().hex[:16]


class CliError(RuntimeError):
    """可预期的操作错误（账号不存在、同名冲突等），退出码 2。"""


def _open_session(db_path: str):
    """打开核心库；表由 Lead 的迁移/init_db 建，CLI 不擅自 create_all。

    不 create_all 是刻意的：CLI 是**运维工具**，它在生产库上乱建表会让
    "schema 由迁移管理"这条纪律失效（半建的表比不建更危险）。
    """
    engine = make_engine(core_url(db_path))
    return make_session_factory(engine)(), engine


def _require_backend() -> None:
    if UserRow is None:
        raise RuntimeError(
            "src/auth/models.py (UserRow) is unavailable; Agent A must land it first")
    if hash_password is None:
        raise RuntimeError(
            "src/auth/passwords.py (hash_password) is unavailable")


def _audit(session, *, record_id: str, action: str, op: str, actor: str) -> None:
    """写一条管理审计（与业务写入同一事务）。"""
    session.add(AuditRecordRow(
        record_id=record_id,
        operation_id=op,
        actor_hash=actor,
        action=action,
        trace_id=op,
        created_at=_now_iso(),
    ))


def _find_user(session, username: str) -> Optional[Any]:
    return session.execute(
        select(UserRow).where(UserRow.username == username)).scalars().first()


def _need_user(session, username: str) -> Any:
    row = _find_user(session, username)
    if row is None:
        raise CliError("user not found: %s" % username)
    return row


def _read_password(password_stdin: bool) -> str:
    """从 stdin 或交互式读取密码。**绝不从命令行参数读。**

    stdin 读取用 readline 而不是 read()：避免管道未关闭时一直等 EOF。
    """
    if password_stdin:
        line = sys.stdin.readline()
        if not line:
            raise CliError("no password received on stdin")
        password = line.rstrip("\r\n")
    else:
        if not sys.stdin.isatty():
            raise CliError(
                "refusing to read a password from a non-interactive stdin "
                "without --password-stdin")
        password = getpass.getpass("password: ")
        confirm = getpass.getpass("repeat password: ")
        if password != confirm:
            raise CliError("passwords do not match")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise CliError(
            "password must be at least %d characters" % MIN_PASSWORD_LENGTH)
    return password


def _revoke_sessions(db_path: str, user_id: str, reason: str) -> int:
    """撤销该用户全部会话；**禁用账号时的必需动作**。

    返回撤销条数。AuthService 不可用时应明确失败而不是静默跳过：
    静默跳过会让"禁用账号"变成"禁用账号但旧 token 还能用到过期"，
    这正是 S20 要检查的漏洞。
    """
    if AuthService is None:
        raise RuntimeError(
            "src/auth/service.py (AuthService) is unavailable; refusing to "
            "disable an account without revoking its live sessions")
    engine = make_engine(core_url(db_path))
    sf = make_session_factory(engine)
    svc = AuthService(sf)
    # A 的实际签名是 revoke_all_for_user(user_id, *, now=None)，没有 reason 形参；
    # 撤销原因由 AuthService 内部审计（ACTION_SESSION_REVOKED）记录。
    # 这里保留 reason 参数但只用于日志语义，不传给 A 的实现。
    del reason
    return int(svc.revoke_all_for_user(user_id) or 0)


# ---------------------------------------------------------------------------
# 命令实现（每个都返回可 JSON 化的 dict）
# ---------------------------------------------------------------------------

def cmd_create_user(session, args, op: str) -> Dict[str, Any]:
    _require_backend()
    username = str(args.username or "").strip()
    if not username:
        raise CliError("--username is required")
    role = str(args.role or "").strip().lower()
    if role not in (Role.STUDENT.value, Role.TEACHER.value, Role.ADMIN.value):
        raise CliError("--role must be one of student/teacher/admin")
    if _find_user(session, username) is not None:
        raise CliError("username already exists: %s" % username)

    password = _read_password(bool(args.password_stdin))
    user_id = str(args.user_id or "").strip() or _derive_user_id(username)
    if session.execute(
            select(UserRow).where(UserRow.user_id == user_id)).scalars().first():
        raise CliError("user_id already exists: %s" % user_id)

    now = _now_iso()
    tenant = str(args.tenant or rbac.__dict__.get("SEED_TENANT") or "TEN-SYN")
    session.add(UserRow(
        user_id=user_id,
        username=username,
        password_hash=hash_password(password),
        role=role,
        status="active",
        tenant_id=tenant,
        created_at=now,
        updated_at=now,
    ))
    _audit(session, record_id=user_id, action=rbac.ACTION_ADMIN_USER_CREATED,
           op=op, actor=rbac.actor_hash({"user_id": args.actor or "cli"}))

    granted: List[str] = []
    if args.class_id:
        cid = canonical(str(args.class_id))
        # 班级内角色跟随全局角色：教师 -> teacher，学生 -> student。
        # admin 不写 enrollment（它的 scope 由能力推导，不是由关系表枚举）。
        enroll_role = {"teacher": "teacher", "student": "student"}.get(role)
        if enroll_role is None:
            raise CliError(
                "--class is only allowed for student/teacher; admin scope is derived")
        session.add(EnrollmentRow(
            user_id=user_id, class_id=cid, role=enroll_role, tenant_id=tenant))
        _audit(session, record_id=user_id,
               action=rbac.ACTION_ADMIN_CLASS_GRANTED, op=op,
               actor=rbac.actor_hash({"user_id": args.actor or "cli"}))
        granted.append(cid)

    session.commit()
    return {"ok": True, "user_id": user_id, "username": username,
            "role": role, "classes": granted, "account_status": "active"}


def _derive_user_id(username: str) -> str:
    """用户名 -> 业务主键（可读、可猜但无害；user_id 不是凭据）。"""
    base = "".join(ch.upper() if ch.isalnum() else "-" for ch in username).strip("-")
    return "U-" + (base or "USER")


def cmd_disable_user(session, args, op: str) -> Dict[str, Any]:
    user = _need_user(session, args.username)
    user.status = "disabled"
    user.updated_at = _now_iso()
    _audit(session, record_id=user.user_id, action=rbac.ACTION_ADMIN_USER_DISABLED,
           op=op, actor=rbac.actor_hash({"user_id": args.actor or "cli"}))
    session.commit()
    # 关键：撤销全部会话。放在 commit 之后，保证"账号已禁用"这一事实先落库，
    # 即使撤销会话时崩溃，账号状态也不会回滚成 active。
    revoked = _revoke_sessions(args.db, user.user_id, "disabled")
    return {"ok": True, "username": user.username, "user_id": user.user_id,
            "account_status": "disabled", "revoked_sessions": revoked}


def cmd_enable_user(session, args, op: str) -> Dict[str, Any]:
    user = _need_user(session, args.username)
    user.status = "active"
    user.updated_at = _now_iso()
    _audit(session, record_id=user.user_id, action=rbac.ACTION_ADMIN_USER_ENABLED,
           op=op, actor=rbac.actor_hash({"user_id": args.actor or "cli"}))
    session.commit()
    return {"ok": True, "username": user.username, "user_id": user.user_id,
            "account_status": "active"}


def cmd_set_role(session, args, op: str) -> Dict[str, Any]:
    role = str(args.role or "").strip().lower()
    if role not in (Role.STUDENT.value, Role.TEACHER.value, Role.ADMIN.value):
        raise CliError("--role must be one of student/teacher/admin")
    user = _need_user(session, args.username)
    old = str(user.role)
    user.role = role
    user.updated_at = _now_iso()
    _audit(session, record_id=user.user_id, action=rbac.ACTION_ADMIN_ROLE_CHANGED,
           op=op, actor=rbac.actor_hash({"user_id": args.actor or "cli"}))
    session.commit()
    return {"ok": True, "username": user.username, "user_id": user.user_id,
            "role_from": old, "role_to": role}


def cmd_grant_class(session, args, op: str) -> Dict[str, Any]:
    user = _need_user(session, args.username)
    cid = canonical(str(args.class_id or ""))
    if not cid:
        raise CliError("--class is required")
    role = str(user.role or "").strip().lower()
    enroll_role = {"teacher": "teacher", "student": "student"}.get(role)
    if enroll_role is None:
        raise CliError(
            "admin scope is derived from the role, not from enrollments; "
            "grant-class is only for student/teacher accounts")
    existing = session.execute(
        select(EnrollmentRow).where(
            EnrollmentRow.user_id == user.user_id,
            EnrollmentRow.class_id == cid)).scalars().first()
    if existing is not None:
        return {"ok": True, "username": user.username, "class_id": cid,
                "granted": False, "already_present": True,
                "enrollment_role": str(existing.role)}
    session.add(EnrollmentRow(user_id=user.user_id, class_id=cid,
                              role=enroll_role,
                              tenant_id=str(getattr(user, "tenant_id", "") or "")))
    _audit(session, record_id=user.user_id, action=rbac.ACTION_ADMIN_CLASS_GRANTED,
           op=op, actor=rbac.actor_hash({"user_id": args.actor or "cli"}))
    session.commit()
    return {"ok": True, "username": user.username, "class_id": cid,
            "granted": True, "enrollment_role": enroll_role}


def cmd_revoke_class(session, args, op: str) -> Dict[str, Any]:
    user = _need_user(session, args.username)
    cid = canonical(str(args.class_id or ""))
    if not cid:
        raise CliError("--class is required")
    existing = session.execute(
        select(EnrollmentRow).where(
            EnrollmentRow.user_id == user.user_id,
            EnrollmentRow.class_id == cid)).scalars().first()
    if existing is None:
        return {"ok": True, "username": user.username, "class_id": cid,
                "revoked": False, "already_absent": True}
    session.delete(existing)
    _audit(session, record_id=user.user_id, action=rbac.ACTION_ADMIN_CLASS_REVOKED,
           op=op, actor=rbac.actor_hash({"user_id": args.actor or "cli"}))
    session.commit()
    return {"ok": True, "username": user.username, "class_id": cid, "revoked": True}


def cmd_list_users(session, args, op: str) -> Dict[str, Any]:
    _require_backend()
    rows = session.execute(select(UserRow).order_by(UserRow.username)).scalars().all()
    out = []
    for u in rows:
        pairs = rbac.enrollments_for(session, u.user_id)
        out.append({
            "username": u.username,
            "user_id": u.user_id,
            "role": str(u.role),
            "account_status": str(getattr(u, "status", "active")),
            "classes": [{"class_id": c, "role": r} for c, r in pairs],
        })
    return {"ok": True, "count": len(out), "users": out}


def cmd_show_user(session, args, op: str) -> Dict[str, Any]:
    user = _need_user(session, args.username)
    pairs = rbac.enrollments_for(session, user.user_id)
    scope = rbac.resolve_class_scope(session, user)
    return {
        "ok": True,
        "username": user.username,
        "user_id": user.user_id,
        "role": str(user.role),
        "account_status": str(getattr(user, "status", "active")),
        "tenant_id": str(getattr(user, "tenant_id", "")),
        "classes": [{"class_id": c, "role": r} for c, r in pairs],
        "resolved_scope": scope,
        "scope_note": "admin scope is derived from the administrator capability, "
                      "not from enrollments",
    }


COMMANDS = {
    "create-user": cmd_create_user,
    "disable-user": cmd_disable_user,
    "enable-user": cmd_enable_user,
    "set-role": cmd_set_role,
    "grant-class": cmd_grant_class,
    "revoke-class": cmd_revoke_class,
    "list-users": cmd_list_users,
    "show-user": cmd_show_user,
}


# ---------------------------------------------------------------------------
# argparse
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m src.auth.cli",
        description="V2 安全账号管理 CLI（管理员入口）。密码只从 stdin 读取。")
    p.add_argument("--db", default=DEFAULT_DB_PATH,
                   help="core database path (default: %s)" % DEFAULT_DB_PATH)
    p.add_argument("--actor", default="cli",
                   help="actor label for audit rows (never a password)")
    sub = p.add_subparsers(dest="command", required=True)

    def _user_arg(sp):
        sp.add_argument("--username", required=True)

    sp = sub.add_parser("create-user", help="create an account (password via stdin)")
    _user_arg(sp)
    sp.add_argument("--role", required=True, choices=["student", "teacher", "admin"])
    sp.add_argument("--class", dest="class_id", default="",
                    help="optional initial class (student/teacher only)")
    sp.add_argument("--user-id", default="", help="optional explicit business id")
    sp.add_argument("--tenant", default="TEN-SYN")
    sp.add_argument("--password-stdin", action="store_true",
                    help="read the password from stdin (recommended)")

    sp = sub.add_parser("disable-user", help="disable an account and revoke all sessions")
    _user_arg(sp)

    sp = sub.add_parser("enable-user", help="re-enable an account")
    _user_arg(sp)

    sp = sub.add_parser("set-role", help="change the global role")
    _user_arg(sp)
    sp.add_argument("--role", required=True, choices=["student", "teacher", "admin"])

    sp = sub.add_parser("grant-class", help="grant a class (writes enrollments)")
    _user_arg(sp)
    sp.add_argument("--class", dest="class_id", required=True)

    sp = sub.add_parser("revoke-class", help="revoke a class (deletes the enrollment)")
    _user_arg(sp)
    sp.add_argument("--class", dest="class_id", required=True)

    sub.add_parser("list-users", help="list accounts with their class relations")

    sp = sub.add_parser("show-user", help="show one account, its classes and resolved scope")
    _user_arg(sp)
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    op = _new_operation_id()
    session = None
    try:
        session, _engine = _open_session(args.db)
        result = COMMANDS[args.command](session, args, op)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except CliError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 2
    except (ContractError, RuntimeError, ValueError) as exc:
        code = getattr(getattr(exc, "fail_code", None), "value", "ERROR")
        print(json.dumps({"ok": False, "fail_code": code, "error": str(exc)},
                         ensure_ascii=False))
        return 1
    finally:
        if session is not None:
            session.close()


if __name__ == "__main__":
    raise SystemExit(main())
