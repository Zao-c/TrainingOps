"""Opt-in T3 routes. Only the authenticated student can read or refresh their profile."""
from __future__ import annotations

from urllib.parse import parse_qs

from src.contracts import ContractError, FailCode, IDENTITY_FIELDS, Role, TrustedContext
from src.contracts.class_ids import canonical
from src.memory.autodream import AutoDreamConsolidator
from src.memory.hard_facts import HardFactsReader
from src.memory.ledger import MemoryLedger
from src.memory.schemas import MemoryScope, StudentMemoryProfile


PROFILE_ROUTE = ("GET", "/api/memory/profile")
CONSOLIDATE_ROUTE = ("POST", "/api/memory/consolidate")
_IDENTITY_OVERRIDE_FIELDS = IDENTITY_FIELDS | {"student_id", "student_user_id"}


class MemoryHandlers:
    def __init__(self, engine, core_session_factory, business_session_factory):
        self.ledger = MemoryLedger(engine)
        self.hard_facts = HardFactsReader(core_session_factory, business_session_factory)
        self.consolidator = AutoDreamConsolidator(self.ledger, hard_facts_reader=self.hard_facts)

    def dispatch(self, method: str, pathname: str, raw_query: str,
                 ctx: TrustedContext, body: dict):
        route = (method, pathname)
        if route not in (PROFILE_ROUTE, CONSOLIDATE_ROUTE):
            return None

        scope = self._authorized_scope(ctx, parse_qs(raw_query, keep_blank_values=True), body)
        if route == PROFILE_ROUTE:
            profile = self.ledger.profile(scope) or StudentMemoryProfile(**scope.model_dump())
            profile = profile.model_copy(update={"hard_facts_ref": self.hard_facts(scope)})
            return 200, {"ok": True, "profile": profile.model_dump(mode="json", exclude={"resolved_items"})}

        result = self.consolidator.consolidate(scope)
        return 200, {"ok": True, **result.model_dump(mode="json", exclude={"profile": {"resolved_items"}})}

    @staticmethod
    def _authorized_scope(ctx: TrustedContext, query: dict, body: dict) -> MemoryScope:
        fields = query.keys() | body.keys()
        if ctx.role != Role.STUDENT or fields & _IDENTITY_OVERRIDE_FIELDS:
            raise ContractError(FailCode.FAIL_AUTHZ, "memory access requires the student's own session")
        if fields - {"class_id"}:
            raise ContractError(FailCode.FAIL_SCHEMA, "class_id is the only supported memory parameter")

        classes = [*query.get("class_id", [])]
        if "class_id" in body:
            classes.append(body["class_id"])
        if any(not isinstance(value, str) or not value.strip() for value in classes):
            raise ContractError(FailCode.FAIL_SCHEMA, "class_id must be a nonempty string")
        if any(not ctx.has_class(value) for value in classes):
            raise ContractError(FailCode.FAIL_AUTHZ, "class is outside the student's authorized scope")

        allowed = {canonical(value) for value in ctx.class_scope_ids if value}
        if not allowed:
            raise ContractError(FailCode.FAIL_AUTHZ, "the student session has no class scope")
        selected = {canonical(value) for value in classes} if classes else allowed
        if len(selected) != 1:
            raise ContractError(FailCode.FAIL_SCHEMA, "select one authorized class_id")
        return MemoryScope(tenant_id=ctx.tenant_id, user_id=ctx.user_id, class_id=selected.pop())
