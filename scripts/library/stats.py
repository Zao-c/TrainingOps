"""打印资产库真实统计（供交接报告引用）。

用法：PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe scripts/library/stats.py
"""
import json
import sys

sys.path.insert(0, ".")
from src.authz.internal import internal_scope
from src.library.search import Library

# RAG-AUTHZ-HARDEN-03：top_knowledge_points 现在**必须**显式传授权范围。
# 本脚本是离线维护工具（不在 HTTP / Agent 请求路径上），所以用显式内部凭据取得
# 全库视图——不是「不传参数」的隐式旁路，理由是这句 reason 会随调用一起留痕。
INTERNAL_REASON = "scripts/library/stats.py: offline asset-library inventory"


def main() -> int:
    lib = Library("assets/real/library.db")
    print(json.dumps(lib.stats(), ensure_ascii=False, indent=1))
    print("BY_COURSE", json.dumps(lib.by_course(), ensure_ascii=False))
    print("FILES", [tuple(r) for r in lib.con.execute(
        "select ext, count(*) n from documents group by 1 order by n desc")])
    print("METHODS", [tuple(r) for r in lib.con.execute(
        "select method, count(*) n from annotations group by 1")])
    print("TOP_KP", json.dumps(
        lib.top_knowledge_points(12, material_scope=internal_scope(INTERNAL_REASON)),
        ensure_ascii=False))
    # 39 份 .ppt/.doc 原件直接解析不支持，已全部由 Office 导出的 PDF 副本覆盖。
    # 这两个数字必须单独打印：否则「unsupported 39」会被误读成「有 39 份资料没进库」。
    conv = lib.con.execute(
        "select count(*) n, coalesce(sum(page_count),0) p, coalesce(sum(image_occurrences),0) i"
        " from documents where rel_path like '%（转换副本）%' and extract_status='indexed'"
    ).fetchone()
    print("CONVERTED", {"docs": conv["n"], "pages": conv["p"], "images": conv["i"],
                        "unsupported_still_listed": lib.stats()["documents_unsupported"]})
    lib.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
