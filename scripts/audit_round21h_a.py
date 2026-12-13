# -*- coding: utf-8 -*-
"""Round 21-H / Agent A: identity & task-publish audit (READ ONLY).

取证脚本：只读访问 assets/real/library.db + 真实调用 src.authz.resolve_material_scope。
不修改任何生产代码、不写入业务库。
"""
from __future__ import annotations
import io, json, os, sqlite3, sys, traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
OUT = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace", line_buffering=True)

DB = ROOT / "assets" / "real" / "library.db"
REPORT_DIR = ROOT / "reports" / "phase-05"
JSON_OUT = REPORT_DIR / "round21h-a-scope-resolution.json"

def p(*a):
    print(*a, file=OUT)

def jdump(o):
    return json.dumps(o, ensure_ascii=False, indent=2, default=str)

result = {"meta": {}, "sql_evidence": {}, "scopes": {}, "identity_chain": {}, "dangling": {}}

p("=" * 78)
p("Round 21-H / Agent A - 业务身份与任务发布审计（只读）")
p("=" * 78)
p("DB:", DB, "exists=", DB.exists(), "bytes=", DB.stat().st_size)

conn = sqlite3.connect("file:%s?mode=ro" % DB.as_posix(), uri=True)
conn.row_factory = sqlite3.Row
cur = conn.cursor()

# ---------- 1. schema ----------
p("\n[1] 表结构 DDL")
ddl = {}
for t in ["published_tasks", "enrollments", "course_grants", "material_grants",
          "material_shares", "material_refs", "training_runs", "classes"]:
    row = cur.execute("select sql from sqlite_master where type='table' and name=?", (t,)).fetchone()
    ddl[t] = row["sql"] if row else None
    p("  -", t, "=>", "MISSING" if row is None else "OK")
result["sql_evidence"]["ddl"] = ddl

p("\n  classes 表是否存在:", "存在" if ddl["classes"] else "不存在（班级无独立实体表，class_id 仅作为字符串外键出现在各业务表）")

# 外键约束
p("\n  外键约束（PRAGMA foreign_key_list）:")
fk = {}
for t in ["published_tasks", "enrollments", "course_grants", "material_grants",
          "material_shares", "material_refs", "training_runs"]:
    rows = [dict(r) for r in cur.execute("pragma foreign_key_list('%s')" % t)]
    fk[t] = rows
    p("   ", t, "=>", rows if rows else "无外键约束")
result["sql_evidence"]["foreign_keys"] = fk

p("\n  索引（published_tasks）:")
idx = [dict(r) for r in cur.execute("pragma index_list('published_tasks')")]
p("   ", jdump(idx))
result["sql_evidence"]["published_tasks_indexes"] = idx

p("\n  唯一约束验证 UNIQUE(task_version_id):")
uc = [dict(r) for r in cur.execute("pragma index_list('published_tasks')") if r["unique"]]
for i in uc:
    cols = [dict(x)["name"] for x in cur.execute("pragma index_info('%s')" % i["name"])]
    p("    unique index", i["name"], "cols=", cols)
result["sql_evidence"]["unique_constraints"] = [
    {"index": i["name"], "cols": [dict(x)["name"] for x in cur.execute("pragma index_info('%s')" % i["name"])]}
    for i in uc]

# ---------- 2. published_tasks 全部行 ----------
p("\n[2] published_tasks 全表（真实行）")
SQL_PT = "select id, task_version_id, published_task_id, class_id, goal, steps_json, material_refs_json, version from published_tasks order by id"
pt_rows = [dict(r) for r in cur.execute(SQL_PT)]
for r in pt_rows:
    p("   ", jdump(r))
result["sql_evidence"]["published_tasks_all"] = {"sql": SQL_PT, "rows": pt_rows}
p("\n   总行数 =", len(pt_rows))

pt_class = {}
for r in pt_rows:
    pt_class.setdefault(r["class_id"], []).append(r["task_version_id"])
p("   按 class_id 分组:", jdump(pt_class))
result["publish_status"] = {
    "total_rows": len(pt_rows),
    "by_class": pt_class,
    "C1-SYN": pt_class.get("C1-SYN", []),
    "C2-SYN": pt_class.get("C2-SYN", []),
    "C2_present": "C2-SYN" in pt_class,
}

# ---------- 3. task_version <-> class ----------
p("\n[3] task_version 与 class_id 的真实关联")
SQL_TV = ("select task_version_id, published_task_id, class_id, version from published_tasks "
          "where task_version_id in ('TV-SYN-001','TV-SYN-OTHER-CLASS') order by id")
tv_rows = [dict(r) for r in cur.execute(SQL_TV)]
p("    SQL:", SQL_TV)
for r in tv_rows:
    p("   ", jdump(r))
result["sql_evidence"]["task_version_class"] = {"sql": SQL_TV, "rows": tv_rows}
for tv in ("TV-SYN-001", "TV-SYN-OTHER-CLASS"):
    hit = [r for r in tv_rows if r["task_version_id"] == tv]
    p("    %s => %s" % (tv, ("class_id=" + hit[0]["class_id"]) if hit else "published_tasks 中不存在"))

# ---------- 3b. training_runs 悬空外键 ----------
p("\n[3b] training_runs 引用完整性（悬空外键检测）")
SQL_RUNS = "select training_run_id, user_id, class_id, published_task_id, task_version_id, status from training_runs order by id"
runs = [dict(r) for r in cur.execute(SQL_RUNS)]
p("    SQL:", SQL_RUNS)
for r in runs:
    p("   ", jdump(r))

SQL_DANGLE = """
select tr.training_run_id, tr.user_id, tr.class_id,
       tr.published_task_id, tr.task_version_id,
       pt.published_task_id as resolved_published_task_id,
       pt.task_version_id  as resolved_task_version_id,
       pt.class_id         as resolved_class_id,
       case when pt.id is null then 'DANGLING' else 'OK' end as integrity
from training_runs tr
left join published_tasks pt on pt.published_task_id = tr.published_task_id
                             and pt.task_version_id  = tr.task_version_id
order by tr.id
"""
dang = [dict(r) for r in cur.execute(SQL_DANGLE)]
p("\n    SQL(悬空检测):", SQL_DANGLE.strip())
for r in dang:
    p("   ", jdump(r))
result["sql_evidence"]["training_runs_integrity"] = {"sql": SQL_DANGLE.strip(), "rows": dang}
result["dangling"] = {
    "TR-SYN-B": next((r for r in dang if r["training_run_id"] == "TR-SYN-B"), None),
    "PT-SYN-OTHER exists": bool(cur.execute(
        "select 1 from published_tasks where published_task_id='PT-SYN-OTHER'").fetchone()),
    "TV-SYN-OTHER-CLASS exists": bool(cur.execute(
        "select 1 from published_tasks where task_version_id='TV-SYN-OTHER-CLASS'").fetchone()),
}

# 孤立 material_refs
SQL_ORPHAN = """
select mr.evidence_id, mr.task_version_id, mr.authorized,
       case when pt.id is null then 'ORPHAN(task_version 未发布)' else 'OK' end as ref_status
from material_refs mr
left join published_tasks pt on pt.task_version_id = mr.task_version_id
order by mr.id
"""
orph = [dict(r) for r in cur.execute(SQL_ORPHAN)]
p("\n    material_refs 孤立检测:", SQL_ORPHAN.strip())
for r in orph:
    p("   ", jdump(r))
result["sql_evidence"]["material_refs_orphan"] = {"sql": SQL_ORPHAN.strip(), "rows": orph}

# ---------- 4. 身份 -> 授权链 ----------
p("\n[4] 身份 -> 资料授权数据链")
SQL_ENR = "select user_id, class_id, role, tenant_id from enrollments order by id"
enr = [dict(r) for r in cur.execute(SQL_ENR)]
p("    enrollments:", SQL_ENR)
for r in enr:
    p("   ", jdump(r))
result["sql_evidence"]["enrollments"] = {"sql": SQL_ENR, "rows": enr}

SQL_CG = "select class_id, course_code, grant_id, operation_id, granted_by from course_grants order by id"
cg = [dict(r) for r in cur.execute(SQL_CG)]
p("\n    course_grants:", SQL_CG)
for r in cg:
    p("   ", jdump(r))
result["sql_evidence"]["course_grants"] = {"sql": SQL_CG, "rows": cg}

SQL_MG = "select class_id, doc_id, course_code, grant_id, operation_id from material_grants order by id"
mg = [dict(r) for r in cur.execute(SQL_MG)]
p("\n    material_grants:", SQL_MG)
for r in mg:
    p("   ", jdump(r))
result["sql_evidence"]["material_grants"] = {"sql": SQL_MG, "rows": mg}

SQL_MS = "select doc_id, scope, share_id, operation_id from material_shares order by id"
ms = [dict(r) for r in cur.execute(SQL_MS)]
p("\n    material_shares:", SQL_MS)
for r in ms:
    p("   ", jdump(r))
result["sql_evidence"]["material_shares"] = {"sql": SQL_MS, "rows": ms}

# ---------- 5. 真实调用 resolve_material_scope ----------
p("\n[5] 真实调用 src.authz.resolve_material_scope(session, ctx)")
scopes = {}
try:
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from src.contracts import TrustedContext
    from src.authz import resolve_material_scope, MATERIAL_SCOPE_CONTRACT_VERSION

    engine = create_engine("sqlite:///%s" % DB.as_posix(), future=True)
    SF = sessionmaker(bind=engine, future=True)
    p("    导入成功; contract_version =", MATERIAL_SCOPE_CONTRACT_VERSION)

    cases = [
        ("U-SYN-A", "C1-SYN", "student", "demo-student-a"),
        ("U-SYN-B", "C2-SYN", "student", "demo-student-b"),
        ("U-SYN-T1", "C1-SYN", "teacher", "demo-teacher-1"),
    ]
    for uid, cid, role, token in cases:
        ctx = TrustedContext.from_session(
            user_id=uid, role=role, tenant_id="TEN-SYN",
            class_scope_ids=[cid], trace_id="TRACE-AUDIT-A", request_id="REQ-AUDIT-A")
        with SF() as s:
            sc = resolve_material_scope(s, ctx)
        d = sc.to_dict()
        d["_caller"] = {"user_id": uid, "class_scope_ids": [cid], "role": role, "demo_token": token}
        d["_admitted_samples"] = {
            "doc_4c9041c572140bdc": sc.admits_doc("doc_4c9041c572140bdc", "ROB-OP"),
            "doc_df530d4ea4f229c3": sc.admits_doc("doc_df530d4ea4f229c3", "ELEC"),
            "doc_public_sample_001": sc.admits_doc("doc_public_sample_001", None),
        }
        scopes[cid] = d
        p("    %s (%s, %s):" % (cid, uid, role))
        p("      ", jdump(d))

    # 反证：空 scope / 无 class
    ctx_empty = TrustedContext.from_session(
        user_id="U-SYN-X", role="student", tenant_id="TEN-SYN",
        class_scope_ids=[], trace_id="T", request_id="R")
    with SF() as s:
        se = resolve_material_scope(s, ctx_empty)
    scopes["__empty_class_scope__"] = se.to_dict()
    p("    空 class_scope_ids 反证:", jdump(se.to_dict()))

    engine.dispose()
except Exception:
    p("    调用失败:")
    p(traceback.format_exc())
    result["scope_call_error"] = traceback.format_exc()

result["scopes"] = scopes

# 证据：C1/C2 的 course_grants / material_grants 直查
p("\n[5b] 逐班授权直查（与 scope 对照）")
for cid in ("C1-SYN", "C2-SYN"):
    cc = [r["course_code"] for r in cur.execute(
        "select course_code from course_grants where class_id=? order by id", (cid,))]
    dd = [r["doc_id"] for r in cur.execute(
        "select doc_id from material_grants where class_id=? order by id", (cid,))]
    p("    %s course_codes=%s doc_ids=%s" % (cid, cc, dd))
    result["identity_chain"][cid] = {"course_codes": cc, "doc_ids": dd}

sh = [r["doc_id"] for r in cur.execute("select doc_id from material_shares where scope='all_classes' order by id")]
p("    all_classes shared_doc_ids =", sh)
result["identity_chain"]["shared_doc_ids_all_classes"] = sh

# ---------- 6. 结论 ----------
p("\n[6] 结论摘要")
c1 = scopes.get("C1-SYN", {})
c2 = scopes.get("C2-SYN", {})
concl = {
    "published_tasks_total": len(pt_rows),
    "C1-SYN_published": result["publish_status"]["C1-SYN"],
    "C2-SYN_published": result["publish_status"]["C2-SYN"],
    "C2_missing_task": not result["publish_status"]["C2_present"],
    "C1_scope_empty": c1.get("empty"),
    "C2_scope_empty": c2.get("empty"),
    "C1_course_codes": c1.get("course_codes"),
    "C2_course_codes": c2.get("course_codes"),
    "C1_doc_ids": c1.get("doc_ids"),
    "C2_doc_ids": c2.get("doc_ids"),
    "shared_doc_ids": c1.get("shared_doc_ids"),
    "TR_SYN_B_dangling": (result["dangling"]["TR-SYN-B"] or {}).get("integrity") == "DANGLING",
}
result["conclusions"] = concl
p("   ", jdump(concl))

REPORT_DIR.mkdir(parents=True, exist_ok=True)
JSON_OUT.write_text(jdump(result), encoding="utf-8")
p("\n[写盘]", JSON_OUT, JSON_OUT.stat().st_size, "bytes")
p("DONE")
