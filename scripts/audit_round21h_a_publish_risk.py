# -*- coding: utf-8 -*-
"""Round 21-H / Agent A: get_lesson_task 全局解析顺序风险验证（隔离副本，不碰生产库）。"""
from __future__ import annotations
import io, json, shutil, sqlite3, sys, tempfile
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

SRC = ROOT / "assets" / "real" / "library.db"
tmpdir = Path(tempfile.mkdtemp(prefix="r21h_a_iso_"))
TMP = tmpdir / "library.db"
shutil.copy2(SRC, TMP)
p("隔离副本:", TMP, TMP.stat().st_size, "bytes  (生产库未改动)")

def mkctx(uid, cid, role="student"):
    return TrustedContext.from_session(user_id=uid, role=role, tenant_id="TEN-SYN",
                                       class_scope_ids=[cid], trace_id="T", request_id="R")

def engine_for(path):
    e = create_engine("sqlite:///%s" % Path(path).as_posix(), future=True)
    return e, sessionmaker(bind=e, future=True)

out = {"isolated_copy": str(TMP), "scenarios": []}

def run_scenario(name, setup_sql, note):
    shutil.copy2(SRC, TMP)
    c = sqlite3.connect(str(TMP))
    c.row_factory = sqlite3.Row
    for stmt in setup_sql:
        c.execute(stmt)
    c.commit()
    rows = [dict(r) for r in c.execute(
        "select task_version_id, published_task_id, class_id, version from published_tasks order by id")]
    c.close()
    e, SF = engine_for(TMP)
    repo = TrainingRepository(SF)
    p("\n--- 场景: %s ---" % name)
    p("   说明:", note)
    p("   published_tasks 现状:", jd(rows))
    res = []
    for uid, cid in (("U-SYN-A", "C1-SYN"), ("U-SYN-B", "C2-SYN")):
        for ptid in (None,):
            try:
                r = repo.get_lesson_task(mkctx(uid, cid), ptid)
                p("   %s(%s) get_lesson_task(None) => OK task_version=%s" % (uid, cid, r.task_version_id))
                res.append({"caller": "%s/%s" % (uid, cid), "published_task_id": ptid,
                            "result": "OK", "task_version_id": r.task_version_id})
            except ContractError as ex:
                p("   %s(%s) get_lesson_task(None) => %s : %s" % (uid, cid, ex.fail_code.value, ex.message))
                res.append({"caller": "%s/%s" % (uid, cid), "published_task_id": ptid,
                            "result": "ContractError", "code": ex.fail_code.value, "message": ex.message})
    e.dispose()
    out["scenarios"].append({"name": name, "note": note, "published_tasks": rows, "calls": res})

# 基线
run_scenario("基线（仅 C1 有任务）", [], "当前生产状态")

# 场景1：C2 发布 version=1
run_scenario("C2 发布 version=1",
    ["insert into published_tasks(task_version_id,published_task_id,class_id,goal,steps_json,material_refs_json,version) "
     "values('TV-C2-001','PT-C2-001','C2-SYN','C2 任务','[]','[]',1)"],
    "C2 合法发布，version 与 C1 相同")

# 场景2：C2 发布 version=2
run_scenario("C2 发布 version=2",
    ["insert into published_tasks(task_version_id,published_task_id,class_id,goal,steps_json,material_refs_json,version) "
     "values('TV-C2-001','PT-C2-001','C2-SYN','C2 任务','[]','[]',2)"],
    "C2 合法发布，但 version 高于 C1 -> 检验是否影响 C1")

e, SF = engine_for(TMP)
e.dispose()
Path(ROOT / "reports" / "phase-05").mkdir(parents=True, exist_ok=True)
(ROOT / "reports" / "phase-05" / "round21h-a-publish-order-risk.json").write_text(
    json.dumps(out, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
p("\n[写盘] reports/phase-05/round21h-a-publish-order-risk.json")
shutil.rmtree(tmpdir, ignore_errors=True)
p("临时副本已清理；生产库 assets/real/library.db 未被修改")
p("DONE")
