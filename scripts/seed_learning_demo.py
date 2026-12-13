"""Create an isolated synthetic learning demo through lesson and task services."""
import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select
from sqlalchemy.engine import URL

from scripts.courseware_demo import DECKS, SOURCE
from src.auth.seed import SEED_IDENTITIES, SEED_TENANT, seed_test_identities
from src.contracts.class_ids import CANONICAL_IDS
from src.contracts.identity import TrustedContext
from src.contracts.schemas import CreateLessonInput, CreateTaskInput
from src.persistence.db import init_db, make_engine, make_session_factory
from src.persistence.learning_models import CoursewareRow
from src.persistence.models import CourseProjectRow, LessonRow
from src.tasks.claim import ClaimService
from src.tasks.publish import PublishService
from src.teaching.lesson import LessonService

C1, C2 = CANONICAL_IDS
COURSES = (
    (C1, "U-TEACH-A", "ROB-201", "工业机器人操作与编程",
     ("工作站与安全规范", "示教器操作与轨迹编程", "搬运节拍与程序调试")),
    (C1, "U-TEACH-A", "PLC-103", "PLC 与产线控制",
     ("认识数字量输入与输出", "电机启停控制")),
    (C1, "U-TEACH-A", "VIS-202", "机器视觉质检",
     ("工业相机与光源选型", "识别零件与判定缺陷")),
    (C2, "U-TEACH-B", "ROB-202", "机器人离线仿真实训", ("建立仿真工位",)),
)
DEMO_IDENTITIES = SEED_IDENTITIES + (
    ("student_c", "U-STUD-C", "student", C1, "student"),
    ("student_empty", "U-STUD-EMPTY", "student", None, None),
)


def _context(user_id, role, class_id):
    return TrustedContext.from_session(user_id, role, SEED_TENANT, [class_id],
                                       "TRACE-LEARNING-DEMO", "REQ-LEARNING-DEMO")


def seed_learning_demo(factory):
    with factory() as session:
        seed_test_identities(session, identities=DEMO_IDENTITIES)
    lessons, publication, claims = LessonService(factory), PublishService(factory), ClaimService(factory)
    student = _context("U-STUD-A", "student", C1)
    for class_id, teacher_id, course_code, project_title, titles in COURSES:
        teacher = _context(teacher_id, "teacher", class_id)
        for sequence, title in enumerate(titles, start=1):
            with factory() as session:
                lesson_id = session.scalar(select(LessonRow.lesson_id)
                    .join(CourseProjectRow, CourseProjectRow.project_id == LessonRow.project_id)
                    .where(LessonRow.tenant_id == SEED_TENANT, LessonRow.class_id == class_id,
                           CourseProjectRow.course_code == course_code,
                           LessonRow.sequence_no == sequence).order_by(LessonRow.id).limit(1))
            if lesson_id is None:
                lesson_id = lessons.create_lesson(teacher, CreateLessonInput(
                    class_id=class_id, course_code=course_code, project_title=project_title,
                    lesson_title=title, sequence_no=sequence,
                ))["lesson_id"]
            key = "OP-LEARNING-%s-%02d" % (course_code, sequence)
            draft = publication.create_task(teacher, CreateTaskInput(
                class_id=class_id, course_code=course_code, title=title,
                goal="在实训工位完成「%s」并记录检查结果。" % title,
                steps=[{"title": "检查工位", "detail": "按教师指导核对设备与安全状态"},
                       {"title": "完成实训", "detail": "按课次要求执行并记录结果"}],
            ), operation_id=key + "-DRAFT")
            task = publication.publish_task(teacher, draft["task_id"],
                                            operation_id=key + "-PUBLISH", lesson_id=lesson_id)
            if (course_code, sequence) in DECKS:
                pages, materials = DECKS[course_code, sequence]
                with factory() as session:
                    if session.get(CoursewareRow, lesson_id) is None:
                        session.add(CoursewareRow(lesson_id=lesson_id, source=SOURCE,
                                                  pages=pages, materials=materials))
                        session.commit()
            if course_code == "ROB-201" and sequence in (1, 2):
                claims.claim(student, task["task_version_id"])
                if sequence == 1:
                    claims.submit(student, task["task_version_id"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--with-operations", action="store_true",
                        help="also generate the synthetic semester and its business records")
    args = parser.parse_args()
    # 生产判定唯一来自 src/auth/config.py::is_production()：此前手写
    # ("production", "prod") 漏掉 "live"，V2_ENV=live 时仍会注入合成账号。
    from src.auth.config import is_production
    if is_production():
        parser.error("synthetic learning seed is for local demonstration only")
    biz = args.db.with_name(args.db.name + "-bus.db")
    if args.db.exists() or (args.with_operations and biz.exists()):
        parser.error("choose a new database path for the disposable demo")
    args.db.parent.mkdir(parents=True, exist_ok=True)
    if args.with_operations:
        from scripts import generate_semester as semester
        semester.generate(str(args.db), str(biz), semester.DEFAULT_START, semester.DEFAULT_WEEKS,
                          semester.DEFAULT_COURSE, source_mode="semester")
    engine = make_engine(URL.create("sqlite", database=args.db.resolve().as_posix()).render_as_string())
    try:
        init_db(engine)
        seed_learning_demo(make_session_factory(engine))
    finally:
        engine.dispose()
    print("Synthetic learning demo created at", args.db)


if __name__ == "__main__":
    main()
