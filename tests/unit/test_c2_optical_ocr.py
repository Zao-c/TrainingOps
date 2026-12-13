"""Safety invariants for a second OCR pass on unevenly lit alarm screens."""
from io import BytesIO
from unittest.mock import Mock

import pytest
from PIL import Image, ImageDraw, ImageFilter, ImageStat

from src.vision.alarm_extractor import AlarmExtractor
from src.vision.ocr_fast import OCRFast
from src.vision.preprocess import enhance_for_ocr


def screen(background, foreground):
    image = Image.new("RGB", (320, 200), (background,) * 3)
    draw = ImageDraw.Draw(image)
    for x in range(30, 270, 16):
        draw.rectangle((x, 50, x + 7, 150), fill=(foreground,) * 3)
    return image


def png(image):
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


KUKA_TEXT = "DEVICE MODEL: KUKA KRC4\nALARM CODE: KSS00404"


@pytest.mark.parametrize("raw,expected", [
    ("KSS00404", "KSS00404"), ("KSS15002", "KSS15002"), ("KSSOO4O4", "KSS00404"),
])
def test_labelled_kuka_code_short_circuits_retry(raw, expected):
    text = f"DEVICE MODEL: KUKA KRC4\nALARM CODE: {raw}"
    backend = Mock(return_value=text)
    result = AlarmExtractor(ocr=OCRFast(backend)).extract(png(screen(25, 95)), mode="ocr_only")
    assert result.accepted and result.alarm_code == expected and result.screen_text == text
    backend.assert_called_once()


@pytest.mark.parametrize("text", [
    "MODEL: KUKA KRC4\nALARM CODE: KSS0404",
    "MODEL: KUKA KRC4\nALARM CODE: KSS000404",
    "MODEL: KUKA KRC4\nALARM CODE: KSS00A04",
    "MODEL: KUKA KRC4\nPOSITION: KSS00404",
    "MODEL: KUKA KRC4\nALARM CODE: KSS00404\nALARM CODE: KSS00405",
    "MODEL: ABB IRC5\nALARM CODE: KSSOO4O4",
    "MODEL: ABB IRC5\nALARM CODE: KSS00404",
    "ACTIVE ALARM\n50204\nHISTORY / ACKNOWLEDGED\nMODEL: ABB IRC5",
])
def test_kuka_needs_label_valid_slots_and_unambiguous_evidence(text):
    result = AlarmExtractor(ocr=OCRFast(lambda _: text)).extract(png(screen(25, 95)), mode="ocr_only")
    assert not result.accepted and result.needs_retake and result.alarm_code is None


@pytest.mark.parametrize("background,foreground", [(25, 95), (190, 135)], ids=["dim", "washed_out"])
def test_retry_uses_enhanced_pixels_and_requires_both_identifiers(background, foreground):
    image = screen(background, foreground)
    original = image.tobytes()
    enhanced = enhance_for_ocr(image)
    assert enhanced is not None and image.tobytes() == original
    assert ImageStat.Stat(enhanced.convert("L")).stddev[0] > ImageStat.Stat(image.convert("L")).stddev[0]
    reader = Mock(side_effect=["DEVICE MODEL: KUKA KRC4", KUKA_TEXT])
    result = AlarmExtractor(ocr=OCRFast(reader)).extract(png(image), mode="ocr_only")
    assert result.accepted and result.alarm_code == "KSS00404"
    assert reader.call_count == 2
    assert reader.call_args_list[0].args[0].tobytes() == original
    assert reader.call_args_list[1].args[0].tobytes() == enhanced.tobytes()


def test_two_incomplete_transcriptions_cannot_be_spliced_into_one_acceptance():
    reader = Mock(side_effect=["DEVICE MODEL: KUKA KRC4", "ALARM CODE: KSS00404"])
    result = AlarmExtractor(ocr=OCRFast(reader)).extract(png(screen(25, 95)), mode="ocr_only")
    assert reader.call_count == 2
    assert result.route_stage == "blocked_low_confidence" and not result.accepted


def test_retry_cannot_replace_an_already_read_device_model():
    reader = Mock(side_effect=["MODEL: KUKA KRC5", KUKA_TEXT])
    result = AlarmExtractor(ocr=OCRFast(reader)).extract(png(screen(25, 95)), mode="ocr_only")
    assert reader.call_count == 2
    assert result.route_stage == "blocked_low_confidence" and not result.accepted
    assert result.device_model == "KUKA KRC5" and result.alarm_code is None


def test_active_alarm_precedes_history_and_history_alone_cannot_trigger_retry():
    model = "MODEL: ABB IRC5\n"
    history = "HISTORY / ACKNOWLEDGED\nALARM CODE: 50056"
    for active, expected in [("ACTIVE ALARM\n50204\n", "50204"), ("", None)]:
        reader = Mock(return_value=model + active + history)
        result = AlarmExtractor(ocr=OCRFast(reader)).extract(png(screen(25, 95)), mode="ocr_only")
        assert result.alarm_code == expected and result.accepted == bool(expected)
        reader.assert_called_once()


def test_full_contrast_miss_does_not_trigger_second_ocr():
    image = screen(0, 255)
    reader = Mock(return_value="MODEL: KUKA KRC4")
    assert enhance_for_ocr(image) is None
    result = AlarmExtractor(ocr=OCRFast(reader)).extract(png(image), mode="ocr_only")
    assert result.route_stage == "blocked_low_confidence" and not result.accepted
    reader.assert_called_once()


@pytest.mark.parametrize("image,reason", [
    (screen(25, 95).filter(ImageFilter.GaussianBlur(12)), "blurred_or_low_detail_image"),
    (Image.new("RGB", (320, 200), "white"), "overexposed_image"),
])
def test_severe_quality_failure_cannot_reach_ocr_retry_or_vlm(image, reason):
    reader = Mock(return_value=KUKA_TEXT)
    vlm = Mock()
    result = AlarmExtractor(ocr=OCRFast(reader), vlm=vlm).extract(png(image), mode="cascade")
    assert result.rejection_reason == reason
    assert result.route_stage == "blocked_low_confidence" and not result.accepted
    reader.assert_not_called()
    vlm.extract.assert_not_called()
