# -*- coding: utf-8 -*-
"""V2-D01-A：教师任务发布的 HTTP 处理器。

形态与 src/api/extended.py / src/api/student_task_routes.py 完全一致：

    dispatch(method, pathname, query, ctx, body) -> Optional[(status, obj)]
    返回 None 表示"不是我的路由"，交回 app.dispatch 继续匹配。

app.py 的接线（Lead 维护，本模块不碰 app.py）：
    self.teacher_tasks = _try_build_handler(
        "src.api.teacher_task_routes", "TeacherTaskHandlers", self.Session)

路由
----
    POST /api/teacher/tasks                        创建草稿
    POST /api/teacher/tasks/{task_id}/publish      发布
    GET  /api/teacher/tasks?class_id=              教师任务列表
    GET  /api/teacher/tasks/{task_id}/completions  完成情况

身份规则（P01-F11）
-----------------
身份**只**来自 ctx（app.resolve 从 X-Session-Token 构造 TrustedContext）。
请求体里出现任何 IDENTITY_FIELDS 都直接 FAIL_SCHEMA(400)：这是越权尝试，
不是普通参数错误。本模块自己实现该检查，不依赖 app.reject_identity，
以便脱离 app.py 独立单测。

状态码
------
    201 首次创建 / 首次发布（created=True）
    200 幂等重放（created=False）、列表、完成情况
    400 FAIL_SCHEMA（身份字段 / 坏 JSON / 字段校验失败）
    403 FAIL_AUTHZ（非教师 / 跨班）
    404 FAIL_NOT_FOUND（task_id 不存在）
    409 FAIL_VERSION_CONFLICT（重复发布）
"""
from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from src.contracts import (
    IDENTITY_FIELDS, ContractError, CreateLessonInput, CreatePlanInput,
    CreateTaskInput, FailCode, PlanDecisionInput, PlanRevisionInput, TaskView,
    TrustedContext, parse_tool_input,
)
from src.tasks.publish import PublishService
from src.teaching.lesson import LessonService
from src.teaching.plan import PlanService

#: 路径前缀：/api/teacher/tasks
_PREFIX = "/api/teacher/tasks"

#: WP01-A：课次路由前缀。/api/teacher/tasks 不是它的前缀，两者互不遮蔽。
_LESSON_PREFIX = "/api/teacher/lessons"

#: WP03-A：方案与教师决定路由前缀（同样与前缀互不遮蔽）。
_PLAN_PREFIX = "/api/teacher/plans"

HTTP_CREATED = 201
HTTP_OK = 200


class TeacherTaskHandlers:
    """一个实例 = 一个 sessionmaker。无状态，每次调用开新 session。"""

    def __init__(self, session_factory, coordinator=None):
        self.Session = session_factory
        # WP03-B：跨域发布协调器由装配层注入（它同时持有 core 与 business 两个
        # 域的入口）。缺省 None 时发布/回执/对账路由明确失败，绝不假装成功。
        self.coordinator = coordinator
        self.service = PublishService(session_factory)
        # WP01-A：课次服务与发布服务共用同一个 sessionmaker，因此两者的写
        # 落在同一个库、同一套身份规则上。
        self.lessons = LessonService(session_factory)
        # WP03-A：方案与教师决定同样落在 core 库，与课次服务共用身份规则。
        self.plans = PlanService(session_factory)

    # ------------------------------------------------------------------
    def dispatch(self, method: str, pathname: str, query: Dict[str, Any],
                 ctx: TrustedContext, body: Dict[str, Any]) -> Optional[Tuple[int, Any]]:
        try:
            return self._inner(method, pathname, query or {}, ctx, body or {})
        except ContractError:
            # 交给 app.dispatch 的 _err() 统一映射状态码（STATUS_BY_FAIL）。
            raise

    def _inner(self, method: str, pathname: str, query: Dict[str, Any],
               ctx: TrustedContext, body: Dict[str, Any]) -> Optional[Tuple[int, Any]]:
        if pathname.startswith(_LESSON_PREFIX):
            return self._lessons(method, pathname, query, ctx, body)
        if pathname.startswith(_PLAN_PREFIX):
            return self._plans(method, pathname, query, ctx, body)
        if not pathname.startswith(_PREFIX):
            return None

        # ---- 创建草稿：POST /api/teacher/tasks ----
        if method == "POST" and pathname.rstrip("/") == _PREFIX:
            self._reject_identity(body)
            payload = parse_tool_input(CreateTaskInput, body)
            op = str(body.get("operation_id") or "")
            out = self.service.create_task(ctx, payload, operation_id=op)
            created = bool(out.pop("created", True))
            view = TaskView(**out)
            status = HTTP_CREATED if created else HTTP_OK
            return status, {"ok": True, "created": created, **view.model_dump()}

        rest = pathname[len(_PREFIX):].strip("/")

        # ---- 列表：GET /api/teacher/tasks?class_id= ----
        # 注意：必须放在 rest 为空的分支**之前**。前缀本身就是列表路由，
        # 去掉前缀后 rest 为空是正常情况，不是"不归我管"。
        if method == "GET" and not rest:
            class_id = str(query.get("class_id") or "")
            tasks = self.service.list_tasks(ctx, class_id)
            return HTTP_OK, {"ok": True, "class_id": class_id,
                             "count": len(tasks), "tasks": tasks}

        if not rest:
            return None
        parts = [p for p in rest.split("/") if p]
        task_id = parts[0]
        action = parts[1] if len(parts) > 1 else ""
        if len(parts) > 2:
            return None

        # ---- 发布：POST /api/teacher/tasks/{task_id}/publish ----
        # body 可选 lesson_id：给了就"发布内容 + 登记课次修订"同一事务完成。
        if method == "POST" and action == "publish":
            self._reject_identity(body)
            op = str(body.get("operation_id") or "")
            lesson_id = self._optional_str(body.get("lesson_id"))
            out = self.service.publish_task(ctx, task_id, operation_id=op,
                                           lesson_id=lesson_id)
            created = bool(out.pop("created", True))
            status = HTTP_CREATED if created else HTTP_OK
            return status, {"ok": True, "created": created, **out}

        # ---- 完成情况：GET /api/teacher/tasks/{task_id}/completions ----
        if method == "GET" and action == "completions":
            out = self.service.completions(ctx, task_id)
            return HTTP_OK, {"ok": True, **out}

        return None

    # ------------------------------------------------------------------
    # WP01-A：课次路由
    # ------------------------------------------------------------------
    def _lessons(self, method: str, pathname: str, query: Dict[str, Any],
                 ctx: TrustedContext, body: Dict[str, Any]) -> Optional[Tuple[int, Any]]:
        """课次与正式修订的路由。

        路由
        ----
            POST /api/teacher/lessons                          新建课次
            GET  /api/teacher/lessons?class_id=                本班课次
            GET  /api/teacher/lessons/{lesson_id}              课次详情
            GET  /api/teacher/lessons/{lesson_id}/revisions    全部修订（v1、v2…）
            POST /api/teacher/lessons/{lesson_id}/publish      发布任务并登记为下一修订
        跨班一律 403；不存在的 lesson_id 先 404 —— 与既有发布路由同一顺序。
        """
        # ---- 新建：POST /api/teacher/lessons ----
        if method == "POST" and pathname.rstrip("/") == _LESSON_PREFIX:
            self._reject_identity(body)
            payload = parse_tool_input(CreateLessonInput, body)
            return HTTP_CREATED, {"ok": True,
                                  **self.lessons.create_lesson(ctx, payload)}

        rest = pathname[len(_LESSON_PREFIX):].strip("/")

        # ---- 列表：GET /api/teacher/lessons?class_id= ----
        if method == "GET" and not rest:
            class_id = str(query.get("class_id") or "")
            rows = self.lessons.list_lessons(ctx, class_id)
            return HTTP_OK, {"ok": True, "class_id": class_id,
                             "count": len(rows), "lessons": rows}

        if not rest:
            return None
        parts = [p for p in rest.split("/") if p]
        lesson_id = parts[0]
        action = parts[1] if len(parts) > 1 else ""
        if len(parts) > 2:
            return None

        # ---- 详情：GET /api/teacher/lessons/{lesson_id} ----
        if method == "GET" and not action:
            return HTTP_OK, {"ok": True,
                             **self.lessons.get_lesson(ctx, lesson_id)}

        # ---- 修订列表：GET /api/teacher/lessons/{lesson_id}/revisions ----
        if method == "GET" and action == "revisions":
            rows = self.lessons.list_revisions(ctx, lesson_id)
            return HTTP_OK, {"ok": True, "lesson_id": lesson_id,
                             "count": len(rows), "revisions": rows}

        # ---- 发布并登记修订：POST /api/teacher/lessons/{lesson_id}/publish ----
        # 只接受已存在的**草稿**任务（task_id）；「发布 + 登记」同一事务。
        if method == "POST" and action == "publish":
            self._reject_identity(body)
            task_id = self._optional_str(body.get("task_id"))
            if not task_id:
                raise ContractError(FailCode.FAIL_SCHEMA,
                                    "task_id is required to publish into a lesson")
            op = str(body.get("operation_id") or "")
            out = self.service.publish_task(ctx, task_id, operation_id=op,
                                           lesson_id=lesson_id)
            created = bool(out.pop("created", True))
            return (HTTP_CREATED if created else HTTP_OK), {"ok": True,
                                                           "created": created, **out}

        return None

    # ------------------------------------------------------------------
    # WP03-A：方案与教师决定路由
    # ------------------------------------------------------------------
    def _plans(self, method: str, pathname: str, query: Dict[str, Any],
               ctx: TrustedContext, body: Dict[str, Any]) -> Optional[Tuple[int, Any]]:
        """方案修订与教师决定的路由。

        路由
        ----
            POST /api/teacher/plans                              新建方案
            GET  /api/teacher/plans/{plan_id}                    方案详情
            GET  /api/teacher/plans/{plan_id}/revisions          全部修订
            POST /api/teacher/plans/{plan_id}/revisions          追加修订
            GET  /api/teacher/plans/{plan_id}/decisions          全部决定
            POST /api/teacher/plans/{plan_id}/decisions          对指定修订下决定

        决定请求必须带 revision_no：服务端不接受「方案最新一版」这种隐含目标，
        否则教师点开页面后 Agent 再追加一版，批准就会落到未被审阅的内容上。
        """
        # ---- 新建：POST /api/teacher/plans ----
        if method == "POST" and pathname.rstrip("/") == _PLAN_PREFIX:
            self._reject_identity(body)
            payload = parse_tool_input(CreatePlanInput, body)
            return HTTP_CREATED, {"ok": True,
                                  **self.plans.create_plan(ctx, payload)}

        rest = pathname[len(_PLAN_PREFIX):].strip("/")
        if not rest:
            return None
        parts = [p for p in rest.split("/") if p]
        plan_id = parts[0]
        action = parts[1] if len(parts) > 1 else ""
        if len(parts) > 2:
            return None

        # ---- 详情：GET /api/teacher/plans/{plan_id} ----
        if method == "GET" and not action:
            return HTTP_OK, {"ok": True, **self.plans.get_plan(ctx, plan_id)}

        # ---- 修订：GET / POST /api/teacher/plans/{plan_id}/revisions ----
        if action == "revisions":
            if method == "GET":
                rows = self.plans.list_revisions(ctx, plan_id)
                return HTTP_OK, {"ok": True, "plan_id": plan_id,
                                 "count": len(rows), "revisions": rows}
            if method == "POST":
                self._reject_identity(body)
                payload = parse_tool_input(PlanRevisionInput, body)
                out = self.plans.append_revision(ctx, plan_id, payload)
                return HTTP_CREATED, {"ok": True, **out}
            return None

        # ---- 决定：GET / POST /api/teacher/plans/{plan_id}/decisions ----
        if action == "decisions":
            if method == "GET":
                rows = self.plans.list_decisions(ctx, plan_id)
                return HTTP_OK, {"ok": True, "plan_id": plan_id,
                                 "count": len(rows), "decisions": rows}
            if method == "POST":
                self._reject_identity(body)
                payload = parse_tool_input(PlanDecisionInput, body)
                out = self.plans.decide(ctx, plan_id, payload)
                return HTTP_CREATED, {"ok": True, **out}
            return None

        # ---- 发布：POST /api/teacher/plans/{plan_id}/publish ----
        # 把已批准的某一修订真正落到两个域。body 必须显式给出 revision_no 与
        # 该决定产生的 decision_id：发布的是"某一次批准"，不是"方案当前状态"。
        if action == "publish" and method == "POST":
            self._reject_identity(body)
            revision_no = body.get("revision_no")
            if not isinstance(revision_no, int):
                raise ContractError(FailCode.FAIL_SCHEMA,
                                    "revision_no is required to publish a plan")
            if self.coordinator is None:
                raise ContractError(FailCode.FAIL_DB,
                                    "cross-domain coordinator is not configured")
            out = self.coordinator.publish_approved_revision(
                ctx, plan_id, revision_no,
                decision_id=str(body.get("decision_id") or ""),
                operation_id=str(body.get("operation_id") or ""))
            return HTTP_CREATED, {"ok": True, **out}

        # ---- 回执：GET /api/teacher/plans/{plan_id}/receipts ----
        if action == "receipts" and method == "GET":
            if self.coordinator is None:
                raise ContractError(FailCode.FAIL_DB,
                                    "cross-domain coordinator is not configured")
            rows = self.coordinator.list_receipts(ctx, plan_id)
            return HTTP_OK, {"ok": True, "plan_id": plan_id,
                             "count": len(rows), "receipts": rows}

        # ---- 补偿：POST /api/teacher/plans/{plan_id}/compensate ----
        # 撤销已发布方案后回收业务占用。显式动作，绝不自动删除。
        if action == "compensate" and method == "POST":
            self._reject_identity(body)
            if self.coordinator is None:
                raise ContractError(FailCode.FAIL_DB,
                                    "cross-domain coordinator is not configured")
            op = str(body.get("operation_id") or "")
            if not op:
                raise ContractError(FailCode.FAIL_SCHEMA,
                                    "operation_id is required to compensate")
            return HTTP_OK, {"ok": True, **self.coordinator.compensate(ctx, op, plan_id=plan_id)}

        # ---- 对账：POST /api/teacher/plans/{plan_id}/reconcile ----
        if action == "reconcile" and method == "POST":
            self._reject_identity(body)
            if self.coordinator is None:
                raise ContractError(FailCode.FAIL_DB,
                                    "cross-domain coordinator is not configured")
            op = str(body.get("operation_id") or "")
            if not op:
                raise ContractError(FailCode.FAIL_SCHEMA,
                                    "operation_id is required to reconcile")
            return HTTP_OK, {"ok": True,
                             **self.coordinator.reconcile(ctx, op, plan_id=plan_id)}

        return None


    # ------------------------------------------------------------------
    @staticmethod
    def _optional_str(value: Any) -> str:
        """把可选的请求字段收敛成去空白字符串（缺省/None -> 空串）。"""
        return str(value or "").strip()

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
