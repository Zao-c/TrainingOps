# -*- coding: utf-8 -*-
"""V2-R22C5-W4-1：身份解析与演示身份表（从 src/api/app.py 原样平移）。

为什么要有这个模块
------------------
改造前，「HTTP 请求 -> TrustedContext」的全部逻辑（含 CSRF 判定、demo 表查询、
真实会话校验、RBAC 推导、401/403 区分）都写在 V2Application.resolve() 里。
它是 app.py 最长的单个方法，且与路由派发完全无关 —— 典型的"应用初始化文件
里塞了业务/安全逻辑"。

本模块把这段逻辑收成一个**独立的、可单独单测的**对象：

    IdentityResolver(auth_mode=..., ...).resolve(headers) -> TrustedContext

边界（刻意保持，不要"顺手优化"）
------------------------------
* **它仍然是全系统唯一的身份产生点。** 平移不是复制：app.py 的
  V2Application.resolve() 现在只做转发，不存在第二份实现。
* CSRF 判定仍然在身份解析内部（见 resolve() 注释）：它判定的是"这个请求的
  凭据路径能不能被接受"，属于认证边界，不属于业务路由。
* 401 = 没有有效凭据 / 403 = 有身份但无权限 的区分方式**没有变**：
  仍然是 detail.unauthenticated 标记 + app._err 映射，不改 STATUS_BY_FAIL。
* fail closed：auth 模块装配不全时绝不回落到 demo 表。

平移证据
--------
本文件的 resolve() 与改造前 app.py::V2Application.resolve() 逐行对应，
仅把 self.xxx 改为构造期注入的字段。行为等价由
tests/unit/test_r22c5_http_equivalence.py 用重构前冻结的 HTTP 观测比对。
"""
from __future__ import annotations

import threading
from typing import Any, Dict, Optional

from src.contracts import ContractError, FailCode, TrustedContext
from src.persistence.seed import SYN
from src.shared.ids import new_business_id
from src.api import http_session as HS

# 演示会话：token -> (user_id, role, class_scope_ids, training_run_id,
# task_version_id, label)。100% 合成，无凭据。服务端保存，客户端只能提交
# token，不能提交身份字段。
DEMO_SESSIONS: Dict[str, Dict[str, Any]] = {
    "demo-student-a": {"user_id": SYN["student_a"], "role": "student",
                       "class_scope_ids": [SYN["class_1"]],
                       "training_run_id": SYN["run_a"], "task_version_id": SYN["task_version"],
                       "label": "学生甲（C1-SYN，本班）"},
    # DELIVERY-01 / D7：C2-SYN 的合法课次改为独立版本 TV-SYN-C2-001。
    # 历史问题：这里曾绑定 "TV-SYN-OTHER-CLASS"，而该 id 同时是负例
    # EV-SYN-WRONG（注释「错误课次，禁止被当前课次命中」）的宿主，语义自相矛盾；
    # 且它在 published_tasks 中并无发布行，导致 C2 的课次绑定问答口径与
    # 工具层 search_lesson_materials（FAIL_NOT_FOUND）分叉。
    # 现在：合法任务 = TV-SYN-C2-001（有发布行），负例 = TV-SYN-OTHER-CLASS（仅测试用）。
    "demo-student-b": {"user_id": SYN["student_b"], "role": "student",
                       "class_scope_ids": [SYN["class_2"]],
                       "training_run_id": SYN["run_b"], "task_version_id": "TV-SYN-C2-001",
                       "label": "学生乙（C2-SYN，跨班）"},
    "demo-teacher-1": {"user_id": SYN["teacher"], "role": "teacher",
                       "class_scope_ids": [SYN["class_1"]],
                       "training_run_id": "", "task_version_id": SYN["task_version"],
                       "label": "负责教师（仅 C1-SYN）"},
    # RAG-AUTHZ-HARDEN-03：唯一一个能看到全库聚合面（stats / authorization）并能
    # 管理课程授权与单文档授权的角色。注意：admin **不是**检索旁路——它的
    # /api/library/search 仍然受 class_scope_ids 约束（见契约 §1.2）。
    "demo-admin-1": {"user_id": "U-SYN-ADMIN", "role": "admin",
                     "class_scope_ids": [SYN["class_1"]],
                     "training_run_id": "", "task_version_id": SYN["task_version"],
                     "label": "管理员（授权管理 + 全库聚合，检索仍受班级约束）"},
}


def auth_health(mode: str) -> Dict[str, Any]:
    """认证姿态的非敏感快照（供 /api/health）。

    刻意**不**调用 src.auth.config.describe_auth()：那个函数会带上
    session_ttl_seconds 等配置项，而 health 是**匿名端点**，暴露得越少越好。
    这里只回答运维真正关心的一个问题："这个部署有没有真实认证？"

    绝不包含：token、密码、密码哈希、限流阈值、锁定窗口。
    """
    try:
        from src.auth import is_production
        prod = is_production()
    except Exception:  # noqa: BLE001 - config 模块缺失不该让 health 500
        prod = False
    return {
        "mode": mode,
        "is_real_authentication": mode == "real",
        "demo_identity_is_insecure": mode == "demo",
        "is_production": prod,
        # 一句话说清风险，防止部署方把 demo 当成"测试环境所以无所谓"。
        "note": ("demo identity: anyone who knows a token string becomes that user; "
                 "local demos only"
                 if mode == "demo"
                 else "real authentication: password login + server-side sessions"),
    }


class IdentityResolver:
    """HTTP 请求头 -> TrustedContext 的**唯一**实现。

    一个实例 = 一个已装配的认证环境。无状态（除线程本地的请求上下文）。
    """

    def __init__(self, *, auth_mode: str,
                 auth_service: Any = None,
                 auth_rbac: Any = None,
                 session_factory: Any = None,
                 demo_sessions: Optional[Dict[str, Dict[str, Any]]] = None,
                 req_context: Optional[threading.local] = None):
        self.auth_mode = auth_mode
        # 演示会话表：**注入同一个对象引用**，不复制。历史测试会就地往
        # app.DEMO_SESSIONS 里塞临时教师（test_d01_teacher_publish.py），
        # 复制一份会让那种注入静默失效。
        self.demo_sessions = DEMO_SESSIONS if demo_sessions is None else demo_sessions
        self.auth_mode_is_demo = (auth_mode == "demo")
        self.auth_mode_is_real = (auth_mode == "real")
        self.auth_service = auth_service
        self.auth_rbac = auth_rbac
        self.Session = session_factory
        # 逐请求 (method, path) 上下文；由装配层每请求写入，threading.local 隔离并发。
        self._req = req_context if req_context is not None else threading.local()

    # ------------------------------------------------------------------
    @staticmethod
    def _is_auth_endpoint(pathname: str) -> bool:
        """登录/登出是认证边界本身，不走 CSRF 前置（登录无 Cookie、登出幂等）。"""
        p = "/" + str(pathname or "").strip("/")
        return p in ("/api/auth/login", "/api/auth/logout")

    @staticmethod
    def _load_user(session, user_id: str):
        """按 user_id 取 users 行；模块缺失或表不存在 -> None（由调用方 fail closed）。"""
        try:
            from src.auth.models import UserRow
        except Exception:  # noqa: BLE001 - 认证模块缺失是"没这个能力"，不是 500
            return None
        try:
            return session.query(UserRow).filter(
                UserRow.user_id == str(user_id)).first()
        except Exception:  # noqa: BLE001 - 表不存在（未迁移）同样 fail closed
            return None

    # ------------------------------------------------------------------
    def resolve(self, headers: Dict[str, str], *,
                record_activity: bool = True) -> TrustedContext:
        """HTTP 请求 -> TrustedContext。**全系统唯一的身份产生点。**

        V2-D04 改造要点（见 docs/specs/D-04-IDENTITY-CONTRACT.md）：

          real 模式（默认）：
              X-Session-Token -> sha256 摘要 -> auth_sessions 行
                -> 校验 存在/未过期/未撤销/账号未禁用
                -> users 行 -> rbac.build_trusted_context()（**唯一授权推导点**）
                -> TrustedContext（类型与改造前完全一致）

          demo 模式（仅显式 V2_AUTH_MODE=demo 且非生产）：
              X-Session-Token -> DEMO_SESSIONS 常量表（保留，供历史测试使用）

        为什么两种模式产出的是**同一个** TrustedContext：
        下游 160 处业务消费点不应该知道、也无权关心身份从哪来。
        换生产者、不换类型 —— 这是"零业务回归"的根本原因。
        """
        # V2-D05 / R-2：浏览器路径只认 HttpOnly Cookie；Header 路径保留给
        # CLI/自动化/旧 E2E。带 Cookie 时**忽略** X-Session-Token，杜绝绕过 CSRF。
        token, is_browser = HS.resolve_browser_token(headers)
        # CSRF 双提交：只有「浏览器 Cookie 路径 + 非安全方法」才要求。
        # login/logout 在 dispatch_unauthenticated 里前置处理，login 天然无
        # Cookie（第一次登录）、logout 幂等且自带 Cookie 清理，均不在此拦截。
        _method = str(getattr(self._req, "method", "") or "").upper()
        _path = str(getattr(self._req, "path", "") or "")
        if (is_browser and _method in HS.UNSAFE_METHODS
                and self.auth_mode_is_real
                and not self._is_auth_endpoint(_path)):
            if not HS.csrf_ok(headers):
                raise ContractError(
                    FailCode.FAIL_AUTHZ,
                    "CSRF token missing or invalid for cookie-authenticated request",
                    detail={"csrf_required": True})

        if self.auth_mode_is_demo:
            # ---- 演示身份（仅本地/CI；生产环境构造期已被闸门拒绝）----
            sess = self.demo_sessions.get(token)
            if sess is None:
                raise ContractError(
                    FailCode.FAIL_AUTHZ,
                    "unknown or missing X-Session-Token (demo auth mode)")
            return TrustedContext.from_session(
                sess["user_id"], sess["role"], SYN["tenant"], sess["class_scope_ids"],
                new_business_id("TRC-"), new_business_id("REQ-"))

        # ---- 真实身份 ----
        #
        # HTTP 语义区分（Agent C 独立验收发现 D-04 之前一律 403，不符合契约）：
        #   401 = **你没有有效凭据**（没登录 / token 无效 / 已过期 / 已撤销）
        #   403 = **你已登录但没有权限**（跨班、非教师）
        # 两者混用会让前端在"该重新登录"时提示"权限不足"，用户只会去找管理员。
        #
        # 实现方式：抛 ContractError 时带 detail.unauthenticated=True，
        # 由 _err() 据此把状态码从 403 改成 401。
        # **不改 STATUS_BY_FAIL 全局映射** —— 那会连带把 D-01/D-03 里
        # "已登录但跨班"的 403 也改成 401，破坏既有 15 项安全矩阵。
        if not token:
            raise ContractError(FailCode.FAIL_AUTHZ,
                                "missing X-Session-Token; please log in",
                                detail={"unauthenticated": True})
        if self.auth_service is None or self.auth_rbac is None:
            # 装配不完整时**必须** fail closed，绝不能回落到 demo 表。
            # 这是最容易写错的一行：一旦在这里"自动降级"，整个认证就形同虚设。
            raise ContractError(
                FailCode.FAIL_AUTHZ,
                "authentication is not available (auth modules failed to load); "
                "refusing to fall back to demo identity")

        # validate() 内部做四件事：会话存在 / 未过期 / 未撤销 / 账号仍 active。
        # 失败一律返回 None（不区分原因），避免把"会话过期"与"账号被禁"的差异
        # 泄露给客户端；真正的原因只进审计。
        principal = (self.auth_service.validate(token) if record_activity else
                     self.auth_service.validate(token, record_activity=False))
        if principal is None:
            raise ContractError(FailCode.FAIL_AUTHZ,
                                "invalid or expired session; please log in again",
                                detail={"unauthenticated": True})

        # 身份 -> 权限：只调用 RBAC 的唯一推导点（ADR-D04-8）。
        # 注意这里**不**使用 principal.class_scope_ids —— 那份是按 enrollments
        # 全表读出来的展示值，授权必须由 rbac 按 role 重新推导。
        with self.Session() as s:
            user = self._load_user(s, principal.user_id)
            if user is None:
                raise ContractError(FailCode.FAIL_AUTHZ,
                                    "session references a user that no longer exists")
            try:
                return self.auth_rbac.build_trusted_context(
                    s, user,
                    new_business_id("TRC-"),
                    new_business_id("REQ-"))
            except ContractError:
                raise
            except Exception as exc:  # noqa: BLE001
                # 授权推导自身出错时必须 fail closed，绝不"出错了就当没权限"以外的
                # 任何选择（更不能当有权限）。
                raise ContractError(
                    FailCode.FAIL_AUTHZ,
                    "authorization derivation failed; access denied: "
                    + type(exc).__name__)
