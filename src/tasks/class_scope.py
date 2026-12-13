"""Evidence for tenant ownership of class-scoped legacy business rows."""
from sqlalchemy import select

from src.contracts.class_ids import canonical
from src.persistence.models import (
    CourseProjectRow, EnrollmentRow, LessonRow, PublishedTaskRow, TaskClaimRow, TrainingRunRow,
)


def class_tenant_evidence(factory):
    owners = {}
    with factory() as session:
        for model in (EnrollmentRow, CourseProjectRow, LessonRow, PublishedTaskRow, TaskClaimRow, TrainingRunRow):
            for class_id, tenant_id in session.execute(select(model.class_id, model.tenant_id).distinct()):
                if class_id and tenant_id:
                    owners.setdefault(canonical(class_id), set()).add(tenant_id)
    return owners
