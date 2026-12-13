"""Contracts for alarm extraction and the server's routing decision."""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

ExtractionMode = Literal["ocr_only", "vlm_only", "cascade"]
RouteStage = Literal[
    "ocr_fast", "vlm_fallback", "blocked_low_confidence", "vlm_unavailable"
]
RETAKE_GUIDANCE = "请调整角度重拍，确保设备型号和报警码清晰可见，或手动输入报警码。"


class VisionFields(BaseModel):
    """The four required fields that a backend can supply."""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    device_model: Optional[str] = Field(max_length=128)
    alarm_code: Optional[str] = Field(max_length=64)
    screen_text: str = Field(max_length=2000)
    confidence: float = Field(ge=0, le=1, allow_inf_nan=False)

    @property
    def has_identifiers(self) -> bool:
        return bool(self.device_model and self.alarm_code)


class VisionResult(VisionFields):
    """Extraction with metadata generated entirely on the server."""

    route_stage: RouteStage
    rejection_reason: Optional[str] = None
    latency_ms: float = Field(ge=0)
    tokens: Optional[int] = Field(default=0, ge=0)
    needs_retake: bool = False
    degraded: bool = False
    vlm_attempted: bool = False

    @property
    def accepted(self) -> bool:
        return (
            self.route_stage in ("ocr_fast", "vlm_fallback")
            and self.has_identifiers
            and not self.needs_retake
            and not self.degraded
        )

    @property
    def guidance(self) -> Optional[str]:
        return RETAKE_GUIDANCE if self.needs_retake else None
