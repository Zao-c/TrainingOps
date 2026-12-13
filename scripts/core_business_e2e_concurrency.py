# -*- coding: utf-8 -*-
"""V2-CORE-BUSINESS-REBASE / Agent C：并发冲突多轮真实 HTTP 压测（读库核对）。

背景：Lead 独立实测 8 线程抢同一设备时段 created=3/5（3 条都写库），指出现有
实现有真实并发缺陷；单次 E2E 的 created=1 只是时序巧合。本脚本做 N 轮 8 线程
并发，每轮**直查业务库**断言该 equipment_id+time_slot 的占用状态预约恰好 1 条，
把「修前多轮 / 修后多轮」两批证据都留档，不只看 HTTP created 计数。
"""
from __future__ import annotations
import json, os, shutil, sys, tempfile, threading, time, traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["V2_AUTH_MODE"] = "real"
os.environ.pop("V2_ENV", None)
os.environ["V2_ALLOW_TEST_IDENTITY_SEED"] = "1"

import http.client
from src.api.app import V2Application, make_server
from src.auth import passwords as PW
from src.auth.models import UserRow
from src.auth.service import iso
from src.persistence import init_db, make_engine, make_session_factory, seed_synthetic_p01
from src.persistence.models import EnrollmentRow
from src.business.models import BookingRow
from sqlalchemy.orm import sessionmaker as _sm

OUT = ROOT / "reports" / "core_business"
OUT.mkdir(parents=True, exist_ok=True)
# 由命令行参数决定前缀：e2e_concurrency_before / e2e_concurrency_after
TAG = sys.argv[1] if len(sys.argv) > 1 else "concurrency_before"
EV = OUT / ("e2e_" + TAG + "_evidence.jsonl")
LOG = OUT / ("e2e_" + TAG + "_console.log")
EV.write_text("", encoding="utf-8")
LOG.write_text("", encoding="utf-8")
ROUNDS = 12
WORKERS = 8
PASSWORD = "Syn-Conc-" + os.urandom(6).hex()


def log(m):
    line = "[%s] %s" % (datetime.now(timezone.utc).isoformat(), m)
    print(line, flush=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def main():
    tmp = Path(tempfile.mkdtemp(prefix="v2_conc_c_"))
    db, ckpt, tr = tmp / "core.db", tmp / "ckpt.db", tmp / "trace.jsonl"
    log("TEMP=%s TAG=%s ROUNDS=%d WORKERS=%d" % (tmp, TAG, ROUNDS, WORKERS))
    eng = make_engine("sqlite:///" + str(db))
    init_db(eng, seed_synthetic_p01)
    sf = make_session_factory(eng)
    with sf() as s:
        s.add(UserRow(user_id="U-CONC-SA", username="conc_student",
                      password_hash=PW.hash_password(PASSWORD), role="student",
                      tenant_id="TEN-SYN", status="active",
                      display_name="合成并发学生",
                      created_at=iso(datetime.now(timezone.utc))))
        s.add(EnrollmentRow(user_id="U-CONC-SA", class_id="C1-SYN",
                            role="student", tenant_id="TEN-SYN"))
        s.commit()
    app = V2Application(str(db), str(ckpt), str(tr))
    srv = make_server(app, host="127.0.0.1", port=0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True); t.start()
    time.sleep(0.2)
    BusSession = _sm(bind=app.extended.bus_engine)
    eq = "EQ-SYN-BUS-001"
    all_rounds = []
    try:
        # 登录一次拿 token
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
        c.request("POST", "/api/auth/login",
                  body=json.dumps({"username": "conc_student", "password": PASSWORD}).encode(),
                  headers={"Content-Type": "application/json"})
        r = c.getresponse(); tok = json.loads(r.read())["token"]; c.close()

        for rnd in range(ROUNDS):
            slot = "2026-11-14 11:%02d" % rnd  # 每轮独立时段，互不干扰
            op_base = "OP-CONC-%s-%d-" % (TAG, rnd)

            def one(i):
                cc = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
                body = {"operation_id": op_base + str(i), "equipment_id": eq,
                        "time_slot": slot, "purpose": "concurrency"}
                cc.request("POST", "/api/booking/create", body=json.dumps(body).encode(),
                           headers={"Content-Type": "application/json",
                                    "X-Session-Token": tok})
                rr = cc.getresponse()
                raw = rr.read()
                cc.close()
                try:
                    o = json.loads(raw)
                except Exception:
                    o = {}
                return rr.status, o

            with ThreadPoolExecutor(max_workers=WORKERS) as ex:
                res = list(ex.map(one, range(WORKERS)))
            http_created = sum(1 for s, o in res if s == 200
                               and (o.get("result") or {}).get("created") is True)
            http_conflict = sum(1 for s, o in res
                                 if o.get("fail_code") == "FAIL_BUSINESS_VALIDATION")
            with BusSession() as bs:
                rows = bs.query(BookingRow).filter(
                    BookingRow.equipment_id == eq, BookingRow.time_slot == slot,
                    BookingRow.status.in_(("pending", "approved", "in_use", "completed"))).all()
                db_count = len(rows)
                statuses = [r.status for r in rows]
            entry = {"round": rnd, "slot": slot, "http_created": http_created,
                     "http_conflict": http_conflict, "db_occupying": db_count,
                     "db_statuses": statuses, "pass": db_count == 1,
                     "ts": datetime.now(timezone.utc).isoformat()}
            all_rounds.append(entry)
            with EV.open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            log("ROUND %d http_created=%d conflict=%d DB_occupying=%d statuses=%s %s" %
                (rnd, http_created, http_conflict, db_count, statuses,
                 "OK" if db_count == 1 else "FAIL(defect reproduced)"))
    except Exception:
        log("EXCEPTION\n" + traceback.format_exc())
    finally:
        try:
            srv.shutdown(); srv.server_close(); t.join(timeout=5)
        except Exception:
            pass
        failed_rounds = [r for r in all_rounds if not r["pass"]]
        summary = {"tag": TAG, "rounds": len(all_rounds), "workers": WORKERS,
                   "passed": len(all_rounds) - len(failed_rounds),
                   "failed": len(failed_rounds),
                   "max_db_occupying": max((r["db_occupying"] for r in all_rounds), default=0),
                   "defect_reproduced": len(failed_rounds) > 0,
                   "backend": "real loopback HTTP + SQLite business DB",
                   "ts": datetime.now(timezone.utc).isoformat()}
        with (OUT / ("e2e_" + TAG + "_summary.json")).open("w", encoding="utf-8") as f:
            json.dump(summary, f, ensure_ascii=False, indent=2)
        log("SUMMARY " + json.dumps(summary, ensure_ascii=False))
        shutil.rmtree(tmp, ignore_errors=True)
        return 0 if not failed_rounds else 1


if __name__ == "__main__":
    rc = main()
    print("EXIT=%d" % rc)
    sys.exit(rc)
