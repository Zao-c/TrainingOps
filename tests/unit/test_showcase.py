from scripts.showcase import commands, showcase_env


def test_showcase_isolates_deployment_configuration(tmp_path):
    source = {"V2_PG_CORE_DSN": "production-db", "V2_ENV": "production",
              "V2_AUTH_MODE": "demo", "V2_ALLOW_TEST_IDENTITY_SEED": "1",
              "V2_LIBRARY_DB": "private", "TO_OFFLINE_ONLY": "0", "PATH": "bin"}
    env = showcase_env(source)
    assert env["V2_ENV"] == "development"
    assert env["V2_AUTH_MODE"] == "real"
    assert env["TO_OFFLINE_ONLY"] == "1"
    assert env["V2_AUTHZ_SEED"] == "1"
    assert env["PATH"] == "bin"
    assert all(key not in env for key in
               ("V2_PG_CORE_DSN", "V2_ALLOW_TEST_IDENTITY_SEED", "V2_LIBRARY_DB"))
    assert source["V2_ENV"] == "production"


def test_showcase_commands_use_same_disposable_database(tmp_path):
    seed, server = commands(tmp_path, 8766, with_operations=True)
    assert seed[seed.index("--db") + 1] == server[server.index("--db") + 1] == str(tmp_path / "core.db")
    assert "--with-operations" in seed
    assert server[server.index("--host") + 1] == "127.0.0.1"
    assert server[server.index("--port") + 1] == "8766"
    assert server[server.index("--rag-source") + 1] == "none"
    assert "--credential-file" not in server
    assert "--with-operations" not in commands(tmp_path, 8765)[0]


def test_verify_browser_stops_on_first_failed_suite(monkeypatch):
    from types import SimpleNamespace
    from scripts import showcase

    calls = []
    monkeypatch.setattr(showcase.shutil, "which", lambda _: "npm")

    def run(command, **kwargs):
        calls.append((command, kwargs["env"]["TRAININGOPS_BASE_URL"]))
        return SimpleNamespace(returncode=7)

    monkeypatch.setattr(showcase.subprocess, "run", run)
    assert showcase.verify_browser(8766, False) == 7
    assert len(calls) == 1
    assert calls[0][0][-3] == "learner-home"
    assert calls[0][0][-2] == "--output"
    assert calls[0][0][-1].endswith("learner-home")
    assert calls[0][1] == "http://127.0.0.1:8766"


def test_browser_suites_keep_distinct_result_directories(monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace
    from scripts import showcase

    calls = []
    monkeypatch.setattr(showcase.shutil, "which", lambda _: "npm")

    def run(command, **kwargs):
        calls.append(Path(command[-1]))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(showcase.subprocess, "run", run)
    assert showcase.verify_browser(8765, False) == 0
    assert showcase.verify_browser(8765, True) == 0
    assert [path.name for path in calls] == list(showcase.LEARNING_SUITES + showcase.OPERATIONS_SUITES)
    assert len(calls) == len(set(calls))
    assert all(path.parent == showcase.ROOT / "web/test-results" for path in calls)
