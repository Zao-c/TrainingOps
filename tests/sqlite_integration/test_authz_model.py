"""Material authorization model (RAG-REAL-AUTHZ-02) - local tests.

What this file proves, and what it does NOT prove
-------------------------------------------------
Proves (SQLite / in-process, deterministic):
  * the three new core tables exist, are mapped, and are reachable through both
    the create_all() bootstrap and the Alembic upgrade path;
  * the Alembic revision adds exactly the three tables and downgrades cleanly;
  * grants are idempotent on their natural key AND on operation_id, and an
    audit row is written only when a grant is actually created;
  * resolve_material_scope() reads SERVER-SIDE identity only, keeps course grants
    and single-document grants strictly apart (least privilege), honours the
    class-id canonical/alias rules, and fails CLOSED in every degenerate case;
  * an unconfigured (empty) grant system is NOT an allow-all: it still yields
    zero hits, and material_scope_provisioned() is observation only.

Does NOT prove: real PostgreSQL behaviour. That is tests/integration/
test_authz_pg.py, which is gated on a DSN and prints NOT PERFORMED when absent.
A green run here MUST NOT be reported as PostgreSQL evidence.
"""
import ast
import os

import pytest
from sqlalchemy import create_engine, inspect, select, func

from src.authz import (
    ALL_CLASSES_SCOPE,
    MATERIAL_SCOPE_CONTRACT_VERSION,
    GrantOutcome,
    MaterialScope,
    empty_scope,
    grant_course,
    grant_material,
    material_scope_provisioned,
    resolve_material_scope,
    share_material,
)
from src.contracts import TrustedContext
from src.persistence import (
    Base,
    CourseGrantRow,
    MaterialGrantRow,
    MaterialShareRow,
    init_db,
    make_engine,
    make_session_factory,
    migrate as MIG,
    seed_material_grants,
    seed_synthetic_p01,
    TrainingRunRow,
)
from src.persistence.models import AuditRecordRow
from src.persistence.seed import (
    GHOST_SHARED_DOC_ID,
    SAMPLE_GRANTED_DOC_ID,
    SAMPLE_SHARED_DOC_ID,
    SYN,
)

AUTHZ_TABLES = {"course_grants", "material_grants", "material_shares"}
BASELINE_TABLES = {"training_runs", "published_tasks", "material_refs",
                   "enrollments", "difficulty_records", "audit_records"}


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------
@pytest.fixture()
def session():
    """A fresh in-memory core DB with the synthetic seed (business + authz)."""
    eng = make_engine("sqlite:///:memory:")
    sf = make_session_factory(eng)
    init_db(eng, seed_synthetic_p01)
    with sf() as s:
        yield s


@pytest.fixture()
def bare_session():
    """Same schema, but NO seed rows at all - used for fail-closed tests."""
    eng = make_engine("sqlite:///:memory:")
    sf = make_session_factory(eng)
    init_db(eng)
    with sf() as s:
        yield s


def _ctx(user, role, class_ids):
    return TrustedContext.from_session(user, role, SYN["tenant"], list(class_ids),
                                       "TRC-AUTHZ", "REQ-AUTHZ")


def _count(s, model):
    return int(s.execute(select(func.count()).select_from(model)).scalar_one())


def _audits(s, action=None):
    stmt = select(AuditRecordRow)
    if action is not None:
        stmt = stmt.where(AuditRecordRow.action == action)
    return s.execute(stmt).scalars().all()


# ---------------------------------------------------------------------------
# 1. schema: tables present through BOTH bootstrap paths
# ---------------------------------------------------------------------------
def test_tables_are_mapped_and_exist_after_create_all(session):
    insp = inspect(session.get_bind())
    names = set(insp.get_table_names())
    assert AUTHZ_TABLES <= names
    # The pre-existing core tables must be untouched by this feature.
    assert BASELINE_TABLES <= names
    assert CourseGrantRow.__tablename__ == "course_grants"
    assert MaterialGrantRow.__tablename__ == "material_grants"
    assert MaterialShareRow.__tablename__ == "material_shares"
    # They live on the SAME core DeclarativeBase (core context only).
    for model in (CourseGrantRow, MaterialGrantRow, MaterialShareRow):
        assert model.metadata is Base.metadata


def test_no_cross_database_foreign_keys():
    """doc_id / course_code are string mirrors - the library DB is separate.

    A FK from the core DB into assets/real/library.db documents is impossible
    (different files/engines), so the schema must not pretend otherwise.
    """
    for model in (CourseGrantRow, MaterialGrantRow, MaterialShareRow):
        assert not model.__table__.foreign_keys, model.__tablename__
        assert not model.__table__.constraints or all(
            c.__class__.__name__ != "ForeignKeyConstraint"
            for c in model.__table__.constraints)


def test_unique_natural_keys_are_declared():
    def uniques(model):
        return {tuple(sorted(c.columns.keys())) for c in model.__table__.constraints
                if c.__class__.__name__ == "UniqueConstraint"}

    assert ("class_id", "course_code") in uniques(CourseGrantRow)
    assert ("class_id", "doc_id") in uniques(MaterialGrantRow)
    assert ("doc_id", "scope") in uniques(MaterialShareRow)


# ---------------------------------------------------------------------------
# 2. migrations: upgrade / downgrade round trip on a throwaway file
# ---------------------------------------------------------------------------
def test_alembic_revision_follows_baseline():
    """authz 迁移必须接在 baseline 之后，且仍留在 core 迁移链里。

    V2-D01 之后链头不再是 3c1f7a4d9b20（新交付包继续往后接 revision），
    所以这里断言的是**不变式**而不是某一个固定 head：
      * 3c1f7a4d9b20 存在，且它的 down_revision 是 baseline；
      * head 是从 baseline 可达的（说明中间没有被切断）。
    把 head 写死会让每个后续交付包都要改这条测试，那才是真正的坏味道。
    """
    hist = MIG.history("core")
    revs = [h["revision"] for h in hist]
    chain = dict((h["revision"], h["down_revision"]) for h in hist)
    assert "3c1f7a4d9b20" in chain
    assert chain["3c1f7a4d9b20"] == "d962b85a378c"
    # head 可达 baseline：从 head 沿 down_revision 走必须走到 None(baseline)
    seen, cur = [], revs[0]
    while cur is not None:
        seen.append(cur)
        cur = chain.get(cur)
    assert "d962b85a378c" in seen


def test_migration_creates_and_drops_the_three_tables(tmp_path):
    url = "sqlite:///" + str(tmp_path / "authz_core.db").replace(os.sep, "/")
    assert MIG.current_revision("core", url) is None

    # upgrade 到当前链头（不写死 revision：后续交付包会继续往后接）。
    assert MIG.upgrade("core", url) == MIG.history("core")[0]["revision"]
    eng = create_engine(url)
    try:
        tables = set(inspect(eng).get_table_names())
    finally:
        eng.dispose()
    assert AUTHZ_TABLES <= tables
    assert BASELINE_TABLES <= tables

    # 回退到 authz 迁移的父 revision（baseline），三张 authz 表必须消失。
    assert MIG.downgrade("core", url, "d962b85a378c") == "d962b85a378c"
    eng = create_engine(url)
    try:
        tables = set(inspect(eng).get_table_names())
    finally:
        eng.dispose()
    assert not (AUTHZ_TABLES & tables)          # dropped
    assert BASELINE_TABLES <= tables            # baseline survives

    # Re-applying after a downgrade must work (deploy rollback scenario).
    assert MIG.upgrade("core", url) == MIG.history("core")[0]["revision"]


def test_migration_and_create_all_produce_the_same_columns(tmp_path):
    """The two bootstrap paths must not drift - Alembic is not decorative."""
    url = "sqlite:///" + str(tmp_path / "cmp.db").replace(os.sep, "/")
    MIG.upgrade("core", url)
    eng = create_engine(url)
    try:
        migrated = {t: {c["name"] for c in inspect(eng).get_columns(t)}
                    for t in AUTHZ_TABLES}
    finally:
        eng.dispose()

    eng2 = make_engine("sqlite:///:memory:")
    init_db(eng2)
    try:
        bootstrapped = {t: {c["name"] for c in inspect(eng2).get_columns(t)}
                        for t in AUTHZ_TABLES}
    finally:
        eng2.dispose()

    assert migrated == bootstrapped


# ---------------------------------------------------------------------------
# 3. grant writes: idempotency, audit coupling, canonical ids
# ---------------------------------------------------------------------------
def test_grant_course_is_idempotent_on_natural_key(bare_session):
    s = bare_session
    first = grant_course(s, "C1-SYN", "ELEC", granted_by="U-SYN-T1",
                         operation_id="OP-C-1")
    assert isinstance(first, GrantOutcome)
    assert first.created is True and first.reason == "created"
    assert first.grant_id.startswith("GRC-")
    s.commit()
    assert _count(s, CourseGrantRow) == 1

    # same natural key, DIFFERENT operation -> duplicate, no new row
    second = grant_course(s, "C1-SYN", "ELEC", granted_by="U-SYN-T1",
                          operation_id="OP-C-2")
    s.commit()
    assert second.created is False and second.reason == "duplicate"
    assert second.grant_id == first.grant_id
    assert _count(s, CourseGrantRow) == 1

    # replay of the FIRST operation -> operation_replay, still no new row
    third = grant_course(s, "C1-SYN", "ELEC", granted_by="U-SYN-T1",
                         operation_id="OP-C-1")
    s.commit()
    assert third.created is False and third.reason == "operation_replay"
    assert _count(s, CourseGrantRow) == 1


def test_audit_row_is_written_only_when_the_grant_is_created(bare_session):
    s = bare_session
    grant_course(s, "C1-SYN", "ELEC", granted_by="U-SYN-T1", operation_id="OP-A-1")
    s.commit()
    audits = _audits(s, "authz.grant_course")
    assert len(audits) == 1
    # Never store the plaintext actor id in the audit log.
    assert audits[0].actor_hash != "U-SYN-T1"
    assert len(audits[0].actor_hash) == 12

    grant_course(s, "C1-SYN", "ELEC", granted_by="U-SYN-T1", operation_id="OP-A-2")
    grant_course(s, "C1-SYN", "ELEC", granted_by="U-SYN-T1", operation_id="OP-A-1")
    s.commit()
    assert len(_audits(s, "authz.grant_course")) == 1  # no audit inflation


def test_grants_store_canonical_class_ids(bare_session):
    """An alias must be normalised on write, so one class never gets two rows."""
    s = bare_session
    grant_course(s, "CLASS-SYN-BUS-1", "ELEC", granted_by="U-SYN-T1",
                 operation_id="OP-ALIAS-1")
    s.commit()
    row = s.execute(select(CourseGrantRow)).scalars().one()
    assert row.class_id == "C1-SYN"

    # granting the same course through the canonical id is the same natural key
    again = grant_course(s, "C1-SYN", "ELEC", granted_by="U-SYN-T1",
                         operation_id="OP-ALIAS-2")
    s.commit()
    assert again.reason == "duplicate"
    assert _count(s, CourseGrantRow) == 1


def test_grant_writes_do_not_commit_on_their_own(bare_session):
    """The caller owns the transaction - a grant must be undoable."""
    s = bare_session
    grant_course(s, "C1-SYN", "ELEC", granted_by="U-SYN-T1", operation_id="OP-RB-1")
    s.rollback()
    assert _count(s, CourseGrantRow) == 0
    assert _count(s, AuditRecordRow) == 0


def test_grant_rejects_empty_arguments(bare_session):
    with pytest.raises(ValueError):
        grant_course(bare_session, "C1-SYN", "", granted_by="U-SYN-T1",
                     operation_id="OP-V-1")
    with pytest.raises(ValueError):
        grant_course(bare_session, "", "ELEC", granted_by="U-SYN-T1",
                     operation_id="OP-V-2")
    with pytest.raises(ValueError):
        grant_material(bare_session, "C2-SYN", "doc_x", "ROB-OP",
                       granted_by="", operation_id="OP-V-3")
    with pytest.raises(ValueError):
        share_material(bare_session, "doc_x", granted_by="U-SYN-T1",
                       operation_id="OP-V-4", scope="some_class")


# ---------------------------------------------------------------------------
# 4. least privilege: a document grant never becomes a course grant
# ---------------------------------------------------------------------------
def test_material_grant_never_promotes_the_whole_course(bare_session):
    s = bare_session
    grant_material(s, "C2-SYN", "doc_real_001", "ROB-OP",
                   granted_by="U-SYN-T1", operation_id="OP-DOC-1")
    grant_material(s, "C2-SYN", "doc_real_002", "ROB-OP",
                   granted_by="U-SYN-T1", operation_id="OP-DOC-2")
    s.commit()

    scope = resolve_material_scope(s, _ctx(SYN["student_b"], "student", ["C2-SYN"]))
    # The class may read exactly the two documents ...
    assert scope.doc_ids == ("doc_real_001", "doc_real_002")
    # ... and NOT the whole ROB-OP course, even though both rows carry it.
    assert scope.course_codes == ()
    assert scope.empty is False
    assert scope.admits_doc("doc_real_001") is True
    assert scope.admits_doc("doc_other", course_code="ROB-OP") is False


def test_share_is_all_classes_and_only_for_known_scope(bare_session):
    s = bare_session
    grant_course(s, "C1-SYN", "ELEC", granted_by="U-SYN-T1", operation_id="OP-S-1")
    share_material(s, "doc_shared_1", granted_by="U-SYN-T1", operation_id="OP-S-2")
    s.commit()

    # A share is visible to a class with NO other grant at all.
    c2 = resolve_material_scope(s, _ctx(SYN["student_b"], "student", ["C2-SYN"]))
    assert c2.shared_doc_ids == ("doc_shared_1",)
    assert c2.course_codes == ()
    assert c2.empty is False
    assert c2.admits_doc("doc_shared_1") is True

    # Sharing a document never grants its course.
    assert c2.admits_doc("doc_shared_1", course_code="ANY") is True
    assert c2.admits_doc("doc_not_shared", course_code="ELEC") is False


# ---------------------------------------------------------------------------
# 5. resolver: server-side identity only, canonical + alias rules
# ---------------------------------------------------------------------------
def test_resolver_uses_only_the_server_side_context(session):
    c1 = resolve_material_scope(session, _ctx(SYN["student_a"], "student", ["C1-SYN"]))
    c2 = resolve_material_scope(session, _ctx(SYN["student_b"], "student", ["C2-SYN"]))
    assert c1.class_ids == ("C1-SYN",)
    assert c2.class_ids == ("C2-SYN",)
    assert "ELEC" in c1.course_codes and "ELEC" not in c2.course_codes
    assert "ROB-OP" in c2.course_codes and "ROB-OP" not in c1.course_codes


def test_resolver_accepts_legacy_class_alias(bare_session):
    """Rows written before the alias unification still match, without widening."""
    s = bare_session
    s.add(CourseGrantRow(class_id="CLASS-SYN-BUS-1", course_code="LEGACY-COURSE",
                         grant_id="GRC-LEGACY", operation_id="OP-LEGACY",
                         granted_by="U-SYN-T1", granted_at="2026-11-09 00:00:00+0000",
                         note="", created_at="2026-11-09 00:00:00+0000"))
    s.commit()
    scope = resolve_material_scope(s, _ctx(SYN["student_a"], "student", ["C1-SYN"]))
    assert scope.course_codes == ("LEGACY-COURSE",)
    # The alias of ANOTHER class must not leak in.
    other = resolve_material_scope(s, _ctx(SYN["student_b"], "student", ["C2-SYN"]))
    assert "LEGACY-COURSE" not in other.course_codes


def test_resolver_multi_class_scope_unions_grants(bare_session):
    s = bare_session
    grant_course(s, "C1-SYN", "ELEC", granted_by="U-SYN-T1", operation_id="OP-M-1")
    grant_course(s, "C2-SYN", "ROB-OP", granted_by="U-SYN-T1", operation_id="OP-M-2")
    s.commit()
    scope = resolve_material_scope(s, _ctx("U-SYN-T1", "teacher",
                                           ["C1-SYN", "C2-SYN"]))
    assert scope.class_ids == ("C1-SYN", "C2-SYN")
    assert set(scope.course_codes) == {"ELEC", "ROB-OP"}


def test_resolver_deduplicates_repeated_class_ids(bare_session):
    s = bare_session
    grant_course(s, "C1-SYN", "ELEC", granted_by="U-SYN-T1", operation_id="OP-D-1")
    s.commit()
    scope = resolve_material_scope(
        s, _ctx("U-SYN-A", "student", ["C1-SYN", "C1-SYN", "CLASS-SYN-BUS-1"]))
    assert scope.class_ids == ("C1-SYN",)
    assert scope.course_codes == ("ELEC",)


# ---------------------------------------------------------------------------
# 6. fail closed: every degenerate case yields ZERO hits, never "all"
# ---------------------------------------------------------------------------
def test_no_grant_at_all_is_empty_even_on_a_provisioned_database(bare_session):
    """SAFE != authorised: C1 has grants, but a class with none gets NOTHING.

    Deliberately uses a bare database plus a single course grant (no share), so
    the only thing that could make the stranger non-empty is the dangerous
    fallback "the table is configured, therefore show everything".
    """
    s = bare_session
    grant_course(s, "C1-SYN", "ELEC", granted_by="U-SYN-T1", operation_id="OP-NG-1")
    s.commit()
    # The subsystem as a whole IS provisioned ...
    assert material_scope_provisioned(s) is True

    stranger = _ctx("U-UNKNOWN", "student", ["C9-NOSUCH"])
    scope = resolve_material_scope(s, stranger)
    assert scope.empty is True
    assert bool(scope) is False
    assert scope.course_codes == () and scope.doc_ids == ()
    # The class that DOES hold the grant is unaffected.
    assert resolve_material_scope(
        s, _ctx(SYN["student_a"], "student", ["C1-SYN"])).course_codes == ("ELEC",)


def test_empty_grant_tables_do_not_mean_allow_all(bare_session):
    s = bare_session
    assert material_scope_provisioned(s) is False   # observation
    scope = resolve_material_scope(s, _ctx(SYN["student_a"], "student", ["C1-SYN"]))
    # The dangerous fallback would be empty=False with no filter.
    assert scope.empty is True
    assert bool(scope) is False
    assert scope.course_codes == () and scope.doc_ids == () and scope.shared_doc_ids == ()
    assert scope.admits_doc("anything", course_code="ELEC") is False


def test_resolver_fails_closed_on_missing_context_or_session(session):
    assert resolve_material_scope(session, None).empty is True
    assert resolve_material_scope(None, _ctx("U-SYN-A", "student", ["C1-SYN"])).empty is True
    assert resolve_material_scope(None, None).empty is True


def test_resolver_fails_closed_without_class_scope(session):
    empty_ctx = _ctx("U-SYN-A", "student", [])
    scope = resolve_material_scope(session, empty_ctx)
    assert scope.empty is True
    assert scope.course_codes == ()


def test_resolver_fails_closed_when_the_tables_are_missing(tmp_path):
    """An un-migrated (pre-round-12) database must deny, not crash."""
    url = "sqlite:///" + str(tmp_path / "old.db").replace(os.sep, "/")
    MIG.upgrade("core", url, "d962b85a378c")          # baseline only, no authz tables
    eng = make_engine(url)
    sf = make_session_factory(eng)
    try:
        with sf() as s:
            scope = resolve_material_scope(
                s, _ctx(SYN["student_a"], "student", ["C1-SYN"]))
            assert scope.empty is True           # no exception raised
            assert material_scope_provisioned(s) is False
    finally:
        eng.dispose()


def test_missing_broken_context_object_is_still_empty(session):
    class Broken:
        class_scope_ids = None

    assert resolve_material_scope(session, Broken()).empty is True


# ---------------------------------------------------------------------------
# 7. the value object itself
# ---------------------------------------------------------------------------
def test_scope_contract_version_is_stable():
    assert MATERIAL_SCOPE_CONTRACT_VERSION == "material-scope-v1"
    assert MaterialScope(course_codes=["X"]).contract_version == MATERIAL_SCOPE_CONTRACT_VERSION
    assert ALL_CLASSES_SCOPE == "all_classes"


def test_scope_normalises_inputs_and_derives_empty():
    s = MaterialScope(class_ids=["C1-SYN", "C1-SYN", ""],
                      course_codes=["ELEC", None, "ELEC"])
    assert s.class_ids == ("C1-SYN",)
    assert s.course_codes == ("ELEC",)
    assert s.empty is False
    assert bool(s) is True
    assert MaterialScope().empty is True            # nothing granted => empty


def test_scope_empty_is_sticky_and_cannot_be_bypassed():
    s = MaterialScope(course_codes=["ELEC"], empty=True)
    assert s.empty is True
    assert bool(s) is False
    assert s.admits_doc("doc_x", course_code="ELEC") is False


def test_scope_to_dict_shape_is_the_public_contract():
    d = MaterialScope(class_ids=["C1-SYN"], course_codes=["ELEC"]).to_dict()
    assert set(d) == {"contract_version", "class_ids", "course_codes",
                      "doc_ids", "shared_doc_ids", "empty"}
    assert d["class_ids"] == ["C1-SYN"]
    assert d["empty"] is False
    assert empty_scope().to_dict()["empty"] is True


def test_scope_granted_doc_ids_unions_both_sources():
    s = MaterialScope(doc_ids=["d2", "d1"], shared_doc_ids=["d1", "d3"])
    assert set(s.granted_doc_ids) == {"d1", "d2", "d3"}


# ---------------------------------------------------------------------------
# 8. seed: the demo grants, idempotent, and ghost ids invent nothing
# ---------------------------------------------------------------------------
def test_seed_grants_land_the_documented_demo_permissions(session):
    c1 = resolve_material_scope(session, _ctx(SYN["student_a"], "student", ["C1-SYN"]))
    c2 = resolve_material_scope(session, _ctx(SYN["student_b"], "student", ["C2-SYN"]))

    assert set(c1.course_codes) == {"ELEC", "ROB-OFL", "RAG-V1", "PLAN-918"}
    assert set(c2.course_codes) == {"ROB-OP"}
    # C2 gets ONE document, not the course (least privilege).
    assert c2.doc_ids == (SAMPLE_GRANTED_DOC_ID,)
    assert set(c1.doc_ids) == set()
    # Both classes see the explicit public shares.
    assert SAMPLE_SHARED_DOC_ID in c1.shared_doc_ids
    assert SAMPLE_SHARED_DOC_ID in c2.shared_doc_ids
    assert material_scope_provisioned(session) is True


def test_seed_grants_write_no_audit_rows(session):
    """Seeding is a fixture load, NOT a business operation.

    Baseline suites assert exact audit_records counts (test_persistence.py:82,
    test_write_routing.py:216 expect 1 after one recorded operation), so the
    demo grants must not add audit traffic. Real API writes still audit - see
    test_default_grant_write_still_audits below.
    """
    s = session
    assert _count(s, CourseGrantRow) == 5
    assert _count(s, MaterialGrantRow) == 1
    assert _count(s, MaterialShareRow) == 2
    assert _count(s, AuditRecordRow) == 0
    assert _audits(s, "authz.grant_course") == []
    assert _audits(s, "authz.grant_material") == []
    assert _audits(s, "authz.share_material") == []


def test_default_grant_write_still_audits(bare_session):
    """The default (audit=True) keeps the operator trail for real callers."""
    s = bare_session
    grant_course(s, "C1-SYN", "ELEC", granted_by="U-SYN-T1", operation_id="OP-AUD-1")
    s.commit()
    assert _count(s, AuditRecordRow) == 1
    assert _count(s, CourseGrantRow) == 1

    # Explicit opt-out suppresses only the audit row, never the grant row.
    grant_course(s, "C1-SYN", "ROB-OFL", granted_by="U-SYN-T1",
                 operation_id="OP-AUD-2", audit=False)
    s.commit()
    assert _count(s, CourseGrantRow) == 2
    assert _count(s, AuditRecordRow) == 1


def test_seed_material_grants_is_idempotent(session):
    before = (_count(session, CourseGrantRow), _count(session, MaterialGrantRow),
              _count(session, MaterialShareRow), _count(session, AuditRecordRow))
    summary = seed_material_grants(session)
    session.commit()
    after = (_count(session, CourseGrantRow), _count(session, MaterialGrantRow),
             _count(session, MaterialShareRow), _count(session, AuditRecordRow))
    assert before == after
    assert summary["created"] == 0
    assert summary["skipped"] == len(summary["classes"][SYN["class_1"]]) + \
        len(summary["classes"][SYN["class_2"]]) + \
        len(summary["material_doc_ids"][SYN["class_2"]]) + \
        len(summary["shared_doc_ids"])


def test_seed_is_idempotent_even_when_applied_twice_from_scratch(bare_session):
    first = seed_material_grants(bare_session)
    bare_session.commit()
    assert first["created"] == 8  # 5 course + 1 document + 2 shares
    rows = (_count(bare_session, CourseGrantRow),
            _count(bare_session, MaterialGrantRow),
            _count(bare_session, MaterialShareRow))
    second = seed_material_grants(bare_session)
    bare_session.commit()
    assert second["created"] == 0
    assert rows == (_count(bare_session, CourseGrantRow),
                    _count(bare_session, MaterialGrantRow),
                    _count(bare_session, MaterialShareRow))


def test_ghost_doc_id_grants_a_scope_entry_but_no_document(session):
    """A shared id that has no document row must not become a hit anywhere.

    The core DB deliberately holds no copy of the library: the ghost id can only
    ever be an id in the scope, and any join against the real library finds
    nothing. This test pins the *scope* side of that guarantee.
    """
    c1 = resolve_material_scope(session, _ctx(SYN["student_a"], "student", ["C1-SYN"]))
    assert GHOST_SHARED_DOC_ID in c1.shared_doc_ids
    # Nothing in the core schema can turn that id into a document.
    insp = inspect(session.get_bind())
    assert "documents" not in set(insp.get_table_names())


def test_seed_reseeding_keeps_business_rows_intact(session):
    """F07 restart guarantee: re-running the seed must not duplicate anything."""
    runs = _count(session, TrainingRunRow)
    seed_synthetic_p01(session)
    session.commit()
    assert _count(session, TrainingRunRow) == runs == 2


# ---------------------------------------------------------------------------
# 9. layering: src.authz must not depend on retrieval / HTTP layers
# ---------------------------------------------------------------------------
def test_authz_package_does_not_import_upper_layers():
    """One-way dependency: authz -> contracts/persistence, never rag/library/api."""
    import src.authz as pkg

    forbidden = ("src.rag", "src.library", "src.api", "src.agent")
    root = os.path.dirname(os.path.abspath(pkg.__file__))
    for name in sorted(os.listdir(root)):
        if not name.endswith(".py"):
            continue
        with open(os.path.join(root, name), "r", encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
        for node in ast.walk(tree):
            mods = []
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                mods = [node.module]
            for mod in mods:
                assert not mod.startswith(forbidden), (name, mod)