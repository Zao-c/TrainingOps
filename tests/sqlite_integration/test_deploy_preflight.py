"""Production preflight rejects unsafe deployment configuration without exposing secrets."""
import pytest

from scripts import d05_deploy_preflight as preflight


@pytest.fixture
def configured(monkeypatch):
    for key in preflight.DEMO_SWITCHES:
        monkeypatch.delenv(key, raising=False)
    for key, value in {
        "V2_ENV": "production", "V2_AUTH_MODE": "real",
        "POSTGRES_USER": "operator", "POSTGRES_PASSWORD": "test-only-password",
        "POSTGRES_DB": "v2core",
        "V2_PG_CORE_DSN": "postgresql+psycopg://operator:test-only-password@db:5432/v2core",
        "V2_PG_BIZ_DSN": "postgresql+psycopg://operator:test-only-password@db:5432/v2biz",
        "V2_PG_CKPT_DSN": "postgresql://operator:test-only-password@db:5432/v2ckpt",
        "V2_PG_MIG_DSN": "postgresql+psycopg://operator:test-only-password@db:5432/postgres",
    }.items():
        monkeypatch.setenv(key, value)
    return monkeypatch


def failures(rows):
    return {name for name, ok, _, hard in rows if hard and not ok}


def test_valid_compose_configuration(configured):
    assert not failures(preflight.env_checks())
    rows = preflight.dsn_checks()
    assert not failures(rows)
    assert "test-only-password" not in repr(rows)


@pytest.mark.parametrize("key", ["V2_PG_CORE_DSN", "V2_PG_BIZ_DSN", "V2_PG_CKPT_DSN", "V2_PG_MIG_DSN"])
@pytest.mark.parametrize("value", ["sqlite:///secret-marker", "postgresql://user:secret-marker@db:bad/db",
                                    "postgresql://user:secret-marker@db:5432/"])
def test_invalid_target_fails_without_secret_output(configured, key, value):
    configured.setenv(key, value)
    rows = preflight.dsn_checks()
    assert "dsn." + key + ".valid" in failures(rows)
    assert "secret-marker" not in repr(rows)


@pytest.mark.parametrize("key", preflight.DEMO_SWITCHES)
@pytest.mark.parametrize("env", ["production", " LIVE ", "prod", ""])
def test_production_disables_demo_switches(configured, key, env):
    configured.setenv("V2_ENV", env)
    configured.setenv(key, "1")
    assert "production." + key in failures(preflight.env_checks())


def test_checkpoint_driver_and_domain_names(configured):
    configured.setenv("V2_PG_CKPT_DSN", "postgresql+psycopg://operator:test-only-password@db:5432/v2biz")
    failed = failures(preflight.dsn_checks())
    assert {"dsn.ckpt_plain_libpq", "dsn.V2_PG_CKPT_DSN.database", "dsn.distinct_domains"} <= failed


def test_query_override_cannot_redirect_compose_target(configured):
    configured.setenv("V2_PG_CORE_DSN", "postgresql://operator:test-only-password@db:5432/v2core?host=other")
    assert "dsn.compose_server" in failures(preflight.dsn_checks())
