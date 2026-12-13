"""把 2026-11-09 的目录级授权登记写进资产库，并导出一份可审阅的 JSON。

用法（在仓库根目录）：
    .venv/Scripts/python.exe scripts/record_authorization.py

做三件事，全部是新增记录，不改任何原始教学文件：
1. 生成 assets/real/authorization.json（五个目录的授权范围、时间、依据原话 id）。
2. 写进 assets/real/library.db 的 sources 表（覆盖旧的「待人工确认」）。
3. 打印每笔登记的授权状态与敏感检查状态，供交接核对。
"""
from __future__ import annotations

import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from src.library.authz import default_registry, sync_sources  # noqa: E402

DB = os.path.join(ROOT, "assets", "real", "library.db")
OUT = os.path.join(ROOT, "assets", "real", "authorization.json")


def main() -> int:
    if not os.path.exists(DB):
        print("资产库不存在，先跑 scripts/probe_ingest_all.py:", DB)
        return 1
    reg = default_registry()
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    reg.dump(OUT)
    res = sync_sources(DB)
    print(json.dumps({"json": OUT, "db": DB, "written": res["written"],
                      "authorization_ref": res["authorization_ref"]},
                     ensure_ascii=False, indent=2))
    for s in res["sources"]:
        print("-", s["root_name"], "|", s["authorization_status"], "|",
              s["sensitive_check_status"], "|", s["authorized_at"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
