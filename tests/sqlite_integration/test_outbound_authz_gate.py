# -*- coding: utf-8 -*-
"""TO-SEC-02：外部模型出站门禁 fail-closed + 课件片段授权联动。

背景（真实缺陷）
----------------
`check_outbound_policy(channel, *, approved: bool = True, ...)` 的默认值是
**放行**。三个调用方（RealModelRouter / CoursewareAnswerer / VLMClient）
都没有显式传授权结果，于是"授权"这件事从来没被任何一行代码检查过：
只要拼接出请求就会发出去。同时课件通道把最多 32 条课件原文发给远端模型，
却完全没有联动 `src/library/authz.py::can_send_external()`——教师自编、
从未做过敏感检查的校本草稿同样会被发出去。

本文件锁定三件事：
  1. 默认（不传 approved）必须拦下，且零网络传输；
  2. 未通过 can_send_external() 的课件片段不得出现在出站 payload 里；
  3. 授权通过后必须正常放行（闸门不能宽到把合法调用一起拦死）。
"""
from __future__ import annotations

import json
import os
import sys

import httpx
import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from src.agent import model_router as MR
from src.agent.courseware_answer import CoursewareAnswerer
from src.library.authz import can_send_external
from src.teaching.courseware import (
    SYNTHETIC_COURSEWARE_SOURCE,
    courseware_sensitive_status,
)
from src.vision.vlm_client import VLMClient


class _Recorder:
    """记录每一次真实出站调用；路由/课件通道都通过它判断"有没有发"。

    默认返回一个合法的空选择，保证"放行"路径能走完而不抛异常。
    """

    def __init__(self, body=None):
        self.calls = []
        self._body = body or json.dumps({"choices": [{
            "finish_reason": "stop", "message": {"content": '{"lines": []}'}}]})

    def __call__(self, method, url, key, payload, timeout=60):
        self.calls.append(payload)
        return 200, self._body


class _CoursewareRecorder:
    """课件通道的完成函数只接收 payload（见 CoursewareAnswerer.__init__）。"""

    def __init__(self, body=None):
        self.calls = []
        self._body = body or json.dumps({"choices": [{
            "finish_reason": "stop", "message": {"content": '{"lines": []}'}}]})

    def __call__(self, payload):
        self.calls.append(payload)
        return 200, self._body


def _cred_file(tmp_path):
    path = tmp_path / "cred.json"
    path.write_text('{"providers":{"deepseek":{"api_key":"test-only"}}}', encoding="utf-8")
    return str(path)


# --------------------------------------------------------------------- #
# 1. 默认拒绝：不传 approved 必须拦下
# --------------------------------------------------------------------- #
@pytest.mark.parametrize("channel", ("text_router", "courseware_qa", "vision"))
def test_policy_defaults_to_deny_on_every_channel(monkeypatch, channel):
    """三通道共用同一默认值：漏传授权就是拒绝，而不是默默放行。"""
    monkeypatch.delenv(MR.OFFLINE_ENV, raising=False)
    monkeypatch.delenv(MR.BUDGET_ENV, raising=False)

    allowed, why = MR.check_outbound_policy(channel)

    assert allowed is False
    assert why == "not_approved:" + channel


def test_policy_still_allows_when_explicitly_approved(monkeypatch):
    """对照组：显式授权后必须放行，证明上面的拒绝来自授权闸而非其它闸。"""
    monkeypatch.delenv(MR.OFFLINE_ENV, raising=False)
    monkeypatch.delenv(MR.BUDGET_ENV, raising=False)

    allowed, why = MR.check_outbound_policy("courseware_qa", approved=True)

    assert allowed is True
    assert why == "allowed:courseware_qa"


def test_denied_policy_reserves_no_budget(monkeypatch):
    """被拒绝的出站不得留下预扣，否则拒绝本身会悄悄吃掉预算。"""
    monkeypatch.delenv(MR.BUDGET_ENV, raising=False)
    before = MR.outbound_budget_snapshot()["reserved"]
    MR.check_outbound_policy("courseware_qa", estimated_tokens=999)
    assert MR.outbound_budget_snapshot()["reserved"] == before


# --------------------------------------------------------------------- #
# 2. 课件片段授权联动
# --------------------------------------------------------------------- #
def test_courseware_fragment_without_sensitive_check_never_leaves(monkeypatch):
    """未通过 can_send_external() 的片段：零网络传输，且 payload 里没有原文。"""
    monkeypatch.delenv(MR.OFFLINE_ENV, raising=False)
    recorder = _CoursewareRecorder()
    answerer = CoursewareAnswerer("gemini-3.5-flash-lite", recorder)

    selected, meta = answerer.select("第二步怎么理解", [{
        "evidence_id": "CW-UNCHECKED",
        "context_text": "校本原始教案正文：教师手机号 13800000000",
        "sensitive_status": "未检查",
    }])

    assert selected == []
    assert recorder.calls == []                          # 一条请求都没发
    assert meta["outbound_blocked"] is True
    assert meta["reason"] == "source_not_approved_for_external_model"


def test_courseware_fragment_with_safe_status_is_sent(monkeypatch):
    """授权通过的片段正常出站，且 request 只含该片段的可读行。"""
    monkeypatch.delenv(MR.OFFLINE_ENV, raising=False)
    recorder = _CoursewareRecorder()
    answerer = CoursewareAnswerer("gemini-3.5-flash-lite", recorder)

    selected, meta = answerer.select("第二步怎么理解", [{
        "evidence_id": "CW-SAFE",
        "context_text": "第一步 上电\n第二步 回零",
        "sensitive_status": "SAFE",
    }])

    assert selected == []
    assert len(recorder.calls) == 1
    # 放行路径不设 outbound_blocked（该键只在被拦截时出现）。
    assert meta.get("outbound_blocked") is not True
    sent = json.dumps(recorder.calls[0], ensure_ascii=False)
    assert "第二步 回零" in sent


def test_only_safe_fragments_enter_the_payload(monkeypatch):
    """混合输入：SAFE 片段出站，未检查片段的行绝不出现。"""
    monkeypatch.delenv(MR.OFFLINE_ENV, raising=False)
    recorder = _CoursewareRecorder()
    answerer = CoursewareAnswerer("gemini-3.5-flash-lite", recorder)

    answerer.select("第二步怎么理解", [
        {"evidence_id": "CW-SAFE", "context_text": "第一步 上电",
         "sensitive_status": "SAFE"},
        {"evidence_id": "CW-RAW", "context_text": "CONFIDENTIAL-RAW-教案正文",
         "sensitive_status": "BLOCKED"},
    ])

    assert len(recorder.calls) == 1
    sent = json.dumps(recorder.calls[0], ensure_ascii=False)
    assert "第一步 上电" in sent
    assert "CONFIDENTIAL-RAW-教案正文" not in sent


@pytest.mark.parametrize("status", ("SAFE", "已脱敏", "脱敏后安全"))
def test_can_send_external_accepts_only_cleared_statuses(status):
    """放行集合与授权登记保持一致：只有明确结论才允许外发。"""
    assert can_send_external(status) is True


@pytest.mark.parametrize("status", ("", None, "未检查", "NEEDS_REVIEW", "BLOCKED"))
def test_can_send_external_refuses_everything_else(status):
    assert can_send_external(status) is False


def test_missing_sensitive_status_is_treated_as_unchecked():
    """字段缺失不得被当成 SAFE：缺省即未检查。"""
    assert can_send_external(None) is False


# --------------------------------------------------------------------- #
# 3. 来源判定：只有项目自制的合成课件才是 SAFE
# --------------------------------------------------------------------- #
def test_synthetic_courseware_is_marked_safe():
    assert courseware_sensitive_status(SYNTHETIC_COURSEWARE_SOURCE) == "SAFE"


@pytest.mark.parametrize("source", (
    "教师自编仿真课件",
    "校本教案（2026 第一学期）",
    "",
    None,
))
def test_unknown_courseware_sources_are_not_safe(source):
    """未登记的来源一律"未检查"——这正是教师自编课件的真实状态。"""
    assert courseware_sensitive_status(source) == "未检查"


def test_synthetic_source_constant_is_shared_with_the_seed_script():
    """唯一事实来源：种子脚本必须引用同一常量，否则两边会漂移。"""
    from scripts import courseware_demo

    assert courseware_demo.SOURCE == SYNTHETIC_COURSEWARE_SOURCE


# --------------------------------------------------------------------- #
# 4. 路由与视觉通道：未授权时零网络
# --------------------------------------------------------------------- #
def test_router_blocks_when_offline_and_sends_nothing(monkeypatch, tmp_path):
    """路由通道：离线总闸关闭时一条请求都不发。"""
    recorder = _Recorder()
    router = MR.RealModelRouter(_cred_file(tmp_path), http_call=recorder)
    monkeypatch.setenv(MR.OFFLINE_ENV, "1")

    intent, meta = router.classify_with_meta("我的进度怎么样")

    assert intent.value == "UNKNOWN"
    assert recorder.calls == []
    assert meta["outbound_blocked"] is True
    assert meta["reason"].startswith("offline_only:")


def test_vision_blocks_when_offline_and_sends_nothing(monkeypatch):
    """视觉通道：离线时零网络传输，并如实标记 unavailable。"""
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop",
                                                      "message": {"content": "{}"}}]})

    client = VLMClient(base_url="http://127.0.0.1:9/v1", api_key="test-key",
                       model="Qwen3-VL", transport=httpx.MockTransport(handler))
    monkeypatch.setenv(MR.OFFLINE_ENV, "1")

    result = client.extract(_tiny_png())

    assert seen == []
    assert result.attempted is False
    assert result.unavailable is True
    assert result.reason.startswith("offline_only:")


def _tiny_png(size=(160, 120)) -> bytes:
    """生成能通过 inspect_photo() 质量前置校验的合成 PNG。

    纯色图会被判为 blurred_or_low_detail_image，因此按既有测试同样铺一层
    棋盘纹理；这里只是复制被验证过的夹具形态，不引入新依赖。
    """
    import io

    from PIL import Image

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
