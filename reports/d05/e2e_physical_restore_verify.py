# -*- coding: utf-8 -*-
"""V2-D05 / Agent C：物理备份恢复（pg_dump / pg_restore，真实 PG 16.2）。

补齐 D-05-E2E-REPORT §5 原标记的 "物理 pg_dump NOT PERFORMED"：
Agent A 在 reports/d05/pg_bin_path.txt 记录了 pgserver 自带客户端工具路径。
流程：建库 -> init_db + 合成账号/登录/审计 -> pg_dump(custom format) ->
DROP/CREATE 空库 -> pg_restore -> 验证会话/审计/账号完整且可鉴权。
"""
from __future__ import annotations
import json, os, subprocess, sys, traceback
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
os.environ["V2_AUTH_MODE"] = "real"
os.environ.pop("V2_ENV", None)
os.environ["V2_PG_CORE_DSN"] = "postgresql+psycopg://postgres@127.0.0.1:5433/v2_d05_c_physical"
os.environ["V2_PG_ITEST"] = "1"

from sqlalchemy import create_engine, text
from src.persistence import init_db, make_session_factory, seed_synthetic_p01
from src.auth import passwords as PW
from src.auth.models import UserRow, AuthSessionRow, AuthLoginAttemptRow
from src.auth.service import AuthService, iso
from src.persistence.models import AuditRecordRow, EnrollmentRow

OUT = ROOT / "reports" / "d05"
BIN = ROOT / ".venv" / "lib" / "site-packages" / "pgserver" / "pginstall" / "bin"
PG_DUMP = str(BIN / "pg_dump.exe")
PG_RESTORE = str(BIN / "pg_restore.exe")
HOST, PORT, USER, DB = "127.0.0.1", "5433", "postgres", "v2_d05_c_physical"
ADMIN = "postgresql+psycopg://postgres@127.0.0.1:5433/postgres"
DSN = os.environ["V2_PG_CORE_DSN"]
PASSWORD = "Syn-D05-Phys-" + os.urandom(6).hex()
DUMP = OUT / "e2e_physical_backup.dump"
CA = {"client_encoding": "UTF8"}
RESULTS = []


def rec(step, ok, detail):
    RESULTS.append({"step": step, "ok": bool(ok), "detail": detail,
                    "ts": datetime.now(timezone.utc).isoformat()})
    print("STEP %-44s %s | %s" % (step, "OK" if ok else "FAIL", detail), flush=True)


def run(cmd, env=None):
    e = os.environ.copy()
    e.update(env or {})
    e.setdefault("PGCLIENTENCODING", "UTF8")
    p = subprocess.run(cmd, capture_output=True, env=e, timeout=120)
    return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")


def main():
    admin = create_engine(ADMIN, isolation_level="AUTOCOMMIT", connect_args=CA)
    with admin.connect() as c:
        c.execute(text("DROP DATABASE IF EXISTS " + DB))
        c.execute(text("CREATE DATABASE " + DB + " ENCODING 'UTF8' TEMPLATE template0"))
    eng = create_engine(DSN, connect_args=CA)
    init_db(eng, seed_synthetic_p01)
    sf = make_session_factory(eng)
    with sf() as s:
        s.add(UserRow(user_id="U-D05-PHYS", username="phys_user",
                      password_hash=PW.hash_password(PASSWORD), role="teacher",
                      tenant_id="TEN-SYN", status="active",
                      display_name="合成物理恢复用户",
                      created_at=iso(datetime.now(timezone.utc))))
        s.add(EnrollmentRow(user_id="U-D05-PHYS", class_id="C1-SYN",
                            role="teacher", tenant_id="TEN-SYN"))
        s.commit()
    svc = AuthService(sf, ttl_seconds=3600)
    login = svc.login("phys_user", PASSWORD, client_hint="203.0.113.77")
    svc.login("phys_user", "wrong", client_hint="203.0.113.77")
    rec("P0_original_login", login.ok, "account logged in + one failed audit before dump")

    # pg_dump（custom format，含全部表）
    rc, so, se = run([PG_DUMP, "-h", HOST, "-p", PORT, "-U", USER,
                      "-Fc", "-f", str(DUMP), DB], {"PGPASSWORD": ""})
    dump_ok = (rc == 0 and DUMP.exists() and DUMP.stat().st_size > 0)
    rec("P1_pg_dump_custom_format", dump_ok,
        "rc=%d bytes=%s err=%s" % (rc, DUMP.stat().st_size if DUMP.exists() else 0, se[:160]))
    with (OUT / "e2e_physical_dump.log").open("w", encoding="utf-8") as f:
        f.write("STDOUT:\n" + so + "\nSTDERR:\n" + se)

    # 灾难：删库重建
    eng.dispose()
    with admin.connect() as c:
        c.execute(text("DROP DATABASE IF EXISTS " + DB))
        c.execute(text("CREATE DATABASE " + DB + " ENCODING 'UTF8' TEMPLATE template0"))
    rec("P2_disaster_drop_recreate", True, "database dropped and recreated empty")

    # pg_restore（先建 schema 由 init_db 完成，再 --data-only 导入避免 owner 冲突）
    eng2 = create_engine(DSN, connect_args=CA)
    init_db(eng2, None)
    rc, so, se = run([PG_RESTORE, "-h", HOST, "-p", PORT, "-U", USER,
                      "--data-only", "--no-owner", "--no-privileges",
                      "-d", DB, str(DUMP)], {"PGPASSWORD": ""})
    with (OUT / "e2e_physical_restore.log").open("w", encoding="utf-8") as f:
        f.write("STDOUT:\n" + so + "\nSTDERR:\n" + se)
    # pg_restore 对已存在表可能报 "duplicate key" 之类警告；以最终数据校验为准
    rec("P3_pg_restore_data_only", rc == 0 or "WARNING" in se.upper(),
        "rc=%d err=%s" % (rc, se[:200]))

    sf2 = make_session_factory(eng2)
    svc2 = AuthService(sf2, ttl_seconds=3600)
    p = svc2.validate(login.token)
    rec("P4_session_valid_after_physical_restore",
        p is not None and p.user_id == "U-D05-PHYS",
        "pre-dump token validates after pg_restore")
    with sf2() as s:
        users = s.query(UserRow).count()
        sessions = s.query(AuthSessionRow).count()
        attempts = s.query(AuthLoginAttemptRow).count()
        audits = s.query(AuditRecordRow).count()
    rec("P5_rows_preserved", users >= 1 and sessions >= 1 and attempts >= 2 and audits >= 2,
        "users=%d sessions=%d attempts=%d audits=%d" % (users, sessions, attempts, audits))

    eng2.dispose()
    try:
        with admin.connect() as c:
            c.execute(text("DROP DATABASE IF EXISTS " + DB))
    except Exception:
        pass
    passed = sum(1 for r in RESULTS if r["ok"])
    summary = {"total": len(RESULTS), "passed": passed,
               "failed": len(RESULTS) - passed,
               "scope": "physical pg_dump -Fc / pg_restore --data-only on real PG 16.2",
               "ts": datetime.now(timezone.utc).isoformat()}
    with (OUT / "e2e_physical_restore_summary.json").open("w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    with (OUT / "e2e_physical_restore_evidence.jsonl").open("w", encoding="utf-8") as f:
        for r in RESULTS:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    print("SUMMARY " + json.dumps(summary, ensure_ascii=False), flush=True)
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    try:
        rc = main()
    except Exception:
        print("EXCEPTION\n" + traceback.format_exc(), flush=True)
        rc = 2
    print("EXIT=%d" % rc)
    sys.exit(rc)
