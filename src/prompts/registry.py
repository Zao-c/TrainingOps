# -*- coding: utf-8 -*-
"""Prompt 版本注册表：唯一的 Prompt 清单与版本来源。

为什么要有这个文件
------------------
在 W3 之前，Prompt 是各业务模块里的一个名字叫 SYSTEM_PROMPT / VISION_PROMPT /
TEACHING_PROMPT 的常量。调用方能拿到它，但**没有任何地方能回答**：

  - 现在实际跑的是哪一版 Prompt？
  - 它的正文到底是什么（字节级）？
  - 它配的模型、温度、max_tokens 是多少？

审计上这是一个洞：当模型行为变了，没人能区分"是 Prompt 改了"还是
"模型自己漂了"。本模块把三件事固定下来：正文、字节哈希、调用参数。

版本号怎么用
-----------
版本号是**手写的意图标签**（v1 / v2 ）；`text_sha256` 是**自动计算的事实**。
两者都必要：
  - 只有版本号 -> 改了文字却忘记升版本，性质相同但哈希已变 -> 测试会失败；
  - 只有哈希 -> 知道变了但不知道是否有意。

因此每个 PromptSpec 同时携带 `version` 与预期的 `text_sha256`，
并由 tests/unit/test_r22c2_w3_prompt_registry.py 断言 "现实 == 预期"。

为什么 max_tokens / temperature 也要记录
-----------------------------------------
因为它们同样能改变输出。只记录 Prompt 正文不足以回答"为什么结果变了"。
这里记录的是**调用方实际使用**的值，不是建议值。
"""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from typing import Dict, Mapping

from . import system_intent, teaching_annotate, vision_observe


@dataclass(frozen=True)
class PromptSpec:
    """一个可审计的 Prompt：正文 + 版本 + 正文哈希 + 调用参数。"""

    prompt_id: str
    version: str
    text: str
    model: str
    temperature: float
    max_tokens: int
    #: 版本注册时记下的正文哈希；与实际正文不符即意味着"改了文字没升版本"。
    registered_sha256: str
    #: 调用方的文件位置（供追溯，不参与运行）。
    call_site: str

    @property
    def text_sha256(self) -> str:
        return sha256(self.text.encode("utf-8")).hexdigest()

    @property
    def text_bytes(self) -> int:
        return len(self.text.encode("utf-8"))

    def is_intact(self) -> bool:
        """正文与注册时的哈希一致？"""
        return self.text_sha256 == self.registered_sha256


#: 三度真实 LLM Prompt。只有这三个；确认 payload 字典（human_confirm 的 prompt
#: 变量）**不**属于本注册表——它们是运行时业务数据，不是 LLM 指令。
PROMPT_REGISTRY: Dict[str, PromptSpec] = {
    "system_intent": PromptSpec(
        prompt_id="system_intent",
        version="v1",
        text=system_intent.PROMPT,
        model="deepseek-flash",
        temperature=0,
        max_tokens=600,
        registered_sha256="dba7d2d27004521f43ad10af0e796ac9911a15fce5c7b56e44cdf1c4261a68f4",
        call_site="src/agent/model_router.py",
    ),
    "vision_observe": PromptSpec(
        prompt_id="vision_observe",
        version="v1",
        text=vision_observe.PROMPT,
        model="",  # 由 VisionClient 构造参数决定（默认同 system_intent）
        temperature=0,
        max_tokens=700,
        registered_sha256="3a5fe0030c2da5ed0ff71db9220fd2db7e39aaadcef7025fac919b4bbae42263",
        call_site="src/vision/client.py",
    ),
    "teaching_annotate": PromptSpec(
        prompt_id="teaching_annotate",
        version="v1",
        text=teaching_annotate.PROMPT,
        model="",
        temperature=0,
        max_tokens=700,
        registered_sha256="ae89fa9119276aefd42833549f17dcd141800eb3834596be805fec0019e5aa02",
        call_site="src/library/annotate.py",
    ),
}


def get(prompt_id: str) -> PromptSpec:
    """按 id 取 Prompt；未注册即报错（不默认回退到任意一个）。"""
    try:
        return PROMPT_REGISTRY[prompt_id]
    except KeyError:
        raise KeyError("unregistered prompt_id: %r (known: %s)"
                       % (prompt_id, ", ".join(sorted(PROMPT_REGISTRY)))) from None


def version_of(prompt_id: str) -> str:
    """调用方写诊断元数据时用的版本标识。"""
    return get(prompt_id).version


def describe() -> Dict[str, Mapping[str, object]]:
    """可登录的申请摘要：不含敏感信息，也不含完整正文。"""
    return {pid: {"version": s.version, "sha256": s.text_sha256,
                  "bytes": s.text_bytes, "model": s.model,
                  "temperature": s.temperature, "max_tokens": s.max_tokens,
                  "call_site": s.call_site, "intact": s.is_intact()}
            for pid, s in PROMPT_REGISTRY.items()}


__all__ = ["PromptSpec", "PROMPT_REGISTRY", "get", "version_of", "describe"]
