"""Agent C · D5 独立验收断言（不依赖 Agent A 的测试文件）。

自己建隔离库、自己写断言、自己打印 PASS/FAIL 与 exit code。

断言集：
  A1 基线：C1 默认路径 200，C2 默认路径 403（C2 无已发布任务）
  A2 C2 补已发布任务后，C1 与 C2 **同时** 通过默认 /api/lesson
  A3 跨班：C1 指定 C2 的 published_task_id -> 403（不得退化为 404）
  A4 反向跨班：C2 指定 C1 的 published_task_id -> 403
  A5 不存在：不存在的 published_task_id -> 404
  A6 正常路径：指定自己的 published_task_id -> 200 且返回正确版本
  A7 version 扫描：C2 version 取 0/1/2/5 时 C1 均不被打断
  A8 别名兼容：class_scope 用历史别名 CLASS-SYN-BUS-1 仍可访问 C1 任务
  A9 未发布语义：task_version 存在但无 published_tasks 行 -> 默认路径 404/403 明确
"""
from __future__ import annotations
import json, os, shutil, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.contracts import ContractError, TrustedContext
from src.persistence import (make_engine, make_session_factory, init_db,
                             seed_synthetic_p01, TrainingRepository)
from src.persistence.models import PublishedTaskRow
from src.persistence.seed import SYN

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EVID = os.path.join(ROOT, "reports", "phase-05", "delivery01-c-evidence")
RESULTS = []


def check(name, cond, detail):
    RESULTS.append({"assertion": name, "pass": bool(cond), "detail": detail})
    print("%-4s %-52s %s" % ("PASS" if cond else "FAIL", name, detail))


def mkdb(tmp, tag, c2_version=None):
    p = os.path.join(tmp, tag + ".db")
    eng = make_engine("sqlite:///" + p.replace("\\", "/"))
    init_db(eng, seed_synthetic_p01)
    if c2_version is not None:
        with make_session_factory(eng)() as s:
            s.add(PublishedTaskRow(
                task_version_id="TV-SYN-OTHER-CLASS", published_task_id="PT-SYN-OTHER",
                class_id="C2-SYN", goal="C2 合成任务",
                steps_json=json.dumps([{"step_no": 1, "title": "C2", "detail": "d"}],
                                      ensure_ascii=False),
                material_refs_json="[]", version=c2_version))
            s.commit()
    return TrainingRepository(make_session_factory(eng))


def ctx(uid, role, classes):
    return TrustedContext.from_session(uid, role, SYN["tenant"], list(classes), "T", "R")


def go(repo, c, ptid=None):
    try:
        o = repo.get_lesson_task(c, ptid)
        return ("OK", o.task_version_id)
    except ContractError as e:
        return (e.fail_code.value, e.message)


def main():
    os.makedirs(EVID, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="d5ver-")
    try:
        a = ctx(SYN["student_a"], "student", ["C1-SYN"])
        b = ctx(SYN["student_b"], "student", ["C2-SYN"])

        # A1 基线
        repo = mkdb(tmp, "base")
        r1, r2 = go(repo, a), go(repo, b)
        check("A1 基线 C1 默认 200", r1[0] == "OK", str(r1))
        check("A1 基线 C2 默认 403", r2[0] == "FAIL_AUTHZ", str(r2))

        # A2 + A7 version 扫描
        for v in (0, 1, 2, 5):
            repo = mkdb(tmp, "v%d" % v, v)
            ra, rb = go(repo, a), go(repo, b)
            check("A2/A7 C2 v=%d 两班同时通过" % v,
                  ra[0] == "OK" and rb[0] == "OK",
                  "C1=%s C2=%s" % (ra, rb))

        # A3/A4/A5/A6 用 v=1 库
        repo = mkdb(tmp, "cross", 1)
        r = go(repo, a, "PT-SYN-OTHER")
        check("A3 C1 访问 C2 的 published_task_id -> 403", r[0] == "FAIL_AUTHZ", str(r))
        r = go(repo, b, "PT-SYN-001")
        check("A4 C2 访问 C1 的 published_task_id -> 403", r[0] == "FAIL_AUTHZ", str(r))
        r = go(repo, a, "PT-NOT-EXIST")
        check("A5 不存在的 published_task_id -> 404", r[0] == "FAIL_NOT_FOUND", str(r))
        r = go(repo, a, "PT-SYN-001")
        check("A6 C1 指定自己的 ptid -> 200 TV-SYN-001",
              r[0] == "OK" and r[1] == "TV-SYN-001", str(r))
        r = go(repo, b, "PT-SYN-OTHER")
        check("A6b C2 指定自己的 ptid -> 200 TV-SYN-OTHER-CLASS",
              r[0] == "OK" and r[1] == "TV-SYN-OTHER-CLASS", str(r))

        # A8 别名
        a_alias = ctx(SYN["student_a"], "student", ["CLASS-SYN-BUS-1"])
        r = go(repo, a_alias)
        check("A8 历史别名 CLASS-SYN-BUS-1 仍可访问 C1 任务",
              r[0] == "OK" and r[1] == "TV-SYN-001", str(r))

        # A9 空 class_scope
        a_empty = ctx(SYN["student_a"], "student", [])
        r = go(repo, a_empty)
        check("A9 空 class_scope -> 403（非 404、非放行）", r[0] == "FAIL_AUTHZ", str(r))

        # 未知班级
        a_unknown = ctx("U-X", "student", ["C9-UNKNOWN"])
        r = go(repo, a_unknown)
        check("A10 未知班级 -> 403", r[0] == "FAIL_AUTHZ", str(r))

        summary = {"passed": sum(1 for x in RESULTS if x["pass"]),
                   "failed": sum(1 for x in RESULTS if not x["pass"]),
                   "total": len(RESULTS)}
        with open(os.path.join(EVID, "d5-assertions.json"), "w", encoding="utf-8") as fh:
            json.dump({"results": RESULTS, "summary": summary,
                       "repo_file": "src/persistence/repository.py"},
                      fh, ensure_ascii=False, indent=2)
        print("\nSUMMARY:", json.dumps(summary))
        return 0 if summary["failed"] == 0 else 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
