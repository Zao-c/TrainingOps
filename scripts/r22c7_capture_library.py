# -*- coding: utf-8 -*-
"""V2-R22C7-W6-2：在任意 commit 上采集知识库服务行为矩阵。

用法（必须在该 commit 的工作树上运行）：

    python scripts/r22c7_capture_library.py --out ../R22C7-audit-output/pre.json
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


def _lines(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return sum(1 for _ in fh)
    except OSError:
        return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    from src.rag import library_service as LS
    from tests.r22c7_library_matrix import run_matrix

    matrix = run_matrix(LS)
    target = os.path.join(ROOT, "src", "rag", "library_service.py")
    payload = {
        "git_head": _run(["git", "rev-parse", "HEAD"]),
        "git_subject": _run(["git", "log", "-1", "--oneline"]),
        "library_service_sha256": _sha256(target),
        "library_service_lines": _lines(target),
        "matrix": matrix,
    }
    out = os.path.abspath(args.out)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=1, sort_keys=True)
    print("captured:", out)
    print("library_service sha256:", payload["library_service_sha256"])
    print("library_service lines:", payload["library_service_lines"])
    for layer in ("sql", "authz", "search", "verify", "config"):
        print("  %-7s keys: %d" % (layer, len(matrix[layer])))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
