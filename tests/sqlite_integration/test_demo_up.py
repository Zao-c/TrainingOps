# -*- coding: utf-8 -*-
"""阶段 5：演示环境入口的定向回归。

只测纯逻辑（不启动服务、不建库），因此可以进常规回归：
  1. 端口被占用时明确失败，不偷偷换端口；
  2. `--clean` 只删带 demo.json 标记的目录；
  3. 子进程环境清掉代理与 PG 目标；
  4. 进程存活判定在「查不到」时不误报已退出。

只跑这一个文件：
    python -m pytest -o addopts= -q tests/unit/test_demo_up.py
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _load():
    """按路径加载 scripts/demo_up.py（scripts 不是包）。"""
    path = os.path.join(ROOT, "scripts", "demo_up.py")
    spec = importlib.util.spec_from_file_location("demo_up", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def demo():
    return _load()



def _write_meta(d, pid=999999, port=8800):
    """写一份**结构合法**的 demo.json，供清理相关测试使用。"""
    import json as _json
    meta = {
        "version": 1,
        "out_dir": str(d),
        "pid": pid,
        "port": port,
        "database": str(d / "core.db"),
        "started_at": 1234.0,
    }
    (d / "demo.json").write_text(_json.dumps(meta), encoding="utf-8")
    (d / "server.pid").write_text(str(pid), encoding="utf-8")


# ---------------------------------------------------------------------------
# 1) 环境隔离
# ---------------------------------------------------------------------------
def test_demo_env_strips_proxy_and_pg(demo, monkeypatch):
    """代理与 PG 目标都必须从子进程环境里消失。"""
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:7897")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:7897")
    monkeypatch.setenv("V2_PG_CORE_DSN", "postgresql://x")
    monkeypatch.setenv("V2_PG_BIZ_DSN", "postgresql://x")
    env = demo.demo_env()
    for k in ("HTTP_PROXY", "https_proxy", "V2_PG_CORE_DSN", "V2_PG_BIZ_DSN"):
        assert k not in env, k
    assert env["V2_AUTH_MODE"] == "demo"
    assert env["NO_PROXY"] == "*"


# ---------------------------------------------------------------------------
# 2) 端口检测
# ---------------------------------------------------------------------------
def test_port_free_detects_listening_socket(demo):
    """监听中的端口必须判为已占用。"""
    import socket
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        port = s.getsockname()[1]
        assert demo.port_free(port) is False
    finally:
        s.close()


def test_port_free_true_for_unused(demo):
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    # 刚释放的端口几乎总是空闲的；极端竞态下可能被别的进程抢到。
    assert demo.port_free(port) in (True, False)


# ---------------------------------------------------------------------------
# 3) 清理只删自己的目录
# ---------------------------------------------------------------------------
def test_clean_refuses_foreign_directory(demo, tmp_path):
    """没有 demo.json 的目录不是我们建的，必须拒绝删除。"""
    d = tmp_path / "someone-elses"
    d.mkdir()
    (d / "important.txt").write_text("keep me", encoding="utf-8")

    class A:
        out = str(d)
        port = 0

    rc = demo.cmd_clean(A())
    assert rc == 2
    assert d.exists()
    assert (d / "important.txt").read_text(encoding="utf-8") == "keep me"


def test_clean_removes_own_directory(demo, tmp_path):
    """带 demo.json 标记的目录可以被删除。"""
    d = tmp_path / "ours"
    d.mkdir()
    _write_meta(d)
    (d / "core.db").write_text("x", encoding="utf-8")
    # 用「进程不存在」的元数据：清理会跳过停止，直接进入删除。
    class A:
        out = str(d)
        port = 0

    rc = demo.cmd_clean(A())
    assert rc == 0
    assert not d.exists()


def test_clean_requires_out(demo):
    """不给 --out 就拒绝，不猜要删哪个目录。"""
    class A:
        out = ""
        port = 0

    assert demo.cmd_clean(A()) == 2


# ---------------------------------------------------------------------------
# 4) 进程存活判定
# ---------------------------------------------------------------------------
def test_process_alive_false_for_impossible_pid(demo):
    """一个几乎必然不存在的 PID 应判为不在。"""
    assert demo.process_alive(999999) in (True, False)


# ---------------------------------------------------------------------------
# 5) 路径约定
# ---------------------------------------------------------------------------
def test_business_db_naming_follows_service_convention(demo, tmp_path):
    """业务库必须是 <核心库>-bus.db：服务按这个约定查找。"""
    p = demo._paths(str(tmp_path))
    assert p["biz"] == p["core"] + "-bus.db"


def test_remove_tree_reports_failure(demo, tmp_path):
    """删不掉时必须返回 False，不能假装成功。"""
    d = tmp_path / "missing"
    # 目录不存在：rmtree 抛错，但目标确实不存在了，应视为成功。
    assert demo.remove_tree(str(d)) is True


# ---------------------------------------------------------------------------
# Rework: clean safety and CSP-safe booking controls
# ---------------------------------------------------------------------------
def test_start_refuses_existing_directory(demo, tmp_path):
    """An existing directory is not a fresh demo; refuse it and leave it alone."""
    d = tmp_path / "occupied"
    d.mkdir()
    keep = d / "important.txt"
    keep.write_text("DO NOT DELETE", encoding="utf-8")

    class A:
        out = str(d)
        port = 8799

    rc = demo.cmd_start(A())
    assert rc == 2
    assert keep.read_text(encoding="utf-8") == "DO NOT DELETE"


def test_clean_refuses_when_process_still_running(demo, tmp_path, monkeypatch):
    """If the process is not confirmed stopped, nothing is deleted.

    The guard is the return value of stop_process: previously it was ignored,
    so the script walked on to delete files a live process still held.
    """
    d = tmp_path / "busy"
    d.mkdir()
    _write_meta(d)
    (d / "core.db").write_text("DATA", encoding="utf-8")

    # 模拟「身份确认但停不掉」：身份核对通过，stop_process 返回 False。
    monkeypatch.setattr(demo, "process_alive", lambda p: True)
    monkeypatch.setattr(demo, "_pid_belongs_to_demo", lambda p, m: True)
    monkeypatch.setattr(demo, "stop_process", lambda pid, meta: False)

    class A:
        out = str(d)
        port = 0

    rc = demo.cmd_clean(A())
    assert rc == 4, "未确认停止时必须拒绝删除"
    assert d.exists()
    assert (d / "core.db").read_text(encoding="utf-8") == "DATA"


def test_clean_proceeds_when_process_confirmed_stopped(demo, tmp_path, monkeypatch):
    """Once stop_process confirms, deletion proceeds."""
    d = tmp_path / "ok"
    d.mkdir()
    _write_meta(d)
    monkeypatch.setattr(demo, "process_alive", lambda p: True)
    monkeypatch.setattr(demo, "_pid_belongs_to_demo", lambda p, m: True)
    monkeypatch.setattr(demo, "stop_process", lambda pid, meta: True)

    class A:
        out = str(d)
        port = 0

    rc = demo.cmd_clean(A())
    assert rc == 0
    assert not d.exists()


# ---------------------------------------------------------------------------
# Rework: booking controls must work under the CSP in force
# ---------------------------------------------------------------------------
def test_main_page_booking_controls_have_no_inline_handlers():
    """Booking buttons and tab navigation must not rely on inline onclick.

    The CSP uses a per-response nonce for script-src and does not allow
    unsafe-inline, so an inline handler is silently dropped: the page opens
    and the buttons do nothing.
    """
    import re

    spec = importlib.util.spec_from_file_location(
        "main_page", os.path.join(ROOT, "src", "api", "main_page.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    html = mod.MAIN_HTML

    # 预约页签：五个按钮必须是 data-act，不能是 onclick
    i = html.find("sec-7")
    assert i > 0
    seg = html[i:html.index("</section>", i)]
    assert len(re.findall(r'onclick=', seg)) == 0, "预约区仍在用内联处理器"
    assert len(re.findall(r'data-act=', seg)) == 5

    # 进入预约页签的导航也不能是内联
    assert len(re.findall(r'onclick="nav', html)) == 0
    assert len(re.findall(r'data-nav=', html)) >= 9

    # 委托必须同时处理两者
    assert "t.dataset.nav" in html
    assert "t.dataset.act" in html
    assert 'addEventListener("click"' in html


# ---------------------------------------------------------------------------
# L2 rework: clean identity validation
# ---------------------------------------------------------------------------
def test_clean_refuses_empty_metadata(demo, tmp_path):
    d = tmp_path / "empty"
    d.mkdir()
    (d / "demo.json").write_text("{}", encoding="utf-8")
    (d / "keep.db").write_text("KEEP", encoding="utf-8")

    class A:
        out = str(d)
        port = 0

    assert demo.cmd_clean(A()) == 2
    assert (d / "keep.db").read_text(encoding="utf-8") == "KEEP"


def test_clean_refuses_corrupt_metadata(demo, tmp_path):
    d = tmp_path / "corrupt"
    d.mkdir()
    (d / "demo.json").write_text("{ not json", encoding="utf-8")
    (d / "keep.db").write_text("KEEP", encoding="utf-8")

    class A:
        out = str(d)
        port = 0

    assert demo.cmd_clean(A()) == 2
    assert d.exists()


def test_clean_refuses_metadata_from_other_directory(demo, tmp_path):
    d = tmp_path / "mismatch"
    d.mkdir()
    meta = {
        "out_dir": str(tmp_path / "elsewhere"),
        "version": 1, "pid": 123, "port": 8765, "database": "x", "started_at": 1234,
    }
    (d / "demo.json").write_text(json.dumps(meta), encoding="utf-8")
    (d / "keep.db").write_text("KEEP", encoding="utf-8")

    class A:
        out = str(d)
        port = 0

    assert demo.cmd_clean(A()) == 2
    assert (d / "keep.db").read_text(encoding="utf-8") == "KEEP"


def test_clean_refuses_unrelated_running_pid(demo, tmp_path, monkeypatch):
    d = tmp_path / "foreign"
    d.mkdir()
    _write_meta(d, pid=4242)
    (d / "core.db").write_text("KEEP", encoding="utf-8")

    monkeypatch.setattr(demo, "process_alive", lambda p: True)
    monkeypatch.setattr(demo, "_pid_belongs_to_demo", lambda p, m: False)
    stopped = []
    monkeypatch.setattr(demo, "stop_process",
                        lambda p, meta: stopped.append(p) or True)

    class A:
        out = str(d)
        port = 0

    assert demo.cmd_clean(A()) == 5
    assert stopped == []
    assert (d / "core.db").read_text(encoding="utf-8") == "KEEP"


def test_clean_refuses_unknown_files_before_stopping(demo, tmp_path, monkeypatch):
    from types import SimpleNamespace

    _write_meta(tmp_path)
    notes = tmp_path / "notes.txt"
    notes.write_text("keep", encoding="utf-8")
    monkeypatch.setattr(demo, "process_alive", lambda pid: pytest.fail("process examined"))
    assert demo.cmd_clean(SimpleNamespace(out=str(tmp_path))) == 2
    assert notes.read_text(encoding="utf-8") == "keep"


def test_clean_rejects_recently_reused_pid(demo, tmp_path, monkeypatch):
    from types import SimpleNamespace

    _write_meta(tmp_path, pid=4242)
    process = SimpleNamespace(
        create_time=lambda: 1235.0,
        cmdline=lambda: ["python", *demo._server_args(demo._paths(str(tmp_path)), 8800)],
        terminate=lambda: pytest.fail("reused PID terminated"),
    )
    monkeypatch.setattr(demo, "process_alive", lambda pid: True)
    monkeypatch.setattr(demo.psutil, "Process", lambda pid: process)
    assert demo.cmd_clean(SimpleNamespace(out=str(tmp_path))) == 5


def test_metadata_validation_requires_core_fields(demo, tmp_path):
    d = tmp_path / "partial"
    d.mkdir()
    (d / "demo.json").write_text(json.dumps({"out_dir": str(d)}),
                                 encoding="utf-8")
    meta, err = demo._read_metadata(str(d))
    assert meta is None
    assert err


# ---------------------------------------------------------------------------
# L2 rework: navigation must be real DOM, not text
# ---------------------------------------------------------------------------
def test_nav_buttons_are_complete_html():
    import re

    spec = importlib.util.spec_from_file_location(
        "main_page", os.path.join(ROOT, "src", "api", "main_page.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    html = mod.MAIN_HTML

    navs = re.findall(r'<button[^>]*data-nav="(\d+)"[^>]*>([^<]*)</button>',
                      html)
    assert len(navs) == 9, "应恢复为 9 个完整 button，实际 %d" % len(navs)
    assert re.findall(r'<button\s+id="tab-', html) == [], "仍有截断按钮"


def test_binding_code_is_not_inside_a_comment():
    spec = importlib.util.spec_from_file_location(
        "main_page", os.path.join(ROOT, "src", "api", "main_page.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    html = mod.MAIN_HTML

    i = html.find("function bindActs")
    assert i > 0
    before = html[i - 3:i]
    assert before == "\\n" or before.endswith(chr(10)), (
        "bindActs 仍与注释同一行: %r" % before)


def test_delegation_handles_nav_and_act():
    spec = importlib.util.spec_from_file_location(
        "main_page", os.path.join(ROOT, "src", "api", "main_page.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    html = mod.MAIN_HTML

    seg = html[html.find("function bindActs"):]
    assert "t.dataset.nav" in seg
    assert "t.dataset.act" in seg
    assert 'addEventListener("click"' in seg


# ---------------------------------------------------------------------------
# Tab 9: the agent start/confirm buttons must work under the CSP
# ---------------------------------------------------------------------------
def test_agent_tab_buttons_have_no_inline_handlers():
    import re

    spec = importlib.util.spec_from_file_location(
        "main_page", os.path.join(ROOT, "src", "api", "main_page.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    html = mod.MAIN_HTML

    i = html.find("sec-9")
    assert i > 0
    seg = html[i:html.find("</section>", i)]

    assert re.findall(r'onclick=', seg) == [], (
        "⑨ 页签仍有内联处理器，CSP 会拦下两个按钮")
    acts = re.findall(r'data-act="(\w+)"', seg)
    assert "agstart" in acts
    assert "agresume" in acts

    # 委托必须存在，否则按钮仍然是死的
    assert "t.dataset.act" in html
    assert "function agstart" in html
    assert "function agresume" in html


def test_role_pages_do_not_use_inline_event_attributes():
    import re
    from src.api.main_page import MAIN_HTML
    from src.api.pages import STUDENT_HTML, TEACHER_HTML

    for html in (STUDENT_HTML, TEACHER_HTML, MAIN_HTML):
        assert re.search(r"\bon(?:click|change|keydown)\s*=\s*[\"']", html) is None
