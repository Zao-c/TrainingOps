# -*- coding: utf-8 -*-
"""WP06：五分钟演示的**产品级端到端**编排（可运行，非文档）。

本文件不是又一份测试，而是把演示要跑的六步写成一条可重复执行的脚本：

  1. 建课次 + 起草任务 + 发布 -> 学生能读到正式版本
  2. 教师原句 -> 澄清 -> 只读查证 -> 提案（**不写库**）
  3. 教师批准 -> WP03 落库 -> 正式版本 + 预约 + 回执 committed
  4. 学生领取 -> 记录进度 -> 提交 -> 四类事实读回
  5. 教师核验 -> 核验事实出现，学生自报状态不变
  6. **失败恢复**：预约写一半中断 -> 重建协调器 -> 对账补齐 -> 业务事实回读

每一步都返回结构化结果，便于现场讲解与事后核对。
"""
from __future__ import annotations

from typing import Any, Dict, List

from sqlalchemy import select

from src.business import (
    ResourceTreeService, make_engine as biz_engine,
    make_session_factory as biz_factory,
)
from src.contracts import (
    ContractError, CreateLessonInput, CreatePlanInput, CreateTaskInput,
    PlanRevisionInput, TrustedContext,
)
from src.contracts.enums import Role
from src.persistence.db import make_engine, make_session_factory
from src.persistence.seed import SYN
from src.tasks.claim import ClaimService
from src.tasks.publish import PublishService
from src.tasks.review import ReviewService
from src.teaching.lesson import LessonService
from src.teaching.plan import PlanService
from src.teaching.plan_publish import PlanPublishCoordinator
from src.teaching.student_facts import StudentFactsService
from src.teaching.teacher_goal import DemoClock, TeacherGoalGraph

C1 = SYN["class_1"]
EQUIP = "EQ-SYN-BUS-001"


def teacher_ctx():
    return TrustedContext.from_session(SYN["teacher"], Role.TEACHER,
                                       SYN["tenant"], [C1], "TRC-DEMO", "REQ-DEMO")


def student_ctx():
    return TrustedContext.from_session(SYN["student_a"], Role.STUDENT,
                                       SYN["tenant"], [C1], "TRC-DEMO-S", "REQ-DEMO-S")


class DemoRun:
    """把五分钟演示的六步串起来，每步返回可讲的结果。"""

    def __init__(self, core_url: str, bus_url: str) -> None:
        self.core_sf = make_session_factory(make_engine(core_url))
        self.bus_sf = biz_factory(biz_engine(bus_url))
        self.lessons = LessonService(self.core_sf)
        self.plan_service = PlanService(self.core_sf)
        self.publish = PublishService(self.core_sf)
        self.tree = ResourceTreeService(self.bus_sf)
        self.coord = PlanPublishCoordinator(
            self.core_sf, self.tree, self.lessons, publish_service=self.publish)
        self.goal = TeacherGoalGraph(
            self.core_sf, self.tree, self.lessons,
            clock=DemoClock(today="2026-11-27"), coordinator=self.coord)
        self.facts = StudentFactsService(self.core_sf, self.bus_sf)
        self.claims = ClaimService(self.core_sf)
        self.review = ReviewService(self.core_sf)

    # ---- 1. 课次与任务版本 ----
    def step1_setup(self) -> Dict[str, Any]:
        t = teacher_ctx()
        lesson = self.lessons.create_lesson(t, CreateLessonInput(
            class_id=C1, course_code="ROB-OFL", project_title="工业机器人",
            lesson_title="下周二班", sequence_no=2))
        draft = self.publish.create_task(t, CreateTaskInput(
            class_id=C1, title="机器人搬运训练", goal="练习搬运与安全检查",
            steps=[{"title": "检查工位", "detail": "确认急停与围栏"},
                   {"title": "低速试运行", "detail": "确认轨迹"},
                   {"title": "正式搬运", "detail": "按节拍执行"}]),
            operation_id="OP-DEMO-DRAFT")
        return {"stage": 1, "lesson_id": lesson["lesson_id"],
                "task_id": draft["task_id"], "draft_tv": draft["task_version_id"],
                "detail": "课次与草稿已建；此时学生看不到任何东西。"}

    # ---- 2. 教师原句 -> 提案（不写库）----
    def step2_propose(self, lesson_id: str, draft_tv: str) -> Dict[str, Any]:
        t = teacher_ctx()
        utterance = (
            "下周二班安排机器人搬运训练，检查可用工作站、"
            "准备安全操作材料，出现资源冲突时提出替代安排，确认后发布")
        clarified = self.goal.clarify(t, utterance, class_id=C1,
                                      lesson_id=lesson_id,
                                      start="08:00", end="10:00")
        proposal = self.goal.propose(t, C1, lesson_id,
                                     clarified.get("resolved_date", {}).get(
                                         "date", "2026-12-01"),
                                     "08:00", "10:00",
                                     purpose="机器人搬运训练",
                                     task_version_id=draft_tv)
        return {"stage": 2, "utterance": utterance,
                "clarified": clarified, "proposal": proposal,
                "detail": ("有歧义先问；查证与提案全程不写库。"
                           if not clarified["needs_clarification"]
                           else "存在歧义，需教师先澄清。")}

    # ---- 3. 教师批准 -> 落库 ----
    def step3_approve(self, lesson_id: str, draft_tv: str,
                      date: str = "2026-12-01",
                      operation_id: str = "OP-DEMO-PUB") -> Dict[str, Any]:
        t = teacher_ctx()
        # ---- 关键：方案绑定的是**草稿**，批准之后才发布 ----
        # 验收指出过一版演示在进入 approve_and_publish 之前就已经调用了
        # publish_task，于是「批准前学生看不到」这条根本没法证明——草稿早已
        # 变成正式版本。正确顺序是：
        #   绑定草稿（记内容指纹） -> 教师批准 -> 协调层在批准后发布这个草稿。
        # PlanService 支持绑定草稿正是为此（TA-30 修复）。
        pid = self.plan_service.create_plan(t, CreatePlanInput(
            lesson_id=lesson_id))["plan_id"]
        self.plan_service.append_revision(t, pid, PlanRevisionInput(
            lesson_id=lesson_id, task_version_id=draft_tv,
            summary="机器人搬运训练",
            resource_holds=[{"resource_id": EQUIP, "date": date,
                             "start": "08:00", "end": "10:00"}]))
        out = self.goal.approve_and_publish(t, pid, 1, decision="approve",
                                            operation_id=operation_id)
        return {"stage": 3, "plan_id": pid, "result": out,
                "detail": "教师批准后才落库；拒绝/预审不产生任何正式记录。"}

    # ---- 4. 学生执行 -> 四类事实 ----
    def step4_student(self, task_version_id: str,
                      booking_id: str = "",
                      training_run_id: str = "") -> Dict[str, Any]:
        s = student_ctx()
        claim = self.claims.claim(s, task_version_id, operation_id="OP-DEMO-CLAIM")
        run_id = training_run_id or claim.get("training_run_id", "")

        # ---- 正式预约动作：教师批准 -> 学生上机 ----
        # 设备使用记录**由 start 动作在同一事务里产生**（见 booking._transition）。
        # 这里不再手工写 usage：验收明确指出「使用记录靠测试写入」不是产品行为。
        booking_step: Dict[str, Any] = {}
        if booking_id:
            t = teacher_ctx()
            from src.business.booking import BookingService as _BS
            bs = _BS(self.bus_sf)
            approved = bs.approve_booking(t, booking_id, "approved")
            # 这笔预约是发布协调层以**教师身份**创建的（student_user_id=教师），
            # 因此开启训练也由本班教师执行——业务规则允许「本人或本班教师」。
            # 学生身份只用于领取任务与提交，不越权操作别人的预约。
            started = bs.start_training(t, {
                "booking_id": booking_id,
                "operation_id": "OP-DEMO-START",
                "training_run_id": run_id,
            })
            booking_step = {"approved_status": approved.status,
                            "started_status": started.status,
                            "training_run_id": run_id}

        self.claims.record_progress(s, task_version_id, step_no=1,
                                    event="step_done", note="检查工位完成",
                                    operation_id="OP-DEMO-P1")
        self.claims.record_progress(s, task_version_id, step_no=2,
                                    event="step_done", note="低速试运行完成",
                                    operation_id="OP-DEMO-P2")
        self.claims.submit(s, task_version_id, operation_id="OP-DEMO-SUBMIT")
        # 从学生领取和训练运行回读，班级预约通过已提交的发布回执确认关联。
        facts = self.facts.collect(s, task_version_id,
                                   training_run_id=run_id)
        return {"stage": 4, "claim": claim, "facts": facts,
                "booking_actions": booking_step,
                "detail": ("四类事实并列：预约资格 / 设备使用 / 学生提交 / 教师核验。"
                           "学生提交永远是 student_reported。")}

    # ---- 5. 教师核验 ----
    def step5_review(self, task_version_id: str,
                     comment: str = "现场确认动作规范") -> Dict[str, Any]:
        t = teacher_ctx()
        s = student_ctx()
        claim_id = self._claim_id(s, task_version_id)
        batch = self.review.submit_batch(
            t, [{"claim_id": claim_id, "verdict": "verified",
                 "comment": comment}],
            operation_id="OP-DEMO-REVIEW")
        after = self.facts.collect(s, task_version_id)
        return {"stage": 5, "review": batch, "facts_after": after,
                "detail": ("核验写独立表；学生的 claimed/submitted 状态不变，"
                           "claim_status 仍为 student_reported。")}

    def _student_sees(self, task_version_id: str) -> bool:
        """学生正式读取入口能看到这个版本吗（与 HTTP 页面同一读路径）。"""
        from src.tasks.reader import StudentTaskReader
        try:
            reader = StudentTaskReader(self.core_sf)
            rows = reader.list_tasks(student_ctx())
        except ContractError:
            return False
        return any(str(r.get("task_version_id", "")) == str(task_version_id)
                   for r in rows)

    def _claim_id(self, ctx: TrustedContext, task_version_id: str) -> str:
        from src.persistence.models import TaskClaimRow
        with self.core_sf() as s:
            row = s.execute(select(TaskClaimRow).where(
                TaskClaimRow.user_id == ctx.user_id,
                TaskClaimRow.task_version_id == task_version_id)).scalars().first()
        return str(row.claim_id) if row is not None else ""

    # ---- 6. 失败恢复：预约写一半中断 -> 对账补齐 ----
    def step6_recovery(self, lesson_id: str, task_id: str,
                       date: str = "2026-12-15") -> Dict[str, Any]:
        """演示「最有代表性的一段失败与恢复」。

        场景：方案有两笔占用，业务域写完第一笔就中断（进程退出）。
        重建协调器后对账，必须补齐第二笔，且两笔各只出现一次。
        """
        t = teacher_ctx()
        # 恢复演示用**独立的任务**，否则同一个草稿已被 step3 发布过（409 正确）。
        # 这里同样**绑定草稿**：中断发生在批准之后、发布之前，因此
        # 「中断时正式任务仍不可见」才是可验证的（先发布就无从证明）。
        draft6 = self.publish.create_task(t, CreateTaskInput(
            class_id=C1, title="恢复演示训练", goal="演示中断恢复",
            steps=[{"title": "准备工位", "detail": "检查围栏"}]),
            operation_id="OP-DEMO-RECOVERY-DRAFT")
        draft6_tv = draft6["task_version_id"]
        pid = self.plan_service.create_plan(t, CreatePlanInput(
            lesson_id=lesson_id))["plan_id"]
        self.plan_service.append_revision(t, pid, PlanRevisionInput(
            lesson_id=lesson_id, task_version_id=draft6_tv,
            summary="恢复演示：两笔占用",
            resource_holds=[{"resource_id": EQUIP, "date": date,
                             "start": "08:00", "end": "10:00"},
                            {"resource_id": EQUIP, "date": date,
                             "start": "14:00", "end": "16:00"}]))
        from src.contracts import PlanDecisionInput
        decided = self.plan_service.decide(t, pid, PlanDecisionInput(
            revision_no=1, decision="approve"))
        op = "OP-DEMO-RECOVERY"

        interrupted = None
        try:
            self.coord.publish_approved_revision(
                t, pid, 1, decision_id=decided["decision_id"],
                operation_id=op, fault="after_first_booking")
        except ContractError as exc:
            interrupted = {"fail_code": exc.fail_code.value,
                           "message": exc.message}
        receipt_before = self.coord.get_receipt(t, op)

        # 模拟「进程退出后重建协调器」：新实例共享同一对会话工厂。
        rebuilt = PlanPublishCoordinator(
            self.core_sf, ResourceTreeService(self.bus_sf), self.lessons,
            publish_service=self.publish)
        # 中断时的可见性：正式课次版本**尚未**登记，学生读不到。
        visible_at_interrupt = self._student_sees(draft6_tv)

        healed = rebuilt.reconcile(t, op)
        again = rebuilt.reconcile(t, op)
        official_tv = str(healed.get("published_task_version_id") or "")
        # 恢复后该版本已登记为正式修订：学生读得到（用正式版本号核对）。
        visible_after = self._student_sees(official_tv) if official_tv else False
        facts = self.facts.collect(t, official_tv or draft6_tv,
                                   booking_id=(healed.get("booking_ids") or [""])[0])
        return {"stage": 6, "operation_id": op, "plan_id": pid,
                "interrupted": interrupted,
                "receipt_before": receipt_before,
                "reconciled": healed,
                "reconciled_again": again,
                "facts": facts,
                "draft_tv": draft6_tv,
                "official_tv": official_tv,
                "student_visible_at_interrupt": visible_at_interrupt,
                "student_visible_after_reconcile": visible_after,
                "detail": ("中断时回执停在 partial 且学生看不到；对账后两域都"
                           "读回、学生可见；重复对账预约 ID 不变。")}

