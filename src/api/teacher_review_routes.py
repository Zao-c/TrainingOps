# -*- coding: utf-8 -*-
"""教师核验：批量提交、记录列表及单条详情。

批量处理返回逐项结果；业务身份及权限由 TrustedContext 和服务层校验。
返回 None 表示路由不匹配。
"""
from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from src.contracts import IDENTITY_FIELDS, ContractError, FailCode, TrustedContext
from src.tasks.review import ReviewService

#: 路径前缀：/api/teacher/reviews
_PREFIX = "/api/teacher/reviews"

HTTP_OK = 200


class TeacherReviewHandlers:
    """一个实例 = 一个 sessionmaker。无状态，每次调用开新 session。"""

    def __init__(self, session_factory):
        self.Session = session_factory
        self.service = ReviewService(session_factory)

    # ------------------------------------------------------------------
    def dispatch(self, method: str, pathname: str, query: Dict[str, Any],
                 ctx: TrustedContext, body: Dict[str, Any]) -> Optional[Tuple[int, Any]]:
        query = query or {}
        body = body or {}
        if not pathname.startswith(_PREFIX):
            return None

        rest = pathname[len(_PREFIX):].strip("/")
        parts = [p for p in rest.split("/") if p]

        # ---- 批量核验：POST /api/teacher/reviews/batch ----
        # 必须先于「rest 为空 = 列表」分支之外的其它判断，但 batch 是具名动作，
        # 只有一段路径且等于 'batch' 时才命中。
        if method == "POST" and len(parts) == 1 and parts[0] == "batch":
            self._reject_identity(body)
            out = self.service.submit_batch(
                ctx, body.get("items"), operation_id=str(body.get("operation_id") or ""))
            return HTTP_OK, {"ok": True, **out}

        # ---- 列表：GET /api/teacher/reviews?class_id=&task_id=&status=&claim_id= ----
        # 注意：必须放在 rest 为空的分支**之前**判断为空，因为前缀本身就是
        # 列表路由，去掉前缀后 rest 为空是正常情况，不是「不归我管」。
        if method == "GET" and not parts:
            self._reject_identity(body)
            rows = self.service.list_reviews(
                ctx,
                class_id=str(query.get("class_id") or ""),
                task_id=str(query.get("task_id") or ""),
                status=str(query.get("status") or ""),
                claim_id=str(query.get("claim_id") or ""),
            )
            return HTTP_OK, {"ok": True, "count": len(rows), "reviews": rows}

        # ---- 单条审核结果：GET /api/teacher/reviews/{claim_id} ----
        # 路径段必须 URL 解码：与看板的 /tasks/{task_id}、/students/{user_hash}
        # 保持同一口径（D-03-C 独立审查 C-SEC-2）。当前 claim_id 只含字母数字，
        # 但"现在不触发"不等于"将来不触发"；一旦某个 id 带 %2F 或空格，
        # 不解码就会查不到记录并误报 404。
        if method == "GET" and len(parts) == 1:
            self._reject_identity(body)
            return HTTP_OK, {"ok": True,
                             "review": self.service.get_review(ctx, _unquote(parts[0]))}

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


def _unquote(segment: str) -> str:
    """URL 解码一个路径段（%2D 之类）；失败时原样返回。

    与 teacher_dashboard_routes._unquote 同一口径：两个 handler 都在路径里取
    业务 id，解码行为必须一致，否则同一个 id 在两个接口下会查出不同结果。
    """
    try:
        from urllib.parse import unquote
        return unquote(str(segment or ""))
    except Exception:  # noqa: BLE001
        return str(segment or "")

