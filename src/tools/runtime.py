"""Tool runtime = server-side identity + repository + trace sink.

The LLM never constructs a ToolRuntime; it is created at request entry and
passed down. This is what makes P01-F11 unforgable at the tool boundary.
"""
from dataclasses import dataclass
from typing import Optional
from src.contracts import TrustedContext, JsonlTraceSink
from src.persistence import TrainingRepository


@dataclass(frozen=True)
class ToolRuntime:
    ctx: TrustedContext
    repo: TrainingRepository
    trace: Optional[JsonlTraceSink] = None

    def emit(self, *, tool_name: str, response_status: str, **fields) -> None:
        if self.trace is None:
            return
        from src.contracts import TraceEvent
        self.trace.emit(TraceEvent.from_fields(
            self.ctx.trace_id, request_id=self.ctx.request_id,
            tool_name=tool_name, response_status=response_status,
            user_hash=self.ctx.user_hash(), tenant_id=self.ctx.tenant_id,
            class_scope_ids=list(self.ctx.class_scope_ids),
            training_run_id=fields.pop("training_run_id", ""),
            thread_id=fields.pop("thread_id", ""),
            operation_id=fields.pop("operation_id", ""),
            record_id=fields.pop("record_id", ""),
            error_category=fields.pop("error_category", ""),
            validation_result=fields.pop("validation_result", ""),
            # W3: 实际运行的 Prompt 版本（白名单内字段，不含正文）。
            prompt_version=fields.pop("prompt_version", ""),
            **fields))
