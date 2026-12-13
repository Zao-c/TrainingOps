"""Formal authorization-management service (RAG-AUTHZ-HARDEN-03 §2).

WHY A SERVICE LAYER ON TOP OF src/authz/grants.py
-------------------------------------------------
src/authz/grants.py is deliberately MECHANICAL: it checks a natural key, writes
a row, writes an audit row, and is content to be called by anybody. That is the
right shape for a storage primitive and the wrong shape for a management entry
point, because three decisions must happen BEFORE any row is touched:

  1. ROLE DECISION. A student must never manage authorizations; a teacher may
     manage only their own classes; an admin may manage any class. This is a
     server-side decision derived from TrustedContext, never from a parameter.
  2. REFERENCE VALIDATION. There is no cross-database foreign key between the
     core DB and the real teaching library (assets/real/library.db), so a typo
     would otherwise create a grant pointing at nothing - a permission that is
     invisible in the UI yet occupies the natural key forever. Validation turns
     that into a clean ok=False / DOC_NOT_FOUND before any write.
  3. IDEMPOTENCY ACROSS LAYERS. Repeat grant, repeat revoke, and operation_id
     replay must all be SUCCESS with no extra audit rows. Operators retry
     network calls; the audit trail must record changes, not attempts.

AdminOutcome is the single return shape: (ok, action, kind, grant_id,
operation_id, reason, actor_hash). "ok=False" with a reason is a normal,
classified refusal - not an exception - so an HTTP layer can map it without
string matching.

LAYERING
--------
This module may import src.contracts and src.persistence and (for the offline
default validators only) src.library. The package-level scan in
tests/unit/test_authz_model.py forbids top-level authz -> src.library imports,
so the real-library comparison is imported LAZILY inside the default validator
and can always be replaced by injection in tests. See _default_doc_checker().
"""
from __future__ import annotations
from src.shared.ids import new_business_id

import logging
import os
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import select

from ..contracts.class_ids import canonical
from ..contracts.enums import Role
from ..persistence.models import CourseGrantRow, MaterialGrantRow
from .grants import (
    KIND_COURSE, KIND_MATERIAL,
    grant_course, grant_material, revoke_course, revoke_material,
)

log = logging.getLogger(__name__)

#: Failure reasons, spelled once so HTTP/tests can assert them literally.
REASON_CREATED = "created"
REASON_REMOVED = "removed"
REASON_DUPLICATE = "duplicate"
REASON_NOT_FOUND = "not_found"
REASON_OPERATION_REPLAY = "operation_replay"
REASON_FAIL_AUTHZ = "FAIL_AUTHZ"
REASON_DOC_NOT_FOUND = "DOC_NOT_FOUND"
REASON_COURSE_UNKNOWN = "COURSE_UNKNOWN"
REASON_CLASS_OUT_OF_SCOPE = "CLASS_OUT_OF_SCOPE"

#: Authoritative course-code set of the real teaching library.
#:
#: WHY A MIRROR AND NOT AN IMPORT
#:   * src/authz must not import src.library at module level (one-way layering,
#:     enforced by test_authz_package_does_not_import_upper_layers);
#:   * importing it inside a function would still be caught by that AST scan.
#: So the request path uses a pure, importable mirror and the drift between it
#: and src/library/discovery.py COURSE_BY_ROOT is pinned by a test in
#: tests/unit/test_authz_admin.py (which is allowed to import both sides).
#: Adding a course therefore requires updating BOTH places; the test fails
#: loudly if they diverge - which is the point of a mirror.
AUTHORITATIVE_COURSE_CODES: frozenset = frozenset({
    "ROB-OP",      # 工业机器人操作与编程
    "ROB-OFL",     # 工业机器人离线操作
    "ELEC",        # 电子技术
    "PLAN-918",    # 918制教学计划表及教案
    "RAG-V1",      # Rag class
})

DEFAULT_LIBRARY_DB = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "assets", "real", "library.db")


def default_library_db_path() -> str:
    """Path of the real teaching library (not the core DB)."""
    return DEFAULT_LIBRARY_DB


# ---------------------------------------------------------------------------
# Reference validators (injectable; the defaults are the production behaviour)
# ---------------------------------------------------------------------------
#: A doc checker answers "does this doc_id exist in the REAL teaching library?".
DocChecker = Callable[[str], bool]
#: A course checker answers "is this course_code in the authoritative set?".
CourseChecker = Callable[[str], bool]


def _default_doc_checker(db_path: Optional[str] = None) -> DocChecker:
    """Production doc_id check: Library(db_path).doc_exists(doc_id).

    Two details worth stating:
      * the Library import is LAZY, because the authz package may not depend on
        the retrieval layer at import time;
      * a missing/unreadable library database raises NO exception out of the
        validation path: it is reported as "cannot validate" and the caller
        refuses the write. Failing closed on validation beats writing a grant
        nobody can explain.
    """
    path = db_path or default_library_db_path()

    def _check(doc_id: str) -> bool:
        from ..library.search import Library
        lib = Library(path)
        try:
            return bool(lib.doc_exists(doc_id))
        finally:
            lib.close()

    return _check


def _default_course_checker(course_code: str) -> bool:
    """Authoritative course_code check against the mirror set."""
    return str(course_code) in AUTHORITATIVE_COURSE_CODES


@dataclass(frozen=True)
class AdminOutcome:
    """One management operation's result. Refusals are values, not exceptions."""
    ok: bool
    action: str            # 'grant' | 'revoke'
    kind: str              # 'course' | 'material'
    grant_id: str
    operation_id: str
    reason: str
    actor_hash: str
    class_id: str = ""
    class_outcome: str = ""  # grant/revoke layer reason, for operator detail

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok, "action": self.action, "kind": self.kind,
            "grant_id": self.grant_id, "operation_id": self.operation_id,
            "reason": self.reason, "actor_hash": self.actor_hash,
            "class_id": self.class_id, "class_outcome": self.class_outcome,
        }


def _refuse(actor, action: str, kind: str, op: str, reason: str,
            class_id: str = "") -> AdminOutcome:
    log.warning("authz admin refused: action=%s kind=%s reason=%s class_id=%s "
                "actor_hash=%s", action, kind, reason, class_id,
                getattr(actor, "user_hash", lambda: "")())
    return AdminOutcome(False, action, kind, "", op, reason,
                        getattr(actor, "user_hash", lambda: "")(),
                        class_id=class_id)


def _role_of(actor) -> Optional[Role]:
    role = getattr(actor, "role", None)
    if isinstance(role, Role):
        return role
    try:
        return Role(str(role))
    except Exception:
        return None


def _authorize_class(actor, class_id: str) -> Tuple[bool, str]:
    """Can this actor manage THIS class? Server-side identity only.

    admin   -> any class
    teacher -> only classes inside class_scope_ids (canonical-compared)
    student -> never
    None/unknown role -> never (fail closed).
    """
    if actor is None:
        return False, REASON_FAIL_AUTHZ
    role = _role_of(actor)
    if role is Role.ADMIN:
        return True, ""
    if role is not Role.TEACHER:
        # student, or a role value nobody recognised: deny.
        return False, REASON_FAIL_AUTHZ
    has_class = getattr(actor, "has_class", None)
    if callable(has_class):
        return (True, "") if has_class(class_id) else (False, REASON_CLASS_OUT_OF_SCOPE)
    # Fallback for a trusted context without the helper: compare canonically.
    cid = canonical(str(class_id or ""))
    for c in getattr(actor, "class_scope_ids", ()) or ():
        if canonical(str(c)) == cid:
            return True, ""
    return False, REASON_CLASS_OUT_OF_SCOPE


def _op_id(operation_id: Optional[str], prefix: str) -> str:
    """Explicit operation_id wins; otherwise mint one (still replay-safe)."""
    if operation_id:
        return str(operation_id)
    return new_business_id(prefix)


# ---------------------------------------------------------------------------
# Grant
# ---------------------------------------------------------------------------
def grant_course_admin(session, actor, class_id: str, course_code: str, *,
                       operation_id: Optional[str] = None,
                       note: str = "", audit: bool = True,
                       validate_course: bool = True,
                       course_checker: Optional[CourseChecker] = None
                       ) -> AdminOutcome:
    """Authorise a whole course for a class, on behalf of an authorized actor."""
    op = _op_id(operation_id, "OPAC-")
    cid = canonical(str(class_id or ""))
    code = str(course_code or "").strip()

    allowed, why = _authorize_class(actor, cid)
    if not allowed:
        return _refuse(actor, "grant", KIND_COURSE, op, why, cid)
    if not cid or not code:
        return _refuse(actor, "grant", KIND_COURSE, op, "MISSING_PARAM", cid)

    if validate_course:
        checker = course_checker or _default_course_checker
        if not checker(code):
            return _refuse(actor, "grant", KIND_COURSE, op,
                           REASON_COURSE_UNKNOWN, cid)

    res = grant_course(session, cid, code, granted_by=_actor_id(actor),
                       operation_id=op, note=note, audit=audit)
    ok = res.reason in (REASON_CREATED, REASON_DUPLICATE, REASON_OPERATION_REPLAY)
    return AdminOutcome(ok, "grant", KIND_COURSE, res.grant_id, res.operation_id,
                        res.reason, _hash(actor), class_id=cid,
                        class_outcome=res.reason)


def revoke_course_admin(session, actor, class_id: str, course_code: str, *,
                        operation_id: Optional[str] = None,
                        note: str = "", audit: bool = True,
                        validate_course: bool = False,
                        course_checker: Optional[CourseChecker] = None
                        ) -> AdminOutcome:
    """Remove a class's whole-course authorization.

    course_code validation is OFF by default here: a revoke must still work for
    a course that was retired from the authoritative set (otherwise the stale
    grant becomes impossible to clean up). Pass validate_course=True to force it.
    """
    op = _op_id(operation_id, "OPRC-")
    cid = canonical(str(class_id or ""))
    code = str(course_code or "").strip()

    allowed, why = _authorize_class(actor, cid)
    if not allowed:
        return _refuse(actor, "revoke", KIND_COURSE, op, why, cid)
    if not cid or not code:
        return _refuse(actor, "revoke", KIND_COURSE, op, "MISSING_PARAM", cid)

    if validate_course:
        checker = course_checker or _default_course_checker
        if not checker(code):
            return _refuse(actor, "revoke", KIND_COURSE, op,
                           REASON_COURSE_UNKNOWN, cid)

    res = revoke_course(session, cid, code, revoked_by=_actor_id(actor),
                        operation_id=op, note=note, audit=audit)
    ok = res.reason in (REASON_REMOVED, REASON_NOT_FOUND,
                        REASON_OPERATION_REPLAY)
    return AdminOutcome(ok, "revoke", KIND_COURSE, res.grant_id, res.operation_id,
                        res.reason, _hash(actor), class_id=cid,
                        class_outcome=res.reason)


# ---------------------------------------------------------------------------
# Material (single document)
# ---------------------------------------------------------------------------
def grant_material_admin(session, actor, class_id: str, doc_id: str, *,
                         course_code: str = "",
                         operation_id: Optional[str] = None,
                         note: str = "", audit: bool = True,
                         validate_doc: bool = True,
                         validate_course: bool = True,
                         doc_checker: Optional[DocChecker] = None,
                         course_checker: Optional[CourseChecker] = None,
                         library_db_path: Optional[str] = None
                         ) -> AdminOutcome:
    """Authorise ONE DOCUMENT for a class.

    course_code stays an AUDIT MIRROR only (never promoted into course_codes),
    so this call can never unlock a whole course.

    validate_doc=True is the production default: a doc_id that does not exist in
    the real teaching library is refused (reason=DOC_NOT_FOUND) with no row and
    no audit. Offline migrations may pass validate_doc=False - the caller must
    state why, because the resulting row is invisible to every retrieval query.
    """
    op = _op_id(operation_id, "OPAM-")
    cid = canonical(str(class_id or ""))
    doc = str(doc_id or "").strip()
    code = str(course_code or "").strip()

    allowed, why = _authorize_class(actor, cid)
    if not allowed:
        return _refuse(actor, "grant", KIND_MATERIAL, op, why, cid)
    if not cid or not doc:
        return _refuse(actor, "grant", KIND_MATERIAL, op, "MISSING_PARAM", cid)

    # The STORAGE layer requires course_code (it is the audit mirror on the
    # row), and this service must not invent one: a made-up mirror would be a
    # lie in the audit trail. So a material grant needs both references.
    if not code:
        return _refuse(actor, "grant", KIND_MATERIAL, op, "MISSING_PARAM", cid)
    if validate_course:
        checker = course_checker or _default_course_checker
        if not checker(code):
            return _refuse(actor, "grant", KIND_MATERIAL, op,
                           REASON_COURSE_UNKNOWN, cid)

    if validate_doc:
        checker = doc_checker or _default_doc_checker(library_db_path)
        try:
            exists = bool(checker(doc))
        except Exception as exc:  # unreadable library: cannot validate => refuse
            log.warning("authz admin doc validation failed (fail closed): "
                        "doc_id=%s error=%s", doc, type(exc).__name__)
            exists = False
        if not exists:
            return _refuse(actor, "grant", KIND_MATERIAL, op,
                           REASON_DOC_NOT_FOUND, cid)

    res = grant_material(session, cid, doc, code,
                         granted_by=_actor_id(actor), operation_id=op,
                         note=note, audit=audit)
    ok = res.reason in (REASON_CREATED, REASON_DUPLICATE, REASON_OPERATION_REPLAY)
    return AdminOutcome(ok, "grant", KIND_MATERIAL, res.grant_id, res.operation_id,
                        res.reason, _hash(actor), class_id=cid,
                        class_outcome=res.reason)


def revoke_material_admin(session, actor, class_id: str, doc_id: str, *,
                          operation_id: Optional[str] = None,
                          note: str = "", audit: bool = True,
                          validate_doc: bool = False,
                          doc_checker: Optional[DocChecker] = None,
                          library_db_path: Optional[str] = None
                          ) -> AdminOutcome:
    """Remove a class's single-document authorization. Idempotent.

    Matches (class_id, doc_id) only, so it can never cascade into the course
    grant. validate_doc defaults to False: a document that has been deleted from
    the teaching library must still be revocable.
    """
    op = _op_id(operation_id, "OPRM-")
    cid = canonical(str(class_id or ""))
    doc = str(doc_id or "").strip()

    allowed, why = _authorize_class(actor, cid)
    if not allowed:
        return _refuse(actor, "revoke", KIND_MATERIAL, op, why, cid)
    if not cid or not doc:
        return _refuse(actor, "revoke", KIND_MATERIAL, op, "MISSING_PARAM", cid)

    if validate_doc:
        checker = doc_checker or _default_doc_checker(library_db_path)
        try:
            if not bool(checker(doc)):
                return _refuse(actor, "revoke", KIND_MATERIAL, op,
                               REASON_DOC_NOT_FOUND, cid)
        except Exception:
            return _refuse(actor, "revoke", KIND_MATERIAL, op,
                           REASON_DOC_NOT_FOUND, cid)

    res = revoke_material(session, cid, doc, revoked_by=_actor_id(actor),
                          operation_id=op, note=note, audit=audit)
    ok = res.reason in (REASON_REMOVED, REASON_NOT_FOUND,
                        REASON_OPERATION_REPLAY)
    return AdminOutcome(ok, "revoke", KIND_MATERIAL, res.grant_id, res.operation_id,
                        res.reason, _hash(actor), class_id=cid,
                        class_outcome=res.reason)


# ---------------------------------------------------------------------------
# read-only helpers
# ---------------------------------------------------------------------------
def _actor_id(actor) -> str:
    """Plaintext actor id for the granted_by column (audit stores only a hash)."""
    uid = getattr(actor, "user_id", "") or "UNKNOWN-ACTOR"
    return str(uid)


def _hash(actor) -> str:
    fn = getattr(actor, "user_hash", None)
    if callable(fn):
        return fn()
    from hashlib import sha256
    return sha256(_actor_id(actor).encode("utf-8")).hexdigest()[:12]


def list_grants(session, *, class_id: Optional[str] = None) -> Dict[str, List[Dict[str, Any]]]:
    """Read-only inventory for the /authorization view (admin only, by caller)."""
    cq = select(CourseGrantRow)
    mq = select(MaterialGrantRow)
    if class_id:
        cid = canonical(str(class_id))
        cq = cq.where(CourseGrantRow.class_id == cid)
        mq = mq.where(MaterialGrantRow.class_id == cid)
    courses = [{"grant_id": r.grant_id, "class_id": r.class_id,
                "course_code": r.course_code, "operation_id": r.operation_id,
                "granted_by": r.granted_by, "granted_at": r.granted_at}
               for r in session.execute(cq.order_by(CourseGrantRow.id)).scalars()]
    materials = [{"grant_id": r.grant_id, "class_id": r.class_id,
                  "doc_id": r.doc_id, "course_code": r.course_code,
                  "operation_id": r.operation_id, "granted_by": r.granted_by,
                  "granted_at": r.granted_at}
                 for r in session.execute(mq.order_by(MaterialGrantRow.id)).scalars()]
    return {"courses": courses, "materials": materials}


__all__ = [
    "AdminOutcome",
    "grant_course_admin", "revoke_course_admin",
    "grant_material_admin", "revoke_material_admin",
    "list_grants",
    "AUTHORITATIVE_COURSE_CODES", "default_library_db_path",
    "DocChecker", "CourseChecker",
    "REASON_CREATED", "REASON_REMOVED", "REASON_DUPLICATE", "REASON_NOT_FOUND",
    "REASON_OPERATION_REPLAY", "REASON_FAIL_AUTHZ", "REASON_DOC_NOT_FOUND",
    "REASON_COURSE_UNKNOWN", "REASON_CLASS_OUT_OF_SCOPE",
]
