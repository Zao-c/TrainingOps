# -*- coding: utf-8 -*-
"""子域 (C) 预约 / 审批 / 设备管理 / 报修 / 训练生命周期。

业务问题 business problem:
  学生对模拟设备提出预约，教师审批；同一设备同一时段不得重复占用；设备报修后
  必须置为 in_repair 并开单（同一事务原子性），修复关闭教师操作后置回 available。
  非法状态迁移一律 FAIL_BUSINESS_VALIDATION。班级作用域服务端硬校验，越界 FAIL_AUTHZ。

V2-CORE-BUSINESS-REBASE 扩展（本轮）：
  * 真实「时段资源模型」TimeSlotRow（100% 合成），可用时段查询走独立 HTTP 端点；
  * 生命周期 pending/approved/rejected + in_use/completed/released/cancelled；
  * 跨 bounded context 关联：task_version_id / training_run_id 纯字符串镜像，
    不建跨库 FK、不 import src.persistence；
  * 并发冲突、operation_id 幂等、跨班、故障设备、取消、审计同事务、故障注入回滚。

人机安全边界（必须随代码保留）
------------------------------
本服务只操作 100% 合成 / 模拟设备，绝不驱动真实硬件、绝不自动判定设备安全。
设备停用/恢复只经教师显式动作（report_repair / close_repair）；模型/API 只能改
「模拟设备」状态。若未来接真实设备，需先有「批准测试设备 + 急停 + 人工复核 +
权限闸门」独立契约 —— 本轮明确 NOT PERFORMED。

合成学校规则（SYNTHETIC SCHOOL RULE，非真实校规，仅用于可复现业务链验证）
------------------------------------------------------------------------
  R1 学生预约需本班教师审批（pending -> approved/rejected）；
  R2 同一设备同一时段排他（pending/approved/in_use 任一即占用）；
  R3 检修设备 / blocked 时段不可预约；
  R4 训练必须经 start -> in_use -> finish -> completed -> release -> released；
     训练结束必须显式释放设备，completed 仍占用设备直到 released；
  R5 取消仅 pending/approved 允许，且立即释放占用（cancelled）。
真实校规 / 审批链 / 角色规则仍待教学方书面确认（docs/01-business-requirements.md），
本实现不冒充真实规则、不作为真实业务上线依据。

LOCAL SUBSTITUTE: SQLite/SQLAlchemy 单事务；不是真实 PostgreSQL 生产设备台账。
  身份由 TrustedContext.from_session 服务端注入；审计 actor_hash 恒为哈希，绝不写明文。
"""
from __future__ import annotations
from src.shared.ids import new_business_id
import uuid
from typing import Any, Dict, List, Literal, Optional

from pydantic import Field
from sqlalchemy import select, func, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from src.contracts import ContractError, FailCode, TrustedContext
from src.contracts.class_ids import canonical, expand
from .models import (
    EquipmentRow, BookingRow, RepairTicketRow, BookingAuditRow, TimeSlotRow,
)
from .booking_slots import OCCUPYING_STATUSES, resolve_interval, slot_is_available
from .occupancy import acquire_occupancy_locks
from .resource_tree import (
    ResourceTreeService, date_from_time_slot, effective_booking_date,
    hhmm_to_min, validate_interval,
)
from .service import (
    _PASS_THROUGH, _Strict, coerce, now_iso, require_class, require_teacher,
    run_transaction, WriteOutcome, masked_trace_event,
)

STUDENT_REPORTED = "student_reported"


class _ApprovalRefused(_PASS_THROUGH):
    """内部标记：审批因资源维修状态被拒。

    为什么用标记而不是直接抛 ContractError：
      拒绝要同时做两件事——(a) 让审批事务**整体回滚**（预约保持 pending，
      不能出现"批了一半"）；(b) 把原因**持久化**下来。两件事在同一个事务里
      是矛盾的：回滚会把审计一起抹掉。因此这里先中断事务，再由外层用独立
      短事务写入拒绝审计，最后才抛出对外的 ContractError。
    """

    def __init__(self, blocked: dict, class_id: str):
        self.blocked = blocked
        self.class_id = class_id
        super().__init__(blocked.get("reason", "refused"))

#: 预约生命周期合法迁移表。键=当前状态，值={动作: 目标状态}。
#: 任何不在此表中的 (状态, 动作) 组合 -> FAIL_BUSINESS_VALIDATION。
TRANSITIONS: Dict[str, Dict[str, str]] = {
    "pending":   {"approve": "approved", "reject": "rejected", "cancel": "cancelled"},
    "approved":  {"start": "in_use", "cancel": "cancelled"},
    "in_use":    {"finish": "completed"},
    "completed": {"release": "released"},
    "rejected":  {},
    "cancelled": {},
    "released":  {},
}

#: 占用设备的状态（与 booking_slots.OCCUPYING_STATUSES 同源，包含 completed）。
#: completed 仍占用，直到显式 release 才释放（合成规则 R4）。
ALL_HOLDING_STATUSES = ("pending", "approved", "in_use", "completed")


# ---------------------------------------------------------------------------
# 输入模型 / input models
# ---------------------------------------------------------------------------
class CreateBookingInput(_Strict):
    """预约输入；student_user_id / class_id 由 TrustedContext 注入，不接受 payload。

    task_version_id / slot_date / slot_start / slot_end 为**可选**扩展：
    不传时 create_booking 仍按既有 C1~C7 的 time_slot 冲突口径工作（向后兼容）。
    """
    operation_id: str = Field(min_length=1, max_length=64)
    equipment_id: str = Field(min_length=1, max_length=64)
    time_slot: str = Field(min_length=1, max_length=64)
    purpose: str = Field(default="", max_length=500)
    # 纯字符串镜像（核心域 PublishedLessonTask id）；不建跨库 FK。
    task_version_id: str = Field(default="", max_length=64)
    # 若提供 slot_date/start/end，则启用真实时段资源校验（合成学校规则 R2/R3）。
    slot_date: str = Field(default="", max_length=16)
    slot_start: str = Field(default="", max_length=8)
    slot_end: str = Field(default="", max_length=8)


class RepairInput(_Strict):
    equipment_id: str = Field(min_length=1, max_length=64)
    description: str = Field(min_length=1, max_length=500)


class LifecycleInput(_Strict):
    """生命周期动作输入；booking_id 也可由路由层单独传，operation_id 幂等键必填。"""
    operation_id: str = Field(min_length=1, max_length=64)
    booking_id: str = Field(min_length=1, max_length=64)
    training_run_id: str = Field(default="", max_length=64)
    reason: str = Field(default="", max_length=500)


# ---------------------------------------------------------------------------
# 服务 / service
# ---------------------------------------------------------------------------
class BookingService:
    """预约/设备/报修/训练生命周期服务；写操作单事务 + 审计 + operation_id 幂等。"""

    def __init__(self, session_factory: sessionmaker):
        self.Session = session_factory
        # 只读时段查询复用同一 session_factory（不写状态）。
        from .booking_slots import TimeSlotService
        self.slots = TimeSlotService(session_factory)

    # ----- create booking -----
    def create_booking(self, ctx: TrustedContext, payload,
                       class_id: Optional[str] = None,
                       fault: Optional[str] = None) -> WriteOutcome:
        """学生创建预约（status=pending）。

        同一 equipment_id + time_slot 已有占用状态（pending/approved/in_use/
        completed）预约 -> FAIL_BUSINESS_VALIDATION（防双重占用，覆盖并发）。
        设备不存在 -> FAIL_NOT_FOUND；班级越界/设备不属于本班 -> FAIL_AUTHZ；
        设备 in_repair 或时段 blocked -> FAIL_BUSINESS_VALIDATION。
        单事务写 BookingRow + BookingAuditRow；operation_id 幂等。
        并发兜底：DB 唯一索引/IntegrityError -> FAIL_BUSINESS_VALIDATION（而非 500）。
        """
        p = coerce(CreateBookingInput, payload)
        cid = canonical(class_id or (ctx.class_scope_ids[0] if ctx.class_scope_ids else ""))
        require_class(ctx, cid)
        op = p.operation_id
        bid = new_business_id("BK-")
        ts = now_iso()
        actor = ctx.user_hash()

        def work(s):
            # TA-22（P1）：锁范围从「设备」扩到**整条祖先链**（设备 -> 工位 -> 整室）。
            # TA-20 只锁设备，而整室预约锁的是房间，两条路径锁的不是同一把锁，
            # 于是「整室 08:30-09:30」与「设备 08:00-09:00」可以并发通过。
            chain = ResourceTreeService.ancestor_chain(s, p.equipment_id)
            acquire_occupancy_locks(s, chain)
            eq = s.execute(select(EquipmentRow).where(
                EquipmentRow.equipment_id == p.equipment_id)).scalars().first()
            if eq is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND, "equipment_id not found")
            if eq.class_id != cid:
                raise ContractError(FailCode.FAIL_AUTHZ, "equipment belongs to another class")
            if eq.status != "available":
                raise ContractError(FailCode.FAIL_BUSINESS_VALIDATION,
                                    "equipment is in_repair, cannot be booked")
            existing = s.execute(select(BookingRow).where(
                BookingRow.operation_id == op)).scalars().first()
            if existing is not None:
                # TA-22（P2）：旧入口同样不能把同一个键指向另一个时段/设备后
                # 返回原回执。归属与内容校验与新区间入口共用同一个检查。
                self._assert_legacy_replay_matches(s, ctx, existing, p)
                return WriteOutcome(
                    record_id=existing.booking_id, operation_id=op, created=False,
                    status=existing.status, trace_id=ctx.trace_id,
                    masked_trace=masked_trace_event(ctx, tool_name="create_booking",
                                                    operation_id=op,
                                                    record_id=existing.booking_id,
                                                    response_status="idempotent_hit"),
                    extra={"idempotent": True, "equipment_id": existing.equipment_id,
                           "time_slot": existing.time_slot})
            # 合成学校规则 R2/R3：若调用方给了时段三元组，走真实时段资源校验。
            #
            # TA-22（P1）：校验过的区间必须**落库**。TA-21 之前这里只拼 time_slot
            # 字符串，start_min/end_min 保持 0/0，于是在新区间判定眼里这是一条
            # 「未登记区间」的旧行，被整行跳过——同一台设备的 08:00-09:00 与
            # 08:30-09:30 由此可以同时成立。区间不落库，任何跨入口判定都不可能正确。
            if p.slot_date and p.slot_start and p.slot_end:
                ok, reason = slot_is_available(
                    s, p.equipment_id, p.slot_date, p.slot_start, p.slot_end)
                if not ok:
                    raise ContractError(FailCode.FAIL_BUSINESS_VALIDATION,
                                        "slot not available: " + reason,
                                        detail={"reason_code": reason,
                                                "resource_id": p.equipment_id})
                # 以时段表为准规范化 time_slot，避免查询与提交双口径。
                p.time_slot = p.slot_date + "T" + p.slot_start
                start_min = hhmm_to_min(p.slot_start)
                end_min = hhmm_to_min(p.slot_end)
                validate_interval(start_min, end_min)
                resolved_day = p.slot_date
            else:
                # TA-23（P1）：没有三元组时，先试着从**时段目录**解析区间。
                # 现有页面正是这种请求形状（只给 device + 已登记时段键）。
                # 目录能唯一识别 -> 按真实区间登记并参与判定；识别不了 -> 0/0
                # 保持旧语义（time_slot 精确相等），绝不臆造区间。
                resolved = resolve_interval(s, p.equipment_id, p.time_slot)
                if resolved is not None:
                    catalog_day, catalog_start, catalog_end = resolved
                    start_min = hhmm_to_min(catalog_start)
                    end_min = hhmm_to_min(catalog_end)
                    validate_interval(start_min, end_min)
                    # 规范化 time_slot：目录说的起点就是权威起点。
                    p.time_slot = catalog_day + "T" + catalog_start
                    resolved_day = catalog_day
                    # TA-24（P1）：解析出区间后**必须**走同一套维修/封锁/占用判定。
                    # 之前这条分支只解析区间就继续写库，整室检修与目录 blocked
                    # 都能被"只传时段键"的现有页面绕过。
                    self._assert_bookable(s, p.equipment_id, start_min, end_min,
                                          resolved_day, p.time_slot)
                else:
                    # 目录无法识别：区间 0/0，但仍要检查**资源本身**的维修状态
                    # （整室检修时，即便时段不在目录里也不能约）。
                    self._assert_resource_ok(s, p.equipment_id)
                    start_min = end_min = 0
                    resolved_day = ""
            # 冲突检测（TA-22 P1）：改用与新区间入口**同一个函数**。
            #   * 已登记区间的行按半开区间与 lineage 判定（父子传导、重叠、相邻不冲突）；
            #   * 未登记区间的历史行仍按 equipment_id + time_slot 精确相等判定。
            # 两条路径共用 conflicting_bookings，才不会出现「两个入口两套规则」。
            #
            # TA-24：只对**没有走 slot_is_available 的分支**补判定。
            # 完整区间分支刚刚已在 slot_is_available 内做过统一判定（维修 + 封锁
            # + 占用），这里再判一次不仅重复，还会把同一笔冲突报成两种文案。
            if not (p.slot_date and p.slot_start and p.slot_end):
                self._assert_bookable(s, p.equipment_id, start_min, end_min,
                                      resolved_day or "", p.time_slot)
            main = BookingRow(
                booking_id=bid, class_id=cid, student_user_id=ctx.user_id,
                equipment_id=p.equipment_id, time_slot=p.time_slot,
                purpose=p.purpose, status="pending", operation_id=op,
                approver_user_id="", created_at=ts,
                task_version_id=p.task_version_id or "", training_run_id="",
                # TA-22（P1）：把校验过的区间与日期一并落库。这是跨入口判定的
                # 数据基础——只有 time_slot 字符串时，08:00-09:00 与 08:30-09:30
                # 对区间判定完全不可见。
                # 只有**真的登记了区间**才写这三列：没给时段三元组的老调用方
                # 保持 resource_id='' / booking_date='' / 0,0 的原样语义
                # （TA-15 的兼容用例明确断言了这一点）。
                start_min=start_min, end_min=end_min,
                resource_id=(p.equipment_id if start_min or end_min else ""),
                booking_date=(resolved_day or "") if start_min or end_min else "")
            audit = BookingAuditRow(
                record_id=bid, operation_id=op, actor_hash=actor,
                action="CREATE_BOOKING_PENDING", trace_id=ctx.trace_id, created_at=ts)
            s.add(main)
            s.add(audit)
            # 显式 flush：让「部分唯一索引 uq_booking_hold」在事务内尽早以
            # IntegrityError 触发（而不是 commit 时才与并发写锁混在一起）。
            # 并发的第二笔 INSERT 会在此处失败并回滚，保证恰 1 成功。
            s.flush()
            return WriteOutcome(
                record_id=bid, operation_id=op, created=True, status="pending",
                trace_id=ctx.trace_id,
                masked_trace=masked_trace_event(ctx, tool_name="create_booking",
                                                operation_id=op, record_id=bid),
                extra={"idempotent": False, "equipment_id": p.equipment_id,
                       "time_slot": p.time_slot, "task_version_id": p.task_version_id,
                       "synthetic_school_rule": "R1: 需本班教师审批（非真实校规）"})

        try:
            return run_transaction(self.Session, work, fault=fault)
        except ContractError as exc:
            # 并发竞态兜底：部分唯一索引冲突 / SQLite 并发写锁都归为业务冲突，
            # 绝不泄漏成 FAIL_DB/500。故障注入（before_commit/after_commit）抛的是
            # RuntimeError -> FAIL_DB 且不含这些关键词，原样保留 FAIL_DB 语义。
            if exc.fail_code is FailCode.FAIL_DB:
                m = (exc.message or "").upper()
                if any(w in m for w in ("UNIQUE", "CONSTRAINT", "LOCKED", "INTEGRITY")):
                    raise ContractError(FailCode.FAIL_BUSINESS_VALIDATION,
                                        "double booking: concurrent conflict / constraint") from None
            raise

    # ----- approve / reject -----
    def approve_booking(self, ctx: TrustedContext, booking_id: str,
                        decision: str, fault: Optional[str] = None) -> WriteOutcome:
        """教师审批：decision ∈ {"approved","rejected"}。

        teacher-only + 班级作用域硬校验；仅 pending 可迁移（合成规则 R1）。
        非法迁移 -> FAIL_BUSINESS_VALIDATION。单事务改 status + 写审计。
        operation_id 沿用既有 "DECIDE-<booking_id>"（保持 C1~C7 审计计数不变）。
        """
        d = str(decision)
        if d not in ("approved", "rejected"):
            raise ContractError(FailCode.FAIL_SCHEMA, "decision must be approved/rejected")
        action = "approve" if d == "approved" else "reject"
        ts = now_iso()
        actor = ctx.user_hash()

        def work(s):
            b = s.execute(select(BookingRow).where(
                BookingRow.booking_id == booking_id)).scalars().first()
            if b is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND, "booking_id not found")
            require_teacher(ctx, b.class_id)
            # TA-20：先占住该预约涉及的资源，再重验状态。
            # 顺序理由：维修状态是教师随时可改的，若先判定后加锁，判定与落库之间
            # 仍可能插入一次报修，审批就会在「设备刚进检修」的情况下通过。
            acquire_occupancy_locks(s, self._booking_resources(s, b))
            # TA-27（P1）：持锁后必须**重新读取**这条预约的实际状态。
            # 上面那次 select 发生在取锁之前，两个并发决定都可能读到 pending；
            # 持锁只保证互斥，不会刷新已经物化的 ORM 对象。此前直接判断 b.status，
            # 于是「批准」和「拒绝」先后拿到锁后都认为自己面对的是 pending，
            # 两次都成功：两条相反的决定审计都落库，最终状态取决于谁后写。
            # 依赖批准回执去发布训练计划的 WP03 会因此发布一个已被拒绝的安排。
            # TA-27（P1）：状态判定必须用**条件 UPDATE 的受影响行数**，不能靠读后判断。
            # 只做 s.refresh(b) 再比较 b.status 仍有竞态窗口：两个事务可以先后读到
            # pending，各自认为自己是第一个，随后双双提交——SQLite 与 PostgreSQL 都复现过
            # 「批准和拒绝都成功、两条相反审计」。真正的互斥只能由数据库保证：
            # `WHERE status = 'pending'` 让第二个事务的 rowcount 变成 0。
            # 这里先占位为 pending -> pending 的无害更新（不改变语义），仅用于拿到
            # 「谁是第一个」的判定；真正的目标状态在维修校验之后写入。
            claimed = s.execute(
                update(BookingRow)
                .where(BookingRow.booking_id == booking_id,
                       BookingRow.status == "pending")
                .values(approver_user_id=ctx.user_id)).rowcount
            if not claimed:
                # 抢不到就回读当前状态，好让调用方看清楚「已经是 approved/rejected」。
                s.refresh(b)
                raise ContractError(
                    FailCode.FAIL_BUSINESS_VALIDATION,
                    "illegal transition: booking is already %s, cannot %s" % (b.status, action),
                    detail={"reason_code": "booking_not_pending",
                            "booking_id": booking_id, "current_status": b.status})
            s.refresh(b)
            if TRANSITIONS.get(b.status, {}).get(action) != d:
                raise ContractError(
                    FailCode.FAIL_BUSINESS_VALIDATION,
                    "illegal transition: booking is already %s, cannot %s" % (b.status, action),
                    detail={"reason_code": "booking_not_pending",
                            "booking_id": booking_id, "current_status": b.status})
            # TA-20：审批时**重新检查**维修状态（不能只信任提交时的结论）。
            # 提交到审批之间，教师可能已报修或把整室置为 in_repair；此时批准等于
            # 把设备批给一个正在检修的资源。拒绝必须留下可读原因，否则教师只看到
            # 一句「业务校验失败」，无从判断是换时段还是等修好。
            if d == "approved":
                blocked = self._reviewed_block(s, b)
                if blocked:
                    # 原因必须**落库**，不能只随异常返回：调用方可能只记日志，
                    # 事后有人问「这单为什么没批」就再也查不到了。
                    # 但本事务随后会整体回滚（预约保持 pending），所以这条审计要在
                    # 独立事务里写；写在回滚事务里等于没写。
                    raise _ApprovalRefused(blocked, b.class_id)
            # 决定写入同样带 status='pending' 条件：即便前面抢到了，这里再确认一次，
            # 保证「改变状态」和「抢到决定权」是同一个原子条件。
            changed = s.execute(
                update(BookingRow)
                .where(BookingRow.booking_id == booking_id,
                       BookingRow.status == "pending")
                .values(status=d, approver_user_id=ctx.user_id,
                        )).rowcount
            if not changed:
                s.refresh(b)
                raise ContractError(
                    FailCode.FAIL_BUSINESS_VALIDATION,
                    "illegal transition: booking is already %s, cannot %s" % (b.status, action),
                    detail={"reason_code": "booking_not_pending",
                            "booking_id": booking_id, "current_status": b.status})
            audit = BookingAuditRow(
                record_id=booking_id, operation_id="DECIDE-" + booking_id,
                actor_hash=actor, action="APPROVE_BOOKING" if d == "approved" else "REJECT_BOOKING",
                trace_id=ctx.trace_id, created_at=ts)
            s.add(audit)
            return WriteOutcome(
                record_id=booking_id, operation_id="DECIDE-" + booking_id,
                created=True, status=d, trace_id=ctx.trace_id,
                masked_trace=masked_trace_event(ctx, tool_name="approve_booking",
                                                operation_id="DECIDE-" + booking_id,
                                                record_id=booking_id),
                extra={"decision": d, "class_id": b.class_id,
                       "synthetic_school_rule": "R1: 本班教师审批（非真实校规）"})

        try:
            return run_transaction(self.Session, work, fault=fault)
        except _ApprovalRefused as refused:
            # 主事务已回滚（预约仍是 pending）。现在用独立事务落一条拒绝审计：
            # 这是「拒绝并保存明确原因」里的「保存」那一半。
            blocked = refused.blocked
            # TA-26（P2）：两类拒绝必须分开处理。占用冲突**没有** resource_status，
            # 之前这里无条件取该字段 -> KeyError -> HTTP 500，审计还误记成维修拒绝。
            # WP03 要据 reason_code 决定提示「换资源/换时段」还是「等解除封锁」，
            # 记错类型会直接给出错误的操作建议。
            reason = blocked.get("reason", "resource_in_maintenance")
            self._record_refusal(booking_id, refused.class_id, blocked, reason)
            if reason == "resource_conflict":
                raise ContractError(
                    FailCode.FAIL_BUSINESS_VALIDATION,
                    "approval refused: resource_conflict: booking "
                    + blocked.get("conflict_with", "") + " holds the same resource slot",
                    detail={"reason_code": "resource_conflict",
                            "resource_id": blocked.get("resource_id", ""),
                            "conflict_with": blocked.get("conflict_with", ""),
                            "booking_id": booking_id}) from None
            raise ContractError(
                FailCode.FAIL_BUSINESS_VALIDATION,
                "approval refused: " + reason + ": "
                + blocked.get("resource_id", "") + " is "
                + blocked.get("resource_status", ""),
                detail={"reason_code": reason,
                        "resource_id": blocked.get("resource_id", ""),
                        "resource_status": blocked.get("resource_status", ""),
                        "booking_id": booking_id}) from None

    def _record_refusal(self, booking_id: str, class_id: str, blocked: dict,
                        reason: str = "resource_in_maintenance") -> None:
        """独立事务写审批拒绝审计；失败只记日志，不掩盖真正的业务拒绝。

        为什么允许吞掉异常：调用方最需要知道的是「拒绝原因」，审计写入失败
        不应把它变成另一个更难懂的错误。但绝不静默——用 stderr 留下痕迹。
        """
        try:
            ts = now_iso()
            with self.Session() as s:
                # 动作名必须如实反映原因：占用冲突与维修/封锁是两回事，
                # 混记会让后续审计无法区分（TA-26 的 P2 就是这样被发现的）。
                action = ("APPROVE_REFUSED_CONFLICT" if reason == "resource_conflict"
                          else "APPROVE_REFUSED_MAINTENANCE")
                resource = blocked.get("resource_id", "") or "unknown"
                s.add(BookingAuditRow(
                    record_id=booking_id,
                    operation_id="REFUSE-" + booking_id + "-" + resource,
                    actor_hash="",  # 拒绝审计由系统产生，不冒充某个教师动作
                    action=action,
                    trace_id="", created_at=ts))
                s.commit()
        except Exception as exc:  # noqa: BLE001
            import sys as _sys
            _sys.stderr.write("[booking] could not persist refusal audit for "
                              + booking_id + ": " + str(exc)[:120] + chr(10))

    @classmethod
    def _assert_legacy_replay_matches(cls, s, ctx: TrustedContext, existing, p) -> None:
        """旧口径的重放校验：归属 + 设备 + 时段（按规范化值比较）。

        与新区间入口同理，但旧行的可比字段是 equipment_id 与 time_slot：
        老行可能没有 start_min/end_min，不能用区间比较，否则合法的精确重试
        会被误判成改约（那些行确实只有时段字符串）。
        """
        owner = getattr(existing, "student_user_id", "")
        if owner and owner != ctx.user_id:
            raise ContractError(
                FailCode.FAIL_BUSINESS_VALIDATION,
                "operation_id already used by another user; refusing to replay",
                detail={"reason_code": "operation_id_owner_mismatch",
                        "operation_id": p.operation_id})
        if existing.equipment_id != p.equipment_id:
            raise ContractError(
                FailCode.FAIL_BUSINESS_VALIDATION,
                "operation_id already used for a different equipment; nothing was written",
                detail={"reason_code": "operation_id_content_mismatch",
                        "operation_id": p.operation_id,
                        "mismatched_fields": ["equipment_id"]})
        # TA-24（P2）：比较前必须把**本次请求**按与首次写入**完全相同的方式**规范化。
        # 首次写入会用目录解析出的日期/起点覆盖 time_slot（"2026-11-9T08:00"
        # -> "2026-11-09T08:00"），而重试这里以前直接拿原始输入比，于是
        # 完全相同的请求被判成改约，调用方拿不到已成功预约的回执。
        wanted_slot = cls._normalized_request_slot(s, p)
        mismatches = []
        if existing.time_slot != wanted_slot:
            mismatches.append("time_slot")
        # TA-23（P2）：**结束时间也要比**。time_slot 只是「日期 + 开始时刻」，
        # 保持同键、同设备、同开始、把结束从 09:00 改成 09:30 时，time_slot 仍相等，
        # 于是原实现返回旧回执，而新安排从未落库。区间是预约的核心内容，必须比对。
        #
        # 只在「原记录有明确区间」且「本次请求能确定区间」时比较：老行可能确实
        # 没有区间列，硬比会把合法的精确重试判成改约。
        wanted_span = cls._requested_span(s, p)
        existing_span = (existing.start_min, existing.end_min)
        if wanted_span and existing_span != (0, 0) and existing_span != wanted_span:
            mismatches.append("interval")
        if mismatches:
            raise ContractError(
                FailCode.FAIL_BUSINESS_VALIDATION,
                "operation_id already used for a different request: "
                + ", ".join(mismatches) + "; nothing was written",
                detail={"reason_code": "operation_id_content_mismatch",
                        "operation_id": p.operation_id,
                        "mismatched_fields": mismatches,
                        "existing_time_slot": existing.time_slot,
                        "existing_interval": list(existing_span)})

    @classmethod
    def _normalized_request_slot(cls, s, p) -> str:
        """本次请求最终会落库的 time_slot（与写路径同一套规范化）。

        写路径的两条分支都要经过这里，重试比较也必须用同一个结果，否则
        "首次写入规范化、重试比较原始值"会把精确重放误判成改约。
        """
        if p.slot_date and p.slot_start:
            return p.slot_date + "T" + p.slot_start
        resolved = resolve_interval(s, p.equipment_id, p.time_slot)
        if resolved is not None:
            day, start, _end = resolved
            from .resource_tree import canonical_slot_key
            return canonical_slot_key(day, start)
        return p.time_slot

    @staticmethod
    def _assert_resource_ok(s, resource_id: str) -> None:
        """只检查资源（含祖先链）的维修状态；不判占用。"""
        block = ResourceTreeService.block_reason(s, resource_id, 0, 0)
        if block is not None and block["reason"] == "resource_in_maintenance":
            raise ContractError(
                FailCode.FAIL_BUSINESS_VALIDATION,
                "resource not available: " + block.get("resource_status", "in_repair"),
                detail={"reason_code": "resource_in_maintenance",
                        "resource_id": resource_id,
                        "resource_status": block.get("resource_status", "")})

    @staticmethod
    def _assert_bookable(s, resource_id: str, start_min: int, end_min: int,
                         day: str, slot_text: str) -> None:
        """统一判定：维修 / 目录封锁 / 占用，任一命中即 FAIL_BUSINESS_VALIDATION。

        与新区间入口共用 ResourceTreeService.block_reason，保证三种请求形状
        得到同一个答案。调用方必须已持有祖先链锁（本方法只判定，不隔离）。
        """
        block = ResourceTreeService.block_reason(
            s, resource_id, start_min, end_min, booking_date=day, slot_text=slot_text)
        if block is None:
            return
        if block["reason"] == "resource_conflict":
            raise ContractError(
                FailCode.FAIL_BUSINESS_VALIDATION,
                "double booking: resource conflict: " + block["conflict_with"],
                detail={"reason_code": "resource_conflict",
                        "resource_id": resource_id,
                        "conflict_with": block["conflict_with"]})
        raise ContractError(
            FailCode.FAIL_BUSINESS_VALIDATION,
            "resource not available: " + block.get("resource_status", "in_repair"),
            detail={"reason_code": "resource_in_maintenance",
                    "resource_id": resource_id,
                    "resource_status": block.get("resource_status", "")})

    @staticmethod
    def _requested_span(s, p):
        """本次请求对应的区间 (start_min, end_min)；无法确定时返回 None。

        来源优先级与写路径一致：先看调用方给的三元组，再试着从时段目录解析。
        两条都不成立（老客户端 + 目录无此起点）-> None，表示"无法比较"，
        此时不因区间而拒绝重放。
        """
        if p.slot_date and p.slot_start and p.slot_end:
            try:
                return (hhmm_to_min(p.slot_start), hhmm_to_min(p.slot_end))
            except ContractError:
                return None
        resolved = resolve_interval(s, p.equipment_id, p.time_slot)
        if resolved is None:
            return None
        _day, start, end = resolved
        return (hhmm_to_min(start), hhmm_to_min(end))

    # ----- 审批重验：资源与维修状态 -----
    @staticmethod
    def _booking_resources(s, booking) -> List[str]:
        """一条预约实际占用的资源 ID 列表（用于取互斥锁）。

        区间预约有 resource_id；旧口径预约只有 equipment_id。两者都返回，
        保证审批与创建争同一把锁。
        """
        out = []
        for value in (booking.resource_id, booking.equipment_id):
            if value and value not in out:
                out.append(value)
        return out

    @staticmethod
    def _reviewed_block(s, booking) -> Optional[Dict[str, str]]:
        """审批前重验：该预约现在还能不能被批准。返回 None 表示可批准。

        检查范围是**整条祖先链**，不只是被预约的那一个节点：
          * 预约的是工位，但整室被置为 in_repair -> 拒绝（父节点状态传导）；
          * 预约的是设备，但设备被报修 -> 拒绝；
          * 预约的是整室，但其中任一工位在检修 -> **不**拒绝：工位检修不该让整室
            停用（那是兄弟节点，不是祖先）。
        因此这里只沿 resource_id 的祖先链向上看，不下探。

        TA-25（P1）：**档期封锁也要重验**。学生提交时档期是 open，之后教师把它置为
        blocked，此时批准等于把资源批给一段已被封锁的时间。创建的判定里包含封锁，
        审批若只查资源状态，两个动作就会给出相反结论——WP03 一旦据审批结果发布
        安排，这条漏检会直接变成"发布了不可用的安排"。

        与查询/创建共用 `block_reason`，但**排除本预约自身**的占用：待审批的这笔
        本身就是一行占用，不排除的话每次审批都会和自己冲突。
        """
        from .resource_tree import ResourceTreeService

        resource_id = booking.resource_id or booking.equipment_id
        if not resource_id:
            return None

        start_min, end_min = booking.start_min, booking.end_min
        if start_min == 0 and end_min == 0:
            # TA-26（P1）：先尝试**从档期目录可判定地恢复**区间，再决定怎么判。
            # TA-25 把所有 0/0 直接当作"无法确定区间"，跳过了封锁重验——于是
            # 历史行 08:00 在目录里明明能唯一还原成 08:00-09:00，封锁该档期后
            # 审批仍然放行。恢复函数早已存在（创建/冲突判定都在用），审批没用它。
            recovered = ResourceTreeService.recover_legacy_interval(s, booking)
            if recovered is None:
                # 目录无法还原：保持旧语义，只做资源状态检查。
                status = ResourceTreeService._resource_status(s, resource_id)
                if status == "available":
                    return None
                return {"reason": "resource_in_maintenance",
                        "resource_id": resource_id, "resource_status": status}
            start_min, end_min = recovered

        status = ResourceTreeService._resource_status(s, resource_id)
        if status != "available":
            return {"reason": "resource_in_maintenance",
                    "resource_id": resource_id, "resource_status": status}

        from .booking_slots import blocked_slot_reason
        # 日期同样要能从 time_slot 推导：0/0 历史行的 booking_date 是空串，
        # effective_booking_date() 在这种情况下也返回空串（它只在有区间时才推导），
        # 于是封锁比对拿到空日期 -> 永远匹配不到目录行 -> 审批放行。
        # 这里直接按 time_slot 推导：区间既然已经恢复，日期也一定能从同一个键得到。
        day = effective_booking_date(booking) or date_from_time_slot(booking.time_slot)
        blocked_slot = blocked_slot_reason(s, resource_id, day, start_min, end_min)
        if blocked_slot:
            return {"reason": "resource_in_maintenance", "resource_id": resource_id,
                    "resource_status": "blocked", "slot_id": blocked_slot}

        conflicts = ResourceTreeService.conflicting_bookings(
            s, resource_id, start_min, end_min, booking_date=day,
            exclude_operation_id=booking.operation_id,
            slot_text=booking.time_slot)
        if conflicts:
            return {"reason": "resource_conflict", "resource_id": resource_id,
                    "conflict_with": conflicts[0].booking_id}
        return None

    # ----- lifecycle: start / finish / release / cancel -----
    def _transition(self, ctx: TrustedContext, payload, action: str,
                    fault: Optional[str] = None) -> WriteOutcome:
        """统一的生命周期状态机写路径（确定性服务，模型不得直接调用）。

        合法性：TRANSITIONS[当前状态][action] 必须存在；actor 权限按动作区分：
          start/finish/release/cancel -> 预约本人(学生) 或本班教师；且必须本班。
        单事务：改 BookingRow.status + 时间戳/镜像字段 + 写 BookingAuditRow，
        operation_id 幂等（重放返回同一 booking_id，不新增审计）。
        actor_hash 恒为 ctx.user_hash()，绝不写明文 user_id。
        """
        p = coerce(LifecycleInput, payload)
        op = p.operation_id
        ts = now_iso()
        actor = ctx.user_hash()
        target_by_action = {
            "start": "in_use", "finish": "completed",
            "release": "released", "cancel": "cancelled",
        }

        def work(s):
            b = s.execute(select(BookingRow).where(
                BookingRow.booking_id == p.booking_id)).scalars().first()
            if b is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND, "booking_id not found")
            require_class(ctx, b.class_id)
            if not ctx.is_teacher() and b.student_user_id != ctx.user_id:
                raise ContractError(FailCode.FAIL_AUTHZ,
                                    "only the owning student or a class teacher may act")
            audit_action = {"start": "START_TRAINING", "finish": "FINISH_TRAINING",
                            "release": "RELEASE_EQUIPMENT", "cancel": "CANCEL_BOOKING"}[action]
            prior = s.execute(select(BookingAuditRow).where(
                BookingAuditRow.operation_id == op)).scalars().first()
            if prior is not None:
                if prior.record_id != b.booking_id or prior.action != audit_action:
                    raise ContractError(FailCode.FAIL_VERSION_CONFLICT, "lifecycle operation belongs to another action")
                return WriteOutcome(
                    record_id=b.booking_id, operation_id=op, created=False,
                    status=b.status, trace_id=ctx.trace_id,
                    masked_trace=masked_trace_event(ctx, tool_name=action + "_booking",
                                                    operation_id=op, record_id=b.booking_id,
                                                    response_status="idempotent_hit"),
                    extra={"idempotent": True, "action": action})
            if (action == "start" and b.task_version_id and b.training_run_id
                    and p.training_run_id and b.training_run_id != p.training_run_id):
                raise ContractError(FailCode.FAIL_AUTHZ, "booking already belongs to a different training run")
            target = TRANSITIONS.get(b.status, {}).get(action)
            if target is None or target != target_by_action[action]:
                raise ContractError(FailCode.FAIL_BUSINESS_VALIDATION,
                                    "illegal transition: %s -> %s not allowed" % (b.status, action))
            # 检修设备不允许开启训练（人机安全边界的另一道闸）。
            if action == "start":
                eq = s.execute(select(EquipmentRow).where(
                    EquipmentRow.equipment_id == b.equipment_id)).scalars().first()
                if eq is None or eq.status != "available":
                    raise ContractError(FailCode.FAIL_BUSINESS_VALIDATION,
                                        "cannot start training: equipment not available")
                b.training_run_id = p.training_run_id or b.training_run_id or ("TR-BK-" + b.booking_id)
                b.started_at = ts
                # ---- WP05：正式预约动作**同时**产生设备使用事实 ----
                # 为什么写在这里而不是让调用方另调一次接口：
                #   「设备被开过」这件事是在 start 这一刻发生的。放到别处记录，
                #   就会出现「预约是 in_use、使用记录却为空」的自相矛盾状态，
                #   而这正是 WP04/WP05 首版被指出的缺口（使用记录靠手工/测试写入）。
                # 与状态变更**同一事务**：不会出现 half-recorded 的使用。
                self._record_usage_on_start(s, ctx, b, ts, op)
            elif action == "finish":
                b.finished_at = ts
            elif action == "release":
                b.released_at = ts
                # WP05：释放时闭合使用记录（时间与状态如实写回）。
                self._close_usage_on_release(s, b, ts)
            elif action == "cancel":
                b.cancelled_at = ts
            b.status = target
            audit = BookingAuditRow(
                record_id=p.booking_id, operation_id=op, actor_hash=actor,
                action=audit_action,
                trace_id=ctx.trace_id, created_at=ts)
            s.add(audit)
            return WriteOutcome(
                record_id=p.booking_id, operation_id=op, created=True, status=target,
                trace_id=ctx.trace_id,
                masked_trace=masked_trace_event(ctx, tool_name=action + "_booking",
                                                operation_id=op, record_id=p.booking_id),
                extra={"action": action, "from_status": b.status if False else None,
                       "training_run_id": b.training_run_id,
                       "synthetic_school_rule": "R4/R5: 结束须释放；取消仅 pending/approved（非真实校规）"})

        try:
            return run_transaction(self.Session, work, fault=fault)
        except ContractError as exc:
            if exc.fail_code is FailCode.FAIL_DB and "UNIQUE" in (exc.message or "").upper():
                raise ContractError(FailCode.FAIL_BUSINESS_VALIDATION,
                                    "concurrent lifecycle conflict") from None
            raise

    # ------------------------------------------------------------------
    # WP05：使用记录的写入点
    # ------------------------------------------------------------------
    @staticmethod
    def _record_usage_on_start(s, ctx: TrustedContext, booking, ts: str,
                               op: str) -> None:
        """在 start 状态变更的**同一事务**里落一条设备使用记录。

        幂等：usage 表上 operation_id 唯一，键为 `USE-<booking op>`。
        重复 start 会被状态机先拦下（approved -> in_use 只能一次），
        因此这里不需要额外的重复判断；即便被重放，唯一约束也会兜住。
        """
        from .models import EquipmentUsageRow
        usage_op = "USE-" + str(op)
        existing = s.execute(select(EquipmentUsageRow).where(
            EquipmentUsageRow.operation_id == usage_op)).scalars().first()
        if existing is not None:
            return
        s.add(EquipmentUsageRow(
            usage_id=new_business_id("USE-"),
            operation_id=usage_op,
            booking_id=booking.booking_id,
            training_run_id=booking.training_run_id or "",
            resource_id=booking.resource_id or booking.equipment_id,
            class_id=booking.class_id,
            source="booking_start",
            started_at=ts,
            ended_at="",
            status="in_use",
        ))

    @staticmethod
    def _close_usage_on_release(s, booking, ts: str) -> None:
        """释放设备时闭合对应的使用记录。找不到就什么都不做。

        为什么用 booking_id 找而不是 operation_id：释放可能是教师替学生做的
        （不同操作号），但**使用事实属于那笔预约**。按 booking 找才是对的。
        """
        from .models import EquipmentUsageRow
        row = s.execute(select(EquipmentUsageRow).where(
            EquipmentUsageRow.booking_id == booking.booking_id,
            EquipmentUsageRow.ended_at == "")).scalars().first()
        if row is None:
            return
        row.ended_at = ts
        row.status = "released"

    def start_training(self, ctx: TrustedContext, payload,
                       fault: Optional[str] = None) -> WriteOutcome:
        """approved -> in_use（训练开始）。记录 training_run_id 字符串镜像。"""
        return self._transition(ctx, payload, "start", fault=fault)

    def finish_training(self, ctx: TrustedContext, payload,
                        fault: Optional[str] = None) -> WriteOutcome:
        """in_use -> completed（训练结束；设备仍占用，须显式 release）。"""
        return self._transition(ctx, payload, "finish", fault=fault)

    def release_equipment(self, ctx: TrustedContext, payload,
                          fault: Optional[str] = None) -> WriteOutcome:
        """completed -> released（释放设备；此后时段重新可用）。"""
        return self._transition(ctx, payload, "release", fault=fault)

    def cancel_booking(self, ctx: TrustedContext, payload,
                       fault: Optional[str] = None) -> WriteOutcome:
        """pending/approved -> cancelled（取消并立即释放占用）。"""
        return self._transition(ctx, payload, "cancel", fault=fault)

    # ----- reads -----
    def list_bookings(self, ctx: TrustedContext, class_id: str) -> List[Dict[str, Any]]:
        """列出班级预约；硬作用域校验（不静默过滤）。扩展返回镜像字段/时间戳。"""
        require_class(ctx, class_id)
        ids = expand(class_id)
        with self.Session() as s:
            rows = s.execute(select(BookingRow).where(
                BookingRow.class_id.in_(ids)).order_by(BookingRow.id)).scalars().all()
            return [self._booking_dict(r) for r in rows]

    def booking_detail(self, ctx: TrustedContext, booking_id: str) -> Dict[str, Any]:
        """单条预约详情；跨班 -> FAIL_AUTHZ，不存在 -> FAIL_NOT_FOUND。"""
        with self.Session() as s:
            r = s.execute(select(BookingRow).where(
                BookingRow.booking_id == booking_id)).scalars().first()
            if r is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND, "booking_id not found")
            require_class(ctx, r.class_id)
            return self._booking_dict(r)

    @staticmethod
    def _booking_dict(r: BookingRow) -> Dict[str, Any]:
        return {"booking_id": r.booking_id, "class_id": r.class_id,
                "student_user_id": r.student_user_id, "equipment_id": r.equipment_id,
                "time_slot": r.time_slot, "purpose": r.purpose,
                "status": r.status, "operation_id": r.operation_id,
                "approver_user_id": r.approver_user_id,
                "task_version_id": r.task_version_id or "",
                "training_run_id": r.training_run_id or "",
                "created_at": r.created_at, "started_at": r.started_at or "",
                "finished_at": r.finished_at or "", "released_at": r.released_at or "",
                "cancelled_at": r.cancelled_at or ""}

    def list_audits(self, ctx: TrustedContext, booking_id: str) -> List[Dict[str, Any]]:
        """教师查看记录用：某预约的审计链（actor_hash 已脱敏，无明文 user_id）。"""
        d = self.booking_detail(ctx, booking_id)
        require_teacher(ctx, d["class_id"])
        with self.Session() as s:
            rows = s.execute(select(BookingAuditRow).where(
                BookingAuditRow.record_id == booking_id).order_by(
                    BookingAuditRow.id)).scalars().all()
            return [{"operation_id": a.operation_id, "actor_hash": a.actor_hash,
                     "action": a.action, "trace_id": a.trace_id,
                     "created_at": a.created_at} for a in rows]

    # ----- repair -----
    def report_repair(self, ctx: TrustedContext, payload,
                      fault: Optional[str] = None) -> WriteOutcome:
        """报修：设备 status -> "in_repair" 且开 RepairTicketRow(status="open")
        在 ONE transaction 完成；故障注入 before_commit 时两者一并回滚。
        教师显式动作边界：模型/API 只能改模拟设备状态，绝不驱动真实硬件。"""
        p = coerce(RepairInput, payload)
        ts = now_iso()
        actor = ctx.user_hash()
        op = new_business_id("RP-")
        tid = new_business_id("TK-")

        def work(s):
            # TA-20：报修改变的是「这个资源还能不能被批准」，因此必须与审批
            # 争同一把锁。否则审批可以读到 available、报修随后提交、审批再提交，
            # 把设备批给一台正在检修的机器——这正是本轮的验收点 3。
            acquire_occupancy_locks(s, [p.equipment_id])
            eq = s.execute(select(EquipmentRow).where(
                EquipmentRow.equipment_id == p.equipment_id)).scalars().first()
            if eq is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND, "equipment_id not found")
            require_class(ctx, eq.class_id)
            if eq.status != "available":
                raise ContractError(FailCode.FAIL_BUSINESS_VALIDATION,
                                    "equipment already in_repair")
            eq.status = "in_repair"
            ticket = RepairTicketRow(
                ticket_id=tid, equipment_id=p.equipment_id,
                reporter_user_id=ctx.user_id, description=p.description,
                status="open", created_at=ts)
            audit = BookingAuditRow(
                record_id=tid, operation_id=op, actor_hash=actor,
                action="OPEN_REPAIR_TICKET", trace_id=ctx.trace_id, created_at=ts)
            s.add(ticket)
            s.add(audit)
            return WriteOutcome(
                record_id=tid, operation_id=op, created=True, status="open",
                trace_id=ctx.trace_id,
                masked_trace=masked_trace_event(ctx, tool_name="report_repair",
                                                operation_id=op, record_id=tid),
                extra={"equipment_id": p.equipment_id, "equipment_status": "in_repair",
                       "synthetic_school_rule": "R3: 检修设备不可预约（非真实校规）",
                       "human_machine_boundary": "simulated equipment only; no real hardware control"})

        return run_transaction(self.Session, work, fault=fault)

    def close_repair(self, ctx: TrustedContext, ticket_id: str,
                     fault: Optional[str] = None) -> WriteOutcome:
        """教师关闭工单：ticket status -> "closed" 且设备 status -> "available"
        在 ONE transaction；非法迁移（已 closed）-> FAIL_BUSINESS_VALIDATION。"""
        ts = now_iso()
        actor = ctx.user_hash()

        def work(s):
            t = s.execute(select(RepairTicketRow).where(
                RepairTicketRow.ticket_id == ticket_id)).scalars().first()
            if t is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND, "ticket_id not found")
            # TA-20：与报修/审批同一把锁（关闭维修同样改变可用性判定）。
            acquire_occupancy_locks(s, [t.equipment_id])
            eq = s.execute(select(EquipmentRow).where(
                EquipmentRow.equipment_id == t.equipment_id)).scalars().first()
            if eq is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND, "equipment for ticket not found")
            require_teacher(ctx, eq.class_id)
            if t.status == "closed":
                raise ContractError(FailCode.FAIL_BUSINESS_VALIDATION,
                                    "illegal transition: ticket already closed")
            t.status = "closed"
            eq.status = "available"
            audit = BookingAuditRow(
                record_id=ticket_id, operation_id="CLOSE-" + ticket_id,
                actor_hash=actor, action="CLOSE_REPAIR_TICKET",
                trace_id=ctx.trace_id, created_at=ts)
            s.add(audit)
            return WriteOutcome(
                record_id=ticket_id, operation_id="CLOSE-" + ticket_id,
                created=True, status="closed", trace_id=ctx.trace_id,
                masked_trace=masked_trace_event(ctx, tool_name="close_repair",
                                                operation_id="CLOSE-" + ticket_id,
                                                record_id=ticket_id),
                extra={"equipment_id": t.equipment_id, "equipment_status": "available",
                       "human_machine_boundary": "teacher-explicit action; simulated equipment only"})

        return run_transaction(self.Session, work, fault=fault)

    # ----- helpers / counters -----
    def equipment_status(self, equipment_id: str) -> Optional[str]:
        with self.Session() as s:
            eq = s.execute(select(EquipmentRow).where(
                EquipmentRow.equipment_id == equipment_id)).scalars().first()
            return eq.status if eq is not None else None

    def count_bookings(self) -> int:
        with self.Session() as s:
            return int(s.execute(select(func.count(BookingRow.id))).scalar_one())

    def count_tickets(self) -> int:
        with self.Session() as s:
            return int(s.execute(select(func.count(RepairTicketRow.id))).scalar_one())

    def count_audits(self) -> int:
        with self.Session() as s:
            return int(s.execute(select(func.count(BookingAuditRow.id))).scalar_one())