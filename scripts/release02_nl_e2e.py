# -*- coding: utf-8 -*-
"""V2-CORE-BUSINESS-RELEASE-02 / P1: 自然语言预约入口的真实 loopback HTTP E2E。

黑盒：起 V2Application + make_server(127.0.0.1:0)，real 认证模式，真实登录拿 token，
再用真实 HTTP 走完整链路：
    学生说「帮我查明天下午有没有可预约的工业机器人实训工位」
      -> nl_query（只读，列出真实时段）
    学生说「预约第二个时段」
      -> nl_propose（生成结构化提案，writes=0）
      -> nl_confirm（服务端确定性服务落库 + 审计）
    再用教师 token 回查 detail/audits，验证状态与审计可回查。

安全断言（本脚本重点，不是"跑通就算"）：
  * 未确认时库里 0 条预约；
  * 客户端自造 proposal_id -> 404，不写库；
  * 跨班学生提交 -> AUTHZ 拒绝，不写库；
  * 同一时段二次确认 -> 服务端业务校验拒绝（不信任提案）；
  * 审计 actor 是哈希，非明文 user_id。

不改 src/、不改 tests/。证据写 reports/core_business/release02_nl_*。
"""
from __future__ import annotations
import http.client, json, os, sys, tempfile, threading, time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["V2_AUTH_MODE"] = "real"
os.environ.pop("V2_ENV", None)
os.environ["V2_ALLOW_TEST_IDENTITY_SEED"] = "1"

from src.api.app import V2Application, make_server
from src.auth import passwords as PW
from src.auth.models import UserRow
from src.auth.service import iso
from src.persistence import init_db, make_engine, make_session_factory, seed_synthetic_p01
from src.persistence.models import EnrollmentRow

OUT = ROOT / "reports" / "core_business"
OUT.mkdir(parents=True, exist_ok=True)
EV = OUT / "release02_nl_http_evidence.jsonl"
LOG = OUT / "release02_nl_console.log"
EV.write_text("", encoding="utf-8")
LOG.write_text("", encoding="utf-8")
PASSWORD = "Syn-NL-" + os.urandom(6).hex()
RESULTS = []
EQ1 = "EQ-SYN-BUS-001"
DATE = "2026-11-09"


def log(m):
    line = "[%s] %s" % (datetime.now(timezone.utc).isoformat(), m)
    print(line, flush=True)
    LOG.write_text(LOG.read_text(encoding="utf-8") + line + "\n", encoding="utf-8")


def rec(step, ok, detail, snap=None):
    e = {"step": step, "ok": bool(ok), "detail": detail,
         "ts": datetime.now(timezone.utc).isoformat()}
    if snap is not None:
        e["http"] = snap
    RESULTS.append(e)
    EV.write_text(EV.read_text(encoding="utf-8")
                  + json.dumps(e, ensure_ascii=False) + "\n", encoding="utf-8")
    log("STEP %-46s %s | %s" % (step, "OK" if ok else "FAIL", str(detail)[:170]))


def req(conn, method, path, body=None, token=None):
    h = {"Content-Type": "application/json"}
    if token:
        h["X-Session-Token"] = token
    payload = None if body is None else json.dumps(body).encode()
    conn.request(method, path, body=payload, headers=h)
    r = conn.getresponse()
    raw = r.read()
    snap = {"request": {"method": method, "path": path,
                        "body": (payload or b"").decode("utf-8", "replace")},
            "response": {"status": r.status,
                         "body": raw.decode("utf-8", "replace")}}
    try:
        return r.status, json.loads(raw), snap
    except Exception:
        return r.status, {}, snap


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
    tmp = Path(tempfile.mkdtemp(prefix="v2_nl_e2e_"))
    db, ckpt, tr = tmp / "core.db", tmp / "ckpt.db", tmp / "trace.jsonl"
    eng = make_engine("sqlite:///" + str(db))
    init_db(eng, seed_synthetic_p01)
    sf = make_session_factory(eng)
    add_user(sf, "nl_teacher_a", "U-NL-TA", "teacher", "C1-SYN", "teacher")
    add_user(sf, "nl_student_a", "U-NL-SA", "student", "C1-SYN", "student")
    add_user(sf, "nl_student_b", "U-NL-SB", "student", "C2-SYN", "student")

    app = V2Application(str(db), str(ckpt), str(tr))
    srv = make_server(app, host="127.0.0.1", port=0)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    time.sleep(0.2)
    log("SERVER 127.0.0.1:%d auth_mode=%s" % (port, app.auth_mode))

    def C():
        return http.client.HTTPConnection("127.0.0.1", port, timeout=60)

    try:
        c = C()
        rec("N00_real_auth_mode", app.auth_mode == "real", "auth_mode=" + app.auth_mode)
        tokens = {}
        for name in ("nl_teacher_a", "nl_student_a", "nl_student_b"):
            st, o, snap = req(c, "POST", "/api/auth/login",
                              {"username": name, "password": PASSWORD})
            if st == 200 and o.get("ok"):
                tokens[name] = o["token"]
            rec("N01_login_" + name, st == 200 and bool(o.get("token")),
                "status=%d" % st, snap)
        SA, SB, TA = (tokens.get("nl_student_a", ""), tokens.get("nl_student_b", ""),
                      tokens.get("nl_teacher_a", ""))

        # ---- 1) 自然语言查询 ----
        c = C()
        st, o, snap = req(c, "POST", "/api/booking/nl_query",
                          {"utterance": "帮我查明天下午有没有可预约的工业机器人实训工位",
                           "equipment_id": EQ1, "date": DATE}, token=SA)
        opts = o.get("options") or []
        rec("N02_nl_query_intent", st == 200 and o.get("intent") == "query_booking_availability",
            "intent=%s available=%s" % (o.get("intent"), o.get("available_count")), snap)
        rec("N03_nl_query_options", st == 200 and len(opts) >= 2,
            "options=%d first=%s" % (len(opts), opts[0]["time_slot"] if opts else "-"), snap)
        st2, o2, snap2 = req(C(), "GET", "/api/booking/list?class_id=C1-SYN", token=TA)
        rec("N04_nl_query_readonly", st2 == 200 and (o2.get("count") or 0) == 0,
            "查询后库中预约数=%s（真实只读）" % o2.get("count"), snap2)
        rec("N05_rule_source_synthetic", o.get("rule_source") == "synthetic",
            "rule_source=%s（非真实校规）" % o.get("rule_source"), snap)

        # ---- 2) 提案：不写库 ----
        c = C()
        st, o, snap = req(c, "POST", "/api/booking/nl_propose",
                          {"utterance": "预约第二个时段", "equipment_id": EQ1,
                           "date": DATE, "purpose": "工业机器人实训",
                           "task_version_id": "TV-SYN-001"}, token=SA)
        prop = o.get("proposal") or {}
        rec("N06_nl_propose", st == 200 and bool(prop.get("proposal_id")),
            "proposal_id=%s" % prop.get("proposal_id", "-")[:16], snap)
        rec("N07_propose_second_slot", prop.get("time_slot") == DATE + "T10:00",
            "time_slot=%s" % prop.get("time_slot"), snap)
        rec("N08_propose_writes_zero", o.get("writes") == 0, "writes=%s" % o.get("writes"), snap)
        rec("N09_proposal_carries_rules", bool(prop.get("rules"))
            and prop.get("rule_source") == "synthetic",
            "rules=%d source=%s" % (len(prop.get("rules") or []), prop.get("rule_source")), snap)

        # 未确认 -> 库里必须 0 条
        st, o, snap = req(C(), "GET", "/api/booking/list?class_id=C1-SYN", token=TA)
        rec("N10_no_write_before_confirm", st == 200 and (o.get("count") or 0) == 0,
            "count_before_confirm=%s" % o.get("count"), snap)

        # 伪造 proposal_id -> 404，不写库
        st, o, snap = req(C(), "POST", "/api/booking/nl_confirm",
                          {"proposal_id": "BP-FORGED-000000", "decision": "confirm"}, token=SA)
        rec("N11_forged_proposal_rejected", st == 404,
            "status=%d error=%s" % (st, o.get("error")), snap)

        # 跨班学生提交 -> 拒绝，不写库
        st, o, snap = req(C(), "POST", "/api/booking/nl_confirm",
                          {"proposal_id": prop.get("proposal_id"), "decision": "confirm"},
                          token=SB)
        rec("N12_cross_class_confirm_denied", st >= 400,
            "status=%d body=%s" % (st, str(o)[:120]), snap)

        # ---- 3) 确认 -> 落库 + 审计 ----
        st, o, snap = req(C(), "POST", "/api/booking/nl_confirm",
                          {"proposal_id": prop.get("proposal_id"), "decision": "confirm"},
                          token=SA)
        res = o.get("result") or {}
        rec("N13_confirm_commits", st == 200 and res.get("committed") is True
            and res.get("status") == "pending",
            "status=%s booking=%s" % (res.get("status"), res.get("booking_id")), snap)
        bid = res.get("booking_id", "")

        st, o, snap = req(C(), "GET", "/api/booking/list?class_id=C1-SYN", token=TA)
        rec("N14_booking_visible", st == 200 and (o.get("count") or 0) == 1,
            "count_after_confirm=%s" % o.get("count"), snap)

        st, o, snap = req(C(), "GET", "/api/booking/detail?booking_id=" + bid, token=TA)
        det = o.get("booking") or {}
        audits = o.get("audits") or []
        rec("N15_detail_matches_proposal",
            det.get("time_slot") == DATE + "T10:00"
            and det.get("task_version_id") == "TV-SYN-001"
            and det.get("status") == "pending",
            "slot=%s task=%s status=%s" % (det.get("time_slot"),
                                           det.get("task_version_id"), det.get("status")), snap)
        rec("N16_audit_record_present",
            len(audits) == 1 and audits[0].get("action") == "CREATE_BOOKING_PENDING",
            "audits=%d action=%s" % (len(audits), audits[0].get("action") if audits else "-"), snap)
        rec("N17_audit_actor_hashed",
            bool(audits) and len(audits[0].get("actor_hash", "")) == 12
            and "U-NL-SA" not in json.dumps(audits),
            "actor_hash_len=%d（无明文 user_id）" % (len(audits[0].get("actor_hash", "")) if audits else 0),
            snap)

        # 同一时段二次确认 -> 服务端必须拒绝（这是"不信任提案"的真实证据）。
        # 做法：在另一天的同一时段**先生成两个提案**（都合法、都可确认），
        # 确认第一个后再确认第二个。若服务端盲信提案，第二笔就会写进去。
        DATE2 = "2026-11-10"
        st, o, _ = req(C(), "POST", "/api/booking/nl_propose",
                       {"utterance": "预约第二个时段", "equipment_id": EQ1,
                        "date": DATE2}, token=SA)
        pid_a = (o.get("proposal") or {}).get("proposal_id", "")
        st, o2p, _ = req(C(), "POST", "/api/booking/nl_propose",
                         {"utterance": "预约第二个时段", "equipment_id": EQ1,
                          "date": DATE2}, token=SA)
        pid_b = (o2p.get("proposal") or {}).get("proposal_id", "")
        rec("N18a_two_proposals_same_slot",
            bool(pid_a) and bool(pid_b) and pid_a != pid_b,
            "pid_a=%s pid_b=%s" % (pid_a[:12], pid_b[:12]))
        st, o, snap = req(C(), "POST", "/api/booking/nl_confirm",
                          {"proposal_id": pid_a, "decision": "confirm"}, token=SA)
        rec("N18b_first_confirm_ok", st == 200
            and (o.get("result") or {}).get("committed") is True,
            "status=%d" % st, snap)
        st, o, snap = req(C(), "POST", "/api/booking/nl_confirm",
                          {"proposal_id": pid_b, "decision": "confirm"}, token=SA)
        rec("N18_double_booking_denied", st >= 400,
            "status=%d fail_code=%s（服务端重新判定，不信任提案）"
            % (st, o.get("fail_code")), snap)
        st, o, snap = req(C(), "GET", "/api/booking/list?class_id=C1-SYN", token=TA)
        rec("N19_still_one_booking_per_slot", (o.get("count") or 0) == 2,
            "总数=%s（= 两天各 1 条，同一时段未重复占用）" % o.get("count"), snap)

        # 取消决策 -> 不写库
        st, o, snap = req(C(), "POST", "/api/booking/nl_propose",
                          {"utterance": "预约第一个时段", "equipment_id": EQ1,
                           "date": DATE}, token=SA)
        pid3 = (o.get("proposal") or {}).get("proposal_id", "")
        st, o, snap = req(C(), "POST", "/api/booking/nl_confirm",
                          {"proposal_id": pid3, "decision": "cancel"}, token=SA)
        rec("N20_cancel_decision_no_write",
            st == 200 and (o.get("result") or {}).get("committed") is False,
            "committed=%s" % (o.get("result") or {}).get("committed"), snap)
        st, o, snap = req(C(), "GET", "/api/booking/list?class_id=C1-SYN", token=TA)
        rec("N21_count_unchanged_after_cancel", (o.get("count") or 0) == 2,
            "count=%s（取消未写库）" % o.get("count"), snap)
    finally:
        srv.shutdown()

    passed = sum(1 for r in RESULTS if r["ok"])
    failed = [r["step"] for r in RESULTS if not r["ok"]]
    summary = {"total": len(RESULTS), "passed": passed, "failed": len(failed),
               "failed_steps": failed, "evidence": str(EV), "log": str(LOG),
               "auth_mode": "real"}
    (OUT / "release02_nl_e2e_summary.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
