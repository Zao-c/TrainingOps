"""CPU OCR for labelled industrial alarm screens."""
from __future__ import annotations

import base64
import io
import os
import re
import shutil
import subprocess
import threading
import unicodedata
from importlib.util import find_spec
from typing import Callable, Optional, Tuple

from PIL import Image, ImageFilter, ImageOps, ImageStat

from .preprocess import enhance_for_ocr
from .schemas import VisionFields

MAX_IMAGE_BYTES = 4 * 1024 * 1024
MAX_IMAGE_PIXELS = 24_000_000
IMAGE_MIME_TYPES = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp"}

_MODEL_LINE = re.compile(
    r"^[ \t]*(?:DEVICE[ \t]+MODEL|MODEL|设备型号|型号)(?:[ \t]*[:=][ \t]*|[ \t]+)([^\r\n]+)",
    re.IGNORECASE | re.MULTILINE,
)
_ALARM_LINE = re.compile(
    r"^[ \t]*(?:(?:(?:ALARM|FAULT|ERROR)[ \t]+CODE|报警码|故障码)(?:[ \t]*[:=][ \t]*|[ \t]+)"
    r"|(?:ALARM|FAULT|ERROR)[ \t]*[:=][ \t]*)([^\r\n]+)",
    re.IGNORECASE | re.MULTILINE,
)
_ACTIVE_ALARM_BLOCK = re.compile(r"^[ \t]*(?:ACTIVE|CURRENT)[ \t]+(?:ALARM|FAULT|ERROR)[ \t]*\r?\n([^\r\n]+)", re.I | re.M)
_CURRENT_HEADER = re.compile(r"(?:(?:ACTIVE|CURRENT) (?:ALARM|FAULT|ERROR)S?|当前(?:报警|故障))", re.I)
_EMPTY_HEADER = re.compile(r"(?:NO (?:CURRENT |ACTIVE )?(?:ALARM|FAULT|ERROR)S?|无(?:当前|活动)?(?:报警|故障))",re.I)
_PAST_HEADER = re.compile(
    r"(?:(?:PREVIOUS|RECENT|CLEARED|RESOLVED|ACKNOWLEDGED|PAST|INACTIVE) "
    r"(?:ALARM|FAULT|EVENT|ERROR)S?|(?:历史|已清除|已确认)(?:报警|故障|事件)(?:记录)?)",re.I,
)
_HISTORY_HEADER = re.compile(
    r"^[ \t]*(?:(?:ALARM|EVENT|FAULT|ERROR)[ \t]+)?(?:HISTORY(?:[ \t]+LOG)?|LOG|ARCHIVE)"
    r"(?:[ \t]*/[ \t]*ACKNOWLEDGED)?[ \t]*:?[ \t]*\r?$", re.I | re.M,
)
_MODEL_ID = re.compile(r"[A-Z0-9][A-Z0-9 ./-]{1,63}", re.IGNORECASE)
_ALARM_ID = re.compile(
    r"[A-Z]{1,8}\s*-\s*\d{2,6}(?:\s*-\s*[A-Z]{1,8})?|[A-Z]\d{3,6}|\d{5}",
    re.IGNORECASE,
)
_VENDOR_DIGIT_SLOTS = (
    ("FANUC ", re.compile(r"(SRVO-)([0-9OI]{3})")),
    ("SIEMENS S7", re.compile(r"(F)([0-9OI]{4})")),
    ("KUKA ", re.compile(r"(KSS)([0-9OI]{5})")),
)
_DIGIT_CONFUSIONS = str.maketrans({"O": "0", "I": "1"})


class ImageInputError(ValueError):
    """The image cannot provide usable visual evidence."""


def inspect_photo(data: bytes) -> Tuple[Image.Image, str]:
    """Decode a supported image and reject severe quality failures before OCR or VLM."""
    if not data:
        raise ImageInputError("empty_image")
    if len(data) > MAX_IMAGE_BYTES:
        raise ImageInputError("image_too_large")
    try:
        with Image.open(io.BytesIO(data)) as photo:
            mime = IMAGE_MIME_TYPES.get(photo.format)
            if mime is None or getattr(photo, "is_animated", False):
                raise ImageInputError("unsupported_image_format")
            if photo.width * photo.height > MAX_IMAGE_PIXELS:
                raise ImageInputError("image_too_large")
            if min(photo.size) < 96:
                raise ImageInputError("image_too_small")
            image = ImageOps.exif_transpose(photo).convert("RGB")
    except ImageInputError:
        raise
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ImageInputError("invalid_image") from exc

    grey = image.copy()
    grey.thumbnail((800, 800))
    grey = grey.convert("L")
    stats = ImageStat.Stat(grey)
    if stats.mean[0] >= 240 and stats.stddev[0] < 14:
        raise ImageInputError("overexposed_image")
    if stats.mean[0] <= 18 and stats.stddev[0] < 14:
        raise ImageInputError("underexposed_image")
    # Offset the Laplacian before clipping and omit convolution border pixels.
    edges = grey.filter(
        ImageFilter.Kernel((3, 3), (0, 1, 0, 1, -4, 1, 0, 1, 0), scale=1, offset=128)
    )
    edge_energy = ImageStat.Stat(edges.crop((1, 1, grey.width - 1, grey.height - 1))).var[0]
    if stats.stddev[0] < 8 or edge_energy < 8:
        raise ImageInputError("blurred_or_low_detail_image")
    return image, mime


def _active_section(text: str) -> tuple[str, bool]:
    """Exclude archive blocks; never infer current codes across status boundaries."""
    lines = []
    historical = False
    restricted = False
    for line in text.splitlines():
        header = " ".join(line.split()).rstrip(":")
        if _EMPTY_HEADER.fullmatch(header):
            return "", True
        if _HISTORY_HEADER.fullmatch(header) or _PAST_HEADER.fullmatch(header):
            historical = restricted = True
        elif _CURRENT_HEADER.fullmatch(header):
            historical = False
        if not historical:
            lines.append(line)
    return "\n".join(lines), restricted


def unsafe_to_retry(text: str) -> bool:
    """Ambiguous or explicitly inactive screens should not be reinterpreted."""
    return not _read_ids(text)[1]


def _read_ids(text: str) -> tuple[VisionFields, bool]:
    """Return the transcription and whether another pass could safely resolve a miss."""
    canonical = unicodedata.normalize("NFKC", text).translate(str.maketrans("–—−", "---"))
    current, restricted = _active_section(canonical)
    models = {
        " ".join(match.split()).upper()
        for match in _MODEL_LINE.findall(current)
        if _MODEL_ID.fullmatch(match.strip()) and any(char.isdigit() for char in match)
    }
    model = next(iter(models)) if len(models) == 1 else None
    alarms = set()
    repaired = False
    # A labeled line directly after an active header is one observation.
    block_codes = [line for line in _ACTIVE_ALARM_BLOCK.findall(current)
                   if not _ALARM_LINE.fullmatch(line)]
    for label_value in _ALARM_LINE.findall(current) + block_codes:
        candidate = label_value.strip().upper()
        vendor_match = False
        for model_prefix, format_rule in _VENDOR_DIGIT_SLOTS:
            if model and model.startswith(model_prefix):
                compact = re.sub(r"\s*-\s*", "-", candidate)
                match = format_rule.fullmatch(compact)
                if match:
                    vendor_match = True
                    normalized = match[1] + match[2].translate(_DIGIT_CONFUSIONS)
                    repaired |= normalized != compact
                    candidate = normalized
        if vendor_match or _ALARM_ID.fullmatch(candidate):
            alarms.add(re.sub(r"\s+", "", candidate))
        else:
            alarms.add(None)
    code = next(iter(alarms)) if len(alarms) == 1 else None
    if code and code.isdigit() and (not model or "IRC5" not in model.split()):
        code = None
    # These scores encode rule evidence; they are routing thresholds, not calibrated probabilities.
    if model and code:
        confidence = 0.88 if repaired else 0.92
    else:
        confidence = 0.45 if model or code else 0.0
    fields = VisionFields(device_model=model, alarm_code=code, screen_text=text[:2000], confidence=confidence)
    # A later pass may drop a competing identifier or history heading. Neither
    # is evidence that a previously ambiguous image has become unambiguous.
    retry_safe = len(models) <= 1 and len(alarms) <= 1 and not restricted
    return fields, retry_safe


def _encode_png(image: Image.Image) -> bytes:
    stream = io.BytesIO()
    image.save(stream, format="PNG")
    return stream.getvalue()


_WINDOWS_OCR = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime]
$null = [Windows.Globalization.Language,Windows.Foundation,ContentType=WindowsRuntime]
$null = [Windows.Storage.Streams.InMemoryRandomAccessStream,Windows.Foundation,ContentType=WindowsRuntime]
$null = [Windows.Storage.Streams.DataWriter,Windows.Foundation,ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder,Windows.Foundation,ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.SoftwareBitmap,Windows.Foundation,ContentType=WindowsRuntime]
$asTask = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.IsGenericMethod -and
    $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
} | Select-Object -First 1
function Await($operation, [Type]$type) {
    $task = $asTask.MakeGenericMethod($type).Invoke($null, @($operation))
    $task.GetAwaiter().GetResult()
}
$stream = [Windows.Storage.Streams.InMemoryRandomAccessStream]::new()
$writer = [Windows.Storage.Streams.DataWriter]::new($stream)
$writer.WriteBytes([Convert]::FromBase64String([Console]::In.ReadToEnd()))
$null = Await ($writer.StoreAsync()) ([uint32])
$null = $writer.DetachStream()
$stream.Seek(0)
$decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bitmap = Await ($decoder.GetSoftwareBitmapAsync(
    [Windows.Graphics.Imaging.BitmapPixelFormat]::Bgra8, [Windows.Graphics.Imaging.BitmapAlphaMode]::Ignore
)) ([Windows.Graphics.Imaging.SoftwareBitmap])
$english = [Windows.Globalization.Language]::new('en-US')
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($english)
if ($null -eq $engine) { $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages() }
if ($null -eq $engine) { throw 'No Windows OCR language is installed' }
$result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
[Console]::Write(($result.Lines | ForEach-Object { $_.Text }) -join [Environment]::NewLine)
"""


class OCRUnavailable(RuntimeError):
    """No installed CPU OCR backend could read the image."""


class OCRFast:
    def __init__(self, backend: Optional[Callable[[Image.Image], str]] = None) -> None:
        self._backend = backend
        self._rapid = None
        self._rapid_lock = threading.Lock()

    def extract(self, image_bytes: bytes) -> VisionFields:
        image, _ = inspect_photo(image_bytes)
        image.thumbnail((1600, 1600))
        reader = self._backend if self._backend is not None else self._read_text
        first, retry_safe = _read_ids(reader(image))
        if first.has_identifiers or not retry_safe:
            return first
        enhanced = enhance_for_ocr(image)
        if enhanced is None:
            return first
        retry, _ = _read_ids(reader(enhanced))
        # Accept a complete second reading only if it agrees with all identifiers
        # previously seen. Never stitch identifiers from different transcripts.
        if (retry.has_identifiers
                and first.device_model in (None, retry.device_model)
                and first.alarm_code in (None, retry.alarm_code)):
            return retry
        return first

    def _read_text(self, image: Image.Image) -> str:
        failure = None
        if find_spec("rapidocr_onnxruntime") is not None:
            try:
                from rapidocr_onnxruntime import RapidOCR

                with self._rapid_lock:
                    if self._rapid is None:
                        self._rapid = RapidOCR()
                    lines, _ = self._rapid(_encode_png(image))
                return "\n".join(line[1] for line in lines or [])
            except Exception as exc:
                # Native and Python OCR exceptions vary by the installed backend version.
                failure = exc

        if find_spec("pytesseract") is not None and shutil.which("tesseract"):
            try:
                from pytesseract import image_to_string

                return image_to_string(image, config="--psm 6", timeout=8)
            except Exception as exc:
                failure = exc

        powershell = shutil.which("powershell.exe") if os.name == "nt" else None
        if powershell:
            try:
                result = subprocess.run(
                    [powershell, "-NoProfile", "-NonInteractive", "-Command", _WINDOWS_OCR],
                    input=base64.b64encode(_encode_png(image)), capture_output=True,
                    check=True, timeout=8, creationflags=subprocess.CREATE_NO_WINDOW,
                )
                return result.stdout.decode("utf-8")
            except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
                raise OCRUnavailable("windows_ocr_failed") from exc

        if failure is not None:
            raise OCRUnavailable("ocr_backend_failed") from failure
        raise OCRUnavailable("ocr_backend_unavailable")
