"""真实文档解析 / Real extraction of text, images and layout from teaching files.

只做本地解析，不联网、不改源文件。三种格式各有取舍，**诚实标注**能力边界：

  PPTX  —— 完整支持：逐页文字、讲稿备注、图片（含组合形状里的图片）、
            每张图片在页面上的 EMU 位置/尺寸、z 序、原始字节与 sha256。
  DOCX  —— 支持：段落顺序、表格文字、内嵌图片及其「前后段落」锚点
            （Word 没有画布坐标，因此位置用段落序号表达，不伪造 x/y）。
  PDF   —— 支持：逐页文字；图片只统计数量，**不提取**（PDF 内图像常为
            分片/掩码编码，抽取易产出不可用色块，宁可报告"未提取"）。

所有函数返回 dataclass，便于序列化入库与测试。
"""
from __future__ import annotations

import hashlib
import io
import os
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple

# EMU 与像素：1 英寸 = 914400 EMU；PowerPoint 默认按 96 DPI 计算像素。
EMU_PER_INCH = 914400
EMU_PER_PX = 9525


@dataclass
class ImageOccurrence:
    """文档里出现的一处图片（同一张图在不同页/不同位置会各出现一次）。"""

    image_sha256: str
    ext: str
    content_type: str
    byte_count: int
    width_px: Optional[int] = None
    height_px: Optional[int] = None
    # 位置：PPT 用 EMU（画布坐标），DOCX 用段落序号，PDF 为 None。
    left_emu: Optional[int] = None
    top_emu: Optional[int] = None
    width_emu: Optional[int] = None
    height_emu: Optional[int] = None
    paragraph_index: Optional[int] = None
    page_index: Optional[int] = None
    slide_index: Optional[int] = None
    z_order: Optional[int] = None
    shape_name: str = ""
    alt_text: str = ""
    part_name: str = ""
    # 提取出来的字节不常驻内存：写到临时目录，返回路径；None 表示未落盘。
    blob_path: Optional[str] = None

    def size_kind(self) -> str:
        """按显示尺寸粗分：小图标 / 一般配图 / 整页大图。

        PPT 用 EMU（真实显示尺寸）；Word 没有画布坐标，退回像素尺寸并标注 *_px 口径。
        """
        if self.width_emu and self.height_emu:
            w_px = self.width_emu / EMU_PER_PX
            h_px = self.height_emu / EMU_PER_PX
        elif self.width_px and self.height_px:
            w_px, h_px = float(self.width_px), float(self.height_px)
        else:
            return "unknown"
        area = w_px * h_px
        if area < 60 * 60:
            return "icon"
        if area >= 0.45 * 1280 * 720:
            return "hero"
        return "figure"


@dataclass
class SlideExtraction:
    index: int
    title: str = ""
    text_items: List[str] = field(default_factory=list)
    notes: str = ""
    images: List[ImageOccurrence] = field(default_factory=list)
    shape_count: int = 0
    layout_name: str = ""
    #: 整页被一张图铺满、且没有任何文字/备注 —— 典型是「PPT 导出成图」的讲解版课件。
    #: 这类页面的知识内容在图里，必须靠视觉标注才能检索，不能假装它有文本。
    rendered_only: bool = False

    @property
    def body_text(self) -> str:
        return "\n".join(t for t in self.text_items if t.strip())


@dataclass
class DocumentExtraction:
    path: str
    kind: str                      # pptx / docx / pdf / unsupported
    file_sha256: str = ""
    slide_count: int = 0
    page_count: int = 0
    paragraph_count: int = 0
    slides: List[SlideExtraction] = field(default_factory=list)
    paragraphs: List[str] = field(default_factory=list)
    page_texts: List[str] = field(default_factory=list)
    images: List[ImageOccurrence] = field(default_factory=list)
    title: str = ""
    warnings: List[str] = field(default_factory=list)
    rendered_slides: int = 0
    text_slides: int = 0

    def image_count(self) -> int:
        return sum(len(s.images) for s in self.slides) + len(self.images)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _image_dims(blob: bytes) -> Tuple[Optional[int], Optional[int]]:
    try:
        from PIL import Image  # 本地依赖，已装；缺失时降级为 None
        with Image.open(io.BytesIO(blob)) as im:
            return int(im.width), int(im.height)
    except Exception:
        return None, None


def _spill(blob: bytes, ext: str, out_dir: Optional[str], digest: str) -> Optional[str]:
    """把图片字节写到本地暂存目录（不是源目录），供后续视觉标注/复用。"""
    if not out_dir:
        return None
    sub = os.path.join(out_dir, digest[:2])
    os.makedirs(sub, exist_ok=True)
    path = os.path.join(sub, digest + (ext if ext.startswith(".") else "." + ext))
    if not os.path.exists(path):
        with open(path, "wb") as fh:
            fh.write(blob)
    return path


# --------------------------------------------------------------------------
# PPTX
# --------------------------------------------------------------------------
def _iter_shapes(shapes, depth: int = 0):
    """递归展开组合形状（真实课件里大量图片嵌在 GROUP 内）。"""
    for sh in shapes:
        yield sh, depth
        try:
            if sh.shape_type == 6:  # MSO_SHAPE_TYPE.GROUP
                for sub, d in _iter_shapes(sh.shapes, depth + 1):
                    yield sub, d
        except Exception:
            continue


def extract_pptx(path: str, *, image_out_dir: Optional[str] = None,
                 min_image_bytes: int = 512) -> DocumentExtraction:
    from pptx import Presentation

    with open(path, "rb") as fh:
        digest = hashlib.sha256(fh.read()).hexdigest()

    prs = Presentation(path)
    doc = DocumentExtraction(path=path, kind="pptx", file_sha256=digest)
    try:
        doc.title = prs.core_properties.title or ""
    except Exception:
        pass

    seen_parts: Dict[str, str] = {}
    for idx, slide in enumerate(prs.slides):
        sx = SlideExtraction(index=idx)
        try:
            sx.layout_name = slide.slide_layout.name
        except Exception:
            sx.layout_name = ""
        shapes = list(_iter_shapes(slide.shapes))
        sx.shape_count = len(shapes)
        for z, (sh, depth) in enumerate(shapes):
            # 文字
            try:
                if getattr(sh, "has_text_frame", False):
                    txt = (sh.text_frame.text or "").strip()
                    if txt:
                        sx.text_items.append(txt)
                        if not sx.title and getattr(sh, "is_placeholder", False):
                            try:
                                if sh.placeholder_format.type in (1, 13, 3):  # TITLE/CENTER_TITLE/SUBTITLE
                                    sx.title = txt.split("\n")[0][:200]
                            except Exception:
                                pass
            except Exception:
                pass
            # 图片
            try:
                pic = sh.image  # 仅 PICTURE 形状可用
            except Exception:
                pic = None
            if pic is not None:
                blob = pic.blob
                if len(blob) < min_image_bytes:
                    continue
                occ = _make_image_occurrence(
                    blob=blob, part_name=getattr(pic, "filename", "") or "",
                    shape_name=getattr(sh, "name", ""), alt_text=_alt_text(sh),
                    out_dir=image_out_dir,
                )
                occ.slide_index = idx
                occ.z_order = z
                for attr, key in (("left", "left_emu"), ("top", "top_emu"),
                                  ("width", "width_emu"), ("height", "height_emu")):
                    val = getattr(sh, attr, None)
                    if val is not None:
                        setattr(occ, key, int(val))
                sx.images.append(occ)
                if occ.part_name:
                    seen_parts[occ.part_name] = occ.image_sha256
        # 讲稿备注（用 has_notes_slide 判断，避免 python-pptx 隐式新建备注页）
        try:
            if slide.has_notes_slide:
                sx.notes = (slide.notes_slide.notes_text_frame.text or "").strip()
        except Exception:
            sx.notes = ""
        # 整页渲染检测：一张图铺满画布且无正文 -> 内容在图里
        slide_area = int(prs.slide_width) * int(prs.slide_height)
        if not sx.text_items and slide_area > 0:
            for im in sx.images:
                area = int(im.width_emu or 0) * int(im.height_emu or 0)
                if area >= 0.8 * slide_area:
                    sx.rendered_only = True
                    break
        if sx.rendered_only:
            doc.rendered_slides += 1
        else:
            doc.text_slides += 1
        doc.slides.append(sx)

    doc.slide_count = len(doc.slides)
    return doc


def _alt_text(sh) -> str:
    for attr in ("name",):
        pass
    try:
        el = sh._element
        descr = el.xpath(".//p:cNvPr/@descr")
        if descr:
            return str(descr[0])
    except Exception:
        pass
    return ""


def _make_image_occurrence(*, blob: bytes, part_name: str, shape_name: str,
                           alt_text: str, out_dir: Optional[str]) -> ImageOccurrence:
    digest = sha256_bytes(blob)
    ext = os.path.splitext(part_name)[1].lower() if part_name else ""
    if not ext:
        ext = _sniff_ext(blob)
    w, h = _image_dims(blob)
    occ = ImageOccurrence(
        image_sha256=digest, ext=ext, content_type=_content_type(ext),
        byte_count=len(blob), width_px=w, height_px=h,
        shape_name=shape_name, alt_text=alt_text, part_name=part_name,
    )
    occ.blob_path = _spill(blob, ext, out_dir, digest)
    return occ


def _sniff_ext(blob: bytes) -> str:
    if blob[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if blob[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if blob[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if blob[:4] == b"RIFF" and blob[8:12] == b"WEBP":
        return ".webp"
    if blob[:2] == b"BM":
        return ".bmp"
    return ".bin"


def _content_type(ext: str) -> str:
    return {
        ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
        ".emf": "image/emf", ".wmf": "image/wmf", ".tif": "image/tiff",
        ".tiff": "image/tiff",
    }.get(ext.lower(), "application/octet-stream")


# --------------------------------------------------------------------------
# DOCX
# --------------------------------------------------------------------------
def extract_docx(path: str, *, image_out_dir: Optional[str] = None,
                 min_image_bytes: int = 512) -> DocumentExtraction:
    import docx
    from docx.table import Table
    from docx.text.paragraph import Paragraph
    from docx.oxml.ns import qn

    with open(path, "rb") as fh:
        digest = hashlib.sha256(fh.read()).hexdigest()

    d = docx.Document(path)
    doc = DocumentExtraction(path=path, kind="docx", file_sha256=digest)
    try:
        doc.title = (d.core_properties.title or "").strip()
    except Exception:
        pass

    # 按正文顺序遍历段落与表格，段落后紧跟的图片记到该段落序号上。
    out: List[str] = []
    para_index = -1
    for child in d.element.body.iterchildren():
        if child.tag == qn("w:p"):
            para_index += 1
            para = Paragraph(child, d)
            text = (para.text or "").strip()
            out.append(text)
            for blip in child.iter(qn("a:blip")):
                rid = blip.get(qn("r:embed"))
                if not rid:
                    continue
                part = d.part.related_parts.get(rid)
                if part is None:
                    continue
                blob = part.blob
                if len(blob) < min_image_bytes:
                    continue
                occ = _make_image_occurrence(
                    blob=blob, part_name=getattr(part, "partname", "") and str(part.partname),
                    shape_name="", alt_text=_docx_alt(blip), out_dir=image_out_dir)
                occ.paragraph_index = para_index
                doc.images.append(occ)
        elif child.tag == qn("w:tbl"):
            tbl = Table(child, d)
            rows = []
            for row in tbl.rows:
                cells = [(c.text or "").strip().replace("\n", " ") for c in row.cells]
                rows.append(" | ".join(cells))
            out.append("\n".join(rows))
    doc.paragraphs = out
    doc.paragraph_count = len(out)
    doc.page_count = 0
    return doc


def _docx_alt(blip) -> str:
    try:
        parent = blip.getparent()
        while parent is not None:
            descr = parent.get("{http://schemas.openxmlformats.org/drawingml/2006/main}descr")
            if descr:
                return descr
            parent = parent.getparent()
    except Exception:
        pass
    return ""


# --------------------------------------------------------------------------
# PDF
# --------------------------------------------------------------------------
def extract_pdf(path: str, *, max_pages: Optional[int] = None,
                image_out_dir: Optional[str] = None,
                max_image_pages: int = 120, max_images_per_page: int = 4,
                min_image_bytes: int = 8 * 1024) -> DocumentExtraction:
    from pypdf import PdfReader

    with open(path, "rb") as fh:
        digest = hashlib.sha256(fh.read()).hexdigest()

    doc = DocumentExtraction(path=path, kind="pdf", file_sha256=digest)
    reader = PdfReader(path)
    total = len(reader.pages)
    doc.page_count = total
    limit = total if max_pages is None else min(total, max_pages)
    for i in range(limit):
        try:
            txt = (reader.pages[i].extract_text() or "").strip()
        except Exception as exc:
            txt = ""
            doc.warnings.append("page %d text failed: %s: %s" % (i, type(exc).__name__, exc))
        doc.page_texts.append(txt)
    if limit < total:
        doc.warnings.append("only %d/%d pages parsed (max_pages)" % (limit, total))
    # 图片：只在前 max_image_pages 页、每页最多 max_images_per_page 张、且 >= min_image_bytes
    # 的图上提取。技术手册单页常有几十个小图标，全提会淹没资产库；大页数手册直接跳过。
    img_total = 0
    extracted = 0
    scan_pages = min(limit, max_image_pages)
    for i in range(scan_pages):
        try:
            images = list(reader.pages[i].images)
        except Exception:
            continue
        img_total += len(images)
        big = [im for im in images if len(getattr(im, "data", b"") or b"") >= min_image_bytes]
        # 按字节数从大到小，取前 N 张（大片优先，图标放弃）
        big.sort(key=lambda im: len(im.data), reverse=True)
        for im in big[:max_images_per_page]:
            blob = im.data
            name = str(getattr(im, "name", "") or "")
            occ = _make_image_occurrence(
                blob=blob, part_name=name, shape_name="pdf:" + name, alt_text="",
                out_dir=image_out_dir)
            occ.page_index = i
            doc.images.append(occ)
            extracted += 1
    if limit > scan_pages:
        doc.warnings.append("pdf images scanned only on first %d pages" % scan_pages)
    doc.warnings.append("pdf images: %d on scanned pages, %d extracted" % (img_total, extracted))
    try:
        meta = reader.metadata
        if meta and meta.title:
            doc.title = str(meta.title)
    except Exception:
        pass
    return doc


# --------------------------------------------------------------------------
def extract(path: str, *, image_out_dir: Optional[str] = None) -> DocumentExtraction:
    """按扩展名分派；不支持的格式返回 kind='unsupported' 并说明原因，绝不假装成功。"""
    ext = os.path.splitext(path)[1].lower()
    if ext == ".pptx":
        return extract_pptx(path, image_out_dir=image_out_dir)
    if ext == ".docx":
        return extract_docx(path, image_out_dir=image_out_dir)
    if ext == ".pdf":
        return extract_pdf(path, image_out_dir=image_out_dir)
    if ext == ".ppt" or ext == ".doc":
        return DocumentExtraction(path=path, kind="unsupported",
                                  warnings=["legacy binary format (.doc/.ppt): needs LibreOffice conversion; skipped"])
    return DocumentExtraction(path=path, kind="unsupported",
                              warnings=["unsupported extension: " + ext])
