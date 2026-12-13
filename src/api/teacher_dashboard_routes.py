# -*- coding: utf-8 -*-
"""V2-D03-A：教师工作台看板的 HTTP 处理器。

形态与 src/api/teacher_task_routes.py / student_task_routes.py 完全一致：

    dispatch(method, pathname, query, ctx, body) -> Optional[(status, obj)]
    返回 None 表示"不是我的路由"，交回 app.dispatch 继续匹配。

app.py 的接线（Lead 维护，本模块绝不碰 app.py）：
    self.teacher_dashboard = _try_build_handler(
        "src.api.teacher_dashboard_routes", "TeacherDashboardHandlers", self.Session)
    # dispatch 里与 teacher_tasks / student_tasks 并排：
    for _h in (self.teacher_tasks, self.teacher_dashboard, self.student_tasks):
        ...

路由（严格对应 docs/specs/D-03-DASHBOARD-CONTRACT.md §4）
--------------------------------------------------------
    GET /api/teacher/dashboard/classes                       授权班级列表 + 每班概况
    GET /api/teacher/dashboard/tasks?class_id=               任务列表 + 每任务指标
    GET /api/teacher/dashboard/tasks/{task_id}               单任务明细
    GET /api/teacher/dashboard/pending?class_id=             待核验训练记录
    GET /api/teacher/dashboard/students/{user_hash}?class_id= 学生个人进度与历史

通用筛选：class_id / task_id / status / date_from / date_to。

身份规则（P01-F11 / 契约 §1）
----------------------------
身份**只**来自 ctx（app.resolve 从 X-Session-Token 构造 TrustedContext）。
本路由是纯 GET，没有请求体；但即使客户端在 GET 上传了 body，只要出现任何
IDENTITY_FIELDS 也一律 FAIL_SCHEMA(400) —— 那是越权尝试，不是参数错误。
不依赖 app.reject_identity，以便本模块可脱离 app.py 独立单测。

状态码
------
    200 正常
    400 FAIL_SCHEMA（身份字段 / 非法 status / 非法日期）
    403 FAIL_AUTHZ（非教师 / 跨班 class_id / 跨班任务）
    404 FAIL_NOT_FOUND（task_id 或 user_hash 在作用域内不存在）
"""
from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from src.contracts import (
    IDENTITY_FIELDS, ContractError, FailCode, TrustedContext,
)
from src.tasks.teacher_dashboard import (
    PENDING_DEFAULT_LIMIT, TeacherDashboardService,
)

#: 路径前缀：/api/teacher/dashboard
_PREFIX = "/api/teacher/dashboard"

HTTP_OK = 200


class TeacherDashboardHandlers:
    """一个实例 = 一个 sessionmaker。无状态，每次调用开新 session。"""

    def __init__(self, session_factory):
        self.Session = session_factory
        self.service = TeacherDashboardService(session_factory)

    # ------------------------------------------------------------------
    def dispatch(self, method: str, pathname: str, query: Dict[str, Any],
                 ctx: TrustedContext, body: Dict[str, Any]) -> Optional[Tuple[int, Any]]:
        return self._inner(method, pathname, query or {}, ctx, body or {})

    def _inner(self, method: str, pathname: str, query: Dict[str, Any],
               ctx: TrustedContext, body: Dict[str, Any]) -> Optional[Tuple[int, Any]]:
        if not pathname.startswith(_PREFIX):
            return None

        # 看板全是只读 GET。其它方法落到本前缀一律交回上层（由上层 404 / 405），
        # 绝不在这里"猜测"客户端意图。
        if method != "GET":
            return None

        # P01-F11：GET 也可能被塞请求体；出现身份字段即 FAIL_SCHEMA。
        self._reject_identity(body)

        rest = pathname[len(_PREFIX):].strip("/")

        # ---- /classes ----
        if not rest or rest == "classes":
            if not rest:
                return None
            return HTTP_OK, self.service.classes(ctx)

        parts = [p for p in rest.split("/") if p]
        head = parts[0]

        # ---- /tasks 与 /tasks/{task_id} ----
        if head == "tasks":
            if len(parts) > 2:
                return None
            class_id = _q(query, "class_id")
            if len(parts) == 1:
                return HTTP_OK, self.service.tasks(
                    ctx, class_id=class_id,
                    task_id=_q(query, "task_id"),
                    status=_q(query, "status"),
                    date_from=_q(query, "date_from"),
                    date_to=_q(query, "date_to"))
            # /tasks/{task_id}：路径段需要 URL 解码（task_id 可能带特殊字符）。
            task_id = _unquote(parts[1])
            return HTTP_OK, self.service.task_detail(ctx, task_id,
                                                     class_id=class_id)

        # ---- /pending ----
        if head == "pending" and len(parts) == 1:
            return HTTP_OK, self.service.pending(
                ctx, class_id=_q(query, "class_id"),
                task_id=_q(query, "task_id"),
                date_from=_q(query, "date_from"),
                date_to=_q(query, "date_to"),
                limit=_limit(query))

        # ---- /students/{user_hash} ----
        if head == "students" and len(parts) == 2:
            return HTTP_OK, self.service.student(
                ctx, _unquote(parts[1]), class_id=_q(query, "class_id"))

        return None

    # ------------------------------------------------------------------
    @staticmethod
    def _reject_identity(body: Dict[str, Any]) -> None:
        """P01-F11：身份字段只能服务端注入，出现在请求体即 FAIL_SCHEMA。"""
        leaked = sorted(set(body or {}) & set(IDENTITY_FIELDS))
        if leaked:
            raise ContractError(
                FailCode.FAIL_SCHEMA,
                "identity fields are server-injected and cannot appear in a request body: "
                + ", ".join(leaked),
                detail={"leaked_identity_fields": leaked,
                        "also": FailCode.FAIL_AUTHZ.value})


# ---------------------------------------------------------------------------
# query 取值工具
# ---------------------------------------------------------------------------
def _q(query: Dict[str, Any], name: str) -> str:
    """取一个 query 字符串值；缺失返回空串。

    app.dispatch 已经用 parse_qs 取了第一值，这里只需防御 None。
    """
    v = (query or {}).get(name)
    return "" if v is None else str(v)


def _limit(query: Dict[str, Any]) -> int:
    """待核验列表的 limit；非法值 -> 400（不静默回退，避免页面以为拿到了全部）。"""
    raw = _q(query, "limit")
    if not raw:
        return PENDING_DEFAULT_LIMIT
    try:
        n = int(raw)
    except (TypeError, ValueError):
        raise ContractError(FailCode.FAIL_SCHEMA,
                            "limit must be a positive integer",
                            detail={"limit": raw})
    if n < 1 or n > 1000:
        raise ContractError(FailCode.FAIL_SCHEMA,
                            "limit must be between 1 and 1000",
                            detail={"limit": raw})
    return n


def _unquote(segment: str) -> str:
    """URL 解码一个路径段（%2D 之类）；失败时原样返回。"""
    try:
        from urllib.parse import unquote
        return unquote(str(segment or ""))
    except Exception:  # noqa: BLE001
        return str(segment or "")
