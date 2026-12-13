"""教学资产库数据库 / SQLite schema + access helpers (FTS5 enabled).

为什么是 SQLite：单机、零运维、可直接拷走交接；FTS5 提供中文 bigram 全文检索
（沿用 V2 既有 LexicalIndex 的分词思路，避免引入新的检索依赖）。

表设计（每条记录都能追到真实文件与真实页码）：
  sources            授权登记事实（哪五个目录、允许什么、禁止什么）
  documents          真实文件的元数据（sha256/大小/页数/敏感结论/解析状态）
  assets             去重后的图片资产（sha256 唯一）
  occurrences        图片在文档中的每次出现（页/坐标/层级/段落）
  contexts           文档每一页（或 Word 每段）的上下文：标题、正文、备注、前后页
  annotations        教学标注（来源：vision / local_rule，均记录模型与时间）
  knowledge_points   知识点标签（多对多，便于按知识点检索）
  knowledge_point_sources  知识点的**真实来源行**（PHASE-02 R2）：每条
                           (asset_id, point) 可对应多个 (doc_id, unit_index)；
                           只有 review_status='VERIFIED' 的行可用于学生授权，
                           历史无法确定来源的行一律 NEEDS_REVIEW（fail closed）。
  assets_fts         全文索引（contexts + annotations 的中文 bigram）
"""
from __future__ import annotations

import json
import os
import sqlite3
from typing import Any, Dict, Iterable, List, Optional, Sequence

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS sources (
    root_name TEXT PRIMARY KEY,
    root_path TEXT NOT NULL,
    school_year TEXT,
    permission TEXT,
    denied_permission TEXT,
    sensitive_check_status TEXT,
    authorization_status TEXT,
    authorized_at TEXT,
    authorization_ref TEXT,
    notes TEXT
);

CREATE TABLE IF NOT EXISTS documents (
    doc_id TEXT PRIMARY KEY,
    source_root TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    abs_path TEXT NOT NULL,
    file_class TEXT,
    ext TEXT,
    size_bytes INTEGER,
    mtime TEXT,
    sha256 TEXT NOT NULL,
    course_code TEXT,
    course_name TEXT,
    title TEXT,
    slide_count INTEGER DEFAULT 0,
    page_count INTEGER DEFAULT 0,
    image_occurrences INTEGER DEFAULT 0,
    unique_images INTEGER DEFAULT 0,
    rendered_slides INTEGER DEFAULT 0,
    text_slides INTEGER DEFAULT 0,
    extract_status TEXT DEFAULT 'pending',
    sensitive_status TEXT DEFAULT '未检查',
    sensitive_hits TEXT DEFAULT '[]',
    warnings TEXT DEFAULT '[]',
    indexed_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_documents_sha ON documents(sha256);
CREATE INDEX IF NOT EXISTS idx_documents_course ON documents(course_code);

-- 同一内容可能以不同文件名散落在多个目录（真实存在的重复副本）；这里保留全部路径。
CREATE TABLE IF NOT EXISTS document_paths (
    doc_id TEXT NOT NULL,
    source_root TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    abs_path TEXT NOT NULL,
    size_bytes INTEGER,
    PRIMARY KEY (doc_id, source_root, rel_path)
);

CREATE TABLE IF NOT EXISTS assets (
    asset_id TEXT PRIMARY KEY,
    sha256 TEXT NOT NULL UNIQUE,
    ext TEXT,
    content_type TEXT,
    byte_count INTEGER,
    width_px INTEGER,
    height_px INTEGER,
    store_path TEXT,
    first_doc_id TEXT,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS occurrences (
    occurrence_id TEXT PRIMARY KEY,
    doc_id TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    slide_index INTEGER,
    page_index INTEGER,
    paragraph_index INTEGER,
    z_order INTEGER,
    left_emu INTEGER,
    top_emu INTEGER,
    width_emu INTEGER,
    height_emu INTEGER,
    size_kind TEXT,
    shape_name TEXT,
    alt_text TEXT,
    FOREIGN KEY(doc_id) REFERENCES documents(doc_id),
    FOREIGN KEY(asset_id) REFERENCES assets(asset_id)
);
CREATE INDEX IF NOT EXISTS idx_occ_doc ON occurrences(doc_id, slide_index);
CREATE INDEX IF NOT EXISTS idx_occ_asset ON occurrences(asset_id);

CREATE TABLE IF NOT EXISTS contexts (
    context_id TEXT PRIMARY KEY,
    doc_id TEXT NOT NULL,
    unit_index INTEGER NOT NULL,
    unit_kind TEXT NOT NULL,
    heading TEXT,
    body_text TEXT,
    notes_text TEXT,
    prev_heading TEXT,
    next_heading TEXT,
    section TEXT,
    char_count INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_ctx_doc ON contexts(doc_id, unit_index);

CREATE TABLE IF NOT EXISTS annotations (
    annotation_id TEXT PRIMARY KEY,
    asset_id TEXT NOT NULL,
    doc_id TEXT,
    slide_index INTEGER,
    method TEXT NOT NULL,
    model TEXT,
    label TEXT,
    description TEXT,
    teaching_use TEXT,
    confidence REAL,
    raw_json TEXT,
    created_at TEXT,
    UNIQUE(asset_id, method)
);
CREATE INDEX IF NOT EXISTS idx_ann_asset ON annotations(asset_id);

CREATE TABLE IF NOT EXISTS knowledge_points (
    asset_id TEXT NOT NULL,
    point TEXT NOT NULL,
    source TEXT,
    PRIMARY KEY (asset_id, point)
);

-- PHASE-02 R2：知识点可信来源关系。
-- 为什么需要这张表：knowledge_points 只有 (asset_id, point, source)，没有
-- doc_id。旧口径用 occurrences EXISTS 判断「至少一条来源文档在 scope 内」，
-- 于是同一张图片跨课程复用时，「别班来源的知识点」会被算作本班可见（R2 漏洞）。
-- 现在每条知识点必须有明确的 (doc_id, unit_index) 来源行，且只有 VERIFIED
-- 行参与授权；历史数据无法确定具体来源 -> NEEDS_REVIEW（doc_id/unit_index 为空、
-- evidence 写明原因），检索层一律不公开。
-- 主键含 doc_id + unit_index：允许同一个知识点有多个真实来源文档/单元。
-- review_status 只允许 VERIFIED / NEEDS_REVIEW（由写入方保证）。
CREATE TABLE IF NOT EXISTS knowledge_point_sources (
    kp_id TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    point TEXT NOT NULL,
    doc_id TEXT,
    unit_index INTEGER,
    source_kind TEXT NOT NULL DEFAULT 'context',
    review_status TEXT NOT NULL,
    evidence TEXT,
    created_at TEXT,
    PRIMARY KEY (kp_id, asset_id, point, doc_id, unit_index)
);
CREATE INDEX IF NOT EXISTS idx_kps_review_status
    ON knowledge_point_sources(review_status);
CREATE INDEX IF NOT EXISTS idx_kps_doc
    ON knowledge_point_sources(doc_id);
CREATE INDEX IF NOT EXISTS idx_kps_asset_point
    ON knowledge_point_sources(asset_id, point);

-- 中文没有空格分词，FTS5 的 unicode61 会把整段汉字当成一个 token。
-- 因此入库前把中文切成重叠 bigram（"示教器" -> "示教 教器"），查询也用同样切法。
CREATE VIRTUAL TABLE IF NOT EXISTS assets_fts USING fts5(
    doc_id UNINDEXED,
    unit_index UNINDEXED,
    heading,
    body,
    notes,
    kp,
    label,
    tokenize='unicode61'
);
"""


def connect(path: str) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    return con


def init_db(path: str) -> sqlite3.Connection:
    con = connect(path)
    con.executescript(SCHEMA)
    con.commit()
    return con


def row_to_dict(row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
    return dict(row) if row is not None else None


def rows_to_dicts(rows: Iterable[sqlite3.Row]) -> List[Dict[str, Any]]:
    return [dict(r) for r in rows]


def dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False)
