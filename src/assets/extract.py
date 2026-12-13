"""SVG 元数据抽取与合成 / SVG metadata extraction & synthesis.

业务问题 / Problem: 需要在不接触 36,283 个真实素材文件的前提下，得到图片资产的
宽高、图形数量、调色板与内容哈希，用于后续自动标注与合规门禁。
本地替代 / LOCAL SUBSTITUTE: 输入是 Python 字面量里的合成 SVG 文本（或写入
tmp_path 的临时文件），用 stdlib xml.etree.ElementTree 解析；extract_bytes_metadata
仅为未来真实文件预留，本模块从不读取真实素材。
"""
from __future__ import annotations
import hashlib
from typing import Dict, List
import xml.etree.ElementTree as ET

SHAPE_TAGS = frozenset({"rect", "circle", "ellipse", "line", "polygon", "path"})


def _local(tag: str) -> str:
    """去掉 XML 命名空间前缀，返回局部标签名。"""
    return tag.rsplit("}", 1)[-1]


def _parse_length(value) -> int:
    """把 '320' / '320px' / '320.5' 解析成 int；无法解析返回 0。"""
    if value is None:
        return 0
    num = ""
    for ch in str(value).strip():
        if ch.isdigit() or ch == ".":
            num += ch
        else:
            break
    if not num:
        return 0
    try:
        return int(float(num))
    except ValueError:
        return 0


def _viewbox_numbers(value: str) -> List[float]:
    out: List[float] = []
    for tok in str(value).replace(",", " ").split():
        try:
            out.append(float(tok))
        except ValueError:
            continue
    return out


def _synthetic_hint(sha256_hex: str) -> str:
    """确定性的合成文件名提示；绝不传播真实路径。"""
    return "synthetic_" + sha256_hex[:12] + ".svg"


def _parse_svg_text(svg_text) -> Dict[str, object]:
    if isinstance(svg_text, bytes):
        svg_text = svg_text.decode("utf-8")
    try:
        root = ET.fromstring(svg_text)
    except ET.ParseError as exc:
        raise ValueError("malformed SVG/XML: " + str(exc)) from exc
    if _local(root.tag) != "svg":
        raise ValueError("malformed SVG: root element must be <svg>, got <" + _local(root.tag) + ">")

    width = _parse_length(root.get("width"))
    height = _parse_length(root.get("height"))
    if width == 0 or height == 0:
        vb = _viewbox_numbers(root.get("viewBox") or "")
        if len(vb) >= 4:
            if width == 0:
                width = int(vb[2])
            if height == 0:
                height = int(vb[3])

    shape_count = 0
    colors = set()
    for el in root.iter():
        if _local(el.tag) in SHAPE_TAGS:
            shape_count += 1
        for key in ("fill", "stroke"):
            color = el.get(key)
            if color is None:
                continue
            c = str(color).strip()
            if not c or c.lower() == "none":
                continue
            colors.add(c)

    sha256_hex = hashlib.sha256(svg_text.encode("utf-8")).hexdigest()
    return {
        "width": width,
        "height": height,
        "shape_count": shape_count,
        "palette": sorted(colors),
        "sha256": sha256_hex,
        "filename_hint": _synthetic_hint(sha256_hex),
    }


def extract_svg_metadata(svg_text: str) -> Dict[str, object]:
    """解析合成 SVG 文本，返回 width/height/shape_count/palette/sha256/filename_hint。"""
    return _parse_svg_text(svg_text)


def extract_bytes_metadata(data: bytes, filename: str) -> Dict[str, object]:
    """为未来真实文件预留：同一形状，但 sha256 覆盖原始 bytes。

    本模块从不传真实文件；filename 仅用于接口兼容，绝不写入 filename_hint
    （避免真实路径泄漏），提示名仍由内容哈希确定性生成。
    """
    text = data.decode("utf-8")
    meta = _parse_svg_text(text)
    new_sha = hashlib.sha256(data).hexdigest()
    meta["sha256"] = new_sha
    meta["filename_hint"] = _synthetic_hint(new_sha)
    return meta


def generate_synthetic_svg(width: int, height: int, shapes: int, palette: List[str]) -> str:
    """确定性地构造一个合法 SVG 字符串（无随机数、无时间戳、无磁盘 IO）。"""
    pal = list(palette) if palette else ["#000000"]
    w = max(int(width), 1)
    h = max(int(height), 1)
    parts = [
        '<svg xmlns="http://www.w3.org/2000/svg" width="%d" height="%d" viewBox="0 0 %d %d">'
        % (w, h, w, h)
    ]
    for i in range(max(int(shapes), 0)):
        c1 = pal[i % len(pal)]
        c2 = pal[(i + 1) % len(pal)]
        x = (i * 37) % w
        y = (i * 53) % h
        sw = max(1, w // 8)
        sh = max(1, h // 8)
        kind = i % 6
        if kind == 0:
            parts.append('<rect x="%d" y="%d" width="%d" height="%d" fill="%s" stroke="%s"/>' % (x, y, sw, sh, c1, c2))
        elif kind == 1:
            parts.append('<circle cx="%d" cy="%d" r="%d" fill="%s" stroke="%s"/>' % ((x + sw) % w, (y + sh) % h, max(1, sw // 2), c1, c2))
        elif kind == 2:
            parts.append('<ellipse cx="%d" cy="%d" rx="%d" ry="%d" fill="%s" stroke="%s"/>' % ((x + sw) % w, (y + sh) % h, max(1, sw // 2), max(1, sh // 2), c1, c2))
        elif kind == 3:
            parts.append('<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="%s"/>' % (x, y, (x + sw) % w, (y + sh) % h, c1))
        elif kind == 4:
            parts.append('<polygon points="%d,%d %d,%d %d,%d" fill="%s" stroke="%s"/>' % (x, y, (x + sw) % w, y, x, (y + sh) % h, c1, c2))
        else:
            parts.append('<path d="M %d %d L %d %d L %d %d Z" fill="%s" stroke="%s"/>' % (x, y, (x + sw) % w, y, x, (y + sh) % h, c1, c2))
    parts.append("</svg>")
    return "\n".join(parts)
