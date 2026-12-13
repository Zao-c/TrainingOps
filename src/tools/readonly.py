"""Three read-only tools — no business writes, ever."""
from __future__ import annotations
from typing import Any, Dict
from src.contracts import (
    ContractError, FailCode, parse_tool_input,
    GetLessonTaskInput, GetTrainingProgressInput, SearchLessonMaterialsInput,
)
from .runtime import ToolRuntime


def get_lesson_task(runtime: ToolRuntime, payload: Dict[str, Any]) -> Dict[str, Any]:
    args = parse_tool_input(GetLessonTaskInput, payload)
    out = runtime.repo.get_lesson_task(runtime.ctx, args.published_task_id)
    runtime.emit(tool_name="get_lesson_task", response_status="ok",
                 validation_result="PASS", training_run_id="",
                 evidence_ids=out.material_refs)
    return out.model_dump()


def get_training_progress(runtime: ToolRuntime, payload: Dict[str, Any]) -> Dict[str, Any]:
    args = parse_tool_input(GetTrainingProgressInput, payload)
    out = runtime.repo.get_training_progress(runtime.ctx, args.training_run_id)
    runtime.emit(tool_name="get_training_progress", response_status="ok",
                 validation_result="PASS", training_run_id=args.training_run_id,
                 evidence_ids=[d.record_id for d in out.unresolved_difficulties])
    return out.model_dump()


def search_lesson_materials(runtime: ToolRuntime, payload: Dict[str, Any]) -> Dict[str, Any]:
    args = parse_tool_input(SearchLessonMaterialsInput, payload)
    out = runtime.repo.search_lesson_materials(
        runtime.ctx, args.task_version_id, args.query, args.top_k)
    runtime.emit(tool_name="search_lesson_materials", response_status="ok",
                 validation_result="PASS", evidence_ids=[e.evidence_id for e in out.evidences])
    return out.model_dump()
