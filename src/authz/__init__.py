"""Material authorization (RAG-REAL-AUTHZ-02).

ONE authority for "which class may read which course material".

Contract (stable, consumed by src/rag and src/library; do not change shape
without bumping MATERIAL_SCOPE_CONTRACT_VERSION):

    MaterialScope(class_ids, course_codes, doc_ids, shared_doc_ids, empty)

    resolve_material_scope(session, ctx) -> MaterialScope
        Server-side only: reads ONLY ctx.class_scope_ids. No client parameter
        can widen it. Anything unexpected (no session, empty class scope,
        missing/absent table, DB error) resolves to an EMPTY scope, i.e. zero
        hits. Fail closed, never "allow everything".

    grant_course / grant_material / share_material -> GrantOutcome
        Idempotent writes with a unique operation_id and an audit row written
        in the SAME transaction as the grant.

LAYERING: this package depends on src/contracts and src/persistence only. It
must NOT import src/rag, src/library or src/api (the dependency points the
other way: retrieval consumes a MaterialScope value).
"""
from .scope import (
    MaterialScope,
    authz_startup_warning,
    empty_scope,
    material_scope_provisioned,
    resolve_material_scope,
    MATERIAL_SCOPE_CONTRACT_VERSION,
    ALL_CLASSES_SCOPE,
)
from .grants import (
    GrantOutcome,
    RevokeOutcome,
    grant_course,
    grant_material,
    revoke_course,
    revoke_material,
    share_material,
)
from .internal import (
    InternalSystemScope,
    internal_scope,
    is_internal_scope,
)

__all__ = [
    "MaterialScope", "empty_scope", "material_scope_provisioned",
    "resolve_material_scope", "authz_startup_warning",
    "MATERIAL_SCOPE_CONTRACT_VERSION", "ALL_CLASSES_SCOPE",
    "GrantOutcome", "RevokeOutcome",
    "grant_course", "grant_material", "share_material",
    "revoke_course", "revoke_material",
    # internal maintenance credential - offline tooling only (§1.1)
    "InternalSystemScope", "internal_scope", "is_internal_scope",
]
