"""Frozen enumerations — docs/specs/contract-dictionary.md §2."""
from enum import Enum
from typing import FrozenSet


class Intent(str, Enum):
    ASK_TODAY_TASK = "ASK_TODAY_TASK"
    ASK_STEP_KNOWLEDGE = "ASK_STEP_KNOWLEDGE"
    ASK_PROGRESS = "ASK_PROGRESS"
    REQUEST_DIFFICULTY = "REQUEST_DIFFICULTY"
    UNKNOWN = "UNKNOWN"


class ConfirmAction(str, Enum):
    """Human-confirmation input signal. NOT stored in AgentState.intent."""
    CONFIRM = "CONFIRM"
    MODIFY = "MODIFY"
    CANCEL = "CANCEL"


class FailCode(str, Enum):
    FAIL_AUTHZ = "FAIL_AUTHZ"
    FAIL_SCHEMA = "FAIL_SCHEMA"
    FAIL_NOT_FOUND = "FAIL_NOT_FOUND"
    FAIL_VERSION_CONFLICT = "FAIL_VERSION_CONFLICT"
    FAIL_PERMISSION_EXPIRED = "FAIL_PERMISSION_EXPIRED"
    FAIL_BUSINESS_VALIDATION = "FAIL_BUSINESS_VALIDATION"
    FAIL_LLM_ROUTE = "FAIL_LLM_ROUTE"
    FAIL_TIMEOUT = "FAIL_TIMEOUT"
    FAIL_DB = "FAIL_DB"
    FAIL_DUPLICATE_OPERATION = "FAIL_DUPLICATE_OPERATION"


class DifficultyStatus(str, Enum):
    """F09: two independent write paths; student_reported never auto-upgrades."""
    STUDENT_REPORTED = "student_reported"
    TEACHER_VERIFIED = "teacher_verified"


class Role(str, Enum):
    STUDENT = "student"
    TEACHER = "teacher"
    ADMIN = "admin"


class ToolName(str, Enum):
    GET_LESSON_TASK = "get_lesson_task"
    GET_TRAINING_PROGRESS = "get_training_progress"
    SEARCH_LESSON_MATERIALS = "search_lesson_materials"
    PROPOSE_DIFFICULTY_RECORD = "propose_difficulty_record"
    SAVE_DIFFICULTY_RECORD = "save_difficulty_record"


READ_ONLY_TOOLS: FrozenSet[str] = frozenset({
    ToolName.GET_LESSON_TASK.value,
    ToolName.GET_TRAINING_PROGRESS.value,
    ToolName.SEARCH_LESSON_MATERIALS.value,
})

ALL_TOOL_NAMES: FrozenSet[str] = frozenset(t.value for t in ToolName)

WRITE_TOOL_NAME: str = ToolName.SAVE_DIFFICULTY_RECORD.value
