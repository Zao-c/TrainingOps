# -*- coding: utf-8 -*-
"""WP02 / TA-15：房间 → 工位 → 设备资源树与半开区间冲突判定。

业务问题 business problem
----------------------
预约域原本只有平铺的 equipment + time_slot：同一台设备同一时段排他，靠部分唯一
索引兜底。教学现场是三层资源（整室 / 工位 / 设备），占用是有传导关系的：

  * 父先占子：整室被排课占用后，其中的工位与设备都不能再被单独约走；
  * 子占父：某台设备被占用后，其父工位与父房间也随之中断（一个工位同一时刻
    不能被两个用途共用，一个房间同理）；
  * 兄弟不冲突：同房间下的 A 工位与 B 工位互不相干，可以同时使用。

  判定语义因此是「祖先或自身」这条链的交集，而不是「子树交集」。写成子树交集
会让兄弟资源互相误判冲突——这是本轮最容易写错、也最容易靠测试漏掉的一处。

区间语义
--------
  * 半开区间 [start, end)：09:00-10:00 与 10:00-11:00 **不冲突**（相邻），
    09:00-10:00 与 09:30-10:30 冲突（部分重叠），包含关系也冲突。
  * 闭区间写法会把相邻误判为冲突，这是预约系统里最常见的 off-by-one。

历史数据兼容
------------
  既有预约行没有区间（start_min/end_min 为 0/0）。它们继续按原来的
  「equipment_id + time_slot 精确相等」判定，绝不因为新增区间列就改变旧语义：
  历史行既不会被新行误判冲突，也不会漏判。

人机安全边界（必须随代码保留）
------------------------------
  本模块只处理 100% 合成/模拟教学资源，绝不读取真实设备台账、绝不驱动真实硬件、
  绝不自动判定设备安全。资源维护态只能由教师显式动作修改（见 BookingService）。
  真实楼层/门禁/消防规则未接入，也不能由本模块推出。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from src.contracts import ContractError, FailCode, TrustedContext
from src.contracts.class_ids import canonical
from src.shared.ids import new_business_id

from .models import BookingAuditRow, BookingRow, EquipmentRow, ResourceNodeRow
from .occupancy import acquire_occupancy_locks
from .service import _Strict, coerce, now_iso, require_class, run_transaction, WriteOutcome

#: 视为占用资源的状态；与 booking.ALL_HOLDING_STATUSES 同源（completed 仍占用，
#: 必须显式 release 才释放）。此处内联一份以免循环 import：booking 会 import 本模块。
HOLDING_STATUSES: Tuple[str, ...] = ("pending", "approved", "in_use", "completed")

#: 可预约的资源类型。设备沿用既有 equipment 表，因此三种都可能在 bookings.resource_id 出现。
RESOURCE_KINDS: Tuple[str, ...] = ("room", "workstation", "equipment")

#: 一天 1440 分钟；区间必须落在 [0, 1440] 内且 start < end。
DAY_MINUTES = 24 * 60


def overlap(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    """半开区间是否重叠：[a_start, a_end) ∩ [b_start, b_end) 非空。

    相邻（a_end == b_start 或 b_end == a_start）返回 False，这是本模块的核心约定。
    """
    return a_start < b_end and b_start < a_end


def hhmm_to_min(value: str) -> int:
    """把 "HH:MM" 转成当天分钟数；非法输入 -> FAIL_BUSINESS_VALIDATION。"""
    text = (value or "").strip()
    parts = text.split(":")
    if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
        raise ContractError(FailCode.FAIL_BUSINESS_VALIDATION, "invalid time: " + text)
    hour, minute = int(parts[0]), int(parts[1])
    if hour > 24 or minute > 59 or (hour == 24 and minute != 0):
        raise ContractError(FailCode.FAIL_BUSINESS_VALIDATION, "invalid time: " + text)
    return hour * 60 + minute


def validate_interval(start_min: int, end_min: int) -> None:
    """半开区间合法性：0 <= start < end <= 1440。"""
    if start_min < 0 or end_min > DAY_MINUTES:
        raise ContractError(FailCode.FAIL_BUSINESS_VALIDATION, "interval out of day range")
    if start_min >= end_min:
        raise ContractError(FailCode.FAIL_BUSINESS_VALIDATION,
                            "empty or inverted interval: [%d, %d)" % (start_min, end_min))


def split_slot_key(value: str) -> Tuple[str, str]:
    """把时段键拆成 (日期, 时刻)；没有分隔符时日期为空、整串当时刻。

    TA-26（P1）：调用方曾写 `canonical_slot_key(*key.split("T", 1))`，
    而旧键 `LEGACY-MON-A` 没有 `T`，split 只返回 1 个元素 ->
    `TypeError: missing required positional argument` -> HTTP 500。

    合法旧键是这个系统的真实输入（历史行、外部调用方都可能没有 T），
    因此解析必须容错：拆不出来就当作"整串都是时刻"，由 canonical_slot_key
    尝试解析；解析不了就原样返回，走精确比较。
    """
    text = (value or "").strip()
    day, sep, clock = text.partition("T")
    if not sep:
        return "", text
    return day, clock


def canonical_slot_key(day: str, start: str) -> str:
    """规范时段键：`YYYY-MM-DDTHH:MM`，时刻一律补成两位。

    TA-25（P1）：`7:00` 与 `07:00` 是同一时刻，`hhmm_to_min` 也这么认为
    （都是 420 分钟），但落库与兜底比较用的是**原始字符串**——于是
    `2026-11-09T7:00` 与 `2026-11-09T07:00` 成了两个键，整室与子设备各写一笔。

    规范化的位置必须只有一处，且**写入与比较共用**：只在比较时规范化，
    库里仍是原始写法；只在写入时规范化，历史行又对不上。这里统一成一个函数，
    四种场景（查询、写入、冲突比较、历史回读）都调用它。

    起点无法解析时原样返回 `day + "T" + start`——不猜，保留调用方的原始写法，
    让"不可解析的历史键继续使用其原字符串"这条约定成立。
    """
    d = (day or "").strip()
    s = (start or "").strip()
    if not d or not s:
        return (d + "T" + s) if d else s
    # TA-26（P1）：日期也要规范化。`2026-11-9` 与 `2026-11-09` 是同一天，
    # 若只补时刻不补日期，父子资源仍会各写一笔（复验的第二个失败点）。
    # 日期无法解析时保留原写法，与时刻的处理一致。
    try:
        d = normalize_date(d)
    except ContractError:
        pass
    try:
        minutes = hhmm_to_min(s)
    except ContractError:
        return d + "T" + s
    return d + "T" + "%02d:%02d" % (minutes // 60, minutes % 60)


def normalize_date(value: str) -> str:
    """把输入日期规范成 YYYY-MM-DD；非法输入 -> FAIL_BUSINESS_VALIDATION。

    为什么要规范化而不是直接比字符串：末尾空格、单数字月日（2026-1-9）这类写法
    在字符串比较下会被当成不同的日子——查询说能用、提交却拒绝，或者同一自然日
    被拆成两笔占用。查询与提交必须共用这一个函数（TA-16 的 P1）。
    """
    text = (value or "").strip()
    parts = text.split("-")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        raise ContractError(FailCode.FAIL_BUSINESS_VALIDATION, "invalid date: " + text)
    y, m, d = (int(p) for p in parts)
    if not (1 <= m <= 12 and 1 <= d <= 31) or y < 1970 or y > 9999:
        raise ContractError(FailCode.FAIL_BUSINESS_VALIDATION, "invalid date: " + text)
    return "%04d-%02d-%02d" % (y, m, d)


def date_from_time_slot(time_slot: str) -> str:
    """从既有 time_slot（形如 2026-11-09T09:00）取日期部分；取不到返回空串。

    历史行没有 booking_date，但 time_slot 一直带着日期。仅当该行**确有区间**
    （start_min/end_min 非 0）时才可从 time_slot 推导——真正未登记区间的旧行
    保持空串，继续走旧的精确相等口径。
    """
    text = (time_slot or "").strip()
    head = text.split("T")[0]
    try:
        return normalize_date(head)
    except ContractError:
        return ""


def effective_booking_date(row) -> str:
    """一行预约的有效日期：优先 booking_date，否则从 time_slot 推导。"""
    if row.booking_date:
        return row.booking_date
    if row.start_min or row.end_min:
        return date_from_time_slot(row.time_slot)
    return ""


class ResourceNodeInput(_Strict):
    """新建资源节点。class_id 由路由/服务注入，不接受 payload 冒充。"""
    node_id: str = Field(default="", max_length=64)
    kind: str = Field(min_length=1, max_length=16)
    name: str = Field(min_length=1, max_length=128)
    parent_id: str = Field(default="", max_length=64)
    status: str = Field(default="available", max_length=32)


class ResourceBookingInput(_Strict):
    """按资源节点 + 半开区间预约（WP02 新口径）。"""
    operation_id: str = Field(min_length=1, max_length=64)
    resource_id: str = Field(min_length=1, max_length=64)
    date: str = Field(min_length=8, max_length=16)
    start: str = Field(min_length=4, max_length=8)
    end: str = Field(min_length=4, max_length=8)
    purpose: str = Field(default="", max_length=500)
    equipment_id: str = Field(default="", max_length=64)


class ResourceTreeService:
    """资源树读写 + 区间冲突判定。

    写操作与既有 BookingService 共用同一 Session/事务设施：一条预约要么连同
    审计一起写入，要么整体回滚，不存在「占了资源但没留痕」的中间态。
    """

    def __init__(self, session_factory: sessionmaker):
        self.Session = session_factory

    # ----- 树结构读取 -----
    @staticmethod
    def _rows(s) -> List[ResourceNodeRow]:
        return list(s.execute(select(ResourceNodeRow)).scalars().all())

    @staticmethod
    def _build_index(rows: List[ResourceNodeRow]) -> Dict[str, ResourceNodeRow]:
        """节点索引：resource_nodes 行 + 已挂载设备的虚拟节点。

        设备沿用既有 equipment 表，不写进 resource_nodes。但它必须参与祖先链，
        否则 ancestor_chain(EQ1) 会断在设备自己身上，出现「整室已占用、里面的设备
        仍可约」的漏判——这是第一版实现被测试抓到的真实缺陷。
        因此这里为每个 equipment_parent_id 非空的工位补一条虚拟设备节点。
        """
        index: Dict[str, ResourceNodeRow] = {r.node_id: r for r in rows}
        for r in rows:
            if r.equipment_parent_id and r.equipment_parent_id not in index:
                index[r.equipment_parent_id] = ResourceNodeRow(
                    node_id=r.equipment_parent_id, class_id=r.class_id,
                    kind="equipment", name=r.equipment_parent_id,
                    parent_id=r.node_id, status=r.status, created_at=r.created_at)
        return index

    @staticmethod
    def ancestors(node_id: str, index: Dict[str, ResourceNodeRow]) -> List[str]:
        """返回 node_id 及其全部祖先（含自身），从近到远；断链或成环时停止。"""
        chain: List[str] = []
        seen = set()
        cur = node_id
        while cur and cur not in seen:
            seen.add(cur)
            chain.append(cur)
            node = index.get(cur)
            if node is None:
                break
            cur = node.parent_id
        return chain

    @classmethod
    def ancestor_chain(cls, s, node_id: str) -> List[str]:
        """在给定会话内解析某资源的祖先链（含自身）。"""
        return cls.ancestors(node_id, cls._build_index(cls._rows(s)))

    def list_nodes(self, ctx: TrustedContext, class_id: str) -> List[Dict[str, Any]]:
        """列出本班资源树（扁平，带 parent_id 与祖先链），跨班 FAIL_AUTHZ。

        TA-22（P2）：**必须包含已挂载到工位的设备**。TA-21 只返回 resource_nodes
        的行，而设备沿用既有 equipment 表、不写进 resource_nodes，于是教师和 Agent
        从这个入口根本看不到那台机械臂，更看不到它的维修状态——挂载关系只存在于
        `_build_index` 生成的虚拟节点里，从未出现在返回值中。

        设备行的 name/status 读 **equipment 的真实记录**（不是把 equipment_id 当名字，
        也不复制一份可能过期的状态）：维修状态是教师显式动作的结果，必须与
        `report_repair` 写入的同一列一致。
        """
        cid = canonical(class_id)
        require_class(ctx, cid)
        with self.Session() as s:
            rows = [r for r in self._rows(s) if r.class_id == cid]
            index = self._build_index(self._rows(s))
            out: List[Dict[str, Any]] = [{
                "node_id": r.node_id, "kind": r.kind, "name": r.name,
                "parent_id": r.parent_id, "status": r.status,
                "chain": self.ancestors(r.node_id, index),
            } for r in rows]

            # 已挂载设备：resource_nodes 里只记了 equipment_parent_id 指向工位。
            mounted = [r.equipment_parent_id for r in rows if r.equipment_parent_id]
            if mounted:
                equipment = {e.equipment_id: e for e in s.execute(
                    select(EquipmentRow).where(
                        EquipmentRow.equipment_id.in_(mounted))).scalars().all()}
                for equipment_id in mounted:
                    eq = equipment.get(equipment_id)
                    if eq is None or canonical(eq.class_id) != cid:
                        # 设备行缺失或属于别的班：不出现在本班树里。
                        # 静默补一条假节点会让教师以为设备存在且可用。
                        continue
                    parent = next((r.node_id for r in rows
                                   if r.equipment_parent_id == equipment_id), "")
                    out.append({
                        "node_id": equipment_id, "kind": "equipment",
                        # 名称取真实台账记录；缺失时回落到 ID（不编造）。
                        "name": eq.name or equipment_id,
                        "parent_id": parent,
                        # 状态取 equipment 表的权威值（in_repair 等）。
                        "status": eq.status,
                        "chain": self.ancestors(equipment_id, index),
                        # 让调用方一眼区分「数据库行」与「device 台账行」。
                        "source": "equipment",
                    })
            return out

    # ----- 树结构写入 -----
    def create_node(self, ctx: TrustedContext, payload, class_id: str) -> WriteOutcome:
        """新建 room/workstation。parent 必须存在且同班，否则 FAIL_BUSINESS_VALIDATION。

        房间只能是根（parent_id 为空）；工位必须挂在房间下。这条约束写在服务里，
        而不是只写在文档里——否则第一棵歪掉的树就会让后面的判定全部失真。
        """
        p = coerce(ResourceNodeInput, payload)
        from .service import require_teacher
        cid = canonical(class_id)
        require_teacher(ctx, cid)
        require_class(ctx, cid)
        if p.kind not in ("room", "workstation"):
            raise ContractError(FailCode.FAIL_BUSINESS_VALIDATION,
                                "kind must be room|workstation, got " + p.kind)
        ts = now_iso()
        nid = p.node_id or new_business_id("RN-")

        def work(s):
            if s.execute(select(ResourceNodeRow).where(
                    ResourceNodeRow.node_id == nid)).scalars().first() is not None:
                raise ContractError(FailCode.FAIL_BUSINESS_VALIDATION,
                                    "resource node already exists: " + nid)
            if p.parent_id:
                parent = s.execute(select(ResourceNodeRow).where(
                    ResourceNodeRow.node_id == p.parent_id)).scalars().first()
                if parent is None:
                    raise ContractError(FailCode.FAIL_BUSINESS_VALIDATION,
                                        "parent node not found: " + p.parent_id)
                if parent.class_id != cid:
                    raise ContractError(FailCode.FAIL_AUTHZ, "parent belongs to another class")
                if parent.kind != "room" or p.kind != "workstation":
                    raise ContractError(FailCode.FAIL_BUSINESS_VALIDATION,
                                        "only room -> workstation is supported")
            elif p.kind != "room":
                raise ContractError(FailCode.FAIL_BUSINESS_VALIDATION,
                                    "workstation requires a parent room")
            s.add(ResourceNodeRow(node_id=nid, class_id=cid, kind=p.kind,
                                  name=p.name, parent_id=p.parent_id,
                                  status=p.status, created_at=ts))
            s.flush()
            return WriteOutcome(
                record_id=nid, operation_id=nid, created=True, status=p.status,
                trace_id=ctx.trace_id, masked_trace=None,
                extra={"node_id": nid, "kind": p.kind, "parent_id": p.parent_id})

        return run_transaction(self.Session, work)

    def attach_equipment(self, ctx: TrustedContext, equipment_id: str,
                         workstation_id: str) -> Dict[str, Any]:
        """把既有 equipment 行挂到工位下；设备与工位必须同班。

        历史 equipment 行不需要预置资源节点即可被挂载，这是「旧数据兼容」的实现点。

        TA-16 补齐两条写入约束（TA-15 只校验了班级）：
          1. 改拓扑是教师动作。学生即便属于本班也不能重挂设备——否则祖先链
             会被学生单方面改写，进而改变别人能不能预约；
          2. 一台设备只能有一个有效父工位。多工位同时映射会让 ancestor_chain
             随机取其一，冲突判定随之失真。这里直接拒绝重复挂载，
             而不是静默覆盖：覆盖会让旧工位「悄悄少一台设备」而无人察觉。
        """
        with self.Session() as s:
            eq = s.execute(select(EquipmentRow).where(
                EquipmentRow.equipment_id == equipment_id)).scalars().first()
            if eq is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND, "equipment_id not found")
            cid = canonical(eq.class_id)
            from .service import require_teacher
            require_teacher(ctx, cid)
            ws = s.execute(select(ResourceNodeRow).where(
                ResourceNodeRow.node_id == workstation_id)).scalars().first()
            if ws is None:
                raise ContractError(FailCode.FAIL_BUSINESS_VALIDATION,
                                    "workstation not found: " + workstation_id)
            if ws.kind != "workstation":
                raise ContractError(FailCode.FAIL_BUSINESS_VALIDATION,
                                    "target is not a workstation: " + ws.node_id)
            if canonical(ws.class_id) != cid:
                raise ContractError(FailCode.FAIL_AUTHZ, "workstation belongs to another class")
            # 单设备唯一归属：任何**其他**工位已持有该设备时拒绝。
            holders = s.execute(select(ResourceNodeRow.node_id).where(
                ResourceNodeRow.equipment_parent_id == equipment_id,
                ResourceNodeRow.node_id != ws.node_id)).scalars().all()
            if holders:
                raise ContractError(
                    FailCode.FAIL_BUSINESS_VALIDATION,
                    "equipment already mounted on workstation: " + holders[0])
            ws.equipment_parent_id = equipment_id
            s.commit()
            return {"equipment_id": equipment_id, "workstation_id": ws.node_id,
                    "class_id": cid, "chain": self.ancestors(
                        workstation_id, self._build_index(self._rows(s)))}

    # ----- 统一判定（TA-24） -----
    @classmethod
    def block_reason(cls, s, resource_id: str, start_min: int, end_min: int,
                     booking_date: str = "", slot_text: str = "") -> Optional[Dict[str, str]]:
        """一次性回答「这笔预约为什么不能被接受」；None 表示可以。

        TA-24 的核心：**三种请求形状（旧页面只给时段键 / 旧完整区间 / 新区间入口）
        必须进入同一个判定**。此前判定散在各入口，谁能通过取决于"走的是哪条分支"：
        旧页面分支跳过了维修与目录封锁，新区间入口不读目录封锁。

        判定顺序固定（与既有对外文案一致，便于调用方维持契约）：
          1. 资源及其祖先链的维修状态 -> resource_in_maintenance；
          2. 目录里同一资源、同一日、**完全覆盖**该区间的 blocked 时段
             -> resource_in_maintenance；
          3. 占用冲突 -> resource_conflict。

        blocked 的匹配口径：只认同设备同一天、且起止与请求**完全相同**的目录行。
        不做区间覆盖推算——目录是"可预约窗口"的定义，不是排班表；用推理去扩展
        封锁范围会误伤目录未定义的自由时间（验收明确要求这类时间仍可预约）。
        """
        from .booking_slots import blocked_slot_reason

        status = cls._resource_status(s, resource_id)
        if status != "available":
            return {"reason": "resource_in_maintenance", "resource_id": resource_id,
                    "resource_status": status}

        blocked = blocked_slot_reason(s, resource_id, booking_date, start_min, end_min)
        if blocked:
            return {"reason": "resource_in_maintenance", "resource_id": resource_id,
                    "resource_status": "blocked", "slot_id": blocked}

        conflicts = cls.conflicting_bookings(
            s, resource_id, start_min, end_min, booking_date=booking_date,
            slot_text=slot_text)
        if conflicts:
            return {"reason": "resource_conflict", "resource_id": resource_id,
                    "conflict_with": conflicts[0].booking_id}
        return None

    # ----- 冲突判定 -----
    @classmethod
    def conflicting_bookings(cls, s, resource_id: str, start_min: int, end_min: int,
                             exclude_operation_id: str = "",
                             booking_date: str = "",
                             slot_text: str = "") -> List[BookingRow]:
        """返回与 [start_min, end_min) 在「同一条上下级链」上冲突的占用行。

        判定规则（lineage，不是集合交集——这里第一版写错过一次）：
          A 与 B 冲突 <=> A 在 B 的祖先链上，或 B 在 A 的祖先链上。
        兄弟资源（同房间下的两个工位/两台设备）只共享祖先、互不在对方链上，
        因此可以同时使用。若写成「祖先链求交集」，兄弟会因为共享的 ROOM 而
        被判成冲突，整室永远只能约一台设备。

          1. 取本资源的祖先链（含自身）；
          2. 对每条占用行取它自己的祖先链（含自身）；
          3. 任一方包含另一方即 lineage 冲突；
          4. 日期必须相同——11 月 9 日的 09:00-10:00 与 11 月 10 日的同一区间
             是两笔互不相干的预约。只比较当天分钟数会把第二天误判成冲突
             （TA-15 的 P1，双后端都复现过）；
          5. 区间按半开比较；历史行（0/0）不参与**区间**判定，但「同一链上同一
             time_slot」仍按旧口径判冲突（slot_text 传入时生效）。旧口径订单对
             区间判定是隐形的，若整行跳过，同一时段就能被第二个入口再约一次；
          6. **调用方必须已持有祖先链互斥锁**（occupancy.acquire_occupancy_locks），
             否则本函数读到的「无冲突」在并发下不成立——它只负责判定，不负责隔离。
        """
        index = cls._build_index(cls._rows(s))
        own_chain = set(cls.ancestors(resource_id, index))
        own_chain.add(resource_id)

        rows = s.execute(select(BookingRow).where(
            BookingRow.status.in_(HOLDING_STATUSES))).scalars().all()
        conflicts: List[BookingRow] = []
        for row in rows:
            if exclude_operation_id and row.operation_id == exclude_operation_id:
                continue
            row_resource = row.resource_id or row.equipment_id
            if not row_resource:
                continue
            row_chain = set(cls.ancestors(row_resource, index))
            row_chain.add(row_resource)
            if row.equipment_id:
                row_chain.add(row.equipment_id)
            lineage = bool(row_resource in own_chain or resource_id in row_chain
                           or (row.equipment_id and row.equipment_id in own_chain))
            # 历史行（未登记区间）不参与**区间**判定，保持旧语义——但「同一条链上
            # 同一 time_slot」仍是冲突。TA-20 之前这里直接 continue，于是旧口径
            # 建的单设备预约（只有 time_slot，没有 start_min/end_min）对新接口
            # 完全隐形：同一个 09:00 时段能被约第二次。那只在旧路径 create_booking
            # 自己的 SELECT 里才拦得住，跨入口就是漏的。
            if row.start_min == 0 and row.end_min == 0:
                # TA-22（P1）：先尝试从时段目录**可判定地**还原区间。能还原就当作
                # 区间预约参与重叠判定；不能还原才退回「time_slot 精确相等」。
                recovered = cls.recover_legacy_interval(s, row)
                if recovered is not None:
                    row_start, row_end = recovered
                    row_date = effective_booking_date(row)
                    if booking_date and row_date and row_date != booking_date:
                        continue
                    if lineage and overlap(start_min, end_min, row_start, row_end):
                        conflicts.append(row)
                    continue
                # 无法确定区间：保持旧行为（同链同 time_slot 即冲突），
                # 但比较用规范键（TA-25：7:00 与 07:00 是同一时刻）。
                if not (lineage and canonical_slot_key(*split_slot_key(slot_text)) ==
                        canonical_slot_key(*split_slot_key(row.time_slot))):
                    continue
                conflicts.append(row)
                continue
            if not lineage:
                continue
            # TA-24（P1）：**本次请求**缺区间（0/0）时，同一链上「相同规范化 time_slot」
            # 必须按精确匹配判冲突。此前只有"已存行缺区间"会走兜底，反过来
            # （请求缺区间、已存行有区间）仍走半开比较——于是提交顺序不同结论不同：
            # 整室先约 07:00-08:00、旧页面再约机械臂 07:00 时段键，第二笔无人拦。
            # 原则：任一侧缺区间且同链时，用同一个时间键做精确匹配；不推算重叠。
            if start_min == 0 and end_min == 0:
                # TA-25（P1）：兜底比较也要用**规范键**。不可解析的历史键保留
                # 原字符串（canonical_slot_key 会原样返回），因此旧行为不变。
                if slot_text and canonical_slot_key(
                        *split_slot_key(slot_text)) == canonical_slot_key(
                        *split_slot_key(row.time_slot)):
                    conflicts.append(row)
                continue
            # 日期维度：两侧都必须有可比日期才判定「不同日」。
            # 旧行可能没有 booking_date（TA-15 写入的区间行），此时从 time_slot
            # 推导——它有真实区间，却在升级时被填空，若不推导就会误拦次日
            # （TA-16 的 P1）。真正未登记区间的旧行在上一行已因 0/0 被跳过，
            # 不会走到这里。
            row_date = effective_booking_date(row)
            if booking_date and row_date and row_date != booking_date:
                continue
            if overlap(start_min, end_min, row.start_min, row.end_min):
                conflicts.append(row)
        return conflicts

    def check_availability(self, ctx: TrustedContext, resource_id: str,
                           date: str, start: str, end: str) -> Dict[str, Any]:
        """只读可用性判定；与写路径共用同一套函数，避免「查询说能约、提交被拒」。

        日期先规范化再比较，与 create_resource_booking 完全同口径。
        """
        day = normalize_date(date)
        start_min, end_min = hhmm_to_min(start), hhmm_to_min(end)
        validate_interval(start_min, end_min)
        with self.Session() as s:
            cid = self._resolve_class(s, resource_id)
            require_class(ctx, cid)
            # TA-24：改走统一判定（维修 + 目录封锁 + 占用），
            # 与旧档期查询、两个写入口共用同一个 block_reason。
            block = self.block_reason(s, resource_id, start_min, end_min,
                                      booking_date=day,
                                      slot_text=canonical_slot_key(day, start))
            if block is not None and block["reason"] == "resource_in_maintenance":
                return {"available": False, "reason": "resource_in_maintenance",
                        "resource_id": resource_id, "class_id": cid,
                        "resource_status": block.get("resource_status", ""),
                        "slot_id": block.get("slot_id", "")}
            conflicts = self.conflicting_bookings(s, resource_id, start_min, end_min,
                                                 booking_date=day,
                                                 slot_text=canonical_slot_key(day, start))
            if conflicts:
                first = conflicts[0]
                return {"available": False, "reason": "resource_conflict",
                        "resource_id": resource_id, "class_id": cid,
                        "conflict_with": first.booking_id,
                        "conflict_resource": first.resource_id or first.equipment_id,
                        "conflict_interval": [first.start_min, first.end_min],
                        "interval": [start_min, end_min]}
            return {"available": True, "reason": "available", "resource_id": resource_id,
                    "class_id": cid, "interval": [start_min, end_min]}

    @staticmethod
    def _resolve_class(s, resource_id: str) -> str:
        """资源节点优先，其次既有设备；都不存在 -> FAIL_NOT_FOUND。"""
        node = s.execute(select(ResourceNodeRow).where(
            ResourceNodeRow.node_id == resource_id)).scalars().first()
        if node is not None:
            return canonical(node.class_id)
        eq = s.execute(select(EquipmentRow).where(
            EquipmentRow.equipment_id == resource_id)).scalars().first()
        if eq is not None:
            return canonical(eq.class_id)
        raise ContractError(FailCode.FAIL_NOT_FOUND, "resource not found: " + resource_id)

    @staticmethod
    def _resource_status(s, resource_id: str) -> str:
        """资源及其整条祖先链的状态；任一非 available 即不可用。"""
        index = ResourceTreeService._build_index(ResourceTreeService._rows(s))
        for node_id in ResourceTreeService.ancestors(resource_id, index):
            node = index.get(node_id)
            if node is not None and node.status != "available":
                return node.status
        eq = s.execute(select(EquipmentRow).where(
            EquipmentRow.equipment_id == resource_id)).scalars().first()
        if eq is not None and eq.status != "available":
            return eq.status
        return "available"

    # ----- 写路径 -----
    def create_resource_booking(self, ctx: TrustedContext, payload,
                                class_id: Optional[str] = None,
                                origin_hook=None, *, task_version_id="",
                                training_run_id="") -> WriteOutcome:
        """按资源节点 + 半开区间创建预约（status=pending）。

        冲突 -> FAIL_BUSINESS_VALIDATION（与既有 create_booking 的错误语义一致，
        调用方无需区分新旧两条路径）。operation_id 幂等：同键重放返回原记录。

        日期先规范化再用于冲突判定与 time_slot 写入，与 check_availability 同口径；
        否则「2026-1-9」写进去、查询时按另一天处理，同一自然日会出现两笔占用。
        """
        p = coerce(ResourceBookingInput, payload)
        day = normalize_date(p.date)
        start_min, end_min = hhmm_to_min(p.start), hhmm_to_min(p.end)
        validate_interval(start_min, end_min)
        bid = new_business_id("BK-")
        ts = now_iso()

        def work(s):
            cid = canonical(class_id) if class_id else self._resolve_class(s, p.resource_id)
            require_class(ctx, cid)
            # TA-20 互斥顺序（**不可调换**）：
            #   1) 先取「整条祖先链」的互斥权；
            #   2) 再读幂等键 / 冲突 / 资源状态；
            #   3) 最后 INSERT。
            # 反过来的话，两个事务会各自先读到「无冲突」，然后都插入成功——
            # 这就是真实 PostgreSQL 上复现的两笔占用并存。
            # 祖先链在这里读一次，锁与判定共用同一份拓扑，不重复解析。
            chain = self.ancestor_chain(s, p.resource_id)
            acquire_occupancy_locks(s, chain)
            existing = s.execute(select(BookingRow).where(
                BookingRow.operation_id == p.operation_id)).scalars().first()
            if existing is not None:
                # TA-22（P2）：幂等命中前先确认「这是同一个请求的重放」。
                # TA-21 只按键查旧行就直接返回回执：换了工位和时段仍回 200 +
                # 原工位，新安排没落库。WP03 若拿成功回执确认写入，就会把旧预约
                # 记到当前方案上——回执成了谎话。
                self._assert_replay_matches(ctx, existing, p, day, start_min, end_min)
                if task_version_id and (existing.task_version_id != task_version_id
                                        or existing.training_run_id != training_run_id):
                    raise ContractError(FailCode.FAIL_BUSINESS_VALIDATION, "booking replay changed task or run")
                return WriteOutcome(
                    record_id=existing.booking_id, operation_id=p.operation_id,
                    created=False, status=existing.status, trace_id=ctx.trace_id,
                    masked_trace=None,
                    extra={"idempotent": True, "resource_id": existing.resource_id})
            if self._resolve_class(s, p.resource_id) != cid:
                raise ContractError(FailCode.FAIL_AUTHZ, "resource belongs to another class")
            # TA-24：统一判定（维修 + 目录封锁 + 占用）。此前这里只查资源状态与
            # 占用，不读目录里的 blocked 行，于是"设备时段被封锁"仍能从本入口落库。
            block = self.block_reason(s, p.resource_id, start_min, end_min,
                                      booking_date=day,
                                      slot_text=canonical_slot_key(day, p.start))
            if block is not None and block["reason"] == "resource_conflict":
                raise ContractError(
                    FailCode.FAIL_BUSINESS_VALIDATION,
                    "resource conflict: " + block["conflict_with"],
                    detail={"reason_code": "resource_conflict",
                            "resource_id": p.resource_id,
                            "conflict_with": block["conflict_with"]})
            if block is not None:
                raise ContractError(
                    FailCode.FAIL_BUSINESS_VALIDATION,
                    "resource not available: " + block.get("resource_status", ""),
                    detail={"reason_code": "resource_in_maintenance",
                            "resource_id": p.resource_id,
                            "resource_status": block.get("resource_status", "")})
            equipment_id = p.equipment_id or (
                p.resource_id if self._is_equipment(s, p.resource_id) else "")
            row = BookingRow(
                booking_id=bid, class_id=cid, student_user_id=ctx.user_id,
                equipment_id=equipment_id,
                # TA-25：落库用规范键（07:00），不是原始输入（7:00）。
                time_slot=canonical_slot_key(day, p.start),
                purpose=p.purpose, status="pending", operation_id=p.operation_id,
                approver_user_id="", created_at=ts, task_version_id=task_version_id,
                training_run_id=training_run_id,
                start_min=start_min, end_min=end_min, resource_id=p.resource_id,
                booking_date=day)
            s.add(row)
            s.flush()
            # ---- TA-38：来源登记与预约**同一事务** ----
            # 验收意见指出：此前协调层在预约提交后另开会话登记归属，登记失败被
            # 吞掉，于是库里有一条"没有来源"的预约——它既不属于任何方案，也无法
            # 被补偿，成为永久占用。回调在这里同步执行，失败即整体回滚。
            if origin_hook is not None:
                origin_hook(s, bid)
            # TA-16：与既有 create_booking 同语义——首次成功在**同一事务**内写一条
            # 创建审计。审计缺失时，「谁在什么时候占了这间房」无从追溯；而重试命中
            # 幂等分支会提前 return，不会重复写。
            pass
            s.add(BookingAuditRow(
                record_id=bid, operation_id=p.operation_id, actor_hash=ctx.user_hash(),
                action="CREATE_BOOKING_PENDING", trace_id=ctx.trace_id, created_at=ts))
            s.flush()
            return WriteOutcome(
                record_id=bid, operation_id=p.operation_id, created=True,
                status="pending", trace_id=ctx.trace_id, masked_trace=None,
                extra={"resource_id": p.resource_id, "interval": [start_min, end_min],
                       "date": day})

        return run_transaction(self.Session, work)

    @staticmethod
    def _assert_replay_matches(ctx: TrustedContext, existing, p, day: str,
                               start_min: int, end_min: int) -> None:
        """校验「同键请求」确实是同一笔预约的重放；否则拒绝，绝不返回旧回执。

        两道检查，顺序不可颠倒：

          1. **归属**：同一个 operation_id 是**某个学生**的幂等键，不是全局票据。
             别人拿同一个键来约，不应拿到记录明细，也不应被判成"重放成功"。
             这里只比对 user_id 与班级，不泄漏原预约的存在细节。
          2. **内容**：资源、日期、区间三者按**规范化后**的值逐项比对。
             规范化很重要——"2026-1-9" 与 "2026-01-09" 是同一天，"9:00" 与
             "09:00" 是同一时刻；按原始字符串比会把合法重试误判成改约。

        不一致 -> FAIL_BUSINESS_VALIDATION，零新写入。用业务错误而不是新的失败码：
        FailCode 是 10 值冻结契约，不为这条规则新增取值。
        """
        owner = getattr(existing, "student_user_id", "")
        if owner and owner != ctx.user_id:
            raise ContractError(
                FailCode.FAIL_BUSINESS_VALIDATION,
                "operation_id already used by another user; refusing to replay",
                detail={"reason_code": "operation_id_owner_mismatch",
                        "operation_id": p.operation_id})

        # 旧口径写下的行可能没有区间（0/0）或没有 resource_id，用 effective_* 还原。
        existing_date = effective_booking_date(existing)
        existing_resource = existing.resource_id or existing.equipment_id
        mismatches = []
        if existing_resource != p.resource_id:
            mismatches.append("resource_id")
        if existing_date and day and existing_date != day:
            mismatches.append("date")
        if (existing.start_min, existing.end_min) != (start_min, end_min):
            mismatches.append("interval")
        if not mismatches:
            return
        raise ContractError(
            FailCode.FAIL_BUSINESS_VALIDATION,
            "operation_id already used for a different request: "
            + ", ".join(mismatches) + "; nothing was written",
            detail={"reason_code": "operation_id_content_mismatch",
                    "operation_id": p.operation_id, "mismatched_fields": mismatches,
                    "existing_resource_id": existing_resource,
                    "existing_interval": [existing.start_min, existing.end_min]})

    @staticmethod
    def recover_legacy_interval(s, row) -> Optional[Tuple[int, int]]:
        """从时段目录还原旧行的区间；无法唯一确定时返回 None（**保持旧行为**）。

        TA-22（P1）之后，两个入口都写真实区间。但历史上由旧入口写入的行只有
        `time_slot` 字符串（形如 `2026-11-09T08:00`），start_min/end_min 恒为 0/0，
        对区间判定完全不可见——这正是「旧行 08:00-09:00 与新行 08:30-09:30 并存」
        的数据来源。

        恢复必须**可判定**，不能猜：
          * 只有当该设备该日期下，`time_slots` 里**恰好一个**时段 START 与
            time_slot 的起始时刻相同，才能确定区间是 [start, end)；
          * 没有任何时段、或有多个候选（同一起点对应不同结束时刻）-> 返回 None。
            此时宁可保留「按 time_slot 精确相等」的旧口径，也不臆造一个区间：
            猜错的方向要么误拦合法预约，要么放过真实重叠，两者都比"不判"更糟。

        返回的是**当天分钟数**，调用方自行决定是否落库。
        """
        text = (row.time_slot or "").strip()
        head, _, tail = text.partition("T")
        day = date_from_time_slot(text)
        if not day or not tail:
            return None
        equipment_id = row.equipment_id
        if not equipment_id:
            # 只有资源节点、没有设备身份的旧行，时段目录无从比对。
            return None
        from sqlalchemy import select as _select

        from .models import TimeSlotRow
        # TA-27（P1）：与 resolve_interval 同口径——按分钟比较，不按字符串。
        # 历史行里存着 `2026-11-09T8:00` 这类等价写法时，字符串比较找不到
        # 目录中的 `08:00`，区间还原失败 -> 审批跳过基于区间的封锁检查。
        try:
            wanted = hhmm_to_min(tail)
        except ContractError:
            return None
        rows = s.execute(_select(TimeSlotRow).where(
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
        return next(iter(spans))

    @staticmethod
    def _is_equipment(s, resource_id: str) -> bool:
        return s.execute(select(EquipmentRow.id).where(
            EquipmentRow.equipment_id == resource_id)).first() is not None

    def set_resource_status(self, ctx: TrustedContext, resource_id: str,
                            status: str) -> Dict[str, Any]:
        """教师显式设置资源维护态（available | in_repair）。"""
        from .service import require_teacher
        if status not in ("available", "in_repair"):
            raise ContractError(FailCode.FAIL_BUSINESS_VALIDATION,
                                "status must be available|in_repair")
        with self.Session() as s:
            cid = self._resolve_class(s, resource_id)
            require_teacher(ctx, cid)
            # TA-20：把资源置为 in_repair 会改变「还能不能被批准」，因此与审批、
            # 报修共用同一把锁；否则审批可在状态变更与落库之间读到旧值。
            acquire_occupancy_locks(s, [resource_id])
            node = s.execute(select(ResourceNodeRow).where(
                ResourceNodeRow.node_id == resource_id)).scalars().first()
            if node is not None:
                node.status = status
            else:
                eq = s.execute(select(EquipmentRow).where(
                    EquipmentRow.equipment_id == resource_id)).scalars().first()
                eq.status = status
            s.commit()
            return {"resource_id": resource_id, "status": status, "class_id": cid}


__all__ = [
    "ResourceTreeService", "ResourceNodeInput", "ResourceBookingInput",
    "HOLDING_STATUSES", "RESOURCE_KINDS", "overlap", "hhmm_to_min",
    "validate_interval", "DAY_MINUTES",
]
