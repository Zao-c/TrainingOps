# -*- coding: utf-8 -*-
"""V2-D03-TEACHER-WORKBENCH / Agent B：教师批量核验（逐项原子 + 三层幂等 + 审计）。

核验对象与 F09 的区别（读代码前必须先分清）
------------------------------------------
F09 的 verify_difficulty（src/business/service.py）核验的是「学生自述的困难记录」
difficulty_records，产出 VerificationRecordRow。本模块核验的是「学生提交的训练记录」
task_claims.status='submitted'，产出 TaskReviewRow。两者对象、状态机、审计语义都
不同，因此是**独立域**：这里不 import、不修改 src/business/*。

事务策略：逐项原子（per-item atomic），整批非原子
----------------------------------------------
决定（见 docs/specs/D-03-BULK-REVIEW-CONTRACT.md §1）：教师勾选 20 条里有 1 条已被
别人核过时，整批回滚会让另外 19 条合法操作白做，教师无法理解「为什么我点了没反应」。
所以**每条 claim 一个独立事务**，成功即提交，失败只影响自己并在 items 里逐条说明。
测试 tests/unit/test_d03_bulk_review.py 直读数据库证明：批次 [合法 A, 跨班 B, 合法 C]
落库 2 行，B 无行无审计。

单条流水线（顺序即契约，§2）
--------------------------
    1. 身份校验   ctx.is_teacher() 为假 -> 403 FAIL_AUTHZ（整批拒绝，不进循环）
                          ——且**先于任何 claim 查询**，不泄露 claim 是否存在
    2. 参数校验   verdict 非法 / comment > 500 -> 该条 failed
    3. 记录存在   claim_id 查不到 -> 该条 failed（404 语义）
    4. 班级归属   claim.class_id 不在 ctx.class_scope_ids -> permission_denied
    5. 状态校验   claim.status != 'submitted' -> status_conflict
    6. 幂等查重   已有该 claim 的核验行 -> already_processed（不写行、不写审计）
    7. 写入       核验行 + 审计行，同一事务提交 -> success

> 第 5 步为什么在幂等查重之前：核验**不改写** claim.status，所以一条已被核验的
> 记录，其 claim.status 仍是 'submitted'。「状态冲突」（这学生还没提交，没得核）
> 与「已处理」（你已经核过了）是两个不同的事实，顺序颠倒就会把前者误报成后者。

三层幂等（§3）
-------------
    业务层  UNIQUE(claim_id)      一份提交只允许一条判定 -> 第二次 already_processed
    请求层  UNIQUE(operation_id)  整批重放 -> 回放首次结果，replayed=true
    并发层  唯一约束 + IntegrityError 回滚回查 -> 只有一个 success

请求层幂等的实现要点：batch_id 由 operation_id **确定性派生**，因此同一批重放能
定位到首次写入的行并原样回放（success 项带首次的 review_id），而不是重新判定成
already_processed —— 后者会让「重试」看起来像「我的核验没生效」。

并发层：仅靠「先查再插」在并发下会漏（两个线程同时查不到行，然后各自插入）。
真正的防线是 UNIQUE(claim_id)；这里照抄 claim.py 的
except IntegrityError -> rollback -> 回查既有行 模式。

纪律（§8，绝不越界）
-------------------
    * 绝不 UPDATE task_claims.status / submitted_at
    * 绝不触碰 training_progress_events（append-only）
    * 身份只来自 TrustedContext，本模块没有任何函数接受 user_id 参数
"""
from __future__ import annotations
from src.shared.timeutil import now_iso_utc
from src.shared.ids import new_business_id

import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from src.contracts import ContractError, FailCode, TrustedContext
from src.contracts.class_ids import canonical, expand_scope
from src.persistence.models import AuditRecordRow, TaskClaimRow, TaskReviewRow

#: 冻结的动作名（验收按此字符串断言）。
ACTION_REVIEW = "TEACHER_REVIEW_TASK"

#: verdict 白名单（冻结）。白名单而不是任意字符串：verdict 会原样落库并成为
#: 看板「已核验/已退回」的统计口径，任意值会让统计永远对不上。
VERDICT_VERIFIED = "verified"
VERDICT_REJECTED = "rejected"
VALID_VERDICTS: Tuple[str, ...] = (VERDICT_VERIFIED, VERDICT_REJECTED)

#: 批次结果分类（冻结字符串，§9）。
RESULT_SUCCESS = "success"
RESULT_ALREADY_PROCESSED = "already_processed"
RESULT_PERMISSION_DENIED = "permission_denied"
RESULT_STATUS_CONFLICT = "status_conflict"
RESULT_FAILED = "failed"

#: 只有 status='submitted' 的学生提交才可被核验。
CLAIM_STATUS_SUBMITTED = "submitted"

#: 单批上限（§6.1）：防止一次请求把库拖住。
MAX_BATCH_ITEMS = 100

#: 审核意见上限（与 F09 的 comment 口径一致）。
MAX_COMMENT_LEN = 500

# ---------------------------------------------------------------------------
# TO-05 / PRD-02：教师待审队列的**唯一权威口径**（先筛后分页）
#
# 为什么把口径放在这里而不是路由里
# ------------------------------
# 「待审核」这个数字此前有两个实现：teacher_dashboard.pending() 用
# 「status='submitted' 且无核验行」在**数据库层**过滤，而教师工作台的队列接口
# 先取最近 200 条领取、再由前端按 review is None 数一遍。两者口径不同，于是
# 班级产生第 201 笔领取时，最早未审的那条掉出 200 条窗口，工作台待审数变成 0
# —— 数字看起来是"没有待办"，事实却是"有一条没人审"。
#
# 修法：把"什么算待审核"收敛成这一处，路由与看板都从这里取，物理上不可能再
# 出现两个口径。
# ---------------------------------------------------------------------------

#: 教师待审队列支持的状态过滤（冻结字符串，与前端 TO-06 对齐）。
BACKLOG_STATUS_PENDING = "pending"
BACKLOG_STATUS_REVIEWED = "reviewed"
BACKLOG_STATUS_ALL = "all"
BACKLOG_STATUSES: Tuple[str, ...] = (
    BACKLOG_STATUS_PENDING, BACKLOG_STATUS_REVIEWED, BACKLOG_STATUS_ALL)

#: 队列默认页大小；上限防止一次请求把整库拉回。
BACKLOG_DEFAULT_LIMIT = 50
BACKLOG_MAX_LIMIT = 200

#: 只有这种 claim 状态会进入队列（教师只关心"学生已经交上来的"）。
#: 冻结取值来自 task_claims.status：claimed / submitted。
BACKLOG_CLAIM_STATUS = CLAIM_STATUS_SUBMITTED


def backlog_status(value: Any) -> str:
    """把外部传入的 status 收敛成白名单值；非法值 400 FAIL_SCHEMA。

    未知值**绝不**静默退化成 all：那会让一个拼错的参数看起来像"查询成功且
    全部待办都已处理"，正是 PRD-02 要消灭的假象。
    """
    text = str(value or "").strip().lower()
    if not text:
        return BACKLOG_STATUS_ALL
    if text not in BACKLOG_STATUSES:
        raise ContractError(
            FailCode.FAIL_SCHEMA,
            "unknown status filter: " + text,
            detail={"allowed": list(BACKLOG_STATUSES)})
    return text


def backlog_limit(value: Any, *, default: int = BACKLOG_DEFAULT_LIMIT) -> int:
    """页大小：非整数 / 越界一律 400，不静默截断成默认值。"""
    if value is None or str(value).strip() == "":
        return default
    try:
        size = int(str(value).strip())
    except (TypeError, ValueError):
        raise ContractError(FailCode.FAIL_SCHEMA,
                            "limit must be an integer: " + str(value))
    if size < 1 or size > BACKLOG_MAX_LIMIT:
        raise ContractError(
            FailCode.FAIL_SCHEMA,
            "limit out of range 1..%d: %d" % (BACKLOG_MAX_LIMIT, size),
            detail={"max": BACKLOG_MAX_LIMIT})
    return size


def backlog_offset(value: Any) -> int:
    """偏移量：非整数 / 负数一律 400。"""
    if value is None or str(value).strip() == "":
        return 0
    try:
        offset = int(str(value).strip())
    except (TypeError, ValueError):
        raise ContractError(FailCode.FAIL_SCHEMA,
                            "offset must be an integer: " + str(value))
    if offset < 0:
        raise ContractError(FailCode.FAIL_SCHEMA,
                            "offset must be >= 0: %d" % offset)
    return offset


def reviewed_claim_ids(session: Session, claim_ids: List[str]) -> set:
    """一次查询取回"已有核验行"的 claim_id 集合。

    分成一次 IN 查询而不是逐条查：队列一页 200 条时逐条查就是 200 次往返。
    """
    ids = [str(c) for c in (claim_ids or []) if c]
    if not ids:
        return set()
    rows = session.execute(select(TaskReviewRow.claim_id).where(
        TaskReviewRow.claim_id.in_(ids))).scalars().all()
    return {str(r) for r in rows}


def is_pending_claim(claim_id: str, reviewed_ids: Any) -> bool:
    """待审核 = 已提交 且 尚无任何核验行。"""
    return str(claim_id) not in (reviewed_ids or set())



# W1: 时间格式逐字节不变，实现收归 src.shared.timeutil（保留本地别名）
def _now() -> str:
    return now_iso_utc()


# W1: 12 位十六进制契约不变（保留本地别名）
def _new_id(prefix: str) -> str:
    return new_business_id(prefix)


def derive_batch_id(operation_id: str) -> str:
    """由请求幂等键确定性派生 batch_id。

    确定性是请求层幂等的前提：同一 operation_id 重放必须映射到同一个 batch_id，
    才能回查到首次写入的行。随机 batch_id 会让重放变成一次全新的批处理。
    """
    return "BT-" + uuid.uuid5(uuid.NAMESPACE_URL,
                              "v2d03:batch:" + str(operation_id)).hex[:16]


def derive_item_operation_id(batch_id: str, claim_id: str) -> str:
    """每条核验行自己的 operation_id（UNIQUE）。

    为什么行级需要独立的 operation_id：一批 N 条若共用一个 operation_id，
    第二行就会撞 UNIQUE(operation_id)。按 (batch_id, claim_id) 派生还有额外好处
    —— 同一份提交在同一批次里只可能得到同一个 operation_id，与 UNIQUE(claim_id)
    的语义同向。
    """
    return "OP-" + uuid.uuid5(uuid.NAMESPACE_URL,
                              "v2d03:item:" + str(batch_id) + ":" + str(claim_id)).hex[:24]


def _require_teacher_identity(ctx: TrustedContext) -> None:
    """整批级身份校验：先于任何 claim 查询，学生调本接口拿不到任何存在性信息。"""
    if not ctx.is_teacher():
        raise ContractError(FailCode.FAIL_AUTHZ,
                            "only a teacher/admin may review task submissions")


def _validate_batch(items: Any) -> List[Any]:
    """整批级结构校验（400 FAIL_SCHEMA）。

    只在这里拒绝「请求本身非法」的情况：items 不是列表 / 为空 / 超过上限。
    **单条内容错误不在这里拒绝** —— 那会让一条坏数据毁掉整批，正是逐项原子
    要避免的事；单条问题在 _process_item 里记为 failed。
    """
    if not isinstance(items, list):
        raise ContractError(FailCode.FAIL_SCHEMA, "items must be an array")
    if not items:
        raise ContractError(FailCode.FAIL_SCHEMA, "items must not be empty")
    if len(items) > MAX_BATCH_ITEMS:
        raise ContractError(
            FailCode.FAIL_SCHEMA,
            "too many items in one batch: %d > %d" % (len(items), MAX_BATCH_ITEMS),
            detail={"max_items": MAX_BATCH_ITEMS})
    return items


class ReviewService:
    """教师核验的唯一写入口。一个实例 = 一个 sessionmaker；无状态、可并发调用。"""

    def __init__(self, session_factory: sessionmaker):
        self.Session = session_factory

    # ------------------------------------------------------------------
    # 批量核验
    # ------------------------------------------------------------------
    def submit_batch(self, ctx: TrustedContext, items: Any, *,
                     operation_id: str = "") -> Dict[str, Any]:
        """批量核验。返回结构见契约 §6.1。

        只要进入逐项处理，无论结果如何都正常返回（HTTP 200）；只有请求本身
        非法（非教师 / items 空 / 超限 / operation_id 超长）才抛 ContractError，
        由路由层映射成 403 / 400。
        """
        _require_teacher_identity(ctx)
        items = _validate_batch(items)

        op = str(operation_id or "").strip()
        if len(op) > 64:
            raise ContractError(FailCode.FAIL_SCHEMA,
                                "operation_id too long (max 64)")
        if op:
            batch_id = derive_batch_id(op)
            # 请求层幂等：同一 operation_id 重放，回放首次写入的行。
            replayed_rows = self._batch_rows(batch_id)
            replayed = bool(replayed_rows)
        else:
            # 没有幂等键 = 每次都是新批次（调用方放弃重放语义）。
            batch_id = _new_id("BT-")
            replayed_rows = {}
            replayed = False

        results: List[Dict[str, Any]] = []
        for idx, item in enumerate(items):
            claim_id = str(item.get("claim_id") or "") if isinstance(item, dict) else ""
            prior = replayed_rows.get(claim_id) if claim_id else None
            if replayed and prior is not None:
                # 重放：原样回放首次的判定，绝不重新判定成 already_processed。
                results.append({
                    "claim_id": claim_id,
                    "result": RESULT_SUCCESS,
                    "verdict": prior.verdict,
                    "review_id": prior.review_id,
                    "reviewer_hash": prior.reviewer_hash,
                    "message": "replayed from the original batch",
                })
                continue
            results.append(self._process_item(ctx, item, batch_id=batch_id,
                                              index=idx, claim_id=claim_id))

        counts: Dict[str, int] = {}
        for r in results:
            counts[r["result"]] = counts.get(r["result"], 0) + 1

        return {
            "batch_id": batch_id,
            "operation_id": op,
            "replayed": replayed,
            "total": len(results),
            "success": counts.get(RESULT_SUCCESS, 0),
            "already_processed": counts.get(RESULT_ALREADY_PROCESSED, 0),
            "permission_denied": counts.get(RESULT_PERMISSION_DENIED, 0),
            "status_conflict": counts.get(RESULT_STATUS_CONFLICT, 0),
            "failed": counts.get(RESULT_FAILED, 0),
            "items": results,
        }

    # ------------------------------------------------------------------
    # 单条：一个事务，成功即提交
    # ------------------------------------------------------------------
    def _process_item(self, ctx: TrustedContext, item: Any, *, batch_id: str,
                      index: int, claim_id: str) -> Dict[str, Any]:
        """处理一条核验；本方法的每条路径都自成事务，绝不牵连其它条。"""
        # ---- 2. 参数校验（该条 failed，不影响其它条） ----
        if not isinstance(item, dict):
            return self._fail(claim_id, index, "item must be an object")
        if not claim_id:
            return self._fail(claim_id, index, "claim_id is required")
        if len(claim_id) > 64:
            return self._fail(claim_id, index, "claim_id too long (max 64)")
        verdict = str(item.get("verdict") or "")
        if verdict not in VALID_VERDICTS:
            return self._fail(claim_id, index,
                              "invalid verdict: " + (verdict or "<empty>"),
                              )
        comment = item.get("comment")
        comment = "" if comment is None else str(comment)
        if len(comment) > MAX_COMMENT_LEN:
            return self._fail(claim_id, index,
                              "comment too long: %d > %d" % (len(comment), MAX_COMMENT_LEN))

        with self.Session() as s:
            # ---- 3~6. 只读判定（顺序即契约） ----
            decided = self._classify(ctx, s, claim_id)
            if decided is not None:
                return decided

            claim = self._load_claim(s, claim_id)
            if claim is None:  # _classify 已保证存在；并发删除才会到这里
                return self._fail(claim_id, index, "claim vanished during review")
            now = _now()
            review_id = _new_id("RV-")
            row = TaskReviewRow(
                review_id=review_id,
                operation_id=derive_item_operation_id(batch_id, claim_id),
                batch_id=batch_id,
                claim_id=claim_id,
                # 写入路径统一 canonical()：库里新行只允许出现唯一内部班级编号。
                class_id=canonical(claim.class_id),
                task_version_id=claim.task_version_id,
                user_id=claim.user_id,
                verdict=verdict,
                comment=comment,
                reviewer_user_id=ctx.user_id,
                reviewer_hash=ctx.user_hash(),
                created_at=now,
            )
            audit = AuditRecordRow(
                record_id=review_id,
                operation_id=row.operation_id,
                actor_hash=ctx.user_hash(),
                action=ACTION_REVIEW,
                trace_id=ctx.trace_id,
                created_at=now,
            )
            try:
                s.add(row)
                s.add(audit)
                s.commit()   # 逐项原子：这一条到此提交，与其它条无关
                return {"claim_id": claim_id, "result": RESULT_SUCCESS,
                        "verdict": verdict, "review_id": review_id,
                        "reviewer_hash": row.reviewer_hash, "message": ""}
            except IntegrityError:
                # 并发层：另一线程抢先写入 / 同一 claim 已被核验。
                # 回滚本条（连同审计），回查既有行并返回 already_processed。
                s.rollback()
                existing = self._find_review(s, claim_id)
                if existing is not None:
                    return {"claim_id": claim_id,
                            "result": RESULT_ALREADY_PROCESSED,
                            "verdict": existing.verdict,
                            "review_id": existing.review_id,
                            "reviewer_hash": existing.reviewer_hash,
                            "message": "already reviewed by another request"}
                # 不是 claim 冲突，而是 operation_id 冲突（同一批次槽位已被占）
                return self._fail(claim_id, index,
                                  "duplicate operation for this batch slot")
            except Exception as exc:  # noqa: BLE001 - 单条失败绝不拖垮整批
                s.rollback()
                return self._fail(claim_id, index,
                                  "review failed and rolled back: " + type(exc).__name__)

    # ------------------------------------------------------------------
    # 只读判定流水线（步骤 3~6），返回 None 表示可以写入
    # ------------------------------------------------------------------
    def _classify(self, ctx: TrustedContext, s: Session,
                  claim_id: str) -> Optional[Dict[str, Any]]:
        claim = self._load_claim(s, claim_id)
        if claim is None:
            # 3. 记录不存在（404 语义）。
            return {"claim_id": claim_id, "result": RESULT_FAILED, "verdict": "",
                    "review_id": "", "reviewer_hash": "",
                    "message": "unknown claim_id"}
        if not ctx.has_class(claim.class_id) or claim.tenant_id != ctx.tenant_id:
            # 4. 跨班：逐条记 permission_denied，其余条照常处理（§7.3）。
            return {"claim_id": claim_id, "result": RESULT_PERMISSION_DENIED,
                    "verdict": "", "review_id": "", "reviewer_hash": "",
                    "message": "claim belongs to another class"}
        if (claim.status or "") != CLAIM_STATUS_SUBMITTED:
            # 5. 状态冲突：学生还没提交，没得核（409 语义）。
            return {"claim_id": claim_id, "result": RESULT_STATUS_CONFLICT,
                    "verdict": "", "review_id": "", "reviewer_hash": "",
                    "message": "claim status is not 'submitted': "
                               + str(claim.status or "")}
        existing = self._find_review(s, claim_id)
        if existing is not None:
            # 6. 幂等：不写新行、不写审计，回显既有判定。
            return {"claim_id": claim_id, "result": RESULT_ALREADY_PROCESSED,
                    "verdict": existing.verdict, "review_id": existing.review_id,
                    "reviewer_hash": existing.reviewer_hash,
                    "message": "already reviewed"}
        return None

    @staticmethod
    def _load_claim(s: Session, claim_id: str) -> Optional[TaskClaimRow]:
        return s.execute(select(TaskClaimRow).where(
            TaskClaimRow.claim_id == claim_id)).scalars().first()

    @staticmethod
    def _find_review(s: Session, claim_id: str) -> Optional[TaskReviewRow]:
        return s.execute(select(TaskReviewRow).where(
            TaskReviewRow.claim_id == claim_id)).scalars().first()

    def _batch_rows(self, batch_id: str) -> Dict[str, TaskReviewRow]:
        with self.Session() as s:
            rows = s.execute(select(TaskReviewRow).where(
                TaskReviewRow.batch_id == batch_id)).scalars().all()
            return {r.claim_id: r for r in rows}

    @staticmethod
    def _fail(claim_id: str, index: int, message: str) -> Dict[str, Any]:
        return {"claim_id": claim_id, "result": RESULT_FAILED, "verdict": "",
                "review_id": "", "reviewer_hash": "", "message": message,
                "index": index}

    # ------------------------------------------------------------------
    # 读取（教师视图）
    # ------------------------------------------------------------------
    def list_reviews(self, ctx: TrustedContext, *, class_id: str = "",
                     task_id: str = "", status: str = "",
                     claim_id: str = "") -> List[Dict[str, Any]]:
        """教师核验记录列表。

        class_id 只能**收窄**范围（§7.2）：不传 -> 用 ctx 的全作用域；
        传了但越界 -> FAIL_AUTHZ，绝不静默过滤成空列表（那会让越权看起来像
        「我班没有数据」）。
        """
        _require_teacher_identity(ctx)
        if status and status not in VALID_VERDICTS:
            raise ContractError(FailCode.FAIL_SCHEMA,
                                "unknown status filter: " + status)
        if class_id:
            if not ctx.has_class(class_id):
                raise ContractError(FailCode.FAIL_AUTHZ,
                                    "class_id not in TrustedContext.class_scope_ids")
            # 旧行可能是别名写法，读侧两种都要命中。
            classes = expand_scope([class_id])
        else:
            classes = expand_scope(ctx.class_scope_ids)

        stmt = select(TaskReviewRow).join(TaskClaimRow, TaskClaimRow.claim_id == TaskReviewRow.claim_id).where(
            TaskReviewRow.class_id.in_(classes), TaskClaimRow.tenant_id == ctx.tenant_id)
        if task_id:
            stmt = stmt.where(TaskReviewRow.task_version_id == task_id)
        if status:
            stmt = stmt.where(TaskReviewRow.verdict == status)
        if claim_id:
            stmt = stmt.where(TaskReviewRow.claim_id == claim_id)
        stmt = stmt.order_by(TaskReviewRow.id)
        with self.Session() as s:
            return [self._view(r) for r in s.execute(stmt).scalars().all()]

    def get_review(self, ctx: TrustedContext, claim_id: str) -> Dict[str, Any]:
        """单条审核结果。

        没有核验行 -> 404 FAIL_NOT_FOUND，绝不返回 verified=false 的假行：
        「未核验」与「核验为未通过」是两件事，混为一谈会让教师误判。
        """
        _require_teacher_identity(ctx)
        with self.Session() as s:
            row = self._find_review(s, claim_id)
            if row is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND,
                                    "no review for this claim_id")
            claim = self._load_claim(s, claim_id)
            if not ctx.has_class(row.class_id) or claim is None or claim.tenant_id != ctx.tenant_id:
                raise ContractError(FailCode.FAIL_AUTHZ,
                                    "review belongs to another class")
            return self._view(row)

    @staticmethod
    def _view(r: TaskReviewRow) -> Dict[str, Any]:
        """对外视图：只有脱敏 hash，绝不含 user_id / reviewer_user_id。"""
        return {
            "review_id": r.review_id,
            "claim_id": r.claim_id,
            "class_id": r.class_id,
            "task_version_id": r.task_version_id,
            "verdict": r.verdict,
            "comment": r.comment,
            "reviewer_hash": r.reviewer_hash,
            "batch_id": r.batch_id,
            "created_at": r.created_at,
        }

    # ------------------------------------------------------------------
    # 观测（供看板/测试使用；只读）
    # ------------------------------------------------------------------
    def count_reviews(self) -> int:
        with self.Session() as s:
            return int(s.execute(select(func.count(TaskReviewRow.id))).scalar_one())

    def count_audits(self) -> int:
        with self.Session() as s:
            return int(s.execute(select(func.count(AuditRecordRow.id)).where(
                AuditRecordRow.action == ACTION_REVIEW)).scalar_one())
