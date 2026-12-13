"""Server-injected trusted identity. Never constructed from tool input."""
from dataclasses import dataclass
from hashlib import sha256
from typing import Any, Dict, FrozenSet, Iterable, List, Tuple
from .class_ids import canonical
from .enums import Role
from ..shared.hashing import user_hash

IDENTITY_FIELDS: FrozenSet[str] = frozenset({
    "user_id", "role", "tenant_id", "class_scope_ids", "trace_id", "request_id",
})


@dataclass(frozen=True)
class TrustedContext:
    """Immutable identity built by the API/session layer at request entry.

    class_scope_ids is stored as an immutable tuple internally but is a list in
    JSON/Trace, per docs/specs/contract-dictionary.md §1.
    """
    user_id: str
    role: Role
    tenant_id: str
    class_scope_ids: Tuple[str, ...]
    trace_id: str
    request_id: str

    @classmethod
    def from_session(
        cls,
        user_id: str,
        role: Any,
        tenant_id: str,
        class_scope_ids: Iterable[str],
        trace_id: str,
        request_id: str,
    ) -> "TrustedContext":
        if not user_id or not tenant_id or not trace_id or not request_id:
            raise ValueError("user_id, tenant_id, trace_id, request_id are required")
        r = role if isinstance(role, Role) else Role(str(role))
        return cls(
            user_id=str(user_id),
            role=r,
            tenant_id=str(tenant_id),
            class_scope_ids=tuple(str(c) for c in class_scope_ids),
            trace_id=str(trace_id),
            request_id=str(request_id),
        )

    def has_class(self, class_id: str) -> bool:
        """True only if the class is inside this server-injected scope.

        Round-10 / A3: 同一个班在历史数据里有多个编号（C1-SYN 与
        CLASS-SYN-BUS-1）。比较前两边都过 canonical()，因此授权判定与「库里
        存的是哪种写法」无关。这不扩大权限：别名只映射到**同一个班**，未知
        编号原样保留，仍然互不相等；跨班请求依旧 False。
        """
        target = canonical(str(class_id or ""))
        return any(canonical(str(c)) == target for c in self.class_scope_ids)

    def is_teacher(self) -> bool:
        return self.role in (Role.TEACHER, Role.ADMIN)

    def user_hash(self) -> str:
        """脉敏用户标识：sha256 前 12 位。

        W1: 实现收归 src.shared.hashing.user_hash（与另两处逐字节一致）。
        对正常输入结果完全相同，因此历史 Trace / 审计记录不受影响。
        """
        return user_hash(self.user_id)

    def masked(self) -> Dict[str, Any]:
        """Trace/whitelist form: no plaintext user_id, no name, no credentials."""
        return {
            "user_hash": self.user_hash(),
            "tenant_id": self.tenant_id,
            "class_scope_ids": list(self.class_scope_ids),
            "role": self.role.value,
        }
