"""数据库目标解析：SQLite（本地替代）或真实 PostgreSQL（第九轮）。

business problem
----------------
第九轮之前所有路径都硬编码 `sqlite:///<file>`。要跑真实 PostgreSQL 集成测试，
必须有一个**单一**地方决定「这次到底连哪个数据库」，而且默认行为必须与之前
逐字一致（212 个既有测试不允许被改动）。

设计
----
* 默认（不设任何环境变量）：SQLite 文件，行为与第八轮完全相同。
* 设置环境变量后才切 PostgreSQL：
    V2_PG_CORE_DSN  → 核心域（训练事实 / TrainingRun / 困难记录）
    V2_PG_BIZ_DSN   → 业务域（异常上报 / 预约 / 设备 / 教师核验）
    V2_PG_CKPT_DSN  → LangGraph Checkpoint（PostgresSaver）
* 三个变量互相独立：只设 CKPT 就是「SQLite 业务库 + PG checkpoint」，
  这对验证「Checkpoint 真的落在 PostgreSQL」很有用。

安全
----
describe() 会脱敏密码：只返回 backend / host / port / database，永不回显口令。
"""
from __future__ import annotations

import os
import re
from typing import Dict, Optional

CORE_DSN_ENV = "V2_PG_CORE_DSN"
BIZ_DSN_ENV = "V2_PG_BIZ_DSN"
CKPT_DSN_ENV = "V2_PG_CKPT_DSN"

_PG_PREFIXES = ("postgresql://", "postgresql+psycopg://", "postgres://")


def is_postgres(url: Optional[str]) -> bool:
    """True for a PostgreSQL DSN (psycopg v3)."""
    return bool(url) and str(url).startswith(_PG_PREFIXES)


def sqlite_url(path: str) -> str:
    """Same conversion the Phase 01 code used: backslashes become slashes."""
    return "sqlite:///" + str(path).replace(chr(92), "/")


def _env(name: str) -> Optional[str]:
    """Empty string counts as unset (a common `set VAR=` foot-gun on Windows)."""
    v = os.environ.get(name)
    if v is None:
        return None
    v = v.strip()
    return v or None


def core_url(db_path: str) -> str:
    """Core domain URL: V2_PG_CORE_DSN wins, otherwise the SQLite file."""
    return _env(CORE_DSN_ENV) or sqlite_url(db_path)


def core_backend() -> str:
    """Which backend the CORE domain resolves to: 'sqlite' or 'postgresql'.

    One resolver, no guessing: this is the same precedence used by core_url()
    (V2_PG_CORE_DSN wins, otherwise SQLite). Used by the demo-seed safety gate,
    which must never infer the backend from anything else.
    """
    return "postgresql" if is_postgres(_env(CORE_DSN_ENV)) else "sqlite"


def backend_of(session) -> Optional[str]:
    """Backend of an EXISTING session's bind (ground truth), or None.

    A test can open a temp SQLite file while V2_PG_CORE_DSN is set in the
    environment; the live engine is then the authoritative answer, so prefer
    this over the environment when a session exists.
    """
    if session is None:
        return None
    try:
        url = str(session.get_bind().url)
    except Exception:
        return None
    return "postgresql" if is_postgres(url) else "sqlite"


def business_url(db_path: str) -> str:
    """Business domain URL: V2_PG_BIZ_DSN wins, otherwise <db_path>-bus.db.

    The business domain deliberately has its OWN base/DSN (separate bounded
    context, no cross-DB foreign keys) - see src/business/db.py.
    """
    return _env(BIZ_DSN_ENV) or sqlite_url(str(db_path) + "-bus.db")


def checkpoint_ref(ckpt_path: str) -> str:
    """Checkpoint target: a DSN, or a SQLite file path (unchanged default).

    Note the return type is a *path* unless V2_PG_CKPT_DSN is set; the caller
    (src/agent/checkpointer.py) decides which saver class to build.
    """
    dsn = _env(CKPT_DSN_ENV)
    if dsn:
        return dsn
    return str(ckpt_path)


def redact_dsn(url: str) -> Dict[str, object]:
    """Describe a DSN WITHOUT its password (never log credentials)."""
    if not is_postgres(url):
        return {"backend": "sqlite", "target": str(url)}
    m = re.match(r"^[a-z0-9+]+://([^:/@]+)(?::[^@]*)?@([^:/]+):(\d+)/([^?]+)", str(url))
    if not m:
        return {"backend": "postgresql", "target": "<unparsed>"}
    return {"backend": "postgresql", "user": m.group(1), "host": m.group(2),
            "port": int(m.group(3)), "database": m.group(4)}


def describe() -> Dict[str, object]:
    """What the running process is actually pointed at (safe for /api/health)."""
    core = _env(CORE_DSN_ENV)
    biz = _env(BIZ_DSN_ENV)
    ckpt = _env(CKPT_DSN_ENV)
    return {
        "core": redact_dsn(core) if core else {"backend": "sqlite"},
        "business": redact_dsn(biz) if biz else {"backend": "sqlite"},
        "checkpoint": redact_dsn(ckpt) if ckpt else {"backend": "sqlite"},
        "postgres_configured": bool(core or biz or ckpt),
        "env_names": [CORE_DSN_ENV, BIZ_DSN_ENV, CKPT_DSN_ENV],
    }
