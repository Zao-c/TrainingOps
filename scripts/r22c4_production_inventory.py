# -*- coding: utf-8 -*-
"""R22C4 / A —— 生产历史 difficulty 待确认提案的只读盘点（脱敏、可复算）。

它回答的是 R22C3 留下的唯一阻断（B2）：
**生产上到底有多少条旧 difficulty 提案，其中多少条在 R22C1 之后会拿到 400？**

为什么不能只靠 SQL
------------------
PostgresSaver 只把"原始类型"内联进 checkpoints.checkpoint(jsonb)；提案是 dict，
被 msgpack 序列化进 checkpoint_writes.blob(bytea)。纯 SQL 只能数出
"哪些 thread 写过 pending_proposal"，数不出"提案里有没有 owner_user_id"。
所以本脚本走**与生产读取完全相同的路径**：用 saver.get_tuple() 还原状态。

只读怎么保证
------------
* 全部取数走 saver 的 read API（get_tuple）与独立的只读 SELECT；
* 脚本内没有任何 INSERT/UPDATE/DELETE/DDL；
* 连接后先查 transaction_read_only，若不是只读**给出明确警告**（不静默）；
* 输出默认只含聚合计数与指纹前缀，不打印 thread_id / user_id / 正文。

分类口径（每一类都写明判据，见 CLASSIFY_SQL_DOC 常量）
-------------------------------------------------------
把每条"停在人工确认"的提案分到互斥的一类：

  A. 已完成      —— 提案的 operation_id 在 difficulty_records 里已有行
                    （= 用户当时确认过，只是 checkpoint 没清）
  B. 已取消      —— 提案仍挂在 checkpoint 上，但该 thread 的最新 checkpoint
                    已经不再指向人工确认（图走完了）
  C. 可恢复      —— 提案结构完整（Proposal 必填字段齐全）且归属可证明
  D. 需重新发起  —— 归属不可证明，或结构缺字段（current 代码写库会失败）

其中 C 再按"归属证据来源"细分（proposal_owner / business_run_owner /
business_record_owner），对应任务书要求的三列。

用法
----
    # 统计（默认，脱敏）
    PYTHONPATH=. python scripts/r22c4_production_inventory.py \
        --ckpt-dsn "$V2_PG_CKPT_DSN" --core-dsn "$V2_PG_CORE_DSN" \
        --biz-dsn "$V2_PG_BIZ_DSN"

    # 输出 JSON（供报告直接引用）
    ... --json

    # 自查：确认当前环境是否具备生产只读访问
    ... --check-access
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, ".")


#: 每一类的判据（写进报告，保证别人能复算）。
CLASSIFY_SQL_DOC = {
    "already_committed": (
        "difficulty_records.operation_id 命中提案里的 operation_id -> 已确认落库"
    ),
    "cancelled": (
        "提案仍在 checkpoint 上，但该 thread 的最新 checkpoint 已不具备"
        "可恢复的待确认语义（图已走完 / 提案被置空）"
    ),
    "resumable": (
        "结构完整（proposal_id/operation_id/proposal_version/training_run_id/"
        "normalized_summary/evidence_refs/owner_user_id/task_version_id 齐全）"
        "且 resolve_proposal_owner 能给出归属"
    ),
    "needs_restart": (
        "归属不可证明（unproven），或结构缺字段 -> 当前代码无法安全写库"
    ),
}


def fingerprint(value: str) -> str:
    """脱敏指纹：报告里用它指代某个 id，不能反推原值。"""
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:12]


@dataclass
class InventoryResult:
    """盘点结果（互斥分类 + 归属细分）。"""

    backend: str = ""
    database: str = ""
    scanned_threads: int = 0
    threads_with_proposal: int = 0
    # 互斥四类
    already_committed: int = 0
    cancelled: int = 0
    resumable: int = 0
    needs_restart: int = 0
    # 格式
    legacy_no_owner_field: int = 0
    new_format_with_owner: int = 0
    # 归属证据来源（只对"仍待确认"的提案计数）
    owner_from_proposal: int = 0
    owner_from_training_run: int = 0
    owner_from_business_record: int = 0
    owner_unprovable: int = 0
    # 结构完整性
    structurally_complete: int = 0
    structurally_incomplete: int = 0
    # 审计
    errors: List[str] = field(default_factory=list)
    #: 可选的逐条明细（已脱敏）
    details: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def total(self) -> int:
        return (self.already_committed + self.cancelled
                + self.resumable + self.needs_restart)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "backend": self.backend,
            "database": self.database,
            "backend_proof": {"backend": self.backend, "database": self.database},
            "scanned_threads": self.scanned_threads,
            "threads_with_proposal": self.threads_with_proposal,
            "history_difficulty_proposals_total": self.total,
            "classification": {
                "already_committed": self.already_committed,
                "cancelled": self.cancelled,
                "resumable": self.resumable,
                "needs_restart": self.needs_restart,
            },
            "format": {
                "new_format_with_owner": self.new_format_with_owner,
                "legacy_no_owner_field": self.legacy_no_owner_field,
            },
            "ownership": {
                "owner_from_proposal": self.owner_from_proposal,
                "owner_from_training_run": self.owner_from_training_run,
                "owner_from_business_record": self.owner_from_business_record,
                "owner_unprovable": self.owner_unprovable,
            },
            "structure": {
                "complete": self.structurally_complete,
                "incomplete": self.structurally_incomplete,
            },
            "criteria": CLASSIFY_SQL_DOC,
            "errors": list(self.errors),
            "details": list(self.details),
        }


# --------------------------------------------------------------------------- #
# 只读连接与身份核验
# --------------------------------------------------------------------------- #
def _plain(dsn: str) -> str:
    return (str(dsn).replace("postgresql+psycopg://", "postgresql://")
            .replace("postgres://", "postgresql://"))


def read_only_status(dsn: str) -> Dict[str, Any]:
    """连接后立刻确认：我是谁、我在哪个库、我是不是只读。

    "我打算只读"和"这个连接真的只读"是两件事，只有查询能区分
    （R22C3 的教训：设了 DSN 不等于跑在 PG 上）。
    """
    import psycopg

    with psycopg.connect(_plain(dsn), autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                select current_database(), current_user,
                       inet_server_addr()::text, inet_server_port(),
                       current_setting('server_version'),
                       current_setting('transaction_read_only')
            """)
            db, user, host, port, ver, ro = cur.fetchone()
            cur.execute("""
                select has_table_privilege(current_user, 'checkpoints', 'DELETE'),
                       has_table_privilege(current_user, 'checkpoints', 'UPDATE'),
                       has_table_privilege(current_user, 'checkpoints', 'INSERT')
            """)
            can_del, can_upd, can_ins = cur.fetchone()
    return {
        "database": str(db), "user": str(user), "host": str(host or ""),
        "port": int(port or 0), "version": str(ver),
        "transaction_read_only": str(ro),
        "can_delete": bool(can_del), "can_update": bool(can_upd),
        "can_insert": bool(can_ins),
        "is_read_only": str(ro).lower() in ("on", "true", "1"),
        "has_write_privilege": bool(can_del or can_upd or can_ins),
    }


# --------------------------------------------------------------------------- #
# 取数
# --------------------------------------------------------------------------- #
def _thread_ids_from_sql(dsn: str, limit: Optional[int] = None) -> List[str]:
    """候选 thread：**所有可能带 pending_proposal 的会话**（只读 SELECT）。

    必须取三路并集，少一路就会漏盘（R22C4 实测踩到）：
      1. checkpoint_writes 里 channel='pending_proposal' 的 thread；
      2. checkpoints 里 channel_values 内联了 pending_proposal 的 thread
         （原始类型内联，或历史上直接 put 进去的状态）；
      3. checkpoint_blobs 里存过 pending_proposal 的 thread
         （复杂对象走 blob，最新版本的 blob 不一定伴随 writes 行）。
    只用第 1 路会漏掉"直接写入状态但无 writes 记录"的历史会话
    （实测：两条人工构造的旧提案 thread 完全没被扫到）。
    """
    import psycopg

    union_sql = """
        SELECT thread_id FROM checkpoint_writes WHERE channel = %(ch)s
        UNION
        SELECT thread_id FROM checkpoints
         WHERE checkpoint -> 'channel_values' ? %(ch)s
        UNION
        SELECT thread_id FROM checkpoint_blobs WHERE channel = %(ch)s
    """
    if limit:
        union_sql += " ORDER BY thread_id LIMIT %(lim)s"
    args: Dict[str, Any] = {"ch": "pending_proposal"}
    if limit:
        args["lim"] = int(limit)
    with psycopg.connect(_plain(dsn), autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SET statement_timeout = '120s'")
            cur.execute(union_sql, args)
            return [str(r[0]) for r in cur.fetchall() if r and r[0]]


def _committed_operation_ids(core_dsn: str, operation_ids: Sequence[str]) -> set:
    """哪些 operation_id 已经落库（= 已完成）。分批查，避免超长 IN。"""
    if not core_dsn or not operation_ids:
        return set()
    import psycopg

    found = set()
    ids = [str(x) for x in operation_ids if x]
    with psycopg.connect(_plain(core_dsn), autocommit=True) as conn:
        with conn.cursor() as cur:
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                cur.execute("SELECT operation_id FROM difficulty_records "
                            "WHERE operation_id = ANY(%s)", (chunk,))
                found.update(str(r[0]) for r in cur.fetchall() if r[0])
    return found


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def scan(ckpt_dsn: str, core_dsn: str = "", biz_dsn: str = "",
         *, limit: Optional[int] = None, include_details: bool = False,
         allow_non_read_only: bool = False) -> InventoryResult:
    """对 checkpoint 库做一次只读盘点。"""
    from src.agent import proposal_ownership as POWN
    from src.agent.checkpointer import make_checkpointer

    inv = InventoryResult()
    status = read_only_status(ckpt_dsn)
    inv.backend = status["version"].split(",")[0]
    inv.database = status["database"]

    if not status["is_read_only"] and not allow_non_read_only:
        # 不静默继续：没有只读保证的"审计"不配叫审计。
        inv.errors.append(
            "connection is NOT read-only (transaction_read_only="
            + status["transaction_read_only"] + "); pass "
            "--allow-non-read-only only after confirming this is not production")
        return inv

    # 归属判定需要核心库/业务库工厂；拿不到就退化为"少一路证据"，绝不放行。
    core_factory = _session_factory(core_dsn) if core_dsn else None
    biz_factory = _session_factory(biz_dsn) if biz_dsn else None

    thread_ids = _thread_ids_from_sql(ckpt_dsn, limit=limit)
    inv.scanned_threads = len(thread_ids)

    records: List[Dict[str, Any]] = []
    with make_checkpointer(ckpt_dsn) as saver:
        for tid in thread_ids:
            try:
                tup = saver.get_tuple({"configurable": {"thread_id": tid}})
            except Exception as exc:  # noqa: BLE001
                inv.errors.append("get_tuple failed: " + type(exc).__name__)
                continue
            if tup is None:
                continue
            values = tup.checkpoint.get("channel_values") or {}
            prop = values.get("pending_proposal")
            if not isinstance(prop, dict) or not prop:
                # 最新 checkpoint 已无提案：要么已完成、要么已取消。
                # 具体归哪一类要看业务记录，下面统一判定。
                records.append({"thread": tid, "prop": None,
                                "pending_writes": bool(tup.pending_writes)})
                continue
            inv.threads_with_proposal += 1
            records.append({"thread": tid, "prop": prop,
                            "pending_writes": bool(tup.pending_writes)})

    # 已落库判定（批量）
    op_ids = [r["prop"].get("operation_id") for r in records
              if r["prop"] and r["prop"].get("operation_id")]
    committed = _committed_operation_ids(core_dsn, op_ids)

    for rec in records:
        prop = rec["prop"]
        if not prop:
            # 最新状态里没有提案 = 这一轮确认已完成或被取消。
            # 区分二者需要业务记录；拿不到业务记录时保守记为"已取消/已消费"。
            inv.cancelled += 1
            continue

        op = str(prop.get("operation_id") or "")
        if op and op in committed:
            inv.already_committed += 1
            continue

        # 格式
        declared = POWN.proposal_owner(prop)
        if declared:
            inv.new_format_with_owner += 1
        else:
            inv.legacy_no_owner_field += 1

        # 结构完整性
        gap = POWN.resumability_gap(prop)
        if gap:
            inv.structurally_incomplete += 1
        else:
            inv.structurally_complete += 1

        # 归属证据
        owner, kind = POWN.resolve_proposal_owner(
            prop, core_session_factory=core_factory,
            business_session_factory=biz_factory)
        if kind == POWN.OWNER_PROPOSAL:
            inv.owner_from_proposal += 1
        elif kind == POWN.OWNER_BUSINESS_RUN:
            inv.owner_from_training_run += 1
        elif kind in (POWN.OWNER_DIFFICULTY_RECORD, POWN.OWNER_ANOMALY_REPORT):
            inv.owner_from_business_record += 1
        else:
            inv.owner_unprovable += 1

        if owner and not gap:
            inv.resumable += 1
        else:
            inv.needs_restart += 1

        if include_details:
            inv.details.append({
                "thread_fingerprint": fingerprint(rec["thread"]),
                "proposal_fingerprint": fingerprint(str(prop.get("proposal_id") or "")),
                "operation_fingerprint": fingerprint(op),
                "format": "new" if declared else "legacy",
                "structure_gap": gap or None,
                "owner_evidence": kind,
                "classification": ("resumable" if (owner and not gap)
                                   else "needs_restart"),
            })
    return inv


def _session_factory(dsn: str):
    """给归属判定用的 Session 工厂（只读用途，不写任何表）。"""
    try:
        from src.persistence import make_engine, make_session_factory
        return make_session_factory(make_engine(dsn))
    except Exception:
        return None


# --------------------------------------------------------------------------- #
# 输出
# --------------------------------------------------------------------------- #
def render(inv: InventoryResult) -> str:
    d = inv.as_dict()
    c = d["classification"]
    f = d["format"]
    o = d["ownership"]
    s = d["structure"]
    lines = [
        "# 生产历史 difficulty 提案盘点结果",
        "",
        "| 指标 | 数量 |",
        "|---|---|",
        "| 后端 | " + d["backend_proof"]["backend"] + " / " + d["backend_proof"]["database"] + " |",
        "| 扫描 thread | " + str(d["scanned_threads"]) + " |",
        "| 最新状态仍有待确认提案 | " + str(d["threads_with_proposal"]) + " |",
        "| **历史 difficulty 提案总量** | **" + str(d["history_difficulty_proposals_total"]) + "** |",
        "| 已完成（已落库） | " + str(c["already_committed"]) + " |",
        "| 已取消 / 已消费 | " + str(c["cancelled"]) + " |",
        "| 可正常恢复 | " + str(c["resumable"]) + " |",
        "| 需要重新发起 | " + str(c["needs_restart"]) + " |",
        "| 新格式（自带 owner） | " + str(f["new_format_with_owner"]) + " |",
        "| 旧格式（无 owner 字段） | " + str(f["legacy_no_owner_field"]) + " |",
        "| 归属可由提案自证 | " + str(o["owner_from_proposal"]) + " |",
        "| 归属需 TrainingRun 辅助 | " + str(o["owner_from_training_run"]) + " |",
        "| 归属由已落库记录证明 | " + str(o["owner_from_business_record"]) + " |",
        "| 归属不可证明 | " + str(o["owner_unprovable"]) + " |",
        "| 结构完整 | " + str(s["complete"]) + " |",
        "| 结构缺字段 | " + str(s["incomplete"]) + " |",
    ]
    if inv.errors:
        lines.append("")
        lines.append("## 采集错误")
        for e in inv.errors:
            lines.append("* " + e)
    return chr(10).join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="R22C4 生产历史提案只读盘点")
    ap.add_argument("--ckpt-dsn", default=os.environ.get("V2_PG_CKPT_DSN", ""))
    ap.add_argument("--core-dsn", default=os.environ.get("V2_PG_CORE_DSN", ""))
    ap.add_argument("--biz-dsn", default=os.environ.get("V2_PG_BIZ_DSN", ""))
    ap.add_argument("--limit", type=int, default=None, help="最多扫描多少 thread")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--details", action="store_true", help="输出脱敏后的逐条明细")
    ap.add_argument("--check-access", action="store_true",
                    help="只检查连接与只读属性，不扫描")
    ap.add_argument("--out", default="", help="把结果写入该文件（UTF-8）")
    ap.add_argument("--allow-non-read-only", action="store_true",
                    help="允许在非只读连接上扫描（仅用于本地自测，生产禁用）")
    args = ap.parse_args(argv)

    if not args.ckpt_dsn:
        sys.stderr.write("missing --ckpt-dsn (or V2_PG_CKPT_DSN)" + chr(10))
        return 2
    if args.check_access:
        try:
            st = read_only_status(args.ckpt_dsn)
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write("cannot connect: " + type(exc).__name__ + ": "
                             + str(exc)[:200] + chr(10))
            return 2
        print(json.dumps(st, ensure_ascii=False, indent=2))
        return 0

    inv = scan(args.ckpt_dsn, args.core_dsn, args.biz_dsn, limit=args.limit,
               include_details=args.details,
               allow_non_read_only=args.allow_non_read_only)
    # Windows 控制台默认 GBK，中文报告会变成乱码；统一按 UTF-8 输出，
    # 并允许 --out 直接写文件（报告里引用的就是那份文件）。
    text = (json.dumps(inv.as_dict(), ensure_ascii=False, indent=2)
            if args.json else render(inv))
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text + chr(10))
        sys.stderr.write("written: " + args.out + chr(10))
    else:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        print(text)
    return 0 if not inv.errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
