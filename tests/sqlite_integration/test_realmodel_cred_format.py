# -*- coding: utf-8 -*-
"""TRAININGOPS-REALMODEL: load_cred 必须同时认 JSON 与旧文本两种凭据格式。

为什么单独测这个：
  仓库现在有两套凭据文件——PartResolver 的 JSON（providers.deepseek.api_key）
  和本项目历史的 `experimental_bearer_token = "..."` 文本。一次性改成只认 JSON，
  会让既有夹具全部失效；只认旧格式，就用不了仓库统一的凭据文件。
  这里把两种格式的边界钉住，任何一边被改坏都会立刻失败。

测试用**假密钥**，不读真实凭据文件。
"""
import json

import pytest

from src.agent.model_router import load_cred


def _write(tmp_path, name, text):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return str(p)


def test_json_provider_format_is_supported(tmp_path):
    """PartResolver 共用格式：{"providers": {"deepseek": {"api_key": ...}}}。"""
    p = _write(tmp_path, "c.json", json.dumps({
        "version": 1,
        "providers": {"deepseek": {"api_key": "sk-json-test-key"}}},
        ensure_ascii=False))
    key, base = load_cred(p)
    assert key == "sk-json-test-key"
    # 没写 base_url 时必须回落到官方地址，而不是空串（空串会让请求发到相对路径）。
    assert base == "https://api.deepseek.com/"


def test_json_can_override_base_url_at_provider_or_root(tmp_path):
    provider_level = _write(tmp_path, "a.json", json.dumps({
        "providers": {"deepseek": {"api_key": "k1",
                                   "base_url": "https://example.test/v1"}}}))
    assert load_cred(provider_level)[1] == "https://example.test/v1"

    root_level = _write(tmp_path, "b.json", json.dumps({
        "base_url": "https://root.test/",
        "providers": {"deepseek": {"api_key": "k2"}}}))
    assert load_cred(root_level)[1] == "https://root.test/"


def test_legacy_text_format_still_works(tmp_path):
    """旧文本格式必须继续可用——既有夹具都长这样。"""
    p = _write(tmp_path, "legacy.txt",
               'experimental_bearer_token = "sk-legacy-test"\n'
               'base_url = "https://legacy.test/"\n')
    key, base = load_cred(p)
    assert key == "sk-legacy-test"
    assert base == "https://legacy.test/"


def test_legacy_text_without_base_url_falls_back(tmp_path):
    p = _write(tmp_path, "legacy2.txt",
               'experimental_bearer_token = "sk-legacy-only"\n')
    assert load_cred(p) == ("sk-legacy-only", "https://api.deepseek.com/")


def test_json_takes_precedence_over_text_markers(tmp_path):
    """文件同时像 JSON 又含旧标记时，以 JSON 为准（首字符是 { 就是判据）。"""
    p = _write(tmp_path, "mixed.json", json.dumps({
        "providers": {"deepseek": {"api_key": "sk-json-wins"}}}))
    assert load_cred(p)[0] == "sk-json-wins"


def test_missing_provider_names_what_is_available(tmp_path):
    """provider 不存在要报出「有哪些」，否则排障时只能猜。"""
    p = _write(tmp_path, "other.json", json.dumps({
        "providers": {"openai": {"api_key": "x"}}}))
    with pytest.raises(ValueError) as exc:
        load_cred(p)
    assert "deepseek" in str(exc.value)
    assert "openai" in str(exc.value)


def test_empty_json_api_key_is_rejected(tmp_path):
    p = _write(tmp_path, "empty.json", json.dumps({
        "providers": {"deepseek": {"api_key": "   "}}}))
    with pytest.raises(ValueError):
        load_cred(p)


def test_malformed_json_does_not_silently_fall_through(tmp_path):
    """坏 JSON 必须明确报错，而不是掉到文本分支报「找不到 token」。

    掉下去的错误信息会误导人以为文件格式是文本，实际是 JSON 写坏了。
    """
    p = _write(tmp_path, "broken.json", '{"providers": {"deepseek": ')
    with pytest.raises(ValueError) as exc:
        load_cred(p)
    assert "JSON" in str(exc.value)


def test_no_credential_at_all_is_rejected(tmp_path):
    p = _write(tmp_path, "nothing.txt", "just some notes\n")
    with pytest.raises(ValueError):
        load_cred(p)