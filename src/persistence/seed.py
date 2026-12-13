"""SYN-P01-v0.1: fully synthetic, authorised-for-local-test data.

NO real teaching material, student info or credentials are used. See
docs/specs/phase-01-slice-0-verification.md §4 for the sample design.
"""
import json
import logging
import os

from ..contracts.class_ids import CANONICAL_IDS
from . import target as TGT
from .models import (
    TrainingRunRow, PublishedTaskRow, MaterialRefRow, EnrollmentRow,
    CourseGrantRow, MaterialGrantRow, MaterialShareRow,
)

log = logging.getLogger(__name__)

#: Explicit switch for the demo authorization seed on a production backend.
#:   unset  -> SQLite: seed (demo/test/local); PostgreSQL: DO NOT seed
#:   "1"    -> seed even on PostgreSQL (only when a demo dataset is wanted)
#:   "0"    -> never seed, on any backend
AUTHZ_SEED_ENV = "V2_AUTHZ_SEED"

#: Machine-readable reason recorded when a production backend refuses to seed.
REASON_DEMO_SEED_SKIPPED = "demo_seed_skipped_production_backend"

# Round-10 / A3: 班级编号只有一个权威来源（src/contracts/class_ids.py）。
# 这里从 CANONICAL_IDS 派生，不再写字面量；否则改名时两处会再次漂移。
_CLASS_1, _CLASS_2 = CANONICAL_IDS[0], CANONICAL_IDS[1]

SYN = {
    "tenant": "TEN-SYN",
    "class_1": _CLASS_1,
    "class_2": _CLASS_2,
    "student_a": "U-SYN-A",
    "student_b": "U-SYN-B",
    "teacher": "U-SYN-T1",
    "published_task": "PT-SYN-001",
    "published_task_id": "PT-SYN-001",
    "task_version": "TV-SYN-001",
    "run_a": "TR-SYN-A",
    "run_b": "TR-SYN-B",
}


def seed_synthetic_p01(session) -> None:
    """Idempotent seed: safe to call on every application start, including a
    restart over an existing SQLite file (F07 HTTP-restart test). The business
    rows must NOT be duplicated and the Checkpoint must not be disturbed.

    RAG-REAL-AUTHZ-02: the material authorisation rows are seeded FIRST, before
    the "run_a already exists" early return. A database created by an earlier
    version already holds run_a, so an early return would leave it permanently
    without grants and every retrieval would (correctly) fail closed. The grant
    seed is idempotent on its own natural keys, so calling it on every start adds
    no rows and keeps the F07 restart guarantee intact.
    """
    from sqlalchemy import select
    seed_material_grants(session)
    already = session.execute(
        select(TrainingRunRow).where(
            TrainingRunRow.training_run_id == SYN["run_a"])).first()
    if already is not None:
        return
    t = SYN["tenant"]
    c1, c2 = SYN["class_1"], SYN["class_2"]
    session.add_all([
        EnrollmentRow(user_id=SYN["student_a"], class_id=c1, role="student", tenant_id=t),
        EnrollmentRow(user_id=SYN["student_b"], class_id=c2, role="student", tenant_id=t),
        EnrollmentRow(user_id=SYN["teacher"], class_id=c1, role="teacher", tenant_id=t),
        PublishedTaskRow(
            task_version_id=SYN["task_version"], published_task_id=SYN["published_task"],
            class_id=c1, goal="完成工业机器人离线编程的第二步轨迹规划练习",
            # V2-D01: 种子里这一行本来就是「已发布」——加显式状态是为了让
            # 学生任务列表的 status='published' 过滤不会把演示任务藏起来。
            task_id="TASK-SYN-001", title="离线编程第二步：轨迹规划",
            course_code="ROB-OFL", requirements="在仿真软件中完成路径绘制并导出程序",
            deadline="", status="published", created_by=SYN["teacher"],
            tenant_id=t, created_at="2026-11-01T00:00:00+00:00",
            published_at="2026-11-01T00:00:00+00:00",
            steps_json=json.dumps([
                {"step_no": 1, "title": "读取任务书", "detail": "确认工件坐标系"},
                {"step_no": 2, "title": "轨迹规划", "detail": "在仿真软件中绘制路径"},
                {"step_no": 3, "title": "提交结果", "detail": "导出程序并保存"},
            ], ensure_ascii=False),
            material_refs_json=json.dumps(["EV-SYN-001", "EV-SYN-002"], ensure_ascii=False),
            version=1),
        MaterialRefRow(evidence_id="EV-SYN-001", task_version_id=SYN["task_version"],
                       file_version="v1", locator="synthetic/lesson_step2.md#sec2",
                       summary="合成资料：轨迹规划的定义与常见错误", authorized=1),
        MaterialRefRow(evidence_id="EV-SYN-002", task_version_id=SYN["task_version"],
                       file_version="v1", locator="synthetic/lesson_step2.md#sec3",
                       summary="合成资料：仿真软件中绘制路径的操作要点", authorized=1),
        # A deliberately unauthorised ref for another (wrong) task version.
        MaterialRefRow(evidence_id="EV-SYN-WRONG", task_version_id="TV-SYN-OTHER-CLASS",
                       file_version="v1", locator="synthetic/other_class.md",
                       summary="合成资料：错误课次，禁止被当前课次命中", authorized=1),
        TrainingRunRow(training_run_id=SYN["run_a"], user_id=SYN["student_a"],
                       tenant_id=t, class_id=c1, published_task_id=SYN["published_task"],
                       task_version_id=SYN["task_version"], status="active"),
        TrainingRunRow(training_run_id=SYN["run_b"], user_id=SYN["student_b"],
                       tenant_id=t, class_id=c2, published_task_id="PT-SYN-OTHER",
                       task_version_id="TV-SYN-OTHER-CLASS", status="active"),
    ])


# ---------------------------------------------------------------------------
# Course material authorization seed (RAG-REAL-AUTHZ-02).
#
# WHY A SEPARATE FUNCTION
#   * the grant rows are idempotent on their natural keys (UNIQUE + check-before-
#     insert in src/authz/grants.py), so this can run on every application start,
#     on an existing file, and after a partial run;
#   * seed_synthetic_p01() calls it FIRST, before its own "run_a already exists"
#     early return. That ordering matters: a pre-round-12 SQLite file (created by
#     create_all, already holding run_a) would otherwise return early and never
#     acquire authorization rows, and every retrieval assertion would then fail
#     closed. Re-seeding is a no-op for the business rows, so the F07 restart
#     guarantee is untouched.
#
# The operation_ids below are FIXED constants (not random): re-running the seed is
# the same business operation, which is exactly what operation_id is for.
# ---------------------------------------------------------------------------

#: Real course codes of the teaching library (assets/real/library.db).
COURSE_ELEC = "ELEC"          # 电子技术
COURSE_ROB_OFL = "ROB-OFL"    # 工业机器人离线编程
COURSE_ROB_OP = "ROB-OP"      # 工业机器人操作与编程
COURSE_RAG_V1 = "RAG-V1"      # Rag class（V1 助教语料）
COURSE_PLAN_918 = "PLAN-918"  # 918 制教学计划表及教案

#: A real SAFE+indexed document of ROB-OP, granted to C2-SYN as ONE document.
#: It exists to prove the least-privilege rule: a single-document grant must never
#: promote the whole ROB-OP course into MaterialScope.course_codes.
SAMPLE_GRANTED_DOC_ID = "doc_4c9041c572140bdc"

#: A real SAFE+indexed ELEC document explicitly shared with every class. Before
#: the share is written C2-SYN cannot see it; after the share it can - that is the
#: "legal public material is shared only when explicitly authorised" evidence.
SAMPLE_SHARED_DOC_ID = "doc_df530d4ea4f229c3"

#: Deliberately NOT present in assets/real/library.db. Kept so that a resolver
#: returning shared_doc_ids containing a doc that has no document row proves the
#: scope value object never invents hits: the id is in the scope, yet retrieval
#: returns nothing because there is no such document.
GHOST_SHARED_DOC_ID = "doc_public_sample_001"

_SEED_GRANTS = (
    # (class_id, course_code, operation_id, note)
    (_CLASS_1, COURSE_ELEC, "OP-GRANT-C1-ELEC", "C1-SYN 授权课程：电子技术"),
    (_CLASS_1, COURSE_ROB_OFL, "OP-GRANT-C1-ROB-OFL",
     "C1-SYN 授权课程：工业机器人离线编程"),
    (_CLASS_1, COURSE_RAG_V1, "OP-GRANT-C1-RAG-V1", "C1-SYN 授权课程：Rag class"),
    (_CLASS_1, COURSE_PLAN_918, "OP-GRANT-C1-PLAN-918",
     "C1-SYN 授权课程：918 制教学计划表及教案"),
    (_CLASS_2, COURSE_ROB_OP, "OP-GRANT-C2-ROB-OP",
     "C2-SYN 授权课程：工业机器人操作与编程"),
)

_SEED_MATERIAL_GRANTS = (
    # (class_id, doc_id, course_code, operation_id, note)
    (_CLASS_2, SAMPLE_GRANTED_DOC_ID, COURSE_ROB_OP, "OP-GRANT-C2-DOC-ROBOP-1",
     "C2-SYN 单文档授权：ROB-OP 一份 SAFE 文档（course_code 仅作审计镜像）"),
)

_SEED_SHARES = (
    # (doc_id, operation_id, note)
    (SAMPLE_SHARED_DOC_ID, "OP-SHARE-PUBLIC-ELEC-001",
     "公共共享：电子技术第 1 周教师讲稿（真实 SAFE 文档）"),
    (GHOST_SHARED_DOC_ID, "OP-SHARE-PUBLIC-GHOST-001",
     "公共共享样例：id 存在但真实库无此文档行 → 作用域含该 id 但检索不会命中"),
)


def _seed_switch() -> str:
    """Raw V2_AUTHZ_SEED value, normalised: '', '0' or '1'.

    Empty string counts as unset (the Windows \`set VAR=\` foot-gun), the same
    rule src/persistence/target.py applies to the DSN variables.
    """
    v = (os.environ.get(AUTHZ_SEED_ENV) or "").strip()
    if v in ("0", "1"):
        return v
    return ""


def demo_seed_allowed(session) -> bool:
    """May this process load the DEMO authorization fixture?

    Business problem this solves
    ----------------------------
    \`seed_synthetic_p01()\` used to call \`seed_material_grants()\`
    unconditionally. On a demonstration SQLite file that is exactly right: 312
    existing assertions depend on those five course grants, one document grant
    and two shares. On a PRODUCTION PostgreSQL core database it is wrong: it
    would silently manufacture real-looking permissions out of a demo fixture,
    i.e. the deployment would appear configured while nobody ever authorised
    anything.

    Decision (contract §6.1), in this exact order:
      1. V2_AUTHZ_SEED=0                     -> NEVER seed (any backend).
      2. backend is PostgreSQL, switch unset -> DO NOT seed (log a warning).
      3. V2_AUTHZ_SEED=1                     -> seed (explicit operator intent).
      4. backend is SQLite                   -> seed (demo/test/local, old
                                                behaviour, no test changes).

    The backend comes from the LIVE session bind when there is one (ground
    truth), falling back to the single resolver in src/persistence/target.py.
    It is never inferred from a path string or a guess.

    Crucially: skipping the seed grants NOTHING and takes NOTHING away. The
    authorization subsystem stays "not provisioned", every scope resolves to
    empty and retrieval returns zero hits - fail closed. The skip is reported
    through logging.warning + authz_startup_warning(), never by widening.
    """
    switch = _seed_switch()
    if switch == "0":
        log.warning("authz demo seed skipped: reason=%s detail=%s=0",
                    REASON_DEMO_SEED_SKIPPED, AUTHZ_SEED_ENV)
        return False
    if switch == "1":
        return True

    backend = TGT.backend_of(session) or TGT.core_backend()
    if backend == "postgresql":
        log.warning("authz demo seed skipped: reason=%s backend=%s "
                    "hint=set %s=1 for a demo dataset; unpopulated grants "
                    "fail closed (zero hits), never open",
                    REASON_DEMO_SEED_SKIPPED, backend, AUTHZ_SEED_ENV)
        return False
    return True


def seed_material_grants(session, *, granted_by: str = "SEED-SYSTEM") -> dict:
    """Idempotent seed of the class -> course -> document authorization model.

    C1-SYN -> ELEC, ROB-OFL, RAG-V1, PLAN-918  (whole courses)
    C2-SYN -> ROB-OP                            (whole course)
    C2-SYN -> one ROB-OP document               (single document, no promotion)
    plus two explicit all-class shares (one real ELEC doc, one ghost id).

    Demo grants are fixtures, NOT business operations, so every call passes
    audit=False: seeding must never inflate the operator audit trail (baseline
    suites assert exact audit_records counts). Real API/ops callers keep the
    default audit=True.

    Returns a summary with created/skipped counts - useful for logs and to prove
    idempotency in tests without re-querying.
    """
    from ..authz import grant_course, grant_material, share_material

    # Production safety gate (§6.1). Enforced HERE, in the one function that
    # writes demo grants, so no call path (app start, script, test) can load the
    # demo fixture onto a production backend by forgetting to check first.
    if not demo_seed_allowed(session):
        # Empty authorization, deliberately: zero grants = zero hits everywhere.
        return {"created": 0, "skipped": 0, "seeded": False,
                "reason": REASON_DEMO_SEED_SKIPPED,
                "classes": {}, "material_doc_ids": {}, "shared_doc_ids": []}

    created = 0
    skipped = 0

    def _tally(outcome) -> None:
        nonlocal created, skipped
        created += 1 if outcome.created else 0
        skipped += 0 if outcome.created else 1

    for class_id, course_code, op, note in _SEED_GRANTS:
        _tally(grant_course(session, class_id, course_code, granted_by=granted_by,
                            operation_id=op, note=note, audit=False))
    for class_id, doc_id, course_code, op, note in _SEED_MATERIAL_GRANTS:
        _tally(grant_material(session, class_id, doc_id, course_code,
                              granted_by=granted_by, operation_id=op, note=note,
                              audit=False))
    for doc_id, op, note in _SEED_SHARES:
        _tally(share_material(session, doc_id, granted_by=granted_by,
                              operation_id=op, note=note, audit=False))

    return {"created": created, "skipped": skipped, "seeded": True,
            "reason": "",
            "classes": {_CLASS_1: [COURSE_ELEC, COURSE_ROB_OFL, COURSE_RAG_V1,
                                   COURSE_PLAN_918],
                        _CLASS_2: [COURSE_ROB_OP]},
            "material_doc_ids": {_CLASS_2: [SAMPLE_GRANTED_DOC_ID]},
            "shared_doc_ids": [SAMPLE_SHARED_DOC_ID, GHOST_SHARED_DOC_ID]}