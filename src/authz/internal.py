"""Compatibility re-export of the ONE controlled internal credential (PHASE-02 R3).

The authoritative definition now lives in `src/contracts/internal_scope.py`, so
that `src/library` (retrieval) can depend on the contract layer WITHOUT depending
on `src/authz`, and `is_internal_scope()` can be a strict `isinstance` check.

This module keeps the historical public API intact:
    from src.authz.internal import (InternalSystemScope, internal_scope,
                                   is_internal_scope, INTERNAL_MARKER_ATTR)
    from src.authz import InternalSystemScope, internal_scope, is_internal_scope

RAG-AUTHZ-HARDEN-03 §1.1 background
-----------------------------------
Before this round, a material scope of `None` meant "no authorization filter"
in scope_conditions(), i.e. full-library visibility — a fail-OPEN default in the
shape of a missing argument. None is now fail CLOSED (`and 0 `). The legitimate
need that None used to serve — offline maintenance tooling that must read the
whole library — is expressed by an EXPLICIT, NAMED, unforgeable object instead:

    internal_scope("re-indexing assets/real/library.db after schema bump")

Every property is chosen so that this object cannot be produced by accident,
cannot be confused with an empty scope, and leaves an audit trail:

  * a non-empty reason is REQUIRED - "internal maintenance" is a claim that
    somebody must be able to justify later;
  * empty is False (a sticky empty=True would render "and 0 " and defeat the
    purpose);
  * internal is True, a distinct marker no ordinary MaterialScope carries;
  * it is NOT a MaterialScope subclass;
  * it is the ONLY type `is_internal_scope()` accepts (R3: no duck typing).

USAGE BOUNDARY (statically scanned by tests/unit/test_authz_hardening.py)
-------------------------------------------------------------------------
ONLY offline maintenance entry points may call internal_scope():
    scripts/library/*, scripts/probe_ingest*, scripts/convert_*, and unit tests.
If the symbol appears in src/api/, src/agent/ or src/rag/ (except the documented
pass-through in src/rag/source.py), the request path has a full-library bypass
and the scan must FAIL.

RENDERING CONTRACT (must not drift from the contract module)
-----------------------------------------------------------
    scope_conditions(internal_scope(...)) -> ("", [])   # no filter, INTENTIONAL
    scope_conditions(None)                -> ("and 0 ", [])  # fail closed
    scope_conditions(MaterialScope(empty=True)) -> ("and 0 ", [])
    scope_conditions(<forged internal=True object>) -> ("and 0 ", [])  # R3
"""
from __future__ import annotations

# Re-export from the single controlled contract module. No local definitions:
# two definitions would make isinstance() checks disagree and reopen R3.
from src.contracts.internal_scope import (
    INTERNAL_MARKER_ATTR,
    MATERIAL_SCOPE_CONTRACT_VERSION,
    KP_SOURCE_NEEDS_REVIEW,
    KP_SOURCE_VERIFIED,
    InternalSystemScope,
    internal_scope,
    is_internal_scope,
)

__all__ = [
    "InternalSystemScope", "internal_scope", "is_internal_scope",
    "INTERNAL_MARKER_ATTR", "MATERIAL_SCOPE_CONTRACT_VERSION",
    "KP_SOURCE_VERIFIED", "KP_SOURCE_NEEDS_REVIEW",
]
