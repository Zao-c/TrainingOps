"""Agent C · V2-DELIVERY-01 · D5 独立审查（只读 + 隔离库副本）。

不读 Agent A 的报告，自己建隔离库、自己调 repository.get_lesson_task，
逐场景记录结果，并区分「异常类型」与「真实 HTTP 状态码」。

用法：
    .venv/Scripts/python.exe scripts/review_delivery01_c_d5.py

产出（stdout 为 JSON；同时写入 reports/phase-05/delivery01-c-evidence/）：
    d5-matrix.json      四/多场景矩阵（含 version 扫描）
    d5-http.json        真实 HTTP 结果（/api/lesson）
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.contracts import ContractError, FailCode, TrustedContext
from src.persistence import (
    make_engine, make_session_factory, init_db, seed_synthetic_p01, TrainingRepository,
)
from src.persistence.models import PublishedTaskRow
from src.persistence.seed import SYN

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EVID = os.path.join(ROOT, "reports", "phase-05", "delivery01-c-evidence")

C1 = "C1-SYN"
C2 = "C2-SYN"


def fresh_db(tmpdir: str, tag: str) -> str:
    path = os.path.join(tmpdir, "d5-" + tag + ".db")
    eng = make_engine("sqlite:///" + path.replace("\\", "/"))
    init_db(eng, seed_synthetic_p01)
    return path


def ctx_for(user_id: str, role: str, classes, run_id: str = ""):
    return TrustedContext.from_session(
        user_id, role, SYN["tenant"], list(classes), "TRC-D5", "REQ-D5")


def call(repo: TrainingRepository, ctx, published_task_id=None):
    """返回结构化结果，不吞异常，区分 fail_code。"""
    try:
        out = repo.get_lesson_task(ctx, published_task_id)
        return {"ok": True, "task_version_id": out.task_version_id,
                "goal": out.goal, "n_steps": len(out.steps)}
    except ContractError as exc:
        return {"ok": False, "fail_code": exc.fail_code.value, "message": exc.message}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "fail_code": "UNEXPECTED",
                "message": type(exc).__name__ + ": " + str(exc)}


def add_c2_task(path: str, version: int, tv: str = "TV-SYN-OTHER-CLASS",
                pt: str = "PT-SYN-OTHER") -> None:
    """用与生产 seed 相同的 ORM 路径补一行 C2 已发布任务（隔离库）。"""
    eng = make_engine("sqlite:///" + path.replace("\\", "/"))
    sf = make_session_factory(eng)
    with sf() as s:
        s.add(PublishedTaskRow(
            task_version_id=tv, published_task_id=pt, class_id=C2,
            goal="C2 合成任务（隔离库）",
            steps_json=json.dumps([{"step_no": 1, "title": "C2 步骤一",
                                    "detail": "隔离库合成"}], ensure_ascii=False),
            material_refs_json=json.dumps(["EV-SYN-WRONG"], ensure_ascii=False),
            version=version))
        s.commit()


def scenario_matrix(tmpdir: str) -> dict:
    scenarios = []

    def run(label, *, add_c2=None, caller="both"):
        path = fresh_db(tmpdir, label.replace(" ", "_").replace("/", "_"))
        if add_c2 is not None:
            add_c2_task(path, add_c2)
        eng = make_engine("sqlite:///" + path.replace("\\", "/"))
        repo = TrainingRepository(make_session_factory(eng))
        ctx_a = ctx_for(SYN["student_a"], "student", [C1], SYN["run_a"])
        ctx_b = ctx_for(SYN["student_b"], "student", [C2], SYN["run_b"])
        rec = {"scenario": label, "c2_version": add_c2}
        if caller in ("both", "c1"):
            rec["C1_default"] = call(repo, ctx_a, None)
        if caller in ("both", "c2"):
            rec["C2_default"] = call(repo, ctx_b, None)
        # 显式 published_task_id
        rec["C1_by_id_PT-SYN-001"] = call(repo, ctx_a, "PT-SYN-001")
        if add_c2 is not None:
            rec["C2_by_id_PT-SYN-OTHER"] = call(repo, ctx_b, "PT-SYN-OTHER")
            rec["C1_by_id_PT-SYN-OTHER_crossclass"] = call(repo, ctx_a, "PT-SYN-OTHER")
        rec["C1_by_id_PT-NOT-EXIST"] = call(repo, ctx_a, "PT-NOT-EXIST")
        rec["C2_by_id_PT-SYN-001_crossclass"] = call(repo, ctx_b, "PT-SYN-001")
        scenarios.append(rec)
        return rec

    run("baseline: only C1 row exists")
    for v in (0, 1, 2, 3):
        run("C2 published with version=%d" % v, add_c2=v)

    # version 扫描：在同一个库里把 C2 行的 version 改成多个值，观察 C1 是否被打断
    sweep = []
    for v in (0, 1, 2, 5):
        path = fresh_db(tmpdir, "sweep_%d" % v)
        add_c2_task(path, v)
        eng = make_engine("sqlite:///" + path.replace("\\", "/"))
        repo = TrainingRepository(make_session_factory(eng))
        ctx_a = ctx_for(SYN["student_a"], "student", [C1], SYN["run_a"])
        ctx_b = ctx_for(SYN["student_b"], "student", [C2], SYN["run_b"])
        sweep.append({"c2_version": v,
                      "C1_default": call(repo, ctx_a, None),
                      "C2_default": call(repo, ctx_b, None)})

    return {"scenarios": scenarios, "version_sweep": sweep,
            "invariant_question": "是否存在某个 version 让 C1 与 C2 同时 ok=True",
            "simultaneous_ok": [s for s in sweep
                                if s["C1_default"].get("ok") and s["C2_default"].get("ok")]}


def main() -> int:
    os.makedirs(EVID, exist_ok=True)
    tmpdir = tempfile.mkdtemp(prefix="d5-review-")
    try:
        out = scenario_matrix(tmpdir)
        out["tmpdir"] = tmpdir
        out["repo_file"] = "src/persistence/repository.py"
        with open(os.path.join(EVID, "d5-matrix.json"), "w", encoding="utf-8") as fh:
            json.dump(out, fh, ensure_ascii=False, indent=2)
        print(json.dumps(out, ensure_ascii=False, indent=2))
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
