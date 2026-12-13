"""给全库已提取的图片铺本地规则标注（不外发任何内容）。

标注内容只来自本机证据：所在页标题/正文首句/前后上下文/尺寸与配色。
用法：PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe scripts/library/annotate_all.py
"""
import sys
import time

sys.path.insert(0, ".")
from src.authz.internal import internal_scope
from src.library.annotate import apply_local_rules
from src.library.search import Library

# RAG-AUTHZ-HARDEN-03：apply_local_rules 的 material_scope 是必填关键字。
# 本脚本是离线全库维护工具（不在 HTTP / Agent 请求路径上），因此用显式内部凭据
# 申请全库读取；不传参数已经不再是「默认全库」，而是 TypeError。
INTERNAL_REASON = "scripts/library/annotate_all.py: offline local-rule annotation backfill"


def main() -> int:
    t0 = time.time()
    n = apply_local_rules("assets/real/library.db",
                          material_scope=internal_scope(INTERNAL_REASON))
    lib = Library("assets/real/library.db")
    total = lib.con.execute("select count(*) from annotations").fetchone()[0]
    distinct = lib.con.execute(
        "select count(distinct label) from annotations").fetchone()[0]
    print("local_rule upserted %d, annotations %d, distinct labels %d, %.1fs"
          % (n, total, distinct, time.time() - t0))
    for r in lib.con.execute(
            "select label, description from annotations order by rowid desc limit 5"):
        print("-", r["label"], "|", (r["description"] or "")[:90])
    lib.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
