# -*- coding: utf-8 -*-
"""容器验收脚本的定向回归（不启动 Docker）。

覆盖本轮返工的三处：
  1. --probe 在任何引擎状态下都探测即返回，不写文件、不动项目；
  2. 每次运行用唯一项目名与临时环境文件，默认不删卷；
  3. 业务库读回 + 并发判定收紧（审批须 approved、只认 resource_conflict）。

全部用 monkeypatch 模拟，不需要 Docker。

只跑这一个文件：
    python -m pytest -o addopts= -q tests/unit/test_compose_verify.py
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _load():
    path = os.path.join(ROOT, "scripts", "d05_compose_verify.py")
    spec = importlib.util.spec_from_file_location("compose_verify", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# 运行时探测
# ---------------------------------------------------------------------------
def test_probe_reports_nothing_runnable_without_docker():
    mod = _load()
    ok, detail = mod.probe_runtime()
    if ok:
        assert detail.get("engine_exit") == 0
    else:
        assert (detail.get("docker_version_exit") != 0
                or detail.get("compose_version_exit") != 0
                or detail.get("engine_exit") != 0)


def test_missing_docker_exit_code_is_127():
    mod = _load()
    rc, out, err = mod.sh(["definitely-not-a-real-binary-xyz"], timeout=10)
    assert rc == 127
    assert "not found on PATH" in err


# ---------------------------------------------------------------------------
# 返工 1：--probe 必须探测即返回，不产生任何副作用
# ---------------------------------------------------------------------------
def _fake_args(monkeypatch, mod, argv):
    monkeypatch.setattr(sys, "argv", ["d05_compose_verify.py"] + argv)


def test_probe_returns_early_even_when_engine_available(monkeypatch, tmp_path):
    """引擎可用时 --probe 也不得写环境文件或执行 down。

    上一版的缺陷：只在「不可用」时提前返回；可用时一路执行到
    down -v，把上次 --keep 保留的数据清掉。
    """
    mod = _load()
    monkeypatch.setattr(mod, "probe_runtime",
                        lambda: (True, {"engine_exit": 0}))
    calls = []
    monkeypatch.setattr(mod, "compose", lambda run, args, timeout=900:
                        calls.append(args) or (0, "", ""))

    _fake_args(monkeypatch, mod, ["--probe"])
    rc = mod.main()

    assert rc == 0
    assert calls == [], "探测模式下不应执行任何 compose 命令"
    assert not os.path.exists(os.path.join(ROOT, ".env.compose-verify"))


def test_probe_returns_2_without_engine(monkeypatch):
    mod = _load()
    monkeypatch.setattr(mod, "probe_runtime", lambda: (False, {"docker_version_exit": 127}))
    calls = []
    monkeypatch.setattr(mod, "compose", lambda run, args, timeout=900:
                        calls.append(args) or (0, "", ""))
    _fake_args(monkeypatch, mod, ["--probe"])
    assert mod.main() == 2
    assert calls == []


# ---------------------------------------------------------------------------
# 返工 2：唯一项目名、临时环境文件、默认不删卷
# ---------------------------------------------------------------------------
def test_two_runs_get_distinct_projects(monkeypatch, tmp_path):
    mod = _load()
    monkeypatch.setattr(mod.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(mod, "existing_projects", set)
    a = mod.make_run()
    b = mod.make_run()
    assert a["project"] != b["project"]
    assert a["project"].startswith("v2-verify-")


def test_run_uses_temp_env_file_not_repo_file(monkeypatch, tmp_path):
    mod = _load()
    monkeypatch.setattr(mod.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(mod, "existing_projects", set)
    run = mod.make_run()
    assert os.path.dirname(run["env_file"]) == run["workdir"]
    assert run["env_file"] != os.path.join(ROOT, ".env")


def test_port_within_dedicated_range(monkeypatch, tmp_path):
    mod = _load()
    monkeypatch.setattr(mod.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(mod, "existing_projects", set)
    run = mod.make_run()
    lo, hi = mod.PORT_RANGE
    assert lo <= run["port"] <= hi
    assert run["port"] != 8765


@pytest.mark.parametrize("args, expected", [([], [["down"]]), (["--keep"], [])])
def test_default_cleanup_does_not_delete_volumes(monkeypatch, args, expected):
    """默认清理只 down，不加 -v——卷里可能有待人工查看的证据。"""
    mod = _load()
    monkeypatch.setattr(mod, "probe_runtime", lambda: (True, {"engine_exit": 0}))
    monkeypatch.setattr(mod, "make_run", lambda: {
        "project": "v2-verify-t", "port": 8899, "workdir": "/tmp/x",
        "env_file": "/tmp/x/.env", "core_db": "v2core", "biz_db": "v2biz",
        "started": 0})
    monkeypatch.setattr(mod, "write_env", lambda run: None)
    monkeypatch.setattr(mod, "wait_healthy", lambda base, seconds=180: (False, 0))
    seen = []
    monkeypatch.setattr(mod, "compose", lambda run, args, timeout=900:
                        seen.append(list(args)) or (0, "", ""))
    monkeypatch.setattr(mod, "psql", lambda run, sql, database=None: (0, "1"))
    _fake_args(monkeypatch, mod, args)
    mod.main()
    assert [cmd for cmd in seen if cmd[0] == "down"] == expected



def test_purge_volumes_requires_explicit_flag(monkeypatch):
    mod = _load()
    monkeypatch.setattr(mod, "probe_runtime", lambda: (True, {"engine_exit": 0}))
    monkeypatch.setattr(mod, "make_run", lambda: {
        "project": "v2-verify-t", "port": 8899, "workdir": "/tmp/x",
        "env_file": "/tmp/x/.env", "core_db": "v2core", "biz_db": "v2biz",
        "started": 0})
    monkeypatch.setattr(mod, "write_env", lambda run: None)
    monkeypatch.setattr(mod, "wait_healthy", lambda base, seconds=180: (False, 0))
    seen = []
    monkeypatch.setattr(mod, "compose", lambda run, args, timeout=900:
                        seen.append(list(args)) or (0, "", ""))
    monkeypatch.setattr(mod, "psql", lambda run, sql, database=None: (0, "1"))
    _fake_args(monkeypatch, mod, ["--purge-volumes"])
    mod.main()
    down = [a for a in seen if a and a[0] == "down"]
    assert any("--volumes" in a for a in down), "显式 --purge-volumes 才删卷"



# ---------------------------------------------------------------------------
# 返工 3：业务库读回 + 并发判定
# ---------------------------------------------------------------------------
def _stub_run(mod, monkeypatch, psql_rows, http_fn):
    """装一个不接触 Docker 的运行环境。"""
    monkeypatch.setattr(mod, "probe_runtime", lambda: (True, {"engine_exit": 0}))
    monkeypatch.setattr(mod, "make_run", lambda: {
        "project": "v2-verify-t", "port": 8899, "workdir": "/tmp/x",
        "env_file": "/tmp/x/.env", "core_db": "v2core", "biz_db": "v2biz",
        "started": 0})
    monkeypatch.setattr(mod, "write_env", lambda run: None)
    monkeypatch.setattr(mod, "wait_healthy", lambda base, seconds=180: (True, 200))
    monkeypatch.setattr(mod, "compose", lambda run, args, timeout=900: (0, "", ""))
    seen_dbs = []

    def wrapped(run, sql, database=None):
        seen_dbs.append(database or run["biz_db"])
        try:
            return psql_rows(run, sql, database)
        except TypeError:
            return psql_rows(sql)
    monkeypatch.setattr(mod, "psql", wrapped)
    monkeypatch.setattr(mod, "http_json", http_fn)
    return seen_dbs


def test_pending_approval_is_a_failure(monkeypatch):
    """审批仍 pending 时必须判失败，不能被当成通过。"""
    mod = _load()

    def http(url, method="GET", token=None, body=None, timeout=30):
        if "resource_create" in url:
            return 200, {"result": {"record_id": "BK-1", "status": "pending"}}
        if "approve" in url:
            # 返回 200 但状态没变：典型反例
            return 200, {"result": {"record_id": "BK-1", "status": "pending"}}
        return 200, {}

    _stub_run(mod, monkeypatch, lambda run, sql, db: (0, "BK-1|approved"), http)
    report = {}
    assert mod.run_acceptance({'project': 'p', 'env_file': '/tmp/x',
                               "port": 8899, "biz_db": "v2biz"}, report) is False
    assert report["approve"]["state"] == "pending"


def test_maintenance_rejection_is_not_a_conflict(monkeypatch):
    """检修拒绝返回同一个 fail_code，但 reason_code 不同，不算争用。"""
    mod = _load()
    calls = {"n": 0}

    def http(url, method="GET", token=None, body=None, timeout=30):
        if "resource_create" in url:
            body = body or {}
            if body.get("date") == "2027-11-20":
                return 200, {"result": {"record_id": "BK-1", "status": "pending"}}
            calls["n"] += 1
            if calls["n"] == 1:
                return 200, {"result": {"record_id": "BK-2", "status": "pending"}}
            # 其余全被判为检修，而不是冲突
            return 400, {"fail_code": "FAIL_BUSINESS_VALIDATION",
                         "detail": {"reason_code": "resource_in_maintenance"}}
        if "approve" in url:
            return 200, {"result": {"record_id": "BK-1", "status": "approved"}}
        return 200, {}

    _stub_run(mod, monkeypatch, lambda run, sql, db: (0, "BK-1|approved"), http)
    report = {}
    ok = mod.run_acceptance({'project': 'p', 'env_file': '/tmp/x',
                             "port": 8899, "biz_db": "v2biz"}, report)
    assert ok is False, "检修拒绝不能算作争用通过"
    assert report["concurrency"]["conflict"] == 0
    assert report["concurrency"]["other"], "检修应被记为 other"


def test_readback_queries_business_database(monkeypatch):
    """预约在 v2biz；脚本必须查业务库，否则永远读不到。"""
    mod = _load()

    def http(url, method="GET", token=None, body=None, timeout=30):
        if "resource_create" in url:
            return 200, {"result": {"record_id": "BK-1", "status": "pending"}}
        if "approve" in url:
            return 200, {"result": {"record_id": "BK-1", "status": "approved"}}
        return 200, {}

    def fake_psql(run, sql, database=None):
        if "count(*)" in sql:
            return 0, "1"
        if "select booking_id from" in sql:
            return 0, "BK-2"
        return 0, "BK-1|approved"

    seen = _stub_run(mod, monkeypatch, fake_psql, http)
    report = {}
    mod.run_acceptance({'project': 'p', 'env_file': '/tmp/x',
                        "port": 8899, "biz_db": "v2biz"}, report)
    # 除「等数据库就绪」查 postgres 外，业务查询都应落在 v2biz
    assert "v2biz" in seen
    assert seen.count("v2biz") >= 2, "读回与并发统计都应查业务库"


def test_sql_nonzero_exit_fails_even_with_one_row(monkeypatch):
    """SQL 非零退出必须失败，即使行数看起来正确。"""
    mod = _load()

    def http(url, method="GET", token=None, body=None, timeout=30):
        if "resource_create" in url:
            body = body or {}
            if body.get("date") == "2027-11-20":
                return 200, {"result": {"record_id": "BK-1", "status": "pending"}}
            return 400, {"fail_code": "FAIL_BUSINESS_VALIDATION",
                         "detail": {"reason_code": "resource_conflict"}}
        if "approve" in url:
            return 200, {"result": {"record_id": "BK-1", "status": "approved"}}
        return 200, {}

    _stub_run(mod, monkeypatch, lambda run, sql, db: (1, "1"), http)
    report = {}
    ok = mod.run_acceptance({'project': 'p', 'env_file': '/tmp/x',
                             "port": 8899, "biz_db": "v2biz"}, report)
    assert ok is False, "SQL 退出码非零必须判失败"


@pytest.mark.parametrize("approved_row, race_row, rejected_status, expected", [
    ("BK-1|approved", "BK-2", 400, True),
    ("BK-1|not_approved", "BK-2", 400, False),
    ("BK-10|approved", "BK-2", 400, False),
    ("BK-1|approved", "BK-20", 400, False),
    ("BK-1|approved", "BK-2", 500, False),
])
def test_booking_proof_matches_exact_state_id_and_http_status(
        monkeypatch, approved_row, race_row, rejected_status, expected):
    """正例：审批 approved、恰好一行、ID 一致。"""
    mod = _load()
    calls = {"n": 0}

    def http(url, method="GET", token=None, body=None, timeout=30):
        if "resource_create" in url:
            body = body or {}
            if body.get("date") == "2027-11-20":
                return 200, {"result": {"record_id": "BK-1", "status": "pending"}}
            calls["n"] += 1
            if calls["n"] == 1:
                return 200, {"result": {"record_id": "BK-2", "status": "pending"}}
            return rejected_status, {"fail_code": "FAIL_BUSINESS_VALIDATION",
                         "detail": {"reason_code": "resource_conflict"}}
        if "approve" in url:
            return 200, {"result": {"record_id": "BK-1", "status": "approved"}}
        return 200, {}

    def fake_psql(run, sql, database=None):
        if "booking_id = 'BK-1'" in sql:
            return 0, approved_row
        if "count(*)" in sql:
            return 0, "1"
        if "select booking_id from" in sql:
            assert "resource_id = 'EQ-SYN-BUS-001'" in sql
            return 0, race_row
        return 0, "1"

    monkeypatch.setattr(mod, "probe_runtime", lambda: (True, {"engine_exit": 0}))
    monkeypatch.setattr(mod, "wait_healthy", lambda base, seconds=180: (True, 200))
    monkeypatch.setattr(mod, "psql", fake_psql)
    monkeypatch.setattr(mod, "http_json", http)

    report = {}
    ok = mod.run_acceptance({'project': 'p', 'env_file': '/tmp/x',
                             "port": 8899, "biz_db": "v2biz"}, report)
    assert ok is expected
    assert report["approve"]["state"] == "approved"
def test_compose_uses_checked_in_config_and_ignores_conflicting_shell_values(monkeypatch, tmp_path):
    mod = _load()
    for key in ("V2_PG_BIZ_DSN", "V2_DEMO_DATA", "POSTGRES_PASSWORD",
                "COMPOSE_FILE", "COMPOSE_PROJECT_NAME"):
        monkeypatch.setenv(key, "outside-the-demo")
    seen = {}
    def sh(cmd, **kwargs):
        seen["cmd"] = cmd
        seen["env"] = kwargs["env"]
        return 0, "", ""
    monkeypatch.setattr(mod, "sh", sh)
    env_file = str(tmp_path / ".env")
    run = {"project": "v2-verify-test", "port": 8850, "workdir": str(tmp_path),
           "env_file": env_file, "biz_db": "v2biz"}
    mod.write_env(run)
    mod.psql(run, "select 1")
    assert all(key not in seen["env"] for key in
               ("V2_PG_BIZ_DSN", "V2_DEMO_DATA", "POSTGRES_PASSWORD",
                "COMPOSE_FILE", "COMPOSE_PROJECT_NAME"))
    assert seen["cmd"][2:4] == ["--file", os.path.join(ROOT, "docker-compose.yml")]
    assert seen["cmd"][seen["cmd"].index("-d") + 1] == "v2biz"
    with open(env_file, encoding="utf-8") as f:
        env = f.read()
    assert "V2_API_BIND=127.0.0.1" in env
    assert "V2_DEMO_DATA=1" in env
    assert "@db:5432/v2biz" in env
