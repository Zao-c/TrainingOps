# -*- coding: utf-8 -*-
"""T1 子任务 B：手册排障闭环的**确定性状态机**。

为什么要一个「状态机」而不是让 LLM 自由发挥
-------------------------------------------
排障闭环里有两件事绝对不能交给模型判断：
  1) 什么时候算「升级到教师」——阈值必须是可数、可复现、可审计的；
  2) safety_hazard 出现时多快阻断——这是安全红线，不能等模型「觉得」。
所以本模块把状态迁移写成纯规则：输入 (当前状态, 学生反馈) -> 下一个状态，
没有随机性、没有模型调用。LLM 只负责「检索手册并组织话术」，不参与状态判定。

薄层封装纪律
------------
本模块**不复制任何 SQL**：状态持久化只操作自己的 ORM 行，业务判定不碰
teaching/business/rag 内部表。手册检索走注入的检索器（与
`src.rag.service.CourseRAGService.search(query, task_version_id, top_k)` 鸭子类型同签名），
因此换成真实库 `LibraryRAGService` 时本模块零改动。

student_reported != teacher_verified
------------------------------------
升级只在**提案层**产生 `pending_teacher_confirmation`，绝不写 teacher_verified。
教师核验的唯一来源仍是 src.business.service 的 verify_difficulty 路径；
本模块只负责「把完整排障轨迹整理成一张待教师确认的工单」。

合成手册（重要免责）
--------------------
本机断网，真实厂商手册语料不可得。`SyntheticManualIndex` 里的条目是
**合成手册**：条目内容与页码都是为演示闭环而编造的示例，**不是任何真实厂商
手册的摘录**。任何对外展示都必须标明「合成数据」。找不到条目时明确返回
found=False，绝不为凑答案编造页码。
"""
from __future__ import annotations

import json
import re
from hashlib import sha256
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import Column, Integer, String, Text, UniqueConstraint, select

from src.contracts import ContractError, FailCode, TrustedContext
from src.persistence.db import Base

# ---------------------------------------------------------------------------
# 状态枚举（纯字符串常量：Python 3.9 无 StrEnum，且要能直接落库/出 JSON）
# ---------------------------------------------------------------------------
STATE_INTAKE = "INTAKE"
STATE_VERIFY_STEP = "VERIFY_STEP"
STATE_RESOLVED = "RESOLVED"
STATE_ESCALATED = "ESCALATE_TO_TEACHER"

# 普通反馈不得改变终态，新增危险信号可提高提案优先级。
TERMINAL_STATES = frozenset({STATE_RESOLVED, STATE_ESCALATED})

#: 每步反馈的三种取值。刻意做成枚举而不是自由文本，状态机才能确定性迁移。
OUTCOME_RESOLVED = "resolved"
OUTCOME_STILL_FAILING = "still_failing"
OUTCOME_SAFETY_HAZARD = "safety_hazard"
STEP_OUTCOMES = frozenset({OUTCOME_RESOLVED, OUTCOME_STILL_FAILING, OUTCOME_SAFETY_HAZARD})

#: 提案状态。**只有** pending_teacher_confirmation 一种产出；
#: teacher_verified 不在本模块可写集合里（那是教师核验路径的事）。
PROPOSAL_PENDING_TEACHER_CONFIRMATION = "pending_teacher_confirmation"

#: 默认升级阈值：连续失败 2 次即升级。可被构造参数覆盖，不硬编码在判定逻辑里。
DEFAULT_MAX_ATTEMPTS = 2


# ---------------------------------------------------------------------------
# 持久化表（挂核心域 Base：app.py 的 _try_build_handler 只注入一个会话工厂）
# ---------------------------------------------------------------------------
class TroubleshootSessionRow(Base):
    """一条排障会话。一个 (tenant, user, session_id) 唯一。"""
    __tablename__ = "troubleshoot_session"

    id = Column(Integer, primary_key=True, autoincrement=True)
    tenant_id = Column(String(64), nullable=False, index=True)
    user_id = Column(String(64), nullable=False, index=True)
    class_id = Column(String(64), nullable=False, index=True)
    session_id = Column(String(64), nullable=False)
    state = Column(String(32), nullable=False)
    # 学生输入的原始症状/报警码，原样保留：教师核验工单要能复现现场。
    symptom = Column(Text, nullable=False, default="")
    alarm_code = Column(String(64), nullable=False, default="")
    task_version_id = Column(String(64), nullable=False, default="")
    # 连续失败计数（resolved / safety_hazard 不增加它）。
    consecutive_failures = Column(Integer, nullable=False, default=0)
    proposal_id = Column(String(64), nullable=False, default="")
    created_at = Column(String(32), nullable=False)
    updated_at = Column(String(32), nullable=False)

    __table_args__ = (
        UniqueConstraint("tenant_id", "user_id", "session_id",
                         name="uq_troubleshoot_session_owner"),
    )


class TroubleshootStepRow(Base):
    """一个会话内的一步执行记录。

    operation_id 唯一：同一 operation_id 重复提交**不新增行**，这是幂等的落点。
    step_index 唯一：同一步重复提交也不新增行（双保险，防止客户端换 op 重放）。
    """
    __tablename__ = "troubleshoot_step"

    id = Column(Integer, primary_key=True, autoincrement=True)
    tenant_id = Column(String(64), nullable=False, index=True)
    session_id = Column(String(64), nullable=False, index=True)
    operation_id = Column(String(128), nullable=False)
    step_index = Column(Integer, nullable=False)
    outcome = Column(String(32), nullable=False)
    note = Column(Text, nullable=False, default="")
    manual_refs = Column(Text, nullable=False, default="[]")
    created_at = Column(String(32), nullable=False)

    __table_args__ = (
        UniqueConstraint("tenant_id", "session_id", "operation_id",
                         name="uq_troubleshoot_step_operation"),
        UniqueConstraint("tenant_id", "session_id", "step_index",
                         name="uq_troubleshoot_step_index"),
    )


class TroubleshootProposalRow(Base):
    """转教师核验提案（工单）。**只**产生 pending 状态，绝不写 teacher_verified。"""
    __tablename__ = "troubleshoot_proposal"

    id = Column(Integer, primary_key=True, autoincrement=True)
    tenant_id = Column(String(64), nullable=False, index=True)
    session_id = Column(String(64), nullable=False, index=True)
    proposal_id = Column(String(64), nullable=False)
    class_id = Column(String(64), nullable=False)
    status = Column(String(48), nullable=False)
    reason = Column(String(64), nullable=False)
    # 完整排障轨迹快照（症状 + 已执行步骤 + 手册引用页码 + 每步日志）。
    # 刻意存快照而不是靠 join 现算：教师看到的是「升级那一刻」的现场。
    payload = Column(Text, nullable=False, default="{}")
    created_at = Column(String(32), nullable=False)

    __table_args__ = (
        UniqueConstraint("tenant_id", "session_id", "proposal_id",
                         name="uq_troubleshoot_proposal_id"),
    )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# 合成手册检索
# ---------------------------------------------------------------------------
#: 合成手册条目：(报警码, 手册标题, 页码, 排查步骤文本)
#: 再次强调：这是**合成手册**，不是真实厂商手册。
SYNTHETIC_MANUAL_ENTRIES = (
    {
        "alarm_code": "E-1201",
        "title": "合成手册·电源与主控篇（合成数据）",
        "page": 42,
        "steps": (
            "确认设备总电源指示为绿色常亮；若为红色或无光，先断电等待 30 秒再上电。",
            "检查急停按钮是否被按下；被按下时主控不会自检通过。",
            "观察主控面板自检码，记录是否仍为 E-1201。",
        ),
    },
    {
        "alarm_code": "E-1201-SAFE",
        "title": "合成手册·安全联锁篇（合成数据）",
        "page": 58,
        "steps": (
            "安全联锁报警一律先停机并确认区域内无人。",
            "不得为消除报警而短接联锁回路——这是明确禁止的操作。",
            "保留现场并在工单中记录安全事件时间点，交由教师核验。",
        ),
    },
    {
        "alarm_code": "E-3305",
        "title": "合成手册·进料与传感器篇（合成数据）",
        "page": 77,
        "steps": (
            "检查进料工位有无卡料，取出卡料前必须先停机。",
            "清洁到位传感器工作面，避免粉尘遮挡导致的误报警。",
            "复位后空跑一个循环，确认报警不再复现。",
        ),
    },
)


_CODE_TOKEN = re.compile(r"[A-Z0-9]+(?:[-_./][A-Z0-9]+)+")
_PAST = re.compile(r"历史|上次|之前|过往|昨天|曾经|先前|已消除|已清除|已恢复|"
                   r"\b(?:HISTORY|HISTORICAL|PREVIOUS|CLEARED|ACKNOWLEDGED|ARCHIVE|LOG)\b")
_CURRENT = re.compile(r"当前|现在|正在|目前|实时|\b(?:ACTIVE|CURRENT|NOW)\b")
_UNCERTAIN = re.compile(r"没有报警|不是|并非|可能|疑似|不确定|无法确认|看不清|"
                       r"\b(?:NO|NOT|MAYBE|UNSURE|POSSIBLY)\b")


def _current_codes(text: str) -> set[str]:
    """A past-only report cannot identify an active alarm. Fail closed on ambiguity."""
    if _UNCERTAIN.search(text):
        return set()
    clauses = re.split(r"[,，;；。\n]+", text)
    if _PAST.search(text):
        clauses = [s for s in clauses if _CURRENT.search(s) and not _PAST.search(s)]
    return {token for clause in clauses for token in _CODE_TOKEN.findall(clause)
            if any(c.isdigit() for c in token)}


class SyntheticManualIndex:
    """受控的**合成手册**检索源，接口与 CourseRAGService.search 的鸭子类型一致。

    为什么自建而不是硬接真实 RAG：
      真实库 LibraryRAGService 需要先有授权的 SAFE 课件资产；本机断网且
      本任务只验证「排障闭环」，接真实库会让闭环被数据可用性阻塞。
      这里保持**同签名**（query / task_version_id / top_k），换真实库时本模块
      与路由层零改动。
    """

    def __init__(self, entries=None) -> None:
        self._entries = tuple(entries if entries is not None else SYNTHETIC_MANUAL_ENTRIES)

    def search(self, query: str, task_version_id: str = "", top_k: int = 3) -> Dict[str, Any]:
        """按报警码/关键词匹配。**找不到就明确 found=False，绝不编造页码。**"""
        return self._search(query, top_k, exact=False)

    def search_exact_alarm(self, query: str, task_version_id: str = "",
                           top_k: int = 3) -> Dict[str, Any]:
        """从图片提取的报警码必须完整命中，防止截短或变体误引。"""
        return self._search(query, top_k, exact=True)

    def _search(self, query: str, top_k: int, *, exact: bool) -> Dict[str, Any]:
        key = str(query or "").strip().upper()
        if not key:
            return {"citations": [], "resolved": False, "found": False,
                    "reason": "EMPTY_QUERY"}
        # Do not turn a suffix, a partial code or a competing code into a citation.
        codes = {key} if exact else _current_codes(key)
        hits = [e for e in self._entries
                if e["alarm_code"].upper() == key or codes == {e["alarm_code"].upper()}]
        hits = hits[:max(1, int(top_k))]
        if not hits:
            return {"citations": [], "resolved": False, "found": False,
                    "reason": "NO_MANUAL_ENTRY: 合成手册中无该报警码条目"}
        citations = [{
            "chunk_id": "SYN-" + e["alarm_code"],
            "title": e["title"],
            "locator": "p." + str(e["page"]),
            "page": int(e["page"]),
            "steps": list(e["steps"]),
            "synthetic": True,
        } for e in hits]
        return {"citations": citations, "resolved": True, "found": True,
                "reason": "SYNTHETIC_MANUAL_MATCH"}


# ---------------------------------------------------------------------------
# 状态机
# ---------------------------------------------------------------------------
class TroubleshootFlow:
    """手册排障闭环状态机（确定性）。

    迁移规则（硬规则，无模型参与）：
      * INTAKE     -> VERIFY_STEP ：检索到手册条目并给出 Step1..N
      * VERIFY_STEP -> RESOLVED   ：任一步 outcome=resolved
      * VERIFY_STEP -> ESCALATE   ：outcome=safety_hazard（立即，不等阈值）
      * VERIFY_STEP -> ESCALATE   ：consecutive_failures >= max_attempts
      * 其余依然停在 VERIFY_STEP，计数照常推进
    普通反馈不可重开终态。后到的危险报告只允许升级，不能降级。
    """

    def __init__(self, session_factory, retriever=None,
                 max_attempts: int = DEFAULT_MAX_ATTEMPTS) -> None:
        self.Session = session_factory
        self.retriever = retriever if retriever is not None else SyntheticManualIndex()
        # 阈值是配置，不是魔法数；非法值直接拒绝，绝不静默纠正成别的阈值。
        try:
            attempts = int(max_attempts)
        except (TypeError, ValueError):
            raise ContractError(FailCode.FAIL_SCHEMA, "max_attempts 必须是正整数")
        if attempts < 1:
            raise ContractError(FailCode.FAIL_SCHEMA, "max_attempts 必须 >= 1")
        self.max_attempts = attempts

    # ------------------------------------------------------------------
    # 授权
    # ------------------------------------------------------------------
    @staticmethod
    def _require_class(ctx: TrustedContext, class_id: str) -> None:
        """跨班一律 FAIL_AUTHZ。**永不**静默过滤成空结果或 404。"""
        if not class_id:
            raise ContractError(FailCode.FAIL_SCHEMA, "class_id 必填")
        if not ctx.has_class(class_id):
            raise ContractError(
                FailCode.FAIL_AUTHZ,
                "班级不在服务端注入的授权范围内",
                detail={"class_id": str(class_id)},
            )

    # ------------------------------------------------------------------
    # INTAKE
    # ------------------------------------------------------------------
    def start(self, ctx: TrustedContext, class_id: str, symptom: str,
              alarm_code: str = "", task_version_id: str = "", *,
              exact_alarm_match: bool = False) -> Dict[str, Any]:
        """学生描述症状/报警码 -> 检索手册 -> 返回带页码引用的分步清单。"""
        self._require_class(ctx, class_id)
        symptom = str(symptom or "").strip()
        if not symptom:
            raise ContractError(FailCode.FAIL_SCHEMA, "symptom 必填")

        query = str(alarm_code or "").strip() or symptom
        search = self.retriever.search
        if exact_alarm_match and isinstance(self.retriever, SyntheticManualIndex):
            search = self.retriever.search_exact_alarm
        found = search(query, task_version_id, top_k=3)
        citations = list(found.get("citations") or [])
        if not found.get("found") or not citations:
            # 找不到就明确说找不到。禁止用模型「润色」出一个看似合理的清单。
            return {
                "state": "NOT_FOUND",
                "found": False,
                "reason": found.get("reason", "NO_MANUAL_ENTRY"),
                "symptom": symptom,
                "alarm_code": alarm_code,
                "steps": [],
                "citations": [],
                "note": "合成手册中没有匹配条目；未编造任何页码或步骤。",
            }

        top = citations[0]
        steps = [{
            "step_index": i + 1,
            "instruction": text,
            "manual_ref": {"title": top["title"], "page": top["page"],
                           "locator": top["locator"], "synthetic": True},
        } for i, text in enumerate(top.get("steps") or [])]

        # Stable across workers and distinct across task versions and input boundaries.
        raw = json.dumps([ctx.tenant_id, ctx.user_id, class_id, task_version_id or "",
                          symptom, alarm_code or ""], ensure_ascii=False)
        session_id = "TS-" + sha256(raw.encode("utf-8")).hexdigest()[:32]

        now = _now()
        with self.Session() as s:
            row = s.scalar(select(TroubleshootSessionRow).where(
                TroubleshootSessionRow.tenant_id == ctx.tenant_id,
                TroubleshootSessionRow.user_id == ctx.user_id,
                TroubleshootSessionRow.session_id == session_id,
            ))
            if row is None:
                row = TroubleshootSessionRow(
                    tenant_id=ctx.tenant_id, user_id=ctx.user_id, class_id=class_id,
                    session_id=session_id, state=STATE_VERIFY_STEP, symptom=symptom,
                    alarm_code=str(alarm_code or ""),
                    task_version_id=str(task_version_id or ""),
                    consecutive_failures=0, proposal_id="",
                    created_at=now, updated_at=now,
                )
                s.add(row)
            s.commit()
            state = row.state
            failures = int(row.consecutive_failures or 0)

        return {
            "state": state,
            "found": True,
            "session_id": session_id,
            "class_id": class_id,
            "symptom": symptom,
            "alarm_code": alarm_code,
            "steps": steps,
            "citations": citations,
            "max_attempts": self.max_attempts,
            "consecutive_failures": failures,
            "manual_is_synthetic": True,
        }

    # ------------------------------------------------------------------
    # VERIFY_STEP
    # ------------------------------------------------------------------
    def submit_step(self, ctx: TrustedContext, class_id: str, session_id: str,
                    step_index: int, outcome: str, note: str = "",
                    operation_id: str = "",
                    manual_refs: Optional[List[Dict[str, Any]]] = None,
                    ) -> Dict[str, Any]:
        """学生提交一步反馈 -> 确定性推进状态。

        幂等：同一 (tenant, session, operation_id) 或同一 step_index 重复提交直接
        回放既有结果，**不重复计数、不重复建提案**。
        """
        self._require_class(ctx, class_id)
        if outcome not in STEP_OUTCOMES:
            raise ContractError(
                FailCode.FAIL_SCHEMA,
                "outcome 只能是 resolved / still_failing / safety_hazard",
                detail={"outcome": str(outcome)},
            )
        try:
            step_index = int(step_index)
        except (TypeError, ValueError):
            raise ContractError(FailCode.FAIL_SCHEMA, "step_index 必须是整数")
        if step_index < 1:
            raise ContractError(FailCode.FAIL_SCHEMA, "step_index 必须 >= 1")
        op_id = str(operation_id or "").strip() or ("STEP-" + str(step_index))
        refs_json = json.dumps(manual_refs or [], ensure_ascii=False)

        # Serialize before checking replay keys. A unique constraint alone can
        # discard a hazard if a normal submission wins the race. Materialize
        # the view inside the transaction so later writers cannot mix snapshots.
        with self.Session() as s, s.begin():
            if s.get_bind().dialect.name == "sqlite":
                s.connection().exec_driver_sql("BEGIN IMMEDIATE")
            row = s.scalar(select(TroubleshootSessionRow).where(
                TroubleshootSessionRow.tenant_id == ctx.tenant_id,
                TroubleshootSessionRow.user_id == ctx.user_id,
                TroubleshootSessionRow.session_id == session_id,
            ).with_for_update())
            if row is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND, "排障会话不存在")
            # 会话与请求班级必须一致：否则可以用 B 班的授权去推 A 班的会话。
            if str(row.class_id) != str(class_id):
                raise ContractError(FailCode.FAIL_AUTHZ, "班级与会话不一致")

            hazard = outcome == OUTCOME_SAFETY_HAZARD
            if hazard and row.proposal_id:
                proposal = s.scalar(select(TroubleshootProposalRow).where(
                    TroubleshootProposalRow.tenant_id == ctx.tenant_id,
                    TroubleshootProposalRow.session_id == session_id,
                    TroubleshootProposalRow.proposal_id == row.proposal_id,
                ))
                if (proposal is not None and proposal.reason != OUTCOME_SAFETY_HAZARD
                        and proposal.status == PROPOSAL_PENDING_TEACHER_CONFIRMATION):
                    detail = json.loads(proposal.payload)
                    detail["previous_trigger"] = proposal.reason
                    detail["trigger"] = proposal.reason = outcome
                    detail["hazard_report"] = {"step_index": step_index, "operation_id": op_id,
                                               "outcome": outcome, "note": str(note or ""),
                                               "manual_refs": manual_refs or []}
                    proposal.payload = json.dumps(detail, ensure_ascii=False)
                    row.updated_at = _now()
                    s.flush()
                    return self._view(s, row, replay=False)
                return self._view(s, row, replay=True)
            if row.state in TERMINAL_STATES and not hazard:
                return self._view(s, row, replay=True)
            existing = s.scalar(select(TroubleshootStepRow).where(
                TroubleshootStepRow.tenant_id == ctx.tenant_id,
                TroubleshootStepRow.session_id == session_id,
                TroubleshootStepRow.operation_id == op_id,
            ))
            if existing is None:
                existing = s.scalar(select(TroubleshootStepRow).where(
                    TroubleshootStepRow.tenant_id == ctx.tenant_id,
                    TroubleshootStepRow.session_id == session_id,
                    TroubleshootStepRow.step_index == step_index,
                ))
            if existing is not None:
                # Preserve the immutable original step. A new hazard report on
                # a reused client key is independent evidence for the teacher.
                if hazard and not row.proposal_id:
                    row.state = STATE_ESCALATED
                    row.updated_at = _now()
                    proposal = self._build_proposal(s, ctx, row, outcome, {
                        "step_index": step_index, "operation_id": op_id,
                        "note": str(note or ""), "outcome": outcome, "manual_refs": manual_refs or [],
                    })
                    row.proposal_id = proposal["proposal_id"]
                    s.flush()
                    return self._view(s, row, replay=False)
                return self._view(s, row, replay=True,
                                  replayed_operation_id=existing.operation_id)

            # While open, the only recorded steps are consecutive failed attempts.
            # Reject gaps without consuming the operation key. Hazards bypass ordering.
            expected_step = row.consecutive_failures + 1
            if not hazard and step_index != expected_step:
                raise ContractError(FailCode.FAIL_SCHEMA, "请先同步排障进度再提交当前步骤",
                                    detail={"expected_step": expected_step})

            now = _now()
            s.add(TroubleshootStepRow(
                tenant_id=ctx.tenant_id, session_id=session_id, operation_id=op_id,
                step_index=step_index, outcome=outcome, note=str(note or ""),
                manual_refs=refs_json, created_at=now,
            ))

            # ---- 确定性迁移（唯一的状态判定处）----
            if outcome == OUTCOME_RESOLVED:
                row.state = STATE_RESOLVED
            elif outcome == OUTCOME_SAFETY_HAZARD:
                row.state = STATE_ESCALATED          # 安全红线：立即升级，不等阈值
            else:
                row.consecutive_failures = int(row.consecutive_failures or 0) + 1
                if int(row.consecutive_failures) >= self.max_attempts:
                    row.state = STATE_ESCALATED
            row.updated_at = now
            s.flush()

            if row.state == STATE_ESCALATED and not row.proposal_id:
                proposal = self._build_proposal(s, ctx, row, outcome)
                row.proposal_id = proposal["proposal_id"]
            s.flush()
            return self._view(s, row, replay=False)

    # ------------------------------------------------------------------
    # 提案
    # ------------------------------------------------------------------
    def _build_proposal(self, s, ctx: TrustedContext, row,
                        trigger_outcome: str, hazard_report=None) -> Dict[str, Any]:
        """汇总完整排障轨迹 -> 转教师核验提案（pending，不是 teacher_verified）。"""
        steps = s.scalars(select(TroubleshootStepRow).where(
            TroubleshootStepRow.tenant_id == ctx.tenant_id,
            TroubleshootStepRow.session_id == row.session_id,
        ).order_by(TroubleshootStepRow.step_index)).all()
        trace = [{
            "step_index": st.step_index,
            "outcome": st.outcome,
            "note": st.note,
            "manual_refs": json.loads(st.manual_refs or "[]"),
        } for st in steps]
        # 汇总手册引用页码：教师工单必须能一眼看到「学生是按哪一页做的」。
        pages = sorted({
            int(ref.get("page"))
            for st in trace for ref in (st.get("manual_refs") or [])
            if isinstance(ref, dict) and ref.get("page") is not None
        })
        proposal_id = "TSP-" + str(abs(hash(ctx.tenant_id + "|" + row.session_id)) % (10 ** 12))
        payload = {
            "proposal_id": proposal_id,
            "symptom": row.symptom,
            "alarm_code": row.alarm_code,
            "class_id": row.class_id,
            "task_version_id": row.task_version_id,
            "consecutive_failures": int(row.consecutive_failures or 0),
            "max_attempts": self.max_attempts,
            "trigger": ("safety_hazard" if trigger_outcome == OUTCOME_SAFETY_HAZARD
                        else "attempts_exhausted"),
            "trace": trace,
            "manual_pages": pages,
            # 写进载荷：学生说法只是「自报」，尚未核验。
            "student_reported_only": True,
            "manual_is_synthetic": True,
        }
        if hazard_report is not None:
            payload["hazard_report"] = hazard_report
        s.add(TroubleshootProposalRow(
            tenant_id=ctx.tenant_id, session_id=row.session_id,
            proposal_id=proposal_id, class_id=row.class_id,
            status=PROPOSAL_PENDING_TEACHER_CONFIRMATION,
            reason=payload["trigger"],
            payload=json.dumps(payload, ensure_ascii=False),
            created_at=_now(),
        ))
        return payload

    # ------------------------------------------------------------------
    # 状态读回
    # ------------------------------------------------------------------
    def get_state(self, ctx: TrustedContext, session_id: str) -> Dict[str, Any]:
        """读回会话状态（学生刷新/重连后恢复现场的唯一入口）。"""
        with self.Session() as s:
            row = s.scalar(select(TroubleshootSessionRow).where(
                TroubleshootSessionRow.tenant_id == ctx.tenant_id,
                TroubleshootSessionRow.user_id == ctx.user_id,
                TroubleshootSessionRow.session_id == session_id,
            ))
            if row is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND, "排障会话不存在")
            self._require_class(ctx, row.class_id)
            return self._view(s, row, replay=False)

    def _view(self, s, row, *, replay: bool,
              replayed_operation_id: str = "") -> Dict[str, Any]:
        steps = s.scalars(select(TroubleshootStepRow).where(
            TroubleshootStepRow.tenant_id == row.tenant_id,
            TroubleshootStepRow.session_id == row.session_id,
        ).order_by(TroubleshootStepRow.step_index)).all()
        proposal = None
        if row.proposal_id:
            prow = s.scalar(select(TroubleshootProposalRow).where(
                TroubleshootProposalRow.tenant_id == row.tenant_id,
                TroubleshootProposalRow.session_id == row.session_id,
                TroubleshootProposalRow.proposal_id == row.proposal_id,
            ))
            if prow is not None:
                proposal = {
                    "proposal_id": prow.proposal_id,
                    # 恒为 pending_teacher_confirmation；本模块没有写 teacher_verified 的路径。
                    "status": prow.status,
                    "reason": prow.reason,
                    "detail": json.loads(prow.payload or "{}"),
                }
        return {
            "session_id": row.session_id,
            "class_id": row.class_id,
            "state": row.state,
            "symptom": row.symptom,
            "alarm_code": row.alarm_code,
            "consecutive_failures": int(row.consecutive_failures or 0),
            "max_attempts": self.max_attempts,
            "steps": [{
                "step_index": st.step_index,
                "operation_id": st.operation_id,
                "outcome": st.outcome,
                "note": st.note,
                "manual_refs": json.loads(st.manual_refs or "[]"),
            } for st in steps],
            "proposal": proposal,
            "idempotent_replay": bool(replay),
            "replayed_operation_id": replayed_operation_id,
        }


def step_receipt(view, submission):
    """Refine the legacy no-write flag against the locked transaction snapshot."""
    if not view["idempotent_replay"]:
        return "accepted"
    expected = {k: submission[k] for k in ("step_index", "outcome", "note", "manual_refs")}
    expected["operation_id"] = submission["operation_id"] or f"STEP-{submission['step_index']}"
    report = (view["proposal"] or {}).get("detail", {}).get("hazard_report")
    for item in [*view["steps"], report]:
        if item and all(item.get(k, [] if k == "manual_refs" else None) == v
                        for k, v in expected.items()):
            return "replayed"
    return "conflict"


__all__ = [
    "step_receipt",
    "STATE_INTAKE", "STATE_VERIFY_STEP", "STATE_RESOLVED", "STATE_ESCALATED",
    "TERMINAL_STATES", "STEP_OUTCOMES", "OUTCOME_RESOLVED", "OUTCOME_STILL_FAILING",
    "OUTCOME_SAFETY_HAZARD", "PROPOSAL_PENDING_TEACHER_CONFIRMATION",
    "DEFAULT_MAX_ATTEMPTS", "SYNTHETIC_MANUAL_ENTRIES", "SyntheticManualIndex",
    "TroubleshootFlow", "TroubleshootSessionRow", "TroubleshootStepRow",
    "TroubleshootProposalRow",
]
