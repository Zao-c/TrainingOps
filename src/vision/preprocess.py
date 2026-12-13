"""Photometric correction for a second OCR pass on a quality-checked image."""
from __future__ import annotations

from bisect import bisect_left
from itertools import accumulate

from PIL import Image


def enhance_for_ocr(image: Image.Image) -> Image.Image | None:
    """Stretch the usable luminance range of dim or washed-out captures."""
    grey = image.convert("L")
    cumulative = list(accumulate(grey.histogram()))
    low = bisect_left(cumulative, cumulative[-1] * 0.02)
    high = bisect_left(cumulative, cumulative[-1] * 0.98)
    span = high - low
    dim = high < 150
    washed_out = low >= 55 and span < 180
    if span < 16 or not (dim or washed_out):
        return None
    scale = 255 / span
    lut = [round(min(255, max(0, (level - low) * scale))) for level in range(256)]
    return grey.point(lut).convert("RGB")
