"""唯一受控类型：显式内部维护凭据 / InternalSystemScope (PHASE-02 R3).

安全背景（本模块存在的理由）
----------------------------
在此之前，`scope_conditions` / `scope_admits` / `_is_unfiltered` /
`RealLibraryRAGService._scope_empty` / `_authz_reason` 都用
`getattr(scope, "internal", False)` 做鸭子类型判定。任何随手构造的、带
`internal=True` 且 `empty=False` 的对象（普通类 / dataclass / SimpleNamespace /
MaterialScope 子类 / mock）都能取得「无 WHERE 片段」= 全库视图。请求路径上只要
有一次对象构造边界没兜住，就是一次静默的全库越权。

本模块把「内部特权」收口为**唯一可校验的具名类型**：

    is_internal_scope(value) = isinstance(value, InternalSystemScope)

除此之外没有任何分支、任何属性组合可以代表内部特权。检索层只依赖 contracts
契约层（`src.contracts.internal_scope`），不反向依赖 `src.authz`，因此离线
维护工具与请求路径共用同一个、不可伪造的类型判定。

使用边界（静态扫描锁定）
------------------------
只有离线维护入口（`scripts/library/*` 等）与单元测试可以调用
`internal_scope(reason)`。`src/api` / `src/agent` / `src/rag` 的请求路径
不得 import 或构造该符号——既有
`tests/unit/test_authz_hardening.py::test_h2_no_internal_scope_in_request_paths`
用 AST 穷举这三个符号名。`src/rag/library_service.py` 因此**不直接**引用本模块
符号，而是通过 `scope_conditions()` 的 ("", []) 渲染结果判断，口径与 SQL 侧
严格一致、且不会引入被扫描的标识符。

兼容性
------
`src/authz/internal.py` 从本模块 re-export，保持
`src.authz.internal` / `src.authz` 的公开 API（InternalSystemScope、
internal_scope、is_internal_scope、INTERNAL_MARKER_ATTR）不变，既有测试零回归。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

# 契约版本常量在 contracts 层自持一份，避免 contracts -> authz 的反向依赖。
# 值必须与 authz.scope.MATERIAL_SCOPE_CONTRACT_VERSION 保持一致；测试会锁住这一点。
MATERIAL_SCOPE_CONTRACT_VERSION = "material-scope-v1"

#: 历史遗留的标记属性名（保留为常量，供文档/审计引用；判定不再依赖它）。
INTERNAL_MARKER_ATTR = "internal"

#: 唯一允许的两个审核状态。检索层只认 VERIFIED；NEEDS_REVIEW 一律 fail closed。
KP_SOURCE_VERIFIED = "VERIFIED"
KP_SOURCE_NEEDS_REVIEW = "NEEDS_REVIEW"


@dataclass(frozen=True)
class InternalSystemScope:
    """Whole-library access on behalf of an OFFLINE maintenance tool.

    Not a MaterialScope: it carries `internal=True` and a mandatory audit
    `reason`, and it is never constructed from request input. It is the ONLY
    object `is_internal_scope()` accepts; a look-alike is not sufficient.
    """
    reason: str
    #: Always True. A caller cannot flip it to False / turn it into a normal scope.
    internal: bool = True
    empty: bool = False

    def __post_init__(self) -> None:
        # A nameless internal credential is unauditable, so it is not allowed.
        # ValueError (not assert) because asserts vanish under python -O.
        r = "" if self.reason is None else str(self.reason).strip()
        if not r:
            raise ValueError("internal_scope requires a non-empty reason "
                             "(internal access must be auditable)")
        object.__setattr__(self, "reason", r)
        if self.internal is not True:
            raise ValueError("InternalSystemScope is always internal=True")
        if self.empty is not False:
            raise ValueError("InternalSystemScope is never empty; "
                             "use MaterialScope(empty=True) to fail closed")

    # --- read-only shape shared with MaterialScope consumers ---------------
    @property
    def contract_version(self) -> str:
        return MATERIAL_SCOPE_CONTRACT_VERSION

    @property
    def class_ids(self) -> Tuple[str, ...]:
        return ()

    @property
    def course_codes(self) -> Tuple[str, ...]:
        return ()

    @property
    def doc_ids(self) -> Tuple[str, ...]:
        return ()

    @property
    def shared_doc_ids(self) -> Tuple[str, ...]:
        return ()

    @property
    def granted_doc_ids(self) -> Tuple[str, ...]:
        return ()

    def admits_doc(self, doc_id: Any, course_code: Optional[Any] = None) -> bool:
        """Internal maintenance sees every document; that IS the capability."""
        return True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "contract_version": MATERIAL_SCOPE_CONTRACT_VERSION,
            "class_ids": [],
            "course_codes": [],
            "doc_ids": [],
            "shared_doc_ids": [],
            "empty": False,
            "internal": True,
            "reason": self.reason,
        }

    def __bool__(self) -> bool:
        return True


def internal_scope(reason: str) -> InternalSystemScope:
    """Factory for the explicit internal credential (offline tooling only)."""
    return InternalSystemScope(reason=reason)


def is_internal_scope(value: Any) -> bool:
    """STRICT type check: the ONLY full-library capability is this exact type.

    Deliberately NOT duck-typed: `getattr(value, "internal", False)` used to let
    any forged object claim the capability (R3 root cause). There is no
    attribute-based fallback, no subclass allowance beyond normal isinstance,
    and no allow-list of "friendly" shapes. Unknown / broken / forged objects
    return False and are therefore rendered as `and 0 ` (fail closed).
    """
    return isinstance(value, InternalSystemScope)


__all__ = [
    "InternalSystemScope", "internal_scope", "is_internal_scope",
    "INTERNAL_MARKER_ATTR", "MATERIAL_SCOPE_CONTRACT_VERSION",
    "KP_SOURCE_VERIFIED", "KP_SOURCE_NEEDS_REVIEW",
]
