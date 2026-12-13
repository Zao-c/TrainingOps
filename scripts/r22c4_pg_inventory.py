# -*- coding: utf-8 -*-
"""R22C4 / B1 —— PostgreSQL 测试环境的只读盘点（库清单、空间、遗留临时库）。

用途
----
回答三个问题，全部**只读**：

  1. 实例上有多少个库，各是什么类型（固定测试库 / 遗留临时库 / 模板 / 维护库）？
  2. 遗留临时库占多少空间？是否还能删？（本沙箱：不能，见 pg_isolation 文档）
  3. 固定库当前的数据规模是多少（checkpoint 行数 / 业务行数 / 库大小）？

为什么单独一个脚本而不是写进测试
--------------------------------
测试要能在 CI 里跑完就退出；库级盘点属于运维观测，需要人工读结果，
且必须在**不触发清理**的前提下重复执行。

用法
----
    PYTHONPATH=. .venv/Scripts/python.exe scripts/r22c4_pg_inventory.py \
        --dsn postgresql://postgres@127.0.0.1:5434/postgres [--json]

退出码：0 表示盘点完成（不代表环境完美）；2 表示连不上实例。
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from typing import Any, Dict, List

sys.path.insert(0, ".")

from tests.integration import pg_isolation as ISO  # noqa: E402


def inventory(base_dsn: str) -> Dict[str, Any]:
    rows = ISO.list_databases(base_dsn)
    by_kind = Counter(r["kind"] for r in rows)
    legacy = [r for r in rows if r["kind"] == "legacy_scratch"]
    out: Dict[str, Any] = {
        "instance": ISO.database_identity(base_dsn),
        "database_count": len(rows),
        "by_kind": dict(by_kind),
        "legacy_scratch": {
            "count": len(legacy),
            "bytes": sum(r["bytes"] for r in legacy),
            "databases": [{"database": r["database"], "size": r["size"]} for r in legacy],
        },
        "total_bytes": sum(r["bytes"] for r in rows),
        "databases": rows,
    }
    # 固定库规模（缺表不是错误：首次运行前 saver 还没建表）
    fixed: Dict[str, Any] = {}
    for kind, name in ISO.FIXED_DBS.items():
        dsn = base_dsn.rsplit("/", 1)[0] + "/" + name
        try:
            if kind == "ckpt":
                fixed[kind] = ISO.checkpoint_stats(dsn)
                ok, n = ISO.migrations_intact(dsn)
                fixed[kind]["migrations_intact"] = ok
                fixed[kind]["migrations"] = n
            else:
                fixed[kind] = _business_counts(dsn)
        except Exception as exc:  # noqa: BLE001
            fixed[kind] = {"error": type(exc).__name__ + ": " + str(exc)[:160]}
    out["fixed_databases"] = fixed
    return out


def _business_counts(dsn: str) -> Dict[str, Any]:
    """只读统计业务表行数（核心库 / 业务库各一份）。"""
    info: Dict[str, Any] = {"database": ISO.database_identity(dsn)["database"]}
    with ISO._connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                select table_name from information_schema.tables
                 where table_schema='public' and table_type='BASE TABLE'
                 order by 1
            """)
            tables = [r[0] for r in cur.fetchall()]
            counts = {}
            for table in tables:
                cur.execute("select count(*) from " + table)
                counts[table] = int(cur.fetchone()[0])
            info["tables"] = counts
            info["rows"] = sum(counts.values())
            cur.execute("select pg_size_pretty(pg_database_size(current_database()))")
            info["size"] = str(cur.fetchone()[0])
    return info


def render(d: Dict[str, Any]) -> str:
    lines = []
    inst = d["instance"]
    lines.append("== PostgreSQL 实例 ==")
    lines.append("  database : " + inst["database"])
    lines.append("  user     : " + inst["user"])
    lines.append("  endpoint : " + inst["host"] + ":" + str(inst["port"]))
    lines.append("  version  : " + inst["version"])
    lines.append("")
    lines.append("== 库清单 ==")
    lines.append("  总数   : " + str(d["database_count"]))
    for kind, n in sorted(d["by_kind"].items()):
        lines.append("  " + kind.ljust(20) + ": " + str(n))
    legacy = d["legacy_scratch"]
    lines.append("  遗留临时库: " + str(legacy["count"])
                 + " 个 / " + _human(legacy["bytes"]))
    lines.append("")
    lines.append("== 固定库规模 ==")
    for kind, info in d["fixed_databases"].items():
        if "error" in info:
            lines.append("  " + kind + ": ERROR " + info["error"])
            continue
        if kind == "ckpt":
            total = info.get("total") or {}
            lines.append("  ckpt : " + str(info.get("size", "?"))
                         + "  threads=" + str(info.get("threads", 0))
                         + "  checkpoints=" + str(total.get("checkpoints", 0))
                         + "  writes=" + str(total.get("checkpoint_writes", 0))
                         + "  migrations=" + str(info.get("migrations", 0)))
        else:
            lines.append("  " + kind.ljust(4) + " : " + str(info.get("size", "?"))
                         + "  rows=" + str(info.get("rows", 0))
                         + "  tables=" + str(len(info.get("tables", {}))))
    return chr(10).join(lines)


def _human(n: int) -> str:
    for unit in ("B", "kB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%.1f %s" % (n, unit)) if unit != "B" else (str(n) + " B")
        n = n / 1024.0
    return str(n)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="R22C4 PostgreSQL 只读盘点")
    ap.add_argument("--dsn", required=True,
                    help="维护库 DSN，例如 postgresql://postgres@127.0.0.1:5434/postgres")
    ap.add_argument("--json", action="store_true", help="输出 JSON（便于报告引用）")
    args = ap.parse_args(argv)
    try:
        data = inventory(args.dsn)
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write("cannot inventory: " + type(exc).__name__ + ": "
                         + str(exc)[:200] + chr(10))
        return 2
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(render(data))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
