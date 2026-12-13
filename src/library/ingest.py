"""建库流水线 / Ingestion pipeline: real files -> documents/assets/contexts/FTS.

一步到位但不假装：每个文档的解析状态、敏感结论、警告都写进 documents 表，
失败不会被吞掉，而是 extract_status='failed' + warnings。

幂等：documents.sha256 唯一索引；重复导入同一文件只会更新，不会重复计图片。
"""
from __future__ import annotations
from src.shared.timeutil import now_local_plain

import json
import os
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from .authz import AuthorizationRegistry, default_registry
from .context import ContextRecord, build_contexts
from .db import dumps, init_db
from .discovery import DiscoveredFile, DiscoverySummary, discover, discover_documents
from .extract import DocumentExtraction, extract
from .search import expand_for_fts
from .sensitive import SensitiveVerdict, screen_document
from ..contracts.internal_scope import (KP_SOURCE_VERIFIED,
                                        KP_SOURCE_NEEDS_REVIEW)
from .store import ObjectStore

DEFAULT_DB = os.path.join("assets", "real", "library.db")
DEFAULT_OBJECTS = os.path.join("assets", "real", "objects")


# W1: 时间格式逐字节不变，实现收归 src.shared.timeutil（保留本地别名）
def _now() -> str:
    return now_local_plain()


def doc_id_for(sha256: str) -> str:
    return "doc_" + sha256[:16]


def asset_id_for(sha256: str) -> str:
    return "img_" + sha256[:16]


@dataclass
class IngestStats:
    documents_seen: int = 0
    documents_indexed: int = 0
    documents_failed: int = 0
    documents_unsupported: int = 0
    documents_duplicate: int = 0
    image_occurrences: int = 0
    unique_images: int = 0
    new_assets: int = 0
    contexts: int = 0
    sensitive_blocked: int = 0
    sensitive_review: int = 0
    skipped: List[Dict[str, str]] = None

    def __post_init__(self):
        if self.skipped is None:
            self.skipped = []


def _unit_payload(doc: DocumentExtraction) -> Tuple[str, List[Dict[str, str]]]:
    if doc.kind == "pptx":
        units = [{
            "heading": s.title or "",
            "body_text": s.body_text,
            "notes_text": s.notes,
            "rendered_only": s.rendered_only,
        } for s in doc.slides]
        return "slide", units
    # docx / pdf：按段落或页组织
    if doc.kind == "docx":
        blocks = [p for p in doc.paragraphs]
        units = [{"heading": "", "body_text": p, "notes_text": ""} for p in blocks]
        return "paragraph", units
    units = [{"heading": "", "body_text": t, "notes_text": ""} for t in doc.page_texts]
    return "page", units


def ingest_file(con, store: ObjectStore, f: DiscoveredFile, *,
                registry: AuthorizationRegistry,
                image_bytes_max: int = 8 * 1024 * 1024) -> Dict[str, object]:
    """解析并入库一份真实文件；返回该文件的处理摘要。"""
    did = doc_id_for(f.sha256)
    result: Dict[str, object] = {"doc_id": did, "rel_path": f.rel_path, "status": "pending",
                                 "images": 0, "unique_images": 0, "sensitive": "未检查"}

    entry = registry.get(f.source_root)

    # 同一份内容在不同目录/不同文件名下重复出现很常见（实测 614 个文件里有 102 组）。
    # 已经解析成功的 sha256 不再重复解析——既省时间，也避免把同一份文档的图片
    # 反复写进对象库；但**路径必须补登**，否则「这份课件还有哪个副本」就查不到了。
    existing = con.execute(
        "select doc_id, extract_status from documents where sha256=?", (f.sha256,)).fetchone()
    if existing is not None and existing["extract_status"] in ("indexed", "unsupported"):
        con.execute(
            "INSERT OR REPLACE INTO document_paths(doc_id,source_root,rel_path,abs_path,size_bytes)"
            " VALUES(?,?,?,?,?)",
            (existing["doc_id"], f.source_root, f.rel_path, f.abs_path, f.size_bytes))
        con.commit()
        result.update({"status": "duplicate", "doc_id": existing["doc_id"],
                       "duplicate_of": existing["doc_id"]})
        return result

    try:
        # 图片直接落进内容寻址对象库（_spill 的目录约定与 ObjectStore.path_for 一致）
        doc = extract(f.abs_path, image_out_dir=store.root)
    except Exception as exc:
        con.execute(
            "INSERT OR REPLACE INTO documents(doc_id,source_root,rel_path,abs_path,file_class,ext,"
            "size_bytes,mtime,sha256,course_code,course_name,extract_status,warnings,indexed_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (did, f.source_root, f.rel_path, f.abs_path, f.file_class, f.ext, f.size_bytes,
             f.mtime, f.sha256, f.course_code, f.course_name, "failed",
             dumps([type(exc).__name__ + ": " + str(exc)]), _now()))
        con.commit()
        result["status"] = "failed"
        return result

    if doc.kind == "unsupported":
        con.execute(
            "INSERT OR REPLACE INTO documents(doc_id,source_root,rel_path,abs_path,file_class,ext,"
            "size_bytes,mtime,sha256,course_code,course_name,extract_status,warnings,indexed_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (did, f.source_root, f.rel_path, f.abs_path, f.file_class, f.ext, f.size_bytes,
             f.mtime, f.sha256, f.course_code, f.course_name, "unsupported",
             dumps(doc.warnings), _now()))
        con.commit()
        result["status"] = "unsupported"
        return result

    # 1) 敏感检查（只看文本；图片单独标注为未检查）
    verdict: SensitiveVerdict = screen_document(doc.paragraphs, doc.slides, doc.page_texts)
    # 2) 单元上下文
    unit_kind, units = _unit_payload(doc)
    contexts = build_contexts(did, course_code=f.course_code, units=units, unit_kind=unit_kind)

    # 3) 图片 -> 内容寻址存储
    occurrences: List[Tuple[object, int]] = []  # (ImageOccurrence, unit_index)
    for s in doc.slides:
        for im in s.images:
            occurrences.append((im, s.index))
    for im in doc.images:  # docx
        idx = im.paragraph_index if im.paragraph_index is not None else 0
        occurrences.append((im, idx))
    # pdf: 未提取图片

    unique_hashes = {im.image_sha256 for im, _ in occurrences}

    con.execute("DELETE FROM occurrences WHERE doc_id=?", (did,))
    con.execute("DELETE FROM contexts WHERE doc_id=?", (did,))
    con.execute("DELETE FROM assets_fts WHERE doc_id=?", (did,))
    con.execute(
        "INSERT OR REPLACE INTO documents(doc_id,source_root,rel_path,abs_path,file_class,ext,"
        "size_bytes,mtime,sha256,course_code,course_name,title,slide_count,page_count,"
        "image_occurrences,unique_images,extract_status,sensitive_status,sensitive_hits,warnings,indexed_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (did, f.source_root, f.rel_path, f.abs_path, f.file_class, f.ext, f.size_bytes,
         f.mtime, f.sha256, f.course_code, f.course_name, doc.title, doc.slide_count,
         doc.page_count, len(occurrences), len(unique_hashes), "indexed",
         verdict.summary(), dumps(verdict.hits), dumps(doc.warnings), _now()))
    con.execute("UPDATE documents SET rendered_slides=?, text_slides=? WHERE doc_id=?",
                (doc.rendered_slides, doc.text_slides, did))

    con.execute(
        "INSERT OR REPLACE INTO document_paths(doc_id,source_root,rel_path,abs_path,size_bytes)"
        " VALUES(?,?,?,?,?)",
        (did, f.source_root, f.rel_path, f.abs_path, f.size_bytes))

    new_assets = 0
    for im, unit_index in occurrences:
        aid = asset_id_for(im.image_sha256)
        cur = con.execute("SELECT 1 FROM assets WHERE asset_id=?", (aid,)).fetchone()
        if cur is None:
            new_assets += 1
        # 用原始字节写入对象库（ImOccurrence 只带路径；读回保证字节一致）
        store_path = im.blob_path or ""
        con.execute(
            "INSERT OR IGNORE INTO assets(asset_id,sha256,ext,content_type,byte_count,width_px,"
            "height_px,store_path,first_doc_id,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (aid, im.image_sha256, im.ext, im.content_type, im.byte_count, im.width_px,
             im.height_px, store_path, did, _now()))
        occ_id = "%s#%s#%s" % (did, unit_index, im.image_sha256[:8])
        con.execute(
            "INSERT OR REPLACE INTO occurrences(occurrence_id,doc_id,asset_id,slide_index,"
            "page_index,paragraph_index,z_order,left_emu,top_emu,width_emu,height_emu,"
            "size_kind,shape_name,alt_text) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (occ_id, did, aid, im.slide_index, im.page_index, im.paragraph_index,
             im.z_order, im.left_emu, im.top_emu, im.width_emu, im.height_emu,
             im.size_kind(), im.shape_name, im.alt_text))

    assets_by_unit: Dict[int, List[str]] = {}
    for im, unit_index in occurrences:
        assets_by_unit.setdefault(unit_index, []).append(asset_id_for(im.image_sha256))

    for c in contexts:
        con.execute(
            "INSERT OR REPLACE INTO contexts(context_id,doc_id,unit_index,unit_kind,heading,"
            "body_text,notes_text,prev_heading,next_heading,section,char_count) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (c.context_id, c.doc_id, c.unit_index, c.unit_kind, c.heading, c.body_text,
             c.notes_text, c.prev_heading, c.next_heading, c.section, c.char_count()))
        con.execute(
            "INSERT INTO assets_fts(doc_id,unit_index,heading,body,notes,kp,label) VALUES(?,?,?,?,?,?,?)",
            (c.doc_id, c.unit_index, expand_for_fts(c.heading), expand_for_fts(c.body_text),
             expand_for_fts(c.notes_text), expand_for_fts(" ".join(c.knowledge_points)),
             c.heading))
        for aid in assets_by_unit.get(c.unit_index, ()):
            for p in c.knowledge_points:
                con.execute(
                    "INSERT OR IGNORE INTO knowledge_points(asset_id,point,source) VALUES(?,?,?)",
                    (aid, p, "context"))
                # PHASE-02 R2：记录「当前正在解析的 (c.doc_id, c.unit_index)」
                # 这一条真实来源，review_status=VERIFIED。绝不把该 asset 关联过的
                # 全部文档都当作每条知识点的来源——那正是跨班知识点泄漏的根因。
                # 同一知识点可有多个真实来源：主键含 doc_id + unit_index，
                # 因此多文档复用时各写各的 VERIFIED 行，互不当作对方的来源。
                kp_id = "kp_%s_%s_%s_%s" % (aid, p, c.doc_id, c.unit_index)
                con.execute(
                    "INSERT OR REPLACE INTO knowledge_point_sources("
                    "kp_id,asset_id,point,doc_id,unit_index,source_kind,"
                    "review_status,evidence,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (kp_id, aid, p, c.doc_id, int(c.unit_index), "context",
                     KP_SOURCE_VERIFIED,
                     "ingest: derived from the currently parsed context "
                     "(doc_id=%s unit_index=%s)" % (c.doc_id, c.unit_index),
                     _now()))
    con.commit()

    result.update({"status": "indexed", "images": len(occurrences),
                   "unique_images": len(unique_hashes), "new_assets": new_assets,
                   "sensitive": verdict.summary(), "contexts": len(contexts),
                   "kind": doc.kind})
    return result


def ingest(summary: DiscoverySummary, *, db_path: str = DEFAULT_DB,
           objects_root: str = DEFAULT_OBJECTS,
           registry: Optional[AuthorizationRegistry] = None,
           limit: Optional[int] = None,
           on_file: Optional[Callable[[int, int, DiscoveredFile, Dict[str, object]], None]] = None
           ) -> IngestStats:
    """批量建库。on_file(i, total, file, result) 每处理完一份就回调一次。

    加这个回调是因为全量 614 个文件里有单份 80 秒的 PDF 手册，没有进度输出
    就无法判断是卡死还是在跑——这属于可观测性，不是可选装饰。
    """
    reg = registry or default_registry()
    con = init_db(db_path)
    store = ObjectStore(objects_root)
    stats = IngestStats()
    files = summary.files if limit is None else summary.files[:limit]
    total = len(files)
    for i, f in enumerate(files, 1):
        stats.documents_seen += 1
        try:
            res = ingest_file(con, store, f, registry=reg)
        except Exception as exc:
            stats.documents_failed += 1
            stats.skipped.append({"path": f.rel_path,
                                  "reason": type(exc).__name__ + ": " + str(exc)})
            if on_file is not None:
                on_file(i, total, f, {"status": "failed",
                                      "reason": type(exc).__name__ + ": " + str(exc)})
            continue
        st = res["status"]
        if st == "indexed":
            stats.documents_indexed += 1
            stats.image_occurrences += int(res["images"])
            stats.unique_images += int(res["unique_images"])
            stats.new_assets += int(res.get("new_assets", 0))
            stats.contexts += int(res.get("contexts", 0))
            sens = str(res.get("sensitive", ""))
            if sens.startswith("BLOCKED"):
                stats.sensitive_blocked += 1
            elif sens.startswith("NEEDS_REVIEW"):
                stats.sensitive_review += 1
        elif st == "duplicate":
            stats.documents_duplicate += 1
        elif st == "unsupported":
            stats.documents_unsupported += 1
            stats.skipped.append({"path": f.rel_path, "reason": "unsupported format"})
        else:
            stats.documents_failed += 1
            stats.skipped.append({"path": f.rel_path, "reason": "extract failed"})
        if on_file is not None:
            on_file(i, total, f, res)
    con.close()
    return stats
