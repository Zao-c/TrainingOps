"""A-D1 / R22C1 —— 待确认提案的归属解析（唯一实现）。

为什么单独一个模块
------------------
C0（cd3e29c）在三个地方各写了一遍「读 owner_user_id、比对、不匹配就
FAIL_AUTHZ」，而三处的兜底语义并不一致：API 层与 difficulty 节点在**没有
owner 字段**时放行（if owner and owner != ...），anomaly 的 human_confirm
节点则**根本没有归属校验**。R22C1 要收口「历史 Checkpoint 缺少 owner」的
兼容问题，前提是先把判定收成一个函数 —— 否则四份拷贝一定会再次各走各的。

归属判定的四级顺序（顺序即契约）
--------------------------------
1. 提案自带 owner_user_id（新格式，服务端写入，最权威）。
2. training_runs.user_id（可信持久化元数据，核心库）。提案里的
   training_run_id / reporter_run_id 只是纯字符串镜像，但 training_runs
   行是服务端在「领取任务」时写入的持久事实，客户端无法在请求体里改写它
   （请求体中的 identity 字段会被 P01-F11 全量拒绝）。
3. 已落库业务记录的主人：
   - 困难记录 difficulty_records.user_id（核心库，按 operation_id）；
   - 异常记录 anomaly_reports.reporter_user_id（业务库，按 operation_id）。
   重启后提案仍可能悬空，但记录已存在时它同样证明了归属。
4. 三条都不成立 = **归属无法证明** -> 一律拒绝。

   C0 在这里是放行的。放行等于「历史 thread_id 就是通行证」，而 thread_id
   完全由客户端构造（A-D1 根因二），这正是本轮要收口的东西。拒绝返回的是
   **既有失败契约**（FAIL_AUTHZ），不新增 FailCode。

两个数据库是既成事实（本轮实测）
--------------------------------
核心库（core.db）: training_runs / difficulty_records
业务库（-bus.db）: anomaly_reports
异常域服务只持有业务库的 sessionmaker，因此**必须**同时拿到核心库工厂，
否则 reporter_run_id 永远查不到归属 —— 这不是设计缺陷，而是本文件需要
显式建模的现实。任何一个工厂缺失都只是「少一路证据」，不会放行。

零影响
------
本模块只读，不写表、不改 checkpoint、不碰提案本身；越权请求在调用它之后
抛出，原提案与业务数据保持原样（tests/unit/test_r22c1_* 的 A-7 组断言）。
"""
from __future__ import annotations

from typing import Any, Dict, Mapping, Optional, Tuple

from ..contracts import TrustedContext

# 归属证据的种类（str 常量而非 Enum：与本仓库其余契约风格一致）
OWNER_PROPOSAL = "proposal_owner"                 # 1. 提案自带 owner 字段
OWNER_BUSINESS_RUN = "business_run_owner"         # 2. training_runs.user_id
OWNER_DIFFICULTY_RECORD = "business_record_owner"  # 3. difficulty_records.user_id
OWNER_ANOMALY_REPORT = "business_report_owner"     # 3. anomaly_reports.reporter_user_id
OWNER_UNPROVEN = "unproven"                       # 4. 证据缺失


def proposal_owner(candidate: Optional[Mapping[str, Any]]) -> str:
    """提案里声明的所有者；没有该字段时返回空串（不是 None）。"""
    if not isinstance(candidate, Mapping):
        return ""
    return str(candidate.get("owner_user_id") or "").strip()


def _run_id_of(proposal: Mapping[str, Any]) -> str:
    """提案指向的那次训练（difficulty 用 training_run_id，anomaly 用 reporter_run_id）。"""
    return str(proposal.get("training_run_id")
               or proposal.get("reporter_run_id") or "").strip()


def _op_of(proposal: Mapping[str, Any]) -> str:
    return str(proposal.get("operation_id") or "").strip()


def owner_of_training_run(session_factory: Any, training_run_id: str) -> str:
    """按 training_run_id 从 training_runs 读归属用户；查不到返回空串。

    任何异常都返回空串：调用方会把它当作「归属无法证明」进而 fail-closed，
    绝不会因为一次读库失败而放行。
    """
    if session_factory is None or not training_run_id:
        return ""
    try:
        from ..persistence.models import TrainingRunRow

        with session_factory() as s:
            row = s.query(TrainingRunRow).filter(
                TrainingRunRow.training_run_id == str(training_run_id)).first()
            return str(row.user_id or "") if row is not None else ""
    except Exception:
        return ""


def owner_of_difficulty_record(session_factory: Any, operation_id: str) -> str:
    """已落库的困难记录主人（核心库）；operation_id 是其幂等键。"""
    if session_factory is None or not operation_id:
        return ""
    try:
        from ..persistence.models import DifficultyRecordRow

        with session_factory() as s:
            row = s.query(DifficultyRecordRow).filter(
                DifficultyRecordRow.operation_id == str(operation_id)).first()
            return str(row.user_id or "") if row is not None else ""
    except Exception:
        return ""


def owner_of_anomaly_report(session_factory: Any, operation_id: str) -> str:
    """已落库的异常记录提交人（业务库）；operation_id 是其幂等键。"""
    if session_factory is None or not operation_id:
        return ""
    try:
        from ..business.models import AnomalyReportRow

        with session_factory() as s:
            row = s.query(AnomalyReportRow).filter(
                AnomalyReportRow.operation_id == str(operation_id)).first()
            return str(row.reporter_user_id or "") if row is not None else ""
    except Exception:
        return ""


def resolve_proposal_owner(
    proposal: Optional[Mapping[str, Any]],
    *,
    core_session_factory: Any = None,
    business_session_factory: Any = None,
) -> Tuple[str, str]:
    """返回 (owner_user_id, evidence_kind)；归属无法证明时 owner 为空串。"""
    if not isinstance(proposal, Mapping) or not proposal:
        return "", OWNER_UNPROVEN

    declared = proposal_owner(proposal)
    if declared:
        return declared, OWNER_PROPOSAL

    run_owner = owner_of_training_run(core_session_factory, _run_id_of(proposal))
    if run_owner:
        return run_owner, OWNER_BUSINESS_RUN

    record_owner = owner_of_difficulty_record(core_session_factory, _op_of(proposal))
    if record_owner:
        return record_owner, OWNER_DIFFICULTY_RECORD

    report_owner = owner_of_anomaly_report(business_session_factory, _op_of(proposal))
    if report_owner:
        return report_owner, OWNER_ANOMALY_REPORT

    return "", OWNER_UNPROVEN


def authorize_proposal(
    proposal: Optional[Mapping[str, Any]],
    ctx: Optional[TrustedContext],
    *,
    core_session_factory: Any = None,
    business_session_factory: Any = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """判定 ctx 是否有权推进这份提案。

    返回 (allowed, evidence_kind, detail)。**fail-closed**：
      * 没有待确认提案 -> 允许（由调用方决定「没有待确认事项」的语义）；
      * ctx 缺失或 user_id 为空 -> 拒绝（身份不可信时绝不授权）；
      * 归属无法证明 -> 拒绝。
    detail 只放 ID 与证据种类，绝不含提案正文（不泄漏他人摘要）。
    """
    if not isinstance(proposal, Mapping) or not proposal:
        return True, OWNER_UNPROVEN, {"reason": "no_pending_proposal"}

    detail: Dict[str, Any] = {
        "proposal_id": proposal.get("proposal_id") or proposal.get("operation_id"),
        "operation_id": proposal.get("operation_id"),
    }
    user_id = str(getattr(ctx, "user_id", "") or "") if ctx is not None else ""
    if not user_id:
        detail["reason"] = "missing_trusted_identity"
        return False, OWNER_UNPROVEN, detail

    owner, kind = resolve_proposal_owner(
        proposal,
        core_session_factory=core_session_factory,
        business_session_factory=business_session_factory)
    detail["evidence"] = kind
    if not owner:
        # 历史提案 + 无任何可信归属证据 = 安全终止（不做「无 owner 就放行」）。
        detail["reason"] = "owner_evidence_missing"
        return False, kind, detail
    if owner != user_id:
        detail["reason"] = "not_the_owner"
        return False, kind, detail
    return True, kind, detail


def is_resumable(proposal: Mapping[str, Any]) -> bool:
    """提案是否具备「能被写库链路完整消费」的结构字段。

    difficulty 侧在 validate_and_commit 里会执行 Proposal(**pending_proposal)，
    而 Proposal 的 owner_user_id 是必填字段；anomaly 侧的 commit_anomaly 则
    只要求 operation_id + class_id。历史 checkpoint（C0 之前写入）可能整个
    缺字段，此时**即使归属可证明**也无法完成写入 —— 与其让它走到写库时才
    抛 pydantic ValidationError（表现为 FAIL_DB，对调用方是 500 噪音），
    不如在恢复入口就给出确定的失败契约并提示重新发起。
    """
    return not resumability_gap(proposal)


#: difficulty 侧写库链路（Proposal(**pending_proposal)）的必填字段。
#: 这里刻意写死而不是 import Proposal.model_fields，原因是这份清单就是
#: 「历史 checkpoint 是否还能被当前代码消费」的契约本身，应显式可读。
_DIFFICULTY_REQUIRED = ("proposal_id", "operation_id", "proposal_version",
                        "training_run_id", "normalized_summary", "evidence_refs",
                        "owner_user_id", "task_version_id")


def resumability_gap(proposal: Mapping[str, Any]) -> str:
    """不可恢复时给出缺失字段名（用于失败 detail，不含提案正文）。

    anomaly 提案走 commit_anomaly 而不是 pydantic Proposal，只要求
    operation_id + class_id；因此两类提案的必填集不同，按形状区分。
    """
    if not isinstance(proposal, Mapping) or not proposal:
        return "pending_proposal"
    is_anomaly = ("reporter_run_id" in proposal) or ("normalized_description" in proposal)
    required = (("operation_id", "class_id") if is_anomaly else _DIFFICULTY_REQUIRED)
    for field in required:
        value = proposal.get(field)
        if value is None or value == "":
            return field
    return ""


def failure_message(detail: Mapping[str, Any]) -> str:
    """把判定结果翻译成一句话（既有失败契约下的可操作提示）。"""
    if detail.get("reason") == "owner_evidence_missing":
        return ("this pending proposal has no provable owner, so it cannot be "
                "resumed; please start a new request（该待确认提案无法证明归属，"
                "请重新发起）")
    if detail.get("reason") == "legacy_proposal_incomplete":
        return ("this pending proposal predates the ownership fields and cannot "
                "be written safely; please start a new request（该历史提案缺少"
                "必要字段，无法安全完成写入，请重新发起）")
    return "confirmer is not the proposal owner"


__all__ = [
    "OWNER_PROPOSAL", "OWNER_BUSINESS_RUN", "OWNER_DIFFICULTY_RECORD",
    "OWNER_ANOMALY_REPORT", "OWNER_UNPROVEN",
    "proposal_owner", "owner_of_training_run", "owner_of_difficulty_record",
    "owner_of_anomaly_report", "resolve_proposal_owner", "authorize_proposal",
    "failure_message", "is_resumable", "resumability_gap",
]
