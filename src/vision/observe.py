"""Build ONE observation dict from whatever the caller has (app or CLI).

Why a separate helper
  Both the HTTP API and the CLI runner must produce the SAME observation shape,
  otherwise the graph would need to know which entry point it came from. This
  module is the single place that turns "a scene name / a file / base64 bytes"
  into an observation, and it degrades to an explicit vision_not_configured
  observation instead of silently pretending no image was sent.
"""
from __future__ import annotations
import base64
import binascii
import os
from typing import Any, Dict, Optional

from .client import VisionClient, _blank_observation
from .png import build as build_scene

MAX_IMAGE_BYTES = 4 * 1024 * 1024


def load_image_bytes(*, scene: Optional[str] = None,
                     image_path: Optional[str] = None,
                     image_base64: Optional[str] = None) -> Dict[str, Any]:
    """Return {ok, data, label, reason}. Never raises on bad input."""
    if image_base64:
        raw = str(image_base64)
        if "," in raw and raw.strip().lower().startswith("data:"):
            raw = raw.split(",", 1)[1]
        try:
            data = base64.b64decode(raw.encode("ascii"), validate=False)
        except (binascii.Error, ValueError, TypeError):
            return {"ok": False, "data": b"", "label": "upload.png",
                    "reason": "image_base64_not_decodable"}
        if not data:
            return {"ok": False, "data": b"", "label": "upload.png",
                    "reason": "empty_image_bytes"}
        if len(data) > MAX_IMAGE_BYTES:
            return {"ok": False, "data": b"", "label": "upload.png",
                    "reason": "image_too_large"}
        return {"ok": True, "data": data, "label": "upload.png", "reason": ""}
    if image_path:
        path = str(image_path)
        try:
            if not os.path.isfile(path):
                return {"ok": False, "data": b"", "label": os.path.basename(path),
                        "reason": "image_file_not_found"}
            if os.path.getsize(path) > MAX_IMAGE_BYTES:
                return {"ok": False, "data": b"", "label": os.path.basename(path),
                        "reason": "image_too_large"}
            with open(path, "rb") as fh:
                data = fh.read()
        except OSError:
            return {"ok": False, "data": b"", "label": os.path.basename(path),
                    "reason": "image_file_unreadable"}
        return {"ok": bool(data), "data": data,
                "label": os.path.basename(path) or "image.png",
                "reason": "" if data else "empty_image_bytes"}
    if scene:
        name = str(scene)
        try:
            data = build_scene(name)
        except KeyError:
            return {"ok": False, "data": b"", "label": "synthetic/" + name,
                    "reason": "unknown_synthetic_scene"}
        return {"ok": True, "data": data,
                "label": "synthetic/" + name + ".png", "reason": ""}
    return {"ok": False, "data": b"", "label": "", "reason": "no_image_input"}


def observe_image(client: Optional[VisionClient], *, scene: Optional[str] = None,
                  image_path: Optional[str] = None,
                  image_base64: Optional[str] = None,
                  ) -> Optional[Dict[str, Any]]:
    """Observe the supplied image, or return None when no image was supplied.

    Returning None (rather than a degraded observation) keeps the Phase-01
    behaviour for every existing text-only request byte-for-byte identical.
    """
    if not (scene or image_path or image_base64):
        return None
    loaded = load_image_bytes(scene=scene, image_path=image_path,
                              image_base64=image_base64)
    label = loaded["label"]
    if not loaded["ok"]:
        return _blank_observation(reason=loaded["reason"], image_ref=label)
    if client is None:
        # The picture arrived but this deployment has no vision model wired.
        return _blank_observation(reason="vision_not_configured", image_ref=label)
    return client.observe(loaded["data"], image_ref=label)
