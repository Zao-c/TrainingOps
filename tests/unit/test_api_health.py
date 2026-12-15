"""Focused health boundary tests without V2Application construction."""
import json

from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import OperationalError

from src.api.health import (
    _READY_CORE_TABLES, _READY_BIZ_TABLES,
    liveness_snapshot, probe_database, readiness_snapshot,
)


def test_liveness_uses_only_process_revision(monkeypatch):
    monkeypatch.setenv("V2_REVISION", "test-revision")
    assert liveness_snapshot() == {
        "ok": True, "alive": True, "probe": "liveness",
        "service": "V2 local demo", "revision": "test-revision",
    }
    monkeypatch.delenv("V2_REVISION")
    assert liveness_snapshot()["revision"] == "unknown"


def test_database_probe_checks_table_existence_and_recovers():
    engine = create_engine("sqlite:///:memory:")
    try:
        assert probe_database(engine, ("enrollments",), "core") == (
            False, {"backend": "core", "missing_tables": ["enrollments"]},
        )
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE enrollments (id INTEGER)"))
        assert probe_database(engine, ("enrollments",), "core") == (
            True, {"backend": "core", "missing_tables": []},
        )
        def fail(*args):
            raise OperationalError("SELECT 1", {}, Exception("synthetic-secret-marker"))
        event.listen(engine, "before_cursor_execute", fail)
        try:
            ok, detail = probe_database(engine, ("enrollments",), "core")
            assert ok is False
            assert detail == {"backend": "core", "error": "OperationalError"}
            assert "synthetic-secret-marker" not in json.dumps(detail)
        finally:
            event.remove(engine, "before_cursor_execute", fail)
        assert probe_database(engine, ("enrollments",), "core")[0] is True
    finally:
        engine.dispose()


def test_readiness_required_and_optional_components_and_probe_order():
    calls = []
    core, business = object(), object()

    def probe(engine, tables, label):
        calls.append((engine, tables, label))
        return True, {"backend": label, "missing_tables": []}

    def capabilities():
        calls.append("capabilities")
        return {"capability": "local"}

    components = {"ops": "ok", "admin": "degraded", "chatbi": "degraded"}
    errors = {"admin": "RuntimeError"}
    report = readiness_snapshot(core, business, components, errors, capabilities, probe)
    assert calls == [(core, _READY_CORE_TABLES, "core"),
                     (business, _READY_BIZ_TABLES, "business"), "capabilities"]
    assert report["ok"] and report["ready"]
    assert report["required_components"] == ["ops"]
    assert report["optional_components"] == ["admin", "chatbi"]
    assert report["capabilities"] == {"capability": "local"}
    report["components"]["ops"] = "degraded"
    report["component_errors"]["admin"] = "changed"
    assert components["ops"] == "ok"
    assert errors["admin"] == "RuntimeError"
    components["ops"] = "degraded"
    assert not readiness_snapshot(core, business, components, errors, capabilities, probe)["ok"]


def test_missing_business_engine_is_unready_without_probing_it():
    calls = []

    def probe(engine, tables, label):
        calls.append(label)
        return True, {"backend": label, "missing_tables": []}

    report = readiness_snapshot(object(), None, {"ops": "ok"}, {},
                                lambda: {"capability": "local"}, probe)
    assert calls == ["core"]
    assert report["ok"] is False
    assert report["checks"]["business_db"] == {
        "ok": False, "backend": "unavailable", "error": "engine_unavailable",
    }


def test_readiness_never_caches_database_failure():
    current = {"healthy": False}

    def probe(engine, tables, label):
        return current["healthy"], {"backend": label}

    args = (object(), object(), {"ops": "ok"}, {}, lambda: {}, probe)
    assert readiness_snapshot(*args)["ready"] is False
    current["healthy"] = True
    assert readiness_snapshot(*args)["ready"] is True
