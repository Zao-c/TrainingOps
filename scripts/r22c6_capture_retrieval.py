# -*- coding: utf-8 -*-
"""V2-R22C6-W6-1：在任意 commit 上采集检索行为矩阵（重构对照取证工具）。

用法（必须在该 commit 的工作树上运行）：

    python scripts/r22c6_capture_retrieval.py --out ../R22C6-audit-output/pre.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ.setdefault("V2_AUTH_MODE", "demo")
os.environ.pop("V2_ENV", None)
os.environ.setdefault("V2_ALLOW_TEST_IDENTITY_SEED", "1")


def _run(cmd):
    try:
        return subprocess.check_output(cmd, cwd=ROOT).decode("utf-8").strip()
    except Exception:
        return ""


def _sha256(path):
    try:
        with open(path, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()
    except OSError:
        return ""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    from tests.r22c6_retrieval_matrix import run_matrix

    matrix = run_matrix()
    payload = {
        "git_head": _run(["git", "rev-parse", "HEAD"]),
        "git_subject": _run(["git", "log", "-1", "--oneline"]),
        "retrieval_py_sha256": _sha256(
            os.path.join(ROOT, "src", "rag", "retrieval.py")),
        "retrieval_py_lines": _line_count(
            os.path.join(ROOT, "src", "rag", "retrieval.py")),
        "matrix": matrix,
    }
    out = os.path.abspath(args.out)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=1, sort_keys=True)
    print("captured:", out)
    print("retrieval.py sha256:", payload["retrieval_py_sha256"])
    print("retrieval.py lines:", payload["retrieval_py_lines"])
    print("pure scenarios:", len(matrix["pure"]))
    print("real db available:", matrix["real"].get("available"))
    return 0


def _line_count(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return sum(1 for _ in fh)
    except OSError:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
