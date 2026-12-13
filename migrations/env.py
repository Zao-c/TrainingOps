"""Alembic environment for the two V2 bounded contexts (Round 10 / A2).

Why this file is not the stock template
---------------------------------------
V2 has TWO independent schema histories that must never share a version table:

    core      src/persistence/models.py  (Agent / training facts)
    business  src/business/models.py     (anomaly / verification / booking)

Both may even live in the SAME PostgreSQL database (v2_pg_itest today), so the
version table name is per-context: alembic_version_core / alembic_version_business.
Sharing one alembic_version table would let one context's revision silently
authorise the other's DDL.

The connection URL is injected through config.attributes (never a committed
alembic.ini value), because the repository must not contain credentials.
"""
import os
import sys

from alembic import context
from sqlalchemy import create_engine, pool

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

CONFIG = context.config
# Resolution order: programmatic attributes (src/persistence/migrate.py) ->
# `-x db=...` command line (autogenerate from the shell) -> default "core".
_XARGS = context.get_x_argument(as_dictionary=True) if hasattr(context, "get_x_argument") else {}
KIND = CONFIG.attributes.get("db") or _XARGS.get("db") or "core"

# One revision directory per bounded context, so `alembic history` for the
# core schema can never show a business revision (and vice versa).
_HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG.set_main_option("version_locations",
                       os.path.join(_HERE, "versions", str(KIND)))

# --- resolve metadata + version table for this bounded context -------------
if KIND == "core":
    from src.persistence.db import Base as TargetBase
    VERSION_TABLE = "alembic_version_core"
elif KIND == "business":
    from src.business.db import Base as TargetBase
    VERSION_TABLE = "alembic_version_business"
else:  # pragma: no cover - defensive: a typo must not silently pick core
    raise SystemExit("unknown -x db=%r (expected core|business)" % (KIND,))

TARGET_METADATA = TargetBase.metadata


def _url() -> str:
    """URL resolution order: explicit attribute -> env var -> SQLite default."""
    url = CONFIG.attributes.get("url") or _XARGS.get("url")
    if url:
        return str(url)
    if KIND == "core":
        from src.persistence.target import CORE_DSN_ENV
        env_url = os.environ.get(CORE_DSN_ENV, "")
    else:
        from src.persistence.target import BIZ_DSN_ENV
        env_url = os.environ.get(BIZ_DSN_ENV, "")
    if env_url:
        return env_url
    raise SystemExit(
        "no database URL for %s: pass it through config.attributes['url'] "
        "or set %s" % (KIND, "V2_PG_CORE_DSN" if KIND == "core" else "V2_PG_BIZ_DSN"))


#: Tables this bounded context does NOT own. LangGraph's own Checkpoint tables
#: and the other context's version table live in the same physical database, so
#: autogenerate must ignore them - otherwise it would generate DROP TABLE for
#: data that belongs to somebody else.
FOREIGN_PREFIXES = ("checkpoint_", "checkpoints", "alembic_version_")


ALL_VERSION_TABLES = ("alembic_version_core", "alembic_version_business")


def _include_object(obj, name, type_, reflected, compare_to):
    if type_ == "table":
        if name in ALL_VERSION_TABLES:
            return False
        if str(name).startswith(FOREIGN_PREFIXES):
            return False
    return True


def run_migrations_offline() -> None:
    context.configure(url=_url(), target_metadata=TARGET_METADATA,
                      literal_binds=True, version_table=VERSION_TABLE,
                      compare_type=True, include_object=_include_object)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    url = _url()
    connectable = create_engine(url, poolclass=pool.NullPool)
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=TARGET_METADATA,
            version_table=VERSION_TABLE,
            compare_type=True,
            include_object=_include_object,
            # SQLite cannot ALTER TABLE in place; batch mode rewrites the table.
            render_as_batch=str(url).startswith("sqlite"),
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
