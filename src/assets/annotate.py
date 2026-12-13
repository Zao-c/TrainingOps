"""确定性自动标注 / Deterministic auto-annotation.

业务问题 / Problem: 36,283 个待确认资产不能靠人工逐条打标签，先用可解释的
确定性规则生成候选标签，辅助检索；但规则绝不能把 "待人工确认" 自动升级为
"已授权"（合规门禁由人工确认，模型/规则无权放行）。
本地替代 / LOCAL SUBSTITUTE: 纯 Python 规则，无 ML、无模型推理、无真实素材。
"""
from __future__ import annotations
from typing import List, Tuple
from .models import AssetMeta, Annotation

RULE_NAMES: Tuple[str, ...] = (
    "wide_landscape",
    "portrait",
    "many_shapes",
    "warm_palette",
    "monochrome",
    "diagram_like",
    "needs_human_review",
)

_WARM_HINTS = ("red", "orange", "yellow", "gold", "crimson", "tomato", "amber", "coral", "chili")


def _is_warm(color: str) -> bool:
    c = color.lower().strip()
    if any(h in c for h in _WARM_HINTS):
        return True
    if c.startswith("#") and len(c) == 7:
        try:
            r = int(c[1:3], 16)
            g = int(c[3:5], 16)
            b = int(c[5:7], 16)
        except ValueError:
            return False
        return r > 150 and g < 200 and b < 120
    return False


def _rules(meta: AssetMeta) -> List[Tuple[str, bool, str]]:
    ratio = (meta.width / meta.height) if meta.height else 0.0
    warm = any(_is_warm(c) for c in meta.palette)
    return [
        ("wide_landscape", ratio >= 1.5, "width/height=%.2f >= 1.5" % ratio),
        ("portrait", 0.0 < ratio <= 0.67, "width/height=%.2f <= 0.67" % ratio),
        ("many_shapes", meta.shape_count >= 8, "shape_count=%d >= 8" % meta.shape_count),
        ("warm_palette", warm, "palette contains warm color (red/orange/yellow-like)"),
        ("monochrome", len(meta.palette) <= 1, "palette size=%d <= 1" % len(meta.palette)),
        ("diagram_like", meta.shape_count >= 4 and meta.width >= 400, "shape_count>=4 and width>=400"),
        ("needs_human_review", True, "always: authorization/sensitive review is a HUMAN gate, never auto-upgraded"),
    ]


def auto_annotate(meta: AssetMeta) -> Annotation:
    """返回可解释的确定性标注；每个 auto_tag 都对应一条命名规则命中。

    注意 / NOTE: 此函数只返回 Annotation，从不修改 meta.authorization_status，
    即 status 永远不会从 student_reported/待人工确认 自动升级。
    """
    hits = [(name, reason) for name, ok, reason in _rules(meta) if ok]
    auto_tags = [name for name, _ in hits]
    rule_hits = ["%s: %s" % (name, reason) for name, reason in hits]
    confidence = round(len(hits) / len(RULE_NAMES), 4)
    return Annotation(
        asset_id=meta.asset_id,
        auto_tags=auto_tags,
        confidence=confidence,
        rule_hits=rule_hits,
    )
