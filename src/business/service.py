"""子域 (A) 教师反馈与核验 + 跨域共享事务/鉴权/脱敏工具 / Shared helpers.

业务问题 business problem:
  学生自述的 difficulty record（student_reported）存于 Agent 核心库；本域只把它的
  record_id 当作纯字符串镜像引用（NOT a cross-DB FK）。教师必须通过一个显式动作
  verify_difficulty 才能产生一条 teacher_verified 核验记录；绝不存在任何把
  student_reported 自动升级成 teacher_verified 的代码路径（F09 纪律）。

LOCAL SUBSTITUTE: SQLite + SQLAlchemy 事务 + 规则化逻辑；非真实 PostgreSQL / 非生产 E2E。
  所有身份由 TrustedContext.from_session 在服务端注入，绝不从 payload 构造。
"""
from __future__ import annotations
from src.shared.timeutil import now_iso_utc
from src.shared.ids import new_business_id
import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from src.contracts import (
    ContractError, FailCode, TrustedContext, parse_tool_input, TraceEvent,
)
from src.contracts.class_ids import canonical, expand
from .models import VerificationRecordRow, AuditVerificationRow


class _PASS_THROUGH(Exception):
    """事务层必须原样抛出的业务结局基类（不被包装成 FAIL_DB）。

    为什么需要显式登记：run_transaction 的兜底分支把所有非 ContractError 的异常
    都当成「提交失败」包装成 FAIL_DB。但有些结局是**业务结果**而非基础设施故障
    （例如审批因维修被拒——回滚是期望行为，随后还要单独写拒绝审计）。
    这类异常继承本类即可原样穿透，语义由调用方定义。
    """


# ---------------------------------------------------------------------------
# 共享工具 / shared helpers (Python 3.9 compatible)
# ---------------------------------------------------------------------------
def now_iso() -> str:
    """UTC ISO-8601 秒级时间戳。

    W1: 实现收归 src.shared.timeutil.now_iso_utc（格式逐字节不变）。
    保留本名是因为 business/__init__.py 对外导出了它，
    删名会打断既有 import（包括历史脚本）。
    """
    return now_iso_utc()


def new_id(prefix: str) -> str:
    """业务实体 ID（12 位十六进制）。

    W1: 实现收归 src.shared.ids.new_business_id，长度与字符集不变。
    保留本名作为兼容别名。
    """
    return new_business_id(prefix)


class _Strict(BaseModel):
    """所有业务输入模型基类：extra=forbid + 去空白，身份字段绝不由调用方提供。"""
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


def coerce(model, payload):
    """接受 dict 或已构造的 Pydantic 模型；dict 走 frozen parse_tool_input
    （先拒绝身份字段，再严格校验），任何校验错误归一化为 FAIL_SCHEMA。"""
    if isinstance(payload, model):
        return payload
    if isinstance(payload, BaseModel):
        payload = payload.model_dump()
    if not isinstance(payload, dict):
        raise ContractError(FailCode.FAIL_SCHEMA, "payload must be an object")
    return parse_tool_input(model, payload)


def require_class(ctx: TrustedContext, class_id: str) -> None:
    """硬班级作用域校验：越界返回 FAIL_AUTHZ，绝不静默过滤成 404。"""
    if not ctx.has_class(class_id):
        raise ContractError(FailCode.FAIL_AUTHZ,
                            "class_id not in TrustedContext.class_scope_ids")


def require_teacher(ctx: TrustedContext, class_id: str) -> None:
    """教师/管理员 + 班级作用域双重校验（显式，绝不靠查询过滤）。"""
    if not ctx.is_teacher():
        raise ContractError(FailCode.FAIL_AUTHZ,
                            "only a teacher/admin may perform this action")
    require_class(ctx, class_id)


@dataclass
class WriteOutcome:
    """一次业务写的结果；全部为普通值，ORM 会话关闭后仍可安全读取。"""
    record_id: str
    operation_id: str
    created: bool
    status: str
    trace_id: str
    masked_trace: Dict[str, Any] = field(default_factory=dict)
    extra: Dict[str, Any] = field(default_factory=dict)


def masked_trace_event(ctx: TrustedContext, *, tool_name: str, operation_id: str,
                       record_id: str, response_status: str = "ok",
                       error_category: str = "") -> Dict[str, Any]:
    """构造仅含白名单字段的脱敏追踪事件（不落盘、不含明文 user_id/凭据/原文）。

    使用 frozen contracts 的 TraceEvent（extra=forbid 在类型层强制白名单）。
    LOCAL SUBSTITUTE: 本地结构化对象，不是真实分布式追踪系统。
    """
    ev = TraceEvent(
        trace_id=ctx.trace_id,
        request_id=ctx.request_id,
        user_hash=ctx.user_hash(),
        tenant_id=ctx.tenant_id,
        class_scope_ids=list(ctx.class_scope_ids),
        tool_name=tool_name,
        operation_id=operation_id,
        record_id=record_id,
        response_status=response_status,
        error_category=error_category,
    )
    return ev.model_dump(exclude_none=False)


def run_transaction(Session, work, *, fault: Optional[str] = None):
    """单事务执行 work(s) -> 普通结果对象；统一处理 F05/F06 故障注入与回滚。

    work(s) 约定：
      - 先做幂等/冲突/存在性校验；校验失败直接抛 ContractError(FAIL_AUTHZ /
        FAIL_BUSINESS_VALIDATION / FAIL_NOT_FOUND)，由本函数回滚后原样抛出；
      - 插入主表 + 审计表（同一 session），不要 commit；
      - 返回用本地生成的 id 组装的普通结果（不要依赖 DB 自增列）。
    fault:
      "before_commit" -> 提交前抛错 -> 主表与审计表一并回滚（F05）；
      "after_commit"  -> 提交后抛错 -> 数据已落库但响应丢失（F06），
                         读回靠各服务的 find_by_operation_id。
    LOCAL SUBSTITUTE: 事务/故障均为本地 SQLite 替代，非真实 PG 故障演练。
    """
    with Session() as s:
        try:
            result = work(s)
            if fault == "before_commit":
                raise RuntimeError("injected DB fault before commit (F05)")
            s.commit()
            if fault == "after_commit":
                raise RuntimeError("injected response loss after commit (F06)")
            return result
        except IntegrityError as exc:
            s.rollback()
            raise ContractError(FailCode.FAIL_DB, "unique constraint conflict: " + str(exc)) from None
        except ContractError:
            s.rollback()
            raise
        except _PASS_THROUGH as exc:
            # 审计保留：这是**业务结局**而不是基础设施故障，必须原样抛出由调用方
            # 处理（例如审批被拒要在回滚后单独落一条拒绝审计），不能被下面的
            # 兜底分支包装成 FAIL_DB。子类关系由调用方显式登记，不做名字猜测。
            s.rollback()
            raise
        except Exception as exc:
            s.rollback()
            raise ContractError(FailCode.FAIL_DB,
                                "commit failed and transaction rolled back: " + str(exc)) from None


def dumps(obj) -> str:
    """JSON 列统一使用 ensure_ascii=False。"""
    return json.dumps(obj, ensure_ascii=False)


# ---------------------------------------------------------------------------
# (A) 输入模型 / input model
# ---------------------------------------------------------------------------
class VerifyDifficultyInput(_Strict):
    """教师核验输入；operation_id 为客户端幂等键（UNIQUE）。
    身份（teacher_user_id）由 TrustedContext 注入，绝不出现在 payload。"""
    operation_id: str = Field(min_length=1, max_length=64)
    record_id: str = Field(min_length=1, max_length=64)
    training_run_id: str = Field(min_length=1, max_length=64)
    class_id: str = Field(min_length=1, max_length=64)
    verdict: Literal["teacher_verified", "needs_revision"]
    comment: str = Field(default="", max_length=500)


# ---------------------------------------------------------------------------
# (A) 服务 / service
# ---------------------------------------------------------------------------
class VerificationService:
    """教师核验服务；所有写走 run_transaction 单事务 + 审计 + 幂等。"""

    def __init__(self, session_factory: sessionmaker):
        self.Session = session_factory

    # ----- writes -----
    def verify_difficulty(self, ctx: TrustedContext, payload, fault: Optional[str] = None) -> WriteOutcome:
        """教师显式核验：student_reported -> teacher_verified 只能经此动作。

        前置：ctx.is_teacher() 且 class_id ∈ ctx.class_scope_ids；学生 ctx -> FAIL_AUTHZ。
        注意：本函数不修改任何 student_reported 状态；它只新增一条独立的
        VerificationRecordRow(verdict=...)。不存在自动升级路径（F09）。
        """
        p = coerce(VerifyDifficultyInput, payload)
        require_teacher(ctx, p.class_id)
        op = p.operation_id
        vid = new_id("VR-")
        ts = now_iso()
        actor = ctx.user_hash()

        def work(s):
            existing = s.execute(
                select(VerificationRecordRow).where(VerificationRecordRow.operation_id == op)
            ).scalars().first()
            if existing is not None:
                # 幂等：不新增行、不新增审计，返回同一 verification_id。
                return WriteOutcome(
                    record_id=existing.verification_id, operation_id=op, created=False,
                    status=existing.verdict, trace_id=ctx.trace_id,
                    masked_trace=masked_trace_event(ctx, tool_name="verify_difficulty",
                                                    operation_id=op, record_id=existing.verification_id,
                                                    response_status="idempotent_hit"),
                    extra={"verdict": existing.verdict, "comment": existing.comment,
                           "idempotent": True})
            main = VerificationRecordRow(
                verification_id=vid, record_id=p.record_id,
                training_run_id=p.training_run_id,
                # Round-10 / A3: 落库统一成唯一内部班级编号（读侧用 expand 兼容旧行）。
                class_id=canonical(p.class_id),
                teacher_user_id=ctx.user_id, operation_id=op,
                verdict=p.verdict, comment=p.comment, created_at=ts)
            audit = AuditVerificationRow(
                record_id=p.record_id, operation_id=op, actor_hash=actor,
                action="TEACHER_VERIFY_DIFFICULTY", trace_id=ctx.trace_id, created_at=ts)
            s.add(main)
            s.add(audit)
            return WriteOutcome(
                record_id=vid, operation_id=op, created=True, status=p.verdict,
                trace_id=ctx.trace_id,
                masked_trace=masked_trace_event(ctx, tool_name="verify_difficulty",
                                                operation_id=op, record_id=vid),
                extra={"verdict": p.verdict, "comment": p.comment, "idempotent": False})

        return run_transaction(self.Session, work, fault=fault)

    # ----- reads -----
    def find_by_operation_id(self, operation_id: str) -> Optional[Dict[str, Any]]:
        """F06：响应丢失后从权威表读回（只读，不写任何状态）。"""
        with self.Session() as s:
            r = s.execute(
                select(VerificationRecordRow).where(VerificationRecordRow.operation_id == operation_id)
            ).scalars().first()
            if r is None:
                return None
            return {"record_id": r.verification_id, "operation_id": r.operation_id,
                    "status": r.verdict, "created": False, "record_ref": r.record_id,
                    "class_id": r.class_id}

    def verifications_by_record_ids(self, record_ids: List[str]) -> Dict[str, Dict[str, Any]]:
        """批量只读：record_id -> 最近一条教师核验。

        调用方必须先自行确立作用域（学生只能传自己 TrainingRun 下的 record_id，
        教师只能传自己班内的）。本方法**不做**授权判断，也**绝不**改写任何
        student_reported 状态 —— 它只把「是否已有教师核验」这一独立事实读出来。
        没有核验行时该 record_id 不出现在返回值中（不是返回 verified=False 的假行）。
        """
        ids = [r for r in (record_ids or []) if r]
        if not ids:
            return {}
        out: Dict[str, Dict[str, Any]] = {}
        with self.Session() as s:
            rows = s.execute(
                select(VerificationRecordRow)
                .where(VerificationRecordRow.record_id.in_(ids))
                .order_by(VerificationRecordRow.id)
            ).scalars().all()
        for r in rows:  # 升序扫描，后写覆盖前写 -> 保留最新一条
            out[r.record_id] = {"verdict": r.verdict, "comment": r.comment,
                                "verification_id": r.verification_id,
                                "created_at": r.created_at}
        return out

    def list_verifications_for_teacher(self, ctx: TrustedContext, class_id: str) -> List[Dict[str, Any]]:
        """教师视图：只返回核验记录（verdict），硬班级作用域校验。"""
        require_teacher(ctx, class_id)
        ids = expand(class_id)   # 旧行可能是业务域写法，读侧两种都要命中
        with self.Session() as s:
            rows = s.execute(
                select(VerificationRecordRow).where(VerificationRecordRow.class_id.in_(ids))
                .order_by(VerificationRecordRow.id)
            ).scalars().all()
            return [{"verification_id": r.verification_id, "record_id": r.record_id,
                     "training_run_id": r.training_run_id, "class_id": r.class_id,
                     "verdict": r.verdict, "comment": r.comment,
                     "operation_id": r.operation_id, "created_at": r.created_at} for r in rows]

    def difficulty_status_for_teacher(self, ctx: TrustedContext, class_id: str,
                                      record_id: str) -> Dict[str, Any]:
        """只读 F09 视图：学生自述声明的 claim_status 永远是 student_reported
        （声明本身不会被改写）；verified 仅取决于是否存在教师核验记录。

        Teacher view MUST NOT treat a student's own claim as verification:
        没有 VerificationRecordRow 时 verified=False、verdict=None。
        """
        require_teacher(ctx, class_id)
        ids = expand(class_id)   # 旧行可能是业务域写法，读侧两种都要命中
        with self.Session() as s:
            v = s.execute(
                select(VerificationRecordRow).where(
                    VerificationRecordRow.class_id.in_(ids),
                    VerificationRecordRow.record_id == record_id)
                .order_by(VerificationRecordRow.id.desc())
            ).scalars().first()
        verified = v is not None and v.verdict == "teacher_verified"
        return {"record_id": record_id, "class_id": class_id,
                "claim_status": "student_reported",  # 恒为常量：声明状态绝不自动翻转
                "verified": verified,
                "verdict": v.verdict if v is not None else None,
                "verification_id": v.verification_id if v is not None else None}

    def count_verifications(self) -> int:
        with self.Session() as s:
            return int(s.execute(select(func.count(VerificationRecordRow.id))).scalar_one())

    def count_audit_verifications(self) -> int:
        with self.Session() as s:
            return int(s.execute(select(func.count(AuditVerificationRow.id))).scalar_one())
