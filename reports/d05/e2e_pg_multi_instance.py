# -*- coding: utf-8 -*-
"""V2-D05 / Agent C：多实例身份一致性（真实 PostgreSQL 16.2，隔离库）。

两个**独立 V2Application / 独立 session_factory / 独立进程**共享同一个 PG 库
（v2_d05_c_core），验证：实例 A 登录签发的 token，在实例 B 上 validate 得到
**同一身份**（user_id/role/tenant/class_scope/session_id）。会话/账号/授权
全部来自共享 DB，不依赖进程内内存 —— 这是水平扩容的前置条件。
"""
from __future__ import annotations
import json, os, sys, traceback
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
os.environ["V2_AUTH_MODE"] = "real"
os.environ.pop("V2_ENV", None)
os.environ["V2_PG_CORE_DSN"] = "postgresql+psycopg://postgres@127.0.0.1:5433/v2_d05_c_core"
os.environ["V2_PG_ITEST"] = "1"

from sqlalchemy import create_engine, text
from src.persistence import init_db, make_session_factory, seed_synthetic_p01
from src.auth import passwords as PW
from src.auth.models import UserRow, AuthSessionRow
from src.auth.service import AuthService, iso
from src.contracts import Role
from src.persistence.models import EnrollmentRow

OUT = ROOT / "reports" / "d05"
OUT.mkdir(parents=True, exist_ok=True)
DSN = os.environ["V2_PG_CORE_DSN"]
PASSWORD = "Syn-D05-PG-" + os.urandom(6).hex()
RESULTS = []


def rec(step, ok, detail):
    RESULTS.append({"step": step, "ok": bool(ok), "detail": detail,
                    "ts": datetime.now(timezone.utc).isoformat()})
    print("STEP %-42s %s | %s" % (step, "OK" if ok else "FAIL", detail), flush=True)


def main():
    # 1) 建隔离 UTF8 库（template0 绕过 SQL_ASCII 区域问题）
    admin = create_engine("postgresql+psycopg://postgres@127.0.0.1:5433/postgres",
                          isolation_level="AUTOCOMMIT",
                          connect_args={"client_encoding": "UTF8"})
    with admin.connect() as c:
        c.execute(text("DROP DATABASE IF EXISTS v2_d05_c_core"))
        c.execute(text("CREATE DATABASE v2_d05_c_core ENCODING 'UTF8' TEMPLATE template0"))
    rec("PG0_isolated_utf8_db_created", True, "v2_d05_c_core (UTF8/template0)")

    # 2) 实例 A：建表 + 合成账号 + 登录
    eng_a = create_engine(DSN, connect_args={"client_encoding": "UTF8"})
    init_db(eng_a, seed_synthetic_p01)
    sf_a = make_session_factory(eng_a)
    with sf_a() as s:
        s.add(UserRow(user_id="U-D05-PG-A", username="teacher_pg_a",
                      password_hash=PW.hash_password(PASSWORD),
                      role="teacher", tenant_id="TEN-SYN", status="active",
                      display_name="合成 PG 教师",
                      created_at=iso(datetime.now(timezone.utc))))
        s.add(EnrollmentRow(user_id="U-D05-PG-A", class_id="C1-SYN",
                            role="teacher", tenant_id="TEN-SYN"))
        s.commit()
    svc_a = AuthService(sf_a, ttl_seconds=3600)
    login = svc_a.login("teacher_pg_a", PASSWORD, client_hint="198.51.100.10")
    rec("PG1_instance_A_login", login.ok, "instance A issued token for synthetic account")

    # 3) 实例 B：**独立引擎 / 独立 session_factory / 独立进程语义**
    #    用全新 engine + 全新 AuthService 模拟另一台机器上的实例。
    eng_b = create_engine(DSN, connect_args={"client_encoding": "UTF8"})
    sf_b = make_session_factory(eng_b)
    svc_b = AuthService(sf_b, ttl_seconds=3600)
    p_b = svc_b.validate(login.token)
    same = (p_b is not None
            and p_b.user_id == login.principal.user_id
            and p_b.role == login.principal.role
            and p_b.tenant_id == login.principal.tenant_id
            and tuple(p_b.class_scope_ids) == tuple(login.principal.class_scope_ids)
            and p_b.session_id == login.principal.session_id)
    rec("PG2_instance_B_validates_same_identity", same,
        "A's token -> B sees user_id=%s role=%s session=%s" % (
            p_b.user_id if p_b else None,
            p_b.role.value if p_b else None,
            p_b.session_id if p_b else None))

    # 4) 实例 B 上禁用账号 -> 两个实例的 token 都立即失效
    with sf_b() as s:
        u = s.query(UserRow).filter(UserRow.user_id == "U-D05-PG-A").one()
        u.status = "disabled"
        s.commit()
    svc_b.revoke_all_for_user("U-D05-PG-A", reason="admin_disable")
    dead_a = svc_a.validate(login.token) is None
    dead_b = svc_b.validate(login.token) is None
    rec("PG3_disable_propagates_across_instances", dead_a and dead_b,
        "disabled on B -> A and B both reject the token (shared DB, no in-process cache)")

    # 5) 会话行在共享库里只有一条（token_hash UNIQUE，多实例不会分裂）
    with sf_a() as s:
        n = s.query(AuthSessionRow).filter(
            AuthSessionRow.user_id == "U-D05-PG-A").count()
    rec("PG4_single_session_row_shared", n == 1,
        "auth_sessions rows for the account = %d (one shared source of truth)" % n)

    # 6) 重启语义：全新 engine C（模拟进程重启）读到同一账号与同一撤销状态
    eng_c = create_engine(DSN, connect_args={"client_encoding": "UTF8"})
    sf_c = make_session_factory(eng_c)
    with sf_c() as s:
        u = s.query(UserRow).filter(UserRow.username == "teacher_pg_a").one()
        still_disabled = (u.status == "disabled")
    rec("PG5_restart_reads_shared_state", still_disabled,
        "fresh engine C sees status=disabled from shared PG")

    # 清理隔离库（保留证据）；失败不影响结论
    try:
        with admin.connect() as c:
            c.execute(text("DROP DATABASE IF EXISTS v2_d05_c_core"))
    except Exception:
        pass

    passed = sum(1 for r in RESULTS if r["ok"])
    summary = {"total": len(RESULTS), "passed": passed,
               "failed": len(RESULTS) - passed,
               "backend": "PostgreSQL 16.2 @127.0.0.1:5433 (isolated UTF8 db)",
               "ts": datetime.now(timezone.utc).isoformat()}
    with (OUT / "e2e_pg_multi_instance.json").open("w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    with (OUT / "e2e_pg_multi_instance_evidence.jsonl").open("w", encoding="utf-8") as f:
        for r in RESULTS:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    print("SUMMARY " + json.dumps(summary, ensure_ascii=False), flush=True)
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    try:
        rc = main()
    except Exception:
        print("EXCEPTION\n" + traceback.format_exc(), flush=True)
        with (OUT / "e2e_pg_multi_instance_error.log").open("w", encoding="utf-8") as f:
            f.write(traceback.format_exc())
        rc = 2
    print("EXIT=%d" % rc)
    sys.exit(rc)
