"""教师复用 / Teacher reuse: turn retrieved assets into a real, teachable .pptx.

业务问题
  教师检索到一张图之后，真正要做的事是"把它放进备课本/新课件"。此前系统只返回
  一行 JSON，教师还得自己去素材库翻文件、手工对位置。本模块把这一步做实：
  给定素材 id 列表，生成一份**能直接打开、能放映**的 PPTX，并且每一页都写明
  这张图出自哪份原始课件的第几页——来源可追溯是资产库成立的前提。

设计取舍
  * 只复制对象库里的图片字节，**绝不改动、不移动、不删除原始教学文件**；
    生成的 PPTX 落在 exports/ 下，属于本项目自己的产物。
  * 版式用"一图一页"而不是拼图：教师最容易在此基础上增删讲稿；同时把上下文
    （章节/页标题/知识点/原文件）写进备注页，放映时看不到、编辑时能看到。
  * 缺图、图坏了不静默跳过：记进 manifest 的 skipped 并说明原因。
  * 图片按原始宽高比缩放进画布，绝不拉伸变形（拉伸会让机械结构图失真）。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence

from .search import Library

# 16:9 画布（EMU）。用 13.333×7.5 英寸，与主流投影一致。
SLIDE_W_EMU = 12192000
SLIDE_H_EMU = 6858000
MARGIN_EMU = 457200


@dataclass
class ReuseResult:
    out_path: str
    slides: int
    placed: List[Dict[str, Any]] = field(default_factory=list)
    skipped: List[Dict[str, str]] = field(default_factory=list)
    manifest: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {"out_path": self.out_path, "slides": self.slides,
                "placed": self.placed, "skipped": self.skipped,
                "manifest": self.manifest}


def _fit_and_center(w: int, h: int) -> Dict[str, int]:
    """按原始宽高比等比缩放，放在画布中上部。"""
    if w <= 0 or h <= 0:
        w, h = 4, 3
    box_w = SLIDE_W_EMU - 2 * MARGIN_EMU
    box_h = SLIDE_H_EMU - 2 * MARGIN_EMU - 600000  # 给标题留出空间
    scale = min(box_w / float(w), box_h / float(h))
    nw, nh = int(w * scale), int(h * scale)
    return {"left": (SLIDE_W_EMU - nw) // 2, "top": MARGIN_EMU + 500000,
            "width": nw, "height": nh}


def build_reuse_deck(lib: Library, asset_ids: Sequence[str], out_path: str, *,
                     title: str = "", subtitle: str = "",
                     material_scope: Any) -> ReuseResult:
    """把选定素材导出成一份新 PPTX。返回真实写入的文件路径与来源清单。

    material_scope（RAG-AUTHZ-HARDEN-03）：**必填语义**——上游必须显式传入本次
    调用方的授权集合。这里不是「可选的额外过滤」：Library.asset() 的 scope 参数
    已是必填关键字，不传就构造不出素材详情，导出会直接失败而不是悄悄导出全库。
    HTTP 层在调用本函数之前已经用同一 scope 逐个校验过 asset_id（越权整批拒绝），
    本参数保证「校验用的授权」与「取数据用的授权」是同一个对象，不会中途放宽。
    """
    from pptx import Presentation
    from pptx.util import Emu, Pt

    prs = Presentation()
    prs.slide_width = Emu(SLIDE_W_EMU)
    prs.slide_height = Emu(SLIDE_H_EMU)
    blank = prs.slide_layouts[6]
    result = ReuseResult(out_path=out_path, slides=0)

    # 封面页
    cover = prs.slides.add_slide(blank)
    result.slides += 1
    tb = cover.shapes.add_textbox(Emu(MARGIN_EMU), Emu(SLIDE_H_EMU // 3),
                                  Emu(SLIDE_W_EMU - 2 * MARGIN_EMU), Emu(1200000))
    tf = tb.text_frame
    tf.word_wrap = True
    tf.text = title or "教学素材复用课件"
    tf.paragraphs[0].font.size = Pt(32)
    tf.paragraphs[0].font.bold = True
    if subtitle:
        p = tf.add_paragraph()
        p.text = subtitle
        p.font.size = Pt(16)

    for aid in asset_ids:
        d = lib.asset(aid, material_scope=material_scope)
        if d is None:
            result.skipped.append({"asset_id": aid, "reason": "资产库中不存在该素材"})
            continue
        path = d.get("store_path") or ""
        if not path or not os.path.exists(path):
            result.skipped.append({"asset_id": aid, "reason": "对象库文件缺失：%s" % path})
            continue
        slide = prs.slides.add_slide(blank)
        result.slides += 1
        w, h = int(d.get("width_px") or 0), int(d.get("height_px") or 0)
        box = _fit_and_center(w, h)
        try:
            slide.shapes.add_picture(path, Emu(box["left"]), Emu(box["top"]),
                                     Emu(box["width"]), Emu(box["height"]))
        except Exception as exc:  # 坏图/不支持格式，明确记录而非静默
            result.skipped.append({"asset_id": aid,
                                   "reason": "写入失败 %s: %s" % (type(exc).__name__, exc)})
            continue

        ann = (d.get("annotations") or [{}])[0]
        cap = d.get("heading") or ann.get("label") or aid
        cb = slide.shapes.add_textbox(Emu(MARGIN_EMU), Emu(MARGIN_EMU),
                                      Emu(SLIDE_W_EMU - 2 * MARGIN_EMU), Emu(560000))
        ctf = cb.text_frame
        ctf.word_wrap = True
        ctf.text = str(cap)[:80]
        ctf.paragraphs[0].font.size = Pt(20)
        ctf.paragraphs[0].font.bold = True

        kps = "、".join(d.get("knowledge_points") or []) or "（未识别）"
        notes = [
            "来源：%s" % (d.get("rel_path") or ""),
            "课程：%s %s" % (d.get("course_code") or "", d.get("course_name") or ""),
            "位置：第 %s 页 / 章节「%s」" % (d.get("unit_index"), d.get("section") or ""),
            "知识点：%s" % kps,
            "标注：%s（%s，置信度 %.2f）" % (ann.get("description") or "无",
                                        ann.get("method") or "", float(ann.get("confidence") or 0)),
            "教学用途：%s" % (ann.get("teaching_use") or ""),
        ]
        slide.notes_slide.notes_text_frame.text = "\n".join(notes)
        result.placed.append({
            "asset_id": aid, "slide": result.slides,
            "source_root": d.get("source_root"), "rel_path": d.get("rel_path"),
            "unit_index": d.get("unit_index"), "heading": d.get("heading"),
        })

    os.makedirs(os.path.dirname(os.path.abspath(out_path)) or ".", exist_ok=True)
    prs.save(out_path)
    result.manifest = {
        "title": title,
        "subtitle": subtitle,
        "created_at": datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S"),
        "slides": result.slides,
        "assets_placed": len(result.placed),
        "assets_skipped": len(result.skipped),
        "sources": result.placed,
        "note": "素材来自真实教学课件，原始文件未被修改；来源见每页备注。",
    }
    return result


def default_out_path(name: str = "") -> str:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe = "".join(c for c in (name or "reuse") if c.isalnum() or c in "-_")[:40] or "reuse"
    return os.path.join("assets", "real", "exports", "%s_%s.pptx" % (safe, stamp))
