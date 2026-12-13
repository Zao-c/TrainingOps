"""Real vision observation client (Phase 02 / Round 11).

Business problem
  学生拍一张现场图片，系统必须真的把它交给视觉模型去看，而不是用预置规则
  假装看懂。本模块只做一件事：把图片字节变成一份结构化观察结果。
  它不判断设备是否安全，也不写任何数据库。

Security invariants
  * 密钥在运行时从本地凭据文件读取，绝不打印/记录/持久化；只暴露 sha256[:8] 指纹。
  * 原始图片字节绝不写入 checkpoint、数据库行或 Trace；只留 sha256[:12] 指纹和标签。
  * 测试与演示只用 src.vision.png 生成的合成图；绝不读取五个原始教学目录里的照片。

Failure is a first-class state
  实测（2026-11-08，deepseek-flash）：同一批图片里出现过一次 HTTP 200 但
  content 为空字符串。因此"模型没回答"必须与"图片里没危险"分成两种状态：
  ok=False / degraded=True 且 reason 说明是哪一种失败。绝不允许空回复被当成安全。
"""
from __future__ import annotations
import base64
import hashlib

from src.prompts.registry import get as _get_prompt
_VISION_SPEC = _get_prompt("vision_observe")
import json
import re
import time
from typing import Any, Dict, Optional

from src.agent.model_router import DEFAULT_MODEL, http as _http_default, load_cred

_SCHEMA_EXAMPLE = {
    "visible_objects": [],
    "colors": [],
    "hazard_signals": [],
    "confidence": 0.0,
    "uncertainty": "",
    "is_clear": True,
}

# W3: Prompt 正文已外置到 src/prompts/vision_observe.py。
# 保留这个名字作为兼容导入面（其他模块会 import 它）。
# 正文字节不变；版本与哈希在注册表里。
VISION_PROMPT = _VISION_SPEC.text

SCENE_LABEL_MAX = 128
_JSON_BLOCK = re.compile(r"\{.*\}", re.S)


def image_fingerprint(data: bytes) -> str:
    """sha256[:12] - the ONLY image identifier allowed to leave this process."""
    return hashlib.sha256(data or b"").hexdigest()[:12]


def _parse_json_object(text: str) -> Optional[Dict[str, Any]]:
    """Tolerate ```json fences and leading prose; never raise on garbage."""
    s = (text or "").strip()
    if not s:
        return None
    if s.startswith("```"):
        s = s.strip("`")
        if s.lower().startswith("json"):
            s = s[4:]
        s = s.strip()
    try:
        obj = json.loads(s)
        return obj if isinstance(obj, dict) else None
    except (ValueError, TypeError):
        pass
    m = _JSON_BLOCK.search(s)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except (ValueError, TypeError):
        return None


def _blank_observation(**over: Any) -> Dict[str, Any]:
    obs = {
        "ok": False, "degraded": True, "reason": "",
        "visible_objects": [], "colors": [], "hazard_signals": [],
        "confidence": 0.0, "uncertainty": "", "is_clear": True,
        "extra": {},
        "image_ref": "", "image_sha256_12": "", "model_id": "",
        "latency_ms": None, "http_status": None, "finish_reason": None,
        "raw_excerpt": "",
    }
    obs.update(over)
    return obs


class VisionClient:
    """Observe one image through a real multimodal chat/completions endpoint."""

    def __init__(self, credential_file: str, *, base_url: Optional[str] = None,
                 model: str = DEFAULT_MODEL, timeout: int = 60,
                 http_call=None, prompt: Optional[str] = None) -> None:
        self._key, cfg_base = load_cred(credential_file)
        # 提示词可替换：默认是"车间安全观察"，教学资产标注用另一套（见 library.annotate）。
        # 之所以共用同一个客户端，是为了复用凭据读取、错误降级、指纹脱敏这些已测逻辑。
        self.prompt = prompt or VISION_PROMPT
        self.base = (base_url or cfg_base).rstrip("/") + "/"
        self.model = model
        self.timeout = timeout
        self._http = http_call or _http_default
        self.key_fingerprint = hashlib.sha256(self._key.encode()).hexdigest()[:8]

    def describe(self) -> Dict[str, Any]:
        """Safe-to-log identity. Never contains the key."""
        return {"vision_id": "VisionClient(" + self.model + ")",
                "model_id": self.model, "base_url": self.base,
                "key_fingerprint": self.key_fingerprint,
                "temperature": 0, "max_tokens": 700,
                "is_local_substitute": False,
                # W3: 版本与哈希来自注册表，不再硬编码字符串。
                "prompt_version": _VISION_SPEC.version,
                "prompt_sha256_12": _VISION_SPEC.text_sha256[:12]}

    def _payload(self, data: bytes) -> Dict[str, Any]:
        b64 = base64.b64encode(data).decode("ascii")
        return {"model": self.model,
                "messages": [
                    {"role": "system", "content": self.prompt},
                    {"role": "user", "content": [
                        {"type": "text",
                         "text": "Describe this workshop image as STRICT JSON."},
                        {"type": "image_url",
                         "image_url": {"url": "data:image/png;base64," + b64}},
                    ]},
                ],
                "temperature": 0, "max_tokens": 700}

    def observe(self, image_bytes: bytes, *, image_ref: str = "",
                timeout: Optional[int] = None) -> Dict[str, Any]:
        """Return a structured observation dict. Never raises, never logs bytes."""
        fp = image_fingerprint(image_bytes)
        label = (image_ref or "")[:SCENE_LABEL_MAX]
        if not image_bytes:
            return _blank_observation(reason="empty_image_bytes", image_ref=label)
        t0 = time.time()
        try:
            st, body = self._http("POST", self.base + "chat/completions",
                                  self._key, self._payload(image_bytes),
                                  timeout=timeout or self.timeout)
        except Exception as exc:  # noqa: BLE001 - degrade, never raise
            return _blank_observation(reason="http_exception_" + type(exc).__name__,
                                      image_ref=label, image_sha256_12=fp,
                                      model_id=self.model)
        latency = round((time.time() - t0) * 1000)
        base = _blank_observation(image_ref=label, image_sha256_12=fp,
                                  model_id=self.model, latency_ms=latency,
                                  http_status=st)
        if st != 200:
            base["reason"] = "http_status_" + str(st)
            base["raw_excerpt"] = str(body or "")[:200]
            return base
        try:
            obj = json.loads(body)
        except (ValueError, TypeError):
            base["reason"] = "response_not_json"
            base["raw_excerpt"] = str(body or "")[:200]
            return base
        choices = obj.get("choices") or []
        if not choices:
            base["reason"] = "no_choices_returned"
            return base
        base["finish_reason"] = choices[0].get("finish_reason")
        content = ((choices[0].get("message") or {}).get("content") or "")
        if not str(content).strip():
            base["reason"] = "empty_model_response"
            return base
        parsed = _parse_json_object(str(content))
        if parsed is None:
            base["reason"] = "observation_not_json"
            base["raw_excerpt"] = str(content)[:200]
            return base
        # 提示词可替换，模型因此可能返回额外字段（例如教学标注的 teaching_topic）。
        # 把这些字段原样放进 extra，既不破坏既有调用方，也不丢掉模型真的给出的信息。
        known = {"visible_objects", "colors", "hazard_signals", "confidence",
                 "uncertainty", "is_clear"}
        extra = {k: v for k, v in parsed.items() if k not in known}
        base.update({
            "ok": True, "degraded": False, "reason": "", "extra": extra,
            "visible_objects": parsed.get("visible_objects") or [],
            "colors": parsed.get("colors") or [],
            "hazard_signals": parsed.get("hazard_signals") or [],
            "confidence": parsed.get("confidence") or 0.0,
            "uncertainty": str(parsed.get("uncertainty") or "")[:200],
            "is_clear": bool(parsed.get("is_clear", True)),
            "raw_excerpt": str(content)[:200],
        })
        return base


def make_vision_client(credential_file: str, **kw: Any) -> VisionClient:
    return VisionClient(credential_file, **kw)
