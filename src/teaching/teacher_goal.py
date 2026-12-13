# -*- coding: utf-8 -*-
"""WP04：教师目标图 —— 从一句教学安排到**受控提案**。

业务问题
--------
教师说的是「下周二班安排机器人搬运训练，检查可用工作站、准备安全操作材料，
出现资源冲突时提出替代安排，确认后发布」。这一句话里有四类东西：

  1. **相对时间**（「下周二班」）——必须先落到具体日期，否则后面全是猜；
  2. **歧义**（「班」可能指班级，也可能指课次序号）——有歧义就要问，不能替教师选；
  3. **只读事实**（课次、授权材料、资源档期、维修封锁）——只能查，不能改；
  4. **一个需要人确认的动作**（发布正式版本 + 预约）——绝不自动执行。

本模块只做前三件，并把第四件整理成**一条具体方案修订**交给教师批准。
真正的写入仍然走 WP03 的 PlanService + PlanPublishCoordinator，本模块
不直接写任何业务表。

为什么不是 LangGraph 图
------------------------
教师这一步的输入是**一次性的会话目标**（一句话 + 几个澄清答案），
不需要跨轮 checkpoint 恢复，也不需要 interrupt 中断恢复——教师批准
本身就是一次显式 HTTP 动作（POST decisions + POST publish）。
引入图只会把「谁决定日期」这件事藏进状态机里，反而更难审查。
因此这里用**确定性流程**：每个阶段一个方法，输出可被测试逐条断言。
学生端那套 14 节点图（interrupt + checkpoint）保持不动，回归继续跑。

边界
----
模型（若配置）只能：解析相对日期、判断有没有歧义、给候选替代。
日期解析失败或歧义未消解时，本模块返回澄清问题，**不猜**。
所有资源可用性判定复用 `ResourceTreeService.check_availability`，
材料授权复用服务端 `MaterialScope`，两者都不接受客户端参数。
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import select

from src.contracts import ContractError, FailCode, TrustedContext
from src.business.resource_tree import ResourceTreeService
from src.teaching.lesson import LessonService

# ---------------------------------------------------------------------------
# 演示时钟（固定时区 + 可注入的今天）
# ---------------------------------------------------------------------------
#: 演示时区。任务单要求「固定演示时钟及对应时区」。
DEFAULT_TIMEZONE = "Asia/Shanghai"

#: 中文星期 -> weekday()（周一是 0）。
_WEEKDAYS = {
    "一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6,
}


class DemoClock:
    """固定时区的演示时钟。``today`` 可注入，因此测试完全可重复。

    为什么不直接用 datetime.now()：
      两者都会让「下周二」在周日和周一给出不同答案，测试因此无法断言。
    演示时钟把「今天是哪天」变成一个显式输入。
    """

    def __init__(self, today: Optional[str] = None,
                 timezone_name: str = DEFAULT_TIMEZONE) -> None:
        self.timezone_name = timezone_name
        if today:
            self._today = datetime.strptime(str(today)[:10], "%Y-%m-%d").date()
        else:
            self._today = datetime.now().date()

    @property
    def today(self) -> date:
        return self._today

    def describe(self) -> Dict[str, Any]:
        """给页面与 Trace 用的时钟姿态（可审查）。"""
        return {"today": self._today.isoformat(),
                "weekday": self._today.isoweekday(),
                "timezone": self.timezone_name}


# ---------------------------------------------------------------------------
# 阶段 0：解析「下周二班」这类相对时间表达式
# ---------------------------------------------------------------------------
class AmbiguityError(ContractError):
    """输入有歧义，必须由教师澄清。携带结构化的待澄清项。"""

    def __init__(self, message: str, questions: List[Dict[str, Any]]):
        super().__init__(FailCode.FAIL_SCHEMA, message,
                         detail={"reason_code": "needs_clarification",
                                "questions": questions})
        self.questions = questions


def resolve_relative_date(text: str, clock: DemoClock) -> Optional[Dict[str, Any]]:
    """把「下周二」「周三」「明天」解析成具体日期；解析不了返回 None。

    只处理**能确定**的写法。含糊的一律返回 None，由调用方转成澄清问题：
    猜错日期会让整条安排落在错的一天，而这在后面无法自动发现。
    """
    if not text:
        return None
    raw = str(text)
    today = clock.today

    if "今天" in raw:
        target, label = today, "今天"
    elif "明天" in raw:
        target, label = today + timedelta(days=1), "明天"
    elif "后天" in raw:
        target, label = today + timedelta(days=2), "后天"
    else:
        m = re.search(r"(下下|下|本|这)?\s*(?:周|星期|礼拜)\s*([一二三四五六日天])", raw)
        if not m:
            return None
        prefix, day_char = m.group(1) or "", m.group(2)
        weekday = _WEEKDAYS.get(day_char)
        if weekday is None:
            return None
        # 本周的周一（今天所在周的周一）
        monday = today - timedelta(days=today.weekday())
        if prefix in ("下", "下下"):
            weeks = 2 if prefix == "下下" else 1
            target = monday + timedelta(weeks=weeks, days=weekday)
            label = ("下下" if weeks == 2 else "下") + "周" + day_char
        elif prefix in ("本", "这"):
            target = monday + timedelta(days=weekday)
            label = "本周" + day_char
        else:
            # 只说「周三」：取**最近一个未来的**周三（含今天）。
            target = monday + timedelta(days=weekday)
            if target < today:
                target = target + timedelta(weeks=1)
            label = "周" + day_char

    return {"date": target.isoformat(), "label": label,
            "source_text": raw,
            "resolved_by": "demo_clock",
            "timezone": clock.timezone_name}


# ---------------------------------------------------------------------------
# 教师目标图的四个阶段
# ---------------------------------------------------------------------------
class TeacherGoalGraph:
    """一句话 -> 澄清 -> 只读查证 -> 具体提案（含冲突替代）。

    刻意**不**包含写入：本类没有任何 create_booking / publish_task_version 调用。
    写入只能由教师对提案下 approve 后，经 WP03 协调层执行。
    """

    def __init__(self, session_factory, resource_tree: ResourceTreeService,
                 lessons: LessonService,
                 material_scope_resolver=None,
                 clock: Optional[DemoClock] = None,
                 coordinator=None) -> None:
        self.Session = session_factory
        self.resource_tree = resource_tree
        self.lessons = lessons
        #: 服务端装配的授权解析器（签名只有 ctx）。缺省时视为「无授权材料」。
        self.material_scope_resolver = material_scope_resolver
        self.clock = clock or DemoClock()
        #: WP03 协调层。**只有**它能把批准变成正式写入；本类从不自己写表。
        self.coordinator = coordinator

    # ---- 阶段 1：澄清 ----
    def clarify(self, ctx: TrustedContext, utterance: str,
                class_id: str = "", lesson_id: str = "",
                start: str = "", end: str = "",
                date_text: str = "") -> Dict[str, Any]:
        """先把一句话拆成「确定的」和「需要问的」两堆。

        只问**必须问**的：日期解析不出来、班级没给、课次没给、时段没给。
        其余（材料数量、工作站偏好）都可以由只读查证自动补齐，不该打扰教师。
        """
        resolved = resolve_relative_date(date_text or utterance, self.clock)
        questions: List[Dict[str, Any]] = []

        target_date = (resolved or {}).get("date", "")
        if not target_date:
            questions.append({
                "field": "date",
                "question": "请指定上课日期（例如「2026-12-01」或「下周二」）。",
                "options": []})

        scope = list(ctx.class_scope_ids or [])
        picked_class = class_id or (scope[0] if len(scope) == 1 else "")
        if not picked_class:
            questions.append({
                "field": "class_id",
                "question": "请选择目标班级。",
                "options": scope})

        if not lesson_id:
            questions.append({
                "field": "lesson_id",
                "question": "请指定要安排的课次。",
                "options": []})

        if not start or not end:
            questions.append({
                "field": "time_range",
                "question": "请指定训练时段（例如 08:00–10:00）。",
                "options": []})

        return {
            "stage": "clarify",
            "utterance": utterance,
            "clock": self.clock.describe(),
            "resolved_date": resolved or {},
            "class_id": picked_class,
            "lesson_id": lesson_id,
            "time_range": {"start": start, "end": end} if start and end else {},
            "needs_clarification": bool(questions),
            "questions": questions,
            "note": ("有歧义就先问，不替教师选。" if questions
                     else "输入已足够，可以进入只读查证。"),
        }

    # ---- 阶段 2：只读查证 ----
    def verify(self, ctx: TrustedContext, class_id: str, lesson_id: str,
               target_date: str, start: str, end: str,
               candidate_resources: Optional[List[str]] = None,
               max_candidates: int = 3) -> Dict[str, Any]:
        """只读查证：课次、授权材料、资源可用性、维修封锁。

        任何一步都**不写库**。查不到就如实报「查不到」并给出下一步，
        不编造「应该可以」。
        """
        out: Dict[str, Any] = {"stage": "verify", "wrote_anything": False,
                               "date": target_date, "class_id": class_id,
                               "lesson_id": lesson_id,
                               "time_range": {"start": start, "end": end}}

        # 1) 课次：必须存在且在本班作用域内（跨班由 LessonService 拒绝）。
        try:
            lesson = self.lessons.get_lesson(ctx, lesson_id)
            out["lesson"] = {"lesson_id": lesson["lesson_id"],
                             "lesson_title": lesson.get("lesson_title", ""),
                             "class_id": lesson.get("class_id", ""),
                             "current_task_version_id":
                                 lesson.get("current_task_version_id", "")}
        except ContractError as exc:
            out["lesson"] = {"error": exc.fail_code.value, "message": exc.message}
            out["blocked"] = True
            out["reason_code"] = "lesson_unavailable"
            out["blocked_reason"] = "lesson_unavailable"
            out["message"] = "课次不存在或不在你的授权范围内。"
            return out

        if str(lesson.get("class_id", "")) != str(class_id):
            out["blocked"] = True
            out["reason_code"] = "lesson_class_mismatch"
            out["blocked_reason"] = "lesson_class_mismatch"
            out["message"] = "该课次不属于所选班级，不能安排。"
            return out

        # 2) 授权材料：服务端解析，客户端没有任何参数可以放宽范围。
        materials: Dict[str, Any] = {"count": 0, "sample": [], "available": False}
        if self.material_scope_resolver is not None:
            try:
                scope = self.material_scope_resolver(ctx)
                courses = sorted(getattr(scope, "course_codes", set()) or [])
                docs = sorted(getattr(scope, "doc_ids", set()) or [])
                materials = {"count": len(docs) + len(courses),
                             "course_codes": courses[:10],
                             "doc_count": len(docs),
                             "available": bool(courses or docs)}
            except Exception as exc:  # noqa: BLE001 - 授权解析失败必须 fail closed
                materials = {"count": 0, "sample": [], "available": False,
                             "error": type(exc).__name__}
        out["materials"] = materials

        # 3) 资源：先列本班资源树，再逐个判可用性。
        # 注意：资源树节点是**教师显式动作**创建的（create_node），合成种子只
        # 灌了设备台账。因此这里必须接受「树为空、但有设备」的部署形态，
        # 否则在未建树的库上永远查不到候选——那不是"没有资源"，是"还没建拓扑"。
        nodes = self.resource_tree.list_nodes(ctx, class_id)
        equipment = [n["node_id"] for n in nodes if n.get("kind") == "equipment"]
        if not equipment:
            equipment = self._equipment_of_class(class_id)
        #: 只把这些资源当作候选；未指定时取本班全部设备。
        pool = list(candidate_resources) if candidate_resources else equipment
        out["resource_tree_size"] = len(nodes)
        out["resource_source"] = "tree" if any(
            n.get("kind") == "equipment" for n in nodes) else "equipment_table"
        out["candidate_count"] = len(pool)

        available: List[Dict[str, Any]] = []
        unavailable: List[Dict[str, Any]] = []
        for resource_id in pool:
            verdict = self.resource_tree.check_availability(
                ctx, resource_id, target_date, start, end)
            if verdict.get("available"):
                available.append({"resource_id": resource_id, "verdict": verdict})
            else:
                unavailable.append({"resource_id": resource_id,
                                    "reason": verdict.get("reason", ""),
                                    "verdict": verdict})
        out["available_resources"] = available[:max_candidates]
        out["unavailable_resources"] = unavailable[:max_candidates]
        out["available_count"] = len(available)
        out["unavailable_count"] = len(unavailable)

        if available:
            out["blocked"] = False
            out["reason_code"] = "available"
        elif unavailable:
            # 有候选但全不可用：这是**冲突**，需要给替代。
            out["blocked"] = True
            out["reason_code"] = "all_candidates_blocked"
            out["blocked_detail"] = unavailable[0]["verdict"]
        else:
            out["blocked"] = True
            out["reason_code"] = "no_resource_in_class"
            out["message"] = "本班没有可预约的资源节点。"
        return out

    def _equipment_of_class(self, class_id: str) -> List[str]:
        """回落：直接读设备台账里的本班设备。

        为什么需要这条回落：资源树是**可选的**组织层（房间/工位/设备），
        而设备台账是必有的基础事实。未建树时按台账枚举，才是"这个班有哪些
        设备"的正确答案；返回空列表会让人误以为班级没有设备。
        """
        from src.business.models import EquipmentRow
        from src.contracts.class_ids import canonical
        cid = canonical(class_id)
        with self.resource_tree.Session() as s:
            rows = s.execute(select(EquipmentRow)).scalars().all()
        return [r.equipment_id for r in rows if canonical(r.class_id) == cid]

    # ---- 阶段 3：给出具体提案（含冲突替代）----
    def propose(self, ctx: TrustedContext, class_id: str, lesson_id: str,
                target_date: str, start: str, end: str,
                purpose: str = "机器人搬运训练",
                task_version_id: str = "",
                max_alternatives: int = 3) -> Dict[str, Any]:
        """把查证结果整理成**一条可批准的修订**，冲突时附有限条替代。

        替代必须是**可解释的**：为什么换这个资源、换到哪个时段，
        都来自查证结果，不是模型编的。候选数量有上限（默认 3），
        并且必须写清终止原因。
        """
        facts = self.verify(ctx, class_id, lesson_id, target_date, start, end)
        out: Dict[str, Any] = {"stage": "propose", "facts": facts,
                               "wrote_anything": False}

        if facts.get("blocked") and facts.get("reason_code") != "all_candidates_blocked":
            # 不是冲突类问题（课次缺失/跨班/无资源）：没有可提出的方案。
            # 终止原因**原样透传** facts 的 reason_code，不再折叠成 "blocked"——
            # 调用方与测试都要能分辨「课次不存在」和「跨班」是两回事。
            out["proposal"] = None
            out["terminated"] = True
            out["termination_reason"] = facts.get("reason_code", "blocked")
            out["message"] = facts.get("message", "查证未通过，无法给出方案。")
            return out

        alternatives: List[Dict[str, Any]] = []
        chosen: Optional[Dict[str, Any]] = None

        if not facts.get("blocked"):
            first = facts["available_resources"][0]
            chosen = {"resource_id": first["resource_id"],
                      "date": target_date, "start": start, "end": end,
                      "why": "该资源在该时段可用（服务端判定 available）。"}
        else:
            # 冲突：给出替代。先试同资源的其它时段，再试其它空闲资源。
            for alt in self._alternatives(ctx, class_id, target_date, start, end,
                                          max_alternatives):
                alternatives.append(alt)
            if alternatives:
                chosen = alternatives[0]["hold"]
                out["alternatives"] = alternatives

        if chosen is None:
            out["proposal"] = None
            out["terminated"] = True
            out["termination_reason"] = "no_alternative_found"
            out["message"] = ("该时段所有候选资源都被占用或检修，"
                              "且没有可解释的替代时段。请人工改期或增配资源。")
            return out

        out["proposal"] = {
            "lesson_id": lesson_id,
            "class_id": class_id,
            "task_version_id": task_version_id,
            "summary": purpose,
            "holds": [chosen],
            "evidence_refs": [e for e in [
                "resource_availability:" + chosen["resource_id"],
                "lesson:" + lesson_id,
            ] if e],
        }
        out["terminated"] = False
        out["requires_teacher_approval"] = True
        out["write_boundary"] = ("本提案未写任何业务表；教师批准后才由 WP03 协调层落库。")
        return out

    def _alternatives(self, ctx: TrustedContext, class_id: str,
                      target_date: str, start: str, end: str,
                      limit: int) -> List[Dict[str, Any]]:
        """冲突时给出**有限条**可解释替代。

        顺序：先换时段（同资源），再换资源（同时段）。每条都带依据。
        达到上限即停止，并说明「候选已达上限」，而不是无穷列举。
        """
        out: List[Dict[str, Any]] = []
        nodes = self.resource_tree.list_nodes(ctx, class_id)
        resources = [n["node_id"] for n in nodes if n.get("kind") == "equipment"]

        # 1) 同资源换时段
        for alt_start, alt_end in self._shifted_ranges(start, end):
            for resource_id in resources[:1]:
                verdict = self.resource_tree.check_availability(
                    ctx, resource_id, target_date, alt_start, alt_end)
                if verdict.get("available"):
                    out.append({
                        "kind": "shift_time",
                        "why": ("原时段被占用，该资源在 %s–%s 可用。"
                                % (alt_start, alt_end)),
                        "hold": {"resource_id": resource_id, "date": target_date,
                                 "start": alt_start, "end": alt_end,
                                 "why": "同资源改时段，服务端判定 available。"}})
                    if len(out) >= limit:
                        return out

        # 2) 同时段换资源
        for resource_id in resources:
            verdict = self.resource_tree.check_availability(
                ctx, resource_id, target_date, start, end)
            if verdict.get("available"):
                out.append({
                    "kind": "switch_resource",
                    "why": "原资源不可用，%s 在该时段可用。" % resource_id,
                    "hold": {"resource_id": resource_id, "date": target_date,
                             "start": start, "end": end,
                             "why": "换资源保时段，服务端判定 available。"}})
                if len(out) >= limit:
                    return out
        return out

    @staticmethod
    def _shifted_ranges(start: str, end: str) -> List[Tuple[str, str]]:
        """候选时段：原时段之后顺延，最多 3 个（有限且可预期）。"""
        try:
            sh, sm = [int(x) for x in str(start).split(":")[:2]]
            eh, em = [int(x) for x in str(end).split(":")[:2]]
        except (ValueError, IndexError):
            return []
        length = (eh * 60 + em) - (sh * 60 + sm)
        if length <= 0:
            return []
        out: List[Tuple[str, str]] = []
        cursor = sh * 60 + sm
        for _ in range(3):
            cursor += length
            if cursor + length > 22 * 60:
                break
            out.append(("%02d:%02d" % (cursor // 60, cursor % 60),
                        "%02d:%02d" % ((cursor + length) // 60,
                                       (cursor + length) % 60)))
        return out


    # ---- 阶段 4：教师显式批准 -> 走 WP03 落库（唯一写入入口）----
    def approve_and_publish(self, ctx: TrustedContext, plan_id: str,
                            revision_no: int, decision: str = "approve",
                            decision_id: str = "",
                            operation_id: str = "") -> Dict[str, Any]:
        """把「教师批准」交给 WP03 协调层，本类不直接写任何表。

        为什么单独一个方法：
          批准动作的**权限与事务边界**属于 PlanService/PlanPublishCoordinator，
          教师图不该重复实现一遍。这里只做顺序编排与结果归一，
          因此拒绝/改案/越班等边界全部由既有服务判定。

        返回里明确区分三种结果，调用方不能把 partial 当成成功：
          * approved_and_committed：两域都读回，正式版本 + 预约都落地；
          * approved_but_partial  ：教师批了，但协调层停在 partial（可对账）；
          * rejected              ：教师拒绝，零正式写入。
        """
        from src.teaching.plan import PlanService
        from src.teaching.plan_publish import (
            PlanPublishCoordinator, RECEIPT_COMMITTED,
        )

        from src.contracts import PlanDecisionInput

        plans = PlanService(self.Session)
        decided = plans.decide(ctx, plan_id, PlanDecisionInput(
            revision_no=int(revision_no), decision=decision))
        did = decision_id or str(decided.get("decision_id", ""))

        if decision != "approve":
            return {"stage": "approve", "decision": decision,
                    "decision_id": did, "committed": False,
                    "outcome": "rejected",
                    "wrote_anything": False,
                    "note": "拒绝只写决定与审计，不产生任何正式预约或公开任务。"}

        if self.coordinator is None:
            return {"stage": "approve", "decision": decision,
                    "decision_id": did, "committed": False,
                    "outcome": "approved_but_not_published",
                    "note": "协调层未装配，批准已记录但没有落库能力。"}

        receipt = self.coordinator.publish_approved_revision(
            ctx, plan_id, int(revision_no), decision_id=did,
            operation_id=operation_id or "")
        committed = str(receipt.get("status", "")) == RECEIPT_COMMITTED
        return {"stage": "approve", "decision": decision,
                "decision_id": did, "committed": committed,
                "outcome": ("approved_and_committed" if committed
                            else "approved_but_partial"),
                "receipt": receipt,
                "wrote_anything": True,
                "note": ("两域都读回，正式版本与预约均已落地。" if committed
                         else "已批准但回执停在 partial，需要 reconcile 补齐。")}

    def reconcile(self, ctx: TrustedContext, operation_id: str) -> Dict[str, Any]:
        """对账入口的薄封装：教师图不重写恢复逻辑，只转发并标注结果。"""
        if self.coordinator is None:
            raise ContractError(FailCode.FAIL_DB,
                                "cross-domain coordinator is not configured")
        from src.teaching.plan_publish import RECEIPT_COMMITTED
        receipt = self.coordinator.reconcile(ctx, operation_id)
        return {"stage": "reconcile",
                "committed": str(receipt.get("status", "")) == RECEIPT_COMMITTED,
                "receipt": receipt}
