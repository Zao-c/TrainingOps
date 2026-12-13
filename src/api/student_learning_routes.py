"""Student-only learning read API, using the application's trusted session."""
import re

from src.contracts.enums import FailCode
from src.contracts.errors import ContractError
from src.teaching.course_assistant import read_citation
from src.teaching.courseware import read_classroom, save_reading
from src.teaching.student_learning import read_learning

HOME = "/api/student/learning/home"
COURSES = "/api/student/courses"
CLASSROOM = re.compile(r"/api/student/lessons/([A-Za-z0-9_-]{1,64})/learning(/reading)?")


CITATION = re.compile(r"/api/student/lessons/([A-Za-z0-9_-]{1,64})/learning/citations/(CW-[a-f0-9]{32})")


def dispatch_learning(method, pathname, session_factory, ctx, body):
    citation = CITATION.fullmatch(pathname)
    if citation:
        if method != "GET":
            return 405, {"ok": False, "message": "GET required"}
        return 200, {"ok": True, "citation": read_citation(session_factory, ctx, *citation.groups())}
    classroom = CLASSROOM.fullmatch(pathname)
    if classroom:
        lesson_id, reading = classroom.groups()
        if not reading and method == "GET":
            return 200, {"ok": True, **read_classroom(session_factory, ctx, lesson_id)}
        if reading and method == "PUT":
            page, revision, note = body.get("page"), body.get("revision"), body.get("note")
            if (set(body) - {"page", "revision", "note"} or type(page) is not int or page < 1
                    or type(revision) is not int or revision < 0
                    or ("note" in body and (not isinstance(note, str) or len(note) > 2000))):
                raise ContractError(FailCode.FAIL_SCHEMA, "invalid reading update")
            status, result = save_reading(session_factory, ctx, lesson_id, page=page,
                                          revision=revision, note=note)
            return status, {"ok": status == 200, "reading": result}
        return 405, {"ok": False, "message": "method not allowed"}
    if not (pathname in (HOME, COURSES) or pathname.startswith(COURSES + "/")):
        return None
    if method != "GET":
        return 405, {"ok": False, "message": "GET required"}
    if pathname == HOME:
        return 200, {"ok": True, **read_learning(session_factory, ctx)}
    if pathname == COURSES:
        return 200, {"ok": True, "courses": read_learning(session_factory, ctx)["courses"]}
    project_id = pathname[len(COURSES) + 1:]
    if re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", project_id) is None:
        raise ContractError(FailCode.FAIL_SCHEMA, "invalid project_id")
    return 200, {"ok": True, "course": read_learning(session_factory, ctx, project_id)}
