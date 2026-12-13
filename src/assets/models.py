"""教学图片资产元数据模型 / Teaching-image asset metadata models.

业务问题 / Problem: 真实项目盘点出 36,283 个图片资产文件，授权状态全部
"待人工确认"、敏感检查状态全部 "未检查"。本模块不能读取真实素材，只能用
100% 合成的 SVG 文本建模资产元数据、自动标注、复用溯源与合规门禁。
本地替代 / LOCAL SUBSTITUTE: 纯内存 Pydantic 模型，无真实文件、无数据库、
无真实 PostgreSQL/模型推理。
"""
from __future__ import annotations
from typing import List, Literal
from pydantic import BaseModel, ConfigDict, Field


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AssetMeta(_Strict):
    """单个合成图片资产的结构化元数据（非真实文件）。"""
    asset_id: str
    filename: str
    media_type: str = "image/svg+xml"
    width: int = Field(ge=0)
    height: int = Field(ge=0)
    shape_count: int = Field(ge=0)
    palette: List[str]
    sha256: str
    source_note: str
    authorization_status: Literal["待人工确认", "已授权", "已拒绝"]
    sensitive_check_status: Literal["未检查", "已脱敏", "已复核"]
    tags: List[str]
    course_code: str


class Annotation(_Strict):
    """确定性规则产生的自动标注；不改动授权状态。"""
    asset_id: str
    auto_tags: List[str]
    confidence: float = Field(ge=0.0, le=1.0)
    rule_hits: List[str]


class ReuseRecord(_Strict):
    """一次资产复用的溯源记录（provenance），本地替代实现。"""
    reuse_id: str
    asset_id: str
    target: str
    sha256_of_asset: str
    created_at: str
    authorized_at_reuse: bool


class AssetCatalogEntry(AssetMeta):
    """AssetMeta + Annotation 的组合视图，供检索/清单导出使用。"""
    auto_tags: List[str]
    confidence: float = Field(ge=0.0, le=1.0)
    rule_hits: List[str]

    @classmethod
    def from_parts(cls, meta: AssetMeta, annotation: Annotation) -> "AssetCatalogEntry":
        return cls(
            **meta.model_dump(),
            auto_tags=annotation.auto_tags,
            confidence=annotation.confidence,
            rule_hits=annotation.rule_hits,
        )
