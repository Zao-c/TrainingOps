# -*- coding: utf-8 -*-
"""V2-CORE-BUSINESS-REBASE：合成时段资源 + 可用性解析（只读辅助）。

人机安全边界（必须随代码保留）
------------------------------
本模块只处理 100% 合成 / 模拟设备的时段，绝不读取真实设备台账、绝不驱动
任何真实硬件、绝不自动判定设备安全。设备停用/恢复只允许教师显式动作
（BookingService.report_repair / close_repair）。这里只做「查询」和「合成
种子数据生成」，不写任何业务状态。

合成学校规则（SYNTHETIC SCHOOL RULE，非真实校规，仅用于可复现业务链验证）
------------------------------------------------------------------------
  R1 同一模拟设备同一时段排他：pending/approved/in_use/completed 任一即占用；
  R2 检修（设备 status=in_repair）或时段 status=blocked 时不可预约；
  R3 训练结束(completed)仍占用，必须显式释放(released)才回到可占用池；
  R4 取消仅 pending/approved 允许，且立即释放占用。
真实校规 / 审批链 / 角色规则仍待教学方书面确认（docs/01-business-requirements.md），
本模块不冒充真实规则。
"""
from __future__ import annotations
from typing import Any, Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from src.contracts import ContractError, FailCode, TrustedContext
from src.contracts.class_ids import canonical, expand
from .models import EquipmentRow, BookingRow, TimeSlotRow
from .service import require_class

# 注意 import 位置：resource_tree 在函数内 import booking 之外的模块，两者互不
# 循环依赖；这里放在模块顶层是为了让 "ResourceTreeService" 在任何分支都可见。
# （TA-24 踩到过一次：只在函数内局部 import，另一条分支引用时 NameError，
#  结果冒成 FAIL_DB 500 而不是业务错误。）
from .resource_tree import ResourceTreeService, hhmm_to_min

#: 被视为「占用设备」的预约状态。与 booking.ALL_HOLDING_STATUSES 同源：
#: completed 仍占用设备（合成规则 R4：训练结束必须显式 release 才释放），
#: 只有 released/cancelled/rejected 不占用。
OCCUPYING_STATUSES = ("pending", "approved", "in_use", "completed")


def _active_booking_exists(s, equipment_id: str, time_slot: str) -> bool:
    """同一设备同一时段是否存在占用中的预约（服务端权威判定）。"""
    row = s.execute(select(BookingRow.id).where(
        BookingRow.equipment_id == equipment_id,
        BookingRow.time_slot == time_slot,
        BookingRow.status.in_(OCCUPYING_STATUSES)).limit(1)).first()
    return row is not None


def resolve_interval(s, equipment_id: str, time_slot: str) -> Optional[tuple]:
    """从时段目录把 `time_slot` 解析成 `(date, start, end)`；无法唯一确定返回 None。

    TA-23（P1）：现有页面只提交「设备 + 已登记时段键」（`2026-11-09T08:00`），
    **不带** slot_start/slot_end。TA-22 之前这种请求被当成「区间未知 → 0/0」，
    于是目录明明能唯一识别 08:00-09:00，它却与整室 08:30-09:30 并存。

    判定标准与 `ResourceTreeService.recover_legacy_interval` 完全一致——同一份
    目录、同一份"可判定"定义，只是这里解析的是**当前请求**而不是已存的行：
      * 该设备该日期下恰好一个时段的 START 与 time_slot 的起始时刻相同 -> 采用；
      * 没有候选、或有多个候选（同起点不同终点）-> None，**保持精确匹配语义**。

    绝不臆造区间：猜错的方向要么误拦合法预约，要么放过真实重叠。
    """
    text = (time_slot or "").strip()
    head, _, tail = text.partition("T")
    if not tail:
        return None
    try:
        day = _normalize_day(head)
    except ContractError:
        return None
    if not day or not equipment_id:
        return None
    # TA-27（P1）：按**分钟数**匹配，不按原始字符串。
    # 目录里登记的是 `08:00`，旧页面提交的是 `8:00`——两者是同一时刻
    # (`hhmm_to_min` 都得到 480)，但字符串比较不相等。上一版直接
    # `TimeSlotRow.start == tail`，于是 `8:00` 查不到候选、解析成 None，
    # 调用方把区间当成「未知」而跳过封锁检查，封锁被等价写法绕开。
    # 与 `recover_legacy_interval` 共用同一套「日期 + 分钟」口径。
    try:
        wanted = hhmm_to_min(tail)
    except ContractError:
        return None
    rows = s.execute(select(TimeSlotRow).where(
        TimeSlotRow.equipment_id == equipment_id,
        TimeSlotRow.date == day)).scalars().all()
    spans = set()
    for c in rows:
        try:
            if hhmm_to_min(c.start) != wanted:
                continue
            spans.add((hhmm_to_min(c.start), hhmm_to_min(c.end)))
        except ContractError:
            continue
    if len(spans) != 1:
        return None
    start_min, end_min = next(iter(spans))
    return day, "%02d:%02d" % (start_min // 60, start_min % 60), \
        "%02d:%02d" % (end_min // 60, end_min % 60)


def _normalize_day(value: str) -> str:
    """把日期规范化成 YYYY-MM-DD；非法返回空串。

    与 resource_tree.normalize_date 同口径，但这里不抛错——解析失败只是
    "无法从目录识别"，调用方据此退回旧语义，而不是让请求直接失败。
    """
    from .resource_tree import normalize_date
    try:
        return normalize_date(value)
    except ContractError:
        return ""


def blocked_slot_reason(s, equipment_id: str, date: str,
                        start_min: int, end_min: int) -> str:
    """该设备该日是否有一条 blocked 目录行**完整覆盖**请求区间；返回 slot_id 或空串。

    TA-24：目录里的 blocked 是「这段时间被封锁」的权威声明。旧创建走"只给时段键"
    分支时完全没读它，于是封锁时段能被创建成待审批预约。

    匹配口径刻意保守：只认同设备、同一天、起止**完全相同**的那一条目录行。
    不做"包含/覆盖"推算——目录定义的是可预约窗口，未定义的时间是自由的
    （验收要求这类时间仍可预约）；用区间推理去扩大封锁范围会误伤自由时间。
    """
    if not date or (start_min == 0 and end_min == 0):
        return ""
    rows = s.execute(select(TimeSlotRow).where(
        TimeSlotRow.equipment_id == equipment_id,
        TimeSlotRow.date == date,
        TimeSlotRow.status == "blocked")).scalars().all()
    for row in rows:
        if (_minutes(row.start), _minutes(row.end)) == (start_min, end_min):
            return row.slot_id
    return ""


def _minutes(value: str) -> int:
    """内部用的宽松分钟转换；解析失败返回 -1（用于比较，不抛错）。"""
    from .resource_tree import hhmm_to_min as _h
    try:
        return _h(value)
    except ContractError:
        return -1


def slot_is_available(s, equipment_id: str, date: str, start: str,
                      end: str) -> tuple:
    """返回 (available: bool, reason: str)。理由是非敏感的可解释文本。

    供 GET /api/booking/slots 与 create_booking 复用同一套判定，避免「查询说
    能约、提交却被拒」的双口径。time_slot 由 date+start 拼成既有 BookingRow
    的 64 字符串（如 "2026-11-09T08:00"），保持与 C1~C7 的冲突检测兼容。
    """
    eq = s.execute(select(EquipmentRow).where(
        EquipmentRow.equipment_id == equipment_id)).scalars().first()
    if eq is None:
        return False, "equipment_not_found"
    # 目录行存在性检查先做：不存在 -> slot_not_defined（与"被封锁"是两回事）。
    slot = s.execute(select(TimeSlotRow).where(
        TimeSlotRow.equipment_id == equipment_id,
        TimeSlotRow.date == date,
        TimeSlotRow.start == start,
        TimeSlotRow.end == end)).scalars().first()
    if slot is None:
        return False, "slot_not_defined"
    if slot.status != "open":
        return False, "slot_blocked_by_maintenance"
    # TA-24：维修（含目录封锁）与占用改由**统一判定**回答，与两个写入口同一份代码。
    # 之前这里自己拼判定，锁/维修/封锁的口径迟早与写路径分叉。
    from .resource_tree import hhmm_to_min, validate_interval
    try:
        start_min, end_min = hhmm_to_min(start), hhmm_to_min(end)
        validate_interval(start_min, end_min)
    except ContractError:
        return False, "invalid_interval"
    block = ResourceTreeService.block_reason(
        s, equipment_id, start_min, end_min, booking_date=date,
        slot_text=date + "T" + start)
    if block is None:
        return True, "available"
    if block["reason"] == "resource_in_maintenance":
        # 保留既有对外文案：设备在修 -> equipment_in_repair；目录封锁 -> blocked 文案。
        return (False, "equipment_in_repair" if block.get("resource_status") == "in_repair"
                else "slot_blocked_by_maintenance")
    return False, "slot_already_booked"


def build_time_slot(equipment_id: str, date: str, start: str, end: str,
                    capacity: int = 1, status: str = "open") -> TimeSlotRow:
    """生成一条 100% 合成的时段行（id 确定性，便于种子幂等）。"""
    sid = "SLOT-" + equipment_id + "-" + date.replace("-", "") + "-" + start.replace(":", "")
    return TimeSlotRow(slot_id=sid, equipment_id=equipment_id, date=date,
                       start=start, end=end, capacity=capacity, status=status)


class TimeSlotService:
    """只读时段查询服务；绝不写任何状态（写路径在 BookingService）。"""

    def __init__(self, session_factory: sessionmaker):
        self.Session = session_factory

    def list_slots(self, ctx: TrustedContext, equipment_id: str,
                   date: str = "") -> List[Dict[str, Any]]:
        """查询可用时段。硬班级作用域：设备不属于本班 -> FAIL_AUTHZ。

        返回该设备（可按 date 过滤）的全部合成时段，逐条给出 available + reason。
        设备不存在 -> FAIL_NOT_FOUND；跨班 -> FAIL_AUTHZ（绝不静默 404）。
        """
        with self.Session() as s:
            eq = s.execute(select(EquipmentRow).where(
                EquipmentRow.equipment_id == equipment_id)).scalars().first()
            if eq is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND, "equipment_id not found")
            cid = canonical(eq.class_id)
            require_class(ctx, cid)
            q = select(TimeSlotRow).where(TimeSlotRow.equipment_id == equipment_id)
            if date:
                q = q.where(TimeSlotRow.date == date)
            rows = s.execute(q.order_by(TimeSlotRow.date, TimeSlotRow.start)).scalars().all()
            out: List[Dict[str, Any]] = []
            for r in rows:
                ok, reason = slot_is_available(s, equipment_id, r.date, r.start, r.end)
                out.append({
                    "slot_id": r.slot_id, "equipment_id": r.equipment_id,
                    "date": r.date, "start": r.start, "end": r.end,
                    "time_slot": r.date + "T" + r.start,
                    "capacity": r.capacity, "status": r.status,
                    "available": ok, "reason": reason,
                    "synthetic_school_rule": "R1/R2: 同一设备同一时段排他；检修/阻断不可约（非真实校规）",
                })
            return out

    def count_slots(self) -> int:
        from sqlalchemy import func
        with self.Session() as s:
            return int(s.execute(select(func.count(TimeSlotRow.id))).scalar_one())