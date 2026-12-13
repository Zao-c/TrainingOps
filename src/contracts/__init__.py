"""Frozen Phase 01 contract layer.

Public API:
  enums      - Intent, ConfirmAction, FailCode, DifficultyStatus, Role, ToolName
  identity   - TrustedContext, IDENTITY_FIELDS
  errors     - ContractError, fail(), parse_tool_input(), assert_no_identity_fields()
  schemas    - five tool input/output models, AgentStateModel, Proposal, TaskStep, ...
  trace      - TraceEvent (whitelist) and JsonlTraceSink (masked local sink)
""";
from .enums import (
    Intent, ConfirmAction, FailCode, DifficultyStatus, Role, ToolName,
    READ_ONLY_TOOLS, ALL_TOOL_NAMES,
)
from .identity import TrustedContext, IDENTITY_FIELDS
from .errors import ContractError, fail, parse_tool_input, assert_no_identity_fields
from .schemas import (
    GetLessonTaskInput, GetLessonTaskOutput, TaskStep,
    GetTrainingProgressInput, GetTrainingProgressOutput, DifficultyView,
    SearchLessonMaterialsInput, SearchLessonMaterialsOutput, EvidenceRef,
    ProposeDifficultyInput, ProposeDifficultyOutput, Proposal,
    SaveDifficultyInput, SaveDifficultyOutput,
    AgentStateModel,
    # V2-D01-TASK-LIFECYCLE
    TaskStepInput, CreateTaskInput, TaskView, PublishTaskOutput,
    TaskCompletionRow, TaskCompletionOutput,
    ClaimTaskOutput, ProgressEventInput, StudentProgressOutput, SubmitTaskOutput,
    # WP01-A: course project / lesson / lesson task revision
    CreateLessonInput, LessonView, LessonTaskVersionView,
    # WP03-A: persisted plan revisions + teacher decisions
    CreatePlanInput, PlanRevisionInput, PlanDecisionInput, ResourceHoldInput,
    PlanView, PlanRevisionView, PlanDecisionView,
)
from .trace import TraceEvent, JsonlTraceSink, TRACE_WHITELIST

__all__ = [
    "Intent", "ConfirmAction", "FailCode", "DifficultyStatus", "Role", "ToolName",
    "READ_ONLY_TOOLS", "ALL_TOOL_NAMES", "TrustedContext", "IDENTITY_FIELDS",
    "ContractError", "fail", "parse_tool_input", "assert_no_identity_fields",
    "GetLessonTaskInput", "GetLessonTaskOutput", "TaskStep",
    "GetTrainingProgressInput", "GetTrainingProgressOutput", "DifficultyView",
    "SearchLessonMaterialsInput", "SearchLessonMaterialsOutput", "EvidenceRef",
    "ProposeDifficultyInput", "ProposeDifficultyOutput", "Proposal",
    "SaveDifficultyInput", "SaveDifficultyOutput", "AgentStateModel",
    # V2-D01-TASK-LIFECYCLE
    "TaskStepInput", "CreateTaskInput", "TaskView", "PublishTaskOutput",
    "TaskCompletionRow", "TaskCompletionOutput",
    "ClaimTaskOutput", "ProgressEventInput", "StudentProgressOutput", "SubmitTaskOutput",
    # WP01-A
    "CreateLessonInput", "LessonView", "LessonTaskVersionView",
    # WP03-A
    "CreatePlanInput", "PlanRevisionInput", "PlanDecisionInput", "ResourceHoldInput",
    "PlanView", "PlanRevisionView", "PlanDecisionView",
    "TraceEvent", "JsonlTraceSink", "TRACE_WHITELIST",
];
