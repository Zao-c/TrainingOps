"""合成种子数据 / Synthetic seed data.

业务问题 / Problem: 需要一个 100% 合成、可重复、无真实素材的资产集合来验证
抽取→标注→目录→合规门禁全链路；其中 5 个保持 "待人工确认/未检查"，仅 1 个
被人为标记为 "已授权/已复核" 以覆盖正向复用测试。
本地替代 / LOCAL SUBSTITUTE: 所有 SVG 均由 generate_synthetic_svg 在内存中
生成，绝不读取 assets/ 或五个原始教学素材目录。
"""
from __future__ import annotations
from typing import Dict, List
from .catalog import AssetCatalog
from .extract import extract_svg_metadata, generate_synthetic_svg
from .models import AssetMeta

SYN_COURSE_CODE = "SYN-COURSE-001"
SYNTHETIC_SOURCE_NOTE = "本地替代/合成：由 generate_synthetic_svg 在内存生成，非真实教学素材、非真实路径。"
AUTHORIZED_ASSET_ID = "AST-006"
PENDING_ASSET_ID = "AST-001"


def _svg(width: int, height: int, shapes: int, palette: List[str]) -> str:
    return generate_synthetic_svg(width, height, shapes, palette)


# 6 个 100% 合成 SVG：尺寸/图形数/调色板各异，便于覆盖宽屏、竖屏、多图形、
# 暖色、单色、示意图等确定性规则。
_SPECS = [
    {"filename": "synthetic_diagram_01.svg", "svg": _svg(640, 360, 10, ["red", "orange", "yellow"]), "tags": ["synthetic", "diagram", "warm"]},
    {"filename": "synthetic_diagram_02.svg", "svg": _svg(200, 600, 3, ["black"]), "tags": ["synthetic", "chart", "mono"]},
    {"filename": "synthetic_diagram_03.svg", "svg": _svg(480, 320, 6, ["blue", "green"]), "tags": ["synthetic", "diagram", "cool"]},
    {"filename": "synthetic_diagram_04.svg", "svg": _svg(300, 300, 2, ["purple", "white"]), "tags": ["synthetic", "icon"]},
    {"filename": "synthetic_diagram_05.svg", "svg": _svg(800, 200, 12, ["red", "orange", "yellow", "blue"]), "tags": ["synthetic", "diagram", "warm"]},
    {"filename": "synthetic_diagram_06.svg", "svg": _svg(320, 480, 5, ["black", "white"]), "tags": ["synthetic", "chart", "cool"]},
]

SYN_SVGS: List[Dict[str, object]] = []
for _i, _spec in enumerate(_SPECS, start=1):
    SYN_SVGS.append({
        "asset_id": "AST-%03d" % _i,
        "filename": _spec["filename"],
        "svg": _spec["svg"],
        "tags": _spec["tags"],
        "authorization_status": "已授权" if "AST-%03d" % _i == AUTHORIZED_ASSET_ID else "待人工确认",
        "sensitive_check_status": "已复核" if "AST-%03d" % _i == AUTHORIZED_ASSET_ID else "未检查",
    })


def seed_catalog() -> AssetCatalog:
    """构造并返回一个注册+标注完成的合成资产目录。"""
    cat = AssetCatalog()
    for spec in SYN_SVGS:
        m = extract_svg_metadata(spec["svg"])
        meta = AssetMeta(
            asset_id=spec["asset_id"],
            filename=spec["filename"],
            media_type="image/svg+xml",
            width=int(m["width"]),
            height=int(m["height"]),
            shape_count=int(m["shape_count"]),
            palette=list(m["palette"]),
            sha256=str(m["sha256"]),
            source_note=SYNTHETIC_SOURCE_NOTE,
            authorization_status=spec["authorization_status"],
            sensitive_check_status=spec["sensitive_check_status"],
            tags=list(spec["tags"]),
            course_code=SYN_COURSE_CODE,
        )
        cat.register(meta)
    cat.annotate_all()
    return cat
