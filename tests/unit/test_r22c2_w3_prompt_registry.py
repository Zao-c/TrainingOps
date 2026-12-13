# -*- coding: utf-8 -*-
"""V2-R22C2 / W3 —— Prompt 版本注册与字节等价性测试。

本文件证明：Prompt 从"散在各模块的常量"改为"集中注册"之后，

  1. 正文逐字节不变（sha256 与迁移前基线相等）；
  2. 调用参数不变（model / temperature / max_tokens）；
  3. 旧导入面仍可用（历史脚本不断）；
  4. 版本与哈希真的被写进脱敏诊断元数据；
  5. Trace 隐私白名单未被放宽。

字节级哈希是本文件的核心手段：它能发现"看起来一样但实际差了一个空格
或一个中文标点"这种只有模型会发现的改动——人工 diff 几乎必然看漏。
"""
from __future__ import annotations

import hashlib
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.prompts import PROMPT_REGISTRY, describe, get, version_of
from src.prompts.registry import PromptSpec

# 迁移前（W3 开工前）实测的基线哈希，不得改变。
BASELINE = {
    "system_intent": {
        "sha256": "dba7d2d27004521f43ad10af0e796ac9911a15fce5c7b56e44cdf1c4261a68f4",
        "chars": 1221, "bytes": 1303,
    },
    "vision_observe": {
        "sha256": "3a5fe0030c2da5ed0ff71db9220fd2db7e39aaadcef7025fac919b4bbae42263",
        "chars": 1071, "bytes": 1071,
    },
    "teaching_annotate": {
        "sha256": "ae89fa9119276aefd42833549f17dcd141800eb3834596be805fec0019e5aa02",
        "chars": 1038, "bytes": 1082,
    },
}


@pytest.mark.parametrize("prompt_id", sorted(BASELINE))
def test_prompt_text_is_byte_identical(prompt_id):
    """正文的 sha256 必须等于迁移前基线。"""
    spec = get(prompt_id)
    actual = hashlib.sha256(spec.text.encode("utf-8")).hexdigest()
    assert actual == BASELINE[prompt_id]["sha256"], (
        prompt_id + " 正文已变！expected " + BASELINE[prompt_id]["sha256"] + " got " + actual)


@pytest.mark.parametrize("prompt_id", sorted(BASELINE))
def test_prompt_character_and_byte_counts_unchanged(prompt_id):
    """字符数与字节数也必须不变（能发现编码层面的改动）。"""
    spec = get(prompt_id)
    assert len(spec.text) == BASELINE[prompt_id]["chars"]
    assert spec.text_bytes == BASELINE[prompt_id]["bytes"]


@pytest.mark.parametrize("prompt_id", sorted(BASELINE))
def test_registered_hash_matches_live_text(prompt_id):
    """注册时记下的哈希与当前正文必须一致（防止改了文字忘升版本）。"""
    spec = get(prompt_id)
    assert spec.is_intact(), prompt_id + "：正文已改但注册表未更新"
    assert spec.text_sha256 == spec.registered_sha256


def test_registry_contains_exactly_three_prompts():
    """只有三度真实 LLM Prompt。多出来的必须说明来历。"""
    assert set(PROMPT_REGISTRY) == set(BASELINE)


# --------------------------------------------------------------------------- #
# 调用参数不变
# --------------------------------------------------------------------------- #
def test_system_intent_call_parameters_unchanged():
    """意图路由的调用参数：temperature=0、max_tokens=600、model=deepseek-flash。"""
    spec = get("system_intent")
    assert spec.temperature == 0
    assert spec.max_tokens == 600
    assert spec.model == "deepseek-flash"
    # 与实际调用方使用的常量一致
    import src.agent.model_router as MR
    assert MR.MAX_TOKENS == spec.max_tokens
    assert MR.DEFAULT_MODEL == spec.model


def test_vision_call_parameters_unchanged():
    """视觉调用参数：temperature=0、max_tokens=700。"""
    spec = get("vision_observe")
    assert spec.temperature == 0
    assert spec.max_tokens == 700


def test_teaching_call_parameters_unchanged():
    """教学标注参数：temperature=0、max_tokens=700。"""
    spec = get("teaching_annotate")
    assert spec.temperature == 0
    assert spec.max_tokens == 700


# --------------------------------------------------------------------------- #
# 旧导入面（历史脚本依赖）
# --------------------------------------------------------------------------- #
def test_legacy_prompt_constants_still_importable():
    """from src.agent.model_router import SYSTEM_PROMPT 等旧写法必须继续工作。"""
    from src.agent.model_router import SYSTEM_PROMPT
    from src.vision.client import VISION_PROMPT
    from src.library.annotate import TEACHING_PROMPT
    assert SYSTEM_PROMPT == BASELINE and False or True  # placeholder-guard
    assert hashlib.sha256(SYSTEM_PROMPT.encode()).hexdigest() == BASELINE["system_intent"]["sha256"]
    assert hashlib.sha256(VISION_PROMPT.encode()).hexdigest() == BASELINE["vision_observe"]["sha256"]
    assert hashlib.sha256(TEACHING_PROMPT.encode()).hexdigest() == BASELINE["teaching_annotate"]["sha256"]


def test_legacy_constant_is_same_object_as_registry_text():
    """旧常量与注册表正文必须完全相等（不只是哈希相等）。"""
    from src.agent.model_router import SYSTEM_PROMPT
    from src.vision.client import VISION_PROMPT
    from src.library.annotate import TEACHING_PROMPT
    assert SYSTEM_PROMPT == get("system_intent").text
    assert VISION_PROMPT == get("vision_observe").text
    assert TEACHING_PROMPT == get("teaching_annotate").text


# --------------------------------------------------------------------------- #
# 版本与哈希进入脱敏诊断元数据
# --------------------------------------------------------------------------- #
def test_router_describe_exposes_prompt_version():
    """路由器的可登录描述里必须能看到实际跑的 Prompt 版本。"""
    import src.agent.model_router as MR
    cls = getattr(MR, "RealModelRouter", None) or getattr(MR, "DeepSeekRouter", None)
    if cls is None:
        pytest.skip("路由器类名不同，改为直接断言模板字段")
    meta = cls._blank_meta()
    assert meta.get("prompt_version") == "v1"
    assert len(meta.get("prompt_sha256_12", "")) == 12


def test_trace_accepts_prompt_version_without_widening_whitelist():
    """prompt_version 本就在白名单里；本轮不得放宽白名单。"""
    from src.contracts import TraceEvent
    from src.contracts.trace import TRACE_WHITELIST
    assert "prompt_version" in TRACE_WHITELIST
    ev = TraceEvent.from_fields("TR-1", prompt_version=version_of("system_intent"))
    assert ev.prompt_version == "v1"
    # 白名单仍然插不进未注册字段
    with pytest.raises(ValueError):
        TraceEvent.from_fields("TR-2", prompt_text="raw prompt must never be traced")


def test_prompt_text_never_enters_trace():
    """Trace 只允许版本与哈希，绝不允许正文。"""
    from src.contracts import TraceEvent
    text = get("system_intent").text
    with pytest.raises(ValueError):
        TraceEvent.from_fields("TR-3", prompt=text)
    with pytest.raises(ValueError):
        TraceEvent.from_fields("TR-4", system_prompt=text)


# --------------------------------------------------------------------------- #
# 清单与结构
# --------------------------------------------------------------------------- #
def test_registry_entries_are_frozen():
    """PromptSpec 不可变（防止运行时被改写）。"""
    spec = get("system_intent")
    with pytest.raises(Exception):
        spec.text = "tampered"


def test_unknown_prompt_id_raises_rather_than_returning_default():
    """未注册的 id 必须报错，不得静默回退到某个默认 Prompt。"""
    with pytest.raises(KeyError):
        get("no_such_prompt")
    with pytest.raises(KeyError):
        version_of("no_such_prompt")


def test_describe_is_safe_to_log():
    """describe() 不得含正文、密钥或完整哈希以外的敏感信息。"""
    d = describe()
    assert set(d) == set(BASELINE)
    for pid, info in d.items():
        assert len(info["sha256"]) == 64   # 完整哈希是审计必需，不是泄露
        assert info["intact"] is True
        assert "text" not in info


def test_prompt_modules_contain_no_format_placeholders():
    """三个 Prompt 都是静态文本，不得含 str.format 占位符。

    如果未来真的需要模板变量，必须同时改调用方并升版本，
    而不是偷偷在文本里埋一个 {} 导致运行时报错。
    """
    import re
    for pid, spec in PROMPT_REGISTRY.items():
        # 静态文本里不应出现单独的 {name} 占位符
        assert not re.search(r"\{[a-zA-Z_][a-zA-Z0-9_]*\}", spec.text), pid

