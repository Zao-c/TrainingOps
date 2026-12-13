"""T2 routing, multimodal wire protocol, and the real T1 hand-off."""
import base64
import json
from io import BytesIO
from unittest.mock import Mock

import httpx
import pytest
from PIL import Image, ImageDraw
from pydantic import ValidationError
from sqlalchemy import event, func, select

from scripts.seed_learning_demo import seed_learning_demo
from src.agent.troubleshoot_flow import (
    STATE_ESCALATED,
    STATE_VERIFY_STEP,
    TroubleshootProposalRow,
    TroubleshootSessionRow,
    TroubleshootStepRow,
)
from src.api.app import V2Application
from src.auth.seed import SEED_PASSWORD
from src.vision.alarm_extractor import AlarmExtractor
from src.vision.ocr_fast import OCRFast
from src.vision.schemas import VisionFields
from src.vision.troubleshoot_bridge import MAX_IMAGE_REQUEST_BYTES
from src.vision.vlm_client import VLMClient, VLMResponse


FIELDS = {
    "device_model": "TRAINER X1",
    "alarm_code": "E-1201",
    "screen_text": "Alarm E-1201",
    "confidence": 0.93,
}
ROUTE = "/api/troubleshoot/from-image"
STUDENT = {"X-Session-Token": "demo-student-a", "Content-Type": "application/json"}


@pytest.fixture
def photo():
    image = Image.new("RGB", (320, 200), "#15253a")
    draw = ImageDraw.Draw(image)
    draw.rectangle((35, 45, 285, 150), fill="white")
    draw.text((110, 90), FIELDS["screen_text"], fill="black")
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def stub(fields=None, *, confidence=0.93):
    result = VisionFields(**{**FIELDS, "confidence": confidence, **(fields or {})})
    return Mock(extract=Mock(return_value=result))


@pytest.mark.parametrize("mode", ["ocr_only", "cascade"])
def test_ocr_hit_never_calls_vlm(photo, mode):
    ocr, vlm = stub(), Mock()
    result = AlarmExtractor(ocr=ocr, vlm=vlm).extract(photo, mode=mode)
    assert result.accepted and result.route_stage == "ocr_fast"
    assert result.alarm_code == "E-1201"
    assert result.tokens == 0 and not result.vlm_attempted
    ocr.extract.assert_called_once_with(photo)
    vlm.extract.assert_not_called()


@pytest.mark.parametrize("text", [
    "Model: ABB IRC5\nAxis X: 50204\nHistorical event: 50204",
    "Model: ABB IRC5\nAlarm code: 50204\nAlarm code: 50205",
    "Model: TRAINER X1\nAlarm code: 50204",
])
def test_ocr_requires_an_unambiguous_labelled_alarm(photo, text):
    result = AlarmExtractor(ocr=OCRFast(backend=lambda _: text)).extract(photo, mode="ocr_only")
    assert result.route_stage == "blocked_low_confidence"
    assert result.alarm_code is None and result.needs_retake


@pytest.mark.parametrize("model,raw,expected", [
    ("ABB IRC5", "50204", "50204"),
    ("FANUC R-30iB", "SRVO-OOI", "SRVO-001"),
    ("SIEMENS S7-1200", "FOOOI", "F0001"),
])
def test_ocr_reads_alarm_label_and_preserves_transcription(photo, model, raw, expected):
    screen = f"Device model: {model}\nAxis X: 14329\nAlarm code: {raw}"
    result = AlarmExtractor(ocr=OCRFast(backend=lambda _: screen)).extract(photo, mode="ocr_only")
    assert result.accepted and result.route_stage == "ocr_fast"
    assert result.alarm_code == expected and result.screen_text == screen


def test_severely_overexposed_photo_is_stopped_before_any_inference():
    output = BytesIO()
    Image.new("RGB", (320, 200), "white").save(output, format="PNG")
    backend, vlm = Mock(), Mock()
    result = AlarmExtractor(ocr=OCRFast(backend=backend), vlm=vlm).extract(output.getvalue())
    assert result.route_stage == "blocked_low_confidence"
    assert result.rejection_reason == "overexposed_image"
    assert result.needs_retake and not result.accepted
    backend.assert_not_called()
    vlm.extract.assert_not_called()


@pytest.mark.parametrize("mode", ["cascade", "vlm_only"])
def test_vlm_runs_after_ocr_miss_or_in_vlm_only(photo, mode):
    ocr = stub(confidence=0.8)
    fields = VisionFields(**FIELDS)
    vlm = Mock(extract=Mock(return_value=VLMResponse(fields=fields, tokens=79)))
    result = AlarmExtractor(ocr=ocr, vlm=vlm).extract(photo, mode=mode)
    assert result.accepted and result.route_stage == "vlm_fallback"
    assert result.tokens == 79 and result.vlm_attempted
    vlm.extract.assert_called_once_with(photo)
    assert ocr.extract.call_count == (1 if mode == "cascade" else 0)


@pytest.mark.parametrize(
    "overrides",
    [{"confidence": 0.64}, {"alarm_code": None}, {"device_model": None}],
)
def test_vlm_low_confidence_or_incomplete_pair_blocks(photo, overrides):
    fields = VisionFields(**{**FIELDS, **overrides})
    vlm = Mock(extract=Mock(return_value=VLMResponse(fields=fields, tokens=20)))
    result = AlarmExtractor(ocr=stub(confidence=0.2), vlm=vlm).extract(photo)
    assert not result.accepted and result.needs_retake
    assert result.route_stage == "blocked_low_confidence"
    assert result.rejection_reason
    assert result.tokens == 20


@pytest.mark.parametrize("bad_fields", [
    {**FIELDS, "instructions": ["Restart the device"]},
    {**FIELDS, "confidence": "0.93"},
    {**FIELDS, "confidence": 1.01},
    {key: value for key, value in FIELDS.items() if key != "device_model"},
])
def test_four_field_contract_rejects_extra_missing_and_wrong_types(bad_fields):
    with pytest.raises(ValidationError):
        VisionFields.model_validate(bad_fields)


def provider(photo, content):
    def reply(request):
        assert request.method == "POST"
        assert request.url.path == "/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer test-key"
        wire = json.loads(request.content)
        assert wire["model"] == "qwen3-vl"
        schema = wire["response_format"]["json_schema"]["schema"]
        assert schema["additionalProperties"] is False
        assert set(schema["required"]) == set(FIELDS)
        image = next(part for msg in wire["messages"] if isinstance(msg["content"], list)
                     for part in msg["content"] if part["type"] == "image_url")
        prefix, encoded = image["image_url"]["url"].split(",", 1)
        assert prefix == "data:image/png;base64"
        assert base64.b64decode(encoded, validate=True) == photo
        return httpx.Response(200, json={
            "choices": [{"message": {"content": content}}],
            "usage": {"total_tokens": 54},
        })
    return VLMClient(base_url="https://local.test/v1", api_key="test-key", model="qwen3-vl",
                     transport=httpx.MockTransport(reply))


def test_vlm_wire_protocol_and_strict_response(photo):
    vlm = provider(photo, json.dumps(FIELDS))
    result = AlarmExtractor(vlm=vlm).extract(photo, mode="vlm_only")
    assert result.accepted and result.tokens == 54
    assert result.screen_text == FIELDS["screen_text"]


@pytest.mark.parametrize("content", [
    "not JSON",
    json.dumps({**FIELDS, "teacher_verified": True}),
    json.dumps({key: value for key, value in FIELDS.items() if key != "alarm_code"}),
])
def test_vlm_rejects_invalid_response(photo, content):
    result = AlarmExtractor(vlm=provider(photo, content)).extract(photo, mode="vlm_only")
    assert not result.accepted and result.needs_retake
    assert result.route_stage != "vlm_fallback"
    assert result.vlm_attempted
    assert result.tokens == 54


def test_vlm_missing_configuration_degrades_without_claiming_a_call(photo, monkeypatch):
    monkeypatch.delenv("VLM_BASE_URL", raising=False)
    result = AlarmExtractor(ocr=stub(confidence=0.3)).extract(photo)
    assert result.route_stage == "vlm_unavailable" and result.degraded
    assert result.needs_retake and not result.accepted and not result.vlm_attempted


def test_vlm_timeout_degrades_after_an_attempt(photo):
    def timeout(request):
        raise httpx.ReadTimeout("provider timed out", request=request)

    vlm = VLMClient(base_url="https://local.test/v1", model="qwen3-vl",
                    transport=httpx.MockTransport(timeout))
    result = AlarmExtractor(vlm=vlm).extract(photo, mode="vlm_only")
    assert result.route_stage == "vlm_unavailable" and result.degraded
    assert result.needs_retake and not result.accepted and result.vlm_attempted


@pytest.fixture
def app(tmp_path):
    return V2Application(str(tmp_path / "core.db"), str(tmp_path / "checkpoint.db"),
                         str(tmp_path / "trace.jsonl"), rag_source="none")


def request(app, method, path, body=None, headers=STUDENT):
    status, _, content = app.dispatch(method, path, headers, json.dumps(body or {}).encode())
    return status, json.loads(content)


def upload(app, photo, **fields):
    return request(app, "POST", ROUTE, {
        "class_id": "C1-SYN",
        "image_base64": base64.b64encode(photo).decode("ascii"),
        **fields,
    })


def row_counts(app):
    with app.Session() as session:
        return tuple(session.scalar(select(func.count()).select_from(table)) for table in
                     (TroubleshootSessionRow, TroubleshootStepRow, TroubleshootProposalRow))


def capture_writes(app):
    writes = []

    @event.listens_for(app.Session.kw["bind"], "before_cursor_execute")
    def record_write(conn, cursor, statement, params, context, executemany):
        if statement.lstrip().split(None, 1)[0].upper() in {"INSERT", "UPDATE", "DELETE"}:
            writes.append(statement)

    return writes


def test_image_route_uses_t1_page_refs_and_keeps_teacher_pending(app, photo):
    app.troubleshoot.image_extractor = AlarmExtractor(ocr=stub())
    status, started = upload(app, photo)
    assert status == 200 and started["state"] == STATE_VERIFY_STEP
    assert started["vision"]["route_stage"] == "ocr_fast"
    assert started["evidence_status"] == "student_reported"
    assert started["manual_is_synthetic"]
    assert started["steps"] and all(step["manual_ref"]["page"] == 42 for step in started["steps"])
    assert row_counts(app) == (1, 0, 0)

    status, escalated = request(app, "POST", "/api/troubleshoot/step", {
        "class_id": "C1-SYN", "session_id": started["session_id"],
        "step_index": 1, "outcome": "safety_hazard", "operation_id": "t2-case-step",
        "manual_refs": [started["steps"][0]["manual_ref"]],
    })
    assert status == 200 and escalated["state"] == STATE_ESCALATED
    assert escalated["proposal"]["detail"]["student_reported_only"] is True
    assert escalated["proposal"]["status"] == "pending_teacher_confirmation"
    with app.Session() as session:
        assert session.scalar(select(TroubleshootProposalRow.status)) == "pending_teacher_confirmation"


@pytest.mark.parametrize("mode,stage", [
    ("ocr_only", "blocked_low_confidence"),
    ("cascade", "vlm_unavailable"),
])
def test_blocked_http_requests_never_retrieve_or_write(app, photo, monkeypatch, mode, stage):
    monkeypatch.delenv("VLM_BASE_URL", raising=False)
    app.troubleshoot.image_extractor = AlarmExtractor(ocr=stub(confidence=0.31))
    app.troubleshoot.flow.retriever = Mock()
    writes = capture_writes(app)

    status, body = upload(app, photo, mode=mode)
    assert status == 200 and body["state"] == "BLOCKED" and body["ok"] is False
    assert body["vision"]["route_stage"] == stage and body["vision"]["needs_retake"]
    assert "重拍" in body["message"] and "手动" in body["message"]
    assert body["steps"] == [] and body["citations"] == []
    app.troubleshoot.flow.retriever.search.assert_not_called()
    assert row_counts(app) == (0, 0, 0) and writes == []


def test_real_auth_blocked_upload_does_not_write_session_activity(tmp_path, monkeypatch, photo):
    monkeypatch.setenv("V2_ENV", "development")
    monkeypatch.setenv("V2_AUTH_MODE", "real")
    app = V2Application(str(tmp_path / "core.db"), str(tmp_path / "checkpoint.db"),
                        str(tmp_path / "trace.jsonl"), rag_source="none")
    seed_learning_demo(app.Session)
    status, login = request(app, "POST", "/api/auth/login", {
        "username": "student_a", "password": SEED_PASSWORD,
    }, headers={"Content-Type": "application/json"})
    assert status == 200
    app.troubleshoot.image_extractor = AlarmExtractor(ocr=stub(confidence=0.2))
    writes = capture_writes(app)

    status, body = request(app, "POST", ROUTE, {
        "class_id": "C1-SYN", "mode": "ocr_only",
        "image_base64": base64.b64encode(photo).decode("ascii"),
    }, headers={**STUDENT, "X-Session-Token": login["token"]})
    assert status == 200 and body["state"] == "BLOCKED"
    assert row_counts(app) == (0, 0, 0) and writes == []


def test_oversized_image_envelope_never_reaches_the_extractor(app):
    extractor = Mock()
    app.troubleshoot.image_extractor = extractor
    oversized = b" " * (MAX_IMAGE_REQUEST_BYTES + 1)
    status, _, _ = app.dispatch("POST", ROUTE, STUDENT, oversized)
    assert status == 413
    extractor.extract.assert_not_called()
    assert row_counts(app) == (0, 0, 0)


def test_unknown_alarm_cannot_borrow_a_known_codes_citations(app, photo):
    app.troubleshoot.image_extractor = AlarmExtractor(
        ocr=stub({"alarm_code": "E-1201X", "screen_text": "Alarm E-1201X"}),
    )
    status, body = upload(app, photo)
    assert status == 200 and body["state"] == "NOT_FOUND"
    assert body["steps"] == [] and body["citations"] == []
    assert row_counts(app) == (0, 0, 0)


@pytest.mark.parametrize("fields,status", [
    ({"class_id": "C2-SYN"}, 403),
    ({"role": "teacher"}, 400),
    ({"teacher_verified": True}, 400),
    ({"image_base64": "not@base64"}, 400),
    ({"mode": "anything"}, 400),
])
def test_image_route_validates_request_before_running_extraction(app, photo, fields, status):
    extractor = Mock()
    app.troubleshoot.image_extractor = extractor
    actual, _ = upload(app, photo, **fields)
    assert actual == status
    extractor.extract.assert_not_called()
    assert row_counts(app) == (0, 0, 0)
