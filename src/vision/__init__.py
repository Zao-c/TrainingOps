"""Phase 02 multi-modal layer: synthetic PNGs + a REAL vision-model observer.

Design boundary (do not blur it):
  * png.py      - generates synthetic scenes in code (no photo from the five
                  original teaching directories is ever read or uploaded).
  * client.py   - calls a real multimodal endpoint and returns a structured
                  observation. It NEVER decides safety and NEVER writes.
  * features.py - server-side, explainable rules that turn an observation into
                  a category/severity SUGGESTION plus a safety notice. It can only
                  make a human-review row more urgent, never less.
  * observe.py  - one shared entry point that turns a scene/file/base64 into an
                  observation, and degrades explicitly when no vision model is
                  configured instead of pretending no image was sent.

IMPORTANT: this __init__ deliberately does NOT import client.py / observe.py.
They pull in src.agent.model_router for credentials, and this package is imported
from src.agent.write_router while src.agent is still initialising.
Import those two modules explicitly where you need them.
"""
from .features import (  # noqa: F401
    VISION_SOURCE, VISION_VERSION, derive_suggestion, is_vision_features,
    merge_notice, to_extracted_features, vision_notice)
from .png import SCENES, build  # noqa: F401
