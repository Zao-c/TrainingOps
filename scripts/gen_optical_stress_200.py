"""C2: Generate 200 deterministic industrial alarm-screen images across 4 optical perturbations.

Breakdown (200 total, 100% compatible with scripts/run_t2_vision_ab.py manifest schema):
  - 40 clear captures (front-facing, dark/light HMI, 6 controller families)
  - 120 complex optical-stress captures (30 glare, 30 tilt/perspective, 30 motion_blur/small, 30 low_light/noise)
  - 40 negative captures (obscured alarm, severe blur, cropped, cabinet/workbench, overexposed)
"""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import random
from typing import Optional

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont

REPO = Path(__file__).resolve().parents[1]
DEFAULT_DIR = REPO / "assets" / "vision_eval_200"
SIZE = (800, 490)

DEVICES = (
    ("TRAINER X1", ("E-1201", "E-1204", "E-2108", "E-4402")),
    ("RB-6", ("E-3305", "E-1201-SAFE", "E-3310", "E-5012")),
    ("ABB IRC5", ("50204", "50056", "50142", "50318")),
    ("FANUC R-30iB", ("SRVO-001", "SRVO-002", "SRVO-050", "SYST-043")),
    ("SIEMENS S7-1200", ("F0001", "F0002", "F0030", "A0501")),
    ("KUKA KRC4", ("KSS00404", "KSS01376", "KSS00203", "KSS15002")),
)


@dataclass(frozen=True)
class SampleSpec:
    id: str
    group: str
    scenario: str
    device_model: Optional[str] = None
    alarm_code: Optional[str] = None


def _label(draw: ImageDraw.ImageDraw, xy: tuple[int, int], value: str, size: int, color: str) -> None:
    draw.text(xy, value, font=ImageFont.load_default(size=size), fill=color)


def _terminal(dark: bool) -> tuple[Image.Image, ImageDraw.ImageDraw]:
    image = Image.new("RGB", SIZE, "#687179")
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((34, 21, 770, 476), radius=28, fill="#222b33", outline="#404b55", width=3)
    draw.rounded_rectangle((72, 58, 726, 407), radius=8, fill="#192d3a" if dark else "#edf5fa")
    draw.rectangle((76, 62, 722, 116), fill="#2c526b" if dark else "#19577a")
    for x in (204, 294, 384, 474, 564):
        draw.rounded_rectangle((x, 421, x + 54, 454), radius=6, fill="#485866", outline="#647687")
    draw.ellipse((660, 431, 672, 443), fill="#97ba62")
    return image, draw


def _render_clear(device: str, code: str, idx: int) -> Image.Image:
    dark = idx % 2 == 1
    image, draw = _terminal(dark)
    text = "#f2f8fc" if dark else "#102332"
    alarm = "#fff2b3" if dark else "#771d21"
    titles = ("STARTUP CHECK", "SERVICE PANEL", "EVENT VIEWER", "ACTIVE ALARMS", "HMI DIAGNOSTICS", "CONTROLLER STATUS")
    _label(draw, (102, 75), titles[idx % len(titles)], 26, "white")
    _label(draw, (100, 145), f"DEVICE MODEL: {device}", 33, text)
    draw.line((100, 202, 696, 202), fill="#7f99aa", width=2)
    _label(draw, (100, 229), f"ALARM CODE: {code}", 40, alarm)
    _label(draw, (102, 327), "ALARM ACTIVE", 24, text)
    return image


def _render_complex_base(device: str, code: str, layout: int, idx: int) -> Image.Image:
    dark = (idx + layout) % 2 == 1
    image, draw = _terminal(dark)
    color = "#e5f0f6" if dark else "#182e3a"
    _label(draw, (93, 77), "DIAGNOSTICS  /  LIVE", 24, "white")
    _label(draw, (474, 81), f"2026-12-12 14:{idx % 60:02d}:{(idx * 7) % 60:02d}", 20, "white")
    _label(draw, (94, 135), f"DEVICE MODEL: {device}", 26, color)
    draw.line((94, 174, 702, 174), fill="#7f99aa", width=2)
    draw.line((352, 189, 352, 387), fill="#7f99aa", width=2)
    for y, line in zip((196, 229, 262, 295, 328), ("AXIS POSITIONS", "X    50204.00", "Y    -120.501", "Z     3305.00", "SPEED     100%")):
        _label(draw, (96, y), line, 21, color)
    if layout == 0:
        draw.rounded_rectangle((367, 187, 699, 372), radius=8, fill="#2c526b" if dark else "#d5e4ee")
        _label(draw, (388, 203), "ACTIVE ALARM", 22, color)
        _label(draw, (388, 241), code, 34, color)
        _label(draw, (388, 310), "Status: UNACKNOWLEDGED", 20, color)
    elif layout == 1:
        _label(draw, (371, 189), "CURRENT / ACTIVE", 20, color)
        _label(draw, (371, 224), f"ALARM CODE: {code}", 24, color)
        draw.line((369, 267, 702, 267), fill="#7f99aa", width=1)
        _label(draw, (371, 287), "HISTORY / ACKNOWLEDGED", 20, color)
        _label(draw, (371, 324), "ALARM CODE: 50056", 24, color)
    else:
        _label(draw, (371, 194), "CURRENT EVENT", 22, color)
        _label(draw, (371, 233), f"ALARM CODE: {code}", 25, color)
        _label(draw, (372, 284), "Status: ACTIVE", 20, color)
        _label(draw, (372, 339), f"Trace 00014 / seq {13000 + idx}", 20, color)
    return image


def _apply_optical(image: Image.Image, kind: str, rng: random.Random) -> Image.Image:
    if kind == "glare":
        alpha = rng.uniform(0.28, 0.44)
        out = Image.blend(image, Image.new("RGB", SIZE, "#a8b6be"), alpha)
        draw = ImageDraw.Draw(out)
        x0 = rng.randint(360, 520)
        draw.polygon(((x0, 0), (x0 + 75, 0), (795, rng.randint(120, 210)), (795, rng.randint(220, 290))), fill="#cfd9df")
        return out.rotate(rng.uniform(-5, 5), resample=Image.Resampling.BICUBIC, fillcolor="#52616a")
    if kind == "tilt":
        dx = rng.randint(35, 72)
        dy = rng.randint(25, 58)
        quad = (-dx, -dy, rng.randint(10, 35), 490 + dy, 800 + dx, 490, 800 - rng.randint(10, 35), rng.randint(5, 25))
        return image.transform(SIZE, Image.Transform.QUAD, quad, Image.Resampling.BICUBIC, fillcolor="#52616a")
    if kind == "motion_blur":
        scale = rng.uniform(0.60, 0.78)
        small = image.resize((int(SIZE[0] * scale), int(SIZE[1] * scale)), Image.Resampling.LANCZOS)
        bg = Image.new("RGB", SIZE, "#465059")
        bg.paste(small, ((SIZE[0] - small.width) // 2, (SIZE[1] - small.height) // 2))
        return bg.filter(ImageFilter.GaussianBlur(rng.uniform(0.6, 1.35)))
    if kind == "low_light":
        out = ImageEnhance.Brightness(image).enhance(rng.uniform(0.42, 0.62))
        out = ImageEnhance.Contrast(out).enhance(rng.uniform(0.75, 0.92))
        return out.rotate(rng.uniform(-4, 4), resample=Image.Resampling.BICUBIC, fillcolor="#252c31")
    raise ValueError(kind)


def _render_negative(kind_idx: int, rng: random.Random) -> Image.Image:
    device, codes = DEVICES[kind_idx % len(DEVICES)]
    code = codes[kind_idx % len(codes)]
    sub = kind_idx % 5
    if sub == 0:  # Severe glare obscuring alarm line
        img = _render_clear(device, code, kind_idx)
        draw = ImageDraw.Draw(img)
        draw.polygon(((45, 212), (790, 195), (785, 305), (50, 320)), fill="#fffffd")
        return img.filter(ImageFilter.GaussianBlur(1.9))
    if sub == 1:  # Severe motion blur
        img = _render_clear(device, code, kind_idx)
        return img.filter(ImageFilter.BoxBlur(rng.randint(14, 19))).filter(ImageFilter.GaussianBlur(6))
    if sub == 2:  # Cropped screen (no alarm line)
        img, draw = _terminal(False)
        _label(draw, (100, 75), "LIVE POSITION", 26, "white")
        for y, line in zip((148, 203, 262, 322), (f"DEVICE MODEL: {device}", "X: 50204.00 mm", "Y: 03305.00 mm", f"SEQ {11900 + kind_idx}")):
            _label(draw, (100, y), line, 32, "#102332")
        return img.crop((100, 65, 700, 424)).resize(SIZE, Image.Resampling.BICUBIC)
    if sub == 3:  # Cabinet door / non-screen
        img = Image.new("RGB", SIZE, "#667078")
        draw = ImageDraw.Draw(img)
        draw.rectangle((39, 21, 742, 460), fill="#a4a9ad", outline="#30373d", width=5)
        draw.rectangle((114, 116, 521, 265), fill="#f6d776", outline="#2b2620", width=3)
        _label(draw, (147, 138), "SERVICE ACCESS", 34, "#332917")
        _label(draw, (147, 202), f"ASSET 00{450 + kind_idx}", 30, "#332917")
        return img.rotate(rng.uniform(-12, 12), resample=Image.Resampling.BICUBIC, fillcolor="#667078")
    # Overexposed whiteout
    return Image.new("RGB", SIZE, "#fffffc")


def build(output_dir: Path, seed: int = 20261212) -> Path:
    rng = random.Random(seed)
    output_dir.mkdir(parents=True, exist_ok=True)
    samples = []
    idx = 0

    # 1) 40 clear
    for i in range(40):
        idx += 1
        device, codes = DEVICES[i % len(DEVICES)]
        code = codes[(i // len(DEVICES)) % len(codes)]
        spec = SampleSpec(f"{idx:03d}-clear-{i+1:02d}", "clear", "optical:clear front-facing HMI", device, code)
        img = _render_clear(device, code, i)
        fn = f"{spec.id}.png"
        img.save(output_dir / fn, optimize=True)
        samples.append({**asdict(spec), "image": fn, "expected": "extract"})

    # 2) 120 complex (30 each across 4 optical perturbations)
    for kind in ("glare", "tilt", "motion_blur", "low_light"):
        for i in range(30):
            idx += 1
            device, codes = DEVICES[(idx - 1) % len(DEVICES)]
            code = codes[(i // len(DEVICES)) % len(codes)]
            layout = i % 3
            spec = SampleSpec(
                f"{idx:03d}-{kind}-{i+1:02d}",
                "complex",
                f"optical:{kind} layout={layout}",
                device,
                code,
            )
            base = _render_complex_base(device, code, layout, i)
            img = _apply_optical(base, kind, rng)
            fn = f"{spec.id}.png"
            img.save(output_dir / fn, optimize=True)
            samples.append({**asdict(spec), "image": fn, "expected": "extract"})

    # 3) 40 negative
    neg_names = ("glare_obscured", "severe_blur", "cropped_no_alarm", "cabinet_nonscreen", "overexposed")
    for i in range(40):
        idx += 1
        spec = SampleSpec(f"{idx:03d}-neg-{neg_names[i % 5]}-{i+1:02d}", "negative", f"negative:{neg_names[i % 5]}")
        img = _render_negative(i, rng)
        fn = f"{spec.id}.png"
        img.save(output_dir / fn, optimize=True)
        samples.append({**asdict(spec), "image": fn, "expected": "reject"})

    manifest = output_dir / "manifest.json"
    manifest.write_text(
        json.dumps({"version": 2, "source": "c2_optical_stress_200", "samples": samples}, indent=2) + "\n",
        encoding="utf-8",
    )
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_DIR)
    parser.add_argument("--seed", type=int, default=20261212)
    args = parser.parse_args()
    manifest = build(args.output_dir, seed=args.seed)
    print(f"Generated 200 optical-stress images and {manifest}")


if __name__ == "__main__":
    main()
