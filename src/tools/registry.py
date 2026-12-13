"""Tool dispatch: LLM may call ONLY the 3 read-only tools (S1).

propose/save are invoked by deterministic graph nodes, never by the model.
"""
from typing import Any, Callable, Dict
from src.contracts import ContractError, FailCode, ToolName, READ_ONLY_TOOLS
from .runtime import ToolRuntime
from .readonly import get_lesson_task, get_training_progress, search_lesson_materials
from .proposal import propose_difficulty_record
from .write import save_difficulty_record

TOOL_REGISTRY: Dict[str, Callable[..., Dict[str, Any]]] = {
    ToolName.GET_LESSON_TASK.value: get_lesson_task,
    ToolName.GET_TRAINING_PROGRESS.value: get_training_progress,
    ToolName.SEARCH_LESSON_MATERIALS.value: search_lesson_materials,
    ToolName.PROPOSE_DIFFICULTY_RECORD.value: propose_difficulty_record,
    ToolName.SAVE_DIFFICULTY_RECORD.value: save_difficulty_record,
}


def dispatch(runtime: ToolRuntime, tool_name: str, payload: Dict[str, Any],
             *, called_by_model: bool = False, proposal=None, fault=None,
             task_version_id: str = "", escalation_context=None) -> Dict[str, Any]:
    if tool_name not in TOOL_REGISTRY:
        raise ContractError(FailCode.FAIL_SCHEMA, "unknown tool: " + str(tool_name))
    if called_by_model and tool_name not in READ_ONLY_TOOLS:
        raise ContractError(FailCode.FAIL_AUTHZ,
                            "model may select read-only tools only: " + tool_name)
    fn = TOOL_REGISTRY[tool_name]
    if tool_name == ToolName.PROPOSE_DIFFICULTY_RECORD.value:
        return fn(runtime, payload, task_version_id=task_version_id,
                  escalation_context=escalation_context)
    if tool_name == ToolName.SAVE_DIFFICULTY_RECORD.value:
        if proposal is None:
            raise ContractError(FailCode.FAIL_BUSINESS_VALIDATION, "missing server-held proposal")
        return fn(runtime, payload, proposal=proposal, fault=fault)
    return fn(runtime, payload)
