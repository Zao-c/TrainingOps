"""Student and teacher practice projections over the existing domain services."""
import hashlib
import hmac
import json
import re
from dataclasses import asdict
from secrets import token_bytes

from sqlalchemy import select

from src.business.models import AnomalyReportRow, AnomalyVerificationRow, BookingRow, EquipmentRow
from src.contracts import ContractError, FailCode, Role
from src.contracts.class_ids import canonical, expand_scope
from src.persistence.models import DifficultyRecordRow, TaskClaimRow, TrainingRunRow
from src.tasks.claim import load_task, require_claimable
from src.tasks.class_scope import class_tenant_evidence

STUDENT = "/api/student"
TEACHER = "/api/teacher/practice"
OPERATIONS = re.compile(r"/api/student/bookings/([A-Za-z0-9_-]{1,64})/(start|finish|release|cancel)")


class PracticeRoutes:
    def __init__(self, ext):
        self.ext = ext
        self.secret = token_bytes(32)

    def confirmed(self, ctx):
        owners = class_tenant_evidence(self.ext.core_Session)
        return expand_scope(c for c in ctx.class_scope_ids
                            if owners.get(canonical(c)) == {ctx.tenant_id})

    def claim(self, ctx, version):
        with self.ext.core_Session() as session:
            task = load_task(session, version)
            require_claimable(ctx, task)
            claim = session.scalar(select(TaskClaimRow).where(
                TaskClaimRow.tenant_id == ctx.tenant_id, TaskClaimRow.user_id == ctx.user_id,
                TaskClaimRow.task_version_id == version,
            ))
            if claim is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND, "领取任务后才能开始实训")
            return claim

    def require_class(self, ctx, class_id):
        if class_id not in self.confirmed(ctx):
            raise ContractError(FailCode.FAIL_AUTHZ, "班级范围或租户归属无法确认")

    def projects(self, ctx, *, bookings_only=False):
        classes = self.confirmed(ctx)
        statement = select(BookingRow).where(BookingRow.class_id.in_(classes))
        if not ctx.is_teacher():
            statement = statement.where(BookingRow.student_user_id == ctx.user_id)
        with self.ext.Session() as session:
            rows = session.scalars(statement.order_by(BookingRow.id.desc())).all()
            bookings = [{
                "booking_id": row.booking_id, "class_id": row.class_id, "class_key": canonical(row.class_id),
                "equipment_id": row.equipment_id or row.resource_id, "time_slot": row.time_slot,
                "start_min": row.start_min, "end_min": row.end_min,
                "task_version_id": row.task_version_id, "training_run_id": row.training_run_id,
                "purpose": row.purpose, "status": row.status,
            } for row in rows]
        if bookings_only:
            return {"bookings": bookings}
        return {"bookings": bookings, "reports": self.reports(ctx, classes)}

    def reports(self, ctx, classes):
        scope = (TrainingRunRow.tenant_id == ctx.tenant_id, TrainingRunRow.class_id.in_(classes))
        if not ctx.is_teacher():
            scope += (TrainingRunRow.user_id == ctx.user_id,)
        with self.ext.core_Session() as session:
            runs = set(session.scalars(select(TrainingRunRow.training_run_id).where(*scope)))
            difficulties = session.execute(select(DifficultyRecordRow, TrainingRunRow.class_id)
                .join(TrainingRunRow, TrainingRunRow.training_run_id == DifficultyRecordRow.training_run_id)
                .where(*scope).order_by(DifficultyRecordRow.id.desc())).all()
        feedback = self.ext.verification.verifications_by_record_ids([row.record_id for row, _ in difficulties])
        with self.ext.Session() as session:
            anomalies = session.scalars(select(AnomalyReportRow).where(
                AnomalyReportRow.reporter_run_id.in_(runs), AnomalyReportRow.class_id.in_(classes),
            ).order_by(AnomalyReportRow.id.desc())).all()
            decisions = {}
            for row in session.scalars(select(AnomalyVerificationRow).where(
                AnomalyVerificationRow.report_id.in_([row.report_id for row in anomalies]),
            ).order_by(AnomalyVerificationRow.id)):
                decisions[row.report_id] = {"verdict": row.verdict}
            reports = [{"id": row.report_id, "kind": "anomaly", "summary": row.description,
                        "status": row.status, "class_id": canonical(row.class_id),
                        "run_id": row.reporter_run_id, "feedback": decisions.get(row.report_id)}
                       for row in anomalies
                       if ctx.is_teacher() or row.reporter_user_id == ctx.user_id]
        reports.extend({"id": row.record_id, "kind": "difficulty", "status": row.status,
                        "summary": row.summary, "class_id": canonical(class_id), "run_id": row.training_run_id,
                        "feedback": feedback.get(row.record_id),
                        "escalation_context": row.escalation_context} for row, class_id in difficulties)
        return reports

    def authorized_booking(self, ctx, booking_id):
        with self.ext.Session() as session:
            row = session.scalar(select(BookingRow).where(BookingRow.booking_id == booking_id))
            if row is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND, "预约不存在")
            self.require_class(ctx, row.class_id)
            if not ctx.is_teacher() and row.student_user_id != ctx.user_id:
                raise ContractError(FailCode.FAIL_AUTHZ, "只允许操作自己的预约")
            return row

    def _equipment(self, ctx, equipment_id=None):
        statement = select(EquipmentRow).where(EquipmentRow.class_id.in_(self.confirmed(ctx)))
        if equipment_id:
            statement = statement.where(EquipmentRow.equipment_id == equipment_id)
        with self.ext.Session() as session:
            rows = session.scalars(statement.order_by(EquipmentRow.name)).all()
            return [{"id": row.equipment_id, "name": row.name, "status": row.status,
                     "class_id": row.class_id, "class_key": canonical(row.class_id)} for row in rows]

    def _signed(self, ctx, proposal):
        content = json.dumps([ctx.tenant_id, ctx.user_id, proposal], sort_keys=True,
                             ensure_ascii=False, separators=(",", ":")).encode()
        return hmac.new(self.secret, content, hashlib.sha256).hexdigest()

    def _result(self, row):
        return {"ok": True, "result": asdict(row)}

    def dispatch(self, method, path, query, ctx, body):
        if path.startswith(TEACHER):
            if not ctx.is_teacher():
                raise ContractError(FailCode.FAIL_AUTHZ, "教师权限必需")
            if (method, path) == ("GET", TEACHER):
                return 200, {"ok": True, **self.projects(ctx)}
            if (method, path) == ("POST", TEACHER + "/approve"):
                row = self.authorized_booking(ctx, body.get("booking_id"))
                result = self.ext.booking.approve_booking(ctx, row.booking_id, body.get("decision"))
                return 200, self._result(result)
            if (method, path) == ("POST", TEACHER + "/verify"):
                items = self.reports(ctx, self.confirmed(ctx))
                item = next((row for row in items if row["id"] == body.get("id")), None)
                if item is None:
                    raise ContractError(FailCode.FAIL_NOT_FOUND, "本班上报记录不存在")
                payload = {"class_id": canonical(item["class_id"]), "operation_id": body.get("operation_id"),
                           "verdict": body.get("verdict")}
                if item["kind"] == "anomaly":
                    result = self.ext.anomaly.verify_anomaly(ctx, dict(payload, report_id=item["id"]))
                else:
                    result = self.ext.verification.verify_difficulty(ctx, dict(payload, record_id=item["id"],
                                                                             training_run_id=item["run_id"]))
                return 200, self._result(result)
            return None

        if not path.startswith((STUDENT + "/bookings", STUDENT + "/reports")):
            return None
        if ctx.role != Role.STUDENT:
            raise ContractError(FailCode.FAIL_AUTHZ, "学生权限必需")
        if (method, path) == ("GET", STUDENT + "/bookings"):
            return 200, {"ok": True, **self.projects(ctx, bookings_only=True)}
        if (method, path) == ("GET", STUDENT + "/bookings/equipment"):
            return 200, {"ok": True, "equipment": self._equipment(ctx)}
        if (method, path) in (("GET", STUDENT + "/bookings/availability"), ("POST", STUDENT + "/bookings")):
            data = query if method == "GET" else body
            equipment_id = str(data.get("resource_id") or "")
            equipment = self._equipment(ctx, equipment_id) if equipment_id else []
            if not equipment:
                raise ContractError(FailCode.FAIL_AUTHZ, "设备不在可预约范围")
            if method == "GET":
                result = self.ext.resource_tree.check_availability(ctx, equipment_id, data.get("date", ""),
                                                                   data.get("start", ""), data.get("end", ""))
                return 200, {"ok": True, "available": result["available"], "reason": result.get("reason")}
            claim = self.claim(ctx, body.get("task_version_id"))
            if canonical(claim.class_id) != canonical(equipment[0]["class_id"]):
                raise ContractError(FailCode.FAIL_AUTHZ, "任务和设备须属于同一班")
            if claim.status != "claimed":
                raise ContractError(FailCode.FAIL_BUSINESS_VALIDATION, "只能为进行中的实训任务预约")
            payload = {key: body[key] for key in ("operation_id", "date", "start", "end", "purpose") if key in body}
            try:
                result = self.ext.resource_tree.create_resource_booking(
                    ctx, dict(payload, resource_id=equipment_id),
                    task_version_id=claim.task_version_id, training_run_id=claim.training_run_id)
            except ContractError as exc:
                if (exc.detail or {}).get("reason_code") == "resource_conflict":
                    raise ContractError(exc.fail_code, "设备时段已占用",
                                        detail={"reason_code": "resource_conflict"}) from exc
                raise
            return 200, self._result(result)
        action = OPERATIONS.fullmatch(path)
        if method == "POST" and action:
            booking_id, verb = action.groups()
            row = self.authorized_booking(ctx, booking_id)
            calls = {"start": self.ext.booking.start_training, "finish": self.ext.booking.finish_training,
                     "release": self.ext.booking.release_equipment, "cancel": self.ext.booking.cancel_booking}
            payload = {"booking_id": booking_id,
                       "operation_id": "PRACTICE-" + verb + "-" + booking_id}
            if verb == "start" and row.training_run_id:
                payload["training_run_id"] = row.training_run_id
            return 200, self._result(calls[verb](ctx, payload))

        if (method, path) == ("GET", STUDENT + "/reports"):
            return 200, {"ok": True, "reports": self.reports(ctx, self.confirmed(ctx))}
        if (method, path) == ("POST", STUDENT + "/reports/preview"):
            claim = self.claim(ctx, body.get("task_version_id"))
            self.require_class(ctx, claim.class_id)
            payload = {"reporter_run_id": claim.training_run_id, "description": body.get("description"),
                       "category": body.get("category"), "severity": body.get("severity")}
            proposal = self.ext.anomaly.build_anomaly_proposal(ctx, payload, class_id=canonical(claim.class_id))
            return 200, {"ok": True, "proposal": proposal, "signature": self._signed(ctx, proposal), "writes": 0}
        if (method, path) == ("POST", STUDENT + "/reports/confirm"):
            proposal, signature = body.get("proposal"), body.get("signature")
            if (not isinstance(proposal, dict) or not isinstance(signature, str) or not signature.isascii()
                    or not hmac.compare_digest(signature, self._signed(ctx, proposal))):
                raise ContractError(FailCode.FAIL_AUTHZ, "预览已失效，请重新生成")
            self.require_class(ctx, proposal["class_id"])
            result = self.ext.anomaly.commit_anomaly(ctx, proposal, "CONFIRM")
            return 200, self._result(result)
        return None
