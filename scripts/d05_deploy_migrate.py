# -*- coding: utf-8 -*-
"""V2-D05 / Agent B: one-shot Alembic migration runner for containers / CI.

Execute on a host WITH a real PostgreSQL (compose service "db"):
    python scripts/d05_deploy_migrate.py

Steps (real logs + REAL exit codes, never softened):
  1. Idempotently create the auxiliary databases v2biz / v2ckpt from the
     maintenance DSN (V2_PG_MIG_DSN). Existing databases are left untouched.
  2. Alembic upgrade BOTH bounded contexts via the repository CLI
     (scripts/migrate.py upgrade --kind core|business). This uses migrations/env.py
     with separate version tables alembic_version_core / _business and resolves the
     URL through the SAME single resolver as the app (V2_PG_*_DSN).
  3. Print non-secret migration status (scripts/migrate.py status).

A failure in ANY step exits 1 with the traceback intact. A half-applied
migration is never reported as success. No credential is printed: DSNs are
only ever passed to the engine/psycopg, never to stdout or the log helper.
"""
from __future__ import annotations

import os
import subprocess
import sys
import traceback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from scripts import d05_deploy_log as OPS  # noqa: E402

AUX_DATABASES = ("v2biz", "v2ckpt")


def _plain(url: str) -> str:
    """psycopg.connect() rejects SQLAlchemy's '+psycopg' driver suffix."""
    return (str(url).replace("postgresql+psycopg://", "postgresql://")
                    .replace("postgres://", "postgresql://"))


def ensure_databases() -> None:
    """CREATE DATABASE for the business + checkpoint targets, idempotently."""
    mig = os.environ.get("V2_PG_MIG_DSN")
    if not mig:
        raise RuntimeError("V2_PG_MIG_DSN is required (maintenance DB, e.g. .../postgres)")
    import psycopg
    conn = psycopg.connect(_plain(mig), autocommit=True)
    try:
        with conn.cursor() as cur:
            for name in AUX_DATABASES:
                cur.execute("SELECT 1 FROM pg_database WHERE datname=%s", (name,))
                if cur.fetchone():
                    OPS.emit("db_exists", database=name, action="skipped")
                else:
                    # CREATE DATABASE cannot run inside a transaction block;
                    # autocommit=True above is what makes this legal.
                    cur.execute('CREATE DATABASE "%s"' % name)
                    OPS.emit("db_created", database=name, action="created")
    finally:
        conn.close()


def run_cli(*args: str) -> None:
    """Run a repository CLI command, preserve stdout/stderr + exit code."""
    cmd = [sys.executable, os.path.join(ROOT, "scripts", "migrate.py"), *args]
    OPS.emit("cli_start", argv=" ".join(args))
    proc = subprocess.run(cmd, cwd=ROOT)
    if proc.returncode != 0:
        raise RuntimeError("migrate.py %s exited %d" % (" ".join(args), proc.returncode))


def main() -> int:
    try:
        ensure_databases()
        run_cli("upgrade", "--kind", "core")
        run_cli("upgrade", "--kind", "business")
        run_cli("status")
        OPS.emit("migrate_done", kinds=["core", "business"], status="success")
        return 0
    except Exception as exc:
        OPS.emit("migrate_failed", level="ERROR", error=type(exc).__name__,
                 detail=str(exc)[:300])
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
