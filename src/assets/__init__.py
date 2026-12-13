"""教学图片资产有界上下文 / Teaching-image assets bounded context (module 7).

业务问题 / Problem: 真实项目有 36,283 个授权状态全部 "待人工确认"、敏感检查
全部 "未检查" 的图片资产；本模块在绝不读取真实素材的前提下，提供合成 SVG
元数据抽取、可解释确定性标注、目录检索、合规硬门禁与复用溯源。
本地替代 / LOCAL SUBSTITUTE: 纯内存 + 100% 合成字符串，无真实文件/数据库/模型。
"""
from .models import AssetMeta, Annotation, ReuseRecord, AssetCatalogEntry
from .extract import (
    extract_svg_metadata,
    extract_bytes_metadata,
    generate_synthetic_svg,
)
from .annotate import auto_annotate, RULE_NAMES
from .catalog import AssetCatalog
from .seed import (
    SYN_SVGS,
    SYN_COURSE_CODE,
    SYNTHETIC_SOURCE_NOTE,
    AUTHORIZED_ASSET_ID,
    PENDING_ASSET_ID,
    seed_catalog,
)

__all__ = [
    "AssetMeta", "Annotation", "ReuseRecord", "AssetCatalogEntry",
    "extract_svg_metadata", "extract_bytes_metadata", "generate_synthetic_svg",
    "auto_annotate", "RULE_NAMES", "AssetCatalog",
    "SYN_SVGS", "SYN_COURSE_CODE", "SYNTHETIC_SOURCE_NOTE",
    "AUTHORIZED_ASSET_ID", "PENDING_ASSET_ID", "seed_catalog",
]
