"""真实教学文件发现与分类 / Real teaching-file discovery (reads the real disk).

与 Phase 00 的 36,283 行「全文件」清单不同，这里只登记**教学资产**关注的格式：
课件（pptx/ppt）、教案文档（docx/doc/odt）、PDF、图片（png/jpg/jpeg/webp/bmp/gif/svg）。

判据（都可解释，不做猜测性幻觉）：
  * 扩展名 -> file_class（课件/教案/PDF/图片/其他教学）
  * 路径 -> course（一级目录名映射到课程代码，映射表写在 COURSE_BY_ROOT）
  * 大小 + 流式 SHA-256 -> 去重分组（同一内容不同文件名 = 同一 sha256）
  * 命中 vendor/缓存目录 -> 跳过并计数（不静默丢弃，计入 skipped 明细）

只读保证：以 "rb" 打开，只读取字节；绝不写回到源目录。
"""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field
from typing import Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

from .authz import AuthorizationRegistry, AuthorizationError, default_registry

# --- 分类表 -------------------------------------------------------------
SLIDE_EXT = frozenset({".pptx", ".ppt"})
DOC_EXT = frozenset({".docx", ".doc", ".odt", ".rtf"})
PDF_EXT = frozenset({".pdf"})
RASTER_EXT = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"})
VECTOR_EXT = frozenset({".svg"})
IMAGE_EXT = RASTER_EXT | VECTOR_EXT
TEACHING_EXT = SLIDE_EXT | DOC_EXT | PDF_EXT | IMAGE_EXT

#: 不进资产库的目录（第三方依赖/缓存/虚拟环境/版本库内部）。
SKIP_DIRS = frozenset({
    "node_modules", ".git", ".venv", "venv", "__pycache__", ".next", ".cache",
    ".pytest_cache", ".mypy_cache", ".idea", ".vscode", ".dsh", ".ipynb_checkpoints",
    "dist", "build", ".svelte-kit", ".turbo", "site-packages",
})

#: 一级目录 -> 课程代码 / 课程名（用户点名的五门课与资料区）。
COURSE_BY_ROOT: Dict[str, Tuple[str, str]] = {
    "工业机器人操作与编程": ("ROB-OP", "工业机器人操作与编程"),
    "工业机器人离线编程": ("ROB-OFL", "工业机器人离线编程"),
    "电子技术": ("ELEC", "电子技术"),
    "918制教学计划表及教案": ("PLAN-918", "918制教学计划表及教案"),
    "Rag class": ("RAG-V1", "Rag class（V1 智能助教与语料）"),
}


def classify(path: str) -> str:
    """扩展名 -> 粗分类；不认识的一律 'other'（不猜）。"""
    ext = os.path.splitext(path)[1].lower()
    if ext in SLIDE_EXT:
        return "slide"
    if ext in DOC_EXT:
        return "document"
    if ext in PDF_EXT:
        return "pdf"
    if ext in RASTER_EXT:
        return "image"
    if ext in VECTOR_EXT:
        return "vector"
    return "other"


def media_type_for(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    return {
        ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".pdf": "application/pdf",
        ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".webp": "image/webp", ".bmp": "image/bmp", ".gif": "image/gif",
        ".svg": "image/svg+xml",
    }.get(ext, "application/octet-stream")


def sha256_file(path: str, *, chunk: int = 1 << 20, limit_bytes: Optional[int] = None) -> Tuple[str, int]:
    """流式哈希，返回 (hexdigest, 读取字节数)；大文件不占内存。"""
    h = hashlib.sha256()
    total = 0
    with open(path, "rb") as fh:
        while True:
            block = fh.read(chunk)
            if not block:
                break
            h.update(block)
            total += len(block)
            if limit_bytes is not None and total >= limit_bytes:
                break
    return h.hexdigest(), total


@dataclass(frozen=True)
class DiscoveredFile:
    source_root: str          # 一级目录名（已授权）
    rel_path: str             # 相对一级目录，用 / 分隔
    abs_path: str             # 绝对路径（本地只用，不对外传播）
    file_class: str           # slide/document/pdf/image/vector/other
    ext: str
    size_bytes: int
    mtime: str
    sha256: str
    course_code: str
    course_name: str
    media_type: str

    @property
    def dedup_key(self) -> str:
        return self.sha256


@dataclass
class DiscoverySummary:
    roots_scanned: List[str] = field(default_factory=list)
    roots_missing: List[str] = field(default_factory=list)
    files: List[DiscoveredFile] = field(default_factory=list)
    skipped_dirs: Dict[str, int] = field(default_factory=dict)
    skipped_files: Dict[str, int] = field(default_factory=dict)
    errors: List[Dict[str, str]] = field(default_factory=list)
    truncated: bool = False

    def by_class(self) -> Dict[str, int]:
        out: Dict[str, int] = {}
        for f in self.files:
            out[f.file_class] = out.get(f.file_class, 0) + 1
        return dict(sorted(out.items()))

    def by_root(self) -> Dict[str, int]:
        out: Dict[str, int] = {}
        for f in self.files:
            out[f.source_root] = out.get(f.source_root, 0) + 1
        return dict(sorted(out.items()))

    def duplicate_groups(self) -> Dict[str, List[DiscoveredFile]]:
        groups: Dict[str, List[DiscoveredFile]] = {}
        for f in self.files:
            groups.setdefault(f.sha256, []).append(f)
        return {k: v for k, v in groups.items() if len(v) > 1}

    def total_bytes(self) -> int:
        return sum(f.size_bytes for f in self.files)


def _iter_files(root_path: str, summary: DiscoverySummary) -> Iterator[str]:
    for dirpath, dirnames, filenames in os.walk(root_path, followlinks=False):
        keep = []
        for d in dirnames:
            if d in SKIP_DIRS:
                summary.skipped_dirs[d] = summary.skipped_dirs.get(d, 0) + 1
                continue
            keep.append(d)
        dirnames[:] = keep
        for name in filenames:
            yield os.path.join(dirpath, name)


def discover(
    registry: Optional[AuthorizationRegistry] = None,
    *,
    roots: Optional[Sequence[str]] = None,
    max_files: Optional[int] = None,
    hash_limit_bytes: Optional[int] = None,
    include_images: bool = True,
) -> DiscoverySummary:
    """扫描授权目录，返回真实教学文件清单（只读）。"""
    reg = registry or default_registry()
    summary = DiscoverySummary()
    wanted = list(roots) if roots else [e.root_name for e in reg.all()]
    for root_name in wanted:
        entry = reg.get(root_name)  # 未授权直接抛 FAIL_AUTHZ
        if not reg.exists_on_disk(root_name):
            summary.roots_missing.append(root_name)
            continue
        summary.roots_scanned.append(root_name)
        code, course = COURSE_BY_ROOT.get(root_name, ("UNKNOWN", root_name))
        for abs_path in _iter_files(entry.root_path, summary):
            ext = os.path.splitext(abs_path)[1].lower()
            if ext not in TEACHING_EXT:
                summary.skipped_files[ext or "<no-ext>"] = summary.skipped_files.get(ext or "<no-ext>", 0) + 1
                continue
            if not include_images and ext in IMAGE_EXT:
                continue
            cls = classify(abs_path)
            if cls == "other":
                continue
            try:
                st = os.stat(abs_path)
                digest, _ = sha256_file(abs_path, limit_bytes=hash_limit_bytes)
            except OSError as exc:
                summary.errors.append({"path": abs_path, "error": type(exc).__name__ + ": " + str(exc)})
                continue
            rel = reg.relative_to_root(abs_path)
            summary.files.append(DiscoveredFile(
                source_root=root_name,
                rel_path=rel,
                abs_path=abs_path,
                file_class=cls,
                ext=ext,
                size_bytes=st.st_size,
                mtime=_fmt_mtime(st.st_mtime),
                sha256=digest,
                course_code=code,
                course_name=course,
                media_type=media_type_for(abs_path),
            ))
            if max_files is not None and len(summary.files) >= max_files:
                summary.truncated = True
                return summary
    return summary


def _fmt_mtime(ts: float) -> str:
    from datetime import datetime
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def discover_documents(registry: Optional[AuthorizationRegistry] = None, **kw) -> DiscoverySummary:
    """只扫课件/教案/PDF（不含独立图片），用于建库主体。"""
    return discover(registry, include_images=False, **kw)
