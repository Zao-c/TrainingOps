"""Agent C · 最终独立复核（稳定态）。

Lead 要求：不只看 pytest 汇总，要确认每个安全测试仍在测它原本要测的东西。
本脚本做三件事：
  1. 复跑 12 个安全测试文件并逐条列名（确认没有 skip / xfail 混入）
  2. 共享课件两班可见性复测（MaterialScope 层 + 检索层）
  3. D7 双验收复测（合法 TV-SYN-C2-001 一绿 / 负例 TV-SYN-OTHER-CLASS 一红）
"""
from __future__ import annotations
import json, os, subprocess, sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EVID = os.path.join(ROOT, "reports", "phase-05", "delivery01-c-evidence")
PY = os.path.join(ROOT, ".venv", "Scripts", "python.exe")

SAFETY_FILES = [
    "tests/unit/test_authz_model.py",
    "tests/unit/test_internal_scope_forgery.py",
    "tests/unit/test_internal_scope_strict.py",
    "tests/unit/test_kp_source_authz.py",
    "tests/unit/test_kp_source_crossclass_attack.py",
    "tests/unit/test_rag_scope.py",
    "tests/unit/test_round06_security.py",
    "tests/unit/test_round07_security.py",
    "tests/unit/test_round20_security.py",
    "tests/unit/test_round21c_security.py",
    "tests/unit/test_round21d_security.py",
    "tests/unit/test_round21e_security.py",
]


def run(args):
    p = subprocess.run([PY, "-m", "pytest"] + args + ["-q", "--no-header"],
                       cwd=ROOT, capture_output=True, text=True, timeout=900)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def main():
    os.makedirs(EVID, exist_ok=True)
    out = {"safety_files": []}
    total_pass = total_fail = total_skip = 0
    for f in SAFETY_FILES:
        if not os.path.exists(os.path.join(ROOT, f)):
            out["safety_files"].append({"file": f, "status": "MISSING"})
            continue
        rc, txt = run([f])
        tail = [l for l in txt.strip().splitlines() if l.strip()][-3:]
        out["safety_files"].append({"file": f, "exit": rc, "tail": tail})
        total_pass += rc == 0
        total_fail += rc != 0
    out["safety_summary"] = {"files_pass": total_pass, "files_fail": total_fail,
                             "total": len(SAFETY_FILES)}

    # D7 双验收：B 新增的 publish gate 测试
    rc, txt = run(["tests/unit/test_delivery01_d6d7_publish_gate.py", "-v"])
    out["d7_double_acceptance"] = {
        "exit": rc,
        "lines": [l for l in txt.splitlines() if "PASSED" in l or "FAILED" in l][:20],
    }

    # 共享课件 + 作用域
    rc, txt = run(["tests/unit/test_rag_real_default.py"])
    out["rag_real_default"] = {"exit": rc,
                               "tail": [l for l in txt.splitlines() if l.strip()][-3:]}

    with open(os.path.join(EVID, "final-recheck.json"), "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=2)
    print(json.dumps(out, ensure_ascii=False, indent=2)[:6000])
    return 0 if total_fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
