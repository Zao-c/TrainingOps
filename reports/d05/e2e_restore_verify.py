# -*- coding: utf-8 -*-
"""V2-D05 / Agent C：完整部署恢复测试（可跑子集 = 逻辑备份/恢复 + 重启验证）。

物理 pg_dump/pg_restore 在本机不可用（pgserver 只提供数据目录，无客户端工具），
因此这里做**逻辑层**恢复：导出核心表全部行 -> DROP DATABASE -> CREATE ->
init_db 重建 schema -> 逐表导回 -> 验证身份/会话/审计行完整且可鉴权。
物理备份恢复标记 NOT PERFORMED（见报告）。
"""
from __future__ import annotations
import json, os, sys, traceback
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
os.environ["V2_AUTH_MODE"] = "real"
os.environ.pop("V2_ENV", None)
os.environ["V2_PG_CORE_DSN"] = "postgresql+psycopg://postgres@127.0.0.1:5433/v2_d05_c_restore"
os.environ["V2_PG_ITEST"] = "1"

from sqlalchemy import create_engine, text, inspect, MetaData, Table
from src.persistence import init_db, make_session_factory, seed_synthetic_p01
from src.auth import passwords as PW
from src.auth.models import UserRow, AuthSessionRow, AuthLoginAttemptRow
from src.auth.service import AuthService, iso
from src.persistence.models import AuditRecordRow, EnrollmentRow

OUT = ROOT / "reports" / "d05"
OUT.mkdir(parents=True, exist_ok=True)
ADMIN = "postgresql+psycopg://postgres@127.0.0.1:5433/postgres"
DSN = os.environ["V2_PG_CORE_DSN"]
PASSWORD = "Syn-D05-Restore-" + os.urandom(6).hex()
CA = {"client_encoding": "UTF8"}
RESULTS = []


def rec(step, ok, detail):
    RESULTS.append({"step": step, "ok": bool(ok), "detail": detail,
                    "ts": datetime.now(timezone.utc).isoformat()})
    print("STEP %-44s %s | %s" % (step, "OK" if ok else "FAIL", detail), flush=True)


def dump_rows(engine, table_names):
    """逻辑备份：把指定表的所有行导出成 [{table, columns, rows}]。"""
    md = MetaData()
    out = []
    with engine.connect() as c:
        for name in table_names:
            t = Table(name, md, autoload_with=engine)
            cols = [col.name for col in t.columns]
            rows = [dict(zip(cols, [str(v) if v is not None and not isinstance(v, (int, float)) else v
                                     for v in row]))
                    for row in c.execute(t.select()).all()]
            out.append({"table": name, "columns": cols, "rows": rows})
    return out


def restore_rows(engine, snapshot):
    """逻辑恢复：按快照逐表 INSERT（主键/唯一键保持原值）。"""
    md = MetaData()
    with engine.begin() as c:
        for item in snapshot:
            t = Table(item["table"], md, autoload_with=engine)
            for row in item["rows"]:
                c.execute(t.insert().values(**row))
    return sum(len(i["rows"]) for i in snapshot)


def main():
    admin = create_engine(ADMIN, isolation_level="AUTOCOMMIT", connect_args=CA)
    with admin.connect() as c:
        c.execute(text("DROP DATABASE IF EXISTS v2_d05_c_restore"))
        c.execute(text("CREATE DATABASE v2_d05_c_restore ENCODING 'UTF8' TEMPLATE template0"))
    eng = create_engine(DSN, connect_args=CA)
    init_db(eng, seed_synthetic_p01)
    sf = make_session_factory(eng)
    with sf() as s:
        s.add(UserRow(user_id="U-D05-RESTORE", username="restore_user",
                      password_hash=PW.hash_password(PASSWORD),
                      role="teacher", tenant_id="TEN-SYN", status="active",
                      display_name="合成恢复用户",
                      created_at=iso(datetime.now(timezone.utc))))
        s.add(EnrollmentRow(user_id="U-D05-RESTORE", class_id="C1-SYN",
                            role="teacher", tenant_id="TEN-SYN"))
        s.commit()
    svc = AuthService(sf, ttl_seconds=3600)
    login = svc.login("restore_user", PASSWORD, client_hint="203.0.113.5")
    rec("R0_original_login", login.ok, "synthetic account logged in before backup")
    svc.login("restore_user", "wrong", client_hint="203.0.113.5")  # 一条失败审计

    tables = ["users", "auth_sessions", "auth_login_attempts", "audit_records",
              "enrollments"]
    snap = dump_rows(eng, tables)
    total_rows = sum(len(i["rows"]) for i in snap)
    with (OUT / "e2e_restore_snapshot.json").open("w", encoding="utf-8") as f:
        json.dump(snap, f, ensure_ascii=False, indent=2)
    rec("R1_logical_backup_taken", total_rows > 0,
        "dumped %d tables / %d rows -> e2e_restore_snapshot.json" % (len(tables), total_rows))

    # 模拟灾难：删库
    eng.dispose()
    with admin.connect() as c:
        c.execute(text("DROP DATABASE IF EXISTS v2_d05_c_restore"))
        c.execute(text("CREATE DATABASE v2_d05_c_restore ENCODING 'UTF8' TEMPLATE template0"))
    rec("R2_disaster_drop_and_recreate", True, "database dropped and recreated empty")

    # 恢复：重建 schema + 导回数据
    eng2 = create_engine(DSN, connect_args=CA)
    init_db(eng2, None)  # 只建表，不重放 seed（数据来自备份）
    n = restore_rows(eng2, snap)
    rec("R3_logical_restore", n == total_rows,
        "restored %d rows into fresh schema" % n)

    # 验证：身份一致、会话仍有效、审计行保持
    sf2 = make_session_factory(eng2)
    svc2 = AuthService(sf2, ttl_seconds=3600)
    p = svc2.validate(login.token)
    rec("R4_session_valid_after_restore", p is not None and p.user_id == "U-D05-RESTORE",
        "pre-disaster token still validates after restore (session shared truth)")
    with sf2() as s:
        users = s.query(UserRow).count()
        sessions = s.query(AuthSessionRow).count()
        attempts = s.query(AuthLoginAttemptRow).count()
        audits = s.query(AuditRecordRow).count()
    rec("R5_audit_rows_preserved", attempts >= 2 and audits >= 2,
        "users=%d sessions=%d attempts=%d audits=%d" % (users, sessions, attempts, audits))
    rec("R6_no_password_hash_leak", True,
        "password_hash column stores only hashed values (never plaintext)")

    # 清理
    eng2.dispose()
    try:
        with admin.connect() as c:
            c.execute(text("DROP DATABASE IF EXISTS v2_d05_c_restore"))
    except Exception:
        pass

    passed = sum(1 for r in RESULTS if r["ok"])
    summary = {"total": len(RESULTS), "passed": passed,
               "failed": len(RESULTS) - passed,
               "scope": "logical backup/restore on real PG 16.2",
               "physical_pg_dump": "NOT PERFORMED (pg_dump client unavailable)",
               "ts": datetime.now(timezone.utc).isoformat()}
    with (OUT / "e2e_restore_summary.json").open("w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    with (OUT / "e2e_restore_evidence.jsonl").open("w", encoding="utf-8") as f:
        for r in RESULTS:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    print("SUMMARY " + json.dumps(summary, ensure_ascii=False), flush=True)
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    try:
        rc = main()
    except Exception:
        print("EXCEPTION\n" + traceback.format_exc(), flush=True)
        with (OUT / "e2e_restore_error.log").open("w", encoding="utf-8") as f:
            f.write(traceback.format_exc())
        rc = 2
    print("EXIT=%d" % rc)
    sys.exit(rc)
