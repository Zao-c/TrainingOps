"""MaterialScope value object + the ONE resolver.

Why a value object
------------------
Retrieval must filter *inside* SQL ("FILTER BEFORE RANK") because post-filtering
a top-k list leaks relevance: a class would learn that 10 hits existed and only
8 were shown. A plain, session-free value object is what makes that possible:
the retrieval layer receives the four tuples and pushes them into WHERE, without
knowing anything about grant tables or holding a live Session.

Why empty=True exists
---------------------
The failure mode that matters is "authorization could not be determined, so we
searched everything". That must be impossible to express by accident. Hence:
  * empty is derived (three tuples all empty => empty=True) - it cannot be
    "forgotten" by a caller that builds the scope by hand;
  * empty=True is sticky (passing empty=True always wins), usable as a kill
    switch;
  * every error path in resolve_material_scope() returns an empty scope rather
    than raising or widening.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, Optional, Tuple

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from ..contracts.class_ids import canonical, expand_scope
from ..persistence.models import CourseGrantRow, MaterialGrantRow, MaterialShareRow

#: Bump when the MaterialScope shape or its resolution rules change.
MATERIAL_SCOPE_CONTRACT_VERSION = "material-scope-v1"

#: The only share scope that is honoured today. Unknown values grant nothing.
ALL_CLASSES_SCOPE = "all_classes"


def _dedupe(values: Iterable[Any]) -> Tuple[str, ...]:
    """Order-preserving de-duplication of non-empty strings."""
    out = []
    seen = set()
    for v in values or ():
        s = "" if v is None else str(v)
        if not s or s in seen:
            continue
        seen.add(s)
        out.append(s)
    return tuple(out)


@dataclass(frozen=True)
class MaterialScope:
    """Immutable, session-free authorization scope for course material.

    course_codes   whole courses this class may read   -> d.course_code IN (...)
    doc_ids        single documents explicitly granted -> d.doc_id IN (...)
    shared_doc_ids documents explicitly shared to all  -> d.doc_id IN (...)
    class_ids      the classes this scope was built from (AUDIT ONLY - being
                   listed here grants nothing by itself)
    empty          True => the caller must return ZERO hits (never "all")
    """
    class_ids: Tuple[str, ...] = ()
    course_codes: Tuple[str, ...] = ()
    doc_ids: Tuple[str, ...] = ()
    shared_doc_ids: Tuple[str, ...] = ()
    empty: bool = False

    def __post_init__(self) -> None:
        # Normalise every field: tuples of non-empty strings, de-duplicated.
        # Hand-built scopes get the same guarantees as resolved ones - a list or
        # None must not silently become "no filter" downstream.
        object.__setattr__(self, "class_ids", _dedupe(self.class_ids))
        object.__setattr__(self, "course_codes", _dedupe(self.course_codes))
        object.__setattr__(self, "doc_ids", _dedupe(self.doc_ids))
        object.__setattr__(self, "shared_doc_ids", _dedupe(self.shared_doc_ids))
        granted_anything = bool(self.course_codes or self.doc_ids or self.shared_doc_ids)
        # Sticky: explicit True always wins; derived True when nothing granted.
        object.__setattr__(self, "empty", bool(self.empty) or not granted_anything)

    # --- derived helpers (read-only, keep MaterialScope a pure value object) ---
    @property
    def contract_version(self) -> str:
        return MATERIAL_SCOPE_CONTRACT_VERSION

    @property
    def granted_doc_ids(self) -> Tuple[str, ...]:
        """doc_ids + shared_doc_ids (may overlap; callers use IN semantics)."""
        return _dedupe(list(self.doc_ids) + list(self.shared_doc_ids))

    def admits_doc(self, doc_id: str, course_code: Optional[str] = None) -> bool:
        """One-document membership test, mirroring the SQL predicate exactly."""
        if self.empty:
            return False
        d = "" if doc_id is None else str(doc_id)
        if not d:
            return False
        if d in self.doc_ids or d in self.shared_doc_ids:
            return True
        return bool(course_code) and str(course_code) in self.course_codes

    def to_dict(self) -> Dict[str, Any]:
        return {
            "contract_version": MATERIAL_SCOPE_CONTRACT_VERSION,
            "class_ids": list(self.class_ids),
            "course_codes": list(self.course_codes),
            "doc_ids": list(self.doc_ids),
            "shared_doc_ids": list(self.shared_doc_ids),
            "empty": self.empty,
        }

    def __bool__(self) -> bool:
        # Never let "if scope:" accidentally mean something different from
        # "if not scope.empty:". Same predicate, one meaning.
        return not self.empty


def empty_scope(ctx: Any = None) -> MaterialScope:
    """The fail-closed scope: zero hits, audit trail of the classes considered."""
    scope_ids: Tuple[str, ...] = ()
    if ctx is not None:
        try:
            scope_ids = _dedupe(canonical(str(c)) for c in (ctx.class_scope_ids or ()))
        except Exception:  # pragma: no cover - defensive: a broken ctx is still empty
            scope_ids = ()
    return MaterialScope(class_ids=scope_ids, empty=True)


def material_scope_provisioned(session) -> bool:
    """Is the authorization subsystem CONFIGURED at all?

    OBSERVATION ONLY - it must never be used as an allow-branch.

    A deployment has three states, and they must not be confused:

      * not provisioned  - the grant tables are empty. Retrieval is still STRICT:
        an empty table means "this class has no grant", i.e. zero hits. Reporting
        authz_provisioned=false is how an operator learns the subsystem needs
        configuration; it is NOT permission to fall back to "show everything".
        SAFE != authorised, and an unconfigured deployment is the most dangerous
        case to widen.
      * provisioned      - at least one grant/share exists anywhere. Nothing
        changes for the caller: the per-class answer is still MaterialScope.empty.
      * unknown/error    - no session, missing table, DB failure => False (again,
        never "assume yes").

    This function returns "provisioned at all", never "provisioned for this
    class": the per-class answer is MaterialScope.empty, and conflating the two
    would turn a deployment-wide observation into a per-class bypass.
    Callers may surface it in health / response metadata / trace, nothing else.

    Read-only; exactly one SELECT count(*) per call.
    """
    if session is None:
        return False
    try:
        for model in (CourseGrantRow, MaterialGrantRow, MaterialShareRow):
            if int(session.execute(
                    select(func.count()).select_from(model)).scalar_one()) > 0:
                return True
        return False
    except SQLAlchemyError:
        # Missing table / broken connection: NOT provisioned, never "assume yes".
        return False
    except Exception:  # pragma: no cover - defensive
        return False


#: Health/startup warning token: the deployment has no grants at all.
NO_GRANTS_CONFIGURED = "NO_GRANTS_CONFIGURED"


def authz_startup_warning(session) -> Optional[str]:
    """Startup observation: "grants are not configured" or None.

    Contract (RAG-AUTHZ-HARDEN-03 §6.2) - OBSERVATION ONLY:
      * returns "NO_GRANTS_CONFIGURED" when all three grant tables are empty;
      * returns None when at least one grant/share exists;
      * returns None on any error (a broken DB is not the same claim as
        "configured", and this function must never crash a health endpoint).

    It has NO allow branch anywhere. An unconfigured deployment still resolves
    to MaterialScope.empty=True for every caller, i.e. zero hits. The warning
    exists so an operator learns to configure grants - it is not permission to
    fall back to "show everything", and tests/unit/test_authz_hardening.py
    asserts the two are independent.
    """
    if session is None:
        return None
    try:
        # Count DIRECTLY instead of reusing material_scope_provisioned(), which
        # maps a broken connection to False. "I could not look" must not be
        # reported as "nothing configured": that would send an operator hunting
        # for a configuration problem that does not exist.
        for model in (CourseGrantRow, MaterialGrantRow, MaterialShareRow):
            if int(session.execute(
                    select(func.count()).select_from(model)).scalar_one()) > 0:
                return None
        return NO_GRANTS_CONFIGURED
    except SQLAlchemyError:
        return None          # unknown, not "unconfigured"
    except Exception:  # pragma: no cover - defensive, health must not raise
        return None


def resolve_material_scope(session, ctx) -> MaterialScope:
    """Resolve the caller's material scope from SERVER-SIDE identity only.

    session : SQLAlchemy Session on the core DB, or None.
    ctx     : src.contracts.identity.TrustedContext.

    The signature deliberately has no class/doc/course parameter: a client
    cannot ask for a wider scope because there is nowhere to put the request.

    Every degenerate case is fail-closed:
      * ctx is None / has no class_scope_ids  -> empty
      * session is None                       -> empty
      * tables missing or any DB error        -> empty
    """
    if ctx is None or session is None:
        return empty_scope(ctx)

    raw_scope = getattr(ctx, "class_scope_ids", ()) or ()
    class_ids = _dedupe(canonical(str(c)) for c in raw_scope)
    if not class_ids:
        return empty_scope(ctx)

    # Write side stores canonical() ids; read side must also match rows written
    # before the alias was unified (CLASS-SYN-BUS-1 vs C1-SYN). expand_scope()
    # only adds aliases of classes ALREADY in scope, so it cannot widen access.
    lookup_ids = _dedupe(expand_scope(class_ids))

    try:
        course_codes = _dedupe(session.execute(
            select(CourseGrantRow.course_code)
            .where(CourseGrantRow.class_id.in_(lookup_ids))
            .order_by(CourseGrantRow.id)
        ).scalars().all())

        doc_ids = _dedupe(session.execute(
            select(MaterialGrantRow.doc_id)
            .where(MaterialGrantRow.class_id.in_(lookup_ids))
            .order_by(MaterialGrantRow.id)
        ).scalars().all())

        shared_doc_ids = _dedupe(session.execute(
            select(MaterialShareRow.doc_id)
            .where(MaterialShareRow.scope == ALL_CLASSES_SCOPE)
            .order_by(MaterialShareRow.id)
        ).scalars().all())
    except SQLAlchemyError:
        # A schema that predates this feature, a dropped connection, anything:
        # the only safe answer is "you may read nothing".
        return empty_scope(ctx)
    except Exception:  # pragma: no cover - never let resolution crash a request
        return empty_scope(ctx)

    return MaterialScope(class_ids=class_ids, course_codes=course_codes,
                         doc_ids=doc_ids, shared_doc_ids=shared_doc_ids,
                         empty=False)