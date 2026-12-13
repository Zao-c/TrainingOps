# -*- coding: utf-8 -*-
"""Round 21-H / Agent A: 运行时行为实证（只读，真实调用生产代码）。"""
from __future__ import annotations
import io, json, sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
OUT = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace", line_buffering=True)
def p(*a): print(*a, file=OUT)
def jd(o): return json.dumps(o, ensure_ascii=False, indent=2, default=str)

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from src.contracts import TrustedContext, ContractError
from src.persistence.repository import TrainingRepository
from src.api.app import DEMO_SESSIONS

DB = ROOT / "assets" / "real" / "library.db"
engine = create_engine("sqlite:///%s" % DB.as_posix(), future=True)
SF = sessionmaker(bind=engine, future=True)
repo = TrainingRepository(SF)

out = {}

p("=" * 78)
p("[A] DEMO_SESSIONS 真实内容（src/api/app.py:53-73）")
for tok, s in DEMO_SESSIONS.items():
    p("   %-16s -> %s" % (tok, jd(s)))
out["demo_sessions"] = DEMO_SESSIONS

p("\n[B] demo-student-b 的 task_version_id 在 published_tasks 中是否存在")
import sqlite3
conn = sqlite3.connect("file:%s?mode=ro" % DB.as_posix(), uri=True)
conn.row_factory = sqlite3.Row
for tok in ("demo-student-a", "demo-student-b", "demo-teacher-1", "demo-admin-1"):
    tv = DEMO_SESSIONS[tok]["task_version_id"]
    row = conn.execute("select published_task_id, class_id from published_tasks where task_version_id=?", (tv,)).fetchone()
    p("   %-16s task_version_id=%-20s -> %s" % (
        tok, tv,
        ("PT=%s class=%s" % (row["published_task_id"], row["class_id"])) if row else "*** published_tasks 中不存在 ***"))
    out.setdefault("demo_task_version_check", {})[tok] = {
        "task_version_id": tv,
        "exists_in_published_tasks": row is not None,
        "resolved": dict(row) if row else None,
    }

p("\n[C] 真实调用 repo.get_lesson_task(ctx) —— C1 / C2 各自结果")
def mkctx(uid, cid, role):
    return TrustedContext.from_session(user_id=uid, role=role, tenant_id="TEN-SYN",
                                       class_scope_ids=[cid], trace_id="TRACE-A", request_id="REQ-A")
cases = [("U-SYN-A", "C1-SYN", "student", None),
         ("U-SYN-B", "C2-SYN", "student", None),
         ("U-SYN-B", "C2-SYN", "student", "PT-SYN-001"),
         ("U-SYN-A", "C1-SYN", "student", "PT-SYN-001")]
for uid, cid, role, ptid in cases:
    ctx = mkctx(uid, cid, role)
    label = "%s / %s / published_task_id=%s" % (uid, cid, ptid)
    try:
        r = repo.get_lesson_task(ctx, ptid)
        p("   %-52s => OK task_version_id=%s goal=%s" % (label, r.task_version_id, r.goal))
        out.setdefault("get_lesson_task", []).append(
            {"case": label, "result": "OK", "task_version_id": r.task_version_id, "goal": r.goal})
    except ContractError as e:
        p("   %-52s => %s : %s" % (label, e.fail_code.value, e.message))
        out.setdefault("get_lesson_task", []).append(
            {"case": label, "result": "ContractError",
             "code": e.fail_code.value, "message": e.message})

p("\n[D] 真实调用 repo.search_lesson_materials —— 跨班 task_version 拒绝验证")
for uid, cid, tv in [("U-SYN-A", "C1-SYN", "TV-SYN-001"),
                     ("U-SYN-B", "C2-SYN", "TV-SYN-001"),
                     ("U-SYN-B", "C2-SYN", "TV-SYN-OTHER-CLASS")]:
    ctx = mkctx(uid, cid, "student")
    label = "%s / %s / task_version=%s" % (uid, cid, tv)
    try:
        r = repo.search_lesson_materials(ctx, tv, "轨迹", 5)
        p("   %-50s => OK evidences=%d" % (label, len(r.evidences)))
        out.setdefault("search_materials", []).append(
            {"case": label, "result": "OK", "evidences": [e.evidence_id for e in r.evidences]})
    except ContractError as e:
        p("   %-50s => %s : %s" % (label, e.fail_code.value, e.message))
        out.setdefault("search_materials", []).append(
            {"case": label, "result": "ContractError",
             "code": e.fail_code.value, "message": e.message})

p("\n[E] C2-SYN 是否存在任何可用（已发布）任务 —— 全库穷举")
SQL = """
select 'published_tasks' as src, count(*) as n from published_tasks where class_id='C2-SYN'
union all
select 'training_runs', count(*) from training_runs where class_id='C2-SYN'
union all
select 'enrollments', count(*) from enrollments where class_id='C2-SYN'
union all
select 'course_grants', count(*) from course_grants where class_id='C2-SYN'
union all
select 'material_grants', count(*) from material_grants where class_id='C2-SYN'
"""
p("    SQL:", SQL.strip())
rows = [dict(r) for r in conn.execute(SQL)]
for r in rows: p("   ", jd(r))
out["c2_availability"] = {"sql": SQL.strip(), "rows": rows}

engine.dispose()
Path(ROOT / "reports" / "phase-05").mkdir(parents=True, exist_ok=True)
(ROOT / "reports" / "phase-05" / "round21h-a-runtime-evidence.json").write_text(
    json.dumps(out, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
p("\n[写盘] reports/phase-05/round21h-a-runtime-evidence.json")
p("DONE")
