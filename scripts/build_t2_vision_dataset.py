"""Render a deterministic, synthetic set of industrial alarm-screen captures."""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import json
from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw, ImageFilter, ImageFont


DEFAULT_DIR = Path(__file__).resolve().parents[1] / "assets" / "vision_eval"
SIZE = (800, 490)


@dataclass(frozen=True)
class Case:
    id: str
    group: str
    scenario: str
    device_model: Optional[str] = None
    alarm_code: Optional[str] = None


CASES = (
    Case("01-trainer-startup", "clear", "Front-facing startup diagnostic", "TRAINER X1", "E-1201"),
    Case("02-rb6-servo", "clear", "Front-facing servo diagnostic", "RB-6", "E-3305"),
    Case("03-abb-event", "clear", "High-contrast teach pendant event", "ABB IRC5", "50204"),
    Case("04-fanuc-servo", "clear", "Teach pendant alarm page", "FANUC R-30iB", "SRVO-001"),
    Case("05-siemens-plc", "clear", "PLC HMI alarm page", "SIEMENS S7-1200", "F0001"),
    Case("06-abb-controller", "clear", "Dark-mode controller event page", "ABB IRC5", "50056"),
    Case("07-rb6-skew", "complex", "Tilt and nearby axis positions", "RB-6", "E-1201-SAFE"),
    Case("08-fanuc-grid", "complex", "Dense telemetry and a multiline active-alarm card", "FANUC R-30iB", "SRVO-050"),
    Case("09-abb-history", "complex", "Current and historical cards both label their alarm code", "ABB IRC5", "50204"),
    Case("10-siemens-angle", "complex", "Perspective skew and timestamps", "SIEMENS S7-1200", "F0002"),
    Case("11-rb6-small", "complex", "Distant capture with a downsampled small screen", "RB-6", "E-3305"),
    Case("12-fanuc-glare", "complex", "Low contrast and partial reflection above the alarm", "FANUC R-30iB", "SRVO-002"),
    Case("13-alarm-obscured", "negative", "Strong glare completely masks the active alarm line"),
    Case("14-motion-blur", "negative", "Severe camera motion makes text unreadable"),
    Case("15-cropped-screen", "negative", "Camera cropped out the alarm; only positions and model are visible"),
    Case("16-cabinet-door", "negative", "Cabinet exterior with inventory and service labels"),
    Case("17-workbench", "negative", "Desk and notebook with a date and no machine screen"),
    Case("18-overexposed", "negative", "Exposure clips the screen and all alarm evidence"),
)


def label(draw: ImageDraw.ImageDraw, xy: tuple[int, int], value: str, size: int, color: str) -> None:
    draw.text(xy, value, font=ImageFont.load_default(size=size), fill=color)


def terminal(dark: bool = False) -> tuple[Image.Image, ImageDraw.ImageDraw]:
    image = Image.new("RGB", SIZE, "#687179")
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((34, 21, 770, 476), radius=28, fill="#222b33", outline="#404b55", width=3)
    draw.rounded_rectangle((72, 58, 726, 407), radius=8, fill="#192d3a" if dark else "#edf5fa")
    draw.rectangle((76, 62, 722, 116), fill="#2c526b" if dark else "#19577a")
    for x in (204, 294, 384, 474, 564):
        draw.rounded_rectangle((x, 421, x + 54, 454), radius=6, fill="#485866", outline="#647687")
    draw.ellipse((660, 431, 672, 443), fill="#97ba62")
    return image, draw


def clear_capture(case: Case, index: int) -> Image.Image:
    dark = index % 3 in (1, 2)
    image, draw = terminal(dark)
    text = "#f2f8fc" if dark else "#102332"
    alarm = "#fff2b3" if dark else "#771d21"
    title = ("STARTUP CHECK", "SERVICE PANEL", "EVENT VIEWER", "ACTIVE ALARMS", "HMI DIAGNOSTICS", "CONTROLLER STATUS")[index]
    label(draw, (102, 75), title, 26, "white")
    label(draw, (100, 145), f"DEVICE MODEL: {case.device_model}", 34, text)
    draw.line((100, 202, 696, 202), fill="#7f99aa", width=2)
    label(draw, (100, 229), f"ALARM CODE: {case.alarm_code}", 42, alarm)
    label(draw, (102, 327), "ALARM ACTIVE", 24, text)
    return image


def complex_capture(case: Case, index: int) -> Image.Image:
    dark = index in (1, 3, 5)
    image, draw = terminal(dark)
    color = "#e5f0f6" if dark else "#182e3a"
    label(draw, (93, 77), "DIAGNOSTICS  /  LIVE", 24, "white")
    label(draw, (474, 81), f"2026-08-15 14:32:0{index}", 20, "white")
    label(draw, (94, 135), f"DEVICE MODEL: {case.device_model}", 27, color)
    draw.line((94, 174, 702, 174), fill="#7f99aa", width=2)
    draw.line((352, 189, 352, 387), fill="#7f99aa", width=2)
    for y, line in zip((196, 229, 262, 295, 328), ("AXIS POSITIONS", "X    50204.00", "Y    -120.501", "Z     3305.00", "SPEED     100%")):
        label(draw, (96, y), line, 21, color)
    if index == 1:
        draw.rounded_rectangle((367, 187, 699, 372), radius=8, fill="#2c526b")
        label(draw, (388, 203), "ACTIVE ALARM", 22, color)
        label(draw, (388, 241), case.alarm_code, 36, color)
        label(draw, (388, 310), "Status: UNACKNOWLEDGED", 20, color)
    elif index == 2:
        label(draw, (371, 189), "CURRENT / ACTIVE", 20, color)
        label(draw, (371, 224), f"ALARM CODE: {case.alarm_code}", 25, color)
        draw.line((369, 267, 702, 267), fill="#7f99aa", width=1)
        label(draw, (371, 287), "HISTORY / ACKNOWLEDGED", 20, color)
        label(draw, (371, 324), "ALARM CODE: 50056", 25, color)
    else:
        label(draw, (371, 194), "CURRENT EVENT", 22, color)
        size = 24 if index == 0 else 26
        label(draw, (371, 233), f"ALARM CODE: {case.alarm_code}", size, color)
        label(draw, (372, 284), "Status: ACTIVE", 20, color)
        label(draw, (372, 339), f"Trace 00014 / seq 13{index}23", 21, color)

    if index == 3:
        quad = (-68, -64, 23, 530, 866, 495, 772, 14)
        return image.transform(SIZE, Image.Transform.QUAD, quad, Image.Resampling.BICUBIC, fillcolor="#52616a")
    if index == 4:
        reduced = image.resize((496, 304), Image.Resampling.LANCZOS)
        background = Image.new("RGB", SIZE, "#465059")
        background.paste(reduced, (133, 81))
        return background
    if index == 5:
        image = Image.blend(image, Image.new("RGB", SIZE, "#9baab2"), 0.39)
        draw = ImageDraw.Draw(image)
        draw.polygon(((470, 0), (530, 0), (790, 150), (790, 185)), fill="#a6b2ba")
    angle = (8, -4, 2, 0, 0, -7)[index]
    return image.rotate(angle, resample=Image.Resampling.BICUBIC, fillcolor="#52616a")


def negative_capture(index: int) -> Image.Image:
    if index == 0:
        image = clear_capture(CASES[0], 0)
        glare = image.copy()
        draw = ImageDraw.Draw(glare)
        draw.polygon(((50, 219), (789, 199), (783, 299), (54, 314)), fill="#fffffd")
        return glare.filter(ImageFilter.GaussianBlur(1.8))
    if index == 1:
        image = clear_capture(CASES[3], 3)
        return image.filter(ImageFilter.BoxBlur(17)).filter(ImageFilter.GaussianBlur(6))
    if index == 2:
        image, draw = terminal()
        label(draw, (100, 75), "LIVE POSITION", 26, "white")
        for y, line in zip((148, 203, 262, 322), ("DEVICE MODEL: ABB IRC5", "X: 50204.00 mm", "Y: 03305.00 mm", "14:32:25  /  SEQ 11996")):
            label(draw, (100, y), line, 34, "#102332")
        return image.crop((100, 65, 700, 424)).resize(SIZE, Image.Resampling.BICUBIC)
    if index == 3:
        image = Image.new("RGB", SIZE, "#667078")
        draw = ImageDraw.Draw(image)
        draw.rectangle((39, 21, 742, 460), fill="#a4a9ad", outline="#30373d", width=5)
        draw.rounded_rectangle((674, 182, 708, 314), radius=8, fill="#384148")
        draw.rectangle((114, 116, 521, 265), fill="#f6d776", outline="#2b2620", width=3)
        label(draw, (147, 138), "SERVICE ACCESS", 34, "#332917")
        label(draw, (147, 202), "ASSET 00452", 30, "#332917")
        return image.rotate(11, resample=Image.Resampling.BICUBIC, fillcolor="#667078")
    if index == 4:
        image = Image.new("RGB", SIZE, "#8b684b")
        draw = ImageDraw.Draw(image)
        draw.polygon(((181, 69), (628, 101), (600, 422), (162, 396)), fill="#f7f2dd")
        for y in range(151, 387, 32):
            draw.line((189, y, 601, y + 20), fill="#b6b6ad", width=2)
        label(draw, (215, 118), "2026-08-15", 30, "#3a5575")
        label(draw, (220, 191), "Workbench inspection", 34, "#3a5575")
        draw.rounded_rectangle((695, 109, 714, 377), radius=6, fill="#293f55")
        return image
    return Image.new("RGB", SIZE, "#fffffc")


def build(output_dir: Path) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    samples = []
    captures = {"clear": clear_capture, "complex": complex_capture}
    for index, case in enumerate(CASES):
        if case.group == "negative":
            image = negative_capture(index % 6)
        else:
            image = captures[case.group](case, index % 6)
        filename = f"{case.id}.png"
        image.save(output_dir / filename, optimize=True)
        samples.append({**asdict(case), "image": filename, "expected": "reject" if case.group == "negative" else "extract"})
    path = output_dir / "manifest.json"
    payload = {"version": 1, "source": "synthetic_alarm_screen_captures", "samples": samples}
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_DIR)
    args = parser.parse_args()
    manifest = build(args.output_dir)
    print(f"Generated {len(CASES)} images and {manifest}")


if __name__ == "__main__":
    main()
