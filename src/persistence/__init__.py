"""Persistence layer (dual backend: SQLite by default, real PostgreSQL when configured).

Real environment status (updated round 10): a real PostgreSQL 16.9 instance runs on
this host at 127.0.0.1:5433. Set V2_PG_CORE_DSN / V2_PG_BIZ_DSN / V2_PG_CKPT_DSN to use
it; tests/integration then proves the real thing (18 passed). Without those variables
everything here stays on throwaway SQLite and MUST NOT be reported as PostgreSQL evidence.
""";
from .db import Base, make_engine, make_session_factory, init_db
from .models import (
    TrainingRunRow, DifficultyRecordRow, AuditRecordRow,
    PublishedTaskRow, MaterialRefRow, EnrollmentRow,
    CourseGrantRow, MaterialGrantRow, MaterialShareRow,
    TaskClaimRow, TrainingProgressEventRow,
)
from . import learning_models  # register core courseware tables
from .seed import seed_synthetic_p01, seed_material_grants
from .repository import TrainingRepository, RepositoryResult

__all__ = ["Base", "make_engine", "make_session_factory", "init_db",
           "TrainingRunRow", "DifficultyRecordRow", "AuditRecordRow",
           "PublishedTaskRow", "MaterialRefRow", "EnrollmentRow",
           "CourseGrantRow", "MaterialGrantRow", "MaterialShareRow",
           "TaskClaimRow", "TrainingProgressEventRow",
           "seed_synthetic_p01", "seed_material_grants",
           "TrainingRepository", "RepositoryResult"]
