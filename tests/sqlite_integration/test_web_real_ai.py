"""Round-8 / m04212 任务一: the web page must be honest about which brain it uses.

REAL loopback HTTP against a real ThreadingHTTPServer. The "real model" here is a
LOCAL STUB router injected through router_factory - no network, no paid API, no
credential. What is being tested is the CONTRACT of the page and the API:

  * /api/health and /api/agent/turn say real_model vs local_substitute;
  * a real-model failure is reported as DEGRADED, never as AI success;
  * the credential never reaches the HTML or any JSON response.

NOT a real model E2E. The real paid-API run is scripts/demo_web_real_ai.py.
"""
import json
import os
import sys
import threading
import warnings

warnings.filterwarnings("ignore", category=PendingDeprecationWarning)
import httpx
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from src.api.app import V2Application, make_server
from src.contracts.enums import Intent
from src.persistence.seed import SYN

SA = {"X-Session-Token": "demo-student-a"}
TEACHER = {"X-Session-Token": "demo-teacher-1"}
SECRET = "sk-WEBTESTFAKEKEY0000000000"


class StubRouter(object):
    """Shaped like RealModelRouter: has classify_with_meta + describe()."""

    def __init__(self, intent=Intent.ASK_TODAY_TASK, degraded=False, reason=""):
        self.intent = intent
        self.degraded = degraded
        self.reason = reason

    def classify(self, text):
        return self.intent

    def classify_with_meta(self, text):
        # Faithful to RealModelRouter: a degraded call can only produce UNKNOWN.
        intent = Intent.UNKNOWN if self.degraded else self.intent
        meta = {"router_kind": "real_model_stub",
                "http_status": (500 if self.degraded else 200),
                "finish_reason": ("error" if self.degraded else "tool_calls"),
                "model_tool_call": intent.value,
                "latency_ms": 1, "degraded": self.degraded, "reason": self.reason,
                "key_fingerprint": "abcd1234", "model_id": "deepseek-flash",
                "model_write": {}}
        return intent, meta

    def describe(self):
        return {"router_id": "RealModelRouter(stub)", "model_id": "deepseek-flash",
                "base_url": "https://api.deepseek.com/", "key_fingerprint": "abcd1234",
                "is_local_substitute": False,
                "note": "real DeepSeek flash model, distinct from DSH dev model HY4"}


def _serve(tmp_path, factory):
    app = V2Application(str(tmp_path / "biz.db"), str(tmp_path / "ckpt.db"),
                        str(tmp_path / "trace.jsonl"), router_factory=factory)
    srv = make_server(app, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return "http://127.0.0.1:" + str(srv.server_address[1]), app, srv, th


@pytest.fixture()
def local_server(tmp_path):
    base, app, srv, th = _serve(tmp_path, None)
    yield base, app
    srv.shutdown(); srv.server_close(); th.join(timeout=5)


@pytest.fixture()
def real_server(tmp_path):
    base, app, srv, th = _serve(tmp_path, lambda: StubRouter())
    yield base, app
    srv.shutdown(); srv.server_close(); th.join(timeout=5)


def test_A1_health_local_mode(local_server):
    base, _ = local_server
    with httpx.Client(base_url=base, timeout=10) as c:
        h = c.get("/api/health").json()
        assert h["router_mode"] == "local_substitute"
        assert h["router_is_local_substitute"] is True
        assert "deterministic" in h["router"]
        assert "router_detail" not in h
        # TO-04/AI-01: model_role must DERIVE from the real assembly. In local
        # mode no remote model is called, so it is "local" (the old hard-coded
        # "intent_routing_only" claimed a real model was classifying intents).
        assert h["model_role"] == "local"
        assert h["capabilities"]["capability"] == "local"
        assert h["capabilities"]["remote_calls"] is False
        # Round-9: the label must never claim PostgreSQL when it is SQLite.
        assert "LOCAL SUBSTITUTE" in h["db"]
        assert h["persistence"]["postgres_configured"] is False


def test_A2_health_real_mode_never_publishes_the_key_fingerprint(real_server):
    """Round-9 req.4: /api/health is UNAUTHENTICATED.

    A key fingerprint is a hash of a secret; publishing it to anyone who can
    reach the port is unnecessary attack surface. The endpoint may say only
    *whether* a key is configured.
    """
    base, _ = real_server
    with httpx.Client(base_url=base, timeout=10) as c:
        h = c.get("/api/health").json()
        assert h["router_mode"] == "real_model"
        assert h["router_is_local_substitute"] is False
        d = h["router_detail"]
        assert d["model_id"] == "deepseek-flash"
        assert d["is_local_substitute"] is False
        assert "HY4" in d["note"]
        assert d["key_configured"] is True
        assert "key_fingerprint" not in d
        assert "abcd1234" not in json.dumps(h, ensure_ascii=False)
        blob = json.dumps(h, ensure_ascii=False)
        assert SECRET not in blob and "sk-" not in blob
        # The anonymous endpoint must also state what the model is allowed to do.
        # In real mode the label comes from describe_capabilities(): the routing
        # model classifies intent only, so the capability is intent_routing_only.
        assert h["model_role"] == "intent_routing_only"
        assert h["capabilities"]["capability"] == "intent_routing_only"
        assert h["capabilities"]["provider_family"] == "deepseek"
        assert h["model_role_note"] == h["capabilities"]["note"]


def test_A3_agent_turn_reports_router_mode_in_both_modes(local_server, real_server):
    for base, expected in ((local_server[0], "local_substitute"),
                           (real_server[0], "real_model")):
        with httpx.Client(base_url=base, timeout=20) as c:
            r = c.post("/api/agent/turn", headers=SA,
                       json={"mode": "start", "thread_id": "T-A3", "message": "今天要做什么"}).json()
            assert r["ok"] is True
            assert r["router_mode"] == expected
            assert r["router_is_local_substitute"] == (expected == "local_substitute")


def test_A4_real_model_degraded_is_not_disguised_as_success(tmp_path):
    base, _, srv, th = _serve(tmp_path, lambda: StubRouter(degraded=True, reason="http_500"))
    try:
        with httpx.Client(base_url=base, timeout=20) as c:
            r = c.post("/api/agent/turn", headers=SA,
                       json={"mode": "start", "thread_id": "T-A4",
                             "message": "今天要做什么"}).json()
            assert r["router_mode"] == "real_model"
            assert r["router_degraded"] is True
            assert r["router_reason"] == "http_500"
            assert r["intent"] == Intent.UNKNOWN.value
    finally:
        srv.shutdown(); srv.server_close(); th.join(timeout=5)


def test_A5_pages_carry_badge_and_never_the_credential(real_server):
    base, _ = real_server
    with httpx.Client(base_url=base, timeout=10) as c:
        for path in ("/", "/teacher"):
            t = c.get(path).text
            assert 'id="badge"' in t
            assert SECRET not in t and "sk-" not in t
            assert "experimental_bearer_token" not in t
        student = c.get("/").text
        assert "真实模型" in student and "本地模拟" in student
        assert "未伪造成功" in student          # degraded wording exists in the page
        teacher = c.get("/teacher").text
        assert "不会" in teacher and "停机" in teacher


def test_A6_teacher_page_has_real_verify_action(real_server):
    base, _ = real_server
    with httpx.Client(base_url=base, timeout=10) as c:
        t = c.get("/teacher").text
        assert "/api/anomaly/verify" in t
        assert "teacher_verified" in t and "needs_revision" in t
        assert "student_reported" in t
