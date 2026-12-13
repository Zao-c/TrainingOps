# -*- coding: utf-8 -*-
"""V2-R22C5-W4：在任意 commit 上采集 HTTP 行为矩阵（重构对照的取证工具）。

用法（必须在该 commit 的工作树上运行）：

    python scripts/r22c5_capture_http.py --out ../R22C5-audit-output/pre.json

为什么用它而不是直接跑 pytest
-----------------------------
pytest 只能在**当前工作树**上跑。要拿到"重构前"的观测，必须回到重构前的
commit（worktree）上执行同一份矩阵定义。本脚本因此刻意**不依赖测试夹具**，
只依赖 tests/r22c5_http_matrix.py 这一个纯函数模块。

环境口径与测试一致：V2_AUTH_MODE=demo、无 V2_ENV、允许测试身份种子。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# 与 tests/conftest.py 保持逐字一致（矩阵必须跑在和测试相同的认证模式下）。
os.environ.setdefault("V2_AUTH_MODE", "demo")
os.environ.pop("V2_ENV", None)
os.environ.setdefault("V2_ALLOW_TEST_IDENTITY_SEED", "1")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    from src.api.app import V2Application
    from tests.r22c5_http_matrix import run_matrix

    tmp = tempfile.mkdtemp(prefix="r22c5-capture-")
    app = V2Application(os.path.join(tmp, "core.db"),
                        os.path.join(tmp, "ckpt.db"),
                        os.path.join(tmp, "trace.jsonl"))
    matrix = run_matrix(app)
    payload = {
        "git_head": _git_head(),
        "git_describe": _git_describe(),
        "app_py_sha256": _sha256(os.path.join(ROOT, "src", "api", "app.py")),
        "scenario_count": len(matrix),
        "matrix": matrix,
    }
    out = os.path.abspath(args.out)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
    print("captured %d scenarios -> %s" % (len(matrix), out))
    print("app.py sha256:", payload["app_py_sha256"])
    return 0


def _run(cmd):
    import subprocess
    try:
        return subprocess.check_output(cmd, cwd=ROOT).decode("utf-8").strip()
    except Exception:
        return ""


def _git_head() -> str:
    return _run(["git", "rev-parse", "HEAD"])


def _git_describe() -> str:
    return _run(["git", "log", "-1", "--oneline"])


def _sha256(path: str) -> str:
    import hashlib
    try:
        with open(path, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()
    except OSError:
        return ""


if __name__ == "__main__":
    raise SystemExit(main())
