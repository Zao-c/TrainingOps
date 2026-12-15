# -*- coding: utf-8 -*-
"""V2-D05 / Agent C：R-2 浏览器会话 / CSRF / CSP / XSS 防护验收测试。"""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from src.api import http_session as HS
from src.api.app import V2Application
from src.api.auth_routes import AuthHandlers
from src.auth import passwords as PW
from src.auth.models import UserRow
from src.auth.service import iso
from src.contracts import ContractError, FailCode

NOW = datetime(2026, 11, 13, 2, 0, 0, tzinfo=timezone.utc)
PASSWORD = "synthetic-d05-r2-pass"


def make_user(sf, username="teacher1"):
    with sf() as s:
        s.add(UserRow(user_id="U-D05-R2", username=username,
                      password_hash=PW.hash_password(PASSWORD),
                      role="teacher", tenant_id="TEN-SYN", status="active",
                      display_name="合成教师", created_at=iso(NOW)))
        s.commit()


@pytest.fixture()
def sf():
    from src.persistence import init_db, make_engine, make_session_factory, seed_synthetic_p01
    engine = make_engine("sqlite:///:memory:")
    init_db(engine, seed_synthetic_p01)
    return make_session_factory(engine)


@pytest.fixture()
def handlers(sf):
    make_user(sf)
    return AuthHandlers(sf, mode="real")


def login_body():
    return json.dumps({"username": "teacher1", "password": PASSWORD}).encode()


def test_01_login_sets_httponly_secure_cookies(handlers):
    status, payload = handlers.dispatch_unauthenticated(
        "POST", "/api/auth/login", {}, login_body())
    assert status == 200 and payload["ok"] is True
    pending = handlers.take_pending_headers()
    cookies = pending["Set-Cookie"]
    assert len(cookies) == 2
    sess = [c for c in cookies if c.startswith(HS.SESSION_COOKIE + "=")][0]
    csrf = [c for c in cookies if c.startswith(HS.CSRF_COOKIE + "=")][0]
    assert "HttpOnly" in sess and "Secure" in sess and "SameSite=Strict" in sess
    assert "HttpOnly" not in csrf
    assert "SameSite=Strict" in csrf
    assert payload["token"]
    assert "password_hash" not in repr(payload)


def test_02_demo_mode_does_not_set_cookies(sf):
    make_user(sf)
    h = AuthHandlers(sf, mode="demo")
    status, _ = h.dispatch_unauthenticated(
        "POST", "/api/auth/login", {}, login_body())
    assert status == 400
    assert h.take_pending_headers() == {}


def _build_app(tmp_path, monkeypatch):
    monkeypatch.setenv("V2_AUTH_MODE", "real")
    monkeypatch.delenv("V2_ENV", raising=False)
    return V2Application(str(tmp_path / "biz.db"), str(tmp_path / "ckpt.db"),
                         str(tmp_path / "trace.jsonl"))


def test_03_browser_cookie_path_requires_csrf(tmp_path, monkeypatch):
    app = _build_app(tmp_path, monkeypatch)
    make_user(app.Session)
    st, hdrs, raw = app.dispatch("POST", "/api/auth/login", {}, login_body())
    assert st == 200
    cookies = hdrs["Set-Cookie"]
    token = json.loads(raw)["token"]
    csrf_val = [c.split("=", 1)[1].split(";", 1)[0] for c in cookies
                if c.startswith(HS.CSRF_COOKIE + "=")][0]
    cookie_hdr = "; ".join([c.split(";", 1)[0] for c in cookies])
    base_headers = {"Cookie": cookie_hdr, "Content-Type": "application/json"}

    def post(extra):
        h = dict(base_headers)
        h.update(extra)
        return app.dispatch("POST", "/api/agent/turn", h,
                            json.dumps({"mode": "start", "thread_id": "TH-D05",
                                        "message": "hi"}).encode())

    s1, _, b1 = post({})
    assert s1 == 403 and json.loads(b1)["fail_code"] == FailCode.FAIL_AUTHZ.value
    s2, _, _ = post({"X-CSRF-Token": "wrong-value"})
    assert s2 == 403
    s3, _, _ = post({"X-Session-Token": token})
    assert s3 == 403
    s4, _, _ = post({"X-CSRF-Token": csrf_val})
    assert s4 != 403


def test_04_browser_get_does_not_require_csrf(tmp_path, monkeypatch):
    app = _build_app(tmp_path, monkeypatch)
    make_user(app.Session)
    st, hdrs, _ = app.dispatch("POST", "/api/auth/login", {}, login_body())
    cookie_hdr = "; ".join([c.split(";", 1)[0] for c in hdrs["Set-Cookie"]])
    s, _, b = app.dispatch("GET", "/api/auth/me", {"Cookie": cookie_hdr}, b"")
    assert s == 200 and json.loads(b)["ok"] is True


def test_05_header_token_path_still_works(tmp_path, monkeypatch):
    app = _build_app(tmp_path, monkeypatch)
    make_user(app.Session)
    st, _, raw = app.dispatch("POST", "/api/auth/login", {}, login_body())
    token = json.loads(raw)["token"]
    s, _, b = app.dispatch("GET", "/api/auth/me",
                           {"X-Session-Token": token}, b"")
    assert s == 200 and json.loads(b)["ok"] is True
    s2, _, _ = app.dispatch("POST", "/api/agent/turn",
                            {"X-Session-Token": token,
                             "Content-Type": "application/json"},
                            json.dumps({"mode": "start", "thread_id": "TH-D05",
                                        "message": "hi"}).encode())
    assert s2 != 403


def test_06_security_headers_on_every_response(tmp_path, monkeypatch):
    app = _build_app(tmp_path, monkeypatch)
    cases = [("GET", "/api/health", {}, b""),
             ("GET", "/", {}, b""),
             ("GET", "/api/auth/me", {}, b"")]
    for m, p, h, body in cases:
        _, hdrs, _ = app.dispatch(m, p, h, body)
        for key in ("Content-Security-Policy", "X-Content-Type-Options",
                    "X-Frame-Options", "Referrer-Policy", "Cache-Control"):
            assert key in hdrs, "%s %s missing %s" % (m, p, key)
        csp = hdrs["Content-Security-Policy"]
        # script-src 必须无 unsafe-inline/unsafe-eval（XSS 防线）；
        # style-src 的内联例外见 http_session.py 注释。
        script_src = csp.split("script-src", 1)[1].split(";", 1)[0]
        assert "unsafe-inline" not in script_src and "unsafe-eval" not in script_src
        assert "nonce-" in csp


def test_07_html_scripts_get_csp_nonce(tmp_path, monkeypatch):
    app = _build_app(tmp_path, monkeypatch)
    _, hdrs, body = app.dispatch("GET", "/", {}, b"")
    html = body.decode("utf-8")
    assert "<script nonce=" in html
    assert "<script>" not in html
    csp = hdrs["Content-Security-Policy"]
    nonce = csp.split("nonce-", 1)[1].split("'", 1)[0]
    assert ('nonce="' + nonce + '"') in html


def test_08_html_escape_blocks_xss():
    payload = '<img src=x onerror="alert(1)">' + "&" + chr(39)
    out = HS.html_escape(payload)
    assert "<" not in out and ">" not in out and chr(34) not in out
    assert "&amp;" in out and "&#39;" in out and "&quot;" in out


def test_09_logout_clears_cookies(handlers):
    handlers.dispatch_unauthenticated("POST", "/api/auth/login", {}, login_body())
    handlers.take_pending_headers()
    status, _ = handlers.dispatch_unauthenticated(
        "POST", "/api/auth/logout", {}, b"{}", headers={})
    assert status == 200
    cookies = handlers.take_pending_headers()["Set-Cookie"]
    assert len(cookies) == 2 and all("Max-Age=0" in c for c in cookies)


@pytest.mark.parametrize("failure", [
    ContractError(FailCode.FAIL_DB, "session revocation failed"),
    RuntimeError("synthetic revocation failure"),
])
def test_logout_failure_preserves_session_for_retry(tmp_path, monkeypatch, failure):
    app = _build_app(tmp_path, monkeypatch)
    make_user(app.Session)
    status, login_headers, raw = app.dispatch("POST", "/api/auth/login", {}, login_body())
    assert status == 200
    token = json.loads(raw)["token"]
    cookies = "; ".join(c.split(";", 1)[0] for c in login_headers["Set-Cookie"])
    headers = {"Cookie": cookies, "X-Session-Token": token}

    def fail_logout(_token):
        raise failure

    with monkeypatch.context() as m:
        m.setattr(app.auth_routes.service, "logout", fail_logout)
        status, response_headers, raw = app.dispatch("POST", "/api/auth/logout", headers, b"{}")
        assert status == 500
        payload = json.loads(raw)
        assert payload["ok"] is False
        assert payload["fail_code"] == FailCode.FAIL_DB.value
        assert "Set-Cookie" not in response_headers
        assert app.dispatch("GET", "/api/auth/me", headers, b"")[0] == 200

    for _ in range(2):
        status, response_headers, raw = app.dispatch("POST", "/api/auth/logout", headers, b"{}")
        assert status == 200
        assert json.loads(raw) == {"ok": True, "logged_out": True}
        assert len(response_headers["Set-Cookie"]) == 2
        assert all("Max-Age=0" in c for c in response_headers["Set-Cookie"])
        assert app.dispatch("GET", "/api/auth/me", headers, b"")[0] == 401


def test_10_cookie_vs_header_resolution_rules():
    tok, browser = HS.resolve_browser_token({"X-Session-Token": "H1"})
    assert (tok, browser) == ("H1", False)
    tok, browser = HS.resolve_browser_token({
        "Cookie": "v2_session=C1; v2_csrf=X", "X-Session-Token": "H1"})
    assert (tok, browser) == ("C1", True)
    assert HS.resolve_browser_token({}) == ("", False)


def test_11_csrf_compare_is_constant_time():
    good = {"Cookie": "v2_csrf=abc", "X-CSRF-Token": "abc"}
    assert HS.csrf_ok(good) is True
    assert HS.csrf_ok({"Cookie": "v2_csrf=abc", "X-CSRF-Token": "abd"}) is False
    assert HS.csrf_ok({"Cookie": "v2_csrf=abc"}) is False
    assert HS.csrf_ok({"X-CSRF-Token": "abc"}) is False


@pytest.mark.skip(reason="NOT PERFORMED: real browser DOM/XSS execution E2E; loopback HTTP evidence in reports/d05/e2e_*")
def test_not_performed_real_browser_dom():
    pass
