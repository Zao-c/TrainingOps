"""子域 (B) 异常报告 + 多模态异常理解的确定性本地替代。

业务问题 business problem:
  学生在实训中上报设备/安全/流程/物料等异常，需要：先给出可解释的候选分类与
  预览（不落库），再由人类 CONFIRM/MODIFY/CANCEL 确认后才单事务写入；写入恒为
  status="student_reported"，教师核验是另一条独立的显式动作（F09 纪律）。

"多模态异常理解" 是 DETERMINISTIC LOCAL SUBSTITUTE：
  classify_from_features(features) 用显式的、可解释的规则把结构化特征（颜色、
  形状、边缘密度等）映射为 (category, confidence, reason)。它 NEVER 调用任何模型、
  NEVER 声称真实图像理解、NEVER 读取真实素材；建议类别必须在 commit 前由人类确认。

两个可选事实来源：(1) 默认 classify_from_features 的确定性规则；(2) 上层传入 real_vision_model
  观察时改用 src.vision.features.derive_suggestion（仍由服务端规则推导，模型只描述看到了什么）。
  extracted_features 里带 source="real_vision_model" 即走 (2)，否则走 (1)，两条路径都不写库。
  身份由 TrustedContext.from_session 在服务端注入，绝不从 payload 构造。
"""
from __future__ import annotations
from src.shared.ids import new_business_id
import uuid
from typing import Any, Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select, func
from sqlalchemy.orm import sessionmaker

from src.contracts import ContractError, FailCode, TrustedContext, parse_tool_input
from src.contracts.class_ids import canonical, expand
from .models import AnomalyReportRow, AnomalyAuditRow, AnomalyVerificationRow
from .service import (
    _Strict, coerce, dumps, now_iso, new_id, require_class, require_teacher,
    run_transaction, WriteOutcome, masked_trace_event,
)

CATEGORIES = ("EQUIPMENT", "SAFETY", "PROCESS", "MATERIAL", "OTHER")


def _reporter_hash(user_id: str) -> str:
    """脱敏 reporter 标识：教师队列里不需要明文学生 ID。"""
    import hashlib
    return hashlib.sha256(str(user_id or "").encode("utf-8")).hexdigest()[:12]


# ---------------------------------------------------------------------------
# 确定性规则分类器 / deterministic rule-based classifier
# ---------------------------------------------------------------------------
def classify_from_features(features: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """把（模拟提取的）结构化特征映射为候选类别 + 置信度 + 人可读理由。

    纯规则、确定性、可解释：相同 features 永远得到相同结果。
    LOCAL SUBSTITUTE: 这不是真实的多模态/图像理解，不调用任何模型，不读取图像。
    规则优先级（自上而下命中即停）：
      1) color=red 且 shape=circle 且 edge_density>=0.6 -> SAFETY (0.90)
      2) color=red 且 edge_density>=0.5                -> SAFETY (0.75)
      3) shape=irregular 或 edge_density>=0.7          -> EQUIPMENT (0.70)
      4) texture=abrasive                              -> MATERIAL (0.65)
      5) sequence_out_of_order=True                    -> PROCESS (0.65)
      6) 其余                                          -> OTHER (0.30)
    """
    f = dict(features or {})
    color = str(f.get("color", "")).lower()
    shape = str(f.get("shape", "")).lower()
    try:
        edge = float(f.get("edge_density", 0.0))
    except (TypeError, ValueError):
        edge = 0.0
    texture = str(f.get("texture", "")).lower()
    seq = bool(f.get("sequence_out_of_order", False))

    if color == "red" and shape == "circle" and edge >= 0.6:
        return {"category": "SAFETY", "confidence": 0.90,
                "reason": "规则1命中：color=red + shape=circle + edge_density>=0.6，"
                          "模拟‘圆形红色警示标识’特征，归类 SAFETY"}
    if color == "red" and edge >= 0.5:
        return {"category": "SAFETY", "confidence": 0.75,
                "reason": "规则2命中：color=red 且 edge_density>=0.5，模拟红色高对比警示，归类 SAFETY"}
    if shape == "irregular" or edge >= 0.7:
        return {"category": "EQUIPMENT", "confidence": 0.70,
                "reason": "规则3命中：shape=irregular 或 edge_density>=0.7，模拟部件缺损/高边缘，归类 EQUIPMENT"}
    if texture == "abrasive":
        return {"category": "MATERIAL", "confidence": 0.65,
                "reason": "规则4命中：texture=abrasive，模拟物料表面异常，归类 MATERIAL"}
    if seq:
        return {"category": "PROCESS", "confidence": 0.65,
                "reason": "规则5命中：sequence_out_of_order=True，模拟工序错序，归类 PROCESS"}
    return {"category": "OTHER", "confidence": 0.30,
            "reason": "无规则命中：特征不足以判定，保守归类 OTHER（需人工确认）"}


def classify_triple(features: Optional[Dict[str, Any]]) -> Tuple[str, float, str]:
    """同一确定性规则的 (category, confidence, reason) 三元组形式。

    与 classify_from_features 共用同一规则，保证两种表示完全一致；
    便于需要直接解包 (category, confidence, reason) 的调用方。
    LOCAL SUBSTITUTE: 纯规则，非模型输出。
    """
    r = classify_from_features(features)
    return (r["category"], r["confidence"], r["reason"])


# ---------------------------------------------------------------------------
# 输入模型 / input model
# ---------------------------------------------------------------------------
class AnomalyInput(_Strict):
    """异常上报输入；身份字段（reporter 等）由 TrustedContext 注入。"""
    reporter_run_id: str = Field(min_length=1, max_length=64)
    category: Literal["EQUIPMENT", "SAFETY", "PROCESS", "MATERIAL", "OTHER"]
    severity: int = Field(ge=1, le=3)
    description: str = Field(min_length=1, max_length=500)
    image_ref: str = Field(default="", max_length=128)
    extracted_features: Optional[Dict[str, Any]] = None

    @field_validator("extracted_features")
    @classmethod
    def _features_json_safe(cls, v):
        if v is None:
            return v
        # 只允许 JSON 可序列化的标量/容器，拒绝任意对象混入。
        import json
        try:
            json.dumps(v, ensure_ascii=False)
        except (TypeError, ValueError):
            raise ValueError("extracted_features must be JSON-serializable")
        return v


# ---------------------------------------------------------------------------
# 服务 / service
# ---------------------------------------------------------------------------
class AnomalyService:
    """异常报告服务：proposal(不写) -> human confirm -> 单事务写(主表+审计)。"""

    def __init__(self, session_factory: sessionmaker):
        self.Session = session_factory

    # ----- step 1: proposal, writes NOTHING -----
    def build_anomaly_proposal(self, ctx: TrustedContext, payload,
                               class_id: Optional[str] = None) -> Dict[str, Any]:
        """构造异常提案：服务端生成 operation_id、规范化描述、给出可解释建议、
        预览文本与确认选项。WRITES NOTHING（不触碰任何 session）。

        class_id 由服务端注入：默认取 ctx 首个可见班级（硬作用域），
        绝不接受调用方在 payload 里塞身份/班级越权值。"""
        p = coerce(AnomalyInput, payload)
        cid = class_id or (ctx.class_scope_ids[0] if ctx.class_scope_ids else "")
        require_class(ctx, cid)
        op = new_business_id("OP-")
        normalized = " ".join(p.description.split())
        # Phase 02: when extracted_features came from a REAL vision observation,
        # the suggestion is derived from that observation by the same explainable
        # server-side rules, and the preview must SAY so instead of claiming it
        # was only a local rule over hand-typed features.
        from ..vision import features as VF
        vision_based = VF.is_vision_features(p.extracted_features)
        if vision_based:
            suggestion = VF.derive_suggestion(dict(p.extracted_features or {}))
        else:
            suggestion = classify_from_features(p.extracted_features)
        header = ("[异常上报预览 / 真实视觉模型观察 + 服务端规则建议]\n"
                  if vision_based else
                  "[异常上报预览 / LOCAL-SUBSTITUTE 规则建议，非真实图像理解]\n")
        vision_line = ""
        if vision_based:
            feats = dict(p.extracted_features or {})
            seen = list(feats.get("visible_objects") or [])[:4]
            hazards = list(feats.get("hazard_signals") or [])[:4]
            vision_line = (
                "视觉观察=model:" + str(feats.get("model_id") or "") +
                " | 清晰=" + ("是" if feats.get("is_clear", True) else "否") +
                " | 看到=" + ("/".join(str(s) for s in seen) or "无") +
                " | 危险迹象=" + ("/".join(str(s) for s in hazards) or "无") +
                " | 图片指纹=" + str(feats.get("image_sha256_12") or "") + "\n"
            )
        preview = (
            header +
            vision_line +
            "类别(学生选择)=" + p.category + " | 严重度=" + str(p.severity) + "\n"
            "规范化描述=" + normalized + "\n"
            "建议类别=" + suggestion["category"] +
            " | 置信度=" + str(suggestion["confidence"]) + "\n"
            "建议理由=" + suggestion["reason"] + "\n"
            "确认后才写库；CONFIRM 写入 / MODIFY 返回修改 / CANCEL 取消。"
        )
        # Round-6: risk carries through to the preview a human reads. Pure string
        # concatenation - no schema change, no extra write, never claims the
        # machine was stopped.
        if p.category == "SAFETY" or p.severity >= 2:
            preview = preview + (
                "\n安全提醒：若现场仍在冒烟/异味/异响/异常运动，请先停止操作、"
                "保持安全距离并联系现场教师；本条只是待确认记录，不是系统停机指令。"
            )
        return {
            "operation_id": op,
            "class_id": cid,
            # A-D1: server-side owner binding. The proposal dict is persisted into
            # the LangGraph checkpoint; on resume the API layer re-checks this
            # against the caller's TrustedContext BEFORE advancing the graph.
            # Without it, any logged-in user knowing another user's thread_id
            # could CONFIRM/CANCEL that user's pending anomaly proposal.
            "owner_user_id": ctx.user_id,
            "reporter_run_id": p.reporter_run_id,
            "category": p.category,
            "severity": p.severity,
            "normalized_description": normalized,
            "image_ref": p.image_ref,
            "extracted_features": dict(p.extracted_features or {}),
            "suggested_category": suggestion["category"],
            "suggested_confidence": suggestion["confidence"],
            "suggested_reason": suggestion["reason"],
            "suggested_basis": suggestion.get("basis", "local_substitute_rule"),
            "vision_based": vision_based,
            "preview_text": preview,
            "confirm_choices": ["CONFIRM", "MODIFY", "CANCEL"],
            "status_on_write": "student_reported",
        }

    # ----- step 2: confirm + commit -----
    def commit_anomaly(self, ctx: TrustedContext, proposal: Dict[str, Any],
                       confirm_action: str, fault: Optional[str] = None) -> Optional[WriteOutcome]:
        """CANCEL/MODIFY -> 不写任何行返回 None；CONFIRM -> 单事务插入
        AnomalyReportRow(status="student_reported") + AnomalyAuditRow。

        幂等：operation_id 已存在 -> created=False 且不新增行/审计。
        fault: before_commit 回滚两表；after_commit 提交后抛错（响应丢失，
        可用 find_by_operation_id 读回）。F09：status 恒为 student_reported，
        绝不自动升级为 teacher_verified。"""
        action = str(confirm_action)
        if action in ("CANCEL", "MODIFY"):
            return None
        if action != "CONFIRM":
            raise ContractError(FailCode.FAIL_SCHEMA, "confirm_action must be CONFIRM/MODIFY/CANCEL")
        if not isinstance(proposal, dict) or not proposal.get("operation_id"):
            raise ContractError(FailCode.FAIL_SCHEMA, "invalid proposal: missing operation_id")
        # Round-10 / A3: 落库前统一成唯一内部班级编号，否则新行会继续产生第二种写法。
        cid = canonical(proposal["class_id"])
        require_class(ctx, cid)
        op = proposal["operation_id"]
        rid = new_business_id("AR-")
        ts = now_iso()
        actor = ctx.user_hash()

        def work(s):
            existing = s.execute(
                select(AnomalyReportRow).where(AnomalyReportRow.operation_id == op)
            ).scalars().first()
            if existing is not None:
                return WriteOutcome(
                    record_id=existing.report_id, operation_id=op, created=False,
                    status=existing.status, trace_id=ctx.trace_id,
                    masked_trace=masked_trace_event(ctx, tool_name="commit_anomaly",
                                                    operation_id=op, record_id=existing.report_id,
                                                    response_status="idempotent_hit"),
                    extra={"category": existing.category, "idempotent": True})
            main = AnomalyReportRow(
                report_id=rid, reporter_run_id=proposal["reporter_run_id"],
                class_id=cid, reporter_user_id=ctx.user_id, operation_id=op,
                category=proposal["category"], severity=int(proposal["severity"]),
                description=proposal["normalized_description"],
                image_ref=proposal.get("image_ref", ""),
                extracted_features_json=dumps(proposal.get("extracted_features", {})),
                suggested_category=proposal["suggested_category"],
                suggested_confidence=float(proposal["suggested_confidence"]),
                suggested_reason=proposal["suggested_reason"],
                status="student_reported", created_at=ts)
            audit = AnomalyAuditRow(
                record_id=rid, operation_id=op, actor_hash=actor,
                action="STUDENT_REPORTED_ANOMALY", trace_id=ctx.trace_id, created_at=ts)
            s.add(main)
            s.add(audit)
            return WriteOutcome(
                record_id=rid, operation_id=op, created=True, status="student_reported",
                trace_id=ctx.trace_id,
                masked_trace=masked_trace_event(ctx, tool_name="commit_anomaly",
                                                operation_id=op, record_id=rid),
                extra={"category": proposal["category"], "idempotent": False})

        return run_transaction(self.Session, work, fault=fault)

    # ----- verification (teacher only, same guard as A) -----
    def verify_anomaly(self, ctx: TrustedContext, payload, fault: Optional[str] = None) -> WriteOutcome:
        """教师显式核验异常：仅 ctx.is_teacher() 且班级在作用域内可写；
        学生 ctx -> FAIL_AUTHZ。绝不修改 AnomalyReportRow.status（F09）。"""
        p = coerce(VerifyAnomalyInput, payload)
        require_teacher(ctx, p.class_id)
        op = p.operation_id
        vid = new_business_id("AV-")
        ts = now_iso()
        actor = ctx.user_hash()

        def work(s):
            existing = s.execute(
                select(AnomalyVerificationRow).where(AnomalyVerificationRow.operation_id == op)
            ).scalars().first()
            if existing is not None:
                return WriteOutcome(
                    record_id=existing.verification_id, operation_id=op, created=False,
                    status=existing.verdict, trace_id=ctx.trace_id,
                    masked_trace=masked_trace_event(ctx, tool_name="verify_anomaly",
                                                    operation_id=op,
                                                    record_id=existing.verification_id,
                                                    response_status="idempotent_hit"))
            main = AnomalyVerificationRow(
                verification_id=vid, report_id=p.report_id, class_id=p.class_id,
                teacher_user_id=ctx.user_id, operation_id=op,
                verdict=p.verdict, created_at=ts)
            audit = AnomalyAuditRow(
                record_id=p.report_id, operation_id=op, actor_hash=actor,
                action="TEACHER_VERIFY_ANOMALY", trace_id=ctx.trace_id, created_at=ts)
            s.add(main)
            s.add(audit)
            return WriteOutcome(
                record_id=vid, operation_id=op, created=True, status=p.verdict,
                trace_id=ctx.trace_id,
                masked_trace=masked_trace_event(ctx, tool_name="verify_anomaly",
                                                operation_id=op, record_id=vid))

        return run_transaction(self.Session, work, fault=fault)

    # ----- teacher-facing safety queue (Round-7) -----
    def list_safety_queue(self, ctx: TrustedContext, class_id) -> List[Dict[str, Any]]:
        """教师侧「安全优先队列」：先 SAFETY，再按 severity 降序，再按时间倒序。

        Why: 第六轮把设备/安全异常升格到 anomaly 通道，但如果教师端仍按时间平铺，
        一条 severity=3 的冒烟记录会淹没在几十条 EQUIPMENT 记录里，「优先提示教师」
        就只是文案。排序是**读侧策略**，不新增字段、不改状态机。

        纪律（F09 不变）：
          * 只有教师且班级在其作用域内可读，否则 FAIL_AUTHZ（不是空列表、不是 404）；
          * 返回的 `status` 恒为 student_reported；`verified` 只反映是否存在教师核验行，
            绝不由本方法写回主表；
          * 不含 reporter_user_id 明文，只给脱敏后的 reporter_hash。

        class_id may be a single id or several ALIASES of the same class
        (the demo has two namespaces: the core domain writes C1-SYN, the
        business domain writes CLASS-SYN-BUS-1). Authorization requires the
        caller to be a teacher AND to have at least one requested id in scope;
        only in-scope ids are queried. A student is refused before any query.
        """
        ids = [class_id] if isinstance(class_id, str) else [str(c) for c in class_id]
        ids = [c for c in ids if c]
        if not ids:
            raise ContractError(FailCode.FAIL_SCHEMA, "class_id is required")
        if not ctx.is_teacher():
            raise ContractError(FailCode.FAIL_AUTHZ,
                                "only a teacher/admin may read the safety queue")
        # 读路径：同一班的历史写法都要命中（attacker 传入的跨班编号仍被 has_class 拒绝）。
        wanted: List[str] = []
        for cid in dict.fromkeys(ids):
            if ctx.has_class(cid):
                wanted.extend(expand(cid))
        in_scope = [c for c in dict.fromkeys(wanted) if ctx.has_class(c)]
        if not in_scope:
            raise ContractError(FailCode.FAIL_AUTHZ,
                                "class_id not in TrustedContext.class_scope_ids")
        with self.Session() as s:
            rows = s.execute(
                select(AnomalyReportRow).where(AnomalyReportRow.class_id.in_(in_scope))
            ).scalars().all()
            verified_ids = set()
            if rows:
                vrows = s.execute(
                    select(AnomalyVerificationRow).where(
                        AnomalyVerificationRow.report_id.in_([r.report_id for r in rows]))
                ).scalars().all()
                verified_ids = {v.report_id for v in vrows}
            items = []
            for r in rows:
                items.append({
                    "record_id": r.report_id,
                    "class_id": r.class_id,
                    "category": r.category,
                    "severity": int(r.severity),
                    "severity_label": {1: "low", 2: "high", 3: "critical"}.get(int(r.severity), "unknown"),
                    "description": r.description,
                    "image_ref": r.image_ref,
                    "status": r.status,
                    "claim_status": "student_reported",
                    "verified": r.report_id in verified_ids,
                    "reporter_hash": _reporter_hash(r.reporter_user_id),
                    "created_at": r.created_at,
                })
        items.sort(key=lambda d: (0 if d["category"] == "SAFETY" else 1,
                                  -int(d["severity"]),
                                  str(d["created_at"]),
                                  str(d["record_id"])))
        return items

    # ----- reads / counters -----
    def find_by_operation_id(self, operation_id: str) -> Optional[Dict[str, Any]]:
        with self.Session() as s:
            r = s.execute(
                select(AnomalyReportRow).where(AnomalyReportRow.operation_id == operation_id)
            ).scalars().first()
            if r is None:
                return None
            return {"record_id": r.report_id, "operation_id": r.operation_id,
                    "status": r.status, "created": False, "category": r.category}

    def count_reports(self) -> int:
        with self.Session() as s:
            return int(s.execute(select(func.count(AnomalyReportRow.id))).scalar_one())

    def count_audits(self) -> int:
        with self.Session() as s:
            return int(s.execute(select(func.count(AnomalyAuditRow.id))).scalar_one())

    def count_verifications(self) -> int:
        with self.Session() as s:
            return int(s.execute(select(func.count(AnomalyVerificationRow.id))).scalar_one())


class VerifyAnomalyInput(_Strict):
    """verify_anomaly 输入；身份由 TrustedContext 注入。"""
    operation_id: str = Field(min_length=1, max_length=64)
    report_id: str = Field(min_length=1, max_length=64)
    class_id: str = Field(min_length=1, max_length=64)
    verdict: Literal["teacher_verified", "needs_revision"]
