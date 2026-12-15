# -*- coding: utf-8 -*-
"""教学发布回执的授权、持久化与最终状态提交。"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Tuple

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from src.contracts import ContractError, FailCode, TrustedContext
from src.persistence.models import PlanPublishReceiptRow, PlanRevisionRow, PlanRow, TeacherDecisionRow
from src.shared.timeutil import now_iso_utc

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


def decode_list(raw: str) -> List[Any]:
    """读取持久化的列表字段，保留历史空值的兼容语义。"""
    try:
        value = json.loads(raw or "null")
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def require_plan_scope(ctx: TrustedContext, plan: PlanRow) -> None:
    if not ctx.is_teacher() or not ctx.has_class(plan.class_id):
        raise ContractError(FailCode.FAIL_AUTHZ,
                            "class_id is not in the teacher class_scope_ids")


class PublishReceipts:
    """管理核心库的发布回执；流程层决定何时推进状态。"""

    def __init__(self, session_factory: sessionmaker):
        self.Session = session_factory

    def load_authorized(self, session: Session, ctx: TrustedContext,
                                 operation_id: str, plan_id: str = ""):
        """读回执及所属方案，并在任何读写动作前校验教师作用域。"""
        receipt = session.execute(select(PlanPublishReceiptRow).where(
            PlanPublishReceiptRow.operation_id == operation_id
        )).scalars().first()
        if receipt is None or (plan_id and receipt.plan_id != plan_id):
            raise ContractError(FailCode.FAIL_NOT_FOUND,
                                "unknown operation_id: " + str(operation_id))
        plan = session.execute(select(PlanRow).where(
            PlanRow.plan_id == receipt.plan_id
        )).scalars().first()
        if plan is None:
            raise ContractError(FailCode.FAIL_DB,
                                "receipt points at a missing plan")
        require_plan_scope(ctx, plan)
        return receipt, plan

    def get_receipt(self, ctx: TrustedContext, operation_id: str) -> Dict[str, Any]:
        """按 operation_id 读取本班发布回执。"""
        with self.Session() as session:
            receipt, _ = self.load_authorized(session, ctx, operation_id)
            return self.view(receipt)

    def list_receipts(self, ctx: TrustedContext, plan_id: str) -> List[Dict[str, Any]]:
        with self.Session() as s:
            plan = s.execute(select(PlanRow).where(
                PlanRow.plan_id == plan_id)).scalars().first()
            if plan is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND,
                                    "unknown plan_id: " + str(plan_id))
            require_plan_scope(ctx, plan)
            rows = s.execute(select(PlanPublishReceiptRow).where(
                PlanPublishReceiptRow.plan_id == plan_id).order_by(
                PlanPublishReceiptRow.id)).scalars().all()
            return [self.view(r) for r in rows]

    def booking_ids(self, op: str) -> List[str]:
        with self.Session() as s:
            row = s.execute(select(PlanPublishReceiptRow).where(
                PlanPublishReceiptRow.operation_id == op)).scalars().first()
            return decode_list(row.booking_ids_json) if row is not None else []

    def find(self, op: str):
        with self.Session() as s:
            return s.execute(select(PlanPublishReceiptRow).where(
                PlanPublishReceiptRow.operation_id == op)).scalars().first()

    def assert_matches(self, receipt, plan, rev, decision_id: str) -> None:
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

    def ensure(self, plan: PlanRow, rev: PlanRevisionRow, decision_id: str,
               op: str) -> Tuple[PlanPublishReceiptRow, bool]:
        """登记回执；重放及并发登记冲突均须核验发布目标。"""
        with self.Session() as s:
            existing = s.execute(select(PlanPublishReceiptRow).where(
                PlanPublishReceiptRow.operation_id == op)).scalars().first()
            if existing is not None:
                self.assert_matches(existing, plan, rev, decision_id)
                return existing, True
            now = now_iso_utc()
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
                    self.assert_matches(again, plan, rev, decision_id)
                    return again, True
                raise
            return row, False

    def update(self, op: str, **fields) -> None:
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
            row.updated_at = now_iso_utc()
            s.commit()

    def mark_committed(self, op: str, booking_ids: List[str],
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
            row.updated_at = now_iso_utc()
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
    def view(row: PlanPublishReceiptRow) -> Dict[str, Any]:
        return {
            "operation_id": row.operation_id,
            "plan_id": row.plan_id,
            "revision_no": int(row.revision_no or 0),
            "revision_id": row.revision_id,
            "decision_id": row.decision_id or "",
            "class_id": row.class_id,
            "status": row.status or RECEIPT_PENDING,
            "booking_ids": decode_list(row.booking_ids_json),
            "published_task_version_id": row.published_task_version_id or "",
            "last_error": row.last_error or "",
            "steps": decode_list(row.steps_json),
            "created_at": row.created_at or "",
            "updated_at": row.updated_at or "",
        }
