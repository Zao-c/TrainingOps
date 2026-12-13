"""Start the existing manual-backed flow from an accepted image extraction."""
from __future__ import annotations

import base64
import binascii
from typing import Any, Dict, Optional

from pydantic import BaseModel, ConfigDict, ValidationError

from src.agent.troubleshoot_flow import TroubleshootFlow
from src.contracts import ContractError, FailCode, Role, TrustedContext
from src.vision.ocr_fast import MAX_IMAGE_BYTES
from src.vision.schemas import ExtractionMode


MAX_BASE64_CHARS = 4 * ((MAX_IMAGE_BYTES + 2) // 3)
# Room for the JSON envelope in addition to a complete base64 image.
MAX_IMAGE_REQUEST_BYTES = MAX_BASE64_CHARS + 8192


def check_upload_size(length: int, limit: int) -> None:
    if length > limit:
        raise ContractError(
            FailCode.FAIL_SCHEMA, "图片超过 4 MiB 或上传请求体过大",
            detail={"payload_too_large": True},
        )


class _ImageUpload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    class_id: str
    image_base64: str
    mode: ExtractionMode = "cascade"
    task_version_id: Optional[str] = None


def _decode_image(encoded: str) -> bytes:
    # Browser FileReader can send a data URL. MIME is detected from the image bytes.
    if encoded.startswith("data:image/"):
        header, separator, encoded = encoded.partition(",")
        if not separator or not header.endswith(";base64"):
            raise ContractError(FailCode.FAIL_SCHEMA, "图片 Data URL 必须使用 Base64 编码")
    check_upload_size(len(encoded), MAX_BASE64_CHARS)
    try:
        data = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ContractError(FailCode.FAIL_SCHEMA, "image_base64 不是有效的 Base64 图片上传") from exc
    if not data:
        raise ContractError(FailCode.FAIL_SCHEMA, "图片不能为空")
    check_upload_size(len(data), MAX_IMAGE_BYTES)
    return data


class TroubleshootBridge:
    def __init__(self, flow: TroubleshootFlow, extractor=None) -> None:
        if extractor is None:
            from src.vision.alarm_extractor import AlarmExtractor

            extractor = AlarmExtractor()
        self.flow = flow
        self.extractor = extractor

    def from_image(self, ctx: TrustedContext, body: Dict[str, Any]) -> Dict[str, Any]:
        try:
            upload = _ImageUpload.model_validate(body)
        except ValidationError as exc:
            # Pydantic errors can include the original body or base64 input.
            raise ContractError(
                FailCode.FAIL_SCHEMA,
                "仅接受 class_id、image_base64、mode 和 task_version_id，且类型必须有效",
            ) from exc
        class_id = upload.class_id.strip()
        self.flow._require_class(ctx, class_id)
        result = self.extractor.extract(_decode_image(upload.image_base64), mode=upload.mode)
        vision = result.model_dump(mode="json")
        if not result.accepted:
            return {
                "ok": False,
                "state": "BLOCKED",
                "found": False,
                "message": result.guidance,
                "steps": [],
                "citations": [],
                "vision": vision,
            }

        out = self.flow.start(
            ctx,
            class_id=class_id,
            symptom="\n".join(filter(None, (result.device_model, result.screen_text.strip()))),
            alarm_code=result.alarm_code,
            task_version_id=(upload.task_version_id or "").strip(),
            exact_alarm_match=True,
        )
        return {
            **out,
            "ok": True,
            "vision": vision,
            "evidence_status": "student_reported" if ctx.role is Role.STUDENT else "unverified",
        }
