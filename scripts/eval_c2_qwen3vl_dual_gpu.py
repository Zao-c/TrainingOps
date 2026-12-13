"""Run the C2 three-arm comparison with two independent 4-bit T4 model replicas."""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
from contextlib import redirect_stdout
import csv
import hashlib
from importlib.metadata import version
import io
import json
import multiprocessing
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.run_t2_vision_ab import Benchmark, Observation, Sample, print_table
from src.vision.alarm_extractor import AlarmExtractor
from src.vision.ocr_fast import inspect_photo
from src.vision.schemas import VisionFields, VisionResult
from src.vision.vlm_client import VLMResponse, _SYSTEM_PROMPT, _unique_object

MODEL = "Qwen/Qwen3-VL-8B-Instruct"
OCR = "c2_ocr_only_200_v2.txt"
MODES = ("ocr_only", "vlm_only", "cascade")
DEFAULT_BUNDLE = ROOT / "assets/vision_eval_200_pack/c2_vision_200_bundle.zip"
ELIGIBLE = {"ocr_missing_identifiers", "ocr_low_confidence"}


def load_bundle(archive):
    manifest = json.loads(archive.read("vision_eval_200/manifest.json"))
    samples = [Sample(**item) for item in manifest["samples"]]
    raw = archive.read(OCR)
    encoding = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    records = [json.loads(line) for line in raw.decode(encoding).splitlines() if line.startswith("{")]
    ocr = {}
    for row in records:
        if row["mode"] != "ocr_only" or row["id"] in ocr:
            raise ValueError("Invalid or duplicate local OCR observation")
        ocr[row["id"]] = VisionResult.model_validate({k: row[k] for k in VisionResult.model_fields})
    ids = {sample.id for sample in samples}
    if (len(samples) != 200 or len(ids) != 200 or ids != ocr.keys()
            or len({sample.image for sample in samples}) != 200):
        raise ValueError("Expected exactly 200 aligned, unique manifest and OCR IDs")
    for sample in samples:
        if archive.getinfo("vision_eval_200/" + sample.image).file_size == 0:
            raise ValueError(f"Empty image for {sample.id}")
        result = ocr[sample.id]
        if result.degraded or result.route_stage not in {"ocr_fast", "blocked_low_confidence"}:
            raise ValueError(f"Incomplete OCR result for {sample.id}")
    return samples, ocr


def pack_bundle(target):
    """Rebuild the portable input directly from the evaluated local assets."""
    data = ROOT / "assets/vision_eval_200"
    images = json.loads((data / "manifest.json").read_text("utf-8"))["samples"]
    runtime = [
        "src/__init__.py", "src/vision/__init__.py", "src/vision/features.py", "src/vision/png.py",
        "src/vision/schemas.py", "src/vision/alarm_extractor.py", "src/vision/vlm_client.py",
        "src/vision/ocr_fast.py", "src/vision/preprocess.py", "scripts/run_t2_vision_ab.py",
        "scripts/__init__.py", "scripts/eval_c2_qwen3vl_dual_gpu.py",
    ]
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target.parent) as temp:
        packed = Path(temp) / "bundle.zip"
        with ZipFile(packed, "w", ZIP_DEFLATED) as archive:
            for name in ["manifest.json", *(item["image"] for item in images)]:
                archive.write(data / name, "vision_eval_200/" + name)
            for name in ["c2_ocr_only_200.txt", OCR]:
                archive.write(ROOT / "reports/bench" / name, name)
            for name in runtime:
                archive.write(ROOT / name, name)
        with ZipFile(packed) as archive:
            load_bundle(archive)
            if archive.testzip():
                raise ValueError("Corrupt bundle member")
        packed.replace(target)


class QwenBackend:
    """Local generation adapter for the same four-field validation and route thresholds."""
    def __init__(self, gpu, model_path):
        import torch
        from transformers import AutoProcessor, BitsAndBytesConfig, Qwen3VLForConditionalGeneration

        torch.cuda.set_device(gpu)
        self.processor = AutoProcessor.from_pretrained(model_path)
        if hasattr(self.processor, "tokenizer") and self.processor.tokenizer is not None:
            self.processor.tokenizer.padding_side = "left"
        quant = BitsAndBytesConfig(load_in_4bit=True, bnb_4bit_quant_type="nf4",
                                   bnb_4bit_use_double_quant=True,
                                   bnb_4bit_compute_dtype=torch.float16)
        self.model = Qwen3VLForConditionalGeneration.from_pretrained(
            model_path, quantization_config=quant, dtype=torch.float16,
            attn_implementation="sdpa", device_map={"": gpu},
        ).eval()
        self.torch = torch
        self.device = torch.device("cuda", gpu)
        self.eos = self.model.generation_config.eos_token_id
        self.eos_ids = set(self.eos if isinstance(self.eos, list) else [self.eos])

    def _build_prompt(self):
        messages = [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": [{"type": "image"},
                {"type": "text", "text": "Transcribe the visible device alarm evidence."}]},
        ]
        return self.processor.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)

    def _decode_one(self, continuation, total_tokens):
        # Strip trailing pad tokens if any
        pad_id = getattr(self.processor.tokenizer, "pad_token_id", None)
        while continuation and pad_id is not None and continuation[-1] == pad_id and pad_id not in self.eos_ids:
            continuation.pop()
        if continuation and continuation[-1] in self.eos_ids:
            text = self.processor.decode(continuation, skip_special_tokens=True)
            try:
                obj = json.loads(text, object_pairs_hook=_unique_object)
                return VLMResponse(VisionFields.model_validate(obj), total_tokens)
            except ValueError:
                return VLMResponse(None, total_tokens, "vlm_invalid_response")
        return VLMResponse(None, total_tokens, "vlm_incomplete_response")

    def extract(self, image_bytes):
        return self.extract_batch([image_bytes])[0]

    def extract_batch(self, image_bytes_list):
        images = [inspect_photo(b)[0] for b in image_bytes_list]
        prompts = [self._build_prompt() for _ in images]
        inputs = self.processor(text=prompts, images=images, padding=True, return_tensors="pt").to(self.device)
        in_len = inputs.input_ids.shape[-1]
        attn = inputs.get("attention_mask")
        with self.torch.inference_mode():
            output = self.model.generate(**inputs, do_sample=False, max_new_tokens=256)
        responses = []
        for idx in range(len(images)):
            cont = output[idx, in_len:].tolist()
            in_toks = int(attn[idx].sum().item()) if attn is not None else in_len
            # Count generated non-pad tokens up to first EOS
            gen_toks = 0
            trimmed = []
            for tid in cont:
                trimmed.append(tid)
                gen_toks += 1
                if tid in self.eos_ids:
                    break
            responses.append(self._decode_one(trimmed, in_toks + gen_toks))
        return responses


def _finalize_vlm_result(extractor, vlm_resp, latency_ms):
    if vlm_resp.fields is None:
        return VisionResult(
            route_stage="blocked_low_confidence",
            rejection_reason=vlm_resp.error or "vlm_invalid_response",
            latency_ms=latency_ms,
            tokens=vlm_resp.tokens,
            needs_retake=True,
            degraded=vlm_resp.error == "vlm_incomplete_response",
            vlm_attempted=True,
        )
    fields = vlm_resp.fields
    if not fields.device_model or not fields.alarm_code or fields.confidence < 0.6:
        return VisionResult(
            device_model=fields.device_model,
            alarm_code=fields.alarm_code,
            screen_text=fields.screen_text,
            confidence=fields.confidence,
            route_stage="blocked_low_confidence",
            rejection_reason="vlm_missing_identifiers" if (not fields.device_model or not fields.alarm_code) else "vlm_low_confidence",
            latency_ms=latency_ms,
            tokens=vlm_resp.tokens,
            needs_retake=True,
            degraded=False,
            vlm_attempted=True,
        )
    return VisionResult(
        device_model=fields.device_model,
        alarm_code=fields.alarm_code,
        screen_text=fields.screen_text,
        confidence=fields.confidence,
        route_stage="vlm_fallback",
        latency_ms=latency_ms,
        tokens=vlm_resp.tokens,
        needs_retake=False,
        degraded=False,
        vlm_attempted=True,
    )


def evaluate_shard(extractor, archive, jobs, *, gpu=0, batch_size=4):
    import time

    use_batch = isinstance(getattr(extractor, "vlm", None), QwenBackend) and batch_size > 1
    if not use_batch:
        results = []
        for sample_id, image_name, ocr in jobs:
            image = archive.read("vision_eval_200/" + image_name)
            vlm = extractor.extract(image, mode="vlm_only")
            cascade = ocr
            if ocr.route_stage == "blocked_low_confidence" and ocr.rejection_reason in ELIGIBLE:
                fallback = extractor.extract(image, mode="vlm_only")
                cascade = fallback.model_copy(update={"latency_ms": ocr.latency_ms + fallback.latency_ms})
            results.append((sample_id, {"ocr_only": ocr, "vlm_only": vlm, "cascade": cascade}))
        return results

    t_start = time.perf_counter()
    results_map = {}
    pending = []
    # Pass 1: fast deterministic photo quality gate (0 GPU calls for severe blur / overexposed)
    for sample_id, image_name, ocr in jobs:
        raw_bytes = archive.read("vision_eval_200/" + image_name)
        t0 = time.perf_counter()
        _, gate_err = inspect_photo(raw_bytes)
        if gate_err:
            vlm = VisionResult(
                route_stage="blocked_low_confidence",
                rejection_reason=gate_err,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                tokens=0,
                needs_retake=True,
                degraded=False,
                vlm_attempted=False,
            )
            results_map[sample_id] = {"ocr_only": ocr, "vlm_only": vlm, "cascade": ocr}
        else:
            pending.append((sample_id, raw_bytes, ocr))

    # Pass 2: batched GPU inference (reuse deterministic vlm_only result for cascade — zero redundant VLM calls)
    done = 0
    total_vlm = len(pending)
    for start in range(0, total_vlm, batch_size):
        chunk = pending[start:start + batch_size]
        t0 = time.perf_counter()
        try:
            resps = extractor.vlm.extract_batch([c[1] for c in chunk])
            per_ms = (time.perf_counter() - t0) * 1000.0 / len(chunk)
            vlm_results = [_finalize_vlm_result(extractor, r, per_ms) for r in resps]
        except RuntimeError as exc:
            if "out of memory" in str(exc).lower():
                extractor.vlm.torch.cuda.empty_cache()
                vlm_results = [extractor.extract(c[1], mode="vlm_only") for c in chunk]
            else:
                raise

        for (sample_id, _raw, ocr), vlm in zip(chunk, vlm_results):
            cascade = ocr
            if ocr.route_stage == "blocked_low_confidence" and ocr.rejection_reason in ELIGIBLE:
                cascade = vlm.model_copy(update={"latency_ms": ocr.latency_ms + vlm.latency_ms})
            results_map[sample_id] = {"ocr_only": ocr, "vlm_only": vlm, "cascade": cascade}

        done += len(chunk)
        elapsed_m = (time.perf_counter() - t_start) / 60.0
        eta_m = elapsed_m * (total_vlm - done) / max(1, done)
        print(f"[GPU-{gpu}] VLM {done}/{total_vlm} | 已耗时 {elapsed_m:.1f}m | 预计剩余 {eta_m:.1f}m", flush=True)

    return [(sample_id, results_map[sample_id]) for sample_id, _, _ in jobs]


def worker(gpu, model_path, path, jobs):
    extractor = AlarmExtractor(vlm=QwenBackend(gpu, model_path))
    with ZipFile(path) as archive:
        return evaluate_shard(extractor, archive, jobs, gpu=gpu, batch_size=4)


def write_results(path, samples, predictions, metadata):
    benchmarks = [Benchmark(mode, [Observation(s, predictions[s.id][mode]) for s in samples]) for mode in MODES]
    summary = io.StringIO()
    with redirect_stdout(summary):
        print_table(benchmarks, None)
    print(summary.getvalue(), end="")
    buffer = io.StringIO(newline="")
    writer = None
    details = []
    for sample in samples:
        row = {"id": sample.id, "scenario": sample.scenario, "expected": sample.expected,
               "expected_device_model": sample.device_model, "expected_alarm_code": sample.alarm_code}
        for mode in MODES:
            result = predictions[sample.id][mode]
            exact = Observation(sample, result).exact
            for key in ("route_stage", "device_model", "alarm_code", "latency_ms", "tokens", "vlm_attempted",
                        "rejection_reason"):
                row[f"{mode}_{key}"] = getattr(result, key)
            row[f"{mode}_correct"] = exact if sample.expected == "extract" else result.route_stage == "blocked_low_confidence"
            details.append(json.dumps({"mode": mode, "id": sample.id, "exact": exact, **result.model_dump()}))
        if writer is None:
            writer = csv.DictWriter(buffer, fieldnames=list(row))
            writer.writeheader()
        writer.writerow(row)
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as temp:
        result_zip = Path(temp) / "results.zip"
        with ZipFile(result_zip, "w", ZIP_DEFLATED) as archive:
            archive.writestr("summary.md", summary.getvalue())
            archive.writestr("comparison_200.csv", buffer.getvalue())
            archive.writestr("observations.jsonl", "\n".join(details) + "\n")
            archive.writestr("run.json", json.dumps(metadata, indent=2))
        result_zip.replace(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, default=DEFAULT_BUNDLE)
    parser.add_argument("--output", type=Path, default=Path("c2_vlm_results.zip"))
    parser.add_argument("--model", default=MODEL, help="HF model ID or mounted local snapshot")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--pack", action="store_true", help="Rebuild --bundle from repo files and OCR v2")
    action.add_argument("--check-only", action="store_true", help="Validate bundle without loading a model")
    args = parser.parse_args()
    if args.pack:
        pack_bundle(args.bundle)
        print(args.bundle)
        return
    with ZipFile(args.bundle) as archive:
        samples, ocr = load_bundle(archive)
    jobs = [(s.id, s.image, ocr[s.id]) for s in samples]
    if args.check_only:
        print(f"{len(jobs)} aligned observations, "
              f"{sum(r.rejection_reason in ELIGIBLE for r in ocr.values())} cascade candidates")
        return

    import torch
    from huggingface_hub import snapshot_download

    if torch.cuda.device_count() < 2:
        parser.error("Select the Kaggle GPU T4 x2 accelerator")
    model_path = args.model if Path(args.model).is_dir() else snapshot_download(
        args.model, allow_patterns=["*.json", "*.safetensors", "*.jinja", "*.txt", "*.model"]
    )
    metadata = {"model": args.model, "snapshot": Path(model_path).name,
                "gpus": [torch.cuda.get_device_name(i) for i in range(2)],
                "libraries": {name: version(name) for name in ("torch", "transformers", "bitsandbytes", "accelerate")},
                "generation": {"do_sample": False, "max_new_tokens": 768},
                "quantization": "NF4 / FP16", "bundle_sha256": hashlib.sha256(args.bundle.read_bytes()).hexdigest(),
                "cascade_latency": "Local OCR v2 plus independently measured fallback on Kaggle"}
    predictions = {}
    with ProcessPoolExecutor(max_workers=2, mp_context=multiprocessing.get_context("spawn")) as pool:
        futures = [pool.submit(worker, gpu, model_path, args.bundle, jobs[gpu::2]) for gpu in range(2)]
        for future in futures:
            predictions.update(future.result())
    write_results(args.output, samples, predictions, metadata)
    print(args.output.resolve())


if __name__ == "__main__":
    main()
