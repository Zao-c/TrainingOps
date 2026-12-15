# -*- coding: utf-8 -*-
"""教学方案的资源预约：创建、归属核验、恢复与释放。

此模块仅操作业务库。发布回执与核心库的事务由协调器负责。
"""
from __future__ import annotations

from typing import Any, Dict, List, Tuple

from sqlalchemy import select

from src.business.booking import BookingService
from src.business.models import BookingOriginRow, BookingRow
from src.business.resource_tree import ResourceBookingInput, ResourceTreeService
from src.contracts import ContractError, FailCode, TrustedContext
from src.persistence.models import PlanRow, PlanRevisionRow
from src.shared.timeutil import now_iso_utc


class PlanBookings:
    """使用资源服务管理一次教学发布所需的预约。"""

    def __init__(self, business: ResourceTreeService):
        self.business = business

    def _origins_for(self, op: str) -> Dict[str, BookingOriginRow]:
        """本次发布登记的归属（booking_id -> origin）。**唯一**可信来源。"""
        with self.business.Session() as s:
            rows = s.execute(select(BookingOriginRow).where(
                BookingOriginRow.operation_id == op)).scalars().all()
            return {r.booking_id: r for r in rows}

    def _create_hold_booking(self, ctx: TrustedContext, plan: PlanRow,
                             rev: PlanRevisionRow, op: str, index: int,
                             hold: Dict[str, Any]) -> str:
        """创建一笔方案预约，并在同一事务登记归属。"""

        payload = ResourceBookingInput(
            operation_id=self.booking_child_key(op, index),
            resource_id=str(hold["resource_id"]),
            date=str(hold["date"]),
            start=str(hold["start"]),
            end=str(hold["end"]),
            purpose=(rev.summary or "")[:200],
        )

        def register_origin(session, booking_id: str) -> None:
            # 幂等重放在预约服务中直接返回；此回调只处理新建预约。
            session.add(BookingOriginRow(
                booking_id=booking_id, operation_id=op,
                revision_id=rev.revision_id or "", hold_index=index,
                class_id=plan.class_id, created_at=now_iso_utc()))

        outcome = self.business.create_resource_booking(
            ctx, payload, class_id=plan.class_id, origin_hook=register_origin)
        return outcome.record_id

    def write_bookings(self, ctx: TrustedContext, plan: PlanRow, rev: PlanRevisionRow,
                        holds: List[Dict[str, Any]], op: str,
                        on_progress=None, fault: str = "") -> List[str]:
        """业务域：为每条占用建一笔 pending 预约，归属与预约同事务登记。

        fault="after_first_booking" 只在测试/演示里使用：写完第一笔后立刻中断，
        用来复现「进程在首笔提交后退出」这一真实故障形态。它是**注入点**，
        不改变正常路径的任何行为。
        """
        ids: List[str] = []
        for index, hold in enumerate(holds):
            if fault == "before_first_booking" and index == 0:
                # ---- 首笔**尚未创建**就中断 ----
                # 必须在 create 之前抛：库里一笔都不该有，但回执已建。
                # 恢复时要能区分「还没写」与「写了没登记」——前者幂等补写。
                raise ContractError(
                    FailCode.FAIL_DB,
                    "injected fault before the first booking was written")

            booking_id = self._create_hold_booking(ctx, plan, rev, op, index, hold)
            ids.append(booking_id)
            if on_progress is not None:
                on_progress(list(ids))
            if fault == "after_first_booking" and index == 0:
                # 首笔已提交，第二笔尚未创建：这正是「预约写一半」的库里形态。
                raise ContractError(
                    FailCode.FAIL_DB,
                    "injected fault after the first booking commit (partial state persisted)")
        return ids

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

    def classify_holds(self, plan: PlanRow, holds: List[Dict[str, Any]],
                       op: str) -> Dict[str, List[int]]:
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

    def verified_booking_ids(self, plan: PlanRow, holds: List[Dict[str, Any]],
                             op: str) -> List[str]:
        """Read back bookings registered to this publish operation and class.

        Return IDs in hold order, including released bookings for compensation.
        Booking usability is checked separately by classify_holds.
        """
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

    def backfill_missing_holds(self, ctx: TrustedContext, plan: PlanRow,
                               rev: PlanRevisionRow, holds: List[Dict[str, Any]],
                               op: str, indexes: List[int]) -> List[str]:
        """幂等补写「尚未创建」的占用项，返回本次补写成功的预约 ID。

        安全边界（这是本修复的核心，不能放松）：
          * 只补**精确子键不存在**的项，已有记录的同键项走幂等命中；
          * 补写走与首次发布**完全相同**的 create_resource_booking，
            归属登记在同一个事务里完成（origin_hook），失败整笔回滚；
          * 冲突/检修导致某笔补不上时，**不**声称成功，交给后面的分类
            重新判定，回执停在 partial。
        因此重复对账不会产生第二组预约：子键是唯一幂等键。
        """
        written: List[str] = []
        for index in indexes:
            if index < 0 or index >= len(holds):
                continue
            try:
                booking_id = self._create_hold_booking(
                    ctx, plan, rev, op, index, holds[index])
                written.append(booking_id)
            except ContractError:
                # 保留待恢复状态，由调用方重新检查占用是否完整。
                continue
        return written

    def _booking_by_child_key(self, op: str, index: int):
        """按**精确子键**查业务库里的预约；不存在返回 None。

        只认精确相等，绝不用 `op + "-%"` 前缀匹配——前缀不是归属，
        `OPX` 会把 `OPX-ALT` 的预约算成自己的（TA-33 的 P1）。
        """
        with self.business.Session() as s:
            return s.execute(select(BookingRow).where(
                BookingRow.operation_id == self.booking_child_key(op, index)
            )).scalars().first()

    def missing_hold_indexes(self, holds: List[Dict[str, Any]],
                             op: str, verified: List[str]) -> List[int]:
        """修订里**没有**匹配到已登记预约的占用序号（0 基）。"""
        if not holds:
            return []
        origins = self._origins_for(op)
        matched = {int(getattr(o, "hold_index", -1))
                   for bid, o in origins.items() if bid in verified}
        return [i for i in range(len(holds)) if i not in matched]

    def release_verified(self, ctx: TrustedContext, operation_id: str,
                         verified: List[str]) -> Tuple[List[str], List[Dict[str, str]]]:
        """逐笔释放协调器已核验归属的预约，返回释放与失败结果。"""
        released: List[str] = []
        failed: List[Dict[str, str]] = []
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
        return released, failed
