"""Tiny stdlib-only PNG writer for SYNTHETIC test images.

Why this exists (Phase 02 / Round 11):
  Pillow is NOT installed in this venv and must not be installed just to run
  tests. Every image used by the multimodal Agent is generated here, in code,
  so an "image input" test never depends on a real photo, a real student's
  phone picture, or any file under the five original teaching directories.

Deliberately NOT a real camera pipeline: these are flat synthetic scenes whose
content is known to the test (a red alarm lamp, a smoke plume, a warning sign).
That is the point - the test can assert the model saw what we actually drew.
"""
from __future__ import annotations
import struct
import zlib
from typing import Callable, Dict, List, Tuple

RGB = Tuple[int, int, int]


def _chunk(tag: bytes, data: bytes) -> bytes:
    return (struct.pack(">I", len(data)) + tag + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))


def encode_png(width: int, height: int, pixels: List[List[RGB]]) -> bytes:
    """Encode an RGB pixel matrix (row-major) as a PNG byte string."""
    raw = bytearray()
    for row in pixels:
        raw.append(0)  # filter type 0 (None)
        for (r, g, b) in row:
            raw.extend((r & 255, g & 255, b & 255))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n"
            + _chunk(b"IHDR", ihdr)
            + _chunk(b"IDAT", zlib.compress(bytes(raw), 9))
            + _chunk(b"IEND", b""))


def render(width: int, height: int, paint: Callable[[int, int], RGB]) -> bytes:
    """Build an image by asking paint(x, y) for every pixel colour."""
    rows = [[paint(x, y) for x in range(width)] for y in range(height)]
    return encode_png(width, height, rows)


def solid(width: int = 64, height: int = 64, rgb: RGB = (30, 120, 200)) -> bytes:
    return render(width, height, lambda x, y: rgb)


def _mix(a: RGB, b: RGB, t: float) -> RGB:
    t = 0.0 if t < 0 else (1.0 if t > 1 else t)
    return (int(a[0] + (b[0] - a[0]) * t),
            int(a[1] + (b[1] - a[1]) * t),
            int(a[2] + (b[2] - a[2]) * t))


def alarm_panel(width: int = 320, height: int = 240) -> bytes:
    """A real-looking control cabinet with a lit RED alarm lamp.

    Expected model observation: a red round indicator / alarm lamp mounted on a
    grey machine panel - i.e. an equipment alarm, not a learning difficulty.

    Round 11 note: the first version painted a bare red circle on a grid, and
    the real model reported "a red glowing circular SHAPE" with is_clear=false
    (it read the seams as an abstract grid). A model that says "unclear" must
    NOT escalate a write channel, so the scene now looks like hardware: cabinet
    body, recessed dark housing, metal bezel, four screws, a label plate and a
    second (dark, unlit) indicator. The grid seams are gone.
    """
    cx, cy, rad = width // 2, height // 2 - 12, min(width, height) // 6

    def paint(x: int, y: int) -> RGB:
        # cabinet body with a thin darker frame
        if x < 6 or y < 6 or x >= width - 6 or y >= height - 6:
            return (96, 98, 103)
        # recessed dark housing behind the lamp
        hx0, hx1 = cx - rad - 26, cx + rad + 26
        hy0, hy1 = cy - rad - 26, cy + rad + 26
        if hx0 <= x <= hx1 and hy0 <= y <= hy1:
            d = ((x - cx) ** 2 + (y - cy) ** 2) ** 0.5
            if d <= rad:
                # lit lens: saturated red, hot core, slight vignette at the rim
                t = max(0.0, 1.0 - d / rad)
                return _mix((236, 26, 22), (255, 214, 196), t ** 2)
            if d <= rad + 7:
                return _mix((178, 180, 186), (214, 60, 46),
                            (rad + 7 - d) / 7.0)
            # housing plate with two screws
            for sx, sy in ((hx0 + 10, hy0 + 10), (hx1 - 10, hy1 - 10)):
                if (x - sx) ** 2 + (y - sy) ** 2 <= 16:
                    return (200, 202, 206)
            return (58, 60, 66)
        # an unlit second indicator to the right of the housing
        bx, by, br = cx + rad + 52, cy - rad - 6, 9
        if (x - bx) ** 2 + (y - by) ** 2 <= br * br:
            return (70, 72, 78)
        # a small label plate under the housing (no text: pixels only)
        if abs(x - cx) <= 46 and cy + rad + 34 <= y <= cy + rad + 56:
            return (222, 222, 224)
        return (176, 178, 182)

    return render(width, height, paint)

def _noise(x: int, y: int) -> float:
    """Deterministic 0..1 pseudo-noise (no RNG, so PNG bytes are stable)."""
    h = (x * 73856093) ^ (y * 19349663)
    h = (h ^ (h >> 13)) * 1274126177
    return ((h ^ (h >> 16)) & 0xFFFF) / 65535.0


def smoke_scene(width: int = 320, height: int = 240) -> bytes:
    """A workshop machine with a grey smoke column rising out of it.

    Expected model observation: smoke coming from a machine.

    Round 11 notes on why this scene is drawn this way:
      v1 - a smooth gradient band: the real model called it "an abstract
           vertical band resembling a column or beam" (not smoke).
      v2 - six bright white puffs: the model called them "glowing white
           spherical shapes", i.e. lamps, not smoke.
    v3 therefore draws a continuous, fuzzy, LOW-CONTRAST grey column that
    starts exactly where the machine top is and drifts/disperses upward, with
    per-pixel noise for a soft edge. It stays honest: it is a synthetic photo,
    and if the model still cannot name it, the pipeline reports "unclear" and
    refuses to escalate a write - which is the correct behaviour.
    """
    base_top = int(height * 0.66)
    mx0, mx1 = int(width * 0.16), int(width * 0.64)
    sx = (mx0 + mx1) // 2

    def paint(x: int, y: int) -> RGB:
        # --- machine body ---
        if y >= base_top:
            if mx0 <= x <= mx1:
                # top surface highlight, side panel, and two dark vents
                if y < base_top + 8:
                    return _mix((120, 124, 130), (168, 172, 178),
                                (y - base_top) / 8.0)
                if y % 26 == 0:
                    return (70, 72, 78)
                edge = min(x - mx0, mx1 - x)
                if edge < 6:
                    return (74, 76, 82)
                return (108, 111, 117) if (x // 14) % 7 else (98, 101, 107)
            return _mix((26, 28, 34), (44, 47, 54), y / float(height))
        # --- smoke column above the machine ---
        if y < base_top:
            t = (base_top - y) / float(base_top)          # 0 at machine, 1 top
            center = sx + 26.0 * t * t                   # drifts right
            half = 16.0 + 74.0 * (t ** 0.85)             # widens/disperses
            dx = abs(x - center) / max(1.0, half)
            if dx < 1.0:
                core = (1.0 - dx) ** 1.4
                fade = (1.0 - t) ** 0.55                  # thinner higher up
                a = core * fade * (0.72 + 0.28 * _noise(x, y))
                base = _mix((26, 28, 34), (44, 47, 54), y / float(height))
                return _mix(base, (196, 198, 202), min(0.92, a))
        return _mix((26, 28, 34), (44, 47, 54), y / float(height))

    return render(width, height, paint)

def warning_sign(width: int = 240, height: int = 240) -> bytes:
    """Yellow triangle with a black border and a black exclamation bar."""
    cx = width / 2.0
    top = height * 0.12
    bottom = height * 0.88
    half = (bottom - top) * 0.58

    def paint(x: int, y: int) -> RGB:
        if y < top or y > bottom:
            return (245, 245, 245)
        t = (y - top) / (bottom - top)
        limit = half * t
        d = abs(x - cx)
        if d > limit:
            return (245, 245, 245)
        if d > limit - 8 * t:
            return (20, 20, 20)
        # exclamation mark
        if abs(x - cx) < 8 and top + (bottom - top) * 0.30 < y < top + (bottom - top) * 0.62:
            return (20, 20, 20)
        if abs(x - cx) < 8 and top + (bottom - top) * 0.68 < y < top + (bottom - top) * 0.76:
            return (20, 20, 20)
        return (250, 205, 30)

    return render(width, height, paint)


def blank_white(width: int = 128, height: int = 128) -> bytes:
    """A deliberately empty scene: the model must NOT be allowed to call it safe."""
    return solid(width, height, (250, 250, 250))


SCENES: Dict[str, Callable[..., bytes]] = {
    "alarm_panel": alarm_panel,
    "smoke_scene": smoke_scene,
    "warning_sign": warning_sign,
    "blank_white": blank_white,
    "solid": solid,
}


def build(name: str, **kw) -> bytes:
    fn = SCENES.get(name)
    if fn is None:
        raise KeyError("unknown synthetic scene: " + str(name))
    return fn(**kw)
