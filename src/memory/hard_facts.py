"""Resolve hard-fact references from the existing business tables, read-only."""

import json

from sqlalchemy import func, select

from src.business.booking_slots import OCCUPYING_STATUSES
from src.business.models import AnomalyReportRow, AnomalyVerificationRow, BookingRow
from src.contracts.class_ids import expand
from src.persistence.models import (
    PublishedTaskRow, TaskClaimRow, TrainingProgressEventRow, TrainingRunRow,
)
from src.tasks.progress import STEP_DONE_EVENT, compute_progress_summary

from .schemas import MemoryScope


class HardFactsReader:
    def __init__(self, core_session_factory, business_session_factory):
        self.core = core_session_factory
        self.business = business_session_factory

    def __call__(self, scope: MemoryScope) -> dict:
        classes = expand(scope.class_id)
        with self.core() as session:
            runs = session.scalars(select(TrainingRunRow).where(
                TrainingRunRow.tenant_id == scope.tenant_id,
                TrainingRunRow.user_id == scope.user_id,
                TrainingRunRow.class_id.in_(classes),
            ).order_by(TrainingRunRow.id.desc())).all()
            current = next((run for run in runs if run.status == "active"), None)
            progress = self._progress(session, scope, classes, current) if current else None
            run_ids = [run.training_run_id for run in runs]

        counts = {"active_booking_count": None, "pending_verification_count": None}
        if self.business is not None:
            counts = self._business_counts(scope, classes, run_ids)
        return {"current_progress": progress, **counts}

    @staticmethod
    def _progress(session, scope, classes, run):
        steps_json = session.scalar(select(PublishedTaskRow.steps_json).where(
            PublishedTaskRow.task_version_id == run.task_version_id,
            PublishedTaskRow.class_id.in_(classes),
            (PublishedTaskRow.tenant_id == scope.tenant_id) | PublishedTaskRow.tenant_id.is_(None),
        ))
        try:
            steps = json.loads(steps_json or "[]")
        except ValueError:
            steps = []
        done = session.scalars(select(TrainingProgressEventRow.step_no).where(
            TrainingProgressEventRow.training_run_id == run.training_run_id,
            TrainingProgressEventRow.task_version_id == run.task_version_id,
            TrainingProgressEventRow.user_id == scope.user_id,
            TrainingProgressEventRow.event == STEP_DONE_EVENT,
        )).all()
        claim_status = session.scalar(select(TaskClaimRow.status).where(
            TaskClaimRow.training_run_id == run.training_run_id,
            TaskClaimRow.task_version_id == run.task_version_id,
            TaskClaimRow.tenant_id == scope.tenant_id,
            TaskClaimRow.user_id == scope.user_id,
            TaskClaimRow.class_id.in_(classes),
        ))
        progress = compute_progress_summary(
            task_version_id=run.task_version_id,
            training_run_id=run.training_run_id,
            claim_status=claim_status or "not_claimed",
            total_steps=len(steps) if isinstance(steps, list) else 0,
            completed_step_nos=done,
        )
        return {key: progress[key] for key in (
            "training_run_id", "task_version_id", "total_steps", "completed_steps", "percent", "submitted",
        )}

    def _business_counts(self, scope, classes, run_ids):
        # The legacy business tables lack tenant_id. A scoped, globally unique
        # run ID proves ownership; class and student IDs alone are insufficient.
        latest_verdict = select(AnomalyVerificationRow.verdict).where(
            AnomalyVerificationRow.report_id == AnomalyReportRow.report_id,
            AnomalyVerificationRow.class_id.in_(classes),
        ).order_by(AnomalyVerificationRow.id.desc()).limit(1).scalar_subquery()
        with self.business() as session:
            active_bookings = session.scalar(select(func.count(BookingRow.id)).where(
                BookingRow.training_run_id.in_(run_ids),
                BookingRow.class_id.in_(classes),
                BookingRow.student_user_id == scope.user_id,
                BookingRow.status.in_(OCCUPYING_STATUSES),
            ))
            pending = session.scalar(select(func.count(AnomalyReportRow.id)).where(
                AnomalyReportRow.reporter_run_id.in_(run_ids),
                AnomalyReportRow.class_id.in_(classes),
                AnomalyReportRow.reporter_user_id == scope.user_id,
                func.coalesce(latest_verdict, "") != "teacher_verified",
            ))
        return {"active_booking_count": active_bookings, "pending_verification_count": pending}
