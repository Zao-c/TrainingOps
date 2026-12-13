"""Formal authorization-management service (RAG-AUTHZ-HARDEN-03 §2).

What this file proves (SQLite / in-process, deterministic)
----------------------------------------------------------
  * internal.py: InternalSystemScope is explicit, auditable (non-empty reason),
    never empty, never a MaterialScope, and renders as "no filter" for offline
    tooling - the ONE sanctioned alternative to the now-fail-closed None;
  * grants.py revoke_*: natural-key deletion only (a single-document revoke can
    never cascade into a whole course), idempotent on both repeat and
    operation_id replay, and the audit row is written only for a real change;
  * admin.py: role matrix (admin any class / teacher own class / student never),
    idempotent grant+revoke with no duplicated audit rows, operation_id replay
    returning the FIRST result, missing PARAM refusals, DOC_NOT_FOUND and
    COURSE_UNKNOWN refusals that write NO row and NO audit;
  * seed safety (§6.1): PostgreSQL backend without V2_AUTHZ_SEED does not seed
    and logs the machine-readable reason; SQLite keeps the old behaviour;
    V2_AUTHZ_SEED=0 never seeds anywhere;
  * authz_startup_warning() is observation only: it reports NO_GRANTS_CONFIGURED
    while every scope still resolves EMPTY (no allow branch).

What this file does NOT prove: real PostgreSQL behaviour. That is
tests/integration/test_authz_pg.py, gated on a DSN and reported as NOT
PERFORMED when absent. A green run here is NOT PostgreSQL evidence.
"""
import logging
import os

import pytest
from sqlalchemy import func, inspect, select

from src.authz import (
    InternalSystemScope,
    MATERIAL_SCOPE_CONTRACT_VERSION,
    authz_startup_warning,
    internal_scope,
    material_scope_provisioned,
    resolve_material_scope,
    revoke_course,
    revoke_material,
)
from src.authz.admin import (
    AUTHORITATIVE_COURSE_CODES,
    AdminOutcome,
    grant_course_admin,
    grant_material_admin,
    list_grants,
    revoke_course_admin,
    revoke_material_admin,
)
from src.contracts import TrustedContext
from src.persistence import (
    CourseGrantRow,
    MaterialGrantRow,
    MaterialShareRow,
    init_db,
    make_engine,
    make_session_factory,
    seed_material_grants,
    seed_synthetic_p01,
)
from src.persistence.models import AuditRecordRow
from src.persistence.seed import REASON_DEMO_SEED_SKIPPED, SYN

TENANT = SYN["tenant"]
C1, C2 = SYN["class_1"], SYN["class_2"]
C1_ALIAS = "CLASS-SYN-BUS-1"     # same class as C1, different spelling
C2_ALIAS = "CLASS-SYN-BUS-2"

DOC_EXISTS = "doc_4c9041c572140bdc"      # really in assets/real/library.db
DOC_MISSING = "doc_does_not_exist_at_all"

_rev = 0


def _op(tag="OP"):
    """Deterministic-but-unique operation ids inside one test session."""
    global _rev
    _rev += 1
    return "%s-ADM-%04d" % (tag, _rev)


def _ctx(user, role, classes, ):
    return TrustedContext.from_session(user, role, TENANT, list(classes),
                                       "TRC-ADM", "REQ-ADM")


def admin(classes=(C1, C2)):
    return _ctx("U-SYN-ADMIN", "admin", classes)


def teacher_c1():
    return _ctx(SYN["teacher"], "teacher", [C1])


def teacher_c2():
    return _ctx("U-SYN-T2", "teacher", [C2])


def student():
    return _ctx(SYN["student_a"], "student", [C1])


def always_true(_doc_id):
    return True


def always_false(_doc_id):
    return False


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------
@pytest.fixture()
def bare_session():
    """Schema only, no seed rows: clean slate for exact per-test assertions."""
    eng = make_engine("sqlite:///:memory:")
    sf = make_session_factory(eng)
    init_db(eng)
    with sf() as s:
        yield s
    eng.dispose()


@pytest.fixture()
def session():
    """Schema + the synthetic seed (business AND demo grants)."""
    eng = make_engine("sqlite:///:memory:")
    sf = make_session_factory(eng)
    init_db(eng, seed_synthetic_p01)
    with sf() as s:
        yield s
    eng.dispose()


def _count(s, model):
    return s.execute(select(func.count()).select_from(model)).scalar_one()


def _audits(s, action):
    return s.execute(select(AuditRecordRow)
                     .where(AuditRecordRow.action == action)).scalars().all()


# ===========================================================================
# 1. internal.py - the explicit internal credential
# ===========================================================================
def test_internal_scope_requires_a_reason():
    """An internal credential without a justification is unauditable."""
    with pytest.raises(ValueError):
        internal_scope("")
    with pytest.raises(ValueError):
        internal_scope("   ")
    with pytest.raises(ValueError):
        InternalSystemScope(reason=None)


def test_internal_scope_shape_is_explicit_and_not_empty():
    sc = internal_scope("re-index assets/real/library.db")
    assert isinstance(sc, InternalSystemScope)
    assert sc.internal is True
    assert sc.empty is False          # must NOT masquerade as a fail-closed scope
    assert sc.reason == "re-index assets/real/library.db"
    assert sc.contract_version == MATERIAL_SCOPE_CONTRACT_VERSION

    d = sc.to_dict()
    assert d["internal"] is True
    assert d["empty"] is False
    assert d["contract_version"] == MATERIAL_SCOPE_CONTRACT_VERSION
    assert d["class_ids"] == [] and d["course_codes"] == []
    assert d["doc_ids"] == [] and d["shared_doc_ids"] == []
    assert d["reason"] == "re-index assets/real/library.db"


def test_internal_scope_admits_every_document_and_is_not_a_material_scope():
    from src.authz import MaterialScope

    sc = internal_scope("offline probe")
    assert sc.admits_doc("anything") is True
    assert sc.admits_doc("anything", "ANY-COURSE") is True
    assert bool(sc) is True
    # A distinct capability, not a widened MaterialScope: nobody should be able
    # to produce this by filling in the value object's fields.
    assert not isinstance(sc, MaterialScope)


def test_internal_scope_cannot_be_constructed_as_empty_or_public():
    """Fail closed by refusing the contradictory construction entirely."""
    with pytest.raises(ValueError):
        InternalSystemScope(reason="r", empty=True)
    with pytest.raises(ValueError):
        InternalSystemScope(reason="r", internal=False)


def test_internal_marker_is_duck_typed_for_the_renderer():
    from src.authz.internal import is_internal_scope

    assert is_internal_scope(internal_scope("x")) is True
    assert is_internal_scope(None) is False
    assert is_internal_scope(object()) is False
    # A plain scope-shaped dict without the marker is NOT internal.
    assert is_internal_scope({"empty": False, "course_codes": ("ELEC",)}) is False


# ===========================================================================
# 2. revoke_course / revoke_material at the storage layer
# ===========================================================================
def test_revoke_course_removes_row_and_writes_one_audit(bare_session):
    s = bare_session
    from src.authz import grant_course
    g = grant_course(s, C1, "ELEC", granted_by=SYN["teacher"], operation_id=_op())
    s.commit()
    assert _count(s, CourseGrantRow) == 1

    r = revoke_course(s, C1, "ELEC", revoked_by=SYN["teacher"], operation_id=_op())
    s.commit()
    assert r.removed is True and r.reason == "removed"
    assert r.grant_id == g.grant_id
    assert _count(s, CourseGrantRow) == 0
    rows = _audits(s, "authz.revoke_course")
    assert len(rows) == 1
    # The audit row links to the removed grant and carries a masked actor only.
    assert rows[0].record_id == g.grant_id
    assert rows[0].actor_hash == TrustedContext.from_session(
        SYN["teacher"], "teacher", TENANT, [C1], "T", "R").user_hash()
    assert SYN["teacher"] not in rows[0].actor_hash


def test_repeat_revoke_is_idempotent_and_writes_no_extra_audit(bare_session):
    s = bare_session
    from src.authz import grant_course
    grant_course(s, C1, "ELEC", granted_by=SYN["teacher"], operation_id=_op())
    s.commit()

    first = revoke_course(s, C1, "ELEC", revoked_by=SYN["teacher"], operation_id=_op())
    s.commit()
    second = revoke_course(s, C1, "ELEC", revoked_by=SYN["teacher"], operation_id=_op())
    s.commit()

    assert first.removed is True
    assert second.removed is False and second.reason == "not_found"
    assert _count(s, CourseGrantRow) == 0
    assert len(_audits(s, "authz.revoke_course")) == 1   # changes, not attempts


def test_revoke_operation_id_replay_returns_first_result(bare_session):
    s = bare_session
    from src.authz import grant_course
    grant_course(s, C1, "ELEC", granted_by=SYN["teacher"], operation_id=_op())
    s.commit()

    op = _op()
    first = revoke_course(s, C1, "ELEC", revoked_by=SYN["teacher"], operation_id=op)
    s.commit()
    # Same operation id, and grant a fresh row under the same natural key first:
    # the replay must still be recognised even though a row exists again.
    from src.authz import grant_course as g2
    g2(s, C1, "ELEC", granted_by=SYN["teacher"], operation_id=_op())
    s.commit()
    replay = revoke_course(s, C1, "ELEC", revoked_by=SYN["teacher"], operation_id=op)
    s.commit()

    assert first.removed is True
    assert replay.removed is False and replay.reason == "operation_replay"
    assert replay.grant_id == first.grant_id
    assert _count(s, CourseGrantRow) == 1                # replay removed nothing
    assert len(_audits(s, "authz.revoke_course")) == 1


def test_grant_operation_id_is_not_mistaken_for_a_revoke_replay(bare_session):
    """Reusing a GRANT operation id must not look like a completed revoke."""
    s = bare_session
    from src.authz import grant_course
    op = _op()
    grant_course(s, C1, "ELEC", granted_by=SYN["teacher"], operation_id=op)
    s.commit()

    r = revoke_course(s, C1, "ELEC", revoked_by=SYN["teacher"], operation_id=op)
    s.commit()
    assert r.removed is True
    assert _count(s, CourseGrantRow) == 0


def test_revoke_material_deletes_only_the_natural_key_never_the_course(bare_session):
    """THE least-privilege guard: a narrow revoke must not widen into a bulk one."""
    s = bare_session
    from src.authz import grant_course, grant_material
    grant_course(s, C1, "ROB-OP", granted_by=SYN["teacher"], operation_id=_op())
    grant_material(s, C1, DOC_EXISTS, "ROB-OP", granted_by=SYN["teacher"],
                   operation_id=_op())
    s.commit()
    assert _count(s, CourseGrantRow) == 1
    assert _count(s, MaterialGrantRow) == 1

    r = revoke_material(s, C1, DOC_EXISTS, revoked_by=SYN["teacher"],
                        operation_id=_op())
    s.commit()

    assert r.removed is True
    assert _count(s, MaterialGrantRow) == 0
    # course_code matched the material grant's audit mirror, yet the course
    # authorization must survive untouched.
    assert _count(s, CourseGrantRow) == 1
    assert _audits(s, "authz.revoke_course") == []
    assert len(_audits(s, "authz.revoke_material")) == 1


def test_revoke_material_is_idempotent(bare_session):
    s = bare_session
    from src.authz import grant_material
    grant_material(s, C1, DOC_EXISTS, "ROB-OP", granted_by=SYN["teacher"],
                   operation_id=_op())
    s.commit()
    first = revoke_material(s, C1, DOC_EXISTS, revoked_by=SYN["teacher"],
                            operation_id=_op())
    s.commit()
    second = revoke_material(s, C1, DOC_EXISTS, revoked_by=SYN["teacher"],
                             operation_id=_op())
    s.commit()
    assert first.removed is True
    assert second.removed is False and second.reason == "not_found"
    assert len(_audits(s, "authz.revoke_material")) == 1


def test_revoke_course_does_not_touch_other_classes(bare_session):
    s = bare_session
    from src.authz import grant_course
    grant_course(s, C1, "ELEC", granted_by=SYN["teacher"], operation_id=_op())
    grant_course(s, C2, "ELEC", granted_by=SYN["teacher"], operation_id=_op())
    s.commit()

    revoke_course(s, C1, "ELEC", revoked_by=SYN["teacher"], operation_id=_op())
    s.commit()
    left = s.execute(select(CourseGrantRow)).scalars().all()
    assert [r.class_id for r in left] == [C2]


def test_revoke_accepts_class_alias_and_writes_the_canonical_id(bare_session):
    """An alias spelling must revoke the same class (write path is canonical)."""
    s = bare_session
    from src.authz import grant_course
    grant_course(s, C1, "ELEC", granted_by=SYN["teacher"], operation_id=_op())
    s.commit()

    r = revoke_course(s, C1_ALIAS, "ELEC", revoked_by=SYN["teacher"],
                      operation_id=_op())
    s.commit()
    assert r.removed is True
    assert _count(s, CourseGrantRow) == 0


# ===========================================================================
# 3. admin.py - role matrix
# ===========================================================================
def test_admin_may_manage_any_class(bare_session):
    s = bare_session
    for cid in (C1, C2):
        out = grant_course_admin(s, admin(), cid, "ELEC", operation_id=_op())
        assert out.ok is True, out
    s.commit()
    assert _count(s, CourseGrantRow) == 2


def test_teacher_may_manage_own_class_only(bare_session):
    s = bare_session
    own = grant_course_admin(s, teacher_c1(), C1, "ELEC", operation_id=_op())
    other = grant_course_admin(s, teacher_c1(), C2, "ELEC", operation_id=_op())
    s.commit()

    assert own.ok is True and own.reason == "created"
    assert other.ok is False
    assert other.reason == "CLASS_OUT_OF_SCOPE"
    assert _count(s, CourseGrantRow) == 1      # only the own-class grant landed
    # The refused cross-class attempt must leave NO audit row behind: admin
    # grants audit by default, so exactly one row proves the refusal wrote none.
    assert len(_audits(s, "authz.grant_course")) == 1


def test_teacher_class_match_ignores_alias_spelling(bare_session):
    """C1-SYN and CLASS-SYN-BUS-1 are the same class, so both are in scope."""
    s = bare_session
    out = grant_course_admin(s, teacher_c1(), C1_ALIAS, "ELEC", operation_id=_op())
    s.commit()
    assert out.ok is True, out
    row = s.execute(select(CourseGrantRow)).scalars().first()
    assert row.class_id == C1                    # stored canonically


def test_student_is_always_denied_and_nothing_is_written(bare_session):
    s = bare_session
    g = grant_course_admin(s, student(), C1, "ELEC", operation_id=_op())
    rv = revoke_course_admin(s, student(), C1, "ELEC", operation_id=_op())
    gm = grant_material_admin(s, student(), C1, DOC_EXISTS, operation_id=_op(),
                              doc_checker=always_true)
    rm = revoke_material_admin(s, student(), C1, DOC_EXISTS, operation_id=_op())
    s.commit()

    for out in (g, rv, gm, rm):
        assert out.ok is False
        assert out.reason == "FAIL_AUTHZ"
        assert out.grant_id == ""
    assert _count(s, CourseGrantRow) == 0
    assert _count(s, MaterialGrantRow) == 0
    assert _count(s, AuditRecordRow) == 0


def test_unknown_or_missing_actor_fails_closed(bare_session):
    s = bare_session
    assert grant_course_admin(s, None, C1, "ELEC", operation_id=_op()).reason == "FAIL_AUTHZ"

    class Weird:
        user_id = "X"
        role = "superuser"
        class_scope_ids = ()
        def has_class(self, cid): return True
        def user_hash(self): return "h"

    assert grant_course_admin(s, Weird(), C1, "ELEC", operation_id=_op()).reason == "FAIL_AUTHZ"


def test_missing_parameters_are_refused_not_written(bare_session):
    s = bare_session
    assert grant_course_admin(s, admin(), C1, "  ", operation_id=_op()).reason == "MISSING_PARAM"
    assert grant_material_admin(s, admin(), C1, "", doc_checker=always_true,
                                operation_id=_op()).reason == "MISSING_PARAM"
    s.commit()
    assert _count(s, CourseGrantRow) == 0 and _count(s, MaterialGrantRow) == 0


# ===========================================================================
# 4. admin.py - idempotency, replay, audit
# ===========================================================================
def test_duplicate_grant_is_ok_and_writes_one_audit(bare_session):
    s = bare_session
    op1, op2 = _op(), _op()
    first = grant_course_admin(s, admin(), C1, "ELEC", operation_id=op1)
    s.commit()
    second = grant_course_admin(s, admin(), C1, "ELEC", operation_id=op2)
    s.commit()

    assert first.ok is True and first.reason == "created"
    assert second.ok is True and second.reason == "duplicate"
    assert second.grant_id == first.grant_id
    assert _count(s, CourseGrantRow) == 1
    assert len(_audits(s, "authz.grant_course")) == 1    # no inflated trail


def test_operation_id_replay_returns_first_result_without_new_audit(bare_session):
    s = bare_session
    op = _op()
    first = grant_course_admin(s, admin(), C1, "ELEC", operation_id=op)
    s.commit()
    replay = grant_course_admin(s, admin(), C1, "ELEC", operation_id=op)
    s.commit()

    assert first.reason == "created"
    assert replay.reason == "operation_replay"
    assert replay.ok is True
    assert replay.grant_id == first.grant_id
    assert len(_audits(s, "authz.grant_course")) == 1


def test_revoke_admin_is_idempotent_and_audits_once(bare_session):
    s = bare_session
    grant_course_admin(s, admin(), C1, "ELEC", operation_id=_op())
    s.commit()
    first = revoke_course_admin(s, admin(), C1, "ELEC", operation_id=_op())
    s.commit()
    second = revoke_course_admin(s, admin(), C1, "ELEC", operation_id=_op())
    s.commit()

    assert first.ok is True and first.reason == "removed"
    assert second.ok is True and second.reason == "not_found"
    assert _count(s, CourseGrantRow) == 0
    assert len(_audits(s, "authz.revoke_course")) == 1


def test_revoke_admin_operation_replay(bare_session):
    s = bare_session
    grant_course_admin(s, admin(), C1, "ELEC", operation_id=_op())
    s.commit()
    op = _op()
    first = revoke_course_admin(s, admin(), C1, "ELEC", operation_id=op)
    s.commit()
    replay = revoke_course_admin(s, admin(), C1, "ELEC", operation_id=op)
    s.commit()
    assert first.reason == "removed"
    assert replay.reason == "operation_replay" and replay.ok is True
    assert len(_audits(s, "authz.revoke_course")) == 1


def test_outcome_dict_shape_is_stable():
    out = AdminOutcome(True, "grant", "course", "GRC-1", "OP-1", "created", "abc123")
    d = out.to_dict()
    for key in ("ok", "action", "kind", "grant_id", "operation_id", "reason",
                "actor_hash"):
        assert key in d
    assert d["ok"] is True and d["actor_hash"] == "abc123"


def test_audit_rows_never_contain_the_plaintext_actor(bare_session):
    s = bare_session
    grant_course_admin(s, admin(), C1, "ELEC", operation_id=_op())
    grant_course_admin(s, admin(), C2, "ROB-OP", operation_id=_op())
    s.commit()
    rows = s.execute(select(AuditRecordRow)).scalars().all()
    assert rows
    uid = admin().user_id
    for r in rows:
        assert r.actor_hash and r.actor_hash != uid
        assert uid not in r.trace_id
        assert len(r.actor_hash) == 12


# ===========================================================================
# 5. reference validation: doc_id + course_code
# ===========================================================================
def test_unknown_course_code_is_refused_without_writing(bare_session):
    s = bare_session
    out = grant_course_admin(s, admin(), C1, "NOT-A-COURSE", operation_id=_op())
    s.commit()
    assert out.ok is False and out.reason == "COURSE_UNKNOWN"
    assert _count(s, CourseGrantRow) == 0
    assert _count(s, AuditRecordRow) == 0


def test_every_authoritative_course_code_is_accepted(bare_session):
    s = bare_session
    for code in sorted(AUTHORITATIVE_COURSE_CODES):
        out = grant_course_admin(s, admin(), C1, code, operation_id=_op())
        assert out.ok is True, (code, out.reason)
    s.commit()
    assert _count(s, CourseGrantRow) == len(AUTHORITATIVE_COURSE_CODES)


def test_course_code_set_matches_the_authoritative_discovery_mapping():
    """The mirror in admin.py must not drift from src/library/discovery.py.

    admin.py cannot import src.library (one-way layering, enforced by
    test_authz_package_does_not_import_upper_layers), so the drift is pinned
    HERE instead: this file may import both sides.
    """
    from src.library.discovery import COURSE_BY_ROOT

    discovery_codes = {code for code, _name in COURSE_BY_ROOT.values()}
    assert discovery_codes == set(AUTHORITATIVE_COURSE_CODES)


def test_missing_doc_id_is_refused_without_row_or_audit(bare_session):
    s = bare_session
    out = grant_material_admin(s, admin(), C1, DOC_MISSING, course_code="ROB-OP",
                               operation_id=_op(), doc_checker=always_false)
    s.commit()
    assert out.ok is False and out.reason == "DOC_NOT_FOUND"
    assert _count(s, MaterialGrantRow) == 0
    assert _count(s, AuditRecordRow) == 0


def test_existing_doc_id_is_accepted(bare_session):
    s = bare_session
    out = grant_material_admin(s, admin(), C1, DOC_EXISTS, course_code="ROB-OP",
                               operation_id=_op(), doc_checker=always_true)
    s.commit()
    assert out.ok is True and out.reason == "created"
    row = s.execute(select(MaterialGrantRow)).scalars().one()
    assert row.doc_id == DOC_EXISTS
    assert row.course_code == "ROB-OP"           # audit mirror only


def test_doc_validation_failure_fails_closed(bare_session):
    """An unreadable library means we cannot validate -> refuse the write."""
    s = bare_session

    def boom(_doc_id):
        raise RuntimeError("library is unreadable")

    out = grant_material_admin(s, admin(), C1, DOC_EXISTS, course_code="ROB-OP",
                               operation_id=_op(), doc_checker=boom)
    s.commit()
    assert out.ok is False and out.reason == "DOC_NOT_FOUND"
    assert _count(s, MaterialGrantRow) == 0


def test_validate_doc_can_be_disabled_explicitly_for_offline_migration(bare_session):
    """Offline migration may bypass the existence check - deliberately, not by accident."""
    s = bare_session
    out = grant_material_admin(s, admin(), C1, DOC_MISSING,
                               course_code="ROB-OP", operation_id=_op(),
                               validate_doc=False)
    s.commit()
    assert out.ok is True
    assert _count(s, MaterialGrantRow) == 1


def test_doc_validation_never_cascades_a_course_code_grant(bare_session):
    """The single-document grant must not promote its course_code."""
    s = bare_session
    grant_material_admin(s, admin(), C1, DOC_EXISTS, course_code="ROB-OP",
                         operation_id=_op(), doc_checker=always_true)
    s.commit()
    assert _count(s, CourseGrantRow) == 0

    scope = resolve_material_scope(s, _ctx("U1", "student", [C1]))
    assert scope.course_codes == ()
    assert scope.doc_ids == (DOC_EXISTS,)
    assert scope.admits_doc(DOC_EXISTS) is True
    assert scope.admits_doc("some_other_robop_doc", "ROB-OP") is False


def test_unvalidated_material_grant_is_still_revocable(bare_session):
    s = bare_session
    grant_material_admin(s, admin(), C1, DOC_MISSING, course_code="ROB-OP",
                         operation_id=_op(), validate_doc=False)
    s.commit()
    out = revoke_material_admin(s, admin(), C1, DOC_MISSING, operation_id=_op())
    s.commit()
    assert out.ok is True and out.reason == "removed"
    assert _count(s, MaterialGrantRow) == 0


# ===========================================================================
# 6. end-to-end: revoke takes effect on the very next resolution (no caching)
# ===========================================================================
def test_revoke_is_visible_to_the_next_scope_resolution_in_the_same_process(bare_session):
    s = bare_session
    grant_course_admin(s, admin(), C1, "ELEC", operation_id=_op())
    s.commit()

    ctx = _ctx(SYN["student_a"], "student", [C1])
    before = resolve_material_scope(s, ctx)
    assert before.course_codes == ("ELEC",) and before.empty is False

    revoke_course_admin(s, admin(), C1, "ELEC", operation_id=_op())
    s.commit()

    after = resolve_material_scope(s, ctx)
    assert after.course_codes == ()
    assert after.empty is True
    assert after.admits_doc("any", "ELEC") is False


def test_material_revoke_is_visible_immediately(bare_session):
    s = bare_session
    grant_material_admin(s, admin(), C1, DOC_EXISTS, course_code="ROB-OP",
                         operation_id=_op(), doc_checker=always_true)
    s.commit()
    ctx = _ctx(SYN["student_a"], "student", [C1])
    assert resolve_material_scope(s, ctx).doc_ids == (DOC_EXISTS,)

    revoke_material_admin(s, admin(), C1, DOC_EXISTS, operation_id=_op())
    s.commit()
    assert resolve_material_scope(s, ctx).doc_ids == ()


def test_teacher_revoke_within_own_class_takes_effect(bare_session):
    s = bare_session
    grant_course_admin(s, teacher_c1(), C1, "ELEC", operation_id=_op())
    s.commit()
    out = revoke_course_admin(s, teacher_c1(), C1, "ELEC", operation_id=_op())
    s.commit()
    assert out.ok is True and out.reason == "removed"
    assert _count(s, CourseGrantRow) == 0


# ===========================================================================
# 7. list_grants (read-only inventory used by /authorization)
# ===========================================================================
def test_list_grants_reports_both_kinds_and_filters_by_class(bare_session):
    s = bare_session
    grant_course_admin(s, admin(), C1, "ELEC", operation_id=_op())
    grant_material_admin(s, admin(), C2, DOC_EXISTS, course_code="ROB-OP",
                         operation_id=_op(), doc_checker=always_true)
    s.commit()

    everything = list_grants(s)
    assert len(everything["courses"]) == 1
    assert len(everything["materials"]) == 1

    only_c1 = list_grants(s, class_id=C1)
    assert len(only_c1["courses"]) == 1
    assert only_c1["materials"] == []

    only_c2 = list_grants(s, class_id=C2_ALIAS)
    assert only_c2["courses"] == []
    assert len(only_c2["materials"]) == 1


# ===========================================================================
# 8. seed production safety (§6.1) and startup warning (§6.2)
# ===========================================================================
def test_postgresql_backend_does_not_seed_demo_grants(monkeypatch, caplog):
    from src.persistence import target as TGT
    from src.persistence import seed as SEED

    monkeypatch.setenv("V2_AUTHZ_SEED", "")
    monkeypatch.setattr(TGT, "backend_of", lambda sess: "postgresql")

    eng = make_engine("sqlite:///:memory:")
    sf = make_session_factory(eng)
    init_db(eng)
    try:
        with sf() as s:
            with caplog.at_level(logging.WARNING):
                out = seed_material_grants(s)
            s.commit()
            assert out["seeded"] is False
            assert out["created"] == 0
            assert out["reason"] == REASON_DEMO_SEED_SKIPPED
            assert _count(s, CourseGrantRow) == 0
            assert _count(s, MaterialGrantRow) == 0
            assert _count(s, MaterialShareRow) == 0
            # The skip leaves an observable trace, with the machine-readable reason.
            assert any(REASON_DEMO_SEED_SKIPPED in r.getMessage()
                       for r in caplog.records)
    finally:
        eng.dispose()


def test_sqlite_backend_still_seeds_demo_grants(monkeypatch):
    """Old behaviour must be untouched: 312 existing assertions depend on it."""
    monkeypatch.setenv("V2_AUTHZ_SEED", "")
    eng = make_engine("sqlite:///:memory:")
    sf = make_session_factory(eng)
    init_db(eng)
    try:
        with sf() as s:
            out = seed_material_grants(s)
            s.commit()
            assert out["seeded"] is True
            assert out["created"] == 8
            assert _count(s, CourseGrantRow) == 5
            assert _count(s, MaterialGrantRow) == 1
            assert _count(s, MaterialShareRow) == 2
            assert _count(s, AuditRecordRow) == 0     # audit=False unchanged
    finally:
        eng.dispose()


def test_explicit_switch_one_seeds_even_on_postgresql(monkeypatch):
    from src.persistence import target as TGT

    monkeypatch.setenv("V2_AUTHZ_SEED", "1")
    monkeypatch.setattr(TGT, "backend_of", lambda sess: "postgresql")
    eng = make_engine("sqlite:///:memory:")
    sf = make_session_factory(eng)
    init_db(eng)
    try:
        with sf() as s:
            out = seed_material_grants(s)
            s.commit()
            assert out["seeded"] is True and out["created"] == 8
    finally:
        eng.dispose()


@pytest.mark.parametrize("backend", ["sqlite", "postgresql"])
def test_switch_zero_never_seeds_on_any_backend(monkeypatch, backend):
    from src.persistence import target as TGT

    monkeypatch.setenv("V2_AUTHZ_SEED", "0")
    monkeypatch.setattr(TGT, "backend_of", lambda sess: backend)
    eng = make_engine("sqlite:///:memory:")
    sf = make_session_factory(eng)
    init_db(eng)
    try:
        with sf() as s:
            out = seed_material_grants(s)
            s.commit()
            assert out["seeded"] is False
            assert _count(s, CourseGrantRow) == 0
    finally:
        eng.dispose()


def test_skipped_seed_grants_nothing_and_widens_nothing(monkeypatch):
    """Skipping is not a permission change: empty grants still mean ZERO hits."""
    from src.persistence import target as TGT

    monkeypatch.setenv("V2_AUTHZ_SEED", "")
    monkeypatch.setattr(TGT, "backend_of", lambda sess: "postgresql")
    eng = make_engine("sqlite:///:memory:")
    sf = make_session_factory(eng)
    init_db(eng)
    try:
        with sf() as s:
            seed_material_grants(s)
            s.commit()
            ctx = _ctx(SYN["student_a"], "student", [C1])
            scope = resolve_material_scope(s, ctx)
            assert scope.empty is True
            assert scope.course_codes == () and scope.doc_ids == ()
            assert scope.admits_doc("anything", "ELEC") is False
    finally:
        eng.dispose()


def test_seed_synthetic_p01_respects_the_gate(monkeypatch):
    """The business seed calls the grant seed; the gate must apply there too."""
    from src.persistence import target as TGT

    monkeypatch.setenv("V2_AUTHZ_SEED", "")
    monkeypatch.setattr(TGT, "backend_of", lambda sess: "postgresql")
    eng = make_engine("sqlite:///:memory:")
    sf = make_session_factory(eng)
    init_db(eng)
    try:
        with sf() as s:
            seed_synthetic_p01(s)
            s.commit()
            assert _count(s, CourseGrantRow) == 0
            # Business rows are still seeded: the gate is about AUTHORIZATION only.
            assert _count(s, __import__("src.persistence",
                                        fromlist=["TrainingRunRow"]).TrainingRunRow) == 2
    finally:
        eng.dispose()


def test_startup_warning_reports_no_grants_configured(bare_session):
    s = bare_session
    assert material_scope_provisioned(s) is False
    assert authz_startup_warning(s) == "NO_GRANTS_CONFIGURED"


def test_startup_warning_is_none_once_a_grant_exists(bare_session):
    s = bare_session
    grant_course_admin(s, admin(), C1, "ELEC", operation_id=_op())
    s.commit()
    assert material_scope_provisioned(s) is True
    assert authz_startup_warning(s) is None


def test_startup_warning_has_no_allow_branch(bare_session):
    """NO_GRANTS_CONFIGURED must not mean "show everything" - ever."""
    s = bare_session
    assert authz_startup_warning(s) == "NO_GRANTS_CONFIGURED"
    scope = resolve_material_scope(s, _ctx(SYN["student_a"], "student", [C1]))
    assert scope.empty is True
    assert scope.course_codes == () and scope.doc_ids == ()


def test_startup_warning_is_safe_on_a_broken_session():
    """A health endpoint must never 500 because authz could not be inspected."""
    class Broken:
        def execute(self, *a, **k):
            raise RuntimeError("connection dropped")
    assert authz_startup_warning(Broken()) is None


def test_seed_writes_no_audit_rows_even_with_the_gate(session):
    """The pre-existing audit=False conclusion is unchanged by this round."""
    assert _count(session, AuditRecordRow) == 0
    assert session.execute(select(func.count()).select_from(
        CourseGrantRow)).scalar_one() == 5
