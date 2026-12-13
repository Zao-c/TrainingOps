"""Replay all C2 negatives with the installed OCR engine (C2_LIVE_OCR=1)."""
import json
import os
from pathlib import Path

import pytest

from src.vision.alarm_extractor import AlarmExtractor


@pytest.mark.skipif(os.getenv("C2_LIVE_OCR") != "1", reason="requires installed CPU OCR and the C2 corpus")
def test_all_40_c2_negatives_block_with_zero_false_passes():
    corpus = Path(__file__).resolve().parents[2] / "assets" / "vision_eval_200"
    manifest = json.loads((corpus / "manifest.json").read_text(encoding="utf-8"))
    negatives = [item for item in manifest["samples"] if item["expected"] == "reject"]
    assert len({item["id"] for item in negatives}) == len(negatives) == 40

    extractor = AlarmExtractor()
    failures = {}
    for item in negatives:
        result = extractor.extract((corpus / item["image"]).read_bytes(), mode="ocr_only")
        if (result.route_stage != "blocked_low_confidence" or result.accepted
                or result.degraded or not result.needs_retake):
            failures[item["id"]] = (result.route_stage, result.rejection_reason, result.alarm_code)
    assert failures == {}
