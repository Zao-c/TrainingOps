# -*- coding: utf-8 -*-
"""WP04/WP05 正式入口的输入契约。

放在独立模块而不是塞进 `contracts/schemas.py`：
  * `schemas.py` 是冻结的工具契约（5 工具 + AgentState），新增字段会牵动
    「契约不变」这条断言；
  * 这些模型只服务 HTTP 适配层，不参与 Agent 图，混进去会让
    「哪些字段是冻结契约」变得不可判定。

规则与其它输入模型一致：`extra=forbid`，身份字段不可能混进来。
"""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ClarifyGoalInput(_Strict):
    """POST /api/teacher/goal/clarify"""
    utterance: str = Field(default="", max_length=500)
    class_id: str = Field(default="", max_length=64)
    lesson_id: str = Field(default="", max_length=64)
    start: str = Field(default="", max_length=8)
    end: str = Field(default="", max_length=8)
    date_text: str = Field(default="", max_length=120)


class VerifyGoalInput(_Strict):
    """POST /api/teacher/goal/verify —— 只读查证，绝不写库。"""
    class_id: str = Field(min_length=1, max_length=64)
    lesson_id: str = Field(min_length=1, max_length=64)
    date: str = Field(min_length=8, max_length=32)
    start: str = Field(min_length=4, max_length=8)
    end: str = Field(min_length=4, max_length=8)


class ProposeGoalInput(_Strict):
    """POST /api/teacher/goal/propose —— 给出提案，绝不写库。"""
    class_id: str = Field(min_length=1, max_length=64)
    lesson_id: str = Field(min_length=1, max_length=64)
    date: str = Field(min_length=8, max_length=32)
    start: str = Field(min_length=4, max_length=8)
    end: str = Field(min_length=4, max_length=8)
    purpose: str = Field(default="机器人搬运训练", max_length=200)
    task_version_id: str = Field(default="", max_length=64)


class ApproveGoalInput(_Strict):
    """POST /api/teacher/goal/approve —— 唯一会落库的教师入口。"""
    plan_id: str = Field(min_length=1, max_length=64)
    revision_no: int = Field(ge=1, le=10000)
    decision: str = Field(default="approve", max_length=32)
    decision_id: str = Field(default="", max_length=64)
    operation_id: str = Field(default="", max_length=64)
