# -*- coding: utf-8 -*-
"""V2-D05 / Agent C：真实认证模式黑盒 HTTP E2E（业务全链路，可跑子集）。

链路：管理员/教师 A/B 登录 -> C1/C2 隔离 -> 发布 -> 领取 -> AI 检索 ->
进度 -> 提交 -> 批量核验 -> 学生查看本人记录 -> 账号禁用与会话撤销 ->
服务重启数据保持。真实 loopback HTTP（V2Application + make_server），
real 模式，合成账号，口令每次随机生成。
"""
from __future__ import annotations
import http.client, json, os, shutil, sys, tempfile, threading, time, traceback
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
os.environ["V2_AUTH_MODE"] = "real"
os.environ.pop("V2_ENV", None)
os.environ["V2_ALLOW_TEST_IDENTITY_SEED"] = "1"

from src.api.app import V2Application, make_server
from src.auth import passwords as PW
from src.auth.models import UserRow
from src.auth.service import AuthService, iso
from src.persistence import init_db, make_engine, make_session_factory, seed_synthetic_p01
from src.persistence.models import EnrollmentRow

OUT = ROOT / "reports" / "d05"
OUT.mkdir(parents=True, exist_ok=True)
# 每次运行清空本脚本的证据文件，避免与上一轮残留行混淆。
(OUT / "e2e_business_evidence.jsonl").write_text("", encoding="utf-8")
PASSWORD = "Syn-D05-Biz-" + os.urandom(6).hex()
RESULTS = []


def log(msg):
    print("[%s] %s" % (datetime.now(timezone.utc).isoformat(), msg), flush=True)


def rec(step, ok, detail, snap=None):
    e = {"step": step, "ok": bool(ok), "detail": detail,
         "ts": datetime.now(timezone.utc).isoformat()}
    if snap is not None:
        e["response"] = snap
    RESULTS.append(e)
    with (OUT / "e2e_business_evidence.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(e, ensure_ascii=False) + "\n")
    log("STEP %-44s %s | %s" % (step, "OK" if ok else "FAIL", str(detail)[:170]))
    return ok


def req(conn, method, path, body=None, token=None):
    h = {"Content-Type": "application/json"}
    if token:
        h["X-Session-Token"] = token
    payload = None if body is None else (json.dumps(body).encode() if not isinstance(body, bytes) else body)
    conn.request(method, path, body=payload, headers=h)
    r = conn.getresponse()
    raw = r.read()
    snap = {"status": r.status, "headers": dict(r.getheaders()),
            "body": raw.decode("utf-8", "replace")}
    try:
        obj = json.loads(raw)
    except Exception:
        obj = {}
    return r.status, obj, snap


def add_user(sf, username, uid, role, cid, erole):
    with sf() as s:
        s.add(UserRow(user_id=uid, username=username,
                      password_hash=PW.hash_password(PASSWORD), role=role,
                      tenant_id="TEN-SYN", status="active",
                      display_name="合成-" + username,
                      created_at=iso(datetime.now(timezone.utc))))
        s.add(EnrollmentRow(user_id=uid, class_id=cid, role=erole, tenant_id="TEN-SYN"))
        s.commit()


def main():
    tmp = Path(tempfile.mkdtemp(prefix="v2_d05_c_biz_"))
    db, ckpt, tr = tmp / "core.db", tmp / "ckpt.db", tmp / "trace.jsonl"
    log("TEMP=" + str(tmp) + " PASSWORD=" + PASSWORD)
    eng = make_engine("sqlite:///" + str(db))
    init_db(eng, seed_synthetic_p01)
    sf = make_session_factory(eng)
    add_user(sf, "admin_a", "U-D05-ADM", "admin", "C1-SYN", "teacher")
    add_user(sf, "teacher_a", "U-D05-TA", "teacher", "C1-SYN", "teacher")
    add_user(sf, "teacher_b", "U-D05-TB", "teacher", "C2-SYN", "teacher")
    add_user(sf, "student_a", "U-D05-SA", "student", "C1-SYN", "student")
    add_user(sf, "student_b", "U-D05-SB", "student", "C2-SYN", "student")

    app = V2Application(str(db), str(ckpt), str(tr))
    srv = make_server(app, host="127.0.0.1", port=0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True); t.start()
    time.sleep(0.2)
    log("SERVER 127.0.0.1:%d" % port)

    def C():
        return http.client.HTTPConnection("127.0.0.1", port, timeout=60)

    tokens = {}
    try:
        c = C()
        # 1) 登录（管理员 + 教师 A/B + 学生 A/B）
        for name in ("admin_a", "teacher_a", "teacher_b", "student_a", "student_b"):
            st, o, snap = req(c, "POST", "/api/auth/login",
                              {"username": name, "password": PASSWORD})
            if st == 200 and o.get("ok"):
                tokens[name] = o["token"]
            rec("S01_login_" + name, st == 200 and bool(o.get("token")),
                "status=%d user_id=%s" % (st, (o.get("identity") or {}).get("user_id")), snap)
        TA, TB, SA, SB = (tokens.get(k, "") for k in ("teacher_a", "teacher_b", "student_a", "student_b"))

        # 2) C1/C2 隔离：教师 A 看 C2 困难 -> 403；教师 B 看 C1 -> 403
        st, o, snap = req(c, "GET", "/api/teacher/difficulties?class_id=C2-SYN", token=TA)
        rec("S02_teacherA_cross_class_denied", st == 403, "A(C1)->C2 = %d" % st, snap)
        st, o, snap = req(c, "GET", "/api/teacher/difficulties?class_id=C1-SYN", token=TB)
        rec("S02b_teacherB_cross_class_denied", st == 403, "B(C2)->C1 = %d" % st, snap)

        # 3) 教师 A 发布任务（C1）
        # CreateTaskInput 是 strict schema：operation_id 不能进 body，
        # steps 字段是 {title, detail}（step_no 由服务端重排）。
        create = {"class_id": "C1-SYN",
                  "course_code": "SYN-D05", "title": "合成任务 D05",
                  "goal": "验证发布-领取-核验闭环",
                  "steps": [{"title": "步骤一", "detail": "合成内容"}],
                  "requirements": "无", "deadline": "", "material_refs": []}
        st, o, snap = req(c, "POST", "/api/teacher/tasks", create, TA)
        tv = o.get("task_version_id") or ""
        task_id = o.get("task_id") or tv
        rec("S03_teacherA_create_task", st in (200, 201) and bool(task_id),
            "status=%d task=%s tv=%s" % (st, task_id, tv), snap)
        st, o, snap = req(c, "POST", "/api/teacher/tasks/%s/publish" % task_id,
                          {"operation_id": "OP-D05-PUB-1"}, TA)
        rec("S04_teacherA_publish", st in (200, 201), "status=%d" % st, snap)
        # 发布生成**新的** task_version_id（草稿 TV-DRAFT-* 不能领取）。
        tv = o.get("task_version_id") or tv
        log("published task_version_id=" + str(tv))

        # 4) 学生 A 领取（C1 本班），学生 B 领取（跨班应被拒）
        st, o, snap = req(c, "POST", "/api/student/tasks/%s/claim" % tv,
                          {"operation_id": "OP-D05-CLAIM-A"}, SA)
        rec("S05_studentA_claim", st in (200, 201), "status=%d" % st, snap)
        st, o, snap = req(c, "POST", "/api/student/tasks/%s/claim" % tv,
                          {"operation_id": "OP-D05-CLAIM-B"}, SB)
        rec("S05b_studentB_cross_class_claim_denied", st == 403,
            "C2 student claiming C1 task = %d" % st, snap)

        # 5) AI 检索（真实 agent/turn，RAG 默认 citation_only 由既有契约保证）
        st, o, snap = req(c, "POST", "/api/agent/turn",
                          {"mode": "start", "thread_id": "TH-D05-BIZ",
                           "message": "今天要做什么"}, SA)
        rec("S06_ai_retrieval", st == 200 and "answer" in o,
            "status=%d data_source=%s" % (st, o.get("data_source")), snap)

        # 6) 进度 -> 提交
        st, o, snap = req(c, "POST", "/api/student/tasks/%s/progress" % tv,
                          {"operation_id": "OP-D05-PROG-1", "step_no": 1,
                           "event": "step_started", "note": "合成进度"}, SA)
        rec("S07_studentA_progress", st in (200, 201), "status=%d" % st, snap)
        st, o, snap = req(c, "GET", "/api/student/tasks/%s/progress" % tv, token=SA)
        rec("S08_studentA_read_progress", st == 200, "status=%d" % st, snap)
        st, o, snap = req(c, "POST", "/api/student/tasks/%s/submit" % tv,
                          {"operation_id": "OP-D05-SUBMIT-1"}, SA)
        rec("S09_studentA_submit", st in (200, 201), "status=%d" % st, snap)

        # 7) 教师 A 批量核验（用完成情况里拿到的 claim_id；拿不到则用 pending 列表）
        st, o, snap = req(c, "GET", "/api/teacher/tasks/%s/completions" % task_id, token=TA)
        claim_ids = [r.get("claim_id") for r in (o.get("rows") or []) if r.get("claim_id")]
        if not claim_ids:
            st2, o2, _ = req(c, "GET", "/api/teacher/dashboard/pending?class_id=C1-SYN", token=TA)
            claim_ids = [r.get("claim_id") for r in (o2.get("pending") or []) if r.get("claim_id")]
        if claim_ids:
            items = [{"claim_id": cid, "verdict": "verified", "comment": "合成核验"} for cid in claim_ids[:5]]
            st, o, snap = req(c, "POST", "/api/teacher/reviews/batch",
                              {"operation_id": "OP-D05-REVIEW-1", "items": items}, TA)
            rec("S10_teacherA_bulk_review", st == 200 and o.get("ok") is True,
                "status=%d total=%s success=%s" % (st, o.get("total"), o.get("success")), snap)
        else:
            rec("S10_teacherA_bulk_review", False,
                "NOT PERFORMED: no claim_id surfaced by completions/pending in this fixture")

        # 8) 学生查看本人记录
        st, o, snap = req(c, "GET", "/api/my/records", token=SA)
        rec("S11_studentA_own_records", st == 200 and o.get("ok") is True,
            "status=%d count=%s" % (st, o.get("count")), snap)

        # 9) 账号禁用 + 会话撤销：禁用 student_b，之后其 token 失效
        with sf() as s:
            u = s.query(UserRow).filter(UserRow.username == "student_b").one()
            u.status = "disabled"
            s.commit()
        svc = AuthService(sf, ttl_seconds=3600)
        svc.revoke_all_for_user("U-D05-SB", reason="admin_disable")
        st, o, snap = req(c, "GET", "/api/auth/me", token=SB)
        rec("S12_disabled_account_session_revoked", st == 401,
            "disabled student_b /api/auth/me = %d" % st, snap)

        # 10) 服务重启数据保持
        srv.shutdown(); srv.server_close(); t.join(timeout=5)
        app2 = V2Application(str(db), str(ckpt), str(tr))
        srv2 = make_server(app2, host="127.0.0.1", port=0)
        p2 = srv2.server_address[1]
        t2 = threading.Thread(target=srv2.serve_forever, daemon=True); t2.start()
        time.sleep(0.2)
        c2 = http.client.HTTPConnection("127.0.0.1", p2, timeout=60)
        st, o, snap = req(c2, "POST", "/api/auth/login",
                          {"username": "teacher_a", "password": PASSWORD})
        rec("S13_restart_data_persists", st == 200 and bool(o.get("token")),
            "fresh process on same db, teacher_a login = %d" % st, snap)
        # 重启后跨班仍然隔离（授权不是进程内缓存）
        st, o, snap = req(c2, "GET", "/api/teacher/difficulties?class_id=C2-SYN",
                          token=o.get("token", ""))
        rec("S14_restart_isolation_intact", st == 403,
            "cross-class after restart = %d" % st, snap)
        srv2.shutdown(); srv2.server_close(); t2.join(timeout=5)

    except Exception:
        log("EXCEPTION\n" + traceback.format_exc())
        rec("Z_EXCEPTION", False, traceback.format_exc()[-600:])
        try:
            srv.shutdown(); srv.server_close()
        except Exception:
            pass
    finally:
        passed = sum(1 for r in RESULTS if r["ok"])
        failed_steps = [r["step"] for r in RESULTS if not r["ok"]]
        summary = {"total": len(RESULTS), "passed": passed,
                   "failed": len(failed_steps), "failed_steps": failed_steps,
                   "backend": "SQLite file + real loopback HTTP (real auth mode)",
                   "ts": datetime.now(timezone.utc).isoformat()}
        with (OUT / "e2e_business_summary.json").open("w", encoding="utf-8") as f:
            json.dump(summary, f, ensure_ascii=False, indent=2)
        log("SUMMARY " + json.dumps(summary, ensure_ascii=False))
        shutil.rmtree(tmp, ignore_errors=True)
        return 0 if not failed_steps else 1


if __name__ == "__main__":
    rc = main()
    print("EXIT=%d" % rc)
    sys.exit(rc)
