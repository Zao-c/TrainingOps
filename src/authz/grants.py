"""Idempotent grant writes (course / single document / explicit share).

Rules that make these safe to retry:
  * the natural key (class_id+course_code, class_id+doc_id, doc_id+scope) is
    unique, so a repeated grant is a no-op that returns the EXISTING grant_id;
  * operation_id is unique per table, so replaying the same business operation
    is recognised even if the natural key changed (reason='operation_replay');
  * the audit row is written in the SAME transaction as the grant, and ONLY
    when the grant is actually created - so a retried operation cannot inflate
    the audit log (matching the G13 idempotency rule used elsewhere).

Audit is also switchable per call (audit=True by default). Seeding demo grants
is NOT a business operation, so seed_material_grants passes audit=False: the
seeded rows are demo fixtures and must not inflate the operator audit trail
(baseline tests assert exact audit counts). Real API callers keep the default.

These functions flush but never commit: the caller owns the transaction.
"""
from __future__ import annotations
from src.shared.timeutil import now_local_offset
from src.shared.ids import new_business_id

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from typing import Any, Dict, Optional

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from ..contracts.class_ids import canonical
from ..persistence.models import (
    AuditRecordRow, CourseGrantRow, MaterialGrantRow, MaterialShareRow,
)
from .scope import ALL_CLASSES_SCOPE

KIND_COURSE = "course"
KIND_MATERIAL = "material"
KIND_SHARE = "share"

_AUDIT_ACTION = {
    KIND_COURSE: "authz.grant_course",
    KIND_MATERIAL: "authz.grant_material",
    KIND_SHARE: "authz.share_material",
}

#: Revoke is a distinct action in the operator trail: "who took access away"
#: must be as answerable as "who gave it". Same record_id linkage as grant.
_AUDIT_REVOKE_ACTION = {
    KIND_COURSE: "authz.revoke_course",
    KIND_MATERIAL: "authz.revoke_material",
}


# W1: 时间格式逐字节不变，实现收归 src.shared.timeutil（保留本地别名）
def _now() -> str:
    return now_local_offset()


# W1: 12 位十六进制契约不变（保留本地别名）
def _new_id(prefix: str) -> str:
    return new_business_id(prefix)


def _require(value: str, field: str) -> str:
    v = "" if value is None else str(value).strip()
    if not v:
        raise ValueError(field + " is required")
    return v


def _audit(session, *, kind: str, record_id: str, operation_id: str,
           granted_by: str, created_at: str) -> None:
    """Audit row in the caller's transaction (no commit here)."""
    session.add(AuditRecordRow(
        record_id=record_id,
        operation_id=operation_id,
        # Same masked form as TrustedContext.user_hash(): never store plaintext.
        actor_hash=sha256(granted_by.encode("utf-8")).hexdigest()[:12],
        action=_AUDIT_ACTION[kind],
        trace_id=("authz:" + operation_id)[:64],
        created_at=created_at,
    ))


@dataclass(frozen=True)
class GrantOutcome:
    """Result of an idempotent grant write."""
    created: bool
    kind: str
    grant_id: str
    operation_id: str
    reason: str  # 'created' | 'duplicate' | 'operation_replay'

    def to_dict(self) -> Dict[str, Any]:
        return {"created": self.created, "kind": self.kind,
                "grant_id": self.grant_id, "operation_id": self.operation_id,
                "reason": self.reason}


def _audit_revoke(session, *, kind: str, record_id: str, operation_id: str,
                  actor: str, created_at: str, class_id: str = "",
                  object_id: str = "") -> None:
    """Revoke audit row, same transaction as the delete (no commit here).

    Reuses the existing audit_records columns without a schema change:
      * action       = authz.revoke_course / authz.revoke_material
      * record_id    = the grant/share id that was removed (same linkage as grant)
      * actor_hash   = masked identity (never the plaintext user id)
      * operation_id = the revoke operation (distinguishable from the grant's,
                       because a revoke gets its own operation id)
      * trace_id     = 'authz:<op>:<class>:<object>' carries the class_id and
                       object_id (course_code or doc_id) so the written trail
                       still answers "which class lost which object", within the
                       declared column widths.
    """
    # The declared audit label; kept short enough for String(64).
    trace = ("authz:" + operation_id + ":" + str(class_id) + ":" +
             str(object_id))[:64]
    session.add(AuditRecordRow(
        record_id=str(record_id)[:64],
        operation_id=str(operation_id)[:64],
        actor_hash=sha256(str(actor).encode("utf-8")).hexdigest()[:12],
        action=_AUDIT_REVOKE_ACTION[kind],
        trace_id=trace,
        created_at=created_at,
    ))


def _revoke_replay(session, operation_id: str) -> Optional[AuditRecordRow]:
    """Find a PREVIOUS REVOKE for this operation_id.

    Only revoke actions count: reusing an operation_id that was spent on a
    grant must not be mistaken for a completed revoke.
    """
    return session.execute(select(AuditRecordRow).where(
        AuditRecordRow.operation_id == operation_id,
        AuditRecordRow.action.in_(tuple(_AUDIT_REVOKE_ACTION.values())),
    )).scalars().first()


@dataclass(frozen=True)
class RevokeOutcome:
    """Result of an idempotent revoke.

    removed True means a row was actually deleted (and audited). removed False
    with reason='not_found' means "it was already not granted" - the desired
    end state, so it is a SUCCESS, not an error. reason='operation_replay'
    means this operation_id already revoked something: the first result is
    returned and nothing is written again.
    """
    removed: bool
    kind: str
    grant_id: str          # id of the row that was removed ("" when absent)
    operation_id: str
    reason: str            # 'removed' | 'not_found' | 'operation_replay'

    def to_dict(self) -> Dict[str, Any]:
        return {"removed": self.removed, "kind": self.kind,
                "grant_id": self.grant_id, "operation_id": self.operation_id,
                "reason": self.reason}


def _replay(session, model, operation_id: str) -> Optional[Any]:
    return session.execute(select(model).where(
        model.operation_id == operation_id)).scalars().first()


def _is_unique_violation(exc: IntegrityError) -> bool:
    """Is this IntegrityError a UNIQUE/PK violation (a race), or something else?

    Only the UNIQUE race is recoverable idempotency. A CHECK / FK / NOT NULL
    violation is a real bug and MUST propagate - swallowing it would turn a
    broken write into a silent "duplicate" success. Both SQLite and psycopg put
    a recognisable marker in the message; the SQLSTATE 23505 check covers PG
    even when the text is localised.
    """
    orig = getattr(exc, "orig", None)
    pgcode = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    if pgcode == "23505":            # unique_violation (PostgreSQL)
        return True
    blob = (str(orig or exc) + " " + str(exc)).upper()
    return ("UNIQUE" in blob or "DUPLICATE" in blob
            or "PRIMARY KEY" in blob or "23505" in blob)


def _dialect_insert(session, model):
    """The right INSERT construct for this session's dialect, or None.

    We need an ATOMIC "insert unless the natural key exists" for two reasons:

      * concurrency: two callers can both read "no such grant" and both INSERT;
        the unique constraint then decides, and one of them must degrade to
        "duplicate success" instead of surfacing a 500;
      * transaction ownership: the fix must NOT use begin_nested(). Under
        SQLite's legacy pysqlite transaction handling, pysqlite does not emit
        BEGIN for a SAVEPOINT, and RELEASING the outermost savepoint is
        effectively a COMMIT - which silently committed the caller's
        transaction (this exact regression was caught by
        test_grant_writes_do_not_commit_on_their_own).

    ON CONFLICT DO NOTHING is a single statement, so it needs no savepoint, no
    rollback and no commit: the caller's transaction is untouched either way.
    """
    try:
        name = session.get_bind().dialect.name
    except Exception:
        return None
    if name == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as _ins
        return _ins(model)
    if name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert as _ins
        return _ins(model)
    return None


def _insert_or_duplicate(session, model, values: Dict[str, Any], *,
                         conflict_cols: Sequence[str],
                         natural_key: Tuple[Any, ...]) -> Tuple[Any, bool]:
    """INSERT unless the natural key already exists; return (row, created).

    Contract §2.1 "flush, never commit - the caller owns the transaction" is
    preserved: this executes ONE statement and never touches savepoints,
    rollback or commit.

    Returns (existing_or_new_row, created). created=False means somebody (a
    concurrent caller, an earlier operation, a seed) already holds that natural
    key, which is idempotent SUCCESS for a grant.

    Dialect coverage:
      * sqlite / postgresql -> INSERT ... ON CONFLICT DO NOTHING, atomic;
      * anything else       -> check-then-insert, ONLY safe with a single
        writer; kept so an unknown dialect still works instead of crashing,
        and documented as such rather than pretending it is race-free.
    """
    stmt_factory = _dialect_insert(session, model)

    if stmt_factory is not None:
        stmt = stmt_factory.values(**values).on_conflict_do_nothing(
            index_elements=list(conflict_cols))
        if session.get_bind().dialect.name == "postgresql":
            # SQLAlchemy's ORM INSERT result may not expose rowcount on psycopg.
            row = session.scalars(stmt.returning(model)).one_or_none()
            if row is not None:
                return row, True
        else:
            result = session.execute(stmt)
            if result.rowcount > 0:
                row = session.scalars(select(model).where(*natural_key)).one()
                return row, True
        existing = session.execute(select(model).where(*natural_key)
                                   ).scalars().first()
        if existing is not None:
            return existing, False
        # Constraint fired but the natural-key row is not visible: this is not
        # the idempotency race we can honestly absorb.
        raise IntegrityError("insert refused without a matching natural key",
                             params=None, orig=None)

    # --- Unknown dialect: honest fallback (single-writer only) -------------
    existing = session.execute(select(model).where(*natural_key)).scalars().first()
    if existing is not None:
        return existing, False
    row = model(**values)
    session.add(row)
    session.flush()
    return row, True


def grant_course(session, class_id: str, course_code: str, *,
                 granted_by: str, operation_id: str, note: str = "",
                 granted_at: str = "", audit: bool = True) -> GrantOutcome:
    """Authorise a whole COURSE for a class. Idempotent on (class_id, course_code).

    audit=False suppresses the audit row (demo/seed fixtures only); the grant
    row itself is written identically either way.
    """
    cid = canonical(_require(class_id, "class_id"))
    code = _require(course_code, "course_code")
    actor = _require(granted_by, "granted_by")
    op = _require(operation_id, "operation_id")

    replay = _replay(session, CourseGrantRow, op)
    if replay is not None:
        return GrantOutcome(False, KIND_COURSE, replay.grant_id, op, "operation_replay")

    existing = session.execute(select(CourseGrantRow).where(
        CourseGrantRow.class_id == cid,
        CourseGrantRow.course_code == code)).scalars().first()
    if existing is not None:
        return GrantOutcome(False, KIND_COURSE, existing.grant_id, op, "duplicate")

    now = _now()
    row, created = _insert_or_duplicate(
        session, CourseGrantRow,
        dict(class_id=cid, course_code=code, grant_id=_new_id("GRC-"),
             operation_id=op, granted_by=actor,
             granted_at=granted_at or now, note=note or "", created_at=now),
        conflict_cols=("class_id", "course_code"),
        natural_key=(CourseGrantRow.class_id == cid,
                     CourseGrantRow.course_code == code))
    if not created:
        # A concurrent writer created this exact grant: idempotent success, and
        # NO second audit row (the audit trail records changes, not attempts).
        return GrantOutcome(False, KIND_COURSE, row.grant_id, op, "duplicate")
    if audit:
        _audit(session, kind=KIND_COURSE, record_id=row.grant_id, operation_id=op,
               granted_by=actor, created_at=now)
    return GrantOutcome(True, KIND_COURSE, row.grant_id, op, "created")


def grant_material(session, class_id: str, doc_id: str, course_code: str, *,
                   granted_by: str, operation_id: str, note: str = "",
                   granted_at: str = "", audit: bool = True) -> GrantOutcome:
    """Authorise ONE DOCUMENT for a class. Idempotent on (class_id, doc_id).

    course_code is stored as an audit mirror ONLY - it is never promoted into
    MaterialScope.course_codes (least privilege: one document must not unlock a
    whole course).
    """
    cid = canonical(_require(class_id, "class_id"))
    doc = _require(doc_id, "doc_id")
    code = _require(course_code, "course_code")
    actor = _require(granted_by, "granted_by")
    op = _require(operation_id, "operation_id")

    replay = _replay(session, MaterialGrantRow, op)
    if replay is not None:
        return GrantOutcome(False, KIND_MATERIAL, replay.grant_id, op, "operation_replay")

    existing = session.execute(select(MaterialGrantRow).where(
        MaterialGrantRow.class_id == cid,
        MaterialGrantRow.doc_id == doc)).scalars().first()
    if existing is not None:
        return GrantOutcome(False, KIND_MATERIAL, existing.grant_id, op, "duplicate")

    now = _now()
    row, created = _insert_or_duplicate(
        session, MaterialGrantRow,
        dict(class_id=cid, doc_id=doc, course_code=code,
             grant_id=_new_id("GRM-"), operation_id=op,
             granted_by=actor, granted_at=granted_at or now,
             note=note or "", created_at=now),
        conflict_cols=("class_id", "doc_id"),
        natural_key=(MaterialGrantRow.class_id == cid,
                     MaterialGrantRow.doc_id == doc))
    if not created:
        return GrantOutcome(False, KIND_MATERIAL, row.grant_id, op, "duplicate")
    if audit:
        _audit(session, kind=KIND_MATERIAL, record_id=row.grant_id, operation_id=op,
               granted_by=actor, created_at=now)
    return GrantOutcome(True, KIND_MATERIAL, row.grant_id, op, "created")


def share_material(session, doc_id: str, *, scope: str = ALL_CLASSES_SCOPE,
                   granted_by: str, operation_id: str, note: str = "",
                   granted_at: str = "", audit: bool = True) -> GrantOutcome:
    """Explicitly share ONE DOCUMENT with every class. Idempotent on (doc_id, scope)."""
    doc = _require(doc_id, "doc_id")
    scp = _require(scope, "scope")
    if scp != ALL_CLASSES_SCOPE:
        # An unknown scope must be rejected at the write side, not ignored at
        # the read side: silently storing it would make the grant look applied.
        raise ValueError("unsupported share scope: " + scp)
    actor = _require(granted_by, "granted_by")
    op = _require(operation_id, "operation_id")

    replay = _replay(session, MaterialShareRow, op)
    if replay is not None:
        return GrantOutcome(False, KIND_SHARE, replay.share_id, op, "operation_replay")

    existing = session.execute(select(MaterialShareRow).where(
        MaterialShareRow.doc_id == doc,
        MaterialShareRow.scope == scp)).scalars().first()
    if existing is not None:
        return GrantOutcome(False, KIND_SHARE, existing.share_id, op, "duplicate")

    now = _now()
    row, created = _insert_or_duplicate(
        session, MaterialShareRow,
        dict(doc_id=doc, scope=scp, share_id=_new_id("SHR-"),
             operation_id=op, granted_by=actor,
             granted_at=granted_at or now, note=note or "",
             created_at=now),
        conflict_cols=("doc_id", "scope"),
        natural_key=(MaterialShareRow.doc_id == doc,
                     MaterialShareRow.scope == scp))
    if not created:
        return GrantOutcome(False, KIND_SHARE, row.share_id, op, "duplicate")
    if audit:
        _audit(session, kind=KIND_SHARE, record_id=row.share_id, operation_id=op,
               granted_by=actor, created_at=now)
    return GrantOutcome(True, KIND_SHARE, row.share_id, op, "created")

# ---------------------------------------------------------------------------
# Revoke (RAG-AUTHZ-HARDEN-03 §2.1)
#
# DESIGN NOTES
#   * Deletion is by NATURAL KEY ONLY. Removing one (class, doc) material grant
#     must never touch the (class, course) course grant, even when the material
#     grant carried the same course_code as an audit mirror. Least privilege
#     cuts both ways: a narrow revoke must not widen into a bulk revoke.
#   * operation_id replay is detected from the REVOKE audit row, not from the
#     grant tables: the grant row is gone by then. A replay therefore needs no
#     second write, which is exactly the "no duplicate audit" rule.
#   * "already absent" is SUCCESS (removed=False, reason='not_found') and writes
#     no audit row - the audit trail records CHANGES, not attempts.
#   * flush only; the caller owns the transaction (same as the grant functions).
# ---------------------------------------------------------------------------


def revoke_course(session, class_id: str, course_code: str, *,
                  revoked_by: str, operation_id: str, note: str = "",
                  audit: bool = True) -> RevokeOutcome:
    """Remove a class's authorization for a whole COURSE. Idempotent."""
    cid = canonical(_require(class_id, "class_id"))
    code = _require(course_code, "course_code")
    actor = _require(revoked_by, "revoked_by")
    op = _require(operation_id, "operation_id")

    replay = _revoke_replay(session, op)
    if replay is not None:
        return RevokeOutcome(False, KIND_COURSE, replay.record_id, op,
                             "operation_replay")

    row = session.execute(select(CourseGrantRow).where(
        CourseGrantRow.class_id == cid,
        CourseGrantRow.course_code == code)).scalars().first()
    if row is None:
        # Already not granted: the requested end state holds. No audit row.
        return RevokeOutcome(False, KIND_COURSE, "", op, "not_found")

    removed_id = row.grant_id
    # TOCTOU under concurrency: two callers can both SELECT this row, and then
    # both try to delete it. Only the DELETE itself can say who really removed
    # it, so the rowcount is the AUTHORITY - not our earlier SELECT. A 0-row
    # delete means somebody else already achieved the requested end state
    # ("not granted"), which is idempotent SUCCESS, never a 500.
    #
    # A bulk DELETE also avoids SQLAlchemy's "expected to delete 1 row(s), 0
    # were matched" warning and its StaleDataError on a genuinely concurrent
    # row, so the outcome is decided by one atomic statement.
    # No savepoint here either: RELEASE of an outermost savepoint commits under
    # SQLite's legacy transaction handling, which would break the caller's
    # transaction. A plain DELETE + rowcount is atomic and needs no savepoint.
    deleted = session.execute(
        delete(CourseGrantRow).where(CourseGrantRow.id == row.id)).rowcount
    if not deleted:
        # Lost the race: already revoked by a concurrent caller.
        return RevokeOutcome(False, KIND_COURSE, removed_id, op, "not_found")
    if audit:
        _audit_revoke(session, kind=KIND_COURSE, record_id=removed_id,
                      operation_id=op, actor=actor, created_at=_now(),
                      class_id=cid, object_id=code)
    return RevokeOutcome(True, KIND_COURSE, removed_id, op, "removed")


def revoke_material(session, class_id: str, doc_id: str, *,
                    revoked_by: str, operation_id: str, note: str = "",
                    audit: bool = True) -> RevokeOutcome:
    """Remove a class's authorization for ONE DOCUMENT. Idempotent.

    Matches on (class_id, doc_id) ONLY - never on course_code - so a single
    document revoke cannot cascade into revoking the whole course.
    """
    cid = canonical(_require(class_id, "class_id"))
    doc = _require(doc_id, "doc_id")
    actor = _require(revoked_by, "revoked_by")
    op = _require(operation_id, "operation_id")

    replay = _revoke_replay(session, op)
    if replay is not None:
        return RevokeOutcome(False, KIND_MATERIAL, replay.record_id, op,
                             "operation_replay")

    row = session.execute(select(MaterialGrantRow).where(
        MaterialGrantRow.class_id == cid,
        MaterialGrantRow.doc_id == doc)).scalars().first()
    if row is None:
        return RevokeOutcome(False, KIND_MATERIAL, "", op, "not_found")

    removed_id = row.grant_id
    # Same TOCTOU rule as revoke_course: the DELETE rowcount decides whether
    # this caller actually removed the row.
    deleted = session.execute(
        delete(MaterialGrantRow).where(MaterialGrantRow.id == row.id)).rowcount
    if not deleted:
        return RevokeOutcome(False, KIND_MATERIAL, removed_id, op, "not_found")
    if audit:
        _audit_revoke(session, kind=KIND_MATERIAL, record_id=removed_id,
                      operation_id=op, actor=actor, created_at=_now(),
                      class_id=cid, object_id=doc)
    return RevokeOutcome(True, KIND_MATERIAL, removed_id, op, "removed")
