"""全量入库：把五个授权目录里的课件解析进 assets/real/library.db。

只读源目录；写入的只有 V2 自己的库和对象库。可重复运行（按 sha256 去重）。
用法：PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe scripts/library/ingest_all.py
"""
import json
import logging
import sys
import time
import warnings

sys.path.insert(0, ".")
logging.disable(logging.CRITICAL)
warnings.filterwarnings("ignore")

from src.library.authz import default_registry
from src.library.discovery import discover_documents
from src.library.ingest import ingest


def main() -> int:
    reg = default_registry("<ASSET_BASE>")
    t0 = time.time()
    summary = discover_documents(reg)
    print("DISCOVERED", len(summary.files), summary.by_class(),
          "%.1fs" % (time.time() - t0), flush=True)
    print("BY_ROOT", json.dumps(summary.by_root(), ensure_ascii=False), flush=True)
    print("BYTES %.1f MB" % (summary.total_bytes() / 1048576.0), flush=True)

    t1 = time.time()
    last = [time.time()]

    def progress(done, total, doc):
        now = time.time()
        if now - last[0] >= 15 or done == total:
            last[0] = now
            print("  %d/%d %s" % (done, total, getattr(doc, "rel_path", "")[-60:]),
                  flush=True)

    report = ingest(summary.files, "assets/real/library.db", progress=progress)
    print("INGEST", json.dumps(report.as_dict(), ensure_ascii=False),
          "%.1fs" % (time.time() - t1), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
