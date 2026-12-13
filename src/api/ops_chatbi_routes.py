# -*- coding: utf-8 -*-
"""阶段 3：运营问数 HTTP 入口（只读）。

形态与 src/api/ops_dashboard_routes.py 一致：

    dispatch(method, pathname, query, ctx, body) -> Optional[(status, obj)]
    返回 None 表示「不是我的路由」。

路由
----
    POST /api/teacher/ops/ask        问一句（body: {"question": "..."}）
    GET  /api/teacher/ops/ask?q=...  同上（便于浏览器直接打开验证）

身份与权限
----------
身份只来自 ctx。权限判定**完全**由统计服务负责（跨班 403）。
问数本身不写库；写操作意图在解析层就被拒绝。

状态码：200 正常（含澄清/拒绝，用 kind 区分）/ 400 参数非法 / 403 越权。
"""
from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from src.contracts import IDENTITY_FIELDS, ContractError, FailCode, TrustedContext
from src.tasks.ops_chatbi import OpsChatBI

_PREFIX = "/api/teacher/ops/ask"

#: 问句长度上限。过长的输入多半是误贴，也避免把整段文档当问句解析。
MAX_QUESTION_LEN = 500

HTTP_OK = 200


class OpsChatBIHandlers:
    """一个实例 = 一个统计服务。无状态。"""

    def __init__(self, ops_service):
        self.chatbi = OpsChatBI(ops_service)

    def dispatch(self, method: str, pathname: str, query: Dict[str, Any],
                 ctx: TrustedContext, body: Dict[str, Any]) -> Optional[Tuple[int, Any]]:
        return self._inner(method, pathname, query or {}, ctx, body or {})

    def _inner(self, method: str, pathname: str, query: Dict[str, Any],
               ctx: TrustedContext, body: Dict[str, Any]) -> Optional[Tuple[int, Any]]:
        if pathname.rstrip("/") != _PREFIX:
            return None
        self._reject_identity(body)

        if method == "GET":
            question = str(query.get("q") or "")
        elif method == "POST":
            question = str(body.get("question") or "")
        else:
            return None

        if len(question) > MAX_QUESTION_LEN:
            raise ContractError(
                FailCode.FAIL_SCHEMA,
                "question is too long (max %d characters)" % MAX_QUESTION_LEN,
                detail={"length": len(question)})

        out = self.chatbi.answer(ctx, question)
        return HTTP_OK, out

    @staticmethod
    def _reject_identity(body: Dict[str, Any]) -> None:
        """身份字段只能服务端注入；出现在请求体即 FAIL_SCHEMA。"""
        leaked = sorted(set(body or {}) & set(IDENTITY_FIELDS))
        if leaked:
            raise ContractError(
                FailCode.FAIL_SCHEMA,
                "identity fields are server-injected and cannot appear in a "
                "request body: " + ", ".join(leaked),
                detail={"leaked_identity_fields": leaked})
