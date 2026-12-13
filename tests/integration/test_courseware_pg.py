"""Run against two disposable PostgreSQL databases configured by the caller."""
import os

import pytest
from sqlalchemy import select, text

from scripts.seed_learning_demo import seed_learning_demo
from src.contracts.identity import TrustedContext
from src.persistence import make_engine, make_session_factory
from src.persistence.learning_models import CoursewareRow, ReadingRow
from src.persistence.migrate import current_revision, upgrade
from src.persistence.models import CourseProjectRow, LessonRow
from src.teaching.courseware import read_classroom, save_reading


PG_FRESH = os.getenv("TRAININGOPS_COURSEWARE_PG_FRESH")
PG_UPGRADE = os.getenv("TRAININGOPS_COURSEWARE_PG_UPGRADE")
pytestmark = pytest.mark.skipif(not (PG_FRESH and PG_UPGRADE), reason="two disposable PostgreSQL DSNs required")


@pytest.mark.parametrize("existing", [False, True], ids=["empty-db", "previous-core-head"])
def test_postgres_courseware_migration_and_resume(existing):
    url = PG_UPGRADE if existing else PG_FRESH
    engine = make_engine(url)
    try:
        assert engine.dialect.name == "postgresql"
        assert current_revision("core", url) is None, "use a newly created disposable database"
        if existing:
            assert upgrade("core", url, "c8f1a3e60b72") == "c8f1a3e60b72"
            with engine.begin() as connection:
                connection.execute(text("insert into enrollments(user_id,class_id,role,tenant_id)"
                                        " values ('existing','class','student','tenant')"))
        assert upgrade("core", url) == "b2d6e71fa430"
        factory = make_session_factory(engine)
        seed_learning_demo(factory)
        with factory() as session:
            if existing:
                assert session.scalar(text("select user_id from enrollments where user_id='existing'")) == "existing"
            lesson_id = session.scalar(select(LessonRow.lesson_id)
                .join(CourseProjectRow, CourseProjectRow.project_id == LessonRow.project_id)
                .where(CourseProjectRow.course_code == "ROB-201", LessonRow.sequence_no == 1))
            assert len(session.get(CoursewareRow, lesson_id).pages) == 3
        ctx = TrustedContext.from_session("U-STUD-A", "student", "TEN-SYN", ["C1-SYN"], "pg", "pg")
        assert save_reading(factory, ctx, lesson_id, page=2, revision=0, note="PG round trip")[0] == 200
        assert save_reading(factory, ctx, lesson_id, page=3, revision=0)[0] == 409
        assert read_classroom(factory, ctx, lesson_id)["reading"]["notes"] == {"2": "PG round trip"}
        with factory() as session:
            assert session.get(ReadingRow, ("TEN-SYN", "U-STUD-A", lesson_id)).page == 2
    finally:
        engine.dispose()
