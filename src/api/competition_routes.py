# -*- coding: utf-8 -*-
"""T1-C：结构化赛规巡检的 HTTP 处理器（POST /api/competition/inspect）。

形态与 src/api/student_task_routes.py 完全一致，Lead 只需在 app.py 里加两行接线：
    comp = self.competition.dispatch(method, pathname, query, ctx, body)
    if comp is not None: return _json(comp[0], comp[1])

职责边界（刻意保持很薄）
-----------------------
本模块**不做任何评分判断**：入参形状校验、身份字段拦截交给 dispatch 入口，
评分逻辑全部在 src.teaching.competition_inspector.CompetitionInspector。
这样评分规则改动（改 JSON）完全不需要动 HTTP 层，HTTP 层也不会长出第二条
权限判断路径。

为什么需要 session_factory
-------------------------
巡检本身是纯计算、不读库，但契约要求 handler 统一用 session_factory 装配，
且将来把巡检结果落库（提案→确认→审计）时需要它。因此 __init__ 收下并保存，
当前只作为依赖注入点，不在这里开事务——避免"读接口偷偷写库"的副作用。

错误码
------
400 FAIL_SCHEMA：身份字段泄漏 / body 不是对象 / 缺 grade_id、class_id
403 FAIL_AUTHZ：跨班（由 require_class 抛出，这里不吞）
ContractError 一律原样抛出，状态码映射归 app._err 统一负责。
"""
from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from src.contracts import IDENTITY_FIELDS, ContractError, FailCode, TrustedContext
from src.teaching.competition_inspector import CompetitionInspector

#: 路径前缀：/api/competition
_PREFIX = "/api/competition"

HTTP_OK = 200


class CompetitionHandlers(object):
    """一个实例 = 一个 session_factory。无状态，可并发调用。"""

    def __init__(self, session_factory) -> None:
        self.Session = session_factory
        # 细则在构造期加载一次并缓存；细则文件损坏会在这里就抛出 FAIL_DB，
        # 而不是等到学生提交时才炸——启动即失败比运行期失败便宜得多。
        self.inspector = CompetitionInspector()

    # ------------------------------------------------------------------
    def dispatch(self, method: str, pathname: str, query: Dict[str, Any],
                 ctx: TrustedContext, body: Dict[str, Any]) -> Optional[Tuple[int, Any]]:
        if not str(pathname or "").startswith(_PREFIX):
            return None
        path = str(pathname).rstrip("/")
        if path != _PREFIX + "/inspect":
            # /api/competition 下的其它路径不属于本模块，交回上层继续匹配。
            return None
        if method != "POST":
            # 路径对了但方法不对：不属于"别人的路由"，给 405 更利于前端排障。
            return 405, {"ok": False, "error": {"fail_code": FailCode.FAIL_SCHEMA.value,
                                                "message": "only POST is allowed on " + path}}

        payload = body if isinstance(body, dict) else {}
        self._reject_identity(payload)
        report = self.inspector.inspect(ctx, payload)
        return HTTP_OK, report

    # ------------------------------------------------------------------
    @staticmethod
    def _reject_identity(body: Dict[str, Any]) -> None:
        """顶层身份字段拦截。

        引擎内部还会做一次递归检查（身份字段可能藏在 params 里），这里保留顶层
        检查是为了让 HTTP 层独立可测，且错误信息能直接指向请求体而不是嵌套路径。
        """
        leaked = sorted(set(body or {}) & set(IDENTITY_FIELDS))
        if leaked:
            raise ContractError(
                FailCode.FAIL_SCHEMA,
                "identity fields are server-injected and cannot appear in a request body: "
                + ", ".join(leaked),
                detail={"leaked_identity_fields": leaked,
                        "also": FailCode.FAIL_AUTHZ.value},
            )
