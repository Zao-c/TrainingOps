"""Append-only source events and a separately writable profile projection."""
from __future__ import annotations

import json
from contextlib import contextmanager, nullcontext
from hashlib import sha256
from threading import RLock
from weakref import WeakKeyDictionary

from pydantic import ValidationError
from sqlalchemy import Column, MetaData, String, Table, Text, and_, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.pool import StaticPool

from .schemas import MemoryEvent, MemoryScope, StoredMemoryProfile


_metadata = MetaData()
_scope_fields = ("tenant_id", "user_id", "class_id")


def _scope_columns():
    return [Column(field, String(128), primary_key=True) for field in _scope_fields]


_events = Table(
    "memory_events", _metadata, *_scope_columns(),
    Column("event_id", String(128), primary_key=True),
    Column("payload", Text, nullable=False),
    Column("sha256", String(64), nullable=False),
    sqlite_with_rowid=False,
)
_profiles = Table(
    "memory_profiles", _metadata, *_scope_columns(),
    Column("payload", Text, nullable=False),
)

# A shared in-memory SQLite engine exposes one DBAPI connection to all threads.
_static_pool_locks = WeakKeyDictionary()
_static_pool_registry_lock = RLock()


class LedgerIntegrityError(RuntimeError):
    """An immutable row or a pinned ledger fingerprint failed verification."""


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _hash(text_value: str) -> str:
    return sha256(text_value.encode("utf-8")).hexdigest()


def _where(table, scope: MemoryScope):
    return and_(*(table.c[field] == getattr(scope, field) for field in _scope_fields))


class MemoryLedger:
    def __init__(self, engine: Engine):
        self.engine = engine
        self._dialect = engine.dialect.name
        if self._dialect not in {"sqlite", "postgresql"}:
            raise ValueError("memory ledger requires SQLite or PostgreSQL")
        self._pool_lock = nullcontext()
        if self._dialect == "sqlite" and isinstance(engine.pool, StaticPool):
            with _static_pool_registry_lock:
                self._pool_lock = _static_pool_locks.setdefault(engine, RLock())
        with self._transaction() as conn:
            _metadata.create_all(conn)
            self._install_guards(conn)

    def _install_guards(self, conn) -> None:
        if self._dialect == "sqlite":
            for operation in ("UPDATE", "DELETE"):
                conn.exec_driver_sql(f"""
                    CREATE TRIGGER IF NOT EXISTS memory_events_no_{operation.lower()}
                    BEFORE {operation} ON memory_events
                    BEGIN SELECT RAISE(ABORT, 'memory_events is append-only'); END
                """)
            # SQLite REPLACE may bypass DELETE triggers when recursive triggers are off.
            conn.exec_driver_sql("""
                CREATE TRIGGER IF NOT EXISTS memory_events_no_replace
                BEFORE INSERT ON memory_events
                WHEN EXISTS (SELECT 1 FROM memory_events WHERE tenant_id = NEW.tenant_id
                             AND user_id = NEW.user_id AND class_id = NEW.class_id
                             AND event_id = NEW.event_id)
                BEGIN SELECT RAISE(ABORT, 'memory event ID already exists'); END
            """)
            return
        conn.exec_driver_sql("""
            CREATE OR REPLACE FUNCTION reject_memory_event_mutation() RETURNS trigger AS $$
            BEGIN
                RAISE EXCEPTION 'memory_events is append-only';
            END;
            $$ LANGUAGE plpgsql
        """)
        conn.exec_driver_sql("""
            DO $$ BEGIN
                IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'memory_events_immutable'
                               AND tgrelid = 'memory_events'::regclass) THEN
                    CREATE TRIGGER memory_events_immutable BEFORE UPDATE OR DELETE OR TRUNCATE
                    ON memory_events FOR EACH STATEMENT EXECUTE FUNCTION reject_memory_event_mutation();
                END IF;
            END; $$
        """)

    @contextmanager
    def _transaction(self, scope: MemoryScope | None = None):
        with self._pool_lock, self.engine.begin() as conn:
            if self._dialect == "sqlite":
                conn.exec_driver_sql("BEGIN IMMEDIATE")
            else:
                lock = _json(scope.key()) if scope is not None else "memory-ledger-database-init"
                lock_id = int.from_bytes(sha256(lock.encode("utf-8")).digest()[:8], "big", signed=True)
                conn.execute(text("SELECT pg_advisory_xact_lock(:lock_id)"), {"lock_id": lock_id})
            yield conn

    def append(self, event: MemoryEvent) -> bool:
        """Trusted service ingress. Exact event retries are safe; ID reuse fails."""
        payload = _json(event.model_dump(mode="json"))
        digest = _hash(payload)
        with self._transaction(event) as conn:
            existing = conn.execute(select(_events.c.payload, _events.c.sha256).where(
                _where(_events, event), _events.c.event_id == event.event_id,
            )).one_or_none()
            if existing is not None:
                if (existing.payload, existing.sha256) == (payload, digest):
                    return False
                raise ValueError("memory event_id already exists with different content")
            conn.execute(_events.insert().values(
                **dict(zip(_scope_fields, event.key())), event_id=event.event_id,
                payload=payload, sha256=digest,
            ))
        return True

    @staticmethod
    def _rows(conn, scope: MemoryScope):
        rows = conn.execute(select(_events.c.event_id, _events.c.payload, _events.c.sha256).where(
            _where(_events, scope),
        )).all()
        # Python's ordering is independent of the database collation.
        return sorted(rows, key=lambda row: row.event_id)

    @staticmethod
    def _digest(scope: MemoryScope, rows) -> str:
        return _hash(_json([scope.key(), [(row.event_id, _hash(row.payload)) for row in rows]]))

    @classmethod
    def _snapshot(cls, conn, scope: MemoryScope) -> tuple[list[MemoryEvent], str]:
        rows = cls._rows(conn, scope)
        events = []
        for row in rows:
            if _hash(row.payload) != row.sha256:
                raise LedgerIntegrityError("stored memory event SHA-256 does not match")
            try:
                event = MemoryEvent.model_validate_json(row.payload)
            except ValidationError as exc:
                raise LedgerIntegrityError("stored memory event failed validation") from exc
            if event.key() != scope.key() or event.event_id != row.event_id:
                raise LedgerIntegrityError("stored memory event does not match its primary key")
            events.append(event)
        return sorted(events, key=lambda event: (event.occurred_at, event.event_id)), cls._digest(scope, rows)

    def events(self, scope: MemoryScope) -> list[MemoryEvent]:
        with self._pool_lock, self.engine.connect() as conn:
            return self._snapshot(conn, scope)[0]

    def fingerprint(self, scope: MemoryScope) -> str:
        with self._pool_lock, self.engine.connect() as conn:
            return self._digest(scope, self._rows(conn, scope))

    def verify(self, scope: MemoryScope, expected: str | None = None) -> bool:
        with self._pool_lock, self.engine.connect() as conn:
            try:
                _, actual = self._snapshot(conn, scope)
            except LedgerIntegrityError:
                return False
        return expected is None or expected == actual

    @staticmethod
    def _profile(conn, scope: MemoryScope) -> StoredMemoryProfile | None:
        payload = conn.execute(select(_profiles.c.payload).where(
            _where(_profiles, scope),
        )).scalar_one_or_none()
        if payload is None:
            return None
        profile = StoredMemoryProfile.model_validate_json(payload)
        if profile.key() != scope.key():
            raise LedgerIntegrityError("stored profile does not match its primary key")
        return profile

    def profile(self, scope: MemoryScope) -> StoredMemoryProfile | None:
        with self._pool_lock, self.engine.connect() as conn:
            return self._profile(conn, scope)

    @staticmethod
    def _save_profile(conn, profile: StoredMemoryProfile, *, exists: bool) -> None:
        payload = _json(profile.model_dump(mode="json"))
        if exists:
            conn.execute(_profiles.update().where(_where(_profiles, profile)).values(payload=payload))
        else:
            conn.execute(_profiles.insert().values(**dict(zip(_scope_fields, profile.key())), payload=payload))
