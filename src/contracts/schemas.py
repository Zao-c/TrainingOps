"""Pydantic v2 models for the five frozen tool contracts + Agent State.

All input models use extra="forbid": an unexpected field (in particular any
identity field) is rejected. See docs/specs/contract-dictionary.md §3.
"""
from __future__ import annotations
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from .enums import ConfirmAction, DifficultyStatus, FailCode, Intent


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


# ---------- #1 get_lesson_task ----------
class GetLessonTaskInput(_Strict):
    published_task_id: Optional[str] = Field(default=None, max_length=64)


class TaskStep(_Strict):
    step_no: int = Field(ge=1, le=50)
    title: str = Field(min_length=1, max_length=200)
    detail: str = Field(default="", max_length=500)


class GetLessonTaskOutput(_Strict):
    task_version_id: str
    goal: str
    steps: List[TaskStep]
    material_refs: List[str] = Field(default_factory=list)


# ---------- #2 get_training_progress ----------
class GetTrainingProgressInput(_Strict):
    training_run_id: str = Field(min_length=1, max_length=64)


class DifficultyView(_Strict):
    record_id: str
    summary: str
    status: DifficultyStatus
    operation_id: str


class GetTrainingProgressOutput(_Strict):
    training_run_id: str
    self_reported_progress: str = ""
    verified_achievements: List[str] = Field(default_factory=list)
    unresolved_difficulties: List[DifficultyView] = Field(default_factory=list)


# ===========================================================================
# V2-D01-TASK-LIFECYCLE contracts (teacher publish / student claim / progress)
#
# These are the NEW business surface added by D-01. They deliberately follow
# the same frozen-contract rules as the five tool contracts above:
#   * every input is _Strict (extra="forbid") so an identity field smuggled into
#     a request body is a schema violation, never a silent write;
#   * every output is a plain value object (no ORM rows leak past the session);
#   * no field here may be used to widen class scope - scope comes from
#     TrustedContext only.
# ===========================================================================

class TaskStepInput(_Strict):
    """教师创建任务时的一个训练步骤（step_no 由服务端按顺序重排）。"""
    title: str = Field(min_length=1, max_length=200)
    detail: str = Field(default="", max_length=500)


class CreateTaskInput(_Strict):
    """POST /api/teacher/tasks —— 创建教学任务草稿。

    注意：没有 created_by / tenant_id。教师身份只来自服务端 TrustedContext。
    """
    class_id: str = Field(min_length=1, max_length=64)
    course_code: str = Field(default="", max_length=64)
    title: str = Field(min_length=1, max_length=200)
    goal: str = Field(min_length=1, max_length=2000)
    steps: List[TaskStepInput] = Field(default_factory=list)
    requirements: str = Field(default="", max_length=2000)
    deadline: str = Field(default="", max_length=32)
    material_refs: List[str] = Field(default_factory=list)


class TaskView(_Strict):
    """教师/学生视角的任务视图（草稿与已发布共用）。

    WP01-A：新增 lesson_id / revision_no 两个**缺省为空**的字段。
    它们为空意味着"这是一条尚未挂到课次上的任务"（既有行为、历史行、
    以及只关心任务本身的调用方），绝不是一个错误状态。
    """
    task_id: str
    task_version_id: str = ""
    published_task_id: str = ""
    class_id: str
    title: str = ""
    goal: str
    course_code: str = ""
    requirements: str = ""
    deadline: str = ""
    status: str
    version: int = 1
    steps: List[TaskStep] = Field(default_factory=list)
    created_at: str = ""
    published_at: str = ""
    # ---- WP01-A：课次归属（可空 = 尚未挂课次）----
    lesson_id: str = ""
    revision_no: int = 0


class PublishTaskOutput(_Strict):
    task_id: str
    task_version_id: str
    published_task_id: str
    class_id: str
    status: str
    version: int
    published_at: str
    created: bool = True
    # ---- WP01-A：这次发布产生的课次修订（未指定课次时为空）----
    lesson_id: str = ""
    revision_no: int = 0
    #: 发布者的脱敏标识（sha256 前 12 位）；绝不返回明文 user_id。
    published_by_hash: str = ""


# ===========================================================================
# WP01-A：课程项目 / 课次 / 课次任务修订
#
# 这些模型只回答"这是哪一门课的哪一次课、现在是第几版"，不回答"内容是什么"
# （内容永远在 published_tasks 的那一行里，发布后冻结）。
#
# 全部沿用同一套契约纪律：输入 _Strict（extra="forbid"），输出是值对象，
# 作用域永远来自 TrustedContext，绝不来自请求体。
# ===========================================================================

class CreateLessonInput(_Strict):
    """POST /api/teacher/lessons —— 新建课次（挂在一个课程项目下）。"""
    class_id: str = Field(min_length=1, max_length=64)
    course_code: str = Field(default="", max_length=64)
    project_title: str = Field(min_length=1, max_length=200)
    lesson_title: str = Field(min_length=1, max_length=200)
    sequence_no: int = Field(default=0, ge=0, le=999)
    #: 计划上课时间（ISO-8601）。留空表示尚未排期，不伪造时间。
    scheduled_at: str = Field(default="", max_length=32)


class LessonView(_Strict):
    """课次视图：当前生效修订 + 全部修订编号。"""
    lesson_id: str
    project_id: str
    class_id: str
    course_code: str = ""
    project_title: str = ""
    lesson_title: str
    sequence_no: int = 0
    scheduled_at: str = ""
    #: 当前生效修订；尚未发布任何版本时为空串（课次存在但还没有正式任务）。
    current_task_version_id: str = ""
    current_published_task_id: str = ""
    current_revision_no: int = 0
    #: 全部已发布修订的编号（升序），用于证明 v1/v2 可独立回读。
    revision_nos: List[int] = Field(default_factory=list)
    created_at: str = ""


class LessonTaskVersionView(_Strict):
    """课次某一修订的视图（只引用，不含内容快照）。"""
    revision_id: str
    lesson_id: str
    class_id: str
    revision_no: int
    task_version_id: str
    published_task_id: str
    source_task_id: str = ""
    status: str
    published_at: str = ""
    published_by_hash: str = ""
    created_at: str = ""


# ===========================================================================
# WP03-A：持久化方案修订 + 教师决定（TA-28）
#
# 为什么需要这一层（而不是复用「任务起草」）
# ------------------------------------------
# 教师审批的对象是「Agent 给出的**具体方案修订**」：哪一次课、用哪些资源、
# 覆盖哪些步骤。任务草稿里没有资源、没有冲突备选，也没有「这是第几版」的
# 身份，因此拿草稿当审批对象会出现两种致命情形：
#   * 旧决定审批了新修订（版本漂移）；
#   * 预审/拒绝/取消也留下了正式记录，事后分不清「批准过」与「看过」。
#
# 契约纪律与 WP01-A 完全一致：输入 _Strict（extra=forbid），输出是值对象，
# 作用域永远来自 TrustedContext；审批对象用**显式 revision_no** 指定。
# ===========================================================================

class ResourceHoldInput(_Strict):
    """方案修订里的一条资源占用（半开区间 [start, end)）。"""
    resource_id: str = Field(min_length=1, max_length=64)
    date: str = Field(min_length=8, max_length=32)
    start: str = Field(min_length=4, max_length=8)
    end: str = Field(min_length=4, max_length=8)


class PlanRevisionInput(_Strict):
    """POST /api/teacher/plans/{plan_id}/revisions —— 追加一条方案修订。

    修订是**追加**的：同一方案的 v1 永远读得回来，批准决定绑定的是具体那一条，
    而不是「该方案当前是什么」。
    """
    lesson_id: str = Field(min_length=1, max_length=64)
    #: 该修订要发布的课次任务版本；空串表示「只做资源安排，不改任务内容」。
    task_version_id: str = Field(default="", max_length=64)
    summary: str = Field(default="", max_length=500)
    #: 资源占用：每项一个 (resource, 日期, 起, 止)。时间为 HH:MM。
    resource_holds: List[ResourceHoldInput] = Field(default_factory=list)
    #: 该修订依据的冲突/维修事实（可审查，不做模型解释）。
    evidence_refs: List[str] = Field(default_factory=list)


class PlanDecisionInput(_Strict):
    """POST /api/teacher/plans/{plan_id}/decisions —— 教师对**指定修订**下决定。

    revision_no 是显式的：服务端不接受「最新一版」这种隐含目标。原因很实际——
    教师点开页面到点下批准之间，Agent 可能又追加了一版；按「最新」落决定就会
    批准教师从未看过的内容。
    """
    revision_no: int = Field(ge=1, le=10000)
    decision: str = Field(min_length=1, max_length=32)
    note: str = Field(default="", max_length=500)


class CreatePlanInput(_Strict):
    """POST /api/teacher/plans —— 为一个课次开一份方案（尚无修订）。"""
    lesson_id: str = Field(min_length=1, max_length=64)
    title: str = Field(default="", max_length=200)


class PlanRevisionView(_Strict):
    """方案某一修订的视图（只引用，不含内容快照）。"""
    plan_id: str
    lesson_id: str
    class_id: str
    revision_no: int
    revision_id: str
    task_version_id: str = ""
    summary: str = ""
    status: str
    resource_holds: List[Dict[str, Any]] = Field(default_factory=list)
    evidence_refs: List[str] = Field(default_factory=list)
    created_at: str = ""
    #: 只有在**这一条修订**被批准后才有值；其它修订恒为空。
    approved_decision_id: str = ""


class PlanDecisionView(_Strict):
    """教师决定视图：**永远**绑定到一条具体修订。"""
    decision_id: str
    plan_id: str
    revision_no: int
    revision_id: str
    decision: str
    status: str
    note: str = ""
    decided_at: str = ""
    decided_by_hash: str = ""
    #: 该决定是否真的产生了正式预约/公开任务（预审/拒绝/取消恒为 False）。
    committed: bool = False
    committed_task_version_id: str = ""


class PlanView(_Strict):
    """方案视图：课次 + 全部修订 + 最新决定。

    注意：published 只在**批准且业务侧写入成功**后为真；草稿、预审、拒绝、
    取消一律为 False，学生端也读不到任何东西。
    """
    plan_id: str
    lesson_id: str
    class_id: str
    status: str
    current_revision_no: int = 0
    approved_revision_no: int = 0
    latest_decision: str = ""
    published: bool = False
    published_task_version_id: str = ""
    revision_nos: List[int] = Field(default_factory=list)
    created_at: str = ""

class TaskCompletionRow(_Strict):
    """教师查看的单个学生完成情况（一行一个领取记录）。

    脱敏：只返回 user_hash（sha256 前 12 位），**绝不返回明文 user_id**。
    这与 TrustedContext.masked() / audit_records.actor_hash 的口径一致，
    也满足 P01-F11「身份字段不进响应体」的承诺。
    """
    claim_id: str
    user_hash: str
    status: str
    claimed_at: str = ""
    submitted_at: str = ""
    completed_steps: int = 0
    total_steps: int = 0
    percent: int = 0


class TaskCompletionOutput(_Strict):
    task_version_id: str
    class_id: str
    total_students: int = 0
    claimed_count: int = 0
    submitted_count: int = 0
    completion_rate: int = 0
    rows: List[TaskCompletionRow] = Field(default_factory=list)


class ClaimTaskOutput(_Strict):
    """POST /api/student/tasks/{task_version_id}/claim

    created=False 表示这是幂等重放：同一个 (user, task) 已经有领取记录，
    返回的是既有 training_run_id，绝不新建第二个 TrainingRun。
    """
    claim_id: str
    training_run_id: str
    task_version_id: str
    published_task_id: str
    class_id: str
    status: str
    claimed_at: str
    created: bool = True


class ProgressEventInput(_Strict):
    """POST /api/student/tasks/{task_version_id}/progress"""
    step_no: int = Field(ge=1, le=50)
    event: str = Field(default="step_done", max_length=32)
    note: str = Field(default="", max_length=500)
    operation_id: str = Field(default="", max_length=64)


class StudentProgressOutput(_Strict):
    """GET /api/student/tasks/{task_version_id}/progress —— 真实进度。

    所有数字都由真实行计算得出（claim 状态 + 进度事件 + 困难记录），
    绝不存在任何硬编码百分比。
    """
    task_version_id: str
    training_run_id: str
    claim_status: str
    total_steps: int = 0
    completed_steps: int = 0
    current_step: int = 0
    percent: int = 0
    submitted: bool = False
    difficulty_count: int = 0
    progress_text: str = ""
    events: List[Dict[str, Any]] = Field(default_factory=list)


class SubmitTaskOutput(_Strict):
    claim_id: str
    training_run_id: str
    task_version_id: str
    status: str
    submitted_at: str
    created: bool = True


# ---------- #3 search_lesson_materials ----------
class SearchLessonMaterialsInput(_Strict):
    task_version_id: str = Field(min_length=1, max_length=64)
    query: str = Field(min_length=1, max_length=200)
    top_k: int = Field(default=3, ge=1, le=10)


class EvidenceRef(_Strict):
    evidence_id: str
    file_version: str
    locator: str
    summary: str


class SearchLessonMaterialsOutput(_Strict):
    task_version_id: str
    evidences: List[EvidenceRef] = Field(default_factory=list)


# ---------- #4 propose_difficulty_record ----------
class ProposeDifficultyInput(_Strict):
    training_run_id: str = Field(min_length=1, max_length=64)
    summary: str = Field(min_length=1, max_length=500)
    evidence_refs: List[str] = Field(default_factory=list, max_length=10)

    @field_validator("evidence_refs")
    @classmethod
    def _check_refs(cls, v: List[str]) -> List[str]:
        for ref in v:
            if not ref or len(ref) > 128:
                raise ValueError("each evidence_ref must be 1..128 chars")
        return v


class Proposal(_Strict):
    proposal_id: str
    operation_id: str
    proposal_version: int = Field(ge=1)
    training_run_id: str
    normalized_summary: str
    evidence_refs: List[str]
    owner_user_id: str
    task_version_id: str
    confirm_action: Optional[ConfirmAction] = None
    escalation_context: Optional[Dict[str, Any]] = Field(
        default=None, exclude_if=lambda value: value is None)


class ProposeDifficultyOutput(_Strict):
    proposal: Proposal
    preview_text: str


# ---------- #5 save_difficulty_record ----------
class SaveDifficultyInput(_Strict):
    proposal_id: str = Field(min_length=1, max_length=64)
    operation_id: str = Field(min_length=1, max_length=64)
    proposal_version: int = Field(ge=1)
    confirm_action: ConfirmAction

    @model_validator(mode="after")
    def _only_confirm_writes(self) -> "SaveDifficultyInput":
        if self.confirm_action is not ConfirmAction.CONFIRM:
            raise ValueError(
                "save_difficulty_record accepts CONFIRM only; "
                "CANCEL/MODIFY are routed by the graph before this tool (F01)"
            )
        return self


class SaveDifficultyOutput(_Strict):
    record_id: str
    operation_id: str
    status: DifficultyStatus
    created: bool
    trace_id: str


# ---------- Agent State (7 frozen fields) ----------
class AgentStateModel(_Strict):
    """Validation view of the LangGraph state dict (graph uses a TypedDict).

    Exactly 7 business fields; thread_id is NOT one of them — it is the
    Checkpointer thread key, never mixed with TrainingRun semantics.
    """
    intent: Intent = Intent.UNKNOWN
    training_run_id: Optional[str] = None
    task_version_id: Optional[str] = None
    evidence_refs: List[str] = Field(default_factory=list)
    pending_proposal: Optional[Proposal] = None
    error_code: Optional[FailCode] = None
    node_exec_info: Dict[str, Any] = Field(default_factory=dict)
