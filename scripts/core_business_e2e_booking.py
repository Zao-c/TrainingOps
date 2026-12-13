# -*- coding: utf-8 -*-
"""V2-CORE-BUSINESS-REBASE / Agent C：预约业务链真实 loopback HTTP 黑盒验收。

不改 src/ 或 tests/。起 V2Application + make_server（127.0.0.1 随机端口），
real 认证模式，合成账号（口令每次 os.urandom 随机生成，不入库、不硬编码）。
每条真实 HTTP 请求/响应/状态码写入 reports/core_business/e2e_*。

脚本自动探测 Agent B 的新路由：
  GET  /api/booking/slots /api/booking/list /api/booking/detail
  POST /api/booking/start /end /release /cancel
存在 -> 跑完整新链（时段查询 -> 预约 -> 审批 -> 开始 -> 结束 -> 释放 -> 取消 ->
        故障/关单 -> 并发 -> 幂等 -> 跨班 -> 身份注入 -> 审计脱敏）。
不存在 -> 跑现有 5 路由旧链，并把「新链待 B 完成」如实写进结果。
"""
from __future__ import annotations
import http.client, json, os, shutil, sys, tempfile, threading, time, traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]  # <repo>/scripts/x.py -> <repo>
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

OUT = ROOT / "reports" / "core_business"
OUT.mkdir(parents=True, exist_ok=True)
# 双轨留档：首轮基线已归档为 e2e_baseline_*；若基线快照存在，本轮写 e2e_final_*，
# 从而「基线 20/20」与「新链 N/N」两批真实证据都保留，不互相覆盖。
_baseline_exists = (OUT / "e2e_baseline_http_evidence.jsonl").exists()
_suffix = "final4" if _baseline_exists else "booking"
PREFIX = "e2e_" + _suffix + "_http"
EV = OUT / (PREFIX + "_evidence.jsonl")
LOG = OUT / (PREFIX + "_console.log")
EV.write_text("", encoding="utf-8")
LOG.write_text("", encoding="utf-8")

PASSWORD = "Syn-CoreBiz-" + os.urandom(6).hex()
RESULTS = []


def log(msg):
    line = "[%s] %s" % (datetime.now(timezone.utc).isoformat(), msg)
    print(line, flush=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def rec(step, ok, detail, snap=None):
    e = {"step": step, "ok": bool(ok), "detail": detail,
         "ts": datetime.now(timezone.utc).isoformat()}
    if snap is not None:
        e["response"] = snap
    RESULTS.append(e)
    with EV.open("a", encoding="utf-8") as f:
        f.write(json.dumps(e, ensure_ascii=False) + "\n")
    log("STEP %-50s %s | %s" % (step, "OK" if ok else "FAIL", str(detail)[:190]))
    return ok


def req(conn, method, path, body=None, token=None, extra_headers=None):
    h = {"Content-Type": "application/json"}
    if token:
        h["X-Session-Token"] = token
    if extra_headers:
        h.update(extra_headers)
    payload = None if body is None else (json.dumps(body).encode() if not isinstance(body, bytes) else body)
    conn.request(method, path, body=payload, headers=h)
    r = conn.getresponse()
    raw = r.read()
    snap = {"request": {"method": method, "path": path,
                        "headers": {k: ("***" if k.lower() in ("x-session-token", "cookie") else v)
                                    for k, v in h.items()},
                        "body": payload.decode("utf-8", "replace") if payload else ""},
            "response": {"status": r.status, "reason": r.reason,
                         "headers": dict(r.getheaders()),
                         "body": raw.decode("utf-8", "replace")}}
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
    tmp = Path(tempfile.mkdtemp(prefix="v2_corebiz_c_"))
    db, ckpt, tr = tmp / "core.db", tmp / "ckpt.db", tmp / "trace.jsonl"
    # 合成口令每次运行随机生成，仅用于本进程内真实登录；绝不写入日志/证据
    # （工程边界：不提交任何口令，即使是一次性合成值）。
    log("TEMP=" + str(tmp) + " PASSWORD=<redacted-synthetic>")
    eng = make_engine("sqlite:///" + str(db))
    init_db(eng, seed_synthetic_p01)
    sf = make_session_factory(eng)
    # C1: 学生甲 / 教师 A；C2: 学生乙 / 教师 B（跨班用）
    add_user(sf, "biz_teacher_a", "U-CB-TA", "teacher", "C1-SYN", "teacher")
    add_user(sf, "biz_teacher_b", "U-CB-TB", "teacher", "C2-SYN", "teacher")
    add_user(sf, "biz_student_a", "U-CB-SA", "student", "C1-SYN", "student")
    add_user(sf, "biz_student_b", "U-CB-SB", "student", "C2-SYN", "student")

    app = V2Application(str(db), str(ckpt), str(tr))
    srv = make_server(app, host="127.0.0.1", port=0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True); t.start()
    time.sleep(0.2)
    log("SERVER 127.0.0.1:%d auth_mode=%s" % (port, app.auth_mode))

    def C():
        return http.client.HTTPConnection("127.0.0.1", port, timeout=60)

    tokens = {}
    # 探测新路由是否就绪
    new_ready = {}
    try:
        c = C()
        rec("E00_real_auth_mode", app.auth_mode == "real", "auth_mode=" + app.auth_mode)
        for name in ("biz_teacher_a", "biz_teacher_b", "biz_student_a", "biz_student_b"):
            st, o, snap = req(c, "POST", "/api/auth/login",
                              {"username": name, "password": PASSWORD})
            if st == 200 and o.get("ok"):
                tokens[name] = o["token"]
            rec("E01_login_" + name, st == 200 and bool(o.get("token")),
                "status=%d" % st, snap)
        TA, TB = tokens.get("biz_teacher_a", ""), tokens.get("biz_teacher_b", "")
        SA, SB = tokens.get("biz_student_a", ""), tokens.get("biz_student_b", "")

        # 旧链 5 路由 + 新路由探测
        c = C()
        st, o, snap = req(c, "GET", "/api/booking/equipment", token=SA)
        eqs = o.get("equipment") or []
        rec("E02_list_equipment", st == 200 and len(eqs) >= 1,
            "status=%d equipment=%d" % (st, len(eqs)), snap)
        c1_eq = [e["equipment_id"] for e in eqs if e.get("class_id") in ("C1-SYN", "CLASS-SYN-BUS-1")]
        eq1 = c1_eq[0] if c1_eq else "EQ-SYN-BUS-001"

        # E03 探针：按 B 的真实参数要求带齐 query（slots 需 equipment_id+date，
        # list 需 class_id 或走默认 scope，detail 需真实存在的 booking_id）。
        probe_booking_id = ""
        c = C()
        st, o, snap = req(c, "POST", "/api/booking/create",
                          {"operation_id": "OP-CB-PROBE-" + os.urandom(4).hex(),
                           "equipment_id": eq1, "time_slot": "2026-11-09T08:00",
                           "purpose": "probe for detail route"}, SA)
        probe_booking_id = (o.get("result") or {}).get("record_id") or ""
        for name, path in (("slots", "/api/booking/slots?equipment_id=" + eq1 + "&date=2026-11-09"),
                           ("list", "/api/booking/list?class_id=C1-SYN"),
                           ("detail", "/api/booking/detail?booking_id=" + probe_booking_id)):
            c = C()
            st, o, snap = req(c, "GET", path, token=SA)
            # 200 = 路由存在；4xx 业务错误（如空 id / 越权）也说明路由已接；
            # 只有 404 且带 "no such route" 才是真的没接。
            route_present = not (st == 404 and "no such route" in str(o.get("message") or ""))
            new_ready[name] = route_present
            rec("E03_probe_new_route_" + name, route_present,
                "status=%d fail_code=%s" % (st, o.get("fail_code")), snap)
        new_chain_ready = all(new_ready.values())
        rec("E04_new_chain_ready", new_chain_ready,
            "new GET routes present=%s" % new_ready)

        # ---------- 通用安全/正确性（旧链与新链都能跑） ----------
        # 身份字段注入 -> FAIL_SCHEMA（400）
        c = C()
        st, o, snap = req(c, "POST", "/api/booking/create",
                          {"operation_id": "OP-CB-INJECT", "equipment_id": eq1,
                           "time_slot": "2026-11-14 08:00", "purpose": "x",
                           "user_id": "U-FORGED", "role": "admin",
                           "class_id": "C2-SYN"}, SA)
        rec("S01_identity_injection_rejected",
            st == 400 and o.get("fail_code") == "FAIL_SCHEMA",
            "status=%d fail_code=%s" % (st, o.get("fail_code")), snap)

        # 跨班：C2 学生预约 C1 设备 -> 403 FAIL_AUTHZ（不退化 404）
        c = C()
        st, o, snap = req(c, "POST", "/api/booking/create",
                          {"operation_id": "OP-CB-CROSS", "equipment_id": eq1,
                           "time_slot": "2026-11-14 09:00", "purpose": "cross"}, SB)
        rec("S02_cross_class_booking_403",
            st == 403 and o.get("fail_code") == "FAIL_AUTHZ",
            "status=%d fail_code=%s (not 404)" % (st, o.get("fail_code")), snap)

        # operation_id 幂等重放：只 1 行主记录
        op_idem = "OP-CB-IDEM-" + os.urandom(4).hex()
        body_idem = {"operation_id": op_idem, "equipment_id": eq1,
                     "time_slot": "2026-11-14 10:00", "purpose": "idempotency"}
        c = C()
        st1, o1, snap1 = req(c, "POST", "/api/booking/create", body_idem, SA)
        c = C()
        st2, o2, snap2 = req(c, "POST", "/api/booking/create", body_idem, SA)
        same_record = (st1 == 200 and st2 == 200
                       and o1.get("result", {}).get("record_id") == o2.get("result", {}).get("record_id"))
        rec("S03_operation_id_idempotent", same_record,
            "status=%d/%d same_record=%s created2=%s" %
            (st1, st2, same_record, (o2.get("result") or {}).get("created")), snap2)
        booking_id = (o1.get("result") or {}).get("record_id") or ""

        # 并发冲突：N 线程抢同一设备同一时段，恰 1 成功其余 FAIL_BUSINESS_VALIDATION
        op_base = "OP-CB-CONC-" + os.urandom(4).hex()
        slot_conc = "2026-11-14 11:00"

        def concurrent_try(i):
            cc = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
            b = {"operation_id": op_base + "-" + str(i), "equipment_id": eq1,
                 "time_slot": slot_conc, "purpose": "concurrent"}
            s, ob, _ = req(cc, "POST", "/api/booking/create", b, SA)
            cc.close()
            return s, ob

        with ThreadPoolExecutor(max_workers=8) as ex:
            conc = list(ex.map(concurrent_try, range(8)))
        ok_count = sum(1 for s, o in conc if s == 200 and (o.get("result") or {}).get("created"))
        conflict_count = sum(1 for s, o in conc
                             if o.get("fail_code") == "FAIL_BUSINESS_VALIDATION")
        # Lead 独立实证：HTTP created 计数是时序巧合，真正权威是**读库核对**。
        # 直查业务库：该 equipment_id+time_slot 上处于占用状态的预约必须恰好 1 条。
        from src.business.models import BookingRow as _BR
        from sqlalchemy.orm import sessionmaker as _sm2
        _BusSession = _sm2(bind=app.extended.bus_engine)
        with _BusSession() as _bs:
            occupying = _bs.query(_BR).filter(
                _BR.equipment_id == eq1, _BR.time_slot == slot_conc,
                _BR.status.in_(("pending", "approved", "in_use", "completed"))).all()
            occupying_count = len(occupying)
            db_statuses = [r.status for r in occupying]
        rec("S04_concurrent_http_observation", True,
            "http created=%d conflicts=%d total=%d (observation only, NOT the assertion)" %
            (ok_count, conflict_count, len(conc)))
        rec("S04_concurrent_double_booking_db_authoritative",
            occupying_count == 1,
            "DB occupying rows for %s@%s = %d statuses=%s (must be exactly 1)" %
            (eq1, slot_conc, occupying_count, db_statuses))

        # 教师审批（仅 pending 可迁移；重复审批 FAIL_BUSINESS_VALIDATION）
        if booking_id:
            c = C()
            st, o, snap = req(c, "POST", "/api/booking/approve",
                              {"booking_id": booking_id, "decision": "approved"}, TA)
            rec("S05_teacher_approve", st == 200 and
                (o.get("result") or {}).get("status") == "approved",
                "status=%d result_status=%s" % (st, (o.get("result") or {}).get("status")), snap)
            c = C()
            st, o, snap = req(c, "POST", "/api/booking/approve",
                              {"booking_id": booking_id, "decision": "approved"}, TA)
            rec("S06_illegal_transition_rejected",
                o.get("fail_code") == "FAIL_BUSINESS_VALIDATION",
                "repeat approve -> %s" % o.get("fail_code"), snap)

        # 故障设备：报修 -> in_repair 时预约被拒 -> 教师关单恢复 -> 可再约
        c = C()
        st, o, snap = req(c, "POST", "/api/booking/repair",
                          {"equipment_id": "EQ-SYN-BUS-002", "description": "合成故障"}, SA)
        ticket_id = (o.get("result") or {}).get("record_id") or ""
        rec("S07_report_repair", st == 200 and bool(ticket_id),
            "status=%d ticket=%s" % (st, ticket_id), snap)
        c = C()
        st, o, snap = req(c, "POST", "/api/booking/create",
                          {"operation_id": "OP-CB-REPAIR-BLOCK", "equipment_id": "EQ-SYN-BUS-002",
                           "time_slot": "2026-11-14 12:00", "purpose": "blocked"}, SA)
        rec("S08_in_repair_booking_rejected",
            o.get("fail_code") == "FAIL_BUSINESS_VALIDATION",
            "in_repair create -> %s" % o.get("fail_code"), snap)
        if ticket_id:
            c = C()
            st, o, snap = req(c, "POST", "/api/booking/close",
                              {"ticket_id": ticket_id}, TA)
            rec("S09_teacher_close_repair", st == 200,
                "status=%d equipment_status=%s" %
                (st, (o.get("result") or {}).get("extra", {}).get("equipment_status")), snap)
            c = C()
            st, o, snap = req(c, "POST", "/api/booking/create",
                              {"operation_id": "OP-CB-AFTER-CLOSE", "equipment_id": "EQ-SYN-BUS-002",
                               "time_slot": "2026-11-14 12:00", "purpose": "after repair"}, SA)
            rec("S10_bookable_after_repair_closed",
                st == 200 and (o.get("result") or {}).get("created") is True,
                "status=%d created=%s" % (st, (o.get("result") or {}).get("created")), snap)

        # 学生无权审批 / 学生无权关单
        if booking_id:
            c = C()
            st, o, snap = req(c, "POST", "/api/booking/approve",
                              {"booking_id": booking_id, "decision": "approved"}, SA)
            rec("S11_student_cannot_approve",
                st == 403 and o.get("fail_code") == "FAIL_AUTHZ",
                "status=%d fail_code=%s" % (st, o.get("fail_code")), snap)

        # 审计行与业务行同事务 / actor_hash 脱敏（直接查业务库，纯只读）
        from src.business.models import BookingRow, BookingAuditRow, EquipmentRow
        from src.business.db import Base  # 独立 bounded context Base
        bus_engine = app.extended.bus_engine
        from sqlalchemy.orm import sessionmaker as _sm
        BusSession = _sm(bind=bus_engine)
        with BusSession() as bs:
            bookings = bs.query(BookingRow).count()
            audits = bs.query(BookingAuditRow).count()
            plain_uids = [r.actor_hash for r in bs.query(BookingAuditRow).all()
                          if r.actor_hash and not ("-" in r.actor_hash) and len(r.actor_hash) == 12]
            leaks = [r.actor_hash for r in bs.query(BookingAuditRow).all()
                     if r.actor_hash in ("U-CB-SA", "U-CB-TA", "U-CB-SB", "U-CB-TB")]
        rec("S12_audit_rows_present", bookings >= 1 and audits >= 1,
            "bookings=%d audits=%d" % (bookings, audits))
        rec("S13_actor_hash_no_plaintext_user_id", len(leaks) == 0,
            "plaintext leaks=%d hashed_12char=%d" % (len(leaks), len(plain_uids)))

        # 模型/客户端无权直接把设备标为安全或驱动真实硬件：
        # 没有 /api/booking/* 路由能直接写 equipment.status=available（除教师关单），
        # 且 equipment 表状态只能经 report_repair/close_repair 改变。
        c = C()
        st, o, snap = req(c, "POST", "/api/booking/equipment",
                          {"equipment_id": "EQ-SYN-BUS-001", "status": "available"}, SA)
        rec("S14_no_direct_equipment_status_write", st in (404, 405),
            "POST /api/booking/equipment (write attempt) -> %d" % st, snap)

        if new_chain_ready:
            # ---------- Agent B 新链完整业务 ----------
            run_new_chain(port, TA, TB, SA, eq1)
        else:
            rec("N00_NEW_CHAIN_NOT_READY", False,
                "NOT PERFORMED: Agent B new lifecycle/slots/cancel/release routes not present "
                "at run time (GET probes returned 404). Old 5-route chain + security suite above "
                "were executed. Re-run this script after B finishes.")

    except Exception:
        log("EXCEPTION\n" + traceback.format_exc())
        rec("Z_EXCEPTION", False, traceback.format_exc()[-800:])
    finally:
        try:
            srv.shutdown(); srv.server_close(); t.join(timeout=5)
        except Exception:
            pass
        passed = sum(1 for r in RESULTS if r["ok"])
        failed = [r["step"] for r in RESULTS if not r["ok"]]
        summary = {"total": len(RESULTS), "passed": passed, "failed": len(failed),
                   "failed_steps": failed,
                   "new_chain_ready": bool(new_ready and all(new_ready.values())),
                   "backend": "real loopback HTTP + SQLite business DB (LOCAL SUBSTITUTE)",
                   "ts": datetime.now(timezone.utc).isoformat()}
        with (OUT / (PREFIX + "_summary.json")).open("w", encoding="utf-8") as f:
            json.dump(summary, f, ensure_ascii=False, indent=2)
        log("SUMMARY " + json.dumps(summary, ensure_ascii=False))
        shutil.rmtree(tmp, ignore_errors=True)
        return 0 if not failed else 1


def run_new_chain(port, TA, TB, SA, eq1):
    """Agent B 新生命周期链（待 B 完成后自动启用）。"""
    def R(method, path, body=None, token=None):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
        st, o, snap = req(c, method, path, body, token)
        c.close()
        return st, o, snap
    # 可用时段（B 的合成时段：date 2026-11-09..11，start 08:00/10:00，
    # time_slot 格式 = date + "T" + start，见 src/business/booking_slots.py）
    st, o, snap = R("GET", "/api/booking/slots?equipment_id=" + eq1 + "&date=2026-11-09", token=SA)
    slots = o.get("slots") or o.get("time_slots") or []
    # B 的返回结构：{count, slots:[...], available_count}
    open_slots = [x for x in slots if x.get("available")]
    chosen = open_slots[0] if open_slots else {"date": "2026-11-09", "start": "08:00",
                                               "end": "09:00", "time_slot": "2026-11-09T08:00"}
    slot_ts = chosen.get("time_slot") or "2026-11-09T08:00"
    rec("N01_query_available_slots", st == 200 and len(slots) >= 1,
        "status=%d slots=%d open=%d chosen=%s rule=%s" %
        (st, len(slots), len(open_slots), slot_ts,
         str((slots[0] if slots else {}).get("synthetic_school_rule"))[:40]), snap)
    # 提交预约 -> 审批 -> 开始 -> 结束 -> 释放 -> 教师查看记录 -> 取消预约释放占用
    op = "OP-CB-NEW-" + os.urandom(4).hex()
    # 带 slot_date/start/end 走 B 的真实时段资源校验（与 slots 查询同源判定）。
    st, o, snap = R("POST", "/api/booking/create",
                    {"operation_id": op, "equipment_id": eq1,
                     "time_slot": slot_ts, "purpose": "new chain",
                     "task_version_id": "TV-CB-SYN-001",
                     "slot_date": chosen.get("date") or "2026-11-09",
                     "slot_start": chosen.get("start") or "08:00",
                     "slot_end": chosen.get("end") or "09:00"}, SA)
    bid = (o.get("result") or {}).get("record_id") or ""
    rec("N02_create_booking_new_chain", st == 200 and bool(bid), "status=%d bid=%s" % (st, bid), snap)
    if not bid:
        return
    st, o, snap = R("POST", "/api/booking/approve", {"booking_id": bid, "decision": "approved"}, TA)
    rec("N03_teacher_approve", st == 200, "status=%d" % st, snap)
    for step, action in (("N04_start_training", "start"),
                         ("N05_end_training", "end"),
                         ("N06_release_equipment", "release")):
        st, o, snap = R("POST", "/api/booking/" + action,
                        {"operation_id": "OP-CB-" + action.upper() + "-" + os.urandom(4).hex(),
                         "booking_id": bid}, SA)
        # 按真实响应判断：ok + result 存在即视为状态迁移成功（不预设具体 status 值）。
        rec(step, st == 200 and isinstance(o.get("result"), dict),
            "status=%d body=%s" % (st, str(o)[:120]), snap)
    st, o, snap = R("GET", "/api/booking/list?class_id=C1-SYN", token=TA)
    rec("N07_teacher_view_records", st == 200, "status=%d count=%s" %
        (st, o.get("count")), snap)
    # 教师查看单条详情 + 审计链（actor_hash 脱敏，无明文 user_id）
    st, o, snap = R("GET", "/api/booking/detail?booking_id=" + bid, token=TA)
    detail = o.get("booking") or {}
    audits = o.get("audits") or []
    audit_leaks = [a.get("actor_hash") for a in audits
                   if a.get("actor_hash") in ("U-CB-SA", "U-CB-TA", "U-CB-SB", "U-CB-TB")]
    rec("N07b_detail_audit_chain", st == 200 and len(audits) >= 1
        and len(audit_leaks) == 0,
        "status=%d status_field=%s audits=%d leaks=%d lifecycle_ts=%s/%s/%s" %
        (st, detail.get("status"), len(audits), len(audit_leaks),
         detail.get("started_at"), detail.get("finished_at"), detail.get("released_at")), snap)
    # 跨班读详情 -> 403 FAIL_AUTHZ 不退化 404
    st, o, snap = R("GET", "/api/booking/detail?booking_id=" + bid, token=TB)
    rec("N07c_cross_class_detail_403",
        st == 403 and o.get("fail_code") == "FAIL_AUTHZ",
        "status=%d fail_code=%s" % (st, o.get("fail_code")), snap)
    # 取消另一条预约，验证释放占用
    op2 = "OP-CB-CANCEL-" + os.urandom(4).hex()
    st, o, snap = R("POST", "/api/booking/create",
                    {"operation_id": op2, "equipment_id": eq1,
                     "time_slot": "2026-11-10T08:00", "purpose": "to cancel"}, SA)
    bid2 = (o.get("result") or {}).get("record_id") or ""
    st, o, snap = R("POST", "/api/booking/cancel",
                    {"operation_id": "OP-CB-CANCEL-" + os.urandom(4).hex(),
                     "booking_id": bid2}, SA)
    rec("N08_cancel_releases_slot", st == 200, "status=%d" % st, snap)
    # 取消后同设备同时段可再约（占用已释放）
    st, o, snap = R("POST", "/api/booking/create",
                    {"operation_id": "OP-CB-REBOOK-" + os.urandom(4).hex(),
                     "equipment_id": eq1, "time_slot": "2026-11-10T08:00",
                     "purpose": "rebook after cancel"}, SA)
    rec("N09_rebook_after_cancel", st == 200 and (o.get("result") or {}).get("created") is True,
        "status=%d created=%s" % (st, (o.get("result") or {}).get("created")), snap)


if __name__ == "__main__":
    rc = main()
    print("EXIT=%d" % rc)
    sys.exit(rc)
