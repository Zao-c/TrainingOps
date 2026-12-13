
# -*- coding: utf-8 -*-
"""D5 独立验收：真实 loopback HTTP + 真实 SQLite 隔离库。

产出 reports/phase-05/delivery01-a-evidence/d5-verify.json。
不写入 assets/real/library.db（只读使用）。
"""
import json, os, sys, tempfile, threading

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from src.contracts import ContractError, FailCode, TrustedContext
from src.persistence import (make_engine, make_session_factory, init_db,
                             seed_synthetic_p01, TrainingRepository)
from src.persistence.models import PublishedTaskRow
from src.persistence.seed import SYN
from src.tools import ToolRuntime, dispatch

C1_TV = SYN["task_version"]
C2_TV, C2_PT = "TV-SYN-C2-001", "PT-SYN-C2-001"
results = {}

def c2_row(version=1):
    return PublishedTaskRow(
        task_version_id=C2_TV, published_task_id=C2_PT, class_id=SYN["class_2"],
        goal="C2 合成任务：轨迹规划基础",
        steps_json=json.dumps([{"step_no": 1, "title": "读取任务书",
                                "detail": "确认工件坐标系"}], ensure_ascii=False),
        material_refs_json=json.dumps(["EV-SYN-C2-001"]), version=version)

def ctx_a():
    return TrustedContext.from_session(SYN["student_a"], "student", SYN["tenant"],
                                       [SYN["class_1"]], "TRC-A", "REQ-A")

def ctx_b():
    return TrustedContext.from_session(SYN["student_b"], "student", SYN["tenant"],
                                       [SYN["class_2"]], "TRC-B", "REQ-B")

# ---------------- 仓库层：失败码对照 ----------------
def repo_case():
    eng = make_engine(); sf = make_session_factory(eng)
    init_db(eng, seed_synthetic_p01)
    with sf() as s:
        s.add(c2_row(1)); s.commit()
    repo = TrainingRepository(sf)

    def code(fn):
        try:
            return {"ok": True, "task_version_id": fn().task_version_id}
        except ContractError as e:
            return {"ok": False, "fail_code": e.fail_code.value}

    cases = {
        "C1_default_path": code(lambda: repo.get_lesson_task(ctx_a())),
        "C2_default_path": code(lambda: repo.get_lesson_task(ctx_b())),
        "C1_explicit_own_published_task_id": code(
            lambda: repo.get_lesson_task(ctx_a(), SYN["published_task"])),
        "C2_explicit_own_published_task_id": code(
            lambda: repo.get_lesson_task(ctx_b(), C2_PT)),
        "C2_access_C1_published_task_id_cross_class": code(
            lambda: repo.get_lesson_task(ctx_b(), SYN["published_task"])),
        "C1_access_C2_published_task_id_cross_class": code(
            lambda: repo.get_lesson_task(ctx_a(), C2_PT)),
        "unknown_published_task_id": code(
            lambda: repo.get_lesson_task(ctx_a(), "PT-DOES-NOT-EXIST")),
        "unpublished_task_version": code(
            lambda: repo.get_lesson_task(ctx_b(), "TV-SYN-OTHER-CLASS")),
    }
    return cases

def empty_table_case():
    eng = make_engine(); sf = make_session_factory(eng)
    init_db(eng, None)
    repo = TrainingRepository(sf)
    try:
        repo.get_lesson_task(ctx_a())
        return {"ok": True}
    except ContractError as e:
        return {"ok": False, "fail_code": e.fail_code.value}

def only_c1_case():
    """只有 C1 发布时 C2 默认路径仍须 403（老语义回归）。"""
    eng = make_engine(); sf = make_session_factory(eng)
    init_db(eng, seed_synthetic_p01)
    repo = TrainingRepository(sf)
    try:
        repo.get_lesson_task(ctx_b())
        return {"ok": True}
    except ContractError as e:
        return {"ok": False, "fail_code": e.fail_code.value}

# ---------------- 工具层：指定 published_task_id 路径 ----------------
def tool_case():
    eng = make_engine(); sf = make_session_factory(eng)
    init_db(eng, seed_synthetic_p01)
    with sf() as s:
        s.add(c2_row(1)); s.commit()
    repo = TrainingRepository(sf)

    class Sink:
        def emit(self, *args, **kw): pass

    out = {}
    for name, ctx, payload in (
        ("tool_C1_default", ctx_a(), {}),
        ("tool_C2_default", ctx_b(), {}),
        ("tool_C1_explicit", ctx_a(), {"published_task_id": SYN["published_task"]}),
        ("tool_C2_explicit", ctx_b(), {"published_task_id": C2_PT}),
        ("tool_C2_cross_class", ctx_b(), {"published_task_id": SYN["published_task"]}),
        ("tool_C1_unknown_id", ctx_a(), {"published_task_id": "PT-NOPE"}),
    ):
        rt = ToolRuntime(ctx=ctx, repo=repo, trace=Sink())
        try:
            data = dispatch(rt, "get_lesson_task", payload, called_by_model=True)
            out[name] = {"ok": True, "task_version_id": data.get("task_version_id")}
        except ContractError as e:
            out[name] = {"ok": False, "fail_code": e.fail_code.value}
    return out

# ---------------- 真实 HTTP：双身份同时通过 ----------------
def http_case():
    import httpx
    from src.api.app import V2Application, make_server

    tmp = tempfile.mkdtemp(prefix="d5-http-")
    app = V2Application(os.path.join(tmp, "biz.db"), os.path.join(tmp, "ckpt.db"),
                        os.path.join(tmp, "trace.jsonl"))
    with app.Session() as s:
        s.add(c2_row(1)); s.commit()
    srv = make_server(app, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True); th.start()
    base_url = "http://127.0.0.1:%d" % srv.server_address[1]
    out = {}
    try:
        with httpx.Client(base_url=base_url, timeout=20) as c:
            for name, tok in (("C1", "demo-student-a"), ("C2", "demo-student-b"),
                              ("teacher_C1", "demo-teacher-1")):
                r = c.get("/api/lesson", headers={"X-Session-Token": tok})
                j = r.json()
                out[name] = {"http": r.status_code, "ok": j.get("ok"),
                             "fail_code": j.get("fail_code"),
                             "task_version_id": (j.get("data") or {}).get("task_version_id")}
            r = c.get("/api/lesson")
            out["no_token"] = {"http": r.status_code, "fail_code": r.json().get("fail_code")}
            r = c.get("/api/lesson", headers={"X-Session-Token": "bogus-token"})
            out["bad_token"] = {"http": r.status_code, "fail_code": r.json().get("fail_code")}
    finally:
        srv.shutdown(); srv.server_close(); th.join(timeout=5)
    return out

results["repository_layer"] = repo_case()
results["only_c1_published_C2_default"] = only_c1_case()
results["empty_published_tasks_table"] = empty_table_case()
results["tool_layer"] = tool_case()
results["http_layer"] = http_case()

logdir = os.path.join(ROOT, "reports", "phase-05", "delivery01-a-evidence")
os.makedirs(logdir, exist_ok=True)
path = os.path.join(logdir, "d5-verify.json")
with open(path, "w", encoding="utf-8") as f:
    json.dump(results, f, ensure_ascii=False, indent=2)
sys.stdout.buffer.write((json.dumps(results, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
sys.stdout.buffer.write(("WROTE " + path + "\n").encode("utf-8"))
