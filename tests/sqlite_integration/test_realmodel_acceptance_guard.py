# -*- coding: utf-8 -*-
"""TRAININGOPS-REALMODEL 返工：验收脚本自身的安全边界。

这两条是返工要求的核心，而且都能**不联网、不调模型**地验证：

  1. 输出目录绝不复用——证据目录一旦被覆盖，「这次通过」就无法证伪。
  2. 退出码必须是真门槛——断言失败要非零退出，且失败摘要先落盘。

这里只测脚本的纯函数（prepare_out_dir / Checks / isolated_env /
_same_counts），不起服务、不碰网络，所以可以进常规回归。
"""
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load_script():
    """按文件路径加载 scripts/accept_realmodel.py（它不是包的一部分）。"""
    path = ROOT / "scripts" / "accept_realmodel.py"
    spec = importlib.util.spec_from_file_location("accept_realmodel", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def script():
    return _load_script()


# ----------------------------------------------------------------------
# 1) 输出目录隔离
# ----------------------------------------------------------------------
def test_refuses_existing_non_empty_dir(script, tmp_path):
    """已存在且非空 -> 拒绝，并说明原因。"""
    d = tmp_path / "existing"
    d.mkdir()
    (d / "report.json").write_text("old evidence", encoding="utf-8")
    out, err = script.prepare_out_dir(str(d))
    assert out is None
    assert "not empty" in err
    # 关键：原文件必须原封不动。
    assert (d / "report.json").read_text(encoding="utf-8") == "old evidence"


def test_accepts_missing_dir(script, tmp_path):
    """不存在的目录可以新建（这是正常路径）。"""
    d = tmp_path / "fresh"
    out, err = script.prepare_out_dir(str(d))
    assert err is None
    assert out == d.resolve()


def test_refuses_existing_empty_dir(script, tmp_path):
    """CLI 和前置校验都要求全新的目录。"""
    d = tmp_path / "empty"
    d.mkdir()
    out, err = script.prepare_out_dir(str(d))
    assert out is None
    assert "already exists" in err


def test_refuses_path_that_is_a_file(script, tmp_path):
    f = tmp_path / "afile"
    f.write_text("x", encoding="utf-8")
    out, err = script.prepare_out_dir(str(f))
    assert out is None
    assert "not a directory" in err


def test_default_out_is_timestamped_under_var(script):
    """不给 --out 时落在 var/realmodel-<时间戳>，不撞已有证据。"""
    out, err = script.prepare_out_dir("")
    assert err is None
    assert out.parent.name == "var"
    assert out.name.startswith("realmodel-")


# ----------------------------------------------------------------------
# 2) 断言与退出码
# ----------------------------------------------------------------------
def test_checks_track_failures(script):
    c = script.Checks()
    c.add("a.ok", True)
    c.add("b.bad", False, "detail here")
    assert c.summary() == {"total": 2, "passed": 1, "failed": 1}
    assert [x["name"] for x in c.failed()] == ["b.bad"]
    assert c.failed()[0]["detail"] == "detail here"


def test_checks_all_pass_is_empty_failure_list(script):
    c = script.Checks()
    c.add("x", True)
    c.add("y", True)
    assert c.failed() == []


def test_failed_run_persists_sanitized_report_before_exit(script, tmp_path, monkeypatch):
    key = "sk-synthetic-report-key"
    checks = script.Checks()
    checks.add("proposal.ok", False, key)
    scan = script.secret_scan

    def verify_persisted_report(secret, roots):
        report = tmp_path / "report.json"
        assert report.exists()
        assert key not in report.read_text(encoding="utf-8")
        return scan(secret, roots)

    monkeypatch.setattr(script, "secret_scan", verify_persisted_report)
    assert script.finish_report(tmp_path, {"detail": key}, checks, key) == 1
    report = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    assert report["detail"] == "[REDACTED]"
    assert report["secret_scan"]["report_redacted"]
    assert report["check_summary"]["failed"] == 2


def test_same_counts_requires_exact_delta(script):
    """增量必须精确匹配：多写一行也算失败。"""
    before = {"difficulty": 0, "audit": 0}
    ok, _ = script._same_counts(before, {"difficulty": 1, "audit": 1}, (1, 1))
    assert ok is True
    ok, _ = script._same_counts(before, {"difficulty": 2, "audit": 1}, (1, 1))
    assert ok is False
    ok, _ = script._same_counts(before, {"difficulty": 1, "audit": 1}, (0, 0))
    assert ok is False


def test_same_counts_treats_unreadable_as_failure(script):
    """读不到库（None / error）绝不能算通过——那会把环境故障读成成功。"""
    ok, det = script._same_counts(None, {"difficulty": 1, "audit": 1}, (1, 1))
    assert ok is False
    assert "unavailable" in det
    ok, _ = script._same_counts({"error": "OperationalError"},
                                {"difficulty": 1, "audit": 1}, (1, 1))
    assert ok is False


def test_counts_returns_none_when_db_missing(script, tmp_path):
    """库不存在 = 读不到，不能返回 0（0 会被误读成「确实没写入」）。"""
    assert script.counts(str(tmp_path / "nope.db")) is None


# ----------------------------------------------------------------------
# 3) 环境隔离
# ----------------------------------------------------------------------
def test_isolated_env_drops_pg_and_proxy(script, monkeypatch):
    """PG 目标与代理变量都必须从子进程环境里消失。"""
    for k in ("V2_PG_CORE_DSN", "V2_PG_BIZ_DSN", "V2_PG_CKPT_DSN"):
        monkeypatch.setenv(k, "postgresql://should-not-be-used")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:7897")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:7897")
    env = script.isolated_env()
    for k in ("V2_PG_CORE_DSN", "V2_PG_BIZ_DSN", "V2_PG_CKPT_DSN",
              "HTTP_PROXY", "https_proxy"):
        assert k not in env, k
    assert env["NO_PROXY"] == "*"
    assert env["V2_AUTH_MODE"] == "demo"


def test_isolate_pg_in_process_removes_and_reports(script, monkeypatch):
    """父进程也要隔离，并如实报告清了哪些变量。"""
    monkeypatch.setenv("V2_PG_CORE_DSN", "postgresql://x")
    removed = script.isolate_pg_in_process()
    assert "V2_PG_CORE_DSN" in removed
    assert "V2_PG_CORE_DSN" not in os.environ


# ----------------------------------------------------------------------
# 4) 凭据兼容性没有被返工破坏
# ----------------------------------------------------------------------
def test_credential_format_compatibility_is_intact(tmp_path):
    """返工只动验收脚本；凭据解析仍必须两种格式都认。"""
    import json as _json

    from src.agent.model_router import load_cred

    jf = tmp_path / "cred.json"
    jf.write_text(_json.dumps({"providers": {"deepseek": {
        "api_key": "sk-json-rework"}}}), encoding="utf-8")
    assert load_cred(str(jf))[0] == "sk-json-rework"

    tf = tmp_path / "cred.txt"
    tf.write_text('experimental_bearer_token = "sk-text-rework"',
                  encoding="utf-8")
    assert load_cred(str(tf))[0] == "sk-text-rework"
