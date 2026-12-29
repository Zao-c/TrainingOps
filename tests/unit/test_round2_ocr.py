from unittest.mock import Mock

import pytest

from src.vision.ocr_fast import _read_ids
from src.vision.alarm_extractor import AlarmExtractor


@pytest.mark.parametrize("text", [
    "历史报警\n报警码: 50204",
    "NO CURRENT FAULT\nFAULT CODE: 50204",
    "CLEARED ALARMS\nALARM CODE: 50204",
    "ACTIVE ALARM\nALARM CODE: 50204\nALARM CODE: 50056",
])
def test_conflicts_do_not_fall_through_to_remote(text):
    fields, retry = _read_ids("MODEL: ABB IRC5\n"+text)
    assert not retry and not fields.has_identifiers
    remote = Mock()
    local = Mock()
    local.extract.return_value = fields
    result = AlarmExtractor(ocr=local, vlm=remote).extract(b"fixture")
    assert not result.accepted and not result.vlm_attempted
    remote.extract.assert_not_called()


def test_history_above_active_cannot_supply_a_model():
    fields, retry = _read_ids("HISTORY\nMODEL: ABB IRC5\nCURRENT ALARM\nALARM CODE: 50204")
    assert not retry and not fields.has_identifiers


def test_labeled_chinese_sections():
    fields, _ = _read_ids("型号: ABB IRC5\n历史报警\n报警码: 50056\n当前报警\n报警码: 50204")
    assert fields.alarm_code == "50204"
