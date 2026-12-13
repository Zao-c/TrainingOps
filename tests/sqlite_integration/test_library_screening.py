"""敏感检查与授权登记的回归测试。

每一条用例都对应一个**真实误报/真阳性**（语料见 src/library/sensitive.py 的注释）：
规则改松了会漏掉真卡号，改紧了会把 ABB 手册里的数字字面量当成银行卡。
这里把当时的判断固定下来，避免以后"顺手"改正则时悄悄回退。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from src.library.authz import (AuthorizationRegistry, assert_read_only,  # noqa: E402
                               can_send_external, default_registry, sync_sources)
from src.library.db import init_db  # noqa: E402
from src.library.sensitive import luhn, screen_text, valid_id_card  # noqa: E402


def test_ui_label_with_password_word_is_safe():
    v = screen_text("在 Password（密码）框中，输入您要用于登录的密码。")
    assert v.status == "SAFE", v.summary()


def test_real_credential_assignment_is_blocked():
    v = screen_text("password: abc12345")
    assert v.status == "BLOCKED"
    assert "credential_kw" in v.summary()


def test_abb_numeric_literal_is_not_a_bank_card():
    # 真实误报：RAPID 变量值恰好通过 Luhn，且上下文完全没有卡号语义。
    v = screen_text("VAR dnum data2 := 2251799813685378;")
    assert v.status == "SAFE", v.summary()


def test_real_bank_card_with_context_is_blocked():
    v = screen_text("贺五洋交通银行公务卡号：6282183704682285")
    assert v.status == "BLOCKED"
    assert "bank_card" in v.summary()


def test_operation_mnemonic_is_safe():
    v = screen_text("口令：先关输出，设电压")
    assert v.status == "SAFE", v.summary()


def test_range_numbers_are_not_phones():
    # 真实误报：ABB 手册数值表 0-13421772727
    v = screen_text("参数范围 0-13421772727 至 32767")
    assert v.status == "SAFE", v.summary()


def test_real_mobile_is_blocked():
    v = screen_text("联系电话 13307794832")
    assert v.status == "BLOCKED"
    assert "phone_cn" in v.summary()


def test_student_number_like_needs_review():
    v = screen_text("学号 202301234567")
    assert v.status == "NEEDS_REVIEW", v.summary()
    assert "student_no_like" in v.summary()


def test_luhn_and_id_card_validators():
    assert luhn("4111111111111111") is True
    assert luhn("1234567890123456") is False
    assert valid_id_card("11010519491231002X") is True
    assert valid_id_card("234567890123456789") is False


def test_empty_text_is_reported_as_unchecked():
    assert screen_text("").status == "未检查"


def test_sync_sources_writes_five_authorized_roots(tmp_path):
    db = str(tmp_path / "library.db")
    init_db(db).close()
    res = sync_sources(db, base_dir=str(tmp_path))
    assert res["written"] == 5
    names = {s["root_name"] for s in res["sources"]}
    assert names == {"918制教学计划表及教案", "Rag class", "电子技术",
                     "工业机器人操作与编程", "工业机器人离线编程"}
    for s in res["sources"]:
        assert s["authorization_status"] == "已授权（本地只读）"
        assert "modify" in s["denied_permission"]
        assert s["authorized_at"]
        assert s["authorization_ref"] == "user-message-2026-11-09-v2-asset-authorization"
        # 目录级授权不等于逐文件敏感检查
        assert "按文件逐个检查" in s["sensitive_check_status"]
    # 幂等：再跑一次不会新增行
    again = sync_sources(db, base_dir=str(tmp_path))
    assert again["written"] == 5


def test_registry_denies_write_permissions():
    reg = AuthorizationRegistry("D:/nowhere", authorized_at="2026-11-09 00:00:00+0800")
    entry = reg.all()[0]
    assert entry.allows("local_read") and entry.allows("extract_image")
    for perm in ("modify", "move", "delete", "overwrite", "v1_repo_write",
                 "external_model"):
        assert not entry.allows(perm), perm


def test_external_send_gate_only_accepts_checked_safe():
    assert can_send_external("SAFE") is True
    assert can_send_external("已脱敏") is True
    assert can_send_external("NEEDS_REVIEW:email") is False
    assert can_send_external("BLOCKED:bank_card") is False
    assert can_send_external("未检查") is False


def test_assert_read_only_rejects_empty_path():
    try:
        assert_read_only("")
    except Exception as exc:  # AuthorizationError
        assert getattr(exc, "code", "") == "FAIL_SCHEMA"
    else:  # pragma: no cover
        raise AssertionError("empty path must be rejected")
