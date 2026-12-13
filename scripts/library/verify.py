"""核对对象库完整性：每个 asset 的文件都在、文件名等于 sha256、库内计数自洽。

用法：PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe scripts/library/verify.py
"""
import os
import sys

sys.path.insert(0, ".")
from src.library.search import Library


def main() -> int:
    lib = Library("assets/real/library.db")
    con = lib.con
    stats = lib.stats()
    print("STATS", stats)
    checked = missing = mismatch = 0
    for r in con.execute("select asset_id, sha256, store_path from assets"):
        p = r["store_path"]
        if not p or not os.path.exists(p):
            missing += 1
            print("MISSING", r["asset_id"], p)
            continue
        checked += 1
        if os.path.basename(p).split(".")[0] != r["sha256"]:
            mismatch += 1
    print("objects checked %d, missing %d, name_mismatch %d" % (checked, missing, mismatch))
    print("occurrences without asset:",
          con.execute("select count(*) from occurrences o left join assets a using(asset_id) "
                      "where a.asset_id is null").fetchone()[0])
    print("contexts without doc:",
          con.execute("select count(*) from contexts c left join documents d using(doc_id) "
                      "where d.doc_id is null").fetchone()[0])
    print("annotations without asset:",
          con.execute("select count(*) from annotations n left join assets a using(asset_id) "
                      "where a.asset_id is null").fetchone()[0])
    print("assets without annotation:",
          con.execute("select count(*) from assets a where not exists"
                      "(select 1 from annotations n where n.asset_id=a.asset_id)").fetchone()[0])
    print("BY_COURSE", lib.by_course())
    lib.close()
    return 0 if not (missing or mismatch) else 1


if __name__ == "__main__":
    raise SystemExit(main())
