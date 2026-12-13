"""Ledger input, materialized profile and consolidation result contracts."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated, Literal, Optional

from pydantic import (
    AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, StringConstraints,
    field_validator, model_validator,
)

from src.contracts.class_ids import canonical


Identifier = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
Topic = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]
Category = Literal["weakness", "habit_error"]
SourceType = Literal["student_reported", "teacher_verified", "system_observed"]


class _Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class MemoryScope(_Contract):
    tenant_id: Identifier
    user_id: Identifier
    class_id: Identifier

    @field_validator("tenant_id", "user_id", "class_id", mode="before")
    @classmethod
    def _check_scope_identifier(cls, value):
        if isinstance(value, str) and value != value.strip():
            raise ValueError("scope identifiers cannot have surrounding whitespace")
        return value

    @field_validator("class_id")
    @classmethod
    def _canonical_class(cls, class_id: str) -> str:
        return canonical(class_id)

    def key(self) -> tuple[str, str, str]:
        return self.tenant_id, self.user_id, self.class_id


class MemoryEvent(MemoryScope):
    event_id: Identifier
    session_id: Identifier
    topic: Topic
    kind: Literal["struggle", "habit_error", "mastery_verified", "troubleshoot"]
    summary: str
    occurred_at: AwareDatetime
    source_type: SourceType
    severity: int = Field(default=1, ge=1, le=5, strict=True)
    evidence_ref: Optional[Identifier] = None

    @field_validator("occurred_at")
    @classmethod
    def _utc(cls, value: datetime) -> datetime:
        return value.astimezone(timezone.utc)


class ProfileItem(_Contract):
    item_id: Identifier
    topic: Topic
    category: Category
    status: Literal["active", "resolved"]
    valid_from: AwareDatetime
    resolved_at: Optional[AwareDatetime] = None
    occurrence_count: int = Field(ge=1)
    evidence_event_ids: tuple[Identifier, ...] = Field(min_length=1)
    source_type: SourceType
    severity: int = Field(default=1, ge=1, le=5, strict=True)
    note: str = ""

    @model_validator(mode="after")
    def _check_window(self) -> ProfileItem:
        if self.status == "active" and self.resolved_at is None:
            return self
        if (self.status == "resolved" and self.resolved_at is not None
                and self.resolved_at > self.valid_from and self.source_type == "teacher_verified"):
            return self
        raise ValueError("invalid time window or verification source for the item status")


class StudentMemoryProfile(MemoryScope):
    active_items: tuple[ProfileItem, ...] = ()
    resolved_count: int = Field(default=0, ge=0)
    hard_facts_ref: dict[str, JsonValue] = Field(default_factory=dict)
    last_consolidated_at: Optional[AwareDatetime] = None
    version: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def _check_active(self) -> StudentMemoryProfile:
        if any(item.status != "active" for item in self.active_items):
            raise ValueError("active_items must contain active windows")
        return self


class StoredMemoryProfile(StudentMemoryProfile):
    resolved_items: tuple[ProfileItem, ...] = ()

    @model_validator(mode="after")
    def _check_archive(self) -> StoredMemoryProfile:
        if any(item.status != "resolved" for item in self.resolved_items):
            raise ValueError("resolved_items must contain resolved windows")
        if len(self.resolved_items) != self.resolved_count:
            raise ValueError("resolved_count must agree with the archive")
        return self


class ConsolidationResult(_Contract):
    profile: StoredMemoryProfile
    before_count: int
    after_count: int
    pruned_resolved_count: int
    fingerprint_before: str
    fingerprint_after: str
    ledger_unchanged: bool
    changed: bool
