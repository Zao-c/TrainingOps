# -*- coding: utf-8 -*-
"""教学方案发布、恢复与补偿的跨库协调。

core 与 business 分别持久化任务版本和资源预约。发布先登记回执，
逐步执行并读回实际结果；重试沿用同一操作键。回执保存执行进度，
partial 表示仍需恢复或补偿的状态。预约与内容模块承担各自的业务规则，
协调器负责执行顺序、审批复核、核心事务及回执状态推进。
"""
from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from src.contracts import ContractError, FailCode, TrustedContext
from src.shared.ids import new_business_id
from src.persistence.models import PlanRevisionRow, PlanRow, PublishedTaskRow

from src.teaching.plan_bookings import PlanBookings
from src.teaching.plan_content import PlanContent
from src.teaching.publish_receipts import (
    PublishReceipts, decode_list, require_plan_scope,
    RECEIPT_PENDING, RECEIPT_PARTIAL, RECEIPT_COMMITTED, RECEIPT_FAILED,
    RECEIPT_COMPENSATED, STEP_BOOKING, STEP_PUBLISH,
)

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


class PlanPublishCoordinator:
    """协调预约、内容与回执模块，落实教师批准的指定方案修订。"""

    def __init__(self, core_session_factory: sessionmaker, business_service,
                 lesson_service, plan_session_factory: Optional[sessionmaker] = None,
                 publish_service=None):
        self.Session = core_session_factory
        self.plan_Session = plan_session_factory or core_session_factory
        self.business = business_service
        self.bookings = PlanBookings(business_service)
        self.lessons = lesson_service
        # 草稿发布与课次修订登记由 PublishService 在同一事务完成。
        if publish_service is None:
            from src.tasks.publish import PublishService
            publish_service = PublishService(core_session_factory)
        self.publish_service = publish_service
        self.content = PlanContent(core_session_factory, publish_service)
        self.receipts = PublishReceipts(core_session_factory)

    # 保留既有子键接口，具体规则由预约模块维护。
    booking_child_key = staticmethod(PlanBookings.booking_child_key)
    HOLDING_STATUSES = PlanBookings.HOLDING_STATUSES

    def get_receipt(self, ctx: TrustedContext, operation_id: str) -> Dict[str, Any]:
        return self.receipts.get_receipt(ctx, operation_id)

    def list_receipts(self, ctx: TrustedContext, plan_id: str) -> List[Dict[str, Any]]:
        return self.receipts.list_receipts(ctx, plan_id)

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
        # 读取指定修订，确认审批仍然生效。
        plan, rev, approval = self._load_effective_revision(
            ctx, plan_id, revision_no, decision_id)

        op = (operation_id or "").strip() or new_business_id("OP-PUB-")

        # 幂等键绑定具体方案、修订和审批。
        existing_op = self.receipts.find(op)
        if existing_op is not None:
            self.receipts.assert_matches(existing_op, plan, rev, decision_id or "")

        if fault == "before_receipt":
            raise ContractError(FailCode.FAIL_DB,
                                "injected fault before receipt registration")

        # 模拟审批提交后、登记发布回执前中断。
        if fault == "after_decision_before_receipt":
            raise ContractError(FailCode.FAIL_DB,
                                "injected fault after decision commit, before receipt")

        # 回执绑定服务端确认的审批决定。
        approved_decision_id = approval.decision_id
        receipt, replay = self.receipts.ensure(plan, rev, approved_decision_id, op)
        if replay and (receipt.status or "") == RECEIPT_COMMITTED:
            # 已完成的回执直接返回原结果：重试不该重跑，也不该产生第二组写入。
            return self.receipts.view(receipt)

        steps = decode_list(receipt.steps_json)
        holds = decode_list(rev.holds_json)
        booking_ids = decode_list(receipt.booking_ids_json)

        # 创建预约前核验审批内容指纹。
        with self.Session() as session:
            self.content.assert_bound_content_unchanged(session, plan, rev)

        # ---- 3. business：按修订里的占用建预约 ----
        if STEP_BOOKING not in steps:
            def _progress(written: List[str]) -> None:
                # 已经提交的预约立刻落进回执：后续任何失败都不能让它"消失"。
                self.receipts.update(op, booking_ids=written)

            try:
                created = self.bookings.write_bookings(
                    ctx, plan, rev, holds, op, on_progress=_progress,
                    fault=(fault or ""))
                booking_ids = created
                # 有资源占用的方案才登记预约步骤。
                if holds:
                    steps = steps + [STEP_BOOKING]
                self.receipts.update(op, steps=steps, booking_ids=booking_ids,
                                     status=RECEIPT_PENDING)
            except ContractError:
                # 以实际已提交的预约区分 partial 与 failed。
                written = self.bookings.verified_booking_ids(plan, holds, op)
                if written:
                    self.receipts.update(
                        op, booking_ids=written, status=RECEIPT_PARTIAL,
                        last_error="business domain refused part of the batch; "
                                   "%d booking(s) already held" % len(written))
                else:
                    self.receipts.update(op, status=RECEIPT_FAILED,
                                         last_error="business domain refused the booking")
                raise
            except Exception as exc:  # noqa: BLE001
                written = self.bookings.verified_booking_ids(plan, holds, op)
                self.receipts.update(
                    op, booking_ids=written,
                    status=RECEIPT_PARTIAL if written else RECEIPT_FAILED,
                    last_error=str(exc)[:400])
                raise ContractError(FailCode.FAIL_DB,
                                    "business domain write failed: " + str(exc)) from None

        # 正式发布前核验所有预约，包括历史回执已登记的步骤。
        if holds:
            # 同时核验归属与有效占用，并保留待核查的预约 ID。
            classes = self.bookings.classify_holds(plan, holds, op)
            verified_now = self.bookings.verified_booking_ids(plan, holds, op)
            keep_ids = list(verified_now) + [b for b in booking_ids
                                             if b not in verified_now]
            missing = classes["missing"]
            unverified = classes["unverified"]
            if missing or unverified:
                indexes = missing or unverified
                problem = ("no registered booking" if missing
                           else "a booking but no trusted origin")
                self.receipts.update(
                    op, steps=steps, booking_ids=keep_ids,
                    status=RECEIPT_PARTIAL,
                    last_error=("booking ownership incomplete: hold(s) %s have %s"
                                % (indexes, problem))[:400])
                raise ContractError(
                    FailCode.FAIL_BUSINESS_VALIDATION,
                    "booking ownership could not be verified before publishing",
                    detail={"reason_code": "booking_ownership_unverified",
                            "plan_id": plan.plan_id,
                            "operation_id": op,
                            "missing_hold_indexes": indexes,
                            "booking_ids": keep_ids})
            # 已释放占用使用独立错误码，供调用方重新安排资源。
            if classes["released"]:
                self.receipts.update(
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
                self.receipts.update(op, booking_ids=booking_ids)
        if fault == "after_booking":
            # 业务域已写入并提交，核心域还没动：这是必须被如实报成 partial 的形态。
            self.receipts.update(op, steps=steps, booking_ids=booking_ids,
                                 status=RECEIPT_PARTIAL,
                                 last_error="injected fault after business write")
            raise ContractError(FailCode.FAIL_DB,
                                "injected fault after business write (partial state persisted)")

        # 跨库写入之间重验审批；撤销时保留已有预约供补偿。
        self._assert_still_effective(plan.plan_id, rev.revision_id, approval.decision_id, op)

        # 仅绑定任务内容的方案需要正式版本登记。
        published_task_version_id = receipt.published_task_version_id or ""
        if not rev.task_version_id:
            return self._finish_without_publish(ctx, op, steps, booking_ids,
                                                decode_list(rev.holds_json),
                                                plan=plan, rev=rev)
        if STEP_PUBLISH not in steps:
            try:
                published_task_version_id = self._publish_task_version(
                    ctx, plan, rev, op)
                steps = steps + [STEP_PUBLISH]
                self.receipts.update(op, steps=steps,
                                     published_task_version_id=published_task_version_id,
                                     status=RECEIPT_PARTIAL)
            except ContractError:
                self.receipts.update(op, steps=steps, booking_ids=booking_ids,
                                     status=RECEIPT_PARTIAL,
                                     last_error="core publish refused; bookings kept")
                raise
            except Exception as exc:  # noqa: BLE001
                self.receipts.update(op, steps=steps, booking_ids=booking_ids,
                                     status=RECEIPT_PARTIAL,
                                     last_error=str(exc)[:400])
                raise ContractError(FailCode.FAIL_DB,
                                    "core publish failed after business write: "
                                    + str(exc)) from None

        if fault == "after_publish":
            self.receipts.update(op, steps=steps, booking_ids=booking_ids,
                                 status=RECEIPT_PARTIAL,
                                 last_error="injected fault after core publish")
            raise ContractError(FailCode.FAIL_DB,
                                "injected fault after core publish (partial state persisted)")

        # 核心写入后再确认审批，保护并发撤销的方案状态。
        self._assert_still_effective(plan.plan_id, rev.revision_id, approval.decision_id, op)

        # 最终读回前再次核验批准内容。
        with self.Session() as session:
            self.content.assert_bound_content_unchanged(session, plan, rev)

        # ---- 5. 两域都读回，才报告成功 ----
        return self._reconcile(ctx, op)

    # ------------------------------------------------------------------
    # 对账（重启恢复与半成功的收敛入口）
    # ------------------------------------------------------------------
    def reconcile(self, ctx: TrustedContext, operation_id: str, *,
                  plan_id: str = "") -> Dict[str, Any]:
        """把回执推向它应有的状态：**只补未完成的步骤**，再以读回结果定论。

        为什么不能只读：半成功的回执里"核心域未发布"是未完成的工作，只读一遍
        永远读不回来，于是对账成了空转——重启恢复也就无从谈起（实测发现的）。
        补写沿用同一 operation_id 与同一组步骤记录，因此不会重复建预约。

        仍然不重做已完成的工作：已经记在 steps 里的步骤直接跳过。
        """
        with self.Session() as s:
            receipt, plan = self.receipts.load_authorized(s, ctx, operation_id, plan_id)
            rev = s.execute(select(PlanRevisionRow).where(
                PlanRevisionRow.revision_id == receipt.revision_id)).scalars().first()
            steps = decode_list(receipt.steps_json)
            booking_ids = decode_list(receipt.booking_ids_json)
            status = receipt.status or RECEIPT_PENDING
        if rev is None:
            raise ContractError(FailCode.FAIL_DB,
                                "receipt points at a missing plan/revision")
        if status == RECEIPT_COMMITTED:
            return self.get_receipt(ctx, operation_id)

        # 恢复补写沿用首次发布的内容指纹规则。
        try:
            with self.Session() as session:
                self.content.assert_bound_content_unchanged(session, plan, rev)
        except ContractError as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            self.receipts.update(
                operation_id, status=RECEIPT_FAILED,
                last_error="bound content changed: "
                           + str(detail.get("reason_code", "bound_content_changed")))
            raise ContractError(
                FailCode.FAIL_BUSINESS_VALIDATION,
                "reconcile refused: bound content changed after approval",
                detail=dict(detail, operation_id=operation_id,
                            booking_ids=booking_ids)) from None

        # 补写前确认回执绑定的审批仍然生效。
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
            self.receipts.update(operation_id, status=RECEIPT_FAILED,
                                 last_error="approval no longer effective: "
                                            + str(detail.get("reason_code", "")))
            raise ContractError(
                FailCode.FAIL_BUSINESS_VALIDATION,
                "receipt can no longer be completed: "
                + str(detail.get("reason_code", "revision_not_effective")),
                detail=dict(detail, operation_id=operation_id,
                            booking_ids=decode_list(receipt.booking_ids_json))) from None

        # 仅补写缺失预约；已有预约的归属异常保留待核查。
        holds = decode_list(rev.holds_json)
        if holds:
            classes = self.bookings.classify_holds(plan, holds, operation_id)
            if classes["missing"]:
                self.bookings.backfill_missing_holds(
                    ctx, plan, rev, holds, operation_id, classes["missing"])
                classes = self.bookings.classify_holds(plan, holds, operation_id)
            found_now = self.bookings.verified_booking_ids(plan, holds, operation_id)
            # 保留「已验证 + 待核查」全集：覆盖成子集会让后续补偿读不到待核查项。
            keep_ids = list(found_now) + [b for b in booking_ids
                                          if b not in found_now]
            if sorted(keep_ids) != sorted(booking_ids):
                booking_ids = keep_ids
                self.receipts.update(operation_id, booking_ids=booking_ids)
            if classes["missing"] or classes["unverified"] or classes["released"]:
                self.receipts.update(
                    operation_id, steps=steps, booking_ids=booking_ids,
                    status=RECEIPT_PARTIAL,
                    last_error=("booking hold(s) not usable: missing=%s "
                                "unverified=%s released=%s" %
                                (classes["missing"], classes["unverified"],
                                 classes["released"]))[:400])
                return self.get_receipt(ctx, operation_id)

            # 所有占用均已读回并核验，直接记录完成步骤。
            if STEP_BOOKING not in steps:
                steps = steps + [STEP_BOOKING]
                self.receipts.update(operation_id, steps=steps, booking_ids=booking_ids)

        if rev.task_version_id and STEP_PUBLISH not in steps:
            # 核心事务可能已提交：优先按任务及操作身份读回版本。
            already = self.content.find_published_by_task(plan, rev, operation_id)
            if already:
                steps = steps + [STEP_PUBLISH]
                self.receipts.update(operation_id, steps=steps,
                                     published_task_version_id=already)
            else:
                published = self._publish_task_version(ctx, plan, rev, operation_id)
                steps = steps + [STEP_PUBLISH]
                self.receipts.update(operation_id, steps=steps,
                                     published_task_version_id=published)
        return self._reconcile(ctx, operation_id)

    def _reconcile(self, ctx: TrustedContext, operation_id: str) -> Dict[str, Any]:
        with self.Session() as s:
            receipt, plan = self.receipts.load_authorized(s, ctx, operation_id)
            rev = s.execute(select(PlanRevisionRow).where(
                PlanRevisionRow.revision_id == receipt.revision_id)).scalars().first()
            if rev is None:
                raise ContractError(FailCode.FAIL_DB,
                                    "receipt points at a missing plan/revision")
            steps = decode_list(receipt.steps_json)
            booking_ids = decode_list(receipt.booking_ids_json)
            published = receipt.published_task_version_id or ""

        # 只核验修订所需的预约。
        holds = decode_list(rev.holds_json)
        needs_booking_any = bool(holds)
        if needs_booking_any:
            found = self.bookings.verified_booking_ids(plan, holds, operation_id)
            classes = self.bookings.classify_holds(plan, holds, operation_id)
            # 保留已验证与待核查预约的完整集合。
            keep_ids = list(found) + [b for b in booking_ids if b not in found]
            missing_idx = classes["missing"]
            if missing_idx:
                self.receipts.update(
                    operation_id, steps=steps, booking_ids=keep_ids,
                    status=RECEIPT_PARTIAL,
                    last_error=("booking ownership incomplete: hold(s) %s "
                                "have no registered booking" % missing_idx)[:400])
                return self.get_receipt(ctx, operation_id)
            # 历史归属与当前占用状态分别核验。
            blocking = classes["unverified"] + classes["released"]
            if blocking:
                self.receipts.update(
                    operation_id, steps=steps, booking_ids=keep_ids,
                    status=RECEIPT_PARTIAL,
                    last_error=("booking hold(s) not usable: unverified=%s released=%s"
                                % (classes["unverified"], classes["released"]))[:400])
                return self.get_receipt(ctx, operation_id)
            if found:
                if sorted(keep_ids) != sorted(booking_ids):
                    self.receipts.update(operation_id, booking_ids=keep_ids)
                booking_ids = keep_ids
            elif STEP_BOOKING in steps:
                # 记了步骤却读不回：这是"声称写入但实际没有"的不一致，必须暴露。
                self.receipts.update(operation_id, status=RECEIPT_PARTIAL,
                                     last_error="business step recorded but no booking read back")
                return self.get_receipt(ctx, operation_id)

        # 按修订实际需要核验正式版本。
        needs_publish = bool(rev.task_version_id)
        if needs_publish and (STEP_PUBLISH in steps or published):
            back = self.content.read_published_back(plan, rev, published, operation_id)
            if not back:
                # 回执可能缺版本号，按稳定任务身份和发布操作找回。
                back = self.content.find_published_by_task(plan, rev, operation_id)
            if back:
                published = back
                self.receipts.update(operation_id,
                                     published_task_version_id=published)
            elif STEP_PUBLISH in steps:
                self.receipts.update(operation_id, status=RECEIPT_PARTIAL,
                                     last_error="publish step recorded but no revision read back")
                return self.get_receipt(ctx, operation_id)

        # 两域均以修订要求的实际完成情况为准。
        needs_booking = bool(holds)
        have_booking = bool(booking_ids) if needs_booking else True
        have_publish = bool(published) if needs_publish else True
        both = have_booking and have_publish
        if both:
            # 两域都读回：这才允许报告成功，并把决定行标记为已提交。
            self.receipts.mark_committed(operation_id, booking_ids, published)
        else:
            self.receipts.update(operation_id, steps=steps,
                                 booking_ids=booking_ids,
                                 published_task_version_id=published,
                                 status=RECEIPT_PARTIAL)
        return self.get_receipt(ctx, operation_id)

    # ------------------------------------------------------------------
    # 补偿：撤销已发布的方案，回收两域已写入的事实
    # ------------------------------------------------------------------
    def compensate(self, ctx: TrustedContext, operation_id: str, *,
                  plan_id: str = "") -> Dict[str, Any]:
        """补偿已撤销方案的预约占用，保留正式课次版本及历史记录。

        已释放预约保持原状态；失败和待核查项保留在回执中供重试。
        """
        with self.Session() as s:
            receipt, plan = self.receipts.load_authorized(s, ctx, operation_id, plan_id)
            booking_ids = decode_list(receipt.booking_ids_json)
            published = receipt.published_task_version_id or ""
            steps = decode_list(receipt.steps_json)
            plan_status = plan.status or ""
            approved_no = int(getattr(plan, "approved_revision_no", 0) or 0)
            rev = s.execute(select(PlanRevisionRow).where(
                PlanRevisionRow.revision_id == receipt.revision_id)).scalars().first()

        # 预约归属以 booking_origins 为准；回执 ID 仅用于保留待核查项。
        verified: List[str] = []
        if rev is not None:
            verified = self.bookings.verified_booking_ids(
                plan, decode_list(rev.holds_json), operation_id)
        # 持久保留待核查 ID，供后续补偿重试。
        unverified = [b for b in booking_ids if b not in verified]
        if verified or unverified:
            # 回执里持久保存"全部已知 ID"，避免下次调用丢失待核查项。
            keep = verified + unverified
            if sorted(keep) != sorted(booking_ids):
                booking_ids = keep
                self.receipts.update(operation_id, booking_ids=booking_ids)

        from src.teaching.plan import PLAN_CANCELLED, PLAN_REJECTED
        # 仅撤销或拒绝且审批失效的方案允许补偿。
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

        released, failed = self.bookings.release_verified(ctx, operation_id, verified)

        # 补偿完成要求逐项覆盖原修订的占用，且所有释放均成功。
        expected_holds = decode_list(rev.holds_json) if rev is not None else []
        missing = max(0, len(expected_holds) - len(released) - len(failed))
        if failed or missing or unverified:
            reason_parts = ["%s:%s" % (f["booking_id"], f["reason"]) for f in failed]
            if missing:
                reason_parts.append("%d hold(s) not located" % missing)
            if unverified:
                # TA-38：回执里有、但归属登记里没有的预约 —— 保留并明确报告。
                reason_parts.append("%d receipt id(s) unverified: %s"
                                    % (len(unverified), ",".join(unverified))[:200])
            self.receipts.update(
                operation_id, status=RECEIPT_PARTIAL,
                last_error=("compensation incomplete: %d released, %s"
                            % (len(released), ", ".join(reason_parts)))[:400])
        else:
            self.receipts.update(
                operation_id, status=RECEIPT_COMPENSATED,
                last_error="compensated; %d released" % len(released))
        out = self.get_receipt(ctx, operation_id)
        out["released_booking_ids"] = released
        out["failed_booking_ids"] = failed
        # 归属未经验证、因而被保留的预约：调用方必须能看到"哪些还没核完"。
        out["unverified_booking_ids"] = unverified
        # 优先读回实际保留的正式版本。
        kept_version = ""
        kept_revision = False
        if rev is not None and rev.task_version_id:
            kept_version = self.content.find_published_by_task(plan, rev, operation_id)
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
            require_plan_scope(ctx, plan)
            rev = s.execute(select(PlanRevisionRow).where(
                PlanRevisionRow.plan_id == plan_id,
                PlanRevisionRow.revision_no == int(revision_no))).scalars().first()
            if rev is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND,
                                    "unknown revision_no: " + str(revision_no))
            approval = PlanService.effective_approval(s, plan, rev, decision_id)
            return plan, rev, approval

    def _assert_still_effective(self, plan_id: str, revision_id: str,
                               decision_id: str, op: str) -> None:
        """跨域写入过程中重新确认：这次发布所依据的批准此刻仍然有效。"""
        from src.teaching.plan import PlanService
        try:
            with self.Session() as s:
                plan_row = s.execute(select(PlanRow).where(
                    PlanRow.plan_id == plan_id)).scalars().first()
                rev_row = s.execute(select(PlanRevisionRow).where(
                    PlanRevisionRow.revision_id == revision_id)).scalars().first()
                if plan_row is None or rev_row is None:
                    raise ContractError(FailCode.FAIL_DB,
                                        "plan or revision disappeared during publish")
                PlanService.effective_approval(s, plan_row, rev_row, decision_id)
        except ContractError as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            reason = str(detail.get("reason_code", "revision_not_effective"))
            held = self.receipts.booking_ids(op)
            self.receipts.update(
                op, status=RECEIPT_PARTIAL,
                last_error="revoked during publish: " + reason)
            raise ContractError(
                FailCode.FAIL_BUSINESS_VALIDATION,
                "publish stopped: the approval is no longer effective (" + reason + ")",
                detail={"reason_code": reason, "operation_id": op,
                        "booking_ids": held,
                        "stopped_at_state": "partial"}) from None

    @contextmanager
    def _guarded_core_publish(self, plan_id: str, revision_id: str, op: str,
                              decision_id: str = ""):
        """在**同一个事务**里完成：锁方案行 -> 确认仍有效 -> 执行核心写入。"""
        session = self.Session()
        s = session.__enter__()
        try:
            # SQLite 先开启写事务，再读取受保护的状态。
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
                held = self.receipts.booking_ids(op)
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
            self.content.assert_bound_content_unchanged(s, plan_row, rev_row)
            yield s
            s.commit()
        except _CancelledBeforePublish as exc:
            s.rollback()
            self.receipts.update(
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

    def _finish_without_publish(self, ctx: TrustedContext, op: str,
                                steps: List[str], booking_ids: List[str],
                                holds: List[Dict[str, Any]],
                                plan: Optional[PlanRow] = None,
                                rev: Optional[PlanRevisionRow] = None) -> Dict[str, Any]:
        """只有资源安排、没有任务内容的方案：业务域读回即完成。"""
        needs_booking = bool(holds)
        if not needs_booking:
            self.receipts.mark_committed(op, [], "")
            self.receipts.update(op, status=RECEIPT_COMMITTED,
                                 published_task_version_id="")
            return self.get_receipt(ctx, op)
        # 逐项核对已登记的预约归属。
        verified: List[str] = []
        if plan is not None and rev is not None:
            verified = self.bookings.verified_booking_ids(plan, holds, op)
            missing_idx = self.bookings.missing_hold_indexes(holds, op, verified)
            if missing_idx:
                self.receipts.update(
                    op, steps=steps, booking_ids=verified,
                    status=RECEIPT_PARTIAL,
                    last_error=("booking ownership incomplete: hold(s) %s have no "
                                "registered booking" % missing_idx)[:400])
                return self.get_receipt(ctx, op)
        else:
            verified = booking_ids
        if verified and STEP_BOOKING in steps:
            self.receipts.mark_committed(op, verified, "")
            self.receipts.update(op, status=RECEIPT_COMMITTED,
                                 published_task_version_id="")
            return self.get_receipt(ctx, op)
        self.receipts.update(op, steps=steps, booking_ids=verified,
                             status=RECEIPT_PARTIAL,
                             last_error="business step recorded but no booking read back")
        return self.get_receipt(ctx, op)

    def _publish_task_version(self, ctx: TrustedContext, plan: PlanRow,
                              rev: PlanRevisionRow, op: str) -> str:
        """在受保护的核心事务中登记正式版本。"""
        if not rev.task_version_id:
            return ""
        with self._guarded_core_publish(plan.plan_id, rev.revision_id, op) as s:
            return self.content.publish_task_version(s, ctx, plan, rev, op)

    def _task_id_for_version(self, task_version_id: str) -> str:
        """由 task_version_id 找回发布入口需要的 task_id。"""
        with self.Session() as s:
            row = s.execute(select(PublishedTaskRow).where(
                PublishedTaskRow.task_version_id == task_version_id)).scalars().first()
        if row is None:
            raise ContractError(FailCode.FAIL_NOT_FOUND,
                                "unknown task_version_id: " + str(task_version_id))
        return str(row.task_id)

    def _load_plan_revision(self, ctx: TrustedContext, plan_id: str,
                            revision_no: int):
        from src.contracts.class_ids import canonical
        with self.Session() as s:
            plan = s.execute(select(PlanRow).where(
                PlanRow.plan_id == plan_id)).scalars().first()
            if plan is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND,
                                    "unknown plan_id: " + str(plan_id))
            require_plan_scope(ctx, plan)
            rev = s.execute(select(PlanRevisionRow).where(
                PlanRevisionRow.plan_id == plan_id,
                PlanRevisionRow.revision_no == int(revision_no))).scalars().first()
            if rev is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND,
                                    "unknown revision_no: " + str(revision_no))
            _ = canonical
            return plan, rev
