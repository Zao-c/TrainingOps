"""Tenant-scoped administration of learning materials and business audit records."""
import re
from uuid import uuid4

from sqlalchemy import select

from src.auth.rbac import require_admin
from src.authz.admin import AUTHORITATIVE_COURSE_CODES, grant_course_admin, revoke_course_admin
from src.business.models import (
    AnomalyAuditRow, AnomalyReportRow, BookingAuditRow, BookingRow,
    EquipmentRow, EquipmentUsageRow, RepairTicketRow,
)
from src.contracts import ContractError, FailCode, IDENTITY_FIELDS
from src.contracts.class_ids import expand_scope
from src.persistence.models import (
    AuditRecordRow, CourseGrantRow, LessonRow, MaterialGrantRow, PlanRow,
    PublishedTaskRow, TaskClaimRow, TaskReviewRow,
)
from src.shared.timeutil import now_iso_utc


GRANT_ACTIONS = {"grant": "management.grant_course", "revoke": "management.revoke_course"}


class ManagementHandlers:
    def __init__(self, ops):
        self.ops = ops

    def dispatch(self, method, path, query, ctx, body):
        if (method, path) not in {
            ("GET", "/api/admin/grants"), ("POST", "/api/admin/grants"),
            ("GET", "/api/admin/audit"),
        }:
            return None

        require_admin(ctx)
        if set(body) & set(IDENTITY_FIELDS) or set(query) & set(IDENTITY_FIELDS):
            raise ContractError(FailCode.FAIL_SCHEMA, "Identity comes from the session")
        scope = self.ops.tenant_scope(ctx)
        classes = expand_scope(scope["class_ids"])
        if path.endswith("/audit"):
            record_id = query.get("record_id", "")
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", record_id):
                raise ContractError(FailCode.FAIL_SCHEMA, "A valid record_id is required")
            return 200, {"items": self._audit(ctx, classes, record_id)}

        if method == "POST":
            return 200, self._change_grant(ctx, body)
        with self.ops.Core() as session:
            courses = session.scalars(select(CourseGrantRow).where(
                CourseGrantRow.class_id.in_(classes)).order_by(CourseGrantRow.id)).all()
            materials = session.scalars(select(MaterialGrantRow).where(
                MaterialGrantRow.class_id.in_(classes)).order_by(MaterialGrantRow.id)).all()
        return 200, {"scope": scope, "course_codes": sorted(AUTHORITATIVE_COURSE_CODES),
                     "courses": [self._grant_item(row) for row in courses],
                     "materials": [dict(self._grant_item(row), doc_id=row.doc_id) for row in materials]}

    @staticmethod
    def _grant_item(row):
        return {"grant_id": row.grant_id, "class_id": row.class_id,
                "course_code": row.course_code, "granted_at": row.granted_at}

    def _change_grant(self, ctx, body):
        action = body.get("action")
        class_id = body.get("class_id")
        course_code = body.get("course_code")
        if (action not in ("grant", "revoke") or body.get("confirmed") is not True
                or not isinstance(class_id, str) or not class_id.strip()
                or not isinstance(course_code, str) or not 1 <= len(course_code.strip()) <= 64):
            raise ContractError(FailCode.FAIL_SCHEMA, "Explicit confirmation and grant target are required")
        self.ops._scope_ids(ctx, class_id)
        change = grant_course_admin if action == "grant" else revoke_course_admin
        with self.ops.Core() as session:
            result = change(session, ctx, class_id, course_code.strip(), operation_id="MG-" + uuid4().hex)
            if not result.ok:
                raise ContractError(FailCode.FAIL_SCHEMA, result.reason)
            if result.reason in ("created", "removed"):
                # Persist tenant ownership in the same transaction as the permission change.
                # The historical grant row can be gone by the time its audit is read.
                session.add(AuditRecordRow(record_id=result.grant_id,
                    operation_id=result.operation_id, actor_hash=ctx.user_hash(),
                    action=GRANT_ACTIONS[action], trace_id=ctx.tenant_id, created_at=now_iso_utc()))
            session.commit()
        return {"outcome": result.to_dict()}

    def _audit(self, ctx, classes, record_id):
        items = []

        def append(session, model, matching_ids, source, condition=True):
            rows = session.scalars(select(model).where(
                model.record_id.in_(matching_ids), condition
            ).order_by(model.created_at.desc(), model.id.desc()).limit(200))
            for row in rows:
                items.append({"source": source, "event_id": row.id, "record_id": row.record_id,
                              "operation_id": row.operation_id, "actor_hash": row.actor_hash,
                              "action": row.action, "created_at": row.created_at})

        with self.ops.Biz() as session:
            booking = session.scalar(select(BookingRow.booking_id).where(
                BookingRow.booking_id == record_id, BookingRow.class_id.in_(classes)))
            use = session.scalar(select(EquipmentUsageRow.booking_id).where(
                EquipmentUsageRow.usage_id == record_id, EquipmentUsageRow.class_id.in_(classes)))
            ticket = session.scalar(select(RepairTicketRow.ticket_id).join(
                EquipmentRow, EquipmentRow.equipment_id == RepairTicketRow.equipment_id
            ).where(RepairTicketRow.ticket_id == record_id, EquipmentRow.class_id.in_(classes)))
            ids = {value for value in (booking, ticket) if value}
            # A usage record may reference a booking. Re-check the booking's own class.
            if use and session.scalar(select(BookingRow.booking_id).where(
                    BookingRow.booking_id == use, BookingRow.class_id.in_(classes))):
                ids.add(use)
            append(session, BookingAuditRow, ids, "booking")
            report = session.scalar(select(AnomalyReportRow.report_id).where(
                AnomalyReportRow.report_id == record_id, AnomalyReportRow.class_id.in_(classes)))
            if report:
                append(session, AnomalyAuditRow, [report], "anomaly")

        with self.ops.Core() as session:
            tenant = ctx.tenant_id
            ids = set(session.scalars(select(LessonRow.lesson_id).where(
                LessonRow.lesson_id == record_id, LessonRow.tenant_id == tenant)))
            ids.update(session.scalars(select(PlanRow.plan_id).join(
                LessonRow, LessonRow.lesson_id == PlanRow.lesson_id
            ).where(PlanRow.plan_id == record_id, LessonRow.tenant_id == tenant)))
            ids.update(value for value in session.scalars(select(PublishedTaskRow.task_id).where(
                PublishedTaskRow.tenant_id == tenant,
                (PublishedTaskRow.task_id == record_id) | (PublishedTaskRow.task_version_id == record_id)
            )) if value)
            claims = session.scalars(select(TaskClaimRow.claim_id).where(
                TaskClaimRow.tenant_id == tenant,
                (TaskClaimRow.claim_id == record_id) | (TaskClaimRow.task_version_id == record_id)
            )).all()
            ids.update(claims)
            ids.update(session.scalars(select(TaskReviewRow.review_id).join(
                TaskClaimRow, TaskClaimRow.claim_id == TaskReviewRow.claim_id
            ).where(TaskClaimRow.tenant_id == tenant,
                    (TaskReviewRow.review_id == record_id) | TaskReviewRow.claim_id.in_(claims))))
            append(session, AuditRecordRow, ids, "teaching",
                   AuditRecordRow.action.notin_(GRANT_ACTIONS.values()))
            append(session, AuditRecordRow, [record_id], "access",
                   (AuditRecordRow.trace_id == tenant)
                   & AuditRecordRow.action.in_(GRANT_ACTIONS.values()))
        return sorted(items, key=lambda item: (item["created_at"], item["event_id"]),
                      reverse=True)[:200]
