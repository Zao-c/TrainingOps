"""Benchmark T2 offline OCR and, when configured, the real VLM and cascade."""
from __future__ import annotations

import argparse
import base64
from collections import Counter
from dataclasses import dataclass
import json
from math import isfinite
import os
from pathlib import Path
from statistics import mean
import sys
from typing import Optional

import httpx

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from src.vision.alarm_extractor import AlarmExtractor  # noqa: E402
from src.vision.ocr_fast import OCRFast  # noqa: E402
from src.vision.schemas import VisionResult  # noqa: E402
from src.vision.vlm_client import VLMClient  # noqa: E402


MODES = ("ocr_only", "vlm_only", "cascade")
MODEL_FIELDS = {"device_model", "alarm_code", "screen_text", "confidence"}
DEFAULT_MANIFEST = REPO / "assets" / "vision_eval" / "manifest.json"


@dataclass(frozen=True)
class Sample:
    id: str
    group: str
    scenario: str
    device_model: Optional[str]
    alarm_code: Optional[str]
    image: str
    expected: str


@dataclass
class Observation:
    sample: Sample
    result: VisionResult

    @property
    def exact(self) -> bool:
        return self.result.accepted and (
            normalize_id(self.result.device_model), normalize_id(self.result.alarm_code)
        ) == (normalize_id(self.sample.device_model), normalize_id(self.sample.alarm_code))


@dataclass
class Benchmark:
    mode: str
    observations: list[Observation]

    @property
    def total_tokens(self) -> Optional[int]:
        attempted = [item.result.tokens for item in self.observations if item.result.vlm_attempted]
        if any(tokens is None for tokens in attempted):
            return None
        return sum(attempted)

    def row(self, baseline: Optional[int], price_per_million: Optional[float]) -> list[str]:
        clear = [item for item in self.observations if item.sample.group == "clear"]
        complex_samples = [item for item in self.observations if item.sample.group == "complex"]
        positives = [item for item in self.observations if item.sample.expected == "extract"]
        negatives = [item for item in self.observations if item.sample.expected == "reject"]
        negative_blocked = sum(item.result.route_stage == "blocked_low_confidence" for item in negatives)
        false_accepts = sum(item.result.accepted for item in negatives)
        attempted = sum(item.result.vlm_attempted for item in self.observations)
        unavailable = sum(item.result.route_stage == "vlm_unavailable" for item in self.observations)
        latency = mean(item.result.latency_ms for item in self.observations)
        tokens = self.total_tokens
        savings = "n/a"
        if baseline and tokens is not None:
            savings = f"{1 - tokens / baseline:.1%}"
        cost = "n/a"
        if tokens is not None and price_per_million is not None:
            cost = f"{tokens * price_per_million / 1_000_000:.6f}"
        elif tokens == 0:
            cost = "0"
        return [
            self.mode,
            ratio(sum(item.exact for item in positives), len(positives)),
            ratio(sum(item.exact for item in clear), len(clear)),
            ratio(sum(item.exact for item in complex_samples), len(complex_samples)),
            ratio(negative_blocked, len(negatives)),
            ratio(false_accepts, len(negatives)),
            f"{latency:.1f}",
            ratio(attempted, len(self.observations)),
            str(unavailable),
            "unknown" if tokens is None else str(tokens),
            savings,
            cost,
        ]


def ratio(count: int, total: int) -> str:
    return f"{count}/{total} ({count / total:.1%})" if total else "n/a"


def normalize_id(value: Optional[str]) -> Optional[str]:
    """Compare case and spacing consistently with the OCR output contract."""
    return " ".join(value.split()).casefold() if value is not None else None


def benchmark(mode: str, samples: list[Sample], image_dir: Path, extractor: AlarmExtractor) -> Benchmark:
    return Benchmark(mode, [
        Observation(sample, extractor.extract((image_dir / sample.image).read_bytes(), mode=mode))
        for sample in samples
    ])


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(f"Offline protocol self-check failed: {message}")


def protocol_self_check(image: bytes) -> None:
    """Test the HTTP contract with local MockTransport and no model invocation."""
    good = {"device_model": "RB-6", "alarm_code": "E-1201", "screen_text": "ALARM CODE: E-1201", "confidence": 0.93}
    scenarios = {
        "valid": (json.dumps(good), "vlm_fallback"),
        "malformed": ("not JSON", "blocked_low_confidence"),
        "extra_field": (json.dumps({**good, "steps": ["fabricated procedure"]}), "blocked_low_confidence"),
        "missing_field": (json.dumps({key: value for key, value in good.items() if key != "screen_text"}), "blocked_low_confidence"),
        "low_confidence": (json.dumps({**good, "confidence": 0.2}), "blocked_low_confidence"),
        "timeout": (None, "vlm_unavailable"),
    }

    def responder(request: httpx.Request) -> httpx.Response:
        require(request.method == "POST" and request.url.path == "/v1/chat/completions", "chat/completions endpoint")
        require(request.headers.get("Authorization") == "Bearer offline-test", "API key header")
        body = json.loads(request.content)
        require(body["model"] == "Qwen3-VL-test", "model name")
        schema = body["response_format"]["json_schema"]["schema"]
        require(body["response_format"]["type"] == "json_schema" and
                body["response_format"]["json_schema"]["strict"] is True, "strict structured response format")
        require(set(schema["properties"]) == set(schema["required"]) == MODEL_FIELDS, "exactly four required fields")
        require(schema["additionalProperties"] is False, "extra model fields forbidden")
        input_images = [
            block["image_url"]["url"] for message in body["messages"] if isinstance(message["content"], list)
            for block in message["content"] if block["type"] == "image_url"
        ]
        require(len(input_images) == 1 and input_images[0].startswith("data:image/png;base64,"), "PNG data URL")
        require(base64.b64decode(input_images[0].split(",", 1)[1], validate=True) == image, "image bytes preserved")
        if content is None:
            raise httpx.ReadTimeout("synthetic timeout", request=request)
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}], "usage": {"total_tokens": 37}})

    for name, (content, route) in scenarios.items():
        client = VLMClient(base_url="http://protocol.invalid/v1", api_key="offline-test", model="Qwen3-VL-test", transport=httpx.MockTransport(responder))
        result = AlarmExtractor(vlm=client).extract(image, mode="vlm_only")
        require(result.route_stage == route, f"{name}: expected {route}, got {result.route_stage}")
        require(result.accepted == (name == "valid"), f"{name}: accepted state")
        require(result.vlm_attempted, f"{name}: sent a mock request")
        if name == "valid":
            require(result.alarm_code == "E-1201" and result.tokens == 37, "valid payload and usage")
        else:
            require(result.needs_retake and bool(result.rejection_reason), f"{name}: rejection guidance")

    offline = AlarmExtractor(ocr=OCRFast(backend=lambda _image: ""), vlm=VLMClient(base_url=""))
    for mode in ("vlm_only", "cascade"):
        unconfigured = offline.extract(image, mode=mode)
        require(unconfigured.route_stage == "vlm_unavailable" and unconfigured.degraded, f"{mode}: unconfigured VLM is explicitly degraded")
        require(not unconfigured.accepted and not unconfigured.vlm_attempted, f"{mode}: unconfigured VLM made no request")
    print(f"Offline protocol/guardrail check: {len(scenarios) + 2} passed (mock transport, no model results).")


def print_table(benchmarks: list[Benchmark], price_per_million: Optional[float]) -> None:
    vlm = next((item for item in benchmarks if item.mode == "vlm_only"), None)
    complete_baseline = vlm is not None and all(
        item.result.route_stage != "vlm_unavailable" for item in vlm.observations
    )
    baseline = vlm.total_tokens if complete_baseline else None
    headers = [
        "Mode", "Exact model + alarm", "Clear exact", "Complex exact", "Negative blocked",
        "Negative false passes", "Mean ms", "VLM requests", "Unavailable", "Total VLM tokens",
        "Token savings vs VLM only", "Est. cost",
    ]
    print("| " + " | ".join(headers) + " |")
    print("| " + " | ".join("---" for _ in headers) + " |")
    for item in benchmarks:
        print("| " + " | ".join(item.row(baseline, price_per_million)) + " |")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=(*MODES, "all"), default="all")
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--details", action="store_true", help="Print per-image JSON Lines with predicted fields and routing")
    parser.add_argument("--protocol-only", action="store_true", help="Run the local HTTP/guardrail self-check and skip benchmarking")
    parser.add_argument("--price-per-million-tokens", type=float, help="Optional blended rate for estimated token cost")
    args = parser.parse_args()
    price = args.price_per_million_tokens
    if price is not None and (not isfinite(price) or price < 0):
        parser.error("--price-per-million-tokens must be finite and nonnegative")
    if not args.manifest.is_file():
        parser.error("manifest missing; run python scripts/build_t2_vision_dataset.py first")
    samples = [Sample(**sample) for sample in json.loads(args.manifest.read_text(encoding="utf-8"))["samples"]]
    if not samples:
        parser.error("manifest has no samples")
    image_dir = args.manifest.parent
    configured = bool(os.environ.get("VLM_BASE_URL", "").strip())
    if args.protocol_only or not configured:
        protocol_self_check((image_dir / samples[0].image).read_bytes())
    if args.protocol_only:
        return

    requested = MODES if args.mode == "all" else (args.mode,)
    modes = tuple(mode for mode in requested if configured or mode == "ocr_only")
    if not configured:
        print("VLM_BASE_URL is unset. Live VLM-only and cascade A/B results require a Qwen3-VL endpoint.")
        print("Set VLM_BASE_URL, VLM_API_KEY and VLM_MODEL, then run python scripts/run_t2_vision_ab.py --mode all --details")
    if not modes:
        return

    benchmarks = [benchmark(mode, samples, image_dir, AlarmExtractor()) for mode in modes]
    print(f"Synthetic set: {len(samples)} images. Exact matches ignore case and normalize spacing while preserving punctuation.")
    print_table(benchmarks, price)
    for item in benchmarks:
        routes = Counter(observation.result.route_stage for observation in item.observations)
        print(f"{item.mode} routes: {dict(sorted(routes.items()))}")
        if args.details:
            for observation in item.observations:
                print(json.dumps({"mode": item.mode, "id": observation.sample.id, "expected": observation.sample.expected,
                                  "group": observation.sample.group, "exact": observation.exact,
                                  **observation.result.model_dump()}, ensure_ascii=True))


if __name__ == "__main__":
    main()
