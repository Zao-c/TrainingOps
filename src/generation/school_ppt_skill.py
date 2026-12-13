# -*- coding: utf-8 -*-
"""V2-CORE-BUSINESS-RELEASE-02 / P2: 校本 PPT 模板 Skill（官方课标版）。

真实来源（唯一依据）
--------------------
    training-ai-platform-v2/参考教学档案/第2周_上课课件.pptx

实测得到（scripts/release02_school_skills.py 会重跑复核）：

    画布      13.333 × 7.500 in（16:9）
    页数      146（成品课件，不是空模板）
    形状构成   TEXT_BOX 842 / LINE 242 / PICTURE 96 / TABLE 9
    版式      每页：顶部标题框 (0.67, 0.86, 12.00×0.58)
              底部通栏分隔线 (0.67, 6.99, 12.00×0.00)
              右下角页码 (11.26, 7.08, 1.40×0.25)
              正文区 + 右侧配图 (如 7.53, 2.55, 5.14×3.43)
    讲稿备注  【教学定位】A/B 级；建议 N 分钟。
              【接上页】… 【本页】… 【想一想】…
    幻灯片版式命名采用中文：标题幻灯片 / 标题和内容 / 节标题 / 两栏内容 /
              比较 / 仅标题 / 空白 / 内容与标题 / 图片与标题 …

为什么按这个版式
----------------
上一版自创了"封面+5 页"骨架，与学校真实课件不一致。
本版复刻真实课件的**三件套版式**（标题框 / 分隔线 / 页码）与
**分级讲稿体例**，使生成物能直接并入现有课件序列。

图片策略
--------
真实课件用了 96 张图片。本轮**没有**获授权的教学图片，因此：
  * 不放任何照片；
  * 需要视觉元素时用矢量形状，并在页脚与来源页显式标注 synthetic-shape。
"""
from __future__ import annotations
import re
from typing import Any, Dict, List

from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import PP_ALIGN
from pptx.util import Inches, Pt

#: 官方课件实测规格。
PPT_SPEC: Dict[str, Any] = {
    "template_id": "SCHOOL-PPT-OFFICIAL-v1",
    "source_file": "参考教学档案/第2周_上课课件.pptx",
    "slide_size": {"width_in": 13.333, "height_in": 7.5, "ratio": "16:9"},
    "geometry": {
        "title_box": [0.67, 0.86, 12.00, 0.58],
        "divider_line": [0.67, 6.99, 12.00],
        "page_number": [11.26, 7.08, 1.40, 0.25],
        "body_left": [0.67, 1.70, 6.60, 4.90],
        "image_slot": [7.53, 2.55, 5.14, 3.43],
    },
    "fonts": {"title": 26, "body": 16, "note": 11},
    "colors": {"ink": "1F2933", "accent": "0B4F6C", "muted": "6B7280",
               "bg_soft": "E8F1F5"},
    "notes_format": "【教学定位】{level}级；建议{mins}分钟。{topic}\n【本页】{body}",
    "required_footer": "教师须复核",
    "source_note": "synthetic-shape：矢量示意图，非真实教学照片",
}


def _rgb(hexs: str) -> RGBColor:
    return RGBColor.from_string(hexs.lstrip("#"))


def _text(slide, left, top, width, height, text, *, size=16, bold=False,
          color=None, align=PP_ALIGN.LEFT, name="微软雅黑"):
    box = slide.shapes.add_textbox(Inches(left), Inches(top),
                                   Inches(width), Inches(height))
    tf = box.text_frame
    tf.word_wrap = True
    first = True
    for line in str(text).split("\n"):
        p = tf.paragraphs[0] if first else tf.add_paragraph()
        first = False
        p.alignment = align
        run = p.add_run()
        run.text = line
        run.font.size = Pt(size)
        run.font.bold = bold
        run.font.name = name
        run.font.color.rgb = _rgb(color or PPT_SPEC["colors"]["ink"])
    return box


def _divider(slide) -> None:
    """底部通栏分隔线（复刻真实课件的 LINE 形状）。"""
    x, y, w = PPT_SPEC["geometry"]["divider_line"]
    ln = slide.shapes.add_connector(1, Inches(x), Inches(y), Inches(x + w), Inches(y))
    ln.line.color.rgb = _rgb("C9D3DB")
    ln.line.width = Pt(0.75)


def _page_no(slide, n: int, total: int) -> None:
    x, y, w, h = PPT_SPEC["geometry"]["page_number"]
    _text(slide, x, y, w, h, "%03d / %03d" % (n, total), size=9,
          color=PPT_SPEC["colors"]["muted"], align=PP_ALIGN.RIGHT)


def _footer_note(slide) -> None:
    """左下角复核声明（与右下角页码同基线，复刻真实课件页脚位置）。"""
    _text(slide, 0.67, PPT_SPEC["geometry"]["page_number"][1], 6.00, 0.25,
          PPT_SPEC["required_footer"] + "｜" + PPT_SPEC["template_id"],
          size=8, color=PPT_SPEC["colors"]["muted"])


def _notes(slide, *, level: str, mins: int, topic: str, body: str,
           prev: str = "", ask: str = "") -> None:
    parts = ["【教学定位】" + level + "级；建议" + str(mins) + "分钟。" + topic]
    if prev:
        parts.append("【接上页】" + prev)
    parts.append("【本页】" + body)
    if ask:
        parts.append("【想一想】" + ask)
    slide.notes_slide.notes_text_frame.text = "\n\n".join(parts)


def _chip(slide, left, top, w, h, text, *, fill="E8F1F5", size=14):
    """矢量示意块（替代真实图片）。"""
    shp = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, Inches(left),
                                 Inches(top), Inches(w), Inches(h))
    shp.fill.solid()
    shp.fill.fore_color.rgb = _rgb(fill)
    shp.line.color.rgb = _rgb(PPT_SPEC["colors"]["accent"])
    tf = shp.text_frame
    tf.word_wrap = True
    first = True
    for line in str(text).split("\n"):
        p = tf.paragraphs[0] if first else tf.add_paragraph()
        first = False
        p.alignment = PP_ALIGN.CENTER
        run = p.add_run()
        run.text = line
        run.font.size = Pt(size)
        run.font.name = "微软雅黑"
        run.font.color.rgb = _rgb(PPT_SPEC["colors"]["accent"])
    return shp


def _content_slide(prs, title: str):
    s = prs.slides.add_slide(prs.slide_layouts[6])
    g = PPT_SPEC["geometry"]["title_box"]
    _text(s, g[0], g[1], g[2], g[3], title, size=PPT_SPEC["fonts"]["title"],
          bold=True, color=PPT_SPEC["colors"]["accent"])
    _divider(s)
    return s


def build_ppt_deck(*, out_path: str, course: Dict[str, str], lesson: Dict[str, str],
                   sections: List[Dict[str, Any]],
                   sources: List[Dict[str, str]]) -> str:
    """按官方课件版式生成 PPTX。

    sections 每项：
        {"title": 标题, "bullets": [要点], "diagram": 可选示意文字,
         "level": "A"|"B", "mins": int, "notes": 讲稿正文, "ask": 想一想,
         "table": 可选 [[表头],[行]]}
    """
    prs = Presentation()
    prs.slide_width = Inches(PPT_SPEC["slide_size"]["width_in"])
    prs.slide_height = Inches(PPT_SPEC["slide_size"]["height_in"])
    total = len(sections) + 2  # 封面 + 内容 + 来源页

    # ---- 封面 ----
    s = prs.slides.add_slide(prs.slide_layouts[6])
    _text(s, 0.67, 0.86, 12.00, 0.58, course.get("course_name", ""),
          size=15, color=PPT_SPEC["colors"]["muted"])
    # 封面左侧正文区宽度必须收在示意图左缘(7.53)之前，否则文字会压到图上。
    # 真实踩坑：首版用 9.60 宽 -> 到 10.27，与 x=7.53 起的示意图重叠。
    _text(s, 0.67, 2.14, 6.55, 1.10, lesson.get("unit_name", ""), size=30,
          bold=True, color=PPT_SPEC["colors"]["accent"])
    _text(s, 0.67, 3.55, 6.55, 0.61,
          lesson.get("class_name", "") + "｜" + lesson.get("week", ""),
          size=17, color=PPT_SPEC["colors"]["ink"])
    _text(s, 0.67, 5.19, 6.55, 0.85,
          lesson.get("periods_count", "4") + "课时 ｜ " + lesson.get("location", ""),
          size=15, color=PPT_SPEC["colors"]["muted"])
    _chip(s, 7.53, 2.55, 5.14, 3.43,
          "工作空间示意\n（矢量形状，非真实照片）\n\n可达范围\n干涉区\n安全边界")
    _divider(s)
    _footer_note(s)
    _page_no(s, 1, total)
    _notes(s, level="A", mins=2, topic="单元导览",
           body="说明本单元在课标中的位置、本次课的可检验成果，以及上机安全要求。")

    # ---- 内容页 ----
    for i, sec in enumerate(sections, start=2):
        s = _content_slide(prs, sec.get("title", ""))
        bl = sec.get("bullets") or []
        if bl:
            g = PPT_SPEC["geometry"]["body_left"]
            _text(s, g[0], g[1], g[2], g[3],
                  "\n".join("· " + str(b) for b in bl),
                  size=PPT_SPEC["fonts"]["body"])
        if sec.get("table"):
            rows = sec["table"]
            nr, nc = len(rows), len(rows[0])
            tw = 6.60 if not sec.get("diagram") else 6.10
            shp = s.shapes.add_table(nr, nc, Inches(0.67), Inches(2.10),
                                     Inches(tw), Inches(0.4 * nr))
            tb = shp.table
            for ri, rowvals in enumerate(rows):
                for ci, val in enumerate(rowvals):
                    cell = tb.cell(ri, ci)
                    cell.text = str(val)
                    for p in cell.text_frame.paragraphs:
                        for r in p.runs:
                            r.font.size = Pt(12)
                            r.font.bold = (ri == 0)
                            r.font.name = "微软雅黑"
        if sec.get("diagram"):
            x, y, w, h = PPT_SPEC["geometry"]["image_slot"]
            _chip(s, x, y, w, h, sec["diagram"], size=13)
        _footer_note(s)
        _page_no(s, i, total)
        _notes(s, level=sec.get("level", "B"), mins=int(sec.get("mins", 2)),
               topic=sec.get("topic", lesson.get("unit_name", "")),
               body=sec.get("notes", ""), prev=sec.get("prev", ""),
               ask=sec.get("ask", ""))

    # ---- 来源页 ----
    s = _content_slide(prs, "内容与图片来源")
    nr, nc = len(sources) + 1, 3
    shp = s.shapes.add_table(nr, nc, Inches(0.67), Inches(1.70),
                             Inches(12.00), Inches(0.45 * nr))
    tb = shp.table
    for ci, h in enumerate(("类型", "来源标识", "使用说明")):
        tb.cell(0, ci).text = h
        for p in tb.cell(0, ci).text_frame.paragraphs:
            for r in p.runs:
                r.font.size = Pt(13); r.font.bold = True; r.font.name = "微软雅黑"
    for ri, src in enumerate(sources, start=1):
        for ci, key in enumerate(("kind", "ref", "note")):
            tb.cell(ri, ci).text = str(src.get(key, ""))
            for p in tb.cell(ri, ci).text_frame.paragraphs:
                for r in p.runs:
                    r.font.size = Pt(11); r.font.name = "微软雅黑"
    _text(s, 0.67, 6.05, 12.00, 0.55,
          "说明：教学内容来自学校真实课标/授课计划/教案；"
          "视觉元素为 " + PPT_SPEC["source_note"] + "（本轮未取得授权真实图片）。",
          size=10, color=PPT_SPEC["colors"]["muted"])
    _footer_note(s)
    _page_no(s, total, total)
    _notes(s, level="B", mins=1, topic="素材合规",
           body="向学生和教研组说明哪些内容来自学校真实资料、哪些是合成示意。"
                "任何真实素材复用都需先取得授权。")

    prs.core_properties.title = "课件-" + lesson.get("unit_name", "")
    prs.core_properties.author = PPT_SPEC["template_id"]
    prs.core_properties.comments = "teacher_review_required=true"
    prs.save(out_path)
    return out_path


def validate_ppt_deck(path: str) -> Dict[str, Any]:
    """读回生成物，按官方课件规格校验。"""
    prs = Presentation(path)
    rep: Dict[str, Any] = {"path": path, "slide_count": len(prs.slides),
                           "checks": {}, "all_ok": True}

    def chk(name, ok, detail):
        rep["checks"][name] = {"ok": bool(ok), "detail": detail}
        if not ok:
            rep["all_ok"] = False

    w = prs.slide_width / 914400.0
    h = prs.slide_height / 914400.0
    chk("aspect_16_9", abs(w - 13.333) < 0.05 and abs(h - 7.5) < 0.05,
        "%.3f x %.3f in" % (w, h))

    def all_text(sl):
        out = []
        for sh in sl.shapes:
            if sh.has_text_frame:
                out.append(sh.text_frame.text)
            if getattr(sh, "has_table", False) and sh.has_table:
                for row in sh.table.rows:
                    for c in row.cells:
                        out.append(c.text)
        return "\n".join(out)

    texts = [all_text(s) for s in prs.slides]
    joined = "\n".join(texts)

    # 每页都有页码（真实课件体例）
    numbered = sum(1 for t in texts if re.search(r"\d{3}\s*/\s*\d{3}", t))
    chk("page_numbers_on_all", numbered == len(prs.slides),
        "含页码页数=%d/%d" % (numbered, len(prs.slides)))

    # 每页都有讲稿备注，且符合分级体例
    notes = []
    for s in prs.slides:
        notes.append(s.notes_slide.notes_text_frame.text if s.has_notes_slide else "")
    chk("notes_on_every_slide", all(n.strip() for n in notes),
        "有备注页数=%d/%d" % (sum(1 for n in notes if n.strip()), len(notes)))
    chk("notes_have_positioning",
        all("【教学定位】" in n for n in notes if n.strip()),
        "含【教学定位】分级")

    chk("has_source_slide", "内容与图片来源" in joined, "含来源页")
    chk("synthetic_marked", "synthetic-shape" in joined or "非真实照片" in joined,
        "显式标注合成示意")
    chk("footer_review_note", PPT_SPEC["required_footer"] in joined, "含'教师须复核'")
    return rep
