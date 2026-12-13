"""教学任务书 / 教案 / PPT 大纲辅助生成模块。

确定性规则生成（LOCAL SUBSTITUTE），不是 LLM 推理；输出一律标注草稿与人工复核。
不读取 assets/ 或任何真实教学资料；只接受调用方显式传入的合成课次信息。
"""
from .models import (
    MaterialRef, GenerationRequest, TaskBookSection, SlideOutline, GenerationResult,
)
from .service import generate_teaching_pack, GENERATOR_ID
from .templates import split_period

__all__ = [
    "MaterialRef", "GenerationRequest", "TaskBookSection", "SlideOutline",
    "GenerationResult", "generate_teaching_pack", "GENERATOR_ID", "split_period",
]
