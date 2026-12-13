# -*- coding: utf-8 -*-
"""Round 21-G / Lead：五个授权根的真实路径核实与审计留痕修正。

背景（Round 21-E 已登记，本轮修复）：
  assets/real/authorization.json 的 root_path 全部写成"仓库内"路径，
  而真实资料在仓库父目录，导致 exists_on_disk 全为 false，审计留痕失真。

关键事实（本轮核实）：
  src/library/authz.py 的 AuthorizationRegistry 在运行时**不使用** JSON 里的
  root_path，而是用 base_dir/name 重新推导。因此本修复：
    * 只修正审计产物（路径、存在性、文件计数）
    * **不改 permissions / denied_permission / authorization_ref**
    * **不放宽任何授权范围**，运行时行为不变
"""
from __future__ import annotations
import io, json, os, sys
from datetime import datetime, timezone, timedelta
sys.stdout.reconfigure(encoding="utf-8")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AUTHZ = os.path.join(REPO, "assets", "real", "authorization.json")
OUT = os.path.join(REPO, "reports", "phase-05", "round21g-c-authroot-audit.json")

SKIP_DIRS = {".git", "__pycache__", ".venv", "node_modules", ".c_tmp"}


def count_files(root):
    n = 0
    total = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fn in filenames:
            n += 1
            try:
                total += os.path.getsize(os.path.join(dirpath, fn))
            except OSError:
                pass
    return n, total


def main():
    doc = json.load(io.open(AUTHZ, encoding="utf-8"))
    repo_abs = os.path.abspath(REPO)
    parent_abs = os.path.dirname(repo_abs)

    rows = []
    for src in doc.get("sources", []):
        name = src["root_name"]
        declared = src.get("root_path", "")
        # 候选 1：仓库内（当前声明值）；候选 2：仓库父目录（真实资料所在）
        cand_repo = os.path.normpath(os.path.join(repo_abs, name))
        cand_parent = os.path.normpath(os.path.join(parent_abs, name))
        chosen = None
        for cand in (cand_parent, cand_repo):
            if os.path.isdir(cand):
                chosen = cand
                break
        entry = {
            "root_name": name,
            "declared_root_path": declared,
            "declared_exists": bool(declared) and os.path.isdir(declared),
            "candidate_in_repo": cand_repo,
            "candidate_in_parent": cand_parent,
            "resolved_root_path": chosen,
            "realpath": os.path.realpath(chosen) if chosen else None,
            "exists_on_disk": chosen is not None,
            "required": False,
        }
        if chosen:
            n, total = count_files(chosen)
            entry["file_count"] = n
            entry["total_bytes"] = total
            entry["resolved_relative_to_repo_parent"] = (
                os.path.relpath(chosen, parent_abs).replace("\\", "/"))
        rows.append(entry)

    n_found = sum(1 for r in rows if r["exists_on_disk"])
    n_declared_ok = sum(1 for r in rows if r["declared_exists"])

    # 重写审计留痕：路径/存在性/计数修正，权限字段原样保留
    for src, row in zip(doc.get("sources", []), rows):
        src["root_path_declared_before_fix"] = src.get("root_path")
        src["root_path"] = row["resolved_root_path"] or src.get("root_path")
        src["exists_on_disk"] = row["exists_on_disk"]
        src["realpath"] = row["realpath"]
        if row.get("file_count") is not None:
            src["file_count"] = row["file_count"]
            src["total_bytes"] = row["total_bytes"]
        src["path_audit_round"] = "Round 21-G / RAG-RELEASE-CLOSURE-07"
        src["path_audit_note"] = (
            "路径已按磁盘实况核实修正；运行时加载器不使用本字段"
            "（src/library/authz.py 用 base_dir/root_name 推导），"
            "权限与授权引用未改动。")
    doc["path_audit"] = {
        "fixed_at": datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds"),
        "fixed_by": "Round 21-G Lead",
        "declared_paths_existing_before": n_declared_ok,
        "roots": len(rows),
        "roots_found_on_disk": n_found,
        "coverage_by_literal_path": round(n_declared_ok / len(rows), 4) if rows else None,
        "coverage_by_root_name_semantics": round(n_found / len(rows), 4) if rows else None,
        "runtime_behavior_changed": False,
        "permissions_changed": False,
    }
    io.open(AUTHZ, "w", encoding="utf-8", newline="").write(
        json.dumps(doc, ensure_ascii=False, indent=1))

    audit = {
        "generated_for": "Round 21-G / RAG-RELEASE-CLOSURE-07 (Lead)",
        "authorization_file": "assets/real/authorization.json",
        "verdict": {
            "roots": len(rows),
            "declared_paths_existing_before_fix": n_declared_ok,
            "roots_found_on_disk": n_found,
            "coverage_by_literal_path_before": round(n_declared_ok / len(rows), 4) if rows else None,
            "coverage_by_root_name_semantics": round(n_found / len(rows), 4) if rows else None,
        },
        "runtime_note": "src/library/authz.py:98 用 os.path.join(base_dir, root_name) 推导 root_path，"
                        "不读取 JSON 的 root_path。本次修复只影响审计留痕，运行时行为与权限不变。",
        "roots": rows,
        "security_statement": [
            "未新增任何 root_name",
            "未修改 permission / denied_permission / authorization_ref",
            "未扩大任何目录的读取范围",
            "resolved 路径均来自真实磁盘存在性验证",
        ],
    }
    json.dump(audit, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    print("=== 五个授权根核实 ===")
    print("  修复前按字面路径存在:", n_declared_ok, "/", len(rows))
    print("  按根名称语义存在:", n_found, "/", len(rows))
    for r in rows:
        print("  %-24s exists=%-5s files=%-6s %s" % (
            r["root_name"], r["exists_on_disk"], r.get("file_count"),
            (r["resolved_root_path"] or "")[-46:]))
    print("saved:", OUT)


if __name__ == "__main__":
    main()
