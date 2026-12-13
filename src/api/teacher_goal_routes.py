# -*- coding: utf-8 -*-
"""WP04/WP05 的**正式 HTTP 入口**。

为什么这个模块必须存在
--------------------
WP04 的教师目标图与 WP05 的四类事实最初只有服务层模块和测试构造，
`/main` 与 `/teacher` 页面走不到它们——「能从文档执行」这条验收
因此不成立。没有 HTTP 入口，演示只能靠测试脚本，那不是产品。

路由（前缀互不遮蔽）：

    POST /api/teacher/goal/clarify      解析原句，返回歧义问题或确定输入
    POST /api/teacher/goal/verify       只读查证：课次 / 材料 / 资源档期
    POST /api/teacher/goal/propose      给出具体提案（含冲突替代），不写库
    POST /api/teacher/goal/approve      教师显式批准 -> 走 WP03 落库
    GET  /api/facts                     四类事实并列读回
    POST /api/facts/usage/close         结束一条设备使用记录

身份规则（与其它 handler 一致）：身份只来自 TrustedContext；
请求体出现 IDENTITY_FIELDS 一律 FAIL_SCHEMA。
"""
from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from src.contracts import (
    IDENTITY_FIELDS, ContractError, FailCode, TrustedContext, parse_tool_input,
)
from src.teacher_goal_inputs import (
    ApproveGoalInput, ClarifyGoalInput, ProposeGoalInput, VerifyGoalInput,
)

#: 路径前缀：教师目标图
_GOAL_PREFIX = "/api/teacher/goal"
#: 路径前缀：四类事实读回
_FACTS_PREFIX = "/api/facts"

HTTP_OK = 200
HTTP_CREATED = 201


class TeacherGoalHandlers:
    """教师目标图 + 事实读回的 HTTP 适配层。

    这一层只做三件事：路由匹配、身份检查、把服务层结果原样返回。
    **不含任何业务判定**——判定全部在 TeacherGoalGraph / StudentFactsService 里，
    因此页面看到的行为与测试断言的行为是同一份代码。
    """

    def __init__(self, session_factory, goal_graph, facts_service) -> None:
        self.Session = session_factory
        self.goal = goal_graph
        self.facts = facts_service

    def dispatch(self, method: str, pathname: str, query: Dict[str, Any],
                 ctx: TrustedContext, body: Dict[str, Any]) -> Optional[Tuple[int, Any]]:
        if pathname.startswith(_GOAL_PREFIX):
            return self._goal(method, pathname, query, ctx, body or {})
        if pathname.startswith(_FACTS_PREFIX):
            return self._facts(method, pathname, query, ctx, body or {})
        return None

    # ------------------------------------------------------------------
    def _goal(self, method: str, pathname: str, query: Dict[str, Any],
              ctx: TrustedContext, body: Dict[str, Any]):
        if method != "POST":
            return None
        self._reject_identity(body)
        rest = pathname[len(_GOAL_PREFIX):].strip("/")
        if not rest:
            return None

        if rest == "clarify":
            payload = parse_tool_input(ClarifyGoalInput, body)
            out = self.goal.clarify(
                ctx, payload.utterance, class_id=payload.class_id,
                lesson_id=payload.lesson_id, start=payload.start,
                end=payload.end, date_text=payload.date_text)
            return HTTP_OK, {"ok": True, **out}

        if rest == "verify":
            payload = parse_tool_input(VerifyGoalInput, body)
            out = self.goal.verify(
                ctx, payload.class_id, payload.lesson_id,
                payload.date, payload.start, payload.end)
            return HTTP_OK, {"ok": True, **out}

        if rest == "propose":
            payload = parse_tool_input(ProposeGoalInput, body)
            out = self.goal.propose(
                ctx, payload.class_id, payload.lesson_id,
                payload.date, payload.start, payload.end,
                purpose=payload.purpose,
                task_version_id=payload.task_version_id)
            return HTTP_OK, {"ok": True, **out}

        if rest == "approve":
            payload = parse_tool_input(ApproveGoalInput, body)
            out = self.goal.approve_and_publish(
                ctx, payload.plan_id, payload.revision_no,
                decision=payload.decision,
                decision_id=payload.decision_id,
                operation_id=payload.operation_id)
            status = HTTP_CREATED if out.get("committed") else HTTP_OK
            return status, {"ok": True, **out}

        return None

    # ------------------------------------------------------------------
    def _facts(self, method: str, pathname: str, query: Dict[str, Any],
               ctx: TrustedContext, body: Dict[str, Any]):
        rest = pathname[len(_FACTS_PREFIX):].strip("/")

        # ---- 读回：GET /api/facts ----
        if method == "GET" and not rest:
            tv = str(query.get("task_version_id") or "")
            if not tv:
                raise ContractError(FailCode.FAIL_SCHEMA,
                                    "task_version_id is required")
            out = self.facts.collect(
                ctx, tv,
                training_run_id=str(query.get("training_run_id") or ""),
                booking_id=str(query.get("booking_id") or ""),
                student_user_id=str(query.get("student_user_id") or ""))
            return HTTP_OK, {"ok": True, **out}

        # ---- 结束使用：POST /api/facts/usage/close ----
        if method == "POST" and rest == "usage/close":
            self._reject_identity(body)
            usage_id = str(body.get("usage_id") or "")
            if not usage_id:
                raise ContractError(FailCode.FAIL_SCHEMA, "usage_id is required")
            out = self.facts.close_usage(ctx, usage_id)
            return HTTP_OK, {"ok": True, **out}

        return None

    @staticmethod
    def _reject_identity(body: Dict[str, Any]) -> None:
        leaked = sorted(set(body or {}) & set(IDENTITY_FIELDS))
        if leaked:
            raise ContractError(
                FailCode.FAIL_SCHEMA,
                "identity fields are server-injected: " + ", ".join(leaked),
                detail={"leaked_identity_fields": leaked})
