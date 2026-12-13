# -*- coding: utf-8 -*-
"""四个 MCP 工具的薄层实现（T1 / 子任务 A）。

红线：本文件**只有转调**，没有业务规则
--------------------------------------
每个函数做的事只有三件：参数存在性校验 -> `require_class` 硬作用域校验 ->
转调既有服务。SQL、状态机、权限推导全部留在 src.business / src.rag / src.agent，
这里连一条 select 都不写。理由很实际：一旦 MCP 侧复制一份「设备属于哪个班」的
查询，它就会和 booking_slots.list_slots 里的那份慢慢分叉，而分叉后
「查询说能约、提交却被拒」这类线上问题几乎无法用单测复现。

序号语义（不许混淆）
--------------------
`lesson_id` = 任务版本（task_version_id），授权白名单由 src.rag 由
ctx.class_scope_ids 推导；`class_id` / `student_scope` = 班级编号，用
`require_class` 校验。两者都**不能**用于构造 TrustedContext。
"""
from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Optional

from src.contracts.class_ids import canonical
from src.contracts.enums import FailCode
from src.contracts.errors import ContractError
from src.contracts.identity import TrustedContext
from src.shared.ids import new_business_id

#: 工具层愿意接受的「必填字符串」判定：非空、且是 str。
def _require_text(args: Dict[str, Any], field: str) -> str:
    """取必填字符串参数；缺失/空/非字符串一律 FAIL_SCHEMA。

    不在这里做 trim 之外的宽松转换：把 `123` 隐式转成 `"123"` 会让
    「客户端传错类型」在线上表现为「查不到」，掩盖真正的协议错误。
    """
    value = args.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ContractError(FailCode.FAIL_SCHEMA,
                            "missing or invalid required string param: " + field)
    return value.strip()


def _optional_text(args: Dict[str, Any], field: str) -> str:
    """取可选字符串参数；缺失 -> ""；类型不对仍报 FAIL_SCHEMA（不静默丢弃）。"""
    value = args.get(field, "")
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ContractError(FailCode.FAIL_SCHEMA,
                            "param must be a string when provided: " + field)
    return value.strip()


def _require_class(ctx: TrustedContext, class_id: str) -> str:
    """班级硬作用域校验（复用服务层同一入口，不自己写判定）。

    拒绝对**未知编号**放行：canonical() 对未知编号原样返回，因此
    `has_class` 必然为 False -> FAIL_AUTHZ。这里刻意不 try/except，
    就是要把 ContractError 原样抛到协议层，让 fail_code 一路透传。
    """
    from src.business.service import require_class
    cid = canonical(class_id)
    require_class(ctx, cid)
    return cid


def _citation_view(c: Any) -> Dict[str, Any]:
    """把两种 RAG 实现（pydantic Citation / plain dict）投影成统一的引用视图。

    为什么需要这一层：CourseRAGService 返回 Citation 模型，RealLibraryRAGService
    返回 dict（为了塞溯源字段）。MCP 对外只需要「标题 + 页码/位置 + chunk_id」，
    投影一次即可，调用方无需知道用的是哪条 RAG 路径。
    """
    def pick(key: str, default: Any = None) -> Any:
        if isinstance(c, dict):
            return c.get(key, default)
        return getattr(c, key, default)

    return {
        "chunk_id": pick("chunk_id"),
        "doc_title": pick("title") or pick("rel_path") or "",
        "locator": pick("locator") or "",
        # 合成语料没有真实页码（page_index=None），这里如实返回 None，
        # 不用 unit_index 冒充页码 —— 编造定位信息等于编造来源。
        "page_index": pick("page_index"),
        "score": pick("score"),
        "reason": pick("reason") or "",
    }


def _citation_text(c: Any) -> str:
    """取引用片段的**正文**用于抽取编号步骤。

    两种 RAG 实现的可用字段不同：真实库 dict 带 context_text/snippet，
    合成语料 Citation 是 extra=forbid 模型、不含正文。取不到就返回空串，
    绝不用 locator 之类的元数据冒充手册正文。
    """
    if isinstance(c, dict):
        return str(c.get("context_text") or c.get("snippet") or "")
    return ""


def _citation_texts(citations: List[Any]) -> List[str]:
    return [_citation_text(c) for c in citations]


class TrainingOpsBundle:
    """服务端装配：会话工厂 + RAG 工厂 + 服务端配置的课次版本。

    为什么要 bundle 而不是让工具自己 new 服务
    ----------------------------------------
    1. 工具函数保持纯转调，便于单测替换成内存实现；
    2. `task_version_id` 属于**服务端配置**，绝不能让 MCP 客户端传入
       （lookup_manual_troubleshoot 的签名里没有 lesson_id，这是有意的）。
    """

    def __init__(self, session_factory: Any = None,
                 rag_factory: Optional[Callable[[TrustedContext], Any]] = None,
                 task_version_id: str = "") -> None:
        self.session_factory = session_factory
        self.rag_factory = rag_factory
        self.task_version_id = task_version_id

    def rag(self, ctx: TrustedContext) -> Any:
        """按 ctx 构造 RAG 服务；未装配时 fail closed（不伪造一个空检索器）。"""
        if self.rag_factory is None:
            raise ContractError(FailCode.FAIL_DB,
                                "no RAG service configured on this MCP server")
        return self.rag_factory(ctx)

    def slots(self) -> Any:
        if self.session_factory is None:
            raise ContractError(FailCode.FAIL_DB,
                                "no session factory configured on this MCP server")
        from src.business.booking_slots import TimeSlotService
        return TimeSlotService(self.session_factory)

    def resolve_task_version(self, ctx: TrustedContext) -> str:
        """课次版本：显式配置优先；否则由 ctx 白名单确定性推导。

        推导规则取「白名单内排序后的第一个」，是确定性的，且**只可能**落在
        ctx 已授权的集合内 —— 所以它不是放宽授权，只是为一个没有课次参数的工具
        补一个可解释的默认值。若白名单为空，直接 FAIL_AUTHZ，绝不猜一个版本。
        """
        if self.task_version_id:
            return self.task_version_id
        derived = getattr(self.rag(ctx), "derive_allowed_task_versions", None)
        if derived is None:
            raise ContractError(FailCode.FAIL_AUTHZ,
                                "cannot derive an authorized task version for this context")
        allowed = sorted(derived())
        if not allowed:
            raise ContractError(FailCode.FAIL_AUTHZ,
                                "no authorized task version for this context")
        return allowed[0]


# ---------------------------------------------------------------- #
# 工具 1：search_courseware（只读）
# ---------------------------------------------------------------- #

def search_courseware(ctx: TrustedContext, args: Dict[str, Any],
                      bundle: TrainingOpsBundle) -> Dict[str, Any]:
    """只读检索已授权课件片段，返回带文档与页码/位置定位的引用。

    授权链：先 require_class(参数 class_id) 卡住「声明了别班」，
    再由 RAG 内部 _authorize(lesson_id) 卡住「版本不在白名单」。
    两道闸门都在服务层，任一不通过都抛 FAIL_AUTHZ（不静默过滤成空结果）。
    """
    query = _require_text(args, "query")
    class_id = _require_text(args, "class_id")
    lesson_id = _require_text(args, "lesson_id")
    _require_class(ctx, class_id)

    result = bundle.rag(ctx).search(query, lesson_id, 3)
    citations = [_citation_view(c) for c in getattr(result, "citations", []) or []]
    return {
        "tool": "search_courseware",
        "query": query,
        "class_id": canonical(class_id),
        "lesson_id": lesson_id,
        "resolved": bool(getattr(result, "resolved", bool(citations))),
        "reason": getattr(result, "reason", ""),
        "citations": citations,
        # 附带一条明确口径：无依据时不虚构来源，避免模型把空结果编成答案。
        "note": "" if citations else "无已授权依据，不虚构来源",
    }


# ---------------------------------------------------------------- #
# 工具 2：lookup_manual_troubleshoot（只读）
# ---------------------------------------------------------------- #

_STEP_PATTERN = re.compile(r"(?:^|[\s；。;])((?:[1-9][.、)]|[①-⑨])\s*[^\s].{0,200})")


def _split_steps(texts: List[str], limit: int = 6) -> List[str]:
    """从手册片段里抽编号步骤；抽不到就返回空列表（不编造步骤）。

    之所以用正则「编号 + 短句」而不是让模型总结：本工具是只读查询，
    输出必须能逐条回查到出处；凭空生成的步骤无法回查，等于伪造依据。
    """
    steps: List[str] = []
    for text in texts:
        for m in _STEP_PATTERN.finditer(text or ""):
            item = m.group(1).strip()
            if item and item not in steps:
                steps.append(item)
            if len(steps) >= limit:
                return steps
    return steps


def lookup_manual_troubleshoot(ctx: TrustedContext, args: Dict[str, Any],
                               bundle: TrainingOpsBundle) -> Dict[str, Any]:
    """只读查询分步排查 + 安全提示 + 出处页码。

    安全提示复用 `src.agent.safety_screen.screen()`（服务端确定性规则），
    不在这里另写一份关键词表：那份词表就是策略本体，出现第二份就等于两套策略。
    注意提示只是**文字**，绝不声明「已停机/已断电」——本工具不驱动任何硬件。
    """
    symptom = _require_text(args, "symptom")
    device_model = _optional_text(args, "device_model")
    alarm_code = _optional_text(args, "alarm_code")

    # 机型/报警码拼进检索式是「薄层」的正确做法：只做一次既有检索，
    # 不新造一套过滤索引（那会变成第二个检索实现）。
    query = " ".join(p for p in (symptom, device_model, alarm_code) if p)
    task_version = bundle.resolve_task_version(ctx)
    result = bundle.rag(ctx).search(query, task_version, 3)
    raw_citations = list(getattr(result, "citations", []) or [])
    citations = [_citation_view(c) for c in raw_citations]

    from src.agent.safety_screen import screen
    notice = screen(symptom)

    steps = _split_steps(_citation_texts(raw_citations))
    return {
        "tool": "lookup_manual_troubleshoot",
        "symptom": symptom,
        "applied_filters": {"device_model": device_model, "alarm_code": alarm_code},
        "task_version_id": task_version,
        "resolved": bool(getattr(result, "resolved", bool(citations))),
        "steps": steps,
        "steps_note": ("" if steps else
                       "手册片段未包含编号步骤，请按 citations 的出处人工阅读"),
        "safety": {
            "level": notice.get("level", "NONE"),
            "advisory": notice.get("advisory", ""),
            "matched": list(notice.get("matched", [])),
            "not_a_machine_interlock": True,
        },
        "citations": citations,
        "note": "" if citations else "无已授权手册依据，不虚构排查步骤或页码",
    }


# ---------------------------------------------------------------- #
# 工具 3：query_workstation_slots（只读）
# ---------------------------------------------------------------- #

def query_workstation_slots(ctx: TrustedContext, args: Dict[str, Any],
                            bundle: TrainingOpsBundle) -> Dict[str, Any]:
    """只读查询可用时段。

    `TimeSlotService.list_slots` 内部已 require_class(设备所属班)，因此
    「参数写 C2、设备属于 C2、但 ctx 只有 C1」和「设备属于别班」两种情况
    都由服务层抛 FAIL_AUTHZ。这里额外做一次参数级 require_class 是为了
    把「声明了不属于自己的班」尽早挡住，不依赖设备表的数据形状。
    """
    class_id = _require_text(args, "class_id")
    device_id = _require_text(args, "device_id")
    date = _optional_text(args, "date")
    cid = _require_class(ctx, class_id)

    rows = bundle.slots().list_slots(ctx, device_id, date)
    return {
        "tool": "query_workstation_slots",
        "class_id": cid,
        "device_id": device_id,
        "date": date,
        "slots": rows,
        "available_count": sum(1 for r in rows if r.get("available")),
    }


# ---------------------------------------------------------------- #
# 工具 4：propose_equipment_booking（提案，零写入）
# ---------------------------------------------------------------- #

def propose_equipment_booking(ctx: TrustedContext, args: Dict[str, Any],
                              bundle: TrainingOpsBundle) -> Dict[str, Any]:
    """生成预约提案；**不写任何业务表**。

    为什么只调 list_slots 而绝不调 BookingService.create_booking
    ---------------------------------------------------------
    创建预约是「先提案 -> 教师显式确认 -> 写审计」链条上的**第二步**。
    提案层一旦直接写 BookingRow，教师确认就变成走过场，
    同时 BookingAuditRow 会缺失（审计与业务必须同事务），
    这正好踩中「student_reported ≠ teacher_verified」那条红线。

    因此这里只用只读的 list_slots 校验「设备属于本班 + 时段存在 + 当前可用」，
    然后返回一个内存里的提案描述。零写入通过测试的行数断言来证明。
    """
    student_scope = _require_text(args, "student_scope")
    device_id = _require_text(args, "device_id")
    slot_id = _require_text(args, "slot_id")
    reason = _optional_text(args, "reason")
    cid = _require_class(ctx, student_scope)

    rows = bundle.slots().list_slots(ctx, device_id)
    target = next((r for r in rows if r.get("slot_id") == slot_id), None)
    if target is None:
        raise ContractError(FailCode.FAIL_NOT_FOUND,
                            "slot_id not found for this equipment: " + slot_id)
    if not target.get("available"):
        raise ContractError(FailCode.FAIL_BUSINESS_VALIDATION,
                            "slot is not available: " + str(target.get("reason")),
                            detail={"slot_id": slot_id, "reason": target.get("reason")})

    proposal_id = new_business_id("PR-MCP-")
    started = target.get("date", "") + "T" + target.get("start", "")
    summary_lines = [
        "待确认的设备预约（确认前不会写入任何业务记录）：",
        "- 班级：" + cid,
        "- 设备：" + device_id,
        "- 时段：" + str(target.get("date", "")) + " " +
        str(target.get("start", "")) + "-" + str(target.get("end", "")),
        "- 理由：" + (reason or "（未填写）"),
        "- 提案编号：" + proposal_id,
        "确认 / 取消？确认后由教师侧写入预约与审计记录。",
    ]
    return {
        "tool": "propose_equipment_booking",
        "proposal_id": proposal_id,
        "status": "pending_teacher_confirmation",
        "student_scope": cid,
        "device_id": device_id,
        "slot_id": slot_id,
        "time_slot": started,
        "reason": reason,
        "requires_explicit_confirmation": True,
        "writes_performed": 0,
        "summary": "\n".join(summary_lines),
        # 显式声明本提案的等级：学生自报，未核验，绝不能当成已审批。
        "verification_state": "student_reported",
    }


#: 工具名 -> 实现。server 装配时按此表批量注册。
TOOL_IMPLS: Dict[str, Callable[..., Dict[str, Any]]] = {
    "search_courseware": search_courseware,
    "lookup_manual_troubleshoot": lookup_manual_troubleshoot,
    "query_workstation_slots": query_workstation_slots,
    "propose_equipment_booking": propose_equipment_booking,
}
