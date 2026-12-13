# -*- coding: utf-8 -*-
"""Agent A / V2-D05: shared DSN + scratch-DB helpers for real-PG evidence scripts.

NEVER contains a credential. The full DSN is read at runtime from the temp
state file written by scripts/d05_pg_server.py (outside the repository).
All business databases are created as UTF8 from template0, because the
Windows Chinese locale workaround leaves the maintenance DB as SQL_ASCII.

CLI:
    python scripts/d05_pg_env.py dsn                     # print full DSN (for env)
    python scripts/d05_pg_env.py create NAME            # drop+create UTF8 scratch DB
    python scripts/d05_pg_env.py drop NAME              # drop scratch DB
    python scripts/d05_pg_env.py urls NAME              # print core/biz/ckpt URLs
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

STATE_FILE = Path(tempfile.gettempdir()) / "d05_pg_isolated" / "d05_pg_state.json"


def _s(v):
    """psycopg returns bytes for SQL_ASCII connections; normalise to str."""
    return v.decode("utf-8", errors="replace") if isinstance(v, bytes) else v


def state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    for key in ("V2_PG_MIG_DSN", "V2_PG_CKPT_DSN", "V2_PG_CORE_DSN"):
        val = (os.environ.get(key) or "").strip()
        if val:
            return {"dsn": plain(val)}
    raise SystemExit("no isolated PG state: run scripts/d05_pg_server.py start")


def dsn(db=None):
    st = state()
    base = st["dsn"].rsplit("/", 1)[0]
    return base + "/" + (db or "postgres")


def plain(url):
    return url.replace("postgresql+psycopg://", "postgresql://").replace(
        "postgres://", "postgresql://")


def sa(url):
    return plain(url).replace("postgresql://", "postgresql+psycopg://", 1)


def admin_exec(sql, params=None):
    import psycopg
    with psycopg.connect(dsn("postgres"), autocommit=True) as c:
        cur = c.execute(sql, params or ())
        return cur.fetchall() if cur.description else []


def create_db(name):
    """DROP IF EXISTS + CREATE UTF8 FROM template0 (real PostgreSQL DDL)."""
    admin_exec('DROP DATABASE IF EXISTS "%s" WITH (FORCE)' % name)
    admin_exec("CREATE DATABASE \"%s\" ENCODING 'UTF8' TEMPLATE template0" % name)
    enc = _s(admin_exec(
        "SELECT pg_encoding_to_char(encoding) FROM pg_database WHERE datname = %s",
        (name,))[0][0])
    return {"name": name, "encoding": enc, "dsn": dsn(name), "sa_url": sa(dsn(name))}


def drop_db(name):
    admin_exec('DROP DATABASE IF EXISTS "%s" WITH (FORCE)' % name)


def tables(url):
    import psycopg
    with psycopg.connect(plain(url)) as c:
        rows = c.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema='public' ORDER BY 1").fetchall()
        return [_s(r[0]) for r in rows]


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "dsn"
    if cmd == "dsn":
        print(dsn(sys.argv[2] if len(sys.argv) > 2 else None))
    elif cmd == "create":
        print(json.dumps({k: v for k, v in create_db(sys.argv[2]).items()
                          if k != "dsn"}, indent=2))
    elif cmd == "drop":
        drop_db(sys.argv[2])
        print("DROPPED " + sys.argv[2])
    elif cmd == "urls":
        n = sys.argv[2]
        print(json.dumps({
            "V2_PG_MIG_DSN": dsn("postgres"),
            "V2_PG_CORE_DSN": sa(dsn(n + "_core")),
            "V2_PG_BIZ_DSN": sa(dsn(n + "_biz")),
            "V2_PG_CKPT_DSN": dsn(n + "_core"),
        }, indent=2))
    else:
        raise SystemExit("unknown command: " + cmd)
