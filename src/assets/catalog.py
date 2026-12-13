"""资产目录与合规复用门禁 / Asset catalog & compliance reuse gate.

业务问题 / Problem: 盘点出的 36,283 个资产授权状态全部 "待人工确认"、敏感检查
全部 "未检查"，因此任何"复用/下发到课程"的写操作都必须被硬门禁拦截，直到人工
确认完成；已授权且已复核的资产复用要留溯源（内容哈希 + 时间 + 审计行）。
本地替代 / LOCAL SUBSTITUTE: 纯内存字典实现的目录，无 SQLAlchemy/无真实数据库；
复用写入在单个逻辑事务里同时落"复用记录 + 审计行"，支持 before_commit /
after_commit 故障注入以验证原子性。TrustedContext 由服务端注入（可选），显式鉴权。
"""
from __future__ import annotations
import hashlib
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple
from src.contracts import ContractError, FailCode, TrustedContext
from .models import AssetCatalogEntry, AssetMeta, ReuseRecord
from .annotate import auto_annotate

SENSITIVE_MANIFEST_FIELDS = frozenset({
    "authorization_status", "sensitive_check_status", "source_note", "confidence", "rule_hits",
})


class AssetCatalog:
    """内存资产目录（本地替代），不接触任何真实素材文件。"""

    def __init__(self) -> None:
        self._metas: Dict[str, AssetMeta] = {}
        self._entries: Dict[str, AssetCatalogEntry] = {}
        self._reuse_by_key: Dict[Tuple[str, str], ReuseRecord] = {}
        self._reuses: List[ReuseRecord] = []
        self._audit_log: List[Dict[str, str]] = []

    def register(self, asset_meta: AssetMeta) -> AssetMeta:
        if not isinstance(asset_meta, AssetMeta):
            raise ContractError(FailCode.FAIL_SCHEMA, "register expects AssetMeta")
        if asset_meta.asset_id in self._metas:
            raise ContractError(FailCode.FAIL_DUPLICATE_OPERATION, "asset_id already registered: " + asset_meta.asset_id)
        self._metas[asset_meta.asset_id] = asset_meta
        self._entries[asset_meta.asset_id] = AssetCatalogEntry.from_parts(asset_meta, auto_annotate(asset_meta))
        return asset_meta

    def annotate_all(self) -> List[AssetCatalogEntry]:
        for aid in sorted(self._metas):
            self._entries[aid] = AssetCatalogEntry.from_parts(self._metas[aid], auto_annotate(self._metas[aid]))
        return [self._entries[aid] for aid in sorted(self._entries)]

    def get(self, asset_id: str) -> Optional[AssetCatalogEntry]:
        return self._entries.get(asset_id)

    def search(self, query: str = "", tags: Optional[List[str]] = None, authorized_only: bool = True) -> List[AssetCatalogEntry]:
        q = (query or "").strip().lower()
        required = [str(t) for t in (tags or [])]
        out: List[AssetCatalogEntry] = []
        for aid in sorted(self._entries):
            e = self._entries[aid]
            if authorized_only and e.authorization_status != "已授权":
                continue
            haystack = " ".join([
                e.asset_id, e.filename, e.course_code,
                " ".join(e.tags), " ".join(e.auto_tags),
            ]).lower()
            if q and q not in haystack:
                continue
            tagset = set(e.tags) | set(e.auto_tags)
            if required and not all(t in tagset for t in required):
                continue
            out.append(e)
        return out

    def reuse(self, asset_id: str, target: str, *, ctx: Optional[TrustedContext] = None, fault: str = "") -> ReuseRecord:
        entry = self._entries.get(asset_id)
        if entry is None:
            raise ContractError(FailCode.FAIL_NOT_FOUND, "asset not registered: " + str(asset_id))
        # 显式服务端身份鉴权：TrustedContext 由 API 层注入，绝不从调用方输入构造。
        if ctx is not None and not ctx.is_teacher():
            raise ContractError(FailCode.FAIL_AUTHZ, "only teacher/admin may reuse teaching image assets")
        # HARD GATE: 模拟真实 36,283 个待确认资产，未授权/未复核一律拒绝。
        if entry.authorization_status != "已授权" or entry.sensitive_check_status != "已复核":
            raise ContractError(
                FailCode.FAIL_AUTHZ,
                "asset blocked by compliance gate: authorization_status=%s, sensitive_check_status=%s (real inventory: 36283 pending items)"
                % (entry.authorization_status, entry.sensitive_check_status),
            )
        key = (asset_id, str(target))
        if key in self._reuse_by_key:
            return self._reuse_by_key[key]
        rid = "reuse-" + hashlib.sha256(("%s|%s" % (asset_id, target)).encode("utf-8")).hexdigest()[:16]
        created = datetime.now(timezone.utc).isoformat(timespec="seconds")
        record = ReuseRecord(
            reuse_id=rid,
            asset_id=asset_id,
            target=str(target),
            sha256_of_asset=entry.sha256,
            created_at=created,
            authorized_at_reuse=True,
        )
        audit = {
            "audit_id": "audit-" + rid,
            "operation_id": rid,
            "asset_id": asset_id,
            "target": str(target),
            "action": "asset_reuse",
            "created_at": created,
        }
        if fault == "before_commit":
            raise ContractError(FailCode.FAIL_DB, "injected before_commit fault: reuse record + audit rolled back")
        # 单事务：复用记录与审计行同时落库（此处为内存字典）。
        self._reuse_by_key[key] = record
        self._reuses.append(record)
        self._audit_log.append(audit)
        if fault == "after_commit":
            raise ContractError(FailCode.FAIL_DB, "injected after_commit fault: committed but response lost")
        return record

    def list_reuses(self) -> List[ReuseRecord]:
        return list(self._reuses)

    def audit_log(self) -> List[Dict[str, str]]:
        return [dict(a) for a in self._audit_log]

    def export_manifest(self) -> List[Dict[str, object]]:
        """面向未来 CSV 的安全清单：不含敏感字段、不含真实路径。"""
        rows: List[Dict[str, object]] = []
        for aid in sorted(self._entries):
            e = self._entries[aid]
            row: Dict[str, object] = {
                "asset_id": e.asset_id,
                "filename": e.filename,
                "media_type": e.media_type,
                "width": e.width,
                "height": e.height,
                "shape_count": e.shape_count,
                "palette": ", ".join(e.palette),
                "tags": ", ".join(e.tags),
                "auto_tags": ", ".join(e.auto_tags),
                "course_code": e.course_code,
                "sha256": e.sha256,
            }
            if set(row) & SENSITIVE_MANIFEST_FIELDS:
                raise ContractError(FailCode.FAIL_SCHEMA, "manifest would leak sensitive fields")
            rows.append(row)
        return rows

    def stats(self) -> Dict[str, int]:
        out: Dict[str, int] = {"待人工确认": 0, "已授权": 0, "已拒绝": 0}
        for aid in sorted(self._metas):
            out[self._metas[aid].authorization_status] += 1
        return out
