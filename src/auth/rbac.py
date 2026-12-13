# -*- coding: utf-8 -*-
"""V2-D04-B / Agent B：角色与班级作用域解析（RBAC）。

本模块回答三个问题，且**只在这里回答**：

  1. 这个人是什么角色？        —— users.role（全局角色）
  2. 这个人能管哪些班？        —— enrollments 中 role='teacher' 的行
  3. 这个人属于哪些班？        —— enrollments 中 role='student' 的行

然后把它压缩成下游唯一认识的载体：TrustedContext。

为什么班级关系复用 enrollments（ADR-D04-1）
--------------------------------------------
审计（docs/D-04-ARCHITECTURE-AUDIT.md §4）已确认 enrollments 表**同时承载**
两种关系：role='student' 是学生归属，role='teacher' 是教师班级授权，
UNIQUE(user_id, class_id) 天然保证一个用户在一个班里只有一种角色。

因此**不新建 teacher_class_memberships**：新建会让同一条事实存在两份副本，
两份一旦不同步，"教师到底管哪个班"就没有唯一答案。角色与班级关系分离
（全局角色在 users.role，班级内角色在 enrollments.role）也正是审计的结论。

安全铁律（本模块的整个存在理由）
--------------------------------
1. **默认拒绝**：没有 enrollment -> 空 scope。绝不出现"没配置所以是全部"。
2. **禁用即空**：account_status != 'active' -> 空 scope。这一条**不依赖**
   AuthService.validate() 是否已经拦过 —— rbac 层必须能独立表达"这个人没有权限"，
   否则一旦调用链上有任何一条路径绕过了 validate，禁用账号就会重新拿到数据。
3. **admin 是显式能力**：admin 的 scope = 全部班级。这不是"默认放行"，
   而是"管理员被显式赋予了跨班读取能力"，因此必须在代码注释与审计
   （AUTH_ADMIN_SCOPE_ALL）里写明 —— 见 resolve_class_scope()。
4. **跨班一律拒绝**：越权不是"找不到"，绝不退化成空结果或 404。
5. **canonical 归一**：库里可能存历史别名（C1-SYN / CLASS-SYN-BUS-1），
   scope 输出统一收敛到 canonical()，否则"同一个班"永远无法用等值比较表达。

为什么用户对象用鸭子类型而不是 import Agent A 的 models
--------------------------------------------------------
A 正在并行写 src/auth/models.py（UserRow）。本模块只读四个属性
（user_id / role / tenant_id / account_status），用属性访问即可：
既避免两个 Agent 在同一个模块上产生 import 时序耦合，也让测试可以用
简单的假对象验证权限推导本身。契约（D-04-IDENTITY-CONTRACT.md §4.1）
冻结了这四列的名字，因此这不是"猜接口"，是对已冻结契约的依赖。
"""
from __future__ import annotations
from src.shared.timeutil import now_iso_utc

from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from sqlalchemy import select

from ..contracts.class_ids import CANONICAL_IDS, canonical
from ..contracts.enums import FailCode, Role
from ..contracts.errors import ContractError
from ..contracts.identity import TrustedContext
from ..persistence.models import AuditRecordRow, EnrollmentRow

# ---------------------------------------------------------------------------
# 常量（对外可引用，避免调用方散落字面量）
# ---------------------------------------------------------------------------

#: users.account_status 的合法取值（契约 §4.1）。
ACCOUNT_ACTIVE = "active"
ACCOUNT_DISABLED = "disabled"
ACCOUNT_STATUSES = (ACCOUNT_ACTIVE, ACCOUNT_DISABLED)

#: enrollments.role 的合法取值 —— 注意这是**班级内角色**，不是全局角色。
ENROLLMENT_ROLE_STUDENT = Role.STUDENT.value
ENROLLMENT_ROLE_TEACHER = Role.TEACHER.value
ENROLLMENT_ROLES = (ENROLLMENT_ROLE_STUDENT, ENROLLMENT_ROLE_TEACHER)

#: 审计动作名（CLI 与 resolve 共用；集中定义避免两处写错字）。
ACTION_ADMIN_SCOPE_ALL = "AUTH_ADMIN_SCOPE_ALL"
ACTION_ADMIN_USER_CREATED = "AUTH_ADMIN_USER_CREATED"
ACTION_ADMIN_USER_DISABLED = "AUTH_ADMIN_USER_DISABLED"
ACTION_ADMIN_USER_ENABLED = "AUTH_ADMIN_USER_ENABLED"
ACTION_ADMIN_ROLE_CHANGED = "AUTH_ADMIN_ROLE_CHANGED"
ACTION_ADMIN_CLASS_GRANTED = "AUTH_ADMIN_CLASS_GRANTED"
ACTION_ADMIN_CLASS_REVOKED = "AUTH_ADMIN_CLASS_REVOKED"


# ---------------------------------------------------------------------------
# 用户对象访问（鸭子类型：users ORM 行 / dict / 测试替身）
# ---------------------------------------------------------------------------

def _attr(obj: Any, name: str, default: Any = None) -> Any:
    """读一个属性；支持 ORM 行、dict 与普通对象。

    不用 getattr 默认值直接写，是因为 dict 也需要支持（测试夹具更简洁）。
    """
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def user_id_of(user: Any) -> str:
    return str(_attr(user, "user_id", "") or "")


def tenant_id_of(user: Any) -> str:
    return str(_attr(user, "tenant_id", "") or "")


def role_of(user: Any) -> Role:
    """解析全局角色；未知取值 fail closed（抛 FAIL_AUTHZ，绝不"当学生处理"）。

    注意：这里读的是 **users.role**（全局角色），不是 enrollments.role。
    把班级内角色当全局角色用，会让"C1 的教师自动成为全系统教师"。
    """
    raw = _attr(user, "role", None)
    if isinstance(raw, Role):
        return raw
    text = str(raw or "").strip().lower()
    try:
        return Role(text)
    except ValueError:
        raise ContractError(
            FailCode.FAIL_AUTHZ,
            "user has no valid global role; access denied by default",
            detail={"reason": "unknown_role"},
        ) from None


def account_status_of(user: Any) -> str:
    """账号状态；缺失视为 active，未知取值一律视为 disabled（fail closed）。

    列名以 Agent A 的实际模型为准：`users.status`（见 src/auth/models.py 的
    UserRow，A 还提供了 is_active() 方法与 USER_STATUS_ACTIVE 常量）。
    D-04-IDENTITY-CONTRACT.md §4.1 写的是 `account_status`，两者是同一个
    事实的两个名字；这里同时兼容，优先读实际实现列 status，其次读契约列名。
    二者都在时以 status 为准 —— 那是真正落库并被 validate() 判定的列。

    缺失视为 active 的依据是模型定义的 server_default 'active'；
    但一旦读到一个**不认识的**值（例如手工改库写成 'locked'），
    必须按禁用处理 —— 不认识的状态不能推断成"可用"。
    """
    raw = _attr(user, "status", None)
    if raw is None:
        raw = _attr(user, "account_status", None)
    if raw is None:
        return ACCOUNT_ACTIVE
    text = str(raw).strip().lower()
    if not text:
        return ACCOUNT_ACTIVE
    return text if text in ACCOUNT_STATUSES else ACCOUNT_DISABLED


def is_active_user(user: Any) -> bool:
    """账号是否可用。rbac 层独立表达"禁用"（不依赖 validate 先拦过）。"""
    return account_status_of(user) == ACCOUNT_ACTIVE


def actor_hash(user: Any) -> str:
    """审计用 actor_hash（sha256(user_id)[:12]），与 ctx.user_hash() 同口径。"""
    import hashlib
    return hashlib.sha256(user_id_of(user).encode("utf-8")).hexdigest()[:12]


# ---------------------------------------------------------------------------
# 班级作用域
# ---------------------------------------------------------------------------

def canonical_scope(class_ids: Iterable[str]) -> List[str]:
    """任意班级编号集合 -> canonical 去重列表（确定性排序）。

    排序是为了让"同一个用户的 scope"在两次请求、两个进程里都是同一个值：
    否则 scope 的顺序会随数据库返回顺序漂移，日志与测试断言都不可复现。
    """
    out = {canonical(str(c or "")) for c in class_ids or ()}
    out.discard("")
    return sorted(out)


def enrollments_for(session, user_id: str) -> List[Tuple[str, str]]:
    """该用户的全部班级关系 (canonical_class_id, role)，按班级排序。

    直接读 enrollments —— 它就是班级关系的唯一真相来源（ADR-D04-1）。
    读取时统一过 canonical()：老数据里可能存的是历史别名。
    """
    uid = str(user_id or "")
    if not uid:
        return []
    rows = session.execute(
        select(EnrollmentRow.class_id, EnrollmentRow.role)
        .where(EnrollmentRow.user_id == uid)
        .order_by(EnrollmentRow.class_id)
    ).all()
    out: List[Tuple[str, str]] = []
    seen = set()
    for class_id, role in rows:
        c = canonical(str(class_id or ""))
        r = str(role or "").strip().lower()
        if not c or (c, r) in seen:
            continue
        seen.add((c, r))
        out.append((c, r))
    return out


def _all_class_ids(session) -> List[str]:
    """系统内的全部班级（**仅管理员能力使用**）。

    来源是两个权威集合的并集：
      * src/contracts/class_ids.py 的 CANONICAL_IDS（权威班级表）
      * enrollments 中出现过的班级（可能包含权威表之外的历史编号）

    不做"从 published_tasks 猜班级"这种事：业务表只记录发生过的事，
    不能反过来定义"有哪些班"。空 scope 的 admin 也拿不到任何班，
    这比"猜一个班出来"安全。
    """
    out = set(CANONICAL_IDS)
    rows = session.execute(select(EnrollmentRow.class_id).distinct()).scalars().all()
    for cid in rows:
        c = canonical(str(cid or ""))
        if c:
            out.add(c)
    return sorted(out)


def resolve_class_scope(session, user: Any) -> List[str]:
    """user -> 该身份的班级作用域（canonical，确定性排序）。**唯一的推导点。**

    契约 §7：resolve_class_scope(session, user) -> List[str]。
    user 是 users 表的 ORM 行；本函数**自己查 enrollments**，不接受调用方
    传入 class_ids —— 身份到权限的推导只有一条路径，无法被绕过。

    分支（顺序即安全语义）：
      1. 账号非 active            -> []（禁用立即生效，不看 enrollment）
      2. admin                   -> 全部班级【显式管理员能力，见下】
      3. teacher                 -> enrollments.role='teacher' 的班级
      4. student                 -> enrollments.role='student' 的班级
      5. 其它/非法角色            -> FAIL_AUTHZ（fail closed）
      6. 没有任何匹配的 enrollment -> []（**默认拒绝，绝不是全部**）

    关于 admin 分支（必须显式写明，安全审查会查这一条）
    ---------------------------------------------------
    admin 拿到全部班级**不是**"默认放行"，也不是"没有配置所以给全部"：
    它是管理员这一角色被显式授予的跨班能力。因此：
      * 本函数在返回值上无法区分"管理员"与"被逐个授权的教师"，
        所以审计必须由 build_trusted_context() 在 admin 身份构造时
        写入 ACTION_ADMIN_SCOPE_ALL 行来留痕；
      * 管理员能力**仅限读与账号治理**，业务写操作仍受角色+班级双重校验
        （见 PERMISSION_MATRIX）；不要把 admin 的宽 scope 当成"任意写"。
    """
    if user is None:
        raise ContractError(FailCode.FAIL_AUTHZ, "no user; access denied by default")

    if not is_active_user(user):
        # 铁律 2：禁用即空。这里**先于** role 分支判断，
        # 因此被禁用的 admin 也拿不到全部班级。
        return []

    role = role_of(user)
    uid = user_id_of(user)
    if not uid:
        raise ContractError(
            FailCode.FAIL_AUTHZ, "user has no user_id; access denied by default")

    if role is Role.ADMIN:
        # 显式管理员能力：全部班级（并在 build_trusted_context 里写审计）。
        return _all_class_ids(session)

    if role is Role.TEACHER:
        want = ENROLLMENT_ROLE_TEACHER
    elif role is Role.STUDENT:
        want = ENROLLMENT_ROLE_STUDENT
    else:  # pragma: no cover - Role 枚举已穷尽，保留 fail closed 分支
        raise ContractError(FailCode.FAIL_AUTHZ, "unsupported role; access denied")

    scope = [c for c, r in enrollments_for(session, uid) if r == want]
    # 默认拒绝：没有任何匹配 enrollment -> []。
    return canonical_scope(scope)


def scope_allows(scope: Sequence[str], class_id: str) -> bool:
    """作用域是否覆盖该班（两侧 canonical）。空作用域永远 False。"""
    target = canonical(str(class_id or ""))
    if not target:
        return False
    return any(canonical(str(c)) == target for c in scope or ())


# ---------------------------------------------------------------------------
# user -> TrustedContext（唯一转换点）
# ---------------------------------------------------------------------------

def _now_iso() -> str:
    # W1: 同一语义、同一格式，实现收归 src.shared.timeutil。
    return now_iso_utc()


def build_trusted_context(
    session,
    user: Any,
    trace_id: str,
    request_id: str,
) -> TrustedContext:
    """user -> TrustedContext。**全系统唯一的身份->权限转换点。**

    契约 §7：build_trusted_context(session, user, trace_id, request_id)。

    与 resolve_class_scope 的分工：后者只算班级集合；本函数负责
    "这个人能不能被构造成身份"以及"构造时该留什么审计"。

    三条硬规则：
      1. 账号非 active -> FAIL_AUTHZ。rbac 层**独立**表达禁用，
         不假设调用方已经用 AuthService.validate() 拦过。
      2. trace_id / request_id 必填（TrustedContext.from_session 的要求）；
         缺失会让审计无法对账，因此直接拒绝而不是补随机值 ——
         补随机值会让"这条审计属于哪个请求"永远查不出来。
      3. admin 构造身份时写一条 ACTION_ADMIN_SCOPE_ALL 审计：
         管理员拿到全部班级是显式能力，必须留痕。
         普通教师/学生不写（他们每个请求都会构造身份，写审计会淹没日志，
         且他们的权限来源是可枚举的 enrollments 行，本身就是记录）。
    """
    if user is None:
        raise ContractError(FailCode.FAIL_AUTHZ, "no user; access denied by default")
    if not is_active_user(user):
        raise ContractError(
            FailCode.FAIL_AUTHZ,
            "account is disabled; access denied",
            detail={"reason": "account_disabled"},
        )

    trace = str(trace_id or "").strip()
    request = str(request_id or "").strip()
    if not trace or not request:
        raise ContractError(
            FailCode.FAIL_AUTHZ,
            "trace_id and request_id are required to build a trusted identity",
            detail={"reason": "missing_trace_context"},
        )

    role = role_of(user)
    uid = user_id_of(user)
    tid = tenant_id_of(user)
    if not tid:
        raise ContractError(
            FailCode.FAIL_AUTHZ, "user has no tenant_id; access denied by default")

    scope = resolve_class_scope(session, user)

    if role is Role.ADMIN:
        # 管理员跨班能力的留痕点（见 resolve_class_scope 的 admin 分支说明）。
        session.add(AuditRecordRow(
            record_id=uid,
            operation_id=request,
            actor_hash=actor_hash(user),
            action=ACTION_ADMIN_SCOPE_ALL,
            trace_id=trace,
            created_at=_now_iso(),
        ))
        session.commit()

    return TrustedContext.from_session(
        user_id=uid,
        role=role,
        tenant_id=tid,
        class_scope_ids=scope,
        trace_id=trace,
        request_id=request,
    )


# ---------------------------------------------------------------------------
# 集中式校验（供路由层调用；顺序遵循契约 §5 的第 3、4 步）
# ---------------------------------------------------------------------------

def _deny(message: str, **detail: Any) -> ContractError:
    return ContractError(FailCode.FAIL_AUTHZ, message, detail=detail or None)


def require_role(ctx: TrustedContext, allowed: Iterable[Any]) -> Role:
    """角色必须属于 allowed（Role 或字符串）。越权 -> 403 FAIL_AUTHZ。

    刻意不用 404 / 空结果：**"你不是这个角色"是身份问题，不是资源问题**。
    用 404 掩盖会让人以为"这个接口不存在"，掩盖了真实的权限边界。
    """
    want = {a.value if isinstance(a, Role) else str(a) for a in allowed}
    try:
        current = ctx.role if isinstance(ctx.role, Role) else Role(str(ctx.role))
    except ValueError:
        raise _deny("identity has an invalid role; access denied by default") from None
    if current.value not in want:
        raise _deny("role is not allowed to perform this operation",
                    role=current.value, allowed=sorted(want))
    return current


def require_teacher(ctx: TrustedContext) -> Role:
    """教师或管理员。admin 也走教师视图（与 ctx.is_teacher() 同语义）。"""
    return require_role(ctx, (Role.TEACHER, Role.ADMIN))


def require_admin(ctx: TrustedContext) -> Role:
    """账号治理类操作只允许 admin。"""
    return require_role(ctx, (Role.ADMIN,))


def require_class(ctx: TrustedContext, class_id: str) -> str:
    """班级必须在本身份的 class_scope_ids 内；返回 canonical 班级号。

    判定顺序与 publish._require_teacher_scope / dashboard._scope_ids 一致：
    先角色、后班级（"你不是教师"与"你没这个班"是两件事），
    且跨班一律 403，绝不退化成空列表 —— 退化成空列表会让教师以为
    "这个班没数据"，是一个会误导人的越权表现。
    """
    ensure_teacher(ctx)
    wanted = canonical(str(class_id or ""))
    if not wanted or not ctx.has_class(wanted):
        raise _deny("class_id is not in the identity's class scope",
                    class_id=wanted)
    return wanted


def ensure_teacher(ctx: TrustedContext) -> None:
    """只判角色，不判班级（供先判角色、再逐条判班级的场景）。"""
    if not ctx.is_teacher():
        raise _deny("only a teacher/admin may perform this operation")


# ---------------------------------------------------------------------------
# 权限矩阵（纯函数，可单测；也是报告里那张表的代码来源）
# ---------------------------------------------------------------------------

def _ctx_scope(ctx: TrustedContext) -> Sequence[str]:
    return ctx.class_scope_ids or ()


def can_view_dashboard(ctx: TrustedContext) -> bool:
    """教师工作台：教师/管理员。学生不可见。"""
    return ctx.is_teacher()


def can_read_class_data(ctx: TrustedContext, class_id: str) -> bool:
    """读取某个班的数据 = 该班在作用域内（学生只能读自己班）。"""
    return scope_allows(_ctx_scope(ctx), class_id)


def can_publish_task(ctx: TrustedContext, class_id: str) -> bool:
    """发布教学任务：教师/管理员 且 班级在作用域内。"""
    return ctx.is_teacher() and scope_allows(_ctx_scope(ctx), class_id)


def can_review_task(ctx: TrustedContext, class_id: str) -> bool:
    """核验学生提交：教师/管理员 且 班级在作用域内。

    与 can_publish_task 的判定式相同，但刻意保留为**独立函数**：
    将来若出现"助教可核验但不可发布"的需求，只需改这里，不必改动发布路径。
    """
    return ctx.is_teacher() and scope_allows(_ctx_scope(ctx), class_id)


def can_manage_class(ctx: TrustedContext, class_id: str) -> bool:
    """管理班级（发布/核验/看板等治理动作）：教师/管理员 且 班级在作用域内。

    多教师隔离的落点：教师 A 的 scope 只有 C1 时，C2 返回 False ——
    "同为教师"**不构成**共享权限。管理员则因为 scope 是全部班级而通过，
    这是显式管理员能力（见 resolve_class_scope 的 admin 分支说明）。
    """
    return ctx.is_teacher() and scope_allows(_ctx_scope(ctx), class_id)


def can_read_student_data(
    ctx: TrustedContext, student_id: str, class_id: str
) -> bool:
    """读某个学生的数据。

    两个条件必须同时成立：
      1. 该班在作用域内（否则跨班读取）；
      2. 要么本人是教师/管理员（班级内可见全班），
         要么 student_id == 自己的 user_id（学生只能读自己）。

    **顺序刻意如此**：学生读自己的数据不需要看班级是否在 scope 里吗？
    需要 —— 连一个班都没被授权的学生（例如刚被退课）不应该还能读到自己的
    历史数据；而且要求 class_id 在 scope 内可以防止"用一个万能的 class_id
    把别人的数据读出来"。
    """
    if not scope_allows(_ctx_scope(ctx), class_id):
        return False
    if ctx.is_teacher():
        return True
    return bool(student_id) and str(student_id) == str(ctx.user_id)


def can_manage_accounts(ctx: TrustedContext) -> bool:
    """账号治理（建号/禁用/改角色/授权班级）：仅 admin。"""
    return _role_is(ctx, Role.ADMIN)


def _role_is(ctx: TrustedContext, role: Role) -> bool:
    try:
        current = ctx.role if isinstance(ctx.role, Role) else Role(str(ctx.role))
    except ValueError:
        return False
    return current is role


def can_enroll_student(session, ctx: TrustedContext, student_id: str,
                       class_id: str) -> bool:
    """把学生加进班：教师/管理员 且 该班在作用域内。

    这里刻意**去数据库确认一次**学生的现有归属不构成越权扩散：
    只要求操作者对该班有管理权，学生原本属于哪个班不影响判定
    （转班是合法的），但目标班必须在操作者的作用域内。
    """
    return can_manage_class(ctx, class_id) and bool(str(student_id or "").strip())


def can_read_student_in_class(session, ctx: TrustedContext, student_id: str) -> bool:
    """权威版"能否读该学生数据"：先确认学生在**操作者作用域内的某个班**。

    纯函数版 can_read_student_data() 依赖调用方传入 class_id（可能传错/伪造）；
    本函数自己查 enrollments，因此不信任任何客户端提供的班级号。
    典型用法：路由收到 student_id 时，先解析该学生的真实班级集合，再取交集。
    """
    sid = str(student_id or "").strip()
    if not sid:
        return False
    if not ctx.is_teacher():
        return sid == str(ctx.user_id) and bool(_ctx_scope(ctx))
    classes = {c for c, _r in enrollments_for(session, sid)}
    return any(scope_allows(_ctx_scope(ctx), c) for c in classes)


#: 权限矩阵（报告与测试的直接来源）。键是能力名，值是判定规则说明。
PERMISSION_MATRIX: Dict[str, Dict[str, str]] = {
    "view_dashboard": {
        "student": "deny",
        "teacher": "allow (只看自己授权班的聚合)",
        "admin": "allow (全部班级，显式管理员能力)",
    },
    "read_class_data": {
        "student": "allow 仅限自己所属班",
        "teacher": "allow 仅限 role='teacher' 授权的班",
        "admin": "allow 全部班级",
    },
    "publish_task": {
        "student": "deny",
        "teacher": "allow 仅限授权班",
        "admin": "allow 全部班级",
    },
    "review_task": {
        "student": "deny",
        "teacher": "allow 仅限授权班",
        "admin": "allow 全部班级",
    },
    "manage_class": {
        "student": "deny",
        "teacher": "allow 仅限授权班",
        "admin": "allow 全部班级",
    },
    "read_student_data": {
        "student": "allow 仅限本人（且班级在 scope 内）",
        "teacher": "allow 仅限授权班的学生",
        "admin": "allow 全部",
    },
    "manage_accounts": {
        "student": "deny",
        "teacher": "deny",
        "admin": "allow（CLI 唯一入口）",
    },
}


def describe_permissions() -> Dict[str, Any]:
    """非敏感自描述，供文档/健康检查引用（不含任何身份或凭据）。"""
    return {
        "class_relation_source": "enrollments (role='student'|'teacher'); "
                                 "no teacher_class_memberships table (ADR-D04-1)",
        "global_role_source": "users.role",
        "default_deny": True,
        "disabled_account_scope": "empty (resolved before role branches)",
        "admin_scope": "all classes (explicit administrator capability, audited as "
                       + ACTION_ADMIN_SCOPE_ALL + ")",
        "matrix": PERMISSION_MATRIX,
    }
