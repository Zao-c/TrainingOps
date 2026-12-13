"""把 .ppt/.doc 转成 PDF 副本再入库（原件只读，不改不覆盖）。

为什么需要这层：39 份旧格式课件/教案本机没有 LibreOffice，python-pptx /
python-docx 也读不了二进制 OLE，于是它们在库里一直停在 unsupported。
本机装了 Microsoft Office，可以用 COM 打开一个**临时副本**导出 PDF，
再把 PDF 当作「转换副本」入库——原件一个字节都不动。

设计取舍：
  * 先复制到临时目录再转换，避免 Office 在源目录留下锁文件或把原件保存回写。
  * 副本文件名用内容 sha 前缀（ASCII），中文名只出现在 rel_path 和 manifest 里，
    避免 Windows 路径长度与编码问题。
  * 转换副本是**独立文档**（自己的 sha/doc_id），原件仍保留 unsupported 状态；
    manifest 与 documents.warnings 双向记录 converted_from，来源可追。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, REPO)

from src.library.authz import default_registry  # noqa: E402
from src.library.db import init_db  # noqa: E402
from src.library.discovery import DiscoveredFile, sha256_file  # noqa: E402
from src.library.ingest import DEFAULT_DB, DEFAULT_OBJECTS, ingest_file  # noqa: E402
from src.library.store import ObjectStore  # noqa: E402

CONVERTED_DIR = os.path.join("assets", "real", "converted")
MANIFEST = os.path.join(CONVERTED_DIR, "manifest.json")


class OfficeConverter:
    """复用同一个 Office 进程做批量转换（每份重启一次要 5 秒，39 份就白等 3 分钟）。"""

    def __init__(self) -> None:
        self._apps = {}

    def _app(self, kind: str):
        import win32com.client
        if kind in self._apps:
            return self._apps[kind]
        if kind == "ppt":
            app = win32com.client.DispatchEx("PowerPoint.Application")
        else:
            app = win32com.client.DispatchEx("Word.Application")
            app.Visible = False
            app.DisplayAlerts = 0
        self._apps[kind] = app
        return app

    def convert(self, src: str, dst: str) -> None:
        import pythoncom
        pythoncom.CoInitialize()
        kind = "ppt" if src.lower().endswith((".ppt", ".pptx")) else "word"
        app = self._app(kind)
        src = os.path.abspath(src)
        dst = os.path.abspath(dst)
        if kind == "ppt":
            pres = app.Presentations.Open(src, ReadOnly=True, Untitled=False, WithWindow=False)
            try:
                pres.SaveAs(dst, 32)  # ppSaveAsPDF
            finally:
                pres.Close()
        else:
            doc = app.Documents.Open(src, False, True, False)
            try:
                doc.SaveAs2(dst, 17)  # wdFormatPDF
            finally:
                doc.Close(False)

    def close(self) -> None:
        for app in self._apps.values():
            try:
                app.Quit()
            except Exception:
                pass
        self._apps.clear()


def targets(db_path: str, only: str = "") -> list:
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    rows = con.execute(
        "select doc_id, source_root, rel_path, abs_path, ext, course_code, course_name "
        "from documents where extract_status='unsupported' and ext in ('.ppt','.doc') "
        "order by abs_path").fetchall()
    con.close()
    out = [dict(r) for r in rows]
    if only:
        out = [r for r in out if only in r["abs_path"]]
    return out


def _manifest_load() -> dict:
    if os.path.exists(MANIFEST):
        try:
            with open(MANIFEST, "r", encoding="utf-8") as fh:
                return json.load(fh)
        except ValueError:
            return {}
    return {}


def _manifest_save(data: dict) -> None:
    os.makedirs(os.path.dirname(MANIFEST), exist_ok=True)
    tmp = MANIFEST + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2, sort_keys=True)
    os.replace(tmp, MANIFEST)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--objects", default=DEFAULT_OBJECTS)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--only", default="")
    args = ap.parse_args(argv)

    os.makedirs(CONVERTED_DIR, exist_ok=True)
    reg = default_registry()
    con = init_db(args.db)
    con.row_factory = sqlite3.Row
    store = ObjectStore(args.objects)

    todo = targets(args.db, args.only)
    if args.limit:
        todo = todo[: args.limit]
    print("targets", len(todo), flush=True)

    manifest = _manifest_load()
    conv = OfficeConverter()
    stats = {"converted": 0, "indexed": 0, "duplicate": 0, "failed": 0}
    tmpdir = tempfile.mkdtemp(prefix="legacy-")
    try:
        for i, row in enumerate(todo, 1):
            src = row["abs_path"]
            name = os.path.basename(src)
            stem = os.path.splitext(name)[0]
            started = time.time()
            if not os.path.exists(src):
                print(i, "MISSING", name, flush=True)
                stats["failed"] += 1
                continue
            # 1) 临时副本（原件只读打开，绝不写回源目录）
            local_copy = os.path.join(tmpdir, "src" + row["ext"])
            shutil.copyfile(src, local_copy)
            digest = sha256_file(src)[0]
            pdf_name = digest[:12] + ".pdf"
            pdf_path = os.path.join(CONVERTED_DIR, pdf_name)
            try:
                if not (os.path.exists(pdf_path) and os.path.getsize(pdf_path) > 1024):
                    conv.convert(local_copy, pdf_path)
                stats["converted"] += 1
            except Exception as exc:  # COM 错误种类很多，逐条记下才能判断值不值得重试
                stats["failed"] += 1
                print(i, "CONVERT_FAIL", name, type(exc).__name__, str(exc)[:160], flush=True)
                manifest[digest] = {"source": src, "error": type(exc).__name__ + ": " + str(exc)}
                _manifest_save(manifest)
                continue

            pdf_sha, pdf_bytes = sha256_file(pdf_path)
            rel = "%s（转换副本）.pdf" % os.path.splitext(row["rel_path"])[0]
            f = DiscoveredFile(
                source_root=row["source_root"], rel_path=rel, abs_path=os.path.abspath(pdf_path),
                file_class="pdf", ext=".pdf", size_bytes=pdf_bytes,
                mtime=time.strftime("%Y-%m-%d %H:%M:%S"), sha256=pdf_sha,
                course_code=row["course_code"], course_name=row["course_name"],
                media_type="application/pdf")
            res = ingest_file(con, store, f, registry=reg)
            st = res["status"]
            if st in ("indexed", "duplicate"):
                stats["indexed"] += 1 if st == "indexed" else 0
                stats["duplicate"] += 1 if st == "duplicate" else 0
                note = "转换副本：原件 %s（%s）只读打开后由 Office 导出 PDF" % (src, row["ext"])
                cur = con.execute("select warnings from documents where doc_id=?",
                                  (res["doc_id"],)).fetchone()
                try:
                    warns = json.loads(cur["warnings"] or "[]") if cur else []
                except ValueError:
                    warns = []
                if note not in warns:
                    warns.append(note)
                con.execute("update documents set warnings=? where doc_id=?",
                            (json.dumps(warns, ensure_ascii=False), res["doc_id"]))
                con.commit()
                manifest[digest] = {"source": src, "converted": os.path.abspath(pdf_path),
                                    "doc_id": res["doc_id"], "status": st}
            else:
                stats["failed"] += 1
                print(i, "INGEST_" + st.upper(), name, flush=True)
                manifest[digest] = {"source": src, "converted": os.path.abspath(pdf_path),
                                    "status": st}
            _manifest_save(manifest)
            print(i, st, name, "%.1fs" % (time.time() - started), flush=True)
    finally:
        conv.close()
        shutil.rmtree(tmpdir, ignore_errors=True)
        con.close()
    print(json.dumps(stats, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
