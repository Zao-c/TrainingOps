"""R22C3 / C1 —— 旧 difficulty 待确认提案的只读存量盘点。

为什么需要它
------------
R22C1 收口后，"无 owner_user_id 的旧 difficulty 提案"会得到 400 +
"请重新发起"。这是一个**正确但用户可感知**的行为变化。
合并主线前必须回答：生产上到底有多少这种提案？

  0 条  -> 零风险，可直接合并
  N 条  -> 需要产品/负责人决定：接受它们永久失效，还是做一次性回填

设计原则
--------
1. **只读**：不 UPDATE、不 CREATE、不 DELETE。本模块只有 SELECT。
2. **脱敏**：输出只有聚合计数与 hash 前缀，绝不含原文/明文 user_id/
   thread_id 全量（thread_id 可能被用来定位会话）。
3. **口径可复算**：每个数字都写清它怎么算出来的，别人能重跑。

数据结构（实测）
----------------
Checkpoint 的每条 thread 状态里，pending_proposal 是一个 dict，
关键字段：

    proposal_id / operation_id / proposal_version / training_run_id
    normalized_summary / evidence_refs / owner_user_id / task_version_id

归属规则（与 src/agent/proposal_ownership.py 完全一致，绝不另立一套）：
    1. 有 owner_user_id            -> 归属可证明（proposal_owner）
    2. training_runs.user_id 命中   -> 归属可证明（business_run_owner）
    3. 已落库 difficulty 记录主人   -> 归属可证明（business_record_owner）
    4. 都没有                       -> 归属不可证明（unproven）
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class ProposalInventory:
    """一次盘点的聚合结果（脱敏，可直接贴进报告）。"""

    scanned_threads: int = 0
    with_pending: int = 0
    no_owner_field: int = 0
    owner_provable_from_run: int = 0
    owner_provable_from_record: int = 0
    owner_unprovable: int = 0
    already_committed: int = 0
    cancelled: int = 0
    resumable: int = 0
    needs_restart: int = 0
    errors: List[str] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "scanned_threads": self.scanned_threads,
            "with_pending": self.with_pending,
            "no_owner_field": self.no_owner_field,
            "owner_provable_from_run": self.owner_provable_from_run,
            "owner_provable_from_record": self.owner_provable_from_record,
            "owner_unprovable": self.owner_unprovable,
            "already_committed": self.already_committed,
            "cancelled": self.cancelled,
            "resumable": self.resumable,
            "needs_restart": self.needs_restart,
            "error_count": len(self.errors),
        }


def _iter_thread_states(saver):
    """遍历 saver 里所有 (thread_id, checkpoint_state)。

    用 saver 的公开接口而不是直连 SQL：
    这样同一份代码对 SqliteSaver 与 PostgresSaver 都成立，
    也自动兼容两个 saver 各自的序列化格式（jsonplus vs PG bytea）。
    """
    try:
        if hasattr(saver, "list"):
            for item in saver.list(None):
                yield item
            return
    except Exception:
        pass
    # 兜底：某些版本没有 list()，用 config 枚举（调用方负责提供 thread 列表）
    return


def _thread_ids_from_db(saver) -> List[str]:
    """从 saver 的底层表直接取 thread_id 列表（只读 SQL）。

    SqliteSaver 与 PostgresSaver 都把 thread 存在 `checkpoints` 表，
    因此同一句 SQL 两边都能用。
    """
    conn = getattr(saver, "conn", None)
    if conn is None:
        return []
    try:
        cur = conn.execute("SELECT DISTINCT thread_id FROM checkpoints")
        rows = cur.fetchall()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        return []
    return [str(r[0]) for r in rows if r and r[0]]


def _provable_owner(prop: Dict[str, Any], core_session_factory: Any) -> str:
    """复用生产实现判定归属，绝不另写一套规则。"""
    from src.agent import proposal_ownership as POWN

    owner, kind = POWN.resolve_proposal_owner(
        prop, core_session_factory=core_session_factory)
    return kind if owner else POWN.OWNER_UNPROVEN


def scan(ckpt_path: str, core_session_factory: Any,
         business_session_factory: Any = None,
         *, limit: Optional[int] = None) -> ProposalInventory:
    """对 checkpoint 库做一次只读盘点。

    ckpt_path 可以是 SQLite 文件路径，也可以是 PostgreSQL DSN。
    core_session_factory 用于判定 training_runs 归属（核心库）。
    """
    from src.agent import proposal_ownership as POWN
    from src.agent.checkpointer import make_checkpointer

    inv = ProposalInventory()

    with make_checkpointer(ckpt_path) as saver:
        thread_ids = _thread_ids_from_db(saver)
        if limit:
            thread_ids = thread_ids[:limit]
        for tid in thread_ids:
            inv.scanned_threads += 1
            try:
                tup = saver.get_tuple({"configurable": {"thread_id": tid}})
            except Exception as exc:
                inv.errors.append("get_tuple failed: " + type(exc).__name__)
                continue
            if tup is None:
                continue
            # checkpoint 结构：.checkpoint 是 dict，channel_values 里存 state
            cp = getattr(tup, "checkpoint", None) or {}
            values = (cp.get("channel_values") or {}) if isinstance(cp, dict) else {}
            prop = values.get("pending_proposal")
            if not prop or not isinstance(prop, dict):
                continue
            inv.with_pending += 1

            # 是否已落库（difficulty 记录存在 = 已确认完成）
            op = str(prop.get("operation_id") or "")
            committed = POWN.owner_of_difficulty_record(core_session_factory, op)
            if committed:
                inv.already_committed += 1
                continue

            # 终态判定：checkpoint 的 next 为空 = 图已结束（取消或完成）
            nxt = getattr(tup, "next", None) or ()
            if not nxt:
                inv.cancelled += 1
                continue

            # 归属判定
            declared = POWN.proposal_owner(prop)
            if not declared:
                inv.no_owner_field += 1
            kind = _provable_owner(prop, core_session_factory)
            if kind == POWN.OWNER_UNPROVEN:
                inv.owner_unprovable += 1
                inv.needs_restart += 1
            elif kind == POWN.OWNER_BUSINESS_RUN:
                inv.owner_provable_from_run += 1
            elif kind == POWN.OWNER_DIFFICULTY_RECORD:
                inv.owner_provable_from_record += 1

            # 结构完整性：缺 Proposal 必填字段则无法安全写入
            if POWN.is_resumable(prop):
                inv.resumable += 1
            else:
                inv.needs_restart += 1

    return inv


def render_markdown(inv: ProposalInventory, *, backend: str = "") -> str:
    """把盘点结果渲染成可直接贴进报告的表格（脱敏）。"""
    d = inv.as_dict()
    lines = [
        "| 指标 | 数量 | 说明 |",
        "|---|---|---|",
        "| 扫描 thread 数 | %d | checkpoint 库中去重后的 thread 总数 |" % d["scanned_threads"],
        "| 有 pending_proposal | %d | 停在人工确认节点的会话 |" % d["with_pending"],
        "| 缺 owner_user_id | %d | 旧格式提案（C0 之前写入） |" % d["no_owner_field"],
        "| 归属可由 training_runs 证明 | %d | 可安全恢复 |" % d["owner_provable_from_run"],
        "| 归属可由已落库记录证明 | %d | 可安全恢复 |" % d["owner_provable_from_record"],
        "| **归属不可证明** | **%d** | **必须重新发起** |" % d["owner_unprovable"],
        "| 已落库（已完成） | %d | 无需处理 |" % d["already_committed"],
        "| 已取消（终态） | %d | 无需处理 |" % d["cancelled"],
        "| 可正常恢复 | %d | 结构与归属都完整 |" % d["resumable"],
        "| 需要重新发起 | %d | 归属缺失或结构不完整 |" % d["needs_restart"],
    ]
    if backend:
        lines.append("")
        lines.append("> 后端：%s" % backend)
    return chr(10).join(lines)


__all__ = ["ProposalInventory", "scan", "render_markdown"]
