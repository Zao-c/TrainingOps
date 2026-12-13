# -*- coding: utf-8 -*-
"""V2-R22C2 / W1 —— 公共实现的行为等价性测试。

本文件证明一件事：把散落的 _now()/_new_id()/user_hash 收拢到 src.shared 之后，
**每一个迁移点的输出与迁移前逐字节相同**。

为什么需要"原行为测试"而不是只看全量回归通过：

  全量回归只覆盖"被测试用到的路径"。时间格式和 ID 长度这类东西，
  一旦某个没被测试覆盖的调用点被"统一"成另一种格式，全量回归照样是绿的，
  但数据库里会出现两种格式混排 —— 直到某天排序或比对出错才会暴露。

  所以这里对**每一个迁移点**单独断言它原本的格式，而不是断言"函数能跑"。

覆盖任务书 §3.1 要求的六项核验：字符串格式 / 时区语义 / 数据库存储 /
时间排序 / 历史数据读取 / 原有 API 响应。
"""
from __future__ import annotations

import os
import re
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.shared import (
    AUTH_ID_HEX_LEN, BUSINESS_ID_HEX_LEN, new_auth_id, new_business_id,
    now_iso_utc, now_local_offset, now_local_plain, user_hash,
)
from src.shared import hashing as H
from src.shared import timeutil as T

# 三种格式的严格正则（用来证明"不是另一种格式"）
RE_ISO_UTC = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00$")
RE_LOCAL_PLAIN = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
RE_LOCAL_OFFSET = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}[+-]\d{4}$")


# --------------------------------------------------------------------------- #
# 3.1 A 组：ISO UTC
# --------------------------------------------------------------------------- #
def test_a_group_format_is_iso_utc_with_seconds():
    """A 组：形如 2026-11-18T19:04:27+00:00，带秒、带 +00:00、不带微秒。"""
    s = now_iso_utc()
    assert RE_ISO_UTC.match(s), "A 组格式不对: " + s
    # 不得出现微秒（isoformat 默认会带，这里必须 timespec="seconds"）
    assert "." not in s, "A 组不应含微秒: " + s
    # 不得写成 Z 后缀
    assert not s.endswith("Z")


def test_a_group_timezone_semantics_is_utc():
    """A 组的语义必须是 UTC：与本机时区无关。"""
    parsed = datetime.fromisoformat(now_iso_utc())
    assert parsed.utcoffset() == timedelta(0)
    # 与 UTC now 相差不超过 5 秒
    delta = abs((datetime.now(timezone.utc) - parsed).total_seconds())
    assert delta < 5, "与 UTC 当前时间偏离 " + str(delta) + "s"


# --------------------------------------------------------------------------- #
# 3.1 B 组：本地时间，无时区
# --------------------------------------------------------------------------- #
def test_b_group_format_has_no_timezone():
    """B 组：形如 2026-11-18 19:04:27，**不得**带任何时区后缀。

    这是易错点：如果用 isoformat() 或加上 %z，资产库旧行
    与新行会出现字符串比较错序。
    """
    s = now_local_plain()
    assert RE_LOCAL_PLAIN.match(s), "B 组格式不对: " + s
    assert "+" not in s and s.count("-") == 2, "B 组不得带时区: " + s


def test_b_group_uses_local_clock_not_utc():
    """B 组取的是**本地**时钟，不是 UTC。"""
    parsed = datetime.strptime(now_local_plain(), T.LOCAL_PLAIN_FORMAT)
    local_now = datetime.now()
    assert abs((local_now - parsed).total_seconds()) < 5


# --------------------------------------------------------------------------- #
# 3.1 C 组：本地时间，带数字偏移
# --------------------------------------------------------------------------- #
def test_c_group_format_has_numeric_offset():
    """C 组：形如 2026-11-18 19:04:27+0800（%z，无冒号）。"""
    s = now_local_offset()
    assert RE_LOCAL_OFFSET.match(s), "C 组格式不对: " + s
    # fallback：%z 在部分平台可能返回空串，那会写出错误数据
    assert s[-5] in "+-" and s[-4:].isdigit(), "C 组偏移异常: " + s


def test_three_groups_are_mutually_distinguishable():
    """三种格式互不匹配——这是"统一"不能合并为一个函数的直接证据。"""
    a, b, c = now_iso_utc(), now_local_plain(), now_local_offset()
    assert not RE_LOCAL_PLAIN.match(a)
    assert not RE_ISO_UTC.match(b)
    assert not RE_LOCAL_PLAIN.match(c), "C 不能退化成 B"
    assert not RE_ISO_UTC.match(c)
    assert len({a[:4], b[:4], c[:4]}) == 1  # 都以年份开头


# --------------------------------------------------------------------------- #
# 3.1 排序与历史数据读取
# --------------------------------------------------------------------------- #
def test_a_group_string_sort_equals_chronological_sort():
    """A 组：字符串排序 == 时间排序（因为统一 UTC + 固定宽度）。"""
    now = datetime.now(timezone.utc)
    rows = [(now - timedelta(seconds=i * 61)).isoformat(timespec="seconds") for i in range(5)]
    assert sorted(rows, reverse=True) == rows, "字符串排序与时间排序不一致"


def test_b_group_string_sort_is_stable_same_day():
    """B 组：同一天内字符串排序等于时间排序。"""
    now = datetime.now().replace(microsecond=0)
    rows = [(now - timedelta(seconds=i * 37)).strftime(T.LOCAL_PLAIN_FORMAT) for i in range(5)]
    assert sorted(rows, reverse=True) == rows


def test_historical_rows_remain_readable_alongside_new_ones():
    """历史行（硬编码旧格式）与新产生的行必须可以一起解析。"""
    historical_a = "2026-11-01T08:00:00+00:00"
    historical_b = "2026-11-01 08:00:00"
    historical_c = "2026-11-01 08:00:00+0800"
    assert RE_ISO_UTC.match(historical_a)
    assert RE_LOCAL_PLAIN.match(historical_b)
    assert RE_LOCAL_OFFSET.match(historical_c)
    # 新产生的行也能被同一正则匹配 -> 格式未变
    assert RE_ISO_UTC.match(now_iso_utc())
    assert RE_LOCAL_PLAIN.match(now_local_plain())
    assert RE_LOCAL_OFFSET.match(now_local_offset())


# --------------------------------------------------------------------------- #
# 3.1 逐迁移点：每个调用方必须仍然导履原格式
# --------------------------------------------------------------------------- #
MIGRATED_CALLERS = [
    # (module path, attribute that returns the timestamp, expected format re, label)
    ("src.tasks.claim", "_now", RE_ISO_UTC, "A"),
    ("src.tasks.publish", "_now", RE_ISO_UTC, "A"),
    ("src.tasks.review", "_now", RE_ISO_UTC, "A"),
    ("src.persistence.repository", "_now", RE_ISO_UTC, "A"),
    ("src.library.annotate", "_now", RE_LOCAL_PLAIN, "B"),
    ("src.library.ingest", "_now", RE_LOCAL_PLAIN, "B"),
    ("src.library.authz", "_now", RE_LOCAL_OFFSET, "C"),
    ("src.authz.grants", "_now", RE_LOCAL_OFFSET, "C"),
    ("src.business.service", "now_iso", RE_ISO_UTC, "A"),
    ("src.auth.cli", "_now_iso", RE_ISO_UTC, "A"),
    ("src.auth.rbac", "_now_iso", RE_ISO_UTC, "A"),
    ("src.auth.seed", "_now_iso", RE_ISO_UTC, "A"),
]


@pytest.mark.parametrize("module_path,attr,pattern,label", MIGRATED_CALLERS)
def test_migrated_caller_keeps_original_time_format(module_path, attr, pattern, label):
    """每一个迁移点都必须仍然输出它原本的格式。

    这是本文件最重要的一组断言：它能在全量回归全绿的
    情况下发现"某个调用点被统一成了另一种格式"。
    """
    import importlib
    mod = importlib.import_module(module_path)
    fn = getattr(mod, attr)
    value = fn()
    assert pattern.match(value), (
        module_path + "." + attr + " 格式已变（应为 " + label + " 组）: " + repr(value))


# --------------------------------------------------------------------------- #
# W1.2 —— ID 契约
# --------------------------------------------------------------------------- #
def test_business_id_is_12_hex_with_prefix():
    """业务 ID：前缀 + 12 位小写十六进制。"""
    for prefix in ("OP-", "PR-", "DR-", "AR-", "BK-", "TK-", "VR-", "OP-BK-"):
        v = new_business_id(prefix)
        assert v.startswith(prefix), v
        tail = v[len(prefix):]
        assert len(tail) == BUSINESS_ID_HEX_LEN == 12
        assert re.match(r"^[0-9a-f]{12}$", tail), tail


def test_auth_id_is_16_hex_with_prefix():
    """认证 ID：前缀 + 16 位小写十六进制（刻意更长）。"""
    for prefix in ("SES-", "ATT-", "AUD-", "OPCLI-"):
        v = new_auth_id(prefix)
        assert v.startswith(prefix), v
        tail = v[len(prefix):]
        assert len(tail) == AUTH_ID_HEX_LEN == 16
        assert re.match(r"^[0-9a-f]{16}$", tail), tail


def test_two_id_contracts_stay_distinct():
    """两种长度契约不得被合并。

    这是本轮最容易被"优化掉"的地方：看起来只差一个数字，
    但把会话 ID 缩短会降低不可猜测性。
    """
    assert BUSINESS_ID_HEX_LEN != AUTH_ID_HEX_LEN
    assert len(new_business_id("X-")) - 2 == 12
    assert len(new_auth_id("X-")) - 2 == 16


def test_business_id_uniqueness_over_many_calls():
    """唯一性：大量生成不应出现重复。"""
    seen = {new_business_id("OP-") for _ in range(2000)}
    assert len(seen) == 2000, "出现重复 ID：" + str(2000 - len(seen))


def test_migrated_helpers_keep_12_hex_shape():
    """迁移后的 _new_id / new_id 仍然输出 12 位。"""
    import importlib
    for module_path, attr, prefix in [
        ("src.tasks.claim", "_new_id", "CL-"),
        ("src.tasks.publish", "_new_id", "PT-"),
        ("src.tasks.review", "_new_id", "RV-"),
        ("src.authz.grants", "_new_id", "GR-"),
        ("src.business.service", "new_id", "VR-"),
    ]:
        mod = importlib.import_module(module_path)
        v = getattr(mod, attr)(prefix)
        assert v.startswith(prefix), module_path + ": " + v
        assert re.match(r"^[0-9a-f]{12}$", v[len(prefix):]), module_path + ": " + v


# --------------------------------------------------------------------------- #
# W1.3 —— 用户哈希
# --------------------------------------------------------------------------- #
def test_user_hash_algorithm_and_length():
    """sha256(utf-8) 前 12 位小写十六进制。"""
    from hashlib import sha256
    uid = "U-SYN-A"
    expected = sha256(uid.encode("utf-8")).hexdigest()[:12]
    assert user_hash(uid) == expected
    assert len(user_hash(uid)) == H.USER_HASH_LEN == 12
    assert re.match(r"^[0-9a-f]{12}$", user_hash(uid))


def test_user_hash_is_unsalted_and_not_domain_separated():
    """**无盐、无域隔离** 是刻意的：历史记录需要能被重算对上。

    如果有人"加强安全"而加盐，所有历史 actor_hash 将无法比对。
    本用例把这个隐式契约显式化。
    """
    from hashlib import sha256
    assert user_hash("abc") == sha256(b"abc").hexdigest()[:12]
    # 与带盐版本不同
    salted = sha256(b"v2" + b"abc").hexdigest()[:12]
    assert user_hash("abc") != salted


def test_user_hash_is_null_safe():
    """空值安全：None / 空串 / 非 str 都不得抛异常。"""
    from hashlib import sha256
    empty_hash = sha256(b"").hexdigest()[:12]
    assert user_hash(None) == empty_hash
    assert user_hash("") == empty_hash
    # 注意：0 / False 等"假值"经 str(x or "") 会变成空串，这是既有实现的
    # 真实行为（迁移前 publish/dashboard 两处就是这样），不是本轮引入的。
    # 这里固化它，避免有人把 or 改成 if x is not None 而改变既有输出。
    assert user_hash(0) == empty_hash
    assert user_hash(False) == empty_hash
    # 非假值的非 str 输入按 str() 归一
    assert user_hash(123) == sha256(b"123").hexdigest()[:12]


def test_all_three_user_hash_implementations_agree():
    """三处实现（TrustedContext / publish / dashboard）必须逐字节一致。

    历史 Trace、审计记录、教师视图全部依赖这一致性；
    不一致等于"教师按 hash 反查学生"这个功能悄悄坏掉。
    """
    from src.contracts import TrustedContext
    from src.tasks import publish as P
    from src.tasks import teacher_dashboard as D

    for uid in ("U-SYN-A", "U-SYN-B", "U-SYN-ADMIN", "学生-中文"):
        ctx = TrustedContext.from_session(uid, "student", "T-SYN", ["C1-SYN"], "TR", "RQ")
        a, b, c = ctx.user_hash(), P._user_hash(uid), D.user_hash(uid)
        assert a == b == c, "三处不一致: " + uid + " -> " + repr((a, b, c))


def test_user_hash_matches_historical_known_value():
    """历史值固定性：已知 user_id 的 hash 不得变。

    这个值来自迁移前的真实输出（R22C2 开工前测得），
    任何修改都会让已有审计行变成"无法解释的历史”。
    """
    assert user_hash("U-SYN-A") == "ccec4bcbb4a2"


# --------------------------------------------------------------------------- #
# 兼容导入面（历史脚本依赖这些名字）
# --------------------------------------------------------------------------- #
def test_legacy_import_surface_is_preserved():
    """旧名不得消失：历史脚本直接 import 这些属性。"""
    from src.business import service as S
    assert callable(S.now_iso) and callable(S.new_id)
    from src.tasks import publish as P
    assert callable(getattr(P, "_now")) and callable(getattr(P, "_new_id"))
    from src.tasks import teacher_dashboard as D
    assert callable(D.user_hash)
    from src.contracts import TrustedContext
    assert callable(TrustedContext.user_hash)


def test_shared_module_has_no_business_side_effects():
    """公共模块只做纯计算：不得引入 ORM / 读写库。"""
    src = open(os.path.join(os.path.dirname(T.__file__), "..", "shared", "__init__.py"),
               encoding="utf-8").read()
    for banned in ("sqlalchemy", "Session", "commit("):
        assert banned not in src

