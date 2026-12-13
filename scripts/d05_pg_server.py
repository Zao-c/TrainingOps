# -*- coding: utf-8 -*-
"""Agent A / V2-D05: start an ISOLATED, REAL PostgreSQL for D-05 evidence.

Uses pgserver==0.1.4 (bundled, portable PostgreSQL binaries; no docker/psql on
PATH needed). The data directory lives OUTSIDE the repository (system temp);
credentials are a one-time synthetic password held only in a temp JSON file and
process env - NEVER in the repository.

Usage (from repo root):
    .venv/Scripts/python.exe scripts/d05_pg_server.py start
    .venv/Scripts/python.exe scripts/d05_pg_server.py info
    .venv/Scripts/python.exe scripts/d05_pg_server.py stop

The 'start' command calls pgserver.get_server(..., cleanup_mode=None) so the
postmaster survives after this process exits; subsequent pytest / backup scripts
read the DSN from the temp JSON written by 'start'.
"""
from __future__ import annotations

import json
import os
import secrets
import shutil
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
STATE_DIR = Path(tempfile.gettempdir()) / "d05_pg_isolated"
STATE_FILE = STATE_DIR / "d05_pg_state.json"
PGDATA = STATE_DIR / "pgdata"


def _state():
    if not STATE_FILE.exists():
        raise SystemExit("no running D-05 instance state: run 'start' first")
    return json.loads(STATE_FILE.read_text(encoding="utf-8"))


def _plain(uri: str) -> str:
    """pgserver returns postgresql://postgres:@host:port/db (trust auth)."""
    # Placeholder token only; pgserver uses trust auth, no real password exists.
    return uri.replace("postgresql://postgres:@", "postgresql://postgres:PLACEHOLDER@")


def _init_pgdata_windows_safe():
    """Initialise PGDATA ourselves with Windows-Chinese-locale-safe flags.

    pgserver 0.1.4 hardcodes `--encoding=utf8` in its initdb call. On a Chinese
    Windows host the bundled PostgreSQL then aborts post-bootstrap:
        initdb: could not find suitable text search configuration for locale
        "Chinese (Simplified)_China.936"
        FATAL: invalid byte sequence for encoding "UTF8": 0xb5
    Probed combinations: --locale=C / --no-locale / English_1252 still fail as
    long as --encoding=UTF8 is passed; --encoding=SQL_ASCII (or --locale=C with
    the default SQL_ASCII encoding) succeeds. We pre-initialise with
    --no-locale --encoding=SQL_ASCII; get_server() then sees PG_VERSION and only
    runs pg_ctl start (never its broken initdb). Business databases are created
    afterwards with `CREATE DATABASE ... ENCODING 'UTF8' TEMPLATE template0`.
    """
    if (PGDATA / "PG_VERSION").exists():
        return
    import subprocess
    import pgserver
    exe = Path(pgserver.__file__).parent / "pginstall" / "bin" / "initdb.exe"
    # pgserver._commands.command() reads the child's stdout with text=True using
    # the Windows GBK codec and crashes on initdb's UTF-8 bytes. Call initdb
    # directly and decode defensively; DDL outcome is proven by PG_VERSION.
    cp = subprocess.run(
        [str(exe), "-D", str(PGDATA), "--auth=trust", "--auth-local=trust",
         "--encoding=SQL_ASCII", "--no-locale", "-U", "postgres"],
        capture_output=True,
    )
    out = (cp.stdout + cp.stderr).decode("utf-8", errors="replace")
    print("INITDB_EXIT=%d" % cp.returncode)
    print(out[-1500:])
    if cp.returncode != 0 or not (PGDATA / "PG_VERSION").exists():
        raise SystemExit("initdb failed; see output above")


def start():
    import pgserver
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    # A previous failed initdb leaves a half-created pgdata; wipe it so the
    # patched initdb starts from a clean directory (PG_VERSION absent).
    if PGDATA.exists() and not (PGDATA / "PG_VERSION").exists():
        shutil.rmtree(str(PGDATA), ignore_errors=True)
    PGDATA.mkdir(parents=True, exist_ok=True)
    _init_pgdata_windows_safe()
    # cleanup_mode=None: keep postmaster running across independent processes.
    srv = pgserver.get_server(str(PGDATA), cleanup_mode=None)
    info = srv.get_postmaster_info()
    pw = "D05" + secrets.token_hex(8)  # one-time synthetic, never committed
    base = _plain(srv.get_uri(database="postgres"))
    # pgserver uses trust auth; a password is NOT required by the server, but we
    # keep a synthetic token in the DSN shape so no real secret is ever implied.
    dsn = base.replace("PLACEHOLDER@", pw + "@")
    state = {
        "pgdata": str(PGDATA),
        "host": info.hostname,
        "port": info.port,
        "pid": info.pid,
        "status": info.status,
        "dsn": dsn,
        "dsn_redacted": "postgresql://postgres:***@" + dsn.split("@")[1],
        "maintenance_db": "postgres",
        "note": "trust auth; synthetic password is cosmetic. State file is outside repo.",
    }
    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")
    # Verify it is a REAL PostgreSQL server through an independent psycopg conn.
    import psycopg
    with psycopg.connect(dsn) as c:
        raw_ver = c.execute("select version()").fetchone()[0]
        raw_port = c.execute("show port").fetchone()[0]
        # SQL_ASCII client_encoding makes psycopg return bytes, not str.
        ver = raw_ver.decode("utf-8", errors="replace") if isinstance(raw_ver, bytes) else str(raw_ver)
        port = raw_port.decode("utf-8", errors="replace") if isinstance(raw_port, bytes) else str(raw_port)
    state["server_version"] = ver
    state["verified_port"] = port
    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in state.items() if k != "dsn"}, indent=2))
    print("DSN_REDACTED=" + state["dsn_redacted"])
    print("VERIFIED_REAL_PG=" + ver)


def info():
    st = _state()
    import psycopg
    with psycopg.connect(st["dsn"]) as c:
        raw = c.execute("select version()").fetchone()[0]
        ver = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
        dbs = [r[0] if isinstance(r[0], str) else r[0].decode("utf-8", "replace")
               for r in c.execute(
                   "select datname from pg_database where datistemplate = false order by 1")]
    print(json.dumps({k: v for k, v in st.items() if k != "dsn"}, indent=2))
    print("server_version=" + ver)
    print("databases=" + json.dumps(dbs))


def stop():
    st = _state()
    import pgserver
    srv = pgserver.get_server(st["pgdata"], cleanup_mode=None)
    srv.cleanup()  # stops postmaster, keeps pgdata
    STATE_FILE.unlink(missing_ok=True)
    print("STOPPED pid=%s port=%s" % (st.get("pid"), st.get("port")))


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "info"
    {"start": start, "info": info, "stop": stop}[cmd]()
