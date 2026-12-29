"""Route visual extraction evidence through the local OCR and remote VLM gates."""
from __future__ import annotations

from time import perf_counter
from typing import Optional, Protocol

from .ocr_fast import ImageInputError, OCRFast, OCRUnavailable, unsafe_to_retry
from .schemas import ExtractionMode, RouteStage, VisionFields, VisionResult
from .vlm_client import VLMClient, VLMResponse


class _OCR(Protocol):
    def extract(self, image_bytes: bytes) -> VisionFields: ...


class _VLM(Protocol):
    def extract(self, image_bytes: bytes) -> VLMResponse: ...


class AlarmExtractor:
    def __init__(self, ocr: Optional[_OCR] = None, vlm: Optional[_VLM] = None, *,
                 ocr_threshold: float = 0.85, confidence_threshold: float = 0.65) -> None:
        if not (0 < ocr_threshold <= 1 and 0 < confidence_threshold <= 1):
            raise ValueError("vision thresholds must be in (0, 1]")
        self.ocr = ocr if ocr is not None else OCRFast()
        self.vlm = vlm if vlm is not None else VLMClient()
        self.ocr_threshold = max(ocr_threshold, confidence_threshold)
        self.confidence_threshold = confidence_threshold

    def extract(self, image_bytes: bytes, mode: ExtractionMode = "cascade") -> VisionResult:
        if mode not in ("ocr_only", "vlm_only", "cascade"):
            raise ValueError("unsupported extraction mode")
        started = perf_counter()
        if mode != "vlm_only":
            try:
                ocr = self.ocr.extract(image_bytes)
            except ImageInputError as exc:
                return _result(started, "blocked_low_confidence", reason=str(exc))
            except OCRUnavailable as exc:
                if mode == "ocr_only":
                    return _result(started, "blocked_low_confidence", reason=str(exc), degraded=True)
            else:
                if ocr.has_identifiers and ocr.confidence >= self.ocr_threshold:
                    return _result(started, "ocr_fast", fields=ocr)
                if mode == "cascade" and unsafe_to_retry(ocr.screen_text):
                    return _result(started, "blocked_low_confidence", fields=ocr,
                                   reason="ocr_ambiguous_or_inactive")
                if mode == "ocr_only":
                    reason = "ocr_missing_identifiers" if not ocr.has_identifiers else "ocr_low_confidence"
                    return _result(started, "blocked_low_confidence", fields=ocr, reason=reason)

        try:
            response = self.vlm.extract(image_bytes)
        except ImageInputError as exc:
            return _result(started, "blocked_low_confidence", reason=str(exc))

        usage = {"tokens": response.tokens, "attempted": response.attempted}
        if response.unavailable:
            return _result(started, "vlm_unavailable", reason=response.reason, degraded=True, **usage)
        fields = response.fields
        if fields is None:
            return _result(started, "blocked_low_confidence", reason=response.reason, degraded=True, **usage)
        if not fields.has_identifiers or fields.confidence < self.confidence_threshold:
            reason = "vlm_low_confidence" if fields.has_identifiers else "vlm_missing_identifiers"
            return _result(started, "blocked_low_confidence", fields=fields, reason=reason, **usage)
        return _result(started, "vlm_fallback", fields=fields, **usage)


def _result(started: float, stage: RouteStage, *, fields: Optional[VisionFields] = None,
            reason: Optional[str] = None, tokens: Optional[int] = 0, attempted: bool = False,
            degraded: bool = False) -> VisionResult:
    if fields is None:
        fields = VisionFields(device_model=None, alarm_code=None, screen_text="", confidence=0.0)
    return VisionResult(
        **fields.model_dump(), route_stage=stage, rejection_reason=reason,
        latency_ms=(perf_counter() - started) * 1000, tokens=tokens, degraded=degraded,
        vlm_attempted=attempted, needs_retake=stage in ("vlm_unavailable", "blocked_low_confidence"),
    )
