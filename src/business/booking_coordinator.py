# -*- coding: utf-8 -*-
"""V2-CORE-BUSINESS-RELEASE-02 / P1: 预约业务流程协调层（独立于 Agent 冻结契约）。

为什么单独一层，而不是给 Agent 加工具
----------------------------------
冻结契约（`tests/unit/test_contracts.py` 计数断言）规定：
    FailCode 10 个 / ToolName 5 个 / READ_ONLY_TOOLS 3 个 / AgentState 7 个字段
本轮**不新增任何 ToolName / AgentState / FailCode**。因此自然语言预约入口
不走「给模型加一个 booking_write 工具」这条路（那会破坏冻结枚举与
"模型只能选只读工具" 的 S1 安全不变量），而是：

    模型/规则 只负责「意图识别 + 生成结构化提案」
    本协调层负责「权限校验 + 冲突判定 + 事务写入 + 审计」
    真正的写操作全部下沉到 BookingService（确定性服务，见 src/business/booking.py）

也就是说：模型永远拿不到写预约的能力，它只能产生一个 pending 提案；
提案必须由**服务端**重新解析、重新校验、并由人工显式 confirm 之后，
才调用确定性服务落库。这与既有 difficulty 写路径
（propose -> human_confirm -> validate_and_commit）是同构的。

三段式流程
----------
1. `interpret_and_query(ctx, utterance)`
   识别「查可用时段」意图，返回真实设备 + 真实可用时段选项（只读）。
2. `build_booking_proposal(ctx, selection)`
   把"第二个时段"这类相对选择解析成**结构化预约提案**（不写库）。
   提案里显式列出：设备、工位/父子资源、日期、时间段，以及**生效规则**。
3. `confirm_booking(ctx, proposal, decision)`
   confirm -> 调用 BookingService.create_booking 真正落库（服务端重新校验冲突
   与权限，不信任提案里的任何字段）；cancel -> 不写库。

合成规则 vs 真实校规
-------------------
本层返回的规则文本一律带 `rule_source` 字段：
    "synthetic"  -> 本轮合成规则（R1~R5），仅供业务链验证
    "school"     -> 真实学校规则（**当前未取得，永不返回**）
教学方书面确认后，通过 `SchoolRulePolicy` 注入真实规则即可，无需改本层代码。
"""
from __future__ import annotations
from src.shared.ids import new_business_id
import re
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from src.contracts import ContractError, FailCode, TrustedContext

#: 预约相关意图。刻意**不是** ToolName / Intent 枚举的一部分：
#: 这是协调层内部词表，不进入冻结契约。
INTENT_QUERY_AVAILABILITY = "query_booking_availability"
INTENT_SELECT_OPTION = "select_booking_option"
INTENT_CONFIRM = "confirm_booking"
INTENT_CANCEL = "cancel_booking"
INTENT_UNKNOWN = "unknown"

#: 中文序号 -> 0 基下标（"第二个时段" / "第2个"）。
#: 中文数字 -> **1 基**序号（"第二个" == 2，不是 1）。
#: 真实踩坑：这里曾写成 0 基（"二" -> 1），导致"预约第二个时段"被解析成第 1 个；
#: 序号在 build_proposal 里才做 -1 转下标，两处重复转换会让用户选错时段。
_ORDINALS = {
    "一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}
_ORD_RE = re.compile(r"第\s*([一二三四五六七八九十]|\d{1,2})\s*(?:个|条|项)?")
_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")
_PERIOD_WORDS = (("上午", "08:00"), ("早上", "08:00"), ("下午", "13:00"), ("晚上", "18:00"))


# ---------------------------------------------------------------------------
# 规则策略：合成规则与真实校规的唯一切换点
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class BookingRule:
    """一条审批/占用规则的可审查描述。"""
    rule_id: str
    text: str
    source: str          # "synthetic" | "school"
    enabled: bool = True

    def as_dict(self) -> Dict[str, Any]:
        return {"rule_id": self.rule_id, "text": self.text,
                "rule_source": self.source, "enabled": self.enabled}


#: 合成规则（100% 合成，非真实校规；仅用于可复现业务链验证）。
SYNTHETIC_RULES: List[BookingRule] = [
    BookingRule("R1", "学生预约需本班教师审批（pending -> approved/rejected）", "synthetic"),
    BookingRule("R2", "同一设备同一时段排他占用", "synthetic"),
    BookingRule("R3", "检修设备 / 被阻断时段不可预约", "synthetic"),
    BookingRule("R4", "训练结束须显式释放设备后时段才重新可用", "synthetic"),
    BookingRule("R5", "取消仅允许 pending/approved，取消后立即释放占用", "synthetic"),
]


@dataclass
class SchoolRulePolicy:
    """学校真实规则容器。

    **本轮为空**：真实校规/审批链/角色规则仍待教学方书面确认
    （docs/01-business-requirements.md）。在拿到书面规则之前，
    这里保持空列表，协调层只返回合成规则并明确标注 rule_source="synthetic"。
    教学方确认后：`policy.load([...])` 即可启用，无需改本层代码。
    """
    school_rules: List[BookingRule] = field(default_factory=list)

    def load(self, rules: List[BookingRule]) -> None:
        self.school_rules = list(rules)

    def active_rules(self) -> List[Dict[str, Any]]:
        """当前生效规则：优先真实校规；没有则回落到合成规则（带来源标记）。"""
        rules = self.school_rules or SYNTHETIC_RULES
        return [r.as_dict() for r in rules if r.enabled]

    def source(self) -> str:
        return "school" if self.school_rules else "synthetic"


# ---------------------------------------------------------------------------
# 提案对象
# ---------------------------------------------------------------------------
@dataclass
class BookingProposal:
    """服务端持有的预约提案；确认前**不写任何业务行**。

    operation_id 由服务端在此生成并 1:1 绑定提案（与 difficulty 提案同理），
    绝不接受调用方传入，避免幂等键被伪造。
    """
    proposal_id: str
    operation_id: str
    class_id: str
    equipment_id: str
    equipment_name: str
    date: str
    start: str
    end: str
    period_label: str
    time_slot: str
    purpose: str
    task_version_id: str
    rules: List[Dict[str, Any]]
    rule_source: str
    confirm_required: bool = True
    note: str = "确认前不会写入任何业务记录。"

    def as_dict(self) -> Dict[str, Any]:
        return {
            "proposal_id": self.proposal_id,
            "operation_id": self.operation_id,
            "class_id": self.class_id,
            "equipment_id": self.equipment_id,
            "equipment_name": self.equipment_name,
            "date": self.date,
            "start": self.start,
            "end": self.end,
            "period_label": self.period_label,
            "time_slot": self.time_slot,
            "purpose": self.purpose,
            "task_version_id": self.task_version_id,
            "rules": self.rules,
            "rule_source": self.rule_source,
            "confirm_required": self.confirm_required,
            "note": self.note,
        }

    def preview_text(self) -> str:
        nl = chr(10)
        lines = [
            "待确认的预约（确认前不写库）：",
            "- 设备：" + self.equipment_name + "（" + self.equipment_id + "）",
            "- 日期：" + self.date,
            "- 时间：" + self.start + "-" + self.end + "（" + self.period_label + "）",
            "- 班级：" + self.class_id,
            "- 用途：" + (self.purpose or "（未填写）"),
            "- 生效规则（来源：" + self.rule_source + "）：",
        ]
        for r in self.rules:
            lines.append("  * " + r["rule_id"] + " " + r["text"])
        lines.append("确认 / 取消？确认后将调用服务端确定性预约流程。")
        return nl.join(lines)


# ---------------------------------------------------------------------------
# 协调层
# ---------------------------------------------------------------------------
class BookingCoordinator:
    """自然语言预约的三段式协调层（只读查询 + 提案 + 确认后落库）。"""

    def __init__(self, booking_service, policy: Optional[SchoolRulePolicy] = None):
        self.svc = booking_service
        self.policy = policy or SchoolRulePolicy()

    # ---- 1) 意图识别 + 只读查询 ----
    @staticmethod
    def detect_intent(utterance: str) -> str:
        """确定性意图识别（可被真实模型替换，但契约不变）。

        刻意用规则而非模型：意图误判的代价是"多问一句"，
        而写库权限**不在**这一层，所以规则识别不会造成越权写入。
        """
        t = str(utterance or "")
        if not t.strip():
            return INTENT_UNKNOWN
        if any(k in t for k in ("取消", "算了", "不约了")):
            return INTENT_CANCEL
        if any(k in t for k in ("确认", "确定", "就这个", "是的")):
            return INTENT_CONFIRM
        if any(k in t for k in ("预约", "订", "book")):
            if _ORD_RE.search(t) and "时段" in t:
                return INTENT_SELECT_OPTION
            if any(k in t for k in ("第二个", "第2个", "这个时段", "就选")):
                return INTENT_SELECT_OPTION
        if any(k in t for k in ("查", "有没有", "可预约", "可用", "空", "时段")):
            return INTENT_QUERY_AVAILABILITY
        if any(k in t for k in ("预约", "订")):
            return INTENT_QUERY_AVAILABILITY
        return INTENT_UNKNOWN

    def query_availability(self, ctx: TrustedContext, equipment_id: str,
                           date: str = "") -> Dict[str, Any]:
        """真实查询（只读）：走 BookingService.slots，带硬班级作用域。"""
        slots = self.svc.slots.list_slots(ctx, equipment_id, date)
        available = [s for s in slots if s["available"]]
        options = []
        for i, s in enumerate(available, start=1):
            options.append({
                "index": i,
                "label": "第" + str(i) + "个时段",
                "slot_id": s["slot_id"],
                "date": s["date"],
                "start": s["start"],
                "end": s["end"],
                "time_slot": s["time_slot"],
                "reason": s["reason"],
            })
        return {
            "equipment_id": equipment_id,
            "date_filter": date,
            "total_slots": len(slots),
            "available_count": len(available),
            "unavailable": [{"slot_id": s["slot_id"], "date": s["date"],
                             "start": s["start"], "reason": s["reason"]}
                            for s in slots if not s["available"]],
            "options": options,
            "rules": self.policy.active_rules(),
            "rule_source": self.policy.source(),
        }

    def _equipment_meta(self, ctx: TrustedContext, equipment_id: str) -> Dict[str, Any]:
        """只读取设备名/班级（展示用），不改业务服务既有语义。

        设备不存在 -> FAIL_NOT_FOUND；跨班 -> FAIL_AUTHZ（与查询路径同口径）。
        """
        from sqlalchemy import select
        from .models import EquipmentRow
        from .service import require_class
        from src.contracts.class_ids import canonical
        with self.svc.Session() as s:
            row = s.execute(select(EquipmentRow).where(
                EquipmentRow.equipment_id == equipment_id)).scalars().first()
            if row is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND, "equipment_id not found")
            require_class(ctx, canonical(row.class_id))
            return {"name": row.name, "class_id": canonical(row.class_id),
                    "status": row.status}

    # ---- 2) 生成结构化提案 ----
    def build_proposal(self, ctx: TrustedContext, *, equipment_id: str,
                       date: str, options: List[Dict[str, Any]],
                       ordinal: int = 1, purpose: str = "",
                       task_version_id: str = "") -> BookingProposal:
        """把「第二个时段」解析成结构化提案。越界序号 -> FAIL_SCHEMA（不猜）。"""
        if not options:
            raise ContractError(FailCode.FAIL_NOT_FOUND,
                                "no available slot to propose; query first")
        idx = int(ordinal) - 1
        if idx < 0 or idx >= len(options):
            raise ContractError(FailCode.FAIL_SCHEMA,
                                "option index out of range: 1..%d" % len(options))
        opt = options[idx]
        eq = self._equipment_meta(ctx, equipment_id)
        name = eq["name"] or equipment_id
        cid = eq["class_id"] or (ctx.class_scope_ids[0] if ctx.class_scope_ids else "")
        return BookingProposal(
            proposal_id=new_business_id("BP-"),
            operation_id=new_business_id("OP-BK-"),
            class_id=cid,
            equipment_id=equipment_id,
            equipment_name=name,
            date=opt["date"], start=opt["start"], end=opt["end"],
            period_label=opt["label"],
            time_slot=opt["time_slot"],
            purpose=purpose,
            task_version_id=task_version_id,
            rules=self.policy.active_rules(),
            rule_source=self.policy.source(),
        )

    # ---- 3) 确认后落库 ----
    def confirm(self, ctx: TrustedContext, proposal: BookingProposal,
                decision: str = "confirm") -> Dict[str, Any]:
        """确认 -> 调用确定性 BookingService；服务端重新校验，不信任提案字段。

        decision != "confirm" 时不写库，只返回取消结果。
        """
        if str(decision) != "confirm":
            return {"committed": False, "reason": "user_cancelled",
                    "proposal_id": proposal.proposal_id}
        # 关键：调用真正的业务服务。冲突/权限/设备状态全部在这里被服务端重新判定。
        out = self.svc.create_booking(
            ctx,
            {"operation_id": proposal.operation_id,
             "equipment_id": proposal.equipment_id,
             "time_slot": proposal.time_slot,
             "purpose": proposal.purpose or "自然语言预约",
             "task_version_id": proposal.task_version_id,
             "slot_date": proposal.date,
             "slot_start": proposal.start,
             "slot_end": proposal.end},
            class_id=proposal.class_id,
        )
        return {
            "committed": bool(out.created or out.extra.get("idempotent")),
            "booking_id": out.record_id,
            "status": out.status,
            "operation_id": out.operation_id,
            "trace_id": out.trace_id,
            "idempotent": bool(out.extra.get("idempotent")),
            "equipment_id": proposal.equipment_id,
            "time_slot": proposal.time_slot,
            "rule_source": proposal.rule_source,
            "proposal_id": proposal.proposal_id,
        }

    # ---- 便捷组合：一句话解析序号 ----
    @staticmethod
    def parse_ordinal(utterance: str) -> Optional[int]:
        """解析"第二个时段"/"第2个"里的序号；解析不到返回 None。"""
        m = _ORD_RE.search(str(utterance or ""))
        if not m:
            return None
        tok = m.group(1)
        if tok.isdigit():
            return int(tok)
        return _ORDINALS.get(tok)

    @staticmethod
    def parse_date(utterance: str) -> str:
        m = _DATE_RE.search(str(utterance or ""))
        return m.group(1) if m else ""
