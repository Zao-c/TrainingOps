"""Schema versioning for both bounded contexts (Round 10 / A2).

Problem this solves
-------------------
Until round 9 every schema came from `Base.metadata.create_all()`. That is fine
for a brand-new file and useless for a database that already holds rows: adding a
column silently does nothing, and there is no record of which DDL has been
applied. Production work needs *versioned* migrations with an explicit history.

Design
------
* Two independent histories, one per bounded context, because they own separate
  DeclarativeBases and must never authorise each other's DDL:
      core      -> alembic_version_core
      business  -> alembic_version_business
* The URL is never committed. It is resolved through src/persistence/target.py,
  so `V2_PG_CORE_DSN` / `V2_PG_BIZ_DSN` decide PostgreSQL, and an absent
  variable keeps the old SQLite behaviour (every pre-round-10 test unaffected).
* `create_all` is intentionally NOT removed. It remains the bootstrap for
  throwaway SQLite databases and tests; `upgrade()` is what a real PostgreSQL
  deployment runs, and `stamp_baseline()` adopts a database that was created by
  create_all before migrations existed.
"""
from __future__ import annotations

import os
import re
from typing import Dict, List, Optional

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine, inspect, text

from . import target as TGT

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
KINDS = ("core", "business")
VERSION_TABLE = {"core": "alembic_version_core", "business": "alembic_version_business"}


def _config(kind: str, url: str) -> Config:
    if kind not in KINDS:
        raise ValueError("kind must be one of %r, got %r" % (KINDS, kind))
    cfg = Config(os.path.join(ROOT, "alembic.ini"))
    cfg.set_main_option("script_location", os.path.join(ROOT, "migrations"))
    # One revision directory per context. Set here (not only in env.py) so that
    # read-only helpers like history() find the same scripts as upgrade().
    cfg.set_main_option("version_locations",
                        os.path.join(ROOT, "migrations", "versions", kind))
    cfg.attributes["db"] = kind
    cfg.attributes["url"] = url
    return cfg


def resolve_url(kind: str, db_path: Optional[str] = None) -> str:
    """Same single resolver the application uses; no second source of truth."""
    if kind == "core":
        return TGT.core_url(db_path or os.path.join(ROOT, "v2.db"))
    return TGT.business_url(db_path or os.path.join(ROOT, "v2.db"))


def current_revision(kind: str, url: Optional[str] = None) -> Optional[str]:
    """Applied revision, or None when the version table does not exist yet."""
    url = url or resolve_url(kind)
    eng = create_engine(url)
    try:
        table = VERSION_TABLE[kind]
        insp = inspect(eng)
        if table not in insp.get_table_names():
            return None
        with eng.connect() as conn:
            row = conn.execute(text('SELECT version_num FROM "%s"' % table)).first()
            return None if row is None else str(row[0])
    finally:
        eng.dispose()


def upgrade(kind: str, url: Optional[str] = None, revision: str = "head") -> str:
    """Apply all pending migrations. Raises on failure, leaving the DB as-is."""
    url = url or resolve_url(kind)
    command.upgrade(_config(kind, url), revision)
    return current_revision(kind, url) or ""


def downgrade(kind: str, url: Optional[str] = None, revision: str = "-1") -> str:
    url = url or resolve_url(kind)
    command.downgrade(_config(kind, url), revision)
    return current_revision(kind, url) or ""


#: 当前版本应有的占用索引定义（表达式键：设备取 equipment_id，非设备取 resource_id）。
#: 与 src/business/models.py 的 uq_booking_hold 保持一致，此处内联一份是因为
#: 迁移/修复必须在应用代码演进后仍能独立重放。
_HOLD_KEY_EXPR = "(CASE WHEN equipment_id = '' THEN resource_id ELSE equipment_id END)"
_HOLD_WHERE = "status IN ('pending','approved','in_use','completed')"
_HOLD_STATUSES = frozenset(re.findall(r"'([^']+)'", _HOLD_WHERE))

# Only revisions with a documented booking hold constraint are repairable.
# An older, unversioned or unfamiliar schema must be left as it is.
_LEGACY_HOLD_REVISIONS = frozenset({"a4c1b2d3e5f6", "d7b3e91c4a28"})
_EXPRESSION_HOLD_REVISION = "e2a7c15d9b43"
#: 不改变 bookings 索引形态的后续修订。修复脚本只关心「索引长什么样」，
#: 与「当前是哪个修订」无关；但白名单是刻意的摩擦：新增迁移时若动了索引，
#: 必须回来更新这里，而不是让未知修订默默走过。
_HOLD_SHAPE_UNCHANGED_REVISIONS = frozenset({"f3a9c2d18574", "c5b7d20e9a41"})

#: 降级过程中可能残留的临时索引名。repair 必须把它们清理掉：
#: 两条约束并存时，旧的两列索引会把「不同工位同刻」当成同一个 ('', slot) 键，
#: 导致一笔成功、一笔 FAIL_DB（TA-17 验收实测）。
_LEGACY_HOLD_INDEX = "uq_booking_hold_legacy"


def _index_names(conn, dialect: str) -> Dict[str, str]:
    """返回 {索引名: 定义文本}，用于判断存在性与形态。"""
    if dialect == "postgresql":
        rows = conn.execute(text(
            "SELECT c.relname, pg_get_indexdef(i.indexrelid) "
            "FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
            "WHERE i.indrelid = to_regclass('bookings') "
            "AND c.relname LIKE 'uq_booking_hold%'"
        )).fetchall()
    else:
        rows = conn.execute(text(
            "SELECT name, sql FROM sqlite_master "
            "WHERE type='index' AND tbl_name='bookings' AND name LIKE 'uq_booking_hold%'"
        )).fetchall()
    return {row[0]: (row[1] or "") for row in rows}


def _matches_hold_shape(definition: str, *, expression: bool) -> bool:
    keys, _, predicate = " ".join(definition.lower().split()).partition(" where ")
    if not keys.startswith("create unique index ") or (
            frozenset(re.findall(r"'([^']+)'", predicate)) != _HOLD_STATUSES):
        return False
    keys = keys.replace(" ", "")
    if expression:
        return ("casewhen" in keys and "thenresource_idelseequipment_idend" in keys
                and keys.endswith(",time_slot)"))
    return keys.endswith("(equipment_id,time_slot)")


def repair_hold_index(kind: str, url: Optional[str] = None) -> str:
    """Restore the single booking hold index required by the applied revision."""
    if kind != "business":
        raise ValueError("repair_hold_index only applies to the business context")
    url = url or resolve_url(kind)
    eng = create_engine(url)
    dialect = eng.dialect.name
    recreated = cleaned = False
    try:
        with eng.begin() as conn:
            if dialect == "sqlite":
                # sqlite3's legacy mode does not start a transaction for DDL.
                # If the replacement fails, roll back the removal of the old index.
                conn.exec_driver_sql("BEGIN IMMEDIATE")
            schema = inspect(conn)
            if dialect == "postgresql" and schema.has_table("bookings"):
                # Serialize repair with other writers and schema changes.
                conn.exec_driver_sql("LOCK TABLE bookings IN SHARE ROW EXCLUSIVE MODE")
            migration = MigrationContext.configure(conn, opts={"version_table": VERSION_TABLE[kind]})
            revision = migration.get_current_revision()
            expression = (revision == _EXPRESSION_HOLD_REVISION
                          or revision in _HOLD_SHAPE_UNCHANGED_REVISIONS)
            if not expression and revision not in _LEGACY_HOLD_REVISIONS:
                raise ValueError(f"booking hold index repair does not support revision {revision or 'unversioned'}")

            required = {"equipment_id", "time_slot", "status"}
            if expression:
                required.update(("resource_id", "booking_date"))
            columns = {column["name"] for column in schema.get_columns("bookings")} if schema.has_table("bookings") else set()
            missing = required - columns
            if missing:
                raise ValueError(f"bookings schema does not match revision {revision}: missing {', '.join(sorted(missing))}")

            names = _index_names(conn, dialect)
            main_def = names.get("uq_booking_hold", "")
            if not _matches_hold_shape(main_def, expression=expression):
                if main_def:
                    conn.exec_driver_sql("DROP INDEX uq_booking_hold")
                key = _HOLD_KEY_EXPR if expression else "equipment_id"
                conn.exec_driver_sql(
                    f"CREATE UNIQUE INDEX uq_booking_hold ON bookings ({key}, time_slot) "
                    f"WHERE {_HOLD_WHERE}")
                recreated = True
            if _LEGACY_HOLD_INDEX in names:
                conn.exec_driver_sql(f"DROP INDEX {_LEGACY_HOLD_INDEX}")
                cleaned = True
    finally:
        eng.dispose()
    if recreated and cleaned:
        return "recreated+cleaned"
    if recreated:
        return "recreated"
    if cleaned:
        return "cleaned"
    return "already present"


def stamp_baseline(kind: str, url: Optional[str] = None) -> str:
    """Adopt a schema that was created by create_all() before migrations existed.

    This writes ONLY the version row - it never runs DDL - so a pre-existing
    database keeps its data and simply becomes "known" to Alembic.
    """
    url = url or resolve_url(kind)
    command.stamp(_config(kind, url), "head")
    return current_revision(kind, url) or ""


def history(kind: str, url: Optional[str] = None) -> List[Dict[str, str]]:
    """Revision list (newest first) - read-only, safe to call in tests."""
    from alembic.script import ScriptDirectory

    cfg = _config(kind, url or resolve_url(kind))
    scripts = ScriptDirectory.from_config(cfg)
    out: List[Dict[str, str]] = []
    for rev in scripts.walk_revisions():
        out.append({"revision": rev.revision,
                    "down_revision": rev.down_revision or "",
                    "doc": (rev.doc or "").strip().splitlines()[0] if rev.doc else ""})
    return out


def describe(db_path: Optional[str] = None) -> Dict[str, object]:
    """Non-secret status for /api/health and the demo page."""
    out: Dict[str, object] = {}
    for kind in KINDS:
        url = resolve_url(kind, db_path)
        try:
            rev = current_revision(kind, url)
            head = history(kind, url)[0]["revision"] if history(kind, url) else ""
            out[kind] = {"revision": rev, "head": head, "at_head": rev == head,
                         "url": TGT.redact_dsn(url)}
        except Exception as exc:  # never let a health check crash the server
            out[kind] = {"error": type(exc).__name__ + ": " + str(exc)[:200]}
    return out
