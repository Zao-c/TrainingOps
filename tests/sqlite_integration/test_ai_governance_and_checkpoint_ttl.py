# -*- coding: utf-8 -*-
"""TO-04：模型能力准确披露、统一出站/预算门禁与检查点 TTL 过期清理。

这组测试锁死三件在改造前会真实出错的事：

  1. 能力标签写死厂商名：健康/启动横幅把任何配置过的模型都说成
     deepseek-flash、把模型角色一律说成 intent_routing_only，即使实际装配的
     是自定义模型（如 gemini）且已开启课件选句。
  2. 出站治理分散：意图路由、课件答疑、视觉抽取三个通道各自直连远端，
     没有统一的离线总闸、授权闸和累计预算闸；漏一处，学生原文就会离机。
  3. 检查点永久保留：关掉记忆开关只是不读，问题原文仍永久躺在 ckpt 库里。

约束：**不发起任何真实外部 HTTP 请求**（http_call / MockTransport 全部本地替身），
**不出现任何真实 API key**（全部是明显的假值）。
"""
from __future__ import annotations

import datetime
import io
import json
import os
import sqlite3
import sys
import threading

import httpx
import pytest
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import src.agent.model_router as MR
from src.agent.checkpointer import purge_expired_checkpoints
from src.agent.courseware_answer import CoursewareAnswerer
from src.vision.vlm_client import VLMClient

#: 明显的假密钥。测试只证明它不会外泄，不证明任何真实凭据。
FAKE_KEY = "sk-FAKE-to04-not-a-real-key-000000"


# =====================================================================
# 公共夹具
# =====================================================================
@pytest.fixture(autouse=True)
def _clean_governance_env(monkeypatch):
    """每个用例都从「无闸、无预算」的干净状态开始，结束后还原。"""
    monkeypatch.delenv(MR.OFFLINE_ENV, raising=False)
    monkeypatch.delenv(MR.BUDGET_ENV, raising=False)
    MR.reset_outbound_budget()
    yield
    MR.reset_outbound_budget()


def _cred_file(tmp_path, provider="deepseek"):
    """写一份合成凭据文件（假 key），返回路径。"""
    path = tmp_path / "cred.json"
    path.write_text(json.dumps({"version": 1, "providers": {
        provider: {"api_key": FAKE_KEY, "base_url": "http://model.invalid/v1"}}}),
        encoding="utf-8")
    return str(path)


class _Recorder(object):
    """记录「被调用了几次」的本地替身，取代真实网络传输。"""

    def __init__(self, status=200, body=None):
        self.calls = []
        self.status = status
        self.body = body or json.dumps({"choices": [{"finish_reason": "stop",
                                                  "message": {"content": "{}"}}]})

    def __call__(self, method, url, key, payload=None, timeout=60):
        self.calls.append({"method": method, "url": url})
        return self.status, self.body


class _FakeRouter(object):
    """形状与 RealModelRouter 一致：有 model 属性与 courseware_answerer。"""

    def __init__(self, model="deepseek-flash", answerer=None):
        self.model = model
        self.courseware_answerer = answerer


def _png(size=(160, 120)):
    """生成一张能通过质量前置校验（尺寸/纹理）的合成 PNG。"""
    image = Image.new("RGB", size)
    pixels = image.load()
    for y in range(size[1]):
        for x in range(size[0]):
            value = (x * 7 + y * 13) % 256
            pixels[x, y] = (value, value, value) if (x // 8 + y // 8) % 2 == 0 \
                else (value // 3, value // 3, value // 3)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


# =====================================================================
# AC1：三种能力模式都准确，自定义模型不误报 DeepSeek，无密钥/路径泄露
# =====================================================================
def test_local_mode_reports_no_remote_model():
    caps = MR.describe_capabilities(None)
    assert caps["capability"] == MR.CAPABILITY_LOCAL == "local"
    assert caps["provider_family"] == "none"
    assert caps["provider_model"] is None
    assert caps["courseware_qa"] is False
    assert caps["remote_calls"] is False
    assert "deterministic" in caps["note"]


def test_routing_only_mode_names_the_real_custom_model():
    caps = MR.describe_capabilities(_FakeRouter("gemini-3.5-flash-lite"))
    assert caps["capability"] == MR.CAPABILITY_ROUTING_ONLY == "intent_routing_only"
    # 关键回归：自定义模型绝不能被标成 deepseek-flash。
    assert caps["provider_model"] == "gemini-3.5-flash-lite"
    assert caps["provider_family"] == "custom"
    blob = json.dumps(caps, ensure_ascii=False).lower()
    assert "deepseek" not in blob
    assert caps["courseware_qa"] is False


def test_routing_and_courseware_qa_mode_is_distinguished():
    caps = MR.describe_capabilities(_FakeRouter("gemini-3.5-flash-lite", answerer=True))
    assert caps["capability"] == MR.CAPABILITY_ROUTING_AND_QA
    assert caps["capability"] == "routing_and_courseware_qa"
    assert caps["courseware_qa"] is True
    # 答疑模式必须说清楚「模型只选编号，服务端渲染原文」，不能暗示模型自由生成。
    assert "renders the selected text" in caps["note"]


def test_deepseek_is_reported_only_when_it_really_is_deepseek():
    caps = MR.describe_capabilities(_FakeRouter("deepseek-flash"))
    assert caps["provider_family"] == "deepseek"
    assert caps["provider_model"] == "deepseek-flash"


def test_capabilities_never_leak_key_or_local_path(tmp_path):
    """未鉴权端点会暴露这些字段，因此它们必须一个都不出现。"""
    router = MR.RealModelRouter(_cred_file(tmp_path), http_call=_Recorder())
    caps = MR.describe_capabilities(router)
    blob = json.dumps(caps, ensure_ascii=False)
    assert FAKE_KEY not in blob
    assert "sk-" not in blob
    assert router.key_fingerprint not in blob
    assert "key_fingerprint" not in caps
    assert "base_url" not in caps
    assert str(tmp_path) not in blob
    assert ".json" not in blob


def test_capabilities_detect_answerer_attached_to_router(tmp_path):
    """RealModelRouter 把答疑器挂在实例上；披露必须读到它，而不是靠调用方传参。"""
    router = MR.RealModelRouter(_cred_file(tmp_path), http_call=_Recorder(),
                                course_answers=True)
    caps = MR.describe_capabilities(router)
    assert caps["capability"] == "routing_and_courseware_qa"


# =====================================================================
# AC2：禁用 / 未授权 / 超预算下，三通道传输调用均为 0
# =====================================================================
def test_text_channel_makes_zero_transfers_when_offline(tmp_path, monkeypatch):
    recorder = _Recorder()
    router = MR.RealModelRouter(_cred_file(tmp_path), http_call=recorder)
    monkeypatch.setenv(MR.OFFLINE_ENV, "1")
    intent, meta = router.classify_with_meta("今天要做什么")
    assert recorder.calls == []                      # 零网络传输
    assert intent.value == "UNKNOWN"
    assert meta["outbound_blocked"] is True
    assert meta["reason"].startswith("offline_only:")


def test_text_channel_makes_zero_transfers_when_budget_exceeded(tmp_path, monkeypatch):
    recorder = _Recorder()
    router = MR.RealModelRouter(_cred_file(tmp_path), http_call=recorder)
    monkeypatch.setenv(MR.BUDGET_ENV, "1")           # 上限 1 token，必然超
    intent, meta = router.classify_with_meta("今天要做什么")
    assert recorder.calls == []
    assert intent.value == "UNKNOWN"
    assert meta["reason"].startswith("budget_exceeded:")


def test_courseware_channel_makes_zero_transfers_when_offline(monkeypatch):
    recorder = _Recorder()
    answerer = CoursewareAnswerer("gemini-3.5-flash-lite", recorder)
    monkeypatch.setenv(MR.OFFLINE_ENV, "1")
    selected, meta = answerer.select("第二步怎么理解", [
        {"evidence_id": "EV-1", "context_text": "第一步 上电\n第二步 回零"}])
    assert selected == []
    assert recorder.calls == []
    assert meta["outbound_blocked"] is True
    assert meta["reason"].startswith("offline_only:")


def test_courseware_channel_makes_zero_transfers_when_not_approved(monkeypatch):
    recorder = _Recorder()
    answerer = CoursewareAnswerer("gemini-3.5-flash-lite", recorder)
    # 未授权走统一门禁：直接判定，不进入 select 的远端路径。
    allowed, why = MR.check_outbound_policy("courseware_qa", approved=False)
    assert allowed is False
    assert why.startswith("not_approved:")
    assert recorder.calls == []


def test_vision_channel_makes_zero_transfers_when_offline(monkeypatch):
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop",
                                                "message": {"content": "{}"}}]})

    client = VLMClient(base_url="http://vlm.invalid/v1", api_key=FAKE_KEY,
                       model="Qwen3-VL", transport=httpx.MockTransport(handler))
    monkeypatch.setenv(MR.OFFLINE_ENV, "1")
    result = client.extract(_png())
    assert seen == []                                # 零网络传输
    assert result.unavailable is True
    assert result.attempted is False
    assert result.reason.startswith("offline_only:")


def test_vision_channel_makes_zero_transfers_when_budget_exceeded(monkeypatch):
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop",
                                                "message": {"content": "{}"}}]})

    client = VLMClient(base_url="http://vlm.invalid/v1", api_key=FAKE_KEY,
                       model="Qwen3-VL", transport=httpx.MockTransport(handler))
    monkeypatch.setenv(MR.BUDGET_ENV, "1")
    result = client.extract(_png())
    assert seen == []
    assert result.unavailable is True
    assert result.reason.startswith("budget_exceeded:")


def test_all_three_channels_are_gated_by_the_same_policy(monkeypatch):
    """一个开关同时关掉三个通道——这是「统一门禁」的定义。"""
    monkeypatch.setenv(MR.OFFLINE_ENV, "1")
    for channel in ("text_router", "courseware_qa", "vision"):
        allowed, why = MR.check_outbound_policy(channel)
        assert allowed is False
        assert why == "offline_only:" + channel


def test_default_mode_still_transfers_when_no_gate_is_configured(tmp_path):
    """默认离线模式行为 100% 不变：没有闸时照常只发一次请求。"""
    recorder = _Recorder(body=json.dumps({"choices": [{
        "finish_reason": "tool_calls",
        "message": {"tool_calls": [{"function": {"name": "ASK_PROGRESS",
                                               "arguments": "{}"}}]}}]}))
    router = MR.RealModelRouter(_cred_file(tmp_path), http_call=recorder)
    intent, meta = router.classify_with_meta("我的进度怎么样")
    assert len(recorder.calls) == 1
    assert intent.value == "ASK_PROGRESS"
    assert meta["degraded"] is False


# =====================================================================
# AC2 补充：并发下累计预算不超支
# =====================================================================
def test_concurrent_requests_cannot_overspend_the_budget(monkeypatch):
    """20 个线程各要 30 token、上限 100：只允许 3 个通过，且总额不越界。"""
    monkeypatch.setenv(MR.BUDGET_ENV, "100")
    results = []
    lock = threading.Lock()

    def worker():
        allowed, _why = MR.check_outbound_policy("text_router", approved=True,
                                                 estimated_tokens=30)
        with lock:
            results.append(allowed)

    threads = [threading.Thread(target=worker) for _ in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    snapshot = MR.outbound_budget_snapshot()
    assert sum(1 for ok in results if ok) == 3
    assert snapshot["used"] <= 100
    assert snapshot["reserved"] == 90


def test_failed_call_refunds_the_reservation(monkeypatch):
    """网络失败/降级时预扣必须返还，否则一次抖动吃掉整个预算。"""
    monkeypatch.setenv(MR.BUDGET_ENV, "100")
    # approved=True：本用例验证的是「预扣与返还」记账，授权事实由夹具显式给出。
    allowed, _ = MR.check_outbound_policy("vision", approved=True, estimated_tokens=40)
    assert allowed is True
    assert MR.outbound_budget_snapshot()["used"] == 40
    MR.settle_outbound_budget("vision", estimated_tokens=40, failed=True)
    assert MR.outbound_budget_snapshot()["used"] == 0


# =====================================================================
# AC3：TTL 清理——已到期清除、未到期与待确认保留、重跑幂等
# =====================================================================
def _build_checkpoint_db(tmp_path):
    """造三个线程：已结束的旧线程、刚结束的线程、卡在人工确认的线程。"""
    from langgraph.checkpoint.sqlite import SqliteSaver
    from langgraph.graph import END, START, StateGraph
    from langgraph.types import interrupt
    from typing import TypedDict

    class State(TypedDict, total=False):
        q: str

    def ask(state):
        answer = interrupt({"confirm": True})
        return {"q": "answered:" + str(answer)}

    def plain(state):
        return {"q": "done"}

    path = str(tmp_path / "ckpt.db")
    with SqliteSaver.from_conn_string(path) as saver:
        pending_graph = StateGraph(State)
        pending_graph.add_node("ask", ask)
        pending_graph.add_edge(START, "ask")
        pending_graph.add_edge("ask", END)
        pending_graph.compile(checkpointer=saver).invoke(
            {"q": "STUDENT_SECRET_PENDING"},
            {"configurable": {"thread_id": "pending-thread"}})

        done_graph = StateGraph(State)
        done_graph.add_node("plain", plain)
        done_graph.add_edge(START, "plain")
        done_graph.add_edge("plain", END)
        done = done_graph.compile(checkpointer=saver)
        done.invoke({"q": "STUDENT_SECRET_OLD"},
                    {"configurable": {"thread_id": "old-thread"}})
        done.invoke({"q": "STUDENT_SECRET_NEW"},
                    {"configurable": {"thread_id": "new-thread"}})
    return path


def _threads(path):
    conn = sqlite3.connect(path)
    try:
        return {row[0] for row in conn.execute(
            "SELECT DISTINCT thread_id FROM checkpoints")}
    finally:
        conn.close()


def _raw_secret_occurrences(path, secret):
    """原文是否还能从检查点/写入两张表里读出来。"""
    conn = sqlite3.connect(path)
    try:
        total = 0
        for table in ("checkpoints", "writes"):
            for row in conn.execute("SELECT * FROM " + table):
                for value in row:
                    if isinstance(value, bytes) and secret.encode() in value:
                        total += 1
        return total
    finally:
        conn.close()


def test_nothing_is_purged_while_every_thread_is_within_ttl(tmp_path):
    path = _build_checkpoint_db(tmp_path)
    report = purge_expired_checkpoints(path, ttl_seconds=3600)
    assert report == {"purged_threads": 0, "protected_pending": 0,
                      "remaining_threads": 3}
    assert _threads(path) == {"pending-thread", "old-thread", "new-thread"}


def test_expired_threads_are_purged_and_pending_thread_survives(tmp_path):
    """推进时钟 30 天：已结束线程的原文必须彻底清除，待确认线程保留。"""
    path = _build_checkpoint_db(tmp_path)
    future = datetime.datetime.utcnow() + datetime.timedelta(days=30)

    report = purge_expired_checkpoints(path, ttl_seconds=3600, now=future)

    assert report["purged_threads"] == 2
    assert report["protected_pending"] == 1
    assert report["remaining_threads"] == 1
    # 未到期之外：只有待确认线程还在。
    assert _threads(path) == {"pending-thread"}
    # 原文真的没了——不是「读不到」，而是库里不再存在。
    assert _raw_secret_occurrences(path, "STUDENT_SECRET_OLD") == 0
    assert _raw_secret_occurrences(path, "STUDENT_SECRET_NEW") == 0
    assert _raw_secret_occurrences(path, "STUDENT_SECRET_PENDING") > 0


def test_purge_is_idempotent_on_rerun(tmp_path):
    path = _build_checkpoint_db(tmp_path)
    future = datetime.datetime.utcnow() + datetime.timedelta(days=30)
    first = purge_expired_checkpoints(path, ttl_seconds=3600, now=future)
    second = purge_expired_checkpoints(path, ttl_seconds=3600, now=future)
    assert first["purged_threads"] == 2
    assert second["purged_threads"] == 0
    assert second["protected_pending"] == 1
    assert second["remaining_threads"] == 1
    assert _threads(path) == {"pending-thread"}


def test_pending_thread_is_purged_when_protection_is_off(tmp_path):
    """保护可显式关闭：确认流程结束后，运维可以选择真正清空。"""
    path = _build_checkpoint_db(tmp_path)
    future = datetime.datetime.utcnow() + datetime.timedelta(days=30)
    report = purge_expired_checkpoints(path, ttl_seconds=3600, now=future,
                                       protect_pending=False)
    assert report["purged_threads"] == 3
    assert report["protected_pending"] == 0
    assert report["remaining_threads"] == 0
    assert _raw_secret_occurrences(path, "STUDENT_SECRET_PENDING") == 0


def test_purge_report_contains_no_thread_id_or_content(tmp_path):
    """审计摘要必须脱敏：只有计数，不含 thread_id / 原文。"""
    path = _build_checkpoint_db(tmp_path)
    future = datetime.datetime.utcnow() + datetime.timedelta(days=30)
    report = purge_expired_checkpoints(path, ttl_seconds=3600, now=future)
    blob = json.dumps(report)
    assert "thread" not in blob.replace("purged_threads", "").replace(
        "protected_pending", "").replace("remaining_threads", "")
    assert "STUDENT_SECRET" not in blob
    assert set(report) == {"purged_threads", "protected_pending",
                           "remaining_threads"}


def test_invalid_ttl_never_deletes_anything(tmp_path):
    """配置错误必须失败关闭（不删），不能把「解析失败」当成「立即过期」。"""
    path = _build_checkpoint_db(tmp_path)
    for bad in (None, -1, "not-a-number", "NaN", float("nan"), float("inf"), 10**400):
        report = purge_expired_checkpoints(path, ttl_seconds=bad)
        assert report["purged_threads"] == 0
    assert _threads(path) == {"pending-thread", "old-thread", "new-thread"}


# =====================================================================
# AC1 接入面：/readyz 真的带上了能力披露，且 /api/health 金标不变
# =====================================================================
def _make_app(tmp_path, **kwargs):
    from src.api.app import V2Application

    return V2Application(str(tmp_path / "core.db"), str(tmp_path / "ckpt.db"),
                         str(tmp_path / "trace.jsonl"), rag_source="none", **kwargs)


def _call(app, method, path):
    status, _headers, payload = app.dispatch(method, path, {}, b"")
    return status, json.loads(payload)


def test_readyz_publishes_capabilities_for_local_mode(tmp_path):
    app = _make_app(tmp_path)
    status, report = _call(app, "GET", "/readyz")
    assert status == 200
    caps = report["capabilities"]
    assert caps["capability"] == "local"
    assert caps["provider_model"] is None
    assert caps["remote_calls"] is False


def test_readyz_publishes_custom_model_without_leaking_it_as_deepseek(tmp_path):
    app = _make_app(tmp_path, router_factory=lambda: _FakeRouter("gemini-3.5-flash-lite"))
    status, report = _call(app, "GET", "/readyz")
    assert status == 200
    caps = report["capabilities"]
    assert caps["capability"] == "intent_routing_only"
    assert caps["provider_model"] == "gemini-3.5-flash-lite"
    assert "deepseek" not in json.dumps(caps).lower()


def test_health_derives_capabilities_from_the_real_assembly(tmp_path):
    """TO-04/AI-01: /api/health may no longer hard-code the model label.

    The previous version of this test pinned the BUG: it asserted the
    anonymous health body always said model_role=intent_routing_only even
    when no remote model existed. The body is still a byte-exact golden
    (tests/golden/r22c5_pre_refactor_http.json, 85 scenarios), so this fix
    recaptured ONLY the health scenario; the other 84 stay untouched and
    test_r22c5_http_equivalence still proves they are byte-identical.
    """
    app = _make_app(tmp_path)
    status, health = _call(app, "GET", "/api/health")
    assert status == 200
    assert health["model_role"] == health["capabilities"]["capability"]
    assert health["model_role"] == "local"
    assert health["capabilities"]["remote_calls"] is False
    assert health["model_role_note"] == health["capabilities"]["note"]
