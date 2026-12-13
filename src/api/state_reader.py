# -*- coding: utf-8 -*-
"""V2-R22C5-W4-1：当前身份的业务上下文解析（从 src/api/app.py 原样平移）。

这里只回答三个"当前是谁在做什么"的问题，外加两个只读视图：

    run_id(ctx)              当前正在进行的 TrainingRun
    task_version(ctx)        当前正在做的课次任务版本（注入 AgentState 的唯一来源）
    readonly(ctx, tool, p)   只读工具调用（HTTP 200 + 数据）
    student_feedback(ctx)    学生「困难 -> 教师反馈」闭环视图
    teacher_difficulties(ctx, class_id) 教师困难看板

为什么单独成模块
----------------
改造前这三段逻辑（_run_id / _task_version / _student_feedback / _teacher_difficulties）
夹在 V2Application 的 HTTP 方法之间，但它们其实是**业务上下文解析**：
优先读真实领取记录、回退演示会话表。把它们抽出来以后：
  * app.py 不再既管 HTTP 又管"当前 run 从哪来"；
  * 这两条回退链可以被独立单测（不需要起 HTTP）。

硬约束（平移，不改语义）
------------------------
1. **优先级不变**：真实领取记录 -> 演示会话表 -> SYN 兜底。既有 11 步 E2E 与
   大量历史测试依赖这条回退，任何"顺手改进"都是回归。
2. **读失败一律回退而不是抛错**：这是展示用解析，不该让页面 500。
   注意 fail-closed 由下游发布闸门/工具层负责，这里不承担授权判断。
3. dispatch(..., called_by_model=True) 的参数保持不变（工具契约冻结）。
"""
from __future__ import annotations

from typing import Any, Dict

from src.contracts import ContractError, FailCode, TrustedContext
from src.contracts.trace import read_tail_lines
from src.persistence import TrainingRepository
from src.persistence.seed import SYN
from src.tools import dispatch
from src.tools.runtime import ToolRuntime


class CurrentState:
    """当前身份的 run / task_version 解析 + 两个只读业务视图。"""

    def __init__(self, *, session_factory, trace_sink, trace_path: str,
                 demo_sessions: Dict[str, Any], extended, json_response):
        self.Session = session_factory
        self.trace = trace_sink
        # 与 V2Application.trace_path 是**同一个值**（recent_trace 直接读文件）。
        self.trace_path = trace_path
        # 同一个 dict 对象引用（就地注入的演示会话必须可见）。
        self.demo_sessions = demo_sessions
        # 集成层实例：教师核验行的只读查询走这里（business 库）。
        self.extended = extended
        self._json = json_response

    # ------------------------------------------------------------------
    def run_id(self, ctx: TrustedContext) -> str:
        """当前身份「正在进行」的 TrainingRun。

        V2-D01：学生领取任务会产生一个**新的** TrainingRun，与演示会话表里
        预置的 TR-SYN-A/TR-SYN-B 不是同一个。如果这里仍写死演示表，
        就会出现「领取拿到 TR-NEW，点看进度却读到 TR-SYN-A」——同一页面
        两个数字互相矛盾（Agent C 实测确认）。

        优先级（顺序即契约）：
          1. 真实领取记录：按 (user_id) 取最新一条 task_claims 的
             training_run_id —— 这是学生当前真正在做的那次训练；
          2. 未领取/历史会话：回退 DEMO_SESSIONS 的种子 run，保持既有行为
             逐字节不变（既有测试与 11 步 E2E 全部依赖这条回退）；
          3. 最后兜底 SYN["run_a"]。

        读失败一律回退到演示表而不是抛错：这是展示用的「当前 run」解析，
        不该因为一次可选查询失败而让整个页面 500。
        """
        try:
            from src.persistence.models import TaskClaimRow
            with self.Session() as s:
                row = s.query(TaskClaimRow).filter(
                    TaskClaimRow.user_id == ctx.user_id
                ).order_by(TaskClaimRow.id.desc()).first()
                if row is not None and row.training_run_id:
                    return str(row.training_run_id)
        except Exception:
            pass  # 回退到演示会话表，绝不因为该查询失败而打断页面
        for s in self.demo_sessions.values():
            if s["user_id"] == ctx.user_id:
                return s["training_run_id"] or SYN["run_a"]
        return SYN["run_a"]

    def task_version(self, ctx: TrustedContext) -> str:
        """当前身份「正在做」的课次任务版本（注入 AgentState 的唯一来源）。

        V2-D02 / L1：这行原来是纯硬编码映射（demo-student-a 恒为 TV-SYN-001），
        于是无论教师刚发布了什么新任务，学生问 AI 时检索的永远是那个旧版本。
        L1（发布表与 RAG 注册表不同源）因此**被完全掩盖**：只要注入的
        task_version 不变，就永远走不到「新任务不在注册表」的分支。

        这与 D-01 的 _run_id 是同一类缺陷，修法也一致 —— 优先级即契约：
          1. 学生真实领取的任务：按 user_id 取 task_claims 最新一条的
             task_version_id —— 这才是他此刻在做的那次训练；
          2. 未领取/历史会话：回退 DEMO_SESSIONS 的种子任务版本，保持既有
             行为逐字节不变（既有测试与 11 步 E2E 全部依赖这条回退）；
          3. 最后兜底 SYN["task_version"]。

        读失败一律回退而非抛错：这是「当前任务」解析，不该因为一次可选查询
        失败就让整个问答 500。注意 fail-closed 由下游发布闸门负责，这里只是
        解析「问的是哪个课次」，不承担授权判断。
        """
        try:
            from src.persistence.models import TaskClaimRow
            with self.Session() as s:
                row = s.query(TaskClaimRow).filter(
                    TaskClaimRow.user_id == ctx.user_id
                ).order_by(TaskClaimRow.id.desc()).first()
                if row is not None and row.task_version_id:
                    return str(row.task_version_id)
        except Exception:
            pass  # 回退到演示会话表，绝不因为该查询失败而打断问答

        # ---- TA-13（独立验收 P2）：未领取时按**本班当前课次**取版本 ----
        # 此前未领取会直接退回种子版本 TV-SYN-001，于是：
        #   GET /api/lesson    -> 新发布的课次（走 get_lesson_task）
        #   GET /api/materials -> 种子版本（走本函数）
        # 同一个学生、同一时刻拿到两个不同版本，材料接口返回旧课次的资料。
        # 现在在回退之前先问一次"本班当前正式版本"，与 /api/lesson 同源。
        #
        # 为什么仍保留后面的回退：历史会话与演示身份没有课次时，
        # 既有 11 步 E2E 与相关测试依赖种子版本这一行为，必须逐字节不变。
        try:
            from src.persistence.repository import TrainingRepository
            current = TrainingRepository(self.Session).current_task_version(ctx)
            if current:
                return str(current)
        except Exception:
            pass

        for s in self.demo_sessions.values():
            if s["user_id"] == ctx.user_id:
                return s["task_version_id"]
        return SYN["task_version"]

    # ------------------------------------------------------------------
    def runtime(self, ctx: TrustedContext) -> ToolRuntime:
        return ToolRuntime(ctx=ctx, repo=TrainingRepository(self.Session), trace=self.trace)

    def readonly(self, ctx: TrustedContext, tool: str, payload: Dict[str, Any]):
        runtime = self.runtime(ctx)
        data = dispatch(runtime, tool, payload, called_by_model=True)
        return self._json(200, {"ok": True, "tool": tool, "data": data})

    # ------------------------------------------------------------------
    def teacher_difficulties(self, ctx: TrustedContext, class_id: str):
        if not ctx.is_teacher():
            raise ContractError(FailCode.FAIL_AUTHZ,
                                "only a teacher/admin may use the teacher difficulty view")
        cid = class_id or (list(ctx.class_scope_ids)[0] if ctx.class_scope_ids else "")
        rows = self.runtime(ctx).repo.list_difficulties_for_teacher(ctx, cid)
        # Round-9 req.3: 教师视图必须能一眼看到「这条困难是否已有教师核验」。
        # 批量只读查询（一次 SELECT IN），且**只读**：绝不改写 records[*].status，
        # 学生自报的状态永远是 student_reported（F09）。查不到核验行时保持 None
        # （不是伪造一个 verified=False 的假行）。
        try:
            vmap = self.extended.verification.verifications_by_record_ids(
                [str(r.get("record_id") or "") for r in rows])
        except Exception:  # 读失败不能把「不知道」说成「没核验」
            vmap = {}
            verify_readable = False
        else:
            verify_readable = True
        verified_count = 0
        for r in rows:
            v = vmap.get(str(r.get("record_id") or ""))
            r["teacher_verification"] = ({"verdict": v.get("verdict"),
                                          "comment": v.get("comment"),
                                          "verification_id": v.get("verification_id")}
                                         if v else None)
            r["has_teacher_verification"] = bool(v)
            if v and v.get("verdict") == "teacher_verified":
                verified_count += 1
        return self._json(200, {"ok": True, "class_id": cid, "count": len(rows),
                                "verified_count": verified_count,
                                "verification_readable": verify_readable,
                                "records": rows,
                                "note": "student_reported 不等于 teacher_verified；核验需教师显式写入。"
                                        "has_teacher_verification 只是「另有教师核验行」，"
                                        "不改变 records[*].status。"})

    def student_feedback(self, ctx: TrustedContext):
        """Round-9 req.3: 学生自己的「困难记录 → 教师反馈」闭环视图。

        run_id 完全由服务端按会话映射得到（run_id），页面不能指定别人的
        TrainingRun；读取仍走 repository.get_training_progress，它的 owner/
        teacher 校验照旧会拦住越权。教师核验是**独立事实**：这里只读出来展示，
        绝不把学生自报的 student_reported 改写成已核验（F09）。
        """
        run_id = self.run_id(ctx)
        out = dispatch(self.runtime(ctx), "get_training_progress",
                       {"training_run_id": run_id}, called_by_model=True)
        items = list(out.get("unresolved_difficulties") or [])
        ids = [str(i.get("record_id") or "") for i in items]
        try:
            vmap = self.extended.verification.verifications_by_record_ids(ids)
            readable = True
        except Exception:
            vmap = {}
            readable = False
        rows = []
        for i in items:
            rid = str(i.get("record_id") or "")
            v = vmap.get(rid)
            rows.append({
                "record_id": rid,
                "summary": i.get("summary"),
                "status": i.get("status"),          # 恒为 student_reported（F09）
                "operation_id": i.get("operation_id"),
                "teacher_feedback": ({
                    "verdict": v.get("verdict"),
                    "comment": v.get("comment"),
                } if v else None),
            })
        return self._json(200, {
            "ok": True, "training_run_id": run_id,
            "count": len(rows),
            "verified_count": sum(1 for r in rows
                                  if (r["teacher_feedback"] or {}).get("verdict") == "teacher_verified"),
            "feedback_readable": readable,
            "records": rows,
            "note": "学生自报状态永远是 student_reported；teacher_feedback 是教师另行写入的"
                    "独立核验事实，不会把你的自报升级成已核验。",
        })

    # ------------------------------------------------------------------
    def recent_trace(self, limit: int = 10):
        """最近的追踪事件（从文件尾倒序分块读取，TO-03 / PERF-03）。

        旧实现 open(...).readlines() 后再切 [-limit:]：只为取末 10 条，却把整份
        5 万行 JSONL（约 11.2 MB）读进内存。现在交给 contracts.trace.read_tail_lines
        按块 seek 到文件尾反向读，内存占用只与 limit 有关、与文件大小无关。

        返回结构与语义逐字节不变：仍是 list[dict]，从旧到新，limit 钳在 [1, 100]，
        文件缺失/空文件/损坏行一律降级为空列表或跳过该行，绝不 500。
        """
        return read_tail_lines(self.trace_path, limit)
