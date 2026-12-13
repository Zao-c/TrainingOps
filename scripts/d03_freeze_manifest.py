# -*- coding: utf-8 -*-
"""冻结工作区：记录全部变更文件的 SHA-256，作为「最终测试前冻结」的证据。"""
import hashlib, json, os, subprocess
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
def git(*a):
    return subprocess.check_output(["git"] + list(a), cwd=ROOT, text=True, encoding="utf-8", errors="replace")
status = git("status", "--porcelain")
files = []
for ln in status.splitlines():
    if not ln.strip():
        continue
    p = ln[3:].strip().strip('"')
    full = os.path.join(ROOT, p)
    rec = {"path": p, "state": ln[:2].strip()}
    if os.path.isfile(full):
        rec["bytes"] = os.path.getsize(full)
        rec["sha256"] = hashlib.sha256(open(full, "rb").read()).hexdigest()
    else:
        rec["note"] = "directory"
    files.append(rec)
out = {
    "purpose": "V2-D03 最终测试前的工作区冻结快照",
    "head": git("rev-parse", "HEAD").strip(),
    "file_count": len(files),
    "files": files,
}
p = os.path.join(ROOT, "reports", "phase-05", "d03-freeze-manifest.json")
json.dump(out, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
print("frozen files:", len(files), "-> reports/phase-05/d03-freeze-manifest.json")
