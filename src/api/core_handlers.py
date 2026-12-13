# -*- coding: utf-8 -*-
"""V2-R22C5-W4-1：核心 API 处理函数（从 src/api/app.py 原样平移）。

形态与全仓既有 handler **完全一致**（见 src/api/teacher_task_routes.py 头注释）：

    dispatch(method, pathname, query, ctx, body) -> Optional[(status, headers, bytes)]
    返回 None 表示"不是我的路由"，交回 app.py 的统一派发继续匹配。

本模块承接的 8 条路由（改造前是 app.py::_dispatch_inner 里的 if/elif 链尾段）：

    GET  /api/session              会话信息 + 身份脱敏快照 + demo token 清单
    GET  /api/trace               最近脱敏 Trace（limit 可调）
    GET  /api/lesson              今日任务（只读工具 get_lesson_task）
    GET  /api/progress            训练进度（只读工具 get_training_progress）
    GET  /api/materials           课次资料（只读工具 search_lesson_materials）
    GET  /api/my/records          学生自己的「困难 -> 教师反馈」闭环视图
    GET  /api/teacher/difficulties 教师困难看板（含核验状态，只读）
    POST /api/agent/turn          LangGraph Agent 一轮对话（含人工确认/恢复）

为什么是这 8 条（W4 的"低风险先拆"理由）
----------------------------------------
它们都是**精确字符串匹配**的叶子路由：不参与任何前缀/通配竞争，匹配结果
只取决于 (method, pathname) 是否全等。因此把它们从 if/elif 链里挪走，
匹配顺序不可能改变 —— 与 /api/lesson 那种前缀关系不同。

顺序约束（重要）
----------------
这 8 条在改造后仍然排在**所有既有 handler 之后**、404 之前，顺序与改造前一致：
    auth_routes -> library -> extended -> teacher_tasks/student_tasks/
    teacher_dashboard/teacher_reviews -> 【本模块 8 条】-> 404
因为前缀 handler 一律"先到先得"，把它们放在叶子路由之前才和改造前等价。

依赖注入（不碰业务契约）
------------------------
StateReader / AgentTurnService 都由 app.py 构造并注入。本模块只负责
"这一段 HTTP 语义"，业务调用（工具 dispatch、Agent 图、RAG 服务）仍走
改造前同一批对象，签名与返回值未变。所有兼容入口（app._agent_turn 等）
在 app.py 上保留，转发到这里的同一个实现。
"""
from __future__ import annotations

from typing import Any, Callable, Dict, Optional, Tuple

#: 本模块承接的路由（顺序即匹配顺序，全部为全等匹配的叶子路由）。
ROUTES: Tuple[Tuple[str, str], ...] = (
    ("GET", "/api/session"),
    ("GET", "/api/trace"),
    ("GET", "/api/lesson"),
    ("GET", "/api/progress"),
    ("GET", "/api/materials"),
    ("GET", "/api/my/records"),
    ("GET", "/api/teacher/difficulties"),
    ("POST", "/api/agent/turn"),
)

#: 认领方式：全等匹配（区别于前缀 handler 的 startswith）。
MATCH_EXACT = "exact"


class CoreHandlers:
    """8 条核心叶子路由。一个实例 = 一套已装配的依赖。"""

    def __init__(self, *, state_reader, agent_turn, json_response: Callable,
                 auth_mode: str, auth_mode_is_demo: bool, auth_mode_is_real: bool,
                 demo_sessions: Dict[str, Dict[str, Any]]):
        self.state = state_reader          # CurrentState（_run_id / _task_version / ...）
        self.agent = agent_turn            # AgentTurnService（_agent_turn 的实现）
        self._json = json_response         # 与 app._json 同一个实现，不复制序列化口径
        self.auth_mode = auth_mode
        self.auth_mode_is_demo = auth_mode_is_demo
        self.auth_mode_is_real = auth_mode_is_real
        # 同一个 dict 对象引用（就地注入的演示会话必须可见）。
        self.demo_sessions = demo_sessions

    # ------------------------------------------------------------------
    def dispatch(self, method: str, pathname: str, query: Dict[str, Any],
                 ctx: Any, body: Dict[str, Any]):
        """返回三元组（含 headers）或 None。

        与 extended/library 等既有 handler 的二元组返回不同：本模块直接在
        响应层产出 headers，因为改造前这几条路由就是调 app._json() 直接返回的，
        保持三元组能避免"再包一层"造成的字节差异。
        """
        if (method, pathname) == ("GET", "/api/session"):
            return self._session(ctx)
        if (method, pathname) == ("GET", "/api/trace"):
            return self._json(200, {"ok": True, "events": self.state.recent_trace(
                int(query.get("limit") or 10))})
        if (method, pathname) == ("GET", "/api/lesson"):
            return self.state.readonly(ctx, "get_lesson_task", {})
        if (method, pathname) == ("GET", "/api/progress"):
            return self.state.readonly(ctx, "get_training_progress", {
                "training_run_id": self.state.run_id(ctx)})
        if (method, pathname) == ("GET", "/api/materials"):
            return self.state.readonly(ctx, "search_lesson_materials", {
                "task_version_id": self.state.task_version(ctx),
                "query": str(query.get("q") or "轨迹规划"),
                "top_k": min(max(int(query.get("top_k") or 3), 1), 10)})
        if (method, pathname) == ("GET", "/api/my/records"):
            return self.state.student_feedback(ctx)
        if (method, pathname) == ("GET", "/api/teacher/difficulties"):
            return self.state.teacher_difficulties(ctx, query.get("class_id") or "")
        if (method, pathname) == ("POST", "/api/agent/turn"):
            response = self.agent.turn(ctx, body)
            if "lesson_id" in body:
                response[1]["Cache-Control"] = "private, no-store"
            return response
        return None

    # ------------------------------------------------------------------
    def _session(self, ctx: Any):
        # V2-D04 / R6：**真实模式下绝不返回 demo token 清单**。
        # 改造前这个字段恒存，等于把"所有可用的身份凭据"直接交给
        # 任何已登录用户（甚至连未登录者的会话选择器也在用它）。
        # 现在：demo 模式才给（那是本地演示页的会话选择器需要），
        # real 模式返回空列表 + 明确提示去登录。
        if self.auth_mode_is_demo:
            _tokens = [{"token": k, "label": v["label"]}
                       for k, v in self.demo_sessions.items()]
        else:
            _tokens = []
        return self._json(200, {
            "ok": True,
            "identity": ctx.masked(),
            "auth_mode": self.auth_mode,
            "demo_tokens": _tokens,
            "login_endpoint": ("/api/auth/login"
                               if self.auth_mode_is_real else None),
        })
