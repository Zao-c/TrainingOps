# -*- coding: utf-8 -*-
"""学生任务：领取、进度记录、提交及查询。

返回 None 表示路由不匹配；身份来自 TrustedContext，写操作由服务层校验。
首次写入返回 201，幂等重放及查询返回 200。
"""
from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from src.contracts import (
    IDENTITY_FIELDS, ClaimTaskOutput, ContractError, FailCode, ProgressEventInput,
    StudentProgressOutput, SubmitTaskOutput, TrustedContext, parse_tool_input,
)
from src.tasks.claim import ClaimService
from src.tasks.reader import StudentTaskReader

#: 路径前缀：/api/student/tasks
_PREFIX = "/api/student/tasks"

#: 状态码（与 app.STATUS_BY_FAIL 同源，但这里直接给成功路径的码）。
HTTP_CREATED = 201
HTTP_OK = 200


class StudentTaskHandlers:
    """一个实例 = 一个 sessionmaker。无状态，线程安全（每次调用开新 session）。"""

    def __init__(self, session_factory):
        self.Session = session_factory
        self.claims = ClaimService(session_factory)
        self.reader = StudentTaskReader(session_factory)

    # ------------------------------------------------------------------
    def dispatch(self, method: str, pathname: str, query: Dict[str, Any],
                 ctx: TrustedContext, body: Dict[str, Any]) -> Optional[Tuple[int, Any]]:
        query = query or {}
        body = body or {}
        if not pathname.startswith(_PREFIX):
            return None

        # ---- 列表：GET /api/student/tasks ----
        if method == "GET" and pathname.rstrip("/") == _PREFIX:
            self._reject_identity(body)
            tasks = self.reader.list_tasks(ctx)
            return HTTP_OK, {"ok": True, "tasks": tasks, "count": len(tasks)}

        rest = pathname[len(_PREFIX):].strip("/")
        if not rest:
            return None
        parts = [p for p in rest.split("/") if p]
        task_version_id = parts[0]
        action = parts[1] if len(parts) > 1 else ""
        if len(parts) > 2:
            return None

        # ---- 领取：POST .../{tv}/claim ----
        if method == "POST" and action == "claim":
            self._reject_identity(body)
            op = str(body.get("operation_id") or "")
            out = self.claims.claim(ctx, task_version_id, operation_id=op)
            view = ClaimTaskOutput(**out)
            status = HTTP_CREATED if out.get("created") else HTTP_OK
            return status, {"ok": True, **view.model_dump()}

        # ---- 记录进度事件：POST .../{tv}/progress ----
        if method == "POST" and action == "progress":
            self._reject_identity(body)
            # parse_tool_input：先查身份字段（F11），再把 pydantic 校验错误
            # 统一归一成 FAIL_SCHEMA(400)，避免 ValidationError 冒泡成 500。
            payload = parse_tool_input(ProgressEventInput, body)
            out = self.claims.record_progress(
                ctx, task_version_id, step_no=payload.step_no,
                event=payload.event, note=payload.note,
                operation_id=payload.operation_id)
            status = HTTP_CREATED if out.get("created") else HTTP_OK
            return status, {"ok": True, **out}

        # ---- 提交：POST .../{tv}/submit ----
        if method == "POST" and action == "submit":
            self._reject_identity(body)
            op = str(body.get("operation_id") or "")
            out = self.claims.submit(ctx, task_version_id, operation_id=op)
            view = SubmitTaskOutput(**out)
            status = HTTP_CREATED if out.get("created") else HTTP_OK
            return status, {"ok": True, **view.model_dump()}

        # ---- 查进度：GET .../{tv}/progress ----
        if method == "GET" and action == "progress":
            out = self.reader.get_progress(ctx, task_version_id)
            view = StudentProgressOutput(**out)
            return HTTP_OK, {"ok": True, **view.model_dump()}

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
