# -*- coding: utf-8 -*-
"""阶段 3：运营看板 HTTP 处理器（只读）。

形态与 src/api/teacher_dashboard_routes.py 完全一致：

    dispatch(method, pathname, query, ctx, body) -> Optional[(status, obj)]
    返回 None 表示「不是我的路由」，交回 app.dispatch 继续匹配。

路由
----
    GET /api/teacher/ops/summary?class_id=        三个指标的汇总
    GET /api/teacher/ops/equipment?class_id=      设备使用（预约 vs 使用）
    GET /api/teacher/ops/equipment/usage?...      使用明细（下钻目标）
    GET /api/teacher/ops/equipment/bookings?...   预约明细（下钻目标）
    GET /api/teacher/ops/tasks?class_id=          任务完成（含零分母）
    GET /api/teacher/ops/tickets?class_id=        异常工单

身份规则
--------
身份**只**来自 ctx（由 app.resolve 从 X-Session-Token 构造）。
纯 GET；若客户端在 GET 上塞了身份字段，一律 FAIL_SCHEMA(400)。
班级范围只来自 ctx.class_scope_ids；query 里的 class_id 只能收窄。

状态码：200 / 400 FAIL_SCHEMA / 403 FAIL_AUTHZ。
"""
from __future__ import annotations

from datetime import date
from typing import Any, Dict, Optional, Tuple

from src.contracts import IDENTITY_FIELDS, ContractError, FailCode, TrustedContext
from src.tasks.ops_dashboard import OpsDashboardService

#: 路径前缀：/api/teacher/ops
_PREFIX = "/api/teacher/ops"

HTTP_OK = 200


class OpsDashboardHandlers:
    """一个实例 = (核心库会话, 业务库会话)。无状态，每次调用开新 session。"""

    def __init__(self, core_session, biz_session):
        self.service = OpsDashboardService(core_session, biz_session)

    def dispatch(self, method: str, pathname: str, query: Dict[str, Any],
                 ctx: TrustedContext, body: Dict[str, Any]) -> Optional[Tuple[int, Any]]:
        return self._inner(method, pathname, query or {}, ctx, body or {})

    def _inner(self, method: str, pathname: str, query: Dict[str, Any],
               ctx: TrustedContext, body: Dict[str, Any]) -> Optional[Tuple[int, Any]]:
        if not pathname.startswith(_PREFIX):
            return None
        # 运营视图是纯只读 GET；其它方法交回上层（由上层 404/405），
        # 绝不在这里猜客户端意图。
        if method != "GET":
            return None
        self._reject_identity(body)

        rest = pathname[len(_PREFIX):].strip("/")
        parts = [p for p in rest.split("/") if p]
        if not parts:
            return None
        head = parts[0]
        class_id = _q(query, "class_id")
        date_from = _q(query, "date_from")
        date_to = _q(query, "date_to")

        if head == "summary" and len(parts) == 1:
            return HTTP_OK, self._summary(ctx, class_id)

        if head in {"equipment", "trends"}:
            _validate_dates(date_from, date_to)
        if head == "trends" and len(parts) == 1:
            return HTTP_OK, self.service.equipment_trends(
                ctx, class_id=class_id, date_from=date_from,
                date_to=date_to, equipment_id=_q(query, "equipment_id"))

        if head == "equipment":
            if len(parts) == 1:
                return HTTP_OK, self.service.equipment_usage(
                    ctx, class_id=class_id, date_from=date_from,
                    date_to=date_to, equipment_id=_q(query, "equipment_id"))
            if len(parts) == 2 and parts[1] == "usage":
                return HTTP_OK, self.service.usage_detail(
                    ctx, class_id=class_id, date_from=date_from,
                    date_to=date_to, equipment_id=_q(query, "equipment_id"),
                    limit=_limit(query), offset=_offset(query))
            if len(parts) == 2 and parts[1] == "bookings":
                return HTTP_OK, self.service.booking_detail(
                    ctx, class_id=class_id, date_from=date_from,
                    date_to=date_to, equipment_id=_q(query, "equipment_id"),
                    limit=_limit(query), offset=_offset(query), status=_q(query, "status"))
            return None

        if head == "tasks" and len(parts) == 1:
            return HTTP_OK, self.service.task_completion(
                ctx, class_id=class_id, task_id=_q(query, "task_id"))

        if head == "tickets" and len(parts) == 1:
            return HTTP_OK, self.service.anomaly_tickets(ctx, class_id=class_id)

        return None

    # ------------------------------------------------------------------
    def _summary(self, ctx: TrustedContext, class_id: str) -> Dict[str, Any]:
        """三个指标一屏汇总。

        汇总**不重新计算**，而是复用各指标方法：两个入口给出不同数字，
        是运营看板最典型的错误（也是最先被质疑的那种）。
        """
        eq = self.service.equipment_usage(ctx, class_id=class_id)
        tasks = self.service.task_completion(ctx, class_id=class_id)
        tickets = self.service.anomaly_tickets(ctx, class_id=class_id)
        return {
            "ok": True,
            "contract_version": eq["contract_version"],
            "scope": eq["scope"],
            "cards": [
                {"key": "equipment_usage",
                 "label": "设备使用",
                 "primary": eq["totals"]["usage"],
                 "secondary": {"bookings": eq["totals"]["bookings"],
                                 "usage_booking_start":
                                     eq["totals"]["usage_booking_start"],
                                 "usage_manual_open_lab":
                                     eq["totals"]["usage_manual_open_lab"]},
                 "utilization": eq["utilization"],
                 "drill": eq["drill"]},
                {"key": "task_completion",
                 "label": "任务完成",
                 "primary": tasks["metrics"][0]["numerator"],
                 "secondary": {"denominator":
                                     tasks["metrics"][0]["denominator"],
                                 "rate": tasks["metrics"][0]["rate"],
                                 "zero_denominator_classes":
                                     tasks["zero_denominator_classes"]},
                 "drill": "/api/teacher/ops/tasks"},
                {"key": "anomaly_tickets",
                 "label": "异常工单",
                 "primary": tickets["total"],
                 "secondary": {"repair_tickets":
                                     tickets["repair_tickets"]["count"],
                                 "anomaly_reports":
                                     tickets["anomaly_reports"]["count"]},
                 "drill": "/api/teacher/ops/tickets"},
            ],
        }

    @staticmethod
    def _reject_identity(body: Dict[str, Any]) -> None:
        """身份字段只能服务端注入；出现在请求体即 FAIL_SCHEMA（越权尝试）。"""
        leaked = sorted(set(body or {}) & set(IDENTITY_FIELDS))
        if leaked:
            raise ContractError(
                FailCode.FAIL_SCHEMA,
                "identity fields are server-injected and cannot appear in a "
                "request body: " + ", ".join(leaked),
                detail={"leaked_identity_fields": leaked})


def _q(query: Dict[str, Any], name: str) -> str:
    v = (query or {}).get(name)
    return "" if v is None else str(v)


def _limit(query: Dict[str, Any]) -> int:
    """明细 limit；非法值 -> 400（不静默回退，避免页面以为拿到了全部）。"""
    raw = _q(query, "limit")
    if not raw:
        return 200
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


def _validate_dates(start: str, end: str) -> None:
    try:
        for value in (start, end):
            if value and date.fromisoformat(value).isoformat() != value:
                raise ValueError(value)
        if start and end and start > end:
            raise ValueError("inverted dates")
    except ValueError as exc:
        raise ContractError(FailCode.FAIL_SCHEMA,
                            "Use valid YYYY-MM-DD dates in ascending order") from exc


def _offset(query: Dict[str, Any]) -> int:
    try:
        n = int(_q(query, "offset") or "0")
        if 0 <= n <= 2147483647:
            return n
    except ValueError:
        pass
    raise ContractError(FailCode.FAIL_SCHEMA, "Invalid offset")
