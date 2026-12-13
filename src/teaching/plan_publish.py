# -*- coding: utf-8 -*-
"""WP03-B（TA-29）：批准即发布的跨域协调与对账。

业务问题
--------
WP03-A 只持久化了「教师批了哪一版」，没有真的落任何东西。要落地必须同时写两个库：

    business  按修订里的资源占用建预约（pending，等教师在预约侧批准）
    core      把该修订对应的任务版本发布成学生可见的正式版本

而 core 与 business 是**两个独立的库、两条独立的会话工厂**（见 src/business/db.py
与 src/persistence/db.py 的注释），没有共享事务。所以这里既不能用一个大事务
包住两步，也不能假装"调用成功即已写入"。

本模块采用「过程表 + 对账」：

    1. 先写一条回执（plan_publish_receipts，status=pending）：这是唯一的真相原点，
       它先把 operation_id 落到库里，重试因此可以定位到同一条记录；
    2. 逐步执行，每完成一步就把步骤名追加到 steps_json（commit 后继续下一步）；
    3. 最后**逐域读回**：预约按 operation_id 查回，任务版本按 task_version_id 查回；
       只有两域都读回，才把回执写成 committed；
    4. 中途失败把回执写成 partial（已有一域写入）或 failed（两域都没写），
       并留下可读原因。

为什么状态必须是 partial 而不是一律失败
------------------------------------
"业务域已写入、核心域未写入"是**真实且可自愈**的中间态：重试只需补第二步。
把它报成失败会诱导调用方整笔重来，于是同一份安排落出第二组预约。反过来，
把它报成成功则是谎言——学生端还看不到任务。partial 是唯一诚实的答案。

幂等
----
所有写入都带本回执的 operation_id：业务预约按 (operation_id, 资源, 日期, 区间)
判定为同一请求的重放；核心发布按 operation_id 找回既有修订。因此重试不会
产生第二组记录。

身份
----
身份只来自 TrustedContext。本模块不接受调用方传入的 user/role/tenant。
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from src.contracts import ContractError, FailCode, TrustedContext
from src.shared.ids import new_business_id
from src.shared.timeutil import now_iso_utc
from src.persistence.models import (
    LessonTaskVersionRow, PlanPublishReceiptRow, PlanRevisionRow, PlanRow,
    PublishedTaskRow, TeacherDecisionRow,
)

# ---- 回执状态（冻结字符串，验收按此断言）----
RECEIPT_PENDING = "pending"
RECEIPT_PARTIAL = "partial"
RECEIPT_COMMITTED = "committed"
RECEIPT_FAILED = "failed"
#: 补偿态：已发布的写入被回收（预约取消、占用释放）。
RECEIPT_COMPENSATED = "compensated"

# ---- 步骤名（冻结；steps_json 里存的就是这些）----
STEP_BOOKING = "business_booking"
STEP_PUBLISH = "core_publish"


class _CancelledBeforePublish(Exception):
    """事务内的业务结局：方案在核心写入前已被取消。

    单独一个类型而不是直接抛 ContractError，是因为它需要一个**回滚之后**
    的动作（把回执如实记成 partial）。混在 ContractError 里会让调用方分不清
    "这条错误要不要写回执"。
    """

    def __init__(self, message: str, detail: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.message = message
        self.detail = detail or {}


def _now() -> str:
    return now_iso_utc()


def _loads(raw: str, fallback):
    try:
        value = json.loads(raw or "null")
    except (TypeError, ValueError):
        return fallback
    return value if isinstance(value, type(fallback)) else fallback


class PlanPublishCoordinator:
    """把「教师的批准」变成两个域里都读得回来的正式事实。

    依赖注入刻意分成两个 sessionmaker 与两个领域服务：协调层自己不写任何表，
    它只决定**顺序**与**何时算成功**。真正的判定仍归各领域服务所有，
    否则会出现第三份「什么算可用资源」的真相。
    """

    def __init__(self, core_session_factory: sessionmaker, business_service,
                 lesson_service, plan_session_factory: Optional[sessionmaker] = None,
                 publish_service=None):
        self.Session = core_session_factory
        self.plan_Session = plan_session_factory or core_session_factory
        self.business = business_service
        self.lessons = lesson_service
        #: 草稿的正式发布入口（PublishService）。与 lesson_service 分开是因为
        #: "发布内容"与"登记课次修订"是同一个事务里的两件事，入口在 tasks 域。
        if publish_service is None:
            from src.tasks.publish import PublishService
            publish_service = PublishService(core_session_factory)
        self.publish_service = publish_service

    # ------------------------------------------------------------------
    # 回执读写（core 库）
    # ------------------------------------------------------------------
    def get_receipt(self, ctx: TrustedContext, operation_id: str) -> Dict[str, Any]:
        """按 operation_id 读回执。对账与排查都从这里看"做到哪一步"。"""
        with self.Session() as s:
            row = s.execute(select(PlanPublishReceiptRow).where(
                PlanPublishReceiptRow.operation_id == operation_id)).scalars().first()
            if row is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND,
                                    "unknown operation_id: " + str(operation_id))
            return self._receipt_view(row)

    def list_receipts(self, ctx: TrustedContext, plan_id: str) -> List[Dict[str, Any]]:
        with self.Session() as s:
            rows = s.execute(select(PlanPublishReceiptRow).where(
                PlanPublishReceiptRow.plan_id == plan_id).order_by(
                PlanPublishReceiptRow.id)).scalars().all()
            return [self._receipt_view(r) for r in rows]

    # ------------------------------------------------------------------
    # 主流程
    # ------------------------------------------------------------------
    def publish_approved_revision(self, ctx: TrustedContext, plan_id: str,
                                  revision_no: int,
                                  decision_id: str = "",
                                  operation_id: str = "",
                                  fault: Optional[str] = None) -> Dict[str, Any]:
        """把已批准的某一修订落到两个域。

        fault 仅用于测试注入：
            "after_booking"      -> 业务域写完、核心域之前抛错（制造 partial）
            "after_publish"      -> 核心域写完、读回之前抛错
            "before_receipt"     -> 回执登记之前抛错（两域都没写）
        """
        # ---- 1. 读方案与修订，并统一校验「生效批准」（TA-30 的核心修复）----
        # 这里不再各判各的：发布、重试、对账全部经由 effective_approval()。
        plan, rev, approval = self._load_effective_revision(
            ctx, plan_id, revision_no, decision_id)

        op = (operation_id or "").strip() or new_business_id("OP-PUB-")

        # ---- 1b. 操作键必须绑定到同一目标 ----
        # TA-30（P1）：此前回执只按 operation_id 字符串回查，于是两份不同方案
        # 复用同一个键时，第二份直接拿到第一份的 committed 回执——回执成了谎话。
        # 命中既有回执时必须逐项比对目标；不一致就拒绝，不落任何写入。
        existing_op = self._receipt_by_op(op)
        if existing_op is not None:
            self._assert_receipt_matches(existing_op, plan, rev, decision_id or "")

        if fault == "before_receipt":
            raise ContractError(FailCode.FAIL_DB,
                                "injected fault before receipt registration")

        # ---- 阶段 1 收口：审批决定已写、回执尚未建立 ----
        # 这是**真实存在**的中间态：教师点了批准（teacher_decisions 已经落库、
        # 修订已成 approved），但发布请求在登记回执之前进程退出。
        # 与 before_receipt 的区别在于故障点更靠后：决定已提交，回执不存在。
        # 恢复时必须「不重复写决定、只补回执并跑完发布」。
        if fault == "after_decision_before_receipt":
            raise ContractError(FailCode.FAIL_DB,
                                "injected fault after decision commit, before receipt")

        # ---- 2. 登记回执（幂等原点）----
        # TA-32（P2）：回执里记的必须是**服务端确认生效的那条批准**，而不是
        # 客户端恰好传了什么。此前省略 decision_id 时回执留空，事后无法回答
        # "这次发布用的是哪条批准"，那条教师决定也永远显示未提交。
        approved_decision_id = approval.decision_id
        receipt, replay = self._ensure_receipt(ctx, plan, rev, approved_decision_id, op)
        if replay and (receipt.status or "") == RECEIPT_COMMITTED:
            # 已完成的回执直接返回原结果：重试不该重跑，也不该产生第二组写入。
            return self._receipt_view(receipt)

        steps = _loads(receipt.steps_json, [])
        holds = _loads(rev.holds_json, [])
        booking_ids = _loads(receipt.booking_ids_json, [])

        # ---- TA-30：绑定内容漂移必须在**任何写入之前**拦下 ----
        # 放在业务写入之后会出现"先占了资源、再报内容已变"的半成品状态，
        # 而这次发布本不该发生。
        self._assert_bound_content_unchanged(plan, rev)

        # ---- 3. business：按修订里的占用建预约 ----
        if STEP_BOOKING not in steps:
            def _progress(written: List[str]) -> None:
                # 已经提交的预约立刻落进回执：后续任何失败都不能让它"消失"。
                self._update_receipt(op, booking_ids=written)

            try:
                created = self._write_bookings(
                    ctx, plan, rev, holds, op, on_progress=_progress,
                    fault=(fault or ""))
                booking_ids = created
                # TA-30：只有**真的需要建预约**时才记录该步骤。
                # 此前无条件写入 business_booking，于是纯任务方案的对账会认为
                # "记了步骤却读不回预约"，永远停在 partial（实测复现）。
                if holds:
                    steps = steps + [STEP_BOOKING]
                self._update_receipt(op, steps=steps, booking_ids=booking_ids,
                                     status=RECEIPT_PENDING)
            except ContractError:
                # 业务域明确拒绝。此时可能已有部分预约写入（逐笔提交），
                # 也可能一笔都没有——两种情况都必须如实反映：
                #   * 有已写入的 -> partial（存在真实占用，需要补偿或对账）；
                #   * 一笔都没有 -> failed（干净失败，可直接重试）。
                written = self._read_bookings_back(ctx, plan, rev, op)
                if written:
                    self._update_receipt(
                        op, booking_ids=written, status=RECEIPT_PARTIAL,
                        last_error="business domain refused part of the batch; "
                                   "%d booking(s) already held" % len(written))
                else:
                    self._update_receipt(op, status=RECEIPT_FAILED,
                                         last_error="business domain refused the booking")
                raise
            except Exception as exc:  # noqa: BLE001
                written = self._read_bookings_back(ctx, plan, rev, op)
                self._update_receipt(
                    op, booking_ids=written,
                    status=RECEIPT_PARTIAL if written else RECEIPT_FAILED,
                    last_error=str(exc)[:400])
                raise ContractError(FailCode.FAIL_DB,
                                    "business domain write failed: " + str(exc)) from None

        # ---- TA-40（P1）：归属核验必须在**任何正式动作之前** ----
        # 验收复现：回执已记 business_booking 时，整个 if 分支被跳过，于是
        #   * 纯预约方案直接走无内容收尾 -> committed；
        #   * 带草稿的方案先写正式课次版本，之后才返回 partial。
        # 两条都不符合"核验通过才允许正式写入"。校验必须与"是否已记步骤"无关。
        #
        # 位置：**业务写入之后、核心写入之前**。放在写入之前会误伤首次发布——
        # 那时归属登记还没产生，校验必然失败（验收复现的前置步骤就撞在这里）。
        if holds:
            # ---- TA-40 L2（P1-2/P2）：归属**与有效占用状态**同时核验 ----
            # 验收复现：带草稿的方案在预约提交后中断，教师用现有取消服务取消了
            # 那笔预约（实际 status=cancelled），随后对账仍把它当作发布所需占用，
            # 回执出现新的正式版本 ID —— 已释放的预约让发布了。
            # 因此这里不只看「有没有归属登记」，还要求该预约仍处于占用状态；
            # 已取消/已释放的保留归属（历史可查），但不允许通过正式写入。
            # 另外：失败分支**保留待核查 ID**（P2 的根因是只写回已验证子集）。
            classes = self._classify_holds(ctx, plan, rev, op)
            verified_now = self._verified_booking_ids(plan, rev, op)
            keep_ids = list(verified_now) + [b for b in booking_ids
                                             if b not in verified_now]
            if missing := classes["missing"]:
                self._update_receipt(
                    op, steps=steps, booking_ids=keep_ids,
                    status=RECEIPT_PARTIAL,
                    last_error=("booking ownership incomplete: hold(s) %s have no "
                                "registered booking" % missing)[:400])
                raise ContractError(
                    FailCode.FAIL_BUSINESS_VALIDATION,
                    "booking ownership could not be verified before publishing",
                    detail={"reason_code": "booking_ownership_unverified",
                            "plan_id": plan.plan_id,
                            "operation_id": op,
                            "missing_hold_indexes": missing,
                            "booking_ids": keep_ids})
            # 两种拦截语义必须分开，否则调用方无法判断该「查归属」还是「重约」：
            #   * unverified -> booking_ownership_unverified（记录在，归属不明）
            #   * released   -> booking_hold_not_active（归属在，资源已还回去）
            if classes["unverified"]:
                self._update_receipt(
                    op, steps=steps, booking_ids=keep_ids,
                    status=RECEIPT_PARTIAL,
                    last_error=("booking ownership incomplete: hold(s) %s have a "
                                "booking but no trusted origin"
                                % classes["unverified"])[:400])
                raise ContractError(
                    FailCode.FAIL_BUSINESS_VALIDATION,
                    "booking ownership could not be verified before publishing",
                    detail={"reason_code": "booking_ownership_unverified",
                            "plan_id": plan.plan_id,
                            "operation_id": op,
                            "missing_hold_indexes": classes["unverified"],
                            "booking_ids": keep_ids})
            if classes["released"]:
                self._update_receipt(
                    op, steps=steps, booking_ids=keep_ids,
                    status=RECEIPT_PARTIAL,
                    last_error=("booking hold(s) %s are no longer occupying the "
                                "resource (cancelled/released)"
                                % classes["released"])[:400])
                raise ContractError(
                    FailCode.FAIL_BUSINESS_VALIDATION,
                    "a booking hold was cancelled or released; refusing to publish "
                    "against a resource that is no longer held",
                    detail={"reason_code": "booking_hold_not_active",
                            "plan_id": plan.plan_id,
                            "operation_id": op,
                            "released_hold_indexes": classes["released"],
                            "booking_ids": keep_ids})
            # 核验通过：回执里的预约列表以归属登记为准（同时保留待核查项）。
            if sorted(keep_ids) != sorted(booking_ids):
                booking_ids = keep_ids
                self._update_receipt(op, booking_ids=booking_ids)
        if fault == "after_booking":
            # 业务域已写入并提交，核心域还没动：这是必须被如实报成 partial 的形态。
            self._update_receipt(op, steps=steps, booking_ids=booking_ids,
                                 status=RECEIPT_PARTIAL,
                                 last_error="injected fault after business write")
            raise ContractError(FailCode.FAIL_DB,
                                "injected fault after business write (partial state persisted)")

        # ---- TA-32（P1）：写入两域之间必须重新确认"这次发布还有效" ----
        # 验收复现的阻断：业务预约已提交、核心域尚未登记时，另一个请求取消成功；
        # 原发布流程仍登记版本、把方案改回 published、回执报 committed —— 取消
        # 被发布覆盖了。首次读取的批准不能一路用到最后：中间任何时刻它都可能
        # 失效（取消、被新修订取代、方案被撤销）。
        # 这里在**动核心域之前**重验；失败则停在 partial，已写占用保留可补偿。
        self._assert_still_effective(plan.plan_id, rev.revision_id, approval.decision_id, op)

        # ---- 4. core：把修订对应的版本发布成正式版本 ----
        # 修订里没有 task_version_id 表示"这份方案只做资源安排"，核心域没有可
        # 发布的内容。此时**不进入**发布步骤：把一步没有发生的事记成已完成，
        # 会让对账永远读不回、回执永远停在 partial（实测踩到的就是这个）。
        published_task_version_id = receipt.published_task_version_id or ""
        if not rev.task_version_id:
            # 无内容可发布：按**实际必需**的步骤判定（TA-30 的 P2）。
            # 纯任务方案（既无内容也无占用）在这里没有可做之事，不该永远 partial。
            return self._finish_without_publish(ctx, op, steps, booking_ids,
                                                _loads(rev.holds_json, []),
                                                plan=plan, rev=rev)
        if STEP_PUBLISH not in steps:
            try:
                published_task_version_id = self._publish_task_version(
                    ctx, plan, rev, op, receipt.created_at or "")
                steps = steps + [STEP_PUBLISH]
                self._update_receipt(op, steps=steps,
                                     published_task_version_id=published_task_version_id,
                                     status=RECEIPT_PARTIAL)
            except ContractError:
                self._update_receipt(op, steps=steps, booking_ids=booking_ids,
                                     status=RECEIPT_PARTIAL,
                                     last_error="core publish refused; bookings kept")
                raise
            except Exception as exc:  # noqa: BLE001
                self._update_receipt(op, steps=steps, booking_ids=booking_ids,
                                     status=RECEIPT_PARTIAL,
                                     last_error=str(exc)[:400])
                raise ContractError(FailCode.FAIL_DB,
                                    "core publish failed after business write: "
                                    + str(exc)) from None

        if fault == "after_publish":
            self._update_receipt(op, steps=steps, booking_ids=booking_ids,
                                 status=RECEIPT_PARTIAL,
                                 last_error="injected fault after core publish")
            raise ContractError(FailCode.FAIL_DB,
                                "injected fault after core publish (partial state persisted)")

        # 核心域已写入，提交前再确认一次：若此刻已被取消，方案必须停在
        # 未发布状态，绝不能把已取消的方案改回 published。
        self._assert_still_effective(plan.plan_id, rev.revision_id, approval.decision_id, op)

        # ---- 4b. 绑定内容必须仍与批准时一致（TA-30）----
        # 方案可以绑定**草稿**（先审阅、后发布），而草稿可变。若批准之后草稿被
        # 改写，这里发布出去的就不是教师看过的那一版。指纹不符即拒绝发布，
        # 让教师对新内容重新审批——绝不静默按旧批准发布新内容。
        self._assert_bound_content_unchanged(plan, rev)

        # ---- 5. 两域都读回，才报告成功 ----
        return self._reconcile(ctx, op)

    # ------------------------------------------------------------------
    # 对账（重启恢复与半成功的收敛入口）
    # ------------------------------------------------------------------
    def reconcile(self, ctx: TrustedContext, operation_id: str) -> Dict[str, Any]:
        """把回执推向它应有的状态：**只补未完成的步骤**，再以读回结果定论。

        为什么不能只读：半成功的回执里"核心域未发布"是未完成的工作，只读一遍
        永远读不回来，于是对账成了空转——重启恢复也就无从谈起（实测发现的）。
        补写沿用同一 operation_id 与同一组步骤记录，因此不会重复建预约。

        仍然不重做已完成的工作：已经记在 steps 里的步骤直接跳过。
        """
        with self.Session() as s:
            receipt = s.execute(select(PlanPublishReceiptRow).where(
                PlanPublishReceiptRow.operation_id == operation_id)).scalars().first()
            if receipt is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND,
                                    "unknown operation_id: " + str(operation_id))
            plan = s.execute(select(PlanRow).where(
                PlanRow.plan_id == receipt.plan_id)).scalars().first()
            rev = s.execute(select(PlanRevisionRow).where(
                PlanRevisionRow.revision_id == receipt.revision_id)).scalars().first()
            steps = _loads(receipt.steps_json, [])
            booking_ids = _loads(receipt.booking_ids_json, [])
            status = receipt.status or RECEIPT_PENDING
        if plan is None or rev is None:
            raise ContractError(FailCode.FAIL_DB,
                                "receipt points at a missing plan/revision")
        if status == RECEIPT_COMMITTED:
            return self.get_receipt(ctx, operation_id)

        # ---- TA-34（P1-4）：补写之前做**与首次发布一致**的批准内容校验 ----
        # 验收复现：对账只查决定是否生效，随后直接补写，于是"批准后草稿被改过"
        # 也被旧批准发出去了。首次发布有指纹校验，对账没有——两条路径判据不一致，
        # 就等于把校验放在了一个可以被绕开的入口上。
        try:
            self._assert_bound_content_unchanged(plan, rev)
        except ContractError as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            self._update_receipt(
                operation_id, status=RECEIPT_FAILED,
                last_error="bound content changed: "
                           + str(detail.get("reason_code", "bound_content_changed")))
            raise ContractError(
                FailCode.FAIL_BUSINESS_VALIDATION,
                "reconcile refused: bound content changed after approval",
                detail=dict(detail, operation_id=operation_id,
                            booking_ids=booking_ids)) from None

        # ---- TA-30（P1）：补写之前必须重验回执绑定的决定仍然有效 ----
        # 此前对账只读回执、不看方案状态，于是"取消后仍继续登记旧课次版本并写
        # committed"。现在与发布入口共用同一判定；失效则停止补写，并把回执
        # 如实退回 failed（已留下的占用仍可通过 booking_ids 查到，供补偿）。
        from src.teaching.plan import PlanService as _PlanService
        try:
            with self.Session() as s:
                plan_row = s.execute(select(PlanRow).where(
                    PlanRow.plan_id == plan.plan_id)).scalars().first()
                rev_row = s.execute(select(PlanRevisionRow).where(
                    PlanRevisionRow.revision_id == rev.revision_id)).scalars().first()
                if plan_row is not None and rev_row is not None:
                    _PlanService.effective_approval(
                        s, plan_row, rev_row, getattr(receipt, "decision_id", "") or "")
        except ContractError as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            self._update_receipt(operation_id, status=RECEIPT_FAILED,
                                 last_error="approval no longer effective: "
                                            + str(detail.get("reason_code", "")))
            raise ContractError(
                FailCode.FAIL_BUSINESS_VALIDATION,
                "receipt can no longer be completed: "
                + str(detail.get("reason_code", "revision_not_effective")),
                detail=dict(detail, operation_id=operation_id,
                            booking_ids=_loads(receipt.booking_ids_json, []))) from None

        # ---- TA-40 L2（P1-1）：先把「尚未创建」的占用补写出来 ----
        # 验收复现：两笔占用、首笔写入前或首笔提交后进程退出，重建协调器对账时
        # 全部在归属守卫处返回 partial —— 守卫把「还没建的占用」也当成
        # 「缺归属的既有预约」。二者的正确动作完全不同：
        #   * 尚未创建 -> **幂等补写**（子键唯一，重复对账各占用只出现一次）；
        #   * 已创建但缺归属 -> 保留待核查，绝不能凭回执的 ID 去释放猜出来的记录。
        holds = _loads(rev.holds_json, [])
        if holds:
            classes = self._classify_holds(ctx, plan, rev, operation_id)
            if classes["missing"]:
                written = self._backfill_missing_holds(ctx, plan, rev, operation_id,
                                                       classes["missing"])
                if written:
                    # 补写成功后重新分类：这些项现在有登记了。
                    classes = self._classify_holds(ctx, plan, rev, operation_id)
            found_now = self._verified_booking_ids(plan, rev, operation_id)
            # 保留「已验证 + 待核查」全集：覆盖成子集会让后续补偿读不到待核查项。
            keep_ids = list(found_now) + [b for b in booking_ids
                                          if b not in found_now]
            if sorted(keep_ids) != sorted(booking_ids):
                booking_ids = keep_ids
                self._update_receipt(operation_id, booking_ids=booking_ids)
            # 仍然存在的两类问题都必须拦下正式写入：
            #   * unverified：写了但找不到可信归属；
            #   * released  ：归属可信但资源已还回去（例如教师取消了这笔预约）。
            blocking = list(classes["unverified"]) + list(classes["released"])
            if blocking:
                reason = ("booking hold(s) %s are not usable for publishing "
                          "(unverified=%s, released=%s)"
                          % (blocking, classes["unverified"], classes["released"]))
                self._update_receipt(
                    operation_id, steps=steps, booking_ids=booking_ids,
                    status=RECEIPT_PARTIAL, last_error=reason[:400])
                return self.get_receipt(ctx, operation_id)

        # ---- 补未完成的步骤（顺序与外层一致）----
        if holds and STEP_BOOKING not in steps:
            booking_ids = self._write_bookings(ctx, plan, rev, holds, operation_id)
            steps = steps + [STEP_BOOKING]
            self._update_receipt(operation_id, steps=steps, booking_ids=booking_ids)
        if rev.task_version_id and STEP_PUBLISH not in steps:
            # ---- TA-33（P1）：先尝试**读回已发布事实**，再决定是否补写 ----
            # 验收复现：核心已提交正式版本、回执落库前中断，重建服务后对账
            # 仍停在 partial —— 因为草稿标识已被替换成正式版本号，只按旧标识
            # 查永远查不到。这里改为按稳定身份（任务行）找回，找到即认可。
            already = self._find_published_by_task(plan, rev, operation_id)
            if already:
                steps = steps + [STEP_PUBLISH]
                self._update_receipt(operation_id, steps=steps,
                                     published_task_version_id=already)
            else:
                created_at = ""
                with self.Session() as _s:
                    _r = _s.execute(select(PlanPublishReceiptRow).where(
                        PlanPublishReceiptRow.operation_id == operation_id)).scalars().first()
                    created_at = (_r.created_at if _r is not None else "") or ""
                published = self._publish_task_version(ctx, plan, rev, operation_id,
                                                       created_at)
                steps = steps + [STEP_PUBLISH]
                self._update_receipt(operation_id, steps=steps,
                                     published_task_version_id=published)
        return self._reconcile(ctx, operation_id)

    def _find_published_by_task(self, plan: PlanRow, rev: PlanRevisionRow,
                                op: str = "") -> str:
        """按**稳定任务身份 + 发布操作身份**找回本次发布产生的正式版本。

        草稿发布后，修订里保存的 `TV-DRAFT-...` 已被替换成正式 `TV-...`，
        因此不能用它做唯一线索。稳定身份是任务行本身：
        修订绑定草稿 -> 取 task_id；绑定正式版本 -> 反查 task_id；
        然后在该课次的正式修订里找"来源任务就是这个 task_id"的那一条。

        TA-35（P1）：**必须再核对发布操作身份**。
        验收复现：教师从正常任务发布入口用**另一个操作键**把同一草稿发到同一
        课次，随后恢复本次中断的方案，对账就把别人的发布记成自己的成果，审计
        把两次动作归为一次。判据是修订行的 `operation_id` 必须等于本次回执
        自己的发布子键（`op + "-PUB"`）。没有该事实时返回空串，让调用方保留
        "未完成"状态，而不是认领一条不属于它的版本。
        """
        from src.persistence.models import LessonTaskVersionRow as _LTV
        from src.persistence.models import PublishedTaskRow as _PT
        if not rev.task_version_id:
            return ""
        with self.Session() as s:
            task = s.execute(select(_PT).where(
                _PT.task_version_id == rev.task_version_id)).scalars().first()
            if task is None and str(rev.task_version_id).startswith("TV-DRAFT-"):
                task = s.execute(select(_PT).where(
                    _PT.task_id == str(rev.task_version_id)[len("TV-DRAFT-"):])).scalars().first()
            if task is None:
                return ""
            # ---- TA-38（P1）：必须包含被取代的历史版本 ----
            # 验收复现：第一次发布已提交、回执只记了步骤；教师正常发布下一版后，
            # 旧版状态变为 superseded。此时对账只查 status='published' 永远找不到
            # 那一条，于是回执卡在 partial。旧版本的"历史事实"不会因为被取代而消失，
            # 它只是不再是当前生效版本。
            #
            # 归属仍由操作键证明（见下），因此放宽状态不会认领别人的成果。
            rows = s.execute(select(_LTV).where(
                _LTV.lesson_id == plan.lesson_id,
                _LTV.source_task_id == task.task_id,
                _LTV.status.in_(("published", "superseded")))).scalars().all()
        if not rows:
            return ""
        if op:
            # 1) 本次发布自己写的：精确对上子键。
            own = [r for r in rows if (r.operation_id or "") == str(op) + "-PUB"]
            if own:
                return str(own[0].task_version_id)
            # 2) 历史登记：修订行没有操作键，且**没有任何发布登记**指向该任务。
            #    有登记就说明这次版本来自某个具体发布动作，不属于本次 -> 不认领。
            from src.persistence.models import PublishOperationRow as _POR
            registered = False
            with self.Session() as s2:
                registered = bool(s2.execute(select(_POR).where(
                    _POR.task_id == task.task_id)).scalars().all())
            if not registered:
                legacy = [r for r in rows if not (r.operation_id or "")]
                if legacy:
                    return str(legacy[0].task_version_id)
            return ""
        return str(rows[0].task_version_id)

    def _reconcile(self, ctx: TrustedContext, operation_id: str) -> Dict[str, Any]:
        with self.Session() as s:
            receipt = s.execute(select(PlanPublishReceiptRow).where(
                PlanPublishReceiptRow.operation_id == operation_id)).scalars().first()
            if receipt is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND,
                                    "unknown operation_id: " + str(operation_id))
            plan = s.execute(select(PlanRow).where(
                PlanRow.plan_id == receipt.plan_id)).scalars().first()
            rev = s.execute(select(PlanRevisionRow).where(
                PlanRevisionRow.revision_id == receipt.revision_id)).scalars().first()
            if plan is None or rev is None:
                raise ContractError(FailCode.FAIL_DB,
                                    "receipt points at a missing plan/revision")
            steps = _loads(receipt.steps_json, [])
            booking_ids = _loads(receipt.booking_ids_json, [])
            published = receipt.published_task_version_id or ""

        # ---- 业务域读回：按 owner + operation_id 找回预约 ----
        # 只有"这一步本来应该发生"（修订确有占用）时才要求读回。
        needs_booking_any = bool(_loads(rev.holds_json, []))
        # ---- TA-40（P1）：归属校验**不依赖**"回执是否记了步骤" ----
        # 验收复现：回执已记 business_booking 时，下面这个 if 的条件虽然成立，
        # 但 found 为空时只在 STEP_BOOKING 分支才报错；更关键的是纯预约方案
        # 在 steps 非空、booking 为空时直接往下走核心域。校验必须在核心动作前。
        if needs_booking_any:
            found = self._read_bookings_back(ctx, plan, rev, operation_id)
            classes = self._classify_holds(ctx, plan, rev, operation_id)
            # ---- TA-40（P2）：保留待核查 ID，不能覆盖成已验证的子集 ----
            # 对账曾把回执的预约列表覆盖为已验证的一笔，后续补偿就读不到另一笔
            # 待核查预约了。回执必须保留"已验证 + 待核查"全集。
            keep_ids = list(found) + [b for b in booking_ids if b not in found]
            missing_idx = classes["missing"]
            if missing_idx:
                self._update_receipt(
                    operation_id, steps=steps, booking_ids=keep_ids,
                    status=RECEIPT_PARTIAL,
                    last_error=("booking ownership incomplete: hold(s) %s "
                                "have no registered booking" % missing_idx)[:400])
                return self.get_receipt(ctx, operation_id)
            # ---- TA-40 L2（P1-2）：已取消/已释放的预约不算发布所需占用 ----
            # 归属仍然可信（history 可查），但它不再占用资源，不能作为完成的证据。
            blocking = classes["unverified"] + classes["released"]
            if blocking:
                self._update_receipt(
                    operation_id, steps=steps, booking_ids=keep_ids,
                    status=RECEIPT_PARTIAL,
                    last_error=("booking hold(s) not usable: unverified=%s released=%s"
                                % (classes["unverified"], classes["released"]))[:400])
                return self.get_receipt(ctx, operation_id)
            if found:
                if sorted(keep_ids) != sorted(booking_ids):
                    self._update_receipt(operation_id, booking_ids=keep_ids)
                booking_ids = keep_ids
            elif STEP_BOOKING in steps:
                # 记了步骤却读不回：这是"声称写入但实际没有"的不一致，必须暴露。
                self._update_receipt(operation_id, status=RECEIPT_PARTIAL,
                                     last_error="business step recorded but no booking read back")
                return self.get_receipt(ctx, operation_id)

        # ---- 核心域读回 ----
        # 只有"这一步本来应该发生"时才要求读回：修订里没有 task_version_id 的
        # 方案从未声称发布过内容，把它的空结果当成失败会让回执永远停在 partial。
        needs_publish = bool(rev.task_version_id)
        if needs_publish and (STEP_PUBLISH in steps or published):
            back = self._read_published_back(plan, rev, published, operation_id)
            if not back:
                # TA-34（P1）：步骤已记、正式版本号却没写进去，是**另一种**落库
                # 状态。此时 expected 为空、修订里还是草稿标识，按这两条都查不到。
                # 稳定身份是任务行：用它找回"本课次是否有该任务发布的正式版本"。
                # 只认同一课次同一次发布，绝不把别的发布动作的版本当自己的。
                back = self._find_published_by_task(plan, rev, operation_id)
            if back:
                published = back
                self._update_receipt(operation_id,
                                     published_task_version_id=published)
            elif STEP_PUBLISH in steps:
                self._update_receipt(operation_id, status=RECEIPT_PARTIAL,
                                     last_error="publish step recorded but no revision read back")
                return self.get_receipt(ctx, operation_id)

        # ---- TA-30（P2）：按批准修订确定**实际必需**的步骤 ----
        # 此前无条件要求 booking_ids 非空，于是合法的纯任务方案永远停在 partial。
        # 现在：有占用才要求预约读回；有内容才要求发布读回；两者皆无则没有可做之事。
        needs_booking = bool(_loads(rev.holds_json, []))
        have_booking = bool(booking_ids) if needs_booking else True
        have_publish = bool(published) if needs_publish else True
        both = have_booking and have_publish
        if both:
            # 两域都读回：这才允许报告成功，并把决定行标记为已提交。
            self._mark_committed(operation_id, booking_ids, published)
        else:
            self._update_receipt(operation_id, steps=steps,
                                 booking_ids=booking_ids,
                                 published_task_version_id=published,
                                 status=RECEIPT_PARTIAL)
        return self.get_receipt(ctx, operation_id)

    # ------------------------------------------------------------------
    # 补偿：撤销已发布的方案，回收两域已写入的事实
    # ------------------------------------------------------------------
    def compensate(self, ctx: TrustedContext, operation_id: str) -> Dict[str, Any]:
        """回收某个回执写下的业务占用与课次版本。

        为什么必须显式补偿，而不是"取消时自动删"：
          业务域的预约是**独立事实**，可能已被别处引用（学生看过、审计记录过）。
          自动删除会抹掉"这件事发生过"的证据。补偿因此是一个独立动作：
          记录它、可重试、可对账，而不是把数据悄悄抹掉。

        补偿只处理**已经提交**的回执，并且：
          * 预约走业务域自己的取消入口（release 占用，保留记录）；
          * 课次版本**不回退**——已发布给学生的内容不能凭空消失，这里只记录
            "该版本属于被撤销的方案"，由人决定是否另行发布新版。

        重复调用是幂等的：已经取消的预约保持 cancelled，不会二次释放。
        """
        with self.Session() as s:
            receipt = s.execute(select(PlanPublishReceiptRow).where(
                PlanPublishReceiptRow.operation_id == operation_id)).scalars().first()
            if receipt is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND,
                                    "unknown operation_id: " + str(operation_id))
            plan = s.execute(select(PlanRow).where(
                PlanRow.plan_id == receipt.plan_id)).scalars().first()
            if plan is None:
                raise ContractError(FailCode.FAIL_DB,
                                    "receipt points at a missing plan")
            if not ctx.is_teacher() or not ctx.has_class(plan.class_id):
                raise ContractError(FailCode.FAIL_AUTHZ,
                                    "class_id is not in the teacher class_scope_ids")
            booking_ids = _loads(receipt.booking_ids_json, [])
            published = receipt.published_task_version_id or ""
            steps = _loads(receipt.steps_json, [])
            plan_status = plan.status or ""
            approved_no = int(getattr(plan, "approved_revision_no", 0) or 0)
            rev = s.execute(select(PlanRevisionRow).where(
                PlanRevisionRow.revision_id == receipt.revision_id)).scalars().first()

        # ---- TA-38（P1）：补偿的目标**只能**来自归属登记，不能来自回执 ----
        # 验收复现：两种"历史预约缺 booking_origins"的状态表现不一致——
        # 回执缺 ID 时保留预约（正确），回执留着 ID 时却把预约取消了。
        # 根因是这里预载了回执里的 ID，只有读到非空归属结果才替换。
        #
        # 回执是记录，可能过期甚至被别人写进去；归属只能由 booking_origins 证明。
        # 因此：
        #   * 归属登记的是唯一候选集；
        #   * 回执里有、但登记里没有的 ID -> 归属不明，**保留**并报待核查；
        #   * 登记里有、回执里没有的 -> 正常（回执没写完就中断了）。
        verified: List[str] = []
        if rev is not None:
            verified = self._read_bookings_back(ctx, plan, rev, operation_id)
        # ---- TA-39（P2）：待核查的 ID 必须**持久保留** ----
        # 验收复现：首次补偿把"已验证"写回回执，未验证的那笔就从列表里消失了；
        # 再次补偿时 unverified_booking_ids 变成空，教师再也看不到还有哪些
        # 预约没核完。回执必须同时保留两类：已验证的（可释放）与待核查的。
        unverified = [b for b in booking_ids if b not in verified]
        if verified or unverified:
            # 回执里持久保存"全部已知 ID"，避免下次调用丢失待核查项。
            keep = verified + unverified
            if sorted(keep) != sorted(booking_ids):
                booking_ids = keep
                self._update_receipt(operation_id, booking_ids=booking_ids)

        from src.teaching.plan import PLAN_CANCELLED, PLAN_REJECTED
        # ---- TA-32（P1）：只有**已撤销**的方案才能补偿 ----
        # 验收复现：一份仍然有效批准的方案被直接补偿，预约从 pending 变 cancelled，
        # 正常安排被凭空拆掉。补偿的语义是"收回一个已经作废的发布"，不是"任何人
        # 都能撤销别人的占用"。
        if plan_status not in (PLAN_CANCELLED, PLAN_REJECTED):
            raise ContractError(
                FailCode.FAIL_BUSINESS_VALIDATION,
                "plan is still in effect; cancel it before compensating",
                detail={"reason_code": "plan_not_cancelled",
                        "plan_id": plan.plan_id,
                        "current_status": plan_status,
                        "operation_id": operation_id})
        if approved_no:
            # 仍有生效批准（例如取消后又重新批准）——那不是可以回收的状态。
            raise ContractError(
                FailCode.FAIL_BUSINESS_VALIDATION,
                "plan still has an effective approval; compensate is not allowed",
                detail={"reason_code": "plan_still_approved",
                        "plan_id": plan.plan_id,
                        "approved_revision_no": approved_no,
                        "operation_id": operation_id})

        released: List[str] = []
        failed: List[Dict[str, str]] = []
        from src.business.booking import BookingService
        booking_service = BookingService(self.business.Session)
        # TA-39：只释放**已验证归属**的预约；待核查的一律保留。
        for bid in verified:
            try:
                booking_service.cancel_booking(
                    ctx, {"booking_id": bid,
                          "operation_id": "COMP-" + operation_id + "-" + bid})
                released.append(bid)
            except ContractError as exc:
                detail = exc.detail if isinstance(exc.detail, dict) else {}
                failed.append({"booking_id": bid,
                               "reason": exc.fail_code.value,
                               "current_status": str(detail.get("current_status", "")),
                               "message": (exc.message or "")[:120]})

        # ---- TA-32（P1）：只有**全部**目标占用真的释放，才算补偿完成 ----
        # 此前循环结束后无条件写 compensated：一条正在训练的预约被业务域拒绝，
        # 预约仍是 in_use，回执却报已完成。那等于对教师撒谎。
        # 现在按逐笔真实结果决定状态：全部释放 -> compensated；任一未释放 ->
        # partial（可重试），并把哪一笔、为什么如实记录。
        # ---- TA-35（P1）：空集合不等于"全部已释放" ----
        # 验收复现：一份历史方案实际写了两笔旧格式预约，回执丢了 ID，读回又
        # 因歧义判据全部跳过；补偿于是对空列表报 compensated，设备仍被占着。
        # 判据必须回到**修订本身**：它声称有多少条占用，就必须找到并释放多少条。
        # 只有"这次从未占用"（修订没有 holds）才允许空集合即完成。
        expected_holds = _loads(rev.holds_json, []) if rev is not None else []
        missing = max(0, len(expected_holds) - len(released) - len(failed))
        if failed or missing or unverified:
            reason_parts = ["%s:%s" % (f["booking_id"], f["reason"]) for f in failed]
            if missing:
                reason_parts.append("%d hold(s) not located" % missing)
            if unverified:
                # TA-38：回执里有、但归属登记里没有的预约 —— 保留并明确报告。
                reason_parts.append("%d receipt id(s) unverified: %s"
                                    % (len(unverified), ",".join(unverified))[:200])
            self._update_receipt(
                operation_id, status=RECEIPT_PARTIAL,
                last_error=("compensation incomplete: %d released, %s"
                            % (len(released), ", ".join(reason_parts)))[:400])
        else:
            self._update_receipt(
                operation_id, status=RECEIPT_COMPENSATED,
                last_error="compensated; %d released" % len(released))
        out = self.get_receipt(ctx, operation_id)
        out["released_booking_ids"] = released
        out["failed_booking_ids"] = failed
        # 归属未经验证、因而被保留的预约：调用方必须能看到"哪些还没核完"。
        out["unverified_booking_ids"] = unverified
        # ---- TA-37（P1）：保留的正式版本要**读回核心事实**，不能只看回执 ----
        # 验收复现：核心提交后回执未落盘，取消补偿返回 compensated +
        # kept_lesson_revision=false + 无版本 ID，而库里那个正式版本明明还在。
        # 回执是记录，可能缺失；核心库才是事实。
        kept_version = ""
        kept_revision = False
        if rev is not None and rev.task_version_id:
            kept_version = self._find_published_by_task(plan, rev, operation_id)
            kept_revision = bool(kept_version)
        if not kept_version:
            # 兼容：回执里记过版本号的，也算保留（但不代替上面的实测）。
            kept_version = published
            kept_revision = bool(published) and STEP_PUBLISH in steps
        out["kept_task_version_id"] = kept_version
        out["kept_lesson_revision"] = kept_revision
        return out
    # ------------------------------------------------------------------
    # 生效目标与操作键绑定（发布 / 重试 / 对账共用）
    # ------------------------------------------------------------------
    def _load_effective_revision(self, ctx: TrustedContext, plan_id: str,
                                 revision_no: int, decision_id: str = ""):
        """读方案与修订，并通过统一判定确认它此刻仍被有效批准。"""
        from src.teaching.plan import PlanService
        with self.Session() as s:
            plan = s.execute(select(PlanRow).where(
                PlanRow.plan_id == plan_id)).scalars().first()
            if plan is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND,
                                    "unknown plan_id: " + str(plan_id))
            if not ctx.is_teacher() or not ctx.has_class(plan.class_id):
                raise ContractError(FailCode.FAIL_AUTHZ,
                                    "class_id is not in the teacher class_scope_ids")
            rev = s.execute(select(PlanRevisionRow).where(
                PlanRevisionRow.plan_id == plan_id,
                PlanRevisionRow.revision_no == int(revision_no))).scalars().first()
            if rev is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND,
                                    "unknown revision_no: " + str(revision_no))
            approval = PlanService.effective_approval(s, plan, rev, decision_id)
            return plan, rev, approval

    def _assert_bound_content_in_session(self, s, plan: PlanRow,
                                         rev: PlanRevisionRow) -> None:
        """事务内的批准内容校验（与首次发布同一判据）。

        为什么需要"会话内"版本：对账补写与核心发布都在持锁事务里，若在事务外
        另开会话校验，校验与写入又会被拆成两个时间点——正是本轮要消灭的模式。
        """
        from src.teaching.plan import task_content_fingerprint
        expected = getattr(rev, "bound_content_hash", "") or ""
        if not expected or not rev.task_version_id or expected.startswith("ltv:"):
            return
        task = s.execute(select(PublishedTaskRow).where(
            PublishedTaskRow.task_version_id == rev.task_version_id)).scalars().first()
        if task is None and str(rev.task_version_id).startswith("TV-DRAFT-"):
            task = s.execute(select(PublishedTaskRow).where(
                PublishedTaskRow.task_id == str(rev.task_version_id)[len("TV-DRAFT-"):])
            ).scalars().first()
        if task is None:
            raise ContractError(FailCode.FAIL_NOT_FOUND,
                                "bound task no longer exists: " + str(rev.task_version_id))
        if (task.status or "") == "published":
            # 已发布内容本就冻结，且发布前已校验过指纹。
            return
        current = task_content_fingerprint(task)
        if current != expected:
            raise ContractError(
                FailCode.FAIL_BUSINESS_VALIDATION,
                "bound task content changed after approval; re-approval is required",
                detail={"reason_code": "bound_content_changed",
                        "plan_id": plan.plan_id,
                        "revision_no": int(rev.revision_no or 0),
                        "task_version_id": rev.task_version_id,
                        "approved_fingerprint": expected,
                        "current_fingerprint": current})

    def _assert_bound_content_unchanged(self, plan: PlanRow, rev: PlanRevisionRow) -> None:
        """绑定的任务内容若在批准后被改写，必须拒绝发布。

        指纹为空表示该修订不绑定任务内容（纯资源安排），无需比对。
        """
        expected = getattr(rev, "bound_content_hash", "") or ""
        if not expected or not rev.task_version_id:
            return
        if expected.startswith("ltv:"):
            # 已登记课次修订：内容已冻结在冻结行里，版本号本身就是身份。
            return
        from src.teaching.plan import task_content_fingerprint
        with self.Session() as s:
            task = s.execute(select(PublishedTaskRow).where(
                PublishedTaskRow.task_version_id == rev.task_version_id)).scalars().first()
            if task is None:
                # TA-32：草稿发布后，该行的 task_version_id 已替换成正式版本号，
                # 按修订里保存的旧草稿标识就找不到行了。这不是"内容消失"，而是
                # "内容已正式发布"。改按 task_id 找同一条任务，并确认它现在确实
                # 已发布——找不到才算真的消失。
                draft_prefix = "TV-DRAFT-"
                if str(rev.task_version_id).startswith(draft_prefix):
                    task_id = str(rev.task_version_id)[len(draft_prefix):]
                    task = s.execute(select(PublishedTaskRow).where(
                        PublishedTaskRow.task_id == task_id)).scalars().first()
                    if task is not None and (task.status or "") == "published":
                        # 已发布内容本就冻结，且发布前已校验过指纹；这里不再比对。
                        return
        if task is None:
            raise ContractError(FailCode.FAIL_NOT_FOUND,
                                "bound task no longer exists: " + str(rev.task_version_id))
        current = task_content_fingerprint(task)
        if current != expected:
            raise ContractError(
                FailCode.FAIL_BUSINESS_VALIDATION,
                "bound task content changed after approval; re-approval is required",
                detail={"reason_code": "bound_content_changed",
                        "plan_id": plan.plan_id,
                        "revision_no": int(rev.revision_no or 0),
                        "task_version_id": rev.task_version_id,
                        "approved_fingerprint": expected,
                        "current_fingerprint": current})

    def _assert_still_effective(self, plan_id: str, revision_id: str,
                               decision_id: str, op: str) -> None:
        """跨域写入过程中重新确认：这次发布所依据的批准此刻仍然有效。"""
        from src.teaching.plan import (PlanService as _PS, PLAN_CANCELLED,
                                       PLAN_REJECTED, PLAN_PUBLISHED)
        try:
            with self.Session() as s:
                plan_row = s.execute(select(PlanRow).where(
                    PlanRow.plan_id == plan_id)).scalars().first()
                rev_row = s.execute(select(PlanRevisionRow).where(
                    PlanRevisionRow.revision_id == revision_id)).scalars().first()
                if plan_row is None or rev_row is None:
                    raise ContractError(FailCode.FAIL_DB,
                                        "plan or revision disappeared during publish")
                _PS.effective_approval(s, plan_row, rev_row, decision_id)
        except ContractError as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            reason = str(detail.get("reason_code", "revision_not_effective"))
            held = self._receipt_booking_ids(op)
            self._update_receipt(
                op, status=RECEIPT_PARTIAL,
                last_error="revoked during publish: " + reason)
            raise ContractError(
                FailCode.FAIL_BUSINESS_VALIDATION,
                "publish stopped: the approval is no longer effective (" + reason + ")",
                detail={"reason_code": reason, "operation_id": op,
                        "booking_ids": held,
                        "stopped_at_state": "partial"}) from None

    def _receipt_booking_ids(self, op: str) -> List[str]:
        with self.Session() as s:
            row = s.execute(select(PlanPublishReceiptRow).where(
                PlanPublishReceiptRow.operation_id == op)).scalars().first()
            return _loads(row.booking_ids_json, []) if row is not None else []

    @contextmanager
    def _guarded_core_publish(self, plan_id: str, revision_id: str, op: str,
                              decision_id: str = ""):
        """在**同一个事务**里完成：锁方案行 -> 确认仍有效 -> 执行核心写入。"""
        session = self.Session()
        s = session.__enter__()
        try:
            # TA-35：SQLite 必须先真的开始写事务，再读状态。
            from src.tasks.publish import _begin_write_transaction as _begin_write
            _begin_write(s)
            plan_row = s.execute(select(PlanRow).where(
                PlanRow.plan_id == plan_id).with_for_update()).scalars().first()
            if plan_row is None:
                raise ContractError(FailCode.FAIL_DB,
                                    "plan disappeared before core publish")
            status = plan_row.status or ""
            if status in ("cancelled", "rejected") or not int(
                    getattr(plan_row, "approved_revision_no", 0) or 0):
                held = self._receipt_booking_ids(op)
                raise _CancelledBeforePublish(
                    "plan was cancelled before publication could commit",
                    detail={"reason_code": "plan_cancelled",
                            "plan_id": plan_id,
                            "current_status": status,
                            "operation_id": op,
                            "booking_ids": held})
            rev_row = s.execute(select(PlanRevisionRow).where(
                PlanRevisionRow.revision_id == revision_id)).scalars().first()
            if rev_row is None or (rev_row.status or "") != "approved":
                raise ContractError(
                    FailCode.FAIL_BUSINESS_VALIDATION,
                    "revision is no longer approved at publication time",
                    detail={"reason_code": "revision_not_approved",
                            "plan_id": plan_id,
                            "current_status": (rev_row.status if rev_row else "missing")})
            self._assert_bound_content_in_session(s, plan_row, rev_row)
            yield s
            s.commit()
        except _CancelledBeforePublish as exc:
            s.rollback()
            self._update_receipt(
                op, status=RECEIPT_PARTIAL,
                last_error="cancelled before core publish; nothing exposed")
            raise ContractError(FailCode.FAIL_BUSINESS_VALIDATION,
                                exc.message, detail=exc.detail) from None
        except ContractError:
            s.rollback()
            raise
        except Exception as exc:  # noqa: BLE001
            s.rollback()
            raise ContractError(FailCode.FAIL_DB,
                                "core publish transaction rolled back: "
                                + type(exc).__name__ + ": " + str(exc)) from exc
        finally:
            session.__exit__(None, None, None)

    def _receipt_by_op(self, op: str):
        with self.Session() as s:
            return s.execute(select(PlanPublishReceiptRow).where(
                PlanPublishReceiptRow.operation_id == op)).scalars().first()

    def _assert_receipt_matches(self, receipt, plan, rev, decision_id: str) -> None:
        """命中既有回执时，必须确认它属于同一个目标。"""
        mismatch = ""
        if (receipt.plan_id or "") != (plan.plan_id or ""):
            mismatch = "plan_mismatch"
        elif (receipt.revision_id or "") != (rev.revision_id or ""):
            mismatch = "revision_mismatch"
        elif decision_id and (receipt.decision_id or "") != decision_id:
            mismatch = "decision_mismatch"
        if mismatch:
            raise ContractError(
                FailCode.FAIL_BUSINESS_VALIDATION,
                "operation_id is already bound to a different publish target: " + mismatch,
                detail={"reason_code": "operation_id_target_mismatch",
                        "mismatch": mismatch,
                        "bound_plan_id": receipt.plan_id or "",
                        "bound_revision_no": int(receipt.revision_no or 0),
                        "bound_decision_id": receipt.decision_id or "",
                        "requested_plan_id": plan.plan_id,
                        "requested_revision_no": int(rev.revision_no or 0)})

    def _origins_for(self, op: str) -> Dict[str, Any]:
        """本次发布登记的归属（booking_id -> origin）。**唯一**可信来源。"""
        from src.business.models import BookingOriginRow
        with self.business.Session() as s:
            rows = s.execute(select(BookingOriginRow).where(
                BookingOriginRow.operation_id == op)).scalars().all()
            return {r.booking_id: r for r in rows}

    def _write_bookings(self, ctx: TrustedContext, plan: PlanRow, rev: PlanRevisionRow,
                        holds: List[Dict[str, Any]], op: str,
                        on_progress=None, fault: str = "") -> List[str]:
        """业务域：为每条占用建一笔 pending 预约，归属与预约同事务登记。

        fault="after_first_booking" 只在测试/演示里使用：写完第一笔后立刻中断，
        用来复现「进程在首笔提交后退出」这一真实故障形态。它是**注入点**，
        不改变正常路径的任何行为。
        """
        from src.business.resource_tree import ResourceBookingInput

        ids: List[str] = []
        for index, hold in enumerate(holds):
            payload = ResourceBookingInput(
                operation_id=self.booking_child_key(op, index),
                resource_id=str(hold["resource_id"]),
                date=str(hold["date"]),
                start=str(hold["start"]),
                end=str(hold["end"]),
                purpose=(rev.summary or "")[:200],
            )

            if fault == "before_first_booking" and index == 0:
                # ---- 首笔**尚未创建**就中断 ----
                # 必须在 create 之前抛：库里一笔都不该有，但回执已建。
                # 恢复时要能区分「还没写」与「写了没登记」——前者幂等补写。
                raise ContractError(
                    FailCode.FAIL_DB,
                    "injected fault before the first booking was written")

            def _origin_hook(sess, booking_id: str, _i=index) -> None:
                from src.business.models import BookingOriginRow
                sess.add(BookingOriginRow(
                    booking_id=booking_id, operation_id=op,
                    revision_id=rev.revision_id or "", hold_index=int(_i),
                    class_id=plan.class_id, created_at=_now()))

            out = self.business.create_resource_booking(
                ctx, payload, class_id=plan.class_id, origin_hook=_origin_hook)
            ids.append(out.record_id)
            if on_progress is not None:
                on_progress(list(ids))
            if fault == "after_first_booking" and index == 0:
                # 首笔已提交，第二笔尚未创建：这正是「预约写一半」的库里形态。
                raise ContractError(
                    FailCode.FAIL_DB,
                    "injected fault after the first booking commit (partial state persisted)")
        return ids

    def _finish_without_publish(self, ctx: TrustedContext, op: str,
                                steps: List[str], booking_ids: List[str],
                                holds: List[Dict[str, Any]],
                                plan: Optional[PlanRow] = None,
                                rev: Optional[PlanRevisionRow] = None) -> Dict[str, Any]:
        """只有资源安排、没有任务内容的方案：业务域读回即完成。"""
        needs_booking = bool(holds)
        if not needs_booking:
            self._mark_committed(op, [], "")
            self._update_receipt(op, status=RECEIPT_COMMITTED,
                                 published_task_version_id="")
            return self.get_receipt(ctx, op)
        # TA-40（P1）：逐项核验归属，未登记的 ID 不算数。
        verified: List[str] = []
        if plan is not None and rev is not None:
            verified = self._read_bookings_back(ctx, plan, rev, op)
            missing_idx = self._missing_hold_indexes(plan, rev, op, verified)
            if missing_idx:
                self._update_receipt(
                    op, steps=steps, booking_ids=verified,
                    status=RECEIPT_PARTIAL,
                    last_error=("booking ownership incomplete: hold(s) %s have no "
                                "registered booking" % missing_idx)[:400])
                return self.get_receipt(ctx, op)
        else:
            verified = booking_ids
        if verified and STEP_BOOKING in steps:
            self._mark_committed(op, verified, "")
            self._update_receipt(op, status=RECEIPT_COMMITTED,
                                 published_task_version_id="")
            return self.get_receipt(ctx, op)
        self._update_receipt(op, steps=steps, booking_ids=verified,
                             status=RECEIPT_PARTIAL,
                             last_error="business step recorded but no booking read back")
        return self.get_receipt(ctx, op)

    def _publish_task_version(self, ctx: TrustedContext, plan: PlanRow,
                              rev: PlanRevisionRow, op: str,
                              receipt_created_at: str = "") -> str:
        """核心域：让修订绑定的内容成为该课次的正式版本，返回**最终**版本号。"""
        if not rev.task_version_id:
            return ""
        from sqlalchemy import select as _select
        with self._guarded_core_publish(plan.plan_id, rev.revision_id, op) as s:
            # TA-36：教师明确绑定的正式版本按输入复用。
            bound_formal = bool(rev.task_version_id) and not str(
                rev.task_version_id).startswith("TV-DRAFT-")
            if bound_formal:
                reuse = s.execute(_select(LessonTaskVersionRow).where(
                    LessonTaskVersionRow.task_version_id == rev.task_version_id,
                    LessonTaskVersionRow.lesson_id == plan.lesson_id)).scalars().first()
                if reuse is not None:
                    from src.contracts.class_ids import canonical as _canon
                    if _canon(str(reuse.class_id)) == _canon(str(plan.class_id)):
                        return str(reuse.task_version_id)

            already_rows = s.execute(_select(LessonTaskVersionRow).where(
                LessonTaskVersionRow.task_version_id == rev.task_version_id,
                LessonTaskVersionRow.lesson_id == plan.lesson_id)).scalars().all()
            own_key = str(op) + "-PUB"
            for row in already_rows:
                if (row.operation_id or "") == own_key:
                    return str(row.task_version_id)
                if not (row.operation_id or ""):
                    from src.persistence.models import PublishOperationRow as _POR
                    _probe_task = s.execute(_select(PublishedTaskRow).where(
                        PublishedTaskRow.task_version_id == rev.task_version_id)
                    ).scalars().first()
                    if _probe_task is None and str(
                            rev.task_version_id).startswith("TV-DRAFT-"):
                        _probe_task = s.execute(_select(PublishedTaskRow).where(
                            PublishedTaskRow.task_id == str(
                                rev.task_version_id)[len("TV-DRAFT-"):])).scalars().first()
                    _task_id = (_probe_task.task_id if _probe_task is not None else "")
                    bookkeeping = s.execute(_select(_POR).where(
                        _POR.task_id == _task_id)).scalars().all() if _task_id else []
                    if bookkeeping:
                        raise ContractError(
                            FailCode.FAIL_BUSINESS_VALIDATION,
                            "this task was published by another operation; the "
                            "interrupted publish must not claim it",
                            detail={"reason_code": "version_owned_by_other_operation",
                                    "task_version_id": row.task_version_id,
                                    "task_id": _task_id,
                                    "registered_operations": [
                                        b.operation_id for b in bookkeeping][:5],
                                    "operation_id": op})
                    return str(row.task_version_id)
                raise ContractError(
                    FailCode.FAIL_BUSINESS_VALIDATION,
                    "this task version was published by another operation; "
                    "the interrupted publish must not claim it",
                    detail={"reason_code": "version_owned_by_other_operation",
                            "task_version_id": row.task_version_id,
                            "own_operation_id": row.operation_id or "",
                            "expected_operation_id": own_key,
                            "operation_id": op})

            task = s.execute(_select(PublishedTaskRow).where(
                PublishedTaskRow.task_version_id == rev.task_version_id)).scalars().first()
            if task is None and str(rev.task_version_id).startswith("TV-DRAFT-"):
                task = s.execute(_select(PublishedTaskRow).where(
                    PublishedTaskRow.task_id == str(rev.task_version_id)[len("TV-DRAFT-"):])
                ).scalars().first()
            if task is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND,
                                    "bound task no longer exists: "
                                    + str(rev.task_version_id))
            if (task.status or "") == "published":
                pre = s.execute(_select(LessonTaskVersionRow).where(
                    LessonTaskVersionRow.lesson_id == plan.lesson_id,
                    LessonTaskVersionRow.source_task_id == task.task_id,
                    LessonTaskVersionRow.status.in_(("published", "superseded")))).scalars().all()
                for row in pre:
                    if (row.operation_id or "") == own_key:
                        return str(row.task_version_id)
                    if not (row.operation_id or ""):
                        continue
                    raise ContractError(
                        FailCode.FAIL_BUSINESS_VALIDATION,
                        "this lesson revision was created by another publish operation; "
                        "the interrupted publish must not claim it",
                        detail={"reason_code": "version_owned_by_other_operation",
                                "task_version_id": row.task_version_id,
                                "own_operation_id": row.operation_id or "",
                                "expected_operation_id": own_key,
                                "operation_id": op})
                return str(self._register_lesson_revision(s, ctx, plan, task, rev, op))
            out = self.publish_service.publish_task(
                ctx, str(task.task_id), operation_id=op + "-PUB",
                lesson_id=plan.lesson_id, session=s)
            return str(out.get("task_version_id") or "")

    def _register_lesson_revision(self, s, ctx: TrustedContext, plan: PlanRow,
                                  task, rev: PlanRevisionRow,
                                  op: str = "") -> str:
        """把一条**已发布**任务登记为本课次的下一修订 —— 在当前持锁事务内。"""
        from sqlalchemy import func as _func
        from src.persistence.models import AuditRecordRow
        now = _now()
        if task is None or not getattr(task, "task_version_id", ""):
            raise ContractError(FailCode.FAIL_DB,
                                "published task has no task_version_id")
        if (task.status or "") != "published":
            raise ContractError(
                FailCode.FAIL_VERSION_CONFLICT,
                "only a published task can become a lesson revision",
                detail={"task_id": task.task_id, "status": task.status or ""})
        existing = s.execute(select(LessonTaskVersionRow).where(
            LessonTaskVersionRow.task_version_id == task.task_version_id,
            LessonTaskVersionRow.lesson_id == plan.lesson_id)).scalars().first()
        if existing is not None:
            return str(existing.task_version_id)
        max_no = s.execute(select(_func.max(LessonTaskVersionRow.revision_no)).where(
            LessonTaskVersionRow.lesson_id == plan.lesson_id)).scalar()
        revision_no = int(max_no or 0) + 1
        s.execute(
            LessonTaskVersionRow.__table__.update().where(
                LessonTaskVersionRow.lesson_id == plan.lesson_id,
                LessonTaskVersionRow.status == "published",
            ).values(status="superseded"))
        row = LessonTaskVersionRow(
            revision_id=new_business_id("LTV-"), lesson_id=plan.lesson_id,
            class_id=plan.class_id, revision_no=revision_no,
            task_version_id=task.task_version_id,
            published_task_id=task.published_task_id or "",
            source_task_id=task.task_id, status="published",
            operation_id=(str(op) + "-PUB") if op else None,
            published_by=ctx.user_id, published_at=now, created_at=now)
        s.add(row)
        s.add(AuditRecordRow(
            record_id=row.revision_id, operation_id=new_business_id("OP-PLAN-PUB-"),
            actor_hash=ctx.user_hash(), action="TEACHER_PUBLISH_LESSON_REVISION",
            trace_id=ctx.trace_id, created_at=now))
        s.flush()
        return str(row.task_version_id)

    def _task_id_for_version(self, task_version_id: str) -> str:
        """由 task_version_id 找回发布入口需要的 task_id。"""
        with self.Session() as s:
            row = s.execute(select(PublishedTaskRow).where(
                PublishedTaskRow.task_version_id == task_version_id)).scalars().first()
        if row is None:
            raise ContractError(FailCode.FAIL_NOT_FOUND,
                                "unknown task_version_id: " + str(task_version_id))
        return str(row.task_id)

    @staticmethod
    def booking_child_key(op: str, index: int) -> str:
        """本次发布第 index 笔预约的精确子操作键（仅用于幂等去重）。"""
        return str(op) + "#" + str(int(index))

    # ------------------------------------------------------------------
    # TA-40 L2：占用项分类（尚未创建 / 已创建且可信 / 已创建但不可用 / 归属不明）
    # ------------------------------------------------------------------
    #: 仍然占用资源的预约状态（与 booking_slots.OCCUPYING_STATUSES 同源）。
    #: 判定「这笔占用还有效吗」只能用这个集合：released/cancelled/rejected
    #: 都已经把资源还回去了，不能再当作发布所需的占用。
    HOLDING_STATUSES = ("pending", "approved", "in_use", "completed")

    def _classify_holds(self, ctx: TrustedContext, plan: PlanRow,
                        rev: PlanRevisionRow, op: str) -> Dict[str, List[int]]:
        """把修订里的每条占用分成四类，供对账与发布分别处置。

        为什么必须分类而不是简单地「缺归属就报错」：
          * 首笔预约**还没写**时（进程在写入前退出），这一项是没有登记的，
            但它并非「不可信」——它压根还不存在，正确动作是**幂等补写**；
          * 已经写进去、只是登记缺失的项，才是真的「归属不明」，必须保留
            待核查，不能拿回执里的 ID 去释放别人的占用；
          * 写了但已被取消/释放的项，归属仍然可信（历史可查），但**不再是
            发布所需的占用**，必须拦下正式写入。

        返回 {"missing": [...], "unverified": [...], "released": [...],
              "ok": [...]}，元素都是 0 基的 hold_index。
        """
        from src.business.models import BookingRow

        holds = _loads(rev.holds_json, [])
        result: Dict[str, List[int]] = {"missing": [], "unverified": [],
                                        "released": [], "ok": []}
        if not holds:
            return result

        origins = self._origins_for(op)
        by_index: Dict[int, Any] = {}
        for bid, origin in origins.items():
            idx = int(getattr(origin, "hold_index", -1))
            if idx >= 0:
                by_index.setdefault(idx, (bid, origin))

        with self.business.Session() as s:
            for i in range(len(holds)):
                hit = by_index.get(i)
                if hit is None:
                    # 没有任何归属登记：要么从没写过，要么写了却没登记上。
                    # 下一步用**精确子键**去业务库里确认它到底存不存在。
                    existing = self._booking_by_child_key(op, i)
                    if existing is None:
                        result["missing"].append(i)
                    else:
                        result["unverified"].append(i)
                    continue
                bid, _origin = hit
                row = s.execute(select(BookingRow).where(
                    BookingRow.booking_id == bid)).scalars().first()
                if row is None or str(row.class_id or "") != str(plan.class_id or ""):
                    result["unverified"].append(i)
                    continue
                if str(row.status or "") not in self.HOLDING_STATUSES:
                    # 归属可信，但资源已经还回去了：不能当发布所需的占用。
                    result["released"].append(i)
                    continue
                result["ok"].append(i)
        return result

    def _verified_booking_ids(self, plan: PlanRow, rev: PlanRevisionRow,
                              op: str) -> List[str]:
        """归属登记里**已验证**的预约 ID（按 hold_index 升序）。"""
        from src.business.models import BookingRow
        holds = _loads(rev.holds_json, [])
        if not holds:
            return []
        origins = self._origins_for(op)
        if not origins:
            return []
        with self.business.Session() as s:
            rows = s.execute(select(BookingRow).where(
                BookingRow.booking_id.in_(list(origins.keys())))).scalars().all()
            by_id = {r.booking_id: r for r in rows}
        out: List[str] = []
        for i in range(len(holds)):
            for bid, origin in origins.items():
                if int(getattr(origin, "hold_index", -1)) != i:
                    continue
                row = by_id.get(bid)
                if row is None:
                    continue
                if str(row.class_id or "") != str(plan.class_id or ""):
                    continue
                out.append(bid)
        return out

    def _backfill_missing_holds(self, ctx: TrustedContext, plan: PlanRow,
                                rev: PlanRevisionRow, op: str,
                                indexes: List[int]) -> List[str]:
        """幂等补写「尚未创建」的占用项，返回本次补写成功的预约 ID。

        安全边界（这是本修复的核心，不能放松）：
          * 只补**精确子键不存在**的项，已有记录的同键项走幂等命中；
          * 补写走与首次发布**完全相同**的 create_resource_booking，
            归属登记在同一个事务里完成（origin_hook），失败整笔回滚；
          * 冲突/检修导致某笔补不上时，**不**声称成功，交给后面的分类
            重新判定，回执停在 partial。
        因此重复对账不会产生第二组预约：子键是唯一幂等键。
        """
        from src.business.resource_tree import ResourceBookingInput

        holds = _loads(rev.holds_json, [])
        written: List[str] = []
        for index in indexes:
            if index < 0 or index >= len(holds):
                continue
            hold = holds[index]
            payload = ResourceBookingInput(
                operation_id=self.booking_child_key(op, index),
                resource_id=str(hold["resource_id"]),
                date=str(hold["date"]),
                start=str(hold["start"]),
                end=str(hold["end"]),
                purpose=(rev.summary or "")[:200],
            )

            def _origin_hook(sess, booking_id: str, _i=index) -> None:
                from src.business.models import BookingOriginRow
                if not sess.query(BookingOriginRow).filter_by(
                        booking_id=booking_id).first():
                    sess.add(BookingOriginRow(
                        booking_id=booking_id, operation_id=op,
                        revision_id=rev.revision_id or "", hold_index=int(_i),
                        class_id=plan.class_id, created_at=_now()))

            try:
                out = self.business.create_resource_booking(
                    ctx, payload, class_id=plan.class_id, origin_hook=_origin_hook)
                written.append(out.record_id)
            except ContractError:
                # 补不上就如实停在这里：不吞异常语义，也不伪造归属。
                continue
        return written

    def _booking_by_child_key(self, op: str, index: int):
        """按**精确子键**查业务库里的预约；不存在返回 None。

        只认精确相等，绝不用 `op + "-%"` 前缀匹配——前缀不是归属，
        `OPX` 会把 `OPX-ALT` 的预约算成自己的（TA-33 的 P1）。
        """
        from src.business.models import BookingRow
        with self.business.Session() as s:
            return s.execute(select(BookingRow).where(
                BookingRow.operation_id == self.booking_child_key(op, index)
            )).scalars().first()

    def _read_bookings_back(self, ctx: TrustedContext, plan: PlanRow,
                            rev: PlanRevisionRow, op: str) -> List[str]:
        """业务域读回：**只认服务端登记的归属**（booking_origins）。"""
        from src.business.models import BookingRow
        holds = _loads(rev.holds_json, [])
        if not holds:
            return []
        origins = self._origins_for(op)
        if not origins:
            return []
        with self.business.Session() as s:
            rows = s.execute(select(BookingRow).where(
                BookingRow.booking_id.in_(list(origins.keys())))).scalars().all()
            by_id = {r.booking_id: r for r in rows}
        out: List[str] = []
        for i in range(len(holds)):
            for bid, origin in origins.items():
                if int(getattr(origin, "hold_index", -1)) != i:
                    continue
                row = by_id.get(bid)
                if row is None:
                    continue
                if str(row.class_id or "") != str(plan.class_id or ""):
                    continue
                out.append(bid)
        return out

    def _missing_hold_indexes(self, plan: PlanRow, rev: PlanRevisionRow,
                              op: str, verified: List[str]) -> List[int]:
        """修订里**没有**匹配到已登记预约的占用序号（0 基）。"""
        holds = _loads(rev.holds_json, [])
        if not holds:
            return []
        origins = self._origins_for(op)
        matched = {int(getattr(o, "hold_index", -1))
                   for bid, o in origins.items() if bid in verified}
        return [i for i in range(len(holds)) if i not in matched]

    def _read_published_back(self, plan: PlanRow, rev: PlanRevisionRow,
                             expected: str = "", op: str = "") -> str:
        """核心域读回：这一条修订对应的内容是否已登记为该课次的正式版本。"""
        if not rev.task_version_id and not expected:
            return ""
        if rev.task_version_id and not str(rev.task_version_id).startswith("TV-DRAFT-"):
            with self.Session() as s:
                reuse = s.execute(select(LessonTaskVersionRow).where(
                    LessonTaskVersionRow.task_version_id == rev.task_version_id,
                    LessonTaskVersionRow.lesson_id == plan.lesson_id)).scalars().first()
            if reuse is not None:
                return str(reuse.task_version_id)
        with self.Session() as s:
            for wanted in (expected, rev.task_version_id):
                if not wanted:
                    continue
                rows = s.execute(select(LessonTaskVersionRow).where(
                    LessonTaskVersionRow.lesson_id == plan.lesson_id,
                    LessonTaskVersionRow.task_version_id == wanted)).scalars().all()
                for row in rows:
                    row_op = row.operation_id or ""
                    if op and row_op:
                        if row_op != str(op) + "-PUB":
                            continue
                        return row.task_version_id
                    if op and not row_op:
                        continue
                    return row.task_version_id
            return ""

    def _ensure_receipt(self, ctx: TrustedContext, plan: PlanRow,
                        rev: PlanRevisionRow, decision_id: str,
                        op: str) -> Tuple[PlanPublishReceiptRow, bool]:
        """登记回执；已存在则返回既有行并标记 replay。"""
        with self.Session() as s:
            existing = s.execute(select(PlanPublishReceiptRow).where(
                PlanPublishReceiptRow.operation_id == op)).scalars().first()
            if existing is not None:
                return existing, True
            now = _now()
            row = PlanPublishReceiptRow(
                operation_id=op, plan_id=plan.plan_id,
                revision_no=int(rev.revision_no), revision_id=rev.revision_id,
                decision_id=decision_id or "", class_id=plan.class_id,
                status=RECEIPT_PENDING, booking_ids_json="[]",
                published_task_version_id="", last_error="", steps_json="[]",
                created_at=now, updated_at=now)
            try:
                s.add(row)
                s.commit()
            except Exception:
                s.rollback()
                again = s.execute(select(PlanPublishReceiptRow).where(
                    PlanPublishReceiptRow.operation_id == op)).scalars().first()
                if again is not None:
                    return again, True
                raise
            return row, False

    def _update_receipt(self, op: str, **fields) -> None:
        with self.Session() as s:
            row = s.execute(select(PlanPublishReceiptRow).where(
                PlanPublishReceiptRow.operation_id == op)).scalars().first()
            if row is None:
                return
            if "steps" in fields:
                row.steps_json = json.dumps(list(fields.pop("steps")), ensure_ascii=False)
            if "booking_ids" in fields:
                row.booking_ids_json = json.dumps(list(fields.pop("booking_ids")),
                                                  ensure_ascii=False)
            for key, value in fields.items():
                setattr(row, key, value)
            row.updated_at = _now()
            s.commit()

    def _mark_committed(self, op: str, booking_ids: List[str],
                        published: str) -> None:
        from sqlalchemy import update as _update
        with self.Session() as s:
            row = s.execute(select(PlanPublishReceiptRow).where(
                PlanPublishReceiptRow.operation_id == op)).scalars().first()
            if row is None:
                return
            row.status = RECEIPT_COMMITTED
            row.booking_ids_json = json.dumps(list(booking_ids), ensure_ascii=False)
            row.published_task_version_id = published
            row.last_error = ""
            row.updated_at = _now()
            if row.decision_id:
                s.execute(
                    _update(TeacherDecisionRow)
                    .where(
                        TeacherDecisionRow.decision_id == row.decision_id,
                        TeacherDecisionRow.decision == "approve",
                        TeacherDecisionRow.status != "revoked",
                    )
                    .values(status="committed", committed=1,
                            committed_task_version_id=published))
            from src.teaching.plan import (PLAN_CANCELLED as _CANC,
                                           PLAN_REJECTED as _REJ,
                                           PLAN_PUBLISHED as _PUB)
            s.execute(
                _update(PlanRow)
                .where(
                    PlanRow.plan_id == row.plan_id,
                    PlanRow.status.notin_((_CANC, _REJ)),
                    PlanRow.approved_revision_no == int(row.revision_no or 0),
                )
                .values(status=_PUB))
            s.commit()

    @staticmethod
    def _receipt_view(row: PlanPublishReceiptRow) -> Dict[str, Any]:
        return {
            "operation_id": row.operation_id,
            "plan_id": row.plan_id,
            "revision_no": int(row.revision_no or 0),
            "revision_id": row.revision_id,
            "decision_id": row.decision_id or "",
            "class_id": row.class_id,
            "status": row.status or RECEIPT_PENDING,
            "booking_ids": _loads(row.booking_ids_json, []),
            "published_task_version_id": row.published_task_version_id or "",
            "last_error": row.last_error or "",
            "steps": _loads(row.steps_json, []),
            "created_at": row.created_at or "",
            "updated_at": row.updated_at or "",
        }

    def _load_plan_revision(self, ctx: TrustedContext, plan_id: str,
                            revision_no: int):
        from src.contracts.class_ids import canonical
        with self.Session() as s:
            plan = s.execute(select(PlanRow).where(
                PlanRow.plan_id == plan_id)).scalars().first()
            if plan is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND,
                                    "unknown plan_id: " + str(plan_id))
            if not ctx.is_teacher() or not ctx.has_class(plan.class_id):
                raise ContractError(FailCode.FAIL_AUTHZ,
                                    "class_id is not in the teacher class_scope_ids")
            rev = s.execute(select(PlanRevisionRow).where(
                PlanRevisionRow.plan_id == plan_id,
                PlanRevisionRow.revision_no == int(revision_no))).scalars().first()
            if rev is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND,
                                    "unknown revision_no: " + str(revision_no))
            _ = canonical
            return plan, rev
