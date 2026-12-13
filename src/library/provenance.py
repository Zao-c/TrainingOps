"""真实资料来源溯源 / Provenance helpers（RAG-REAL-DEFAULT-01）。

被两层复用，避免重复建设、也避免 library 层反向依赖 rag 层：
  * src/library/search.py     Library.provenance()（独立 HTTP 入口 enrichment）
  * src/rag/library_service.py RealLibraryRAGService._citation()（Agent 主图）

核心规则：Office 转换副本（rel_path 含「（转换副本）」）必须显式标注，
其「原始来源路径」是 warnings 里记录的原件 .ppt/.doc，绝不能把检索用的
PDF 副本冒充原始 PPT/Word。
"""
from __future__ import annotations

import json
import re
from typing import Any, List, Optional

CONVERSION_MARK = "（转换副本）"
_ORIGINAL_RE = re.compile(r"转换副本：原件\s*(.+?)（\.(?:ppt|pptx|doc|docx)）")
MAX_CONTEXT_CHARS = 600


def warnings_list(raw: Any) -> List[str]:
    if not raw:
        return []
    try:
        v = json.loads(raw) if isinstance(raw, str) else raw
        return [str(x) for x in v] if isinstance(v, list) else [str(v)]
    except Exception:
        return [str(raw)]


def original_path(warnings: List[str]) -> Optional[str]:
    for w in warnings:
        m = _ORIGINAL_RE.search(w)
        if m:
            return m.group(1).strip()
    return None


def source_type(ext: str, is_converted_copy: bool) -> str:
    if is_converted_copy:
        return "office_conversion_copy"
    e = (ext or "").lower()
    if e in (".ppt", ".pptx"):
        return "original_presentation"
    if e in (".doc", ".docx"):
        return "original_document"
    if e == ".pdf":
        return "original_pdf"
    return "original_other"


def unit_locator(unit_kind: str, unit_index: int) -> str:
    kind = (unit_kind or "unit").lower()
    if kind == "page":
        return "第%s页（PDF 页码 unit_index=%s）" % (unit_index, unit_index)
    if kind == "slide":
        return "第%s张幻灯片（unit_index=%s）" % (unit_index, unit_index)
    if kind == "paragraph":
        return "第%s段（Word 段落 unit_index=%s）" % (unit_index, unit_index)
    return "unit_index=%s（%s）" % (unit_index, unit_kind)


def conversion_title(rel_path: str, heading: str) -> str:
    """标题里显式标注转换副本，保证答案字符串本身不把 PDF 说成原件。"""
    is_copy = CONVERSION_MARK in (rel_path or "")
    title = ("【转换副本】" if is_copy else "") + (rel_path or "")
    if heading:
        title += " · " + heading
    return title


def provenance_from_row(r: Any, asset_ids: List[str]) -> dict:
    """把一行 documents+contexts JOIN 结果转成完整溯源 dict。

    r 需含列：doc_id, unit_index, unit_kind, source_root, rel_path, abs_path,
    ext, course_code, course_name, sensitive_status, extract_status, warnings,
    slide_count, page_count, heading, section, prev_heading, next_heading,
    body_text, notes_text。
    """
    doc_id = r["doc_id"]
    unit_index = int(r["unit_index"])
    unit_kind = r["unit_kind"] or "unit"
    rel_path = r["rel_path"] or ""
    abs_path = r["abs_path"] or ""
    warnings = warnings_list(r["warnings"])
    is_copy = CONVERSION_MARK in rel_path
    orig = original_path(warnings) if is_copy else None
    stype = source_type(r["ext"], is_copy)
    body = (r["body_text"] or "").strip()
    notes = (r["notes_text"] or "").strip()
    context_text = (body + ("\n" + notes if notes else "")).strip()
    return {
        "doc_id": doc_id,
        "source_root": r["source_root"] or "",
        "rel_path": rel_path,
        "source_path": orig or abs_path,
        "retrieval_copy_path": abs_path,
        "original_path": orig,
        "abs_path": abs_path,
        "unit_index": unit_index,
        "unit_kind": unit_kind,
        "page_index": unit_index if unit_kind == "page" else None,
        "slide_index": unit_index if unit_kind == "slide" else None,
        "paragraph_index": unit_index if unit_kind == "paragraph" else None,
        "page_count": r["page_count"],
        "slide_count": r["slide_count"],
        "heading": (r["heading"] or "").strip(),
        "section": r["section"] or "",
        "prev_heading": r["prev_heading"] or "",
        "next_heading": r["next_heading"] or "",
        "context_text": context_text[:MAX_CONTEXT_CHARS],
        "snippet": context_text[:MAX_CONTEXT_CHARS],
        "notes_text": notes[:MAX_CONTEXT_CHARS],
        "course_code": r["course_code"] or "",
        "course_name": r["course_name"] or "",
        "sensitive_status": r["sensitive_status"],
        "extract_status": r["extract_status"],
        "is_converted_copy": is_copy,
        "source_type": stype,
        "conversion_warnings": [w for w in warnings if "转换副本" in w],
        "asset_ids": list(asset_ids),
        "chunk_id": "REAL-%s-%s" % (doc_id, unit_index),
        "title": conversion_title(rel_path, (r["heading"] or "").strip()),
        "locator": unit_locator(unit_kind, unit_index),
    }
