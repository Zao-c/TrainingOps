"""The paired GPU benchmark must preserve local hard stops and charge both stages."""
from unittest.mock import Mock

from scripts.eval_c2_qwen3vl_dual_gpu import evaluate_shard
from src.vision.schemas import VisionResult


def test_paired_cascade_reuses_ocr_and_only_infers_again_for_recoverable_miss():
    hit = VisionResult(device_model="KUKA KRC4", alarm_code="KSS00404", screen_text="",
                       confidence=0.92, route_stage="ocr_fast", latency_ms=8)
    miss = hit.model_copy(update={"route_stage": "blocked_low_confidence", "needs_retake": True,
                                  "alarm_code": None, "rejection_reason": "ocr_missing_identifiers"})
    hard_stop = miss.model_copy(update={"rejection_reason": "blurred_or_low_detail_image"})
    whiteout = miss.model_copy(update={"rejection_reason": "overexposed_image"})
    vlm = hit.model_copy(update={"route_stage": "vlm_fallback", "latency_ms": 32,
                                 "vlm_attempted": True, "tokens": 19})
    second_call = vlm.model_copy(update={"latency_ms": 41, "tokens": 23})
    extractor = Mock()
    extractor.extract.side_effect = [vlm, vlm, second_call, hard_stop, whiteout]
    archive = Mock()
    archive.read.side_effect = lambda key: key
    jobs = [("hit", "a", hit), ("miss", "b", miss), ("blur", "c", hard_stop), ("white", "d", whiteout)]
    results = dict(evaluate_shard(extractor, archive, jobs))
    assert [call.args[0] for call in extractor.extract.call_args_list] == [
        f"vision_eval_200/{name}" for name in ("a", "b", "b", "c", "d")
    ]
    assert results["hit"]["cascade"] == hit
    assert results["blur"]["cascade"] == hard_stop
    assert results["white"]["cascade"] == whiteout
    assert results["miss"]["vlm_only"] == vlm
    assert results["miss"]["cascade"].latency_ms == 49
    assert results["miss"]["cascade"].tokens == 23
