from __future__ import annotations
from typing import List, Optional
from pydantic import BaseModel, ConfigDict, Field


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class MaterialRef(_Strict):
    """调用方显式传入的资料引用；authorized=False 或非当前课次版本会被忽略。"""
    evidence_id: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=200)
    task_version_id: str = Field(min_length=1, max_length=64)
    authorized: bool
    summary: str = Field(default="", max_length=500)


class GenerationRequest(_Strict):
    task_version_id: str = Field(min_length=1, max_length=64)
    lesson_title: str = Field(min_length=1, max_length=200)
    goal: str = Field(min_length=1, max_length=500)
    steps: List[str] = Field(min_length=1, max_length=20)
    materials: List[MaterialRef] = Field(default_factory=list, max_length=20)
    class_id: str = Field(min_length=1, max_length=64)
    period_minutes: int = Field(default=45, ge=4, le=480)


class TaskBookSection(_Strict):
    heading: str
    body: str


class SlideOutline(_Strict):
    index: int
    title: str
    bullets: List[str] = Field(default_factory=list)
    speaker_note: str = Field(min_length=1, max_length=500)


class GenerationResult(_Strict):
    task_version_id: str
    lesson_title: str
    task_book_markdown: str
    lesson_plan_markdown: str
    ppt_outline: List[SlideOutline]
    used_evidence_ids: List[str]
    ignored_unauthorized_ids: List[str]
    needs_human_review: bool
    generator: str
    disclaimer: str
