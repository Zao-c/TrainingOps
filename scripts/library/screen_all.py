"""按文件重跑敏感检查，并打印分布与全部 BLOCKED 文件。

只写 documents.sensitive_status / sensitive_hits，不改源文件。
用法：PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe scripts/library/screen_all.py
"""
import json
import sys
import time

sys.path.insert(0, ".")
from src.library.search import Library
from src.library.sensitive import rescreen_documents


def main() -> int:
    t0 = time.time()
    print("RESCREEN", json.dumps(rescreen_documents("assets/real/library.db"),
                                 ensure_ascii=False), "%.1fs" % (time.time() - t0))
    lib = Library("assets/real/library.db")
    for r in lib.con.execute(
            "select sensitive_status, count(*) n from documents group by 1 order by n desc"):
        print("  %-34s %d" % (r[0], r[1]))
    for r in lib.con.execute(
            "select rel_path, sensitive_status from documents "
            "where sensitive_status like 'BLOCKED%' order by rel_path"):
        print("  BLOCKED", r["rel_path"], "|", r["sensitive_status"])
    lib.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
