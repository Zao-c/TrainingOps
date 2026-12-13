# -*- coding: utf-8 -*-
"""阶段 2：学期仿真数据来源与「输入 -> 预约 -> 冲突」追溯链的定向回归。

钉住四件事：
  1. 来源输入是**确定性**的（同种子同结果），且种子会改变人物标识；
  2. 来源块记录了版本、指纹、字段映射与限制，并明确标注是合成契约样例；
  3. semester 模式在两个空库上用同一输入重建，逻辑清单一致（物理 ID 不比较）；
  4. 来自排课输入的冲突被**正式规则**拒绝，且库里没有多出预约。

只跑这一个文件：
    python -m pytest -o addopts= -q tests/unit/test_semester_source_data.py
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))


def _load(name, relpath):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, relpath))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def gen():
    return _load("generate_semester", os.path.join("scripts",
                                                     "generate_semester.py"))


@pytest.fixture(scope="module")
def src():
    return _load("semester_sources", os.path.join("scripts",
                                                   "semester_sources.py"))


# ---------------------------------------------------------------------------
# 1) 输入确定性
# ---------------------------------------------------------------------------
def test_inputs_are_deterministic(src):
    a = src.build_inputs(20260907, 16)
    b = src.build_inputs(20260907, 16)
    assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def test_seed_changes_people_but_not_structure(src):
    a = src.build_inputs(20260907, 16)
    b = src.build_inputs(99999, 16)
    assert a["people"] != b["people"], "种子必须改变合成人物标识"
    assert a["schedule"] == b["schedule"], "种子不应改变排课结构"
    assert a["courses"] == b["courses"]


def test_activities_beyond_term_are_dropped(src):
    short = src.build_inputs(20260907, 1)
    full = src.build_inputs(20260907, 16)
    assert len(short["activities"]) <= len(full["activities"])
    assert all(a["week"] <= 1 for a in short["activities"])


def test_week_pattern_expands(src):
    assert src._expand_weeks("1-4") == [1, 2, 3, 4]
    assert src._expand_weeks("1,3,5") == [1, 3, 5]
    assert src._expand_weeks("7") == [7]


# ---------------------------------------------------------------------------
# 2) 来源可追溯
# ---------------------------------------------------------------------------
def test_provenance_records_versions_and_fingerprints(src):
    p = src.source_provenance(20260907, 16)
    assert p["kind"] == "synthetic_contract_sample"
    assert p["sources"]["oulad"]["version"] == src.OULAD_SAMPLE_VERSION
    assert p["sources"]["unitime"]["version"] == src.UNITIME_SAMPLE_VERSION
    for key in ("oulad", "unitime"):
        assert len(p["sources"][key]["sha256"]) == 64
        assert p["sources"][key]["field_map"], "字段映射不能为空"


def test_provenance_states_limitations(src):
    p = src.source_provenance(20260907, 16)
    assert p["limitations"], "必须如实写明真实来源还缺什么"
    joined = " ".join(p["limitations"])
    assert "OULAD" in joined and "UniTime" in joined


def test_fingerprint_is_content_sensitive(src):
    original = src.oulad_sample()
    tampered = json.loads(json.dumps(original))
    tampered["vle"][0]["title"] = "被改过的标题"
    assert src._sha256_of(original) != src._sha256_of(tampered)


# ---------------------------------------------------------------------------
# 3) 两次重建一致 + 4) 排课冲突被拒
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def two_runs(gen, tmp_path_factory):
    base = tmp_path_factory.mktemp("sem2")
    out = []
    for tag in ("a", "b"):
        core = str(base / (tag + "-core.db"))
        biz = str(base / (tag + "-biz.db"))
        m = gen.generate(core, biz, gen.DEFAULT_START, gen.DEFAULT_WEEKS,
                         gen.DEFAULT_COURSE, source_mode="semester",
                         seed=gen.DEFAULT_SEED)
        out.append((m, core, biz))
    return out, base


def _strip_physical(v):
    """比较逻辑清单时排除物理 ID。"""
    phys = ("booking_id", "ticket_id")
    if isinstance(v, dict):
        return {k: _strip_physical(x) for k, x in v.items() if k not in phys}
    if isinstance(v, list):
        return [_strip_physical(x) for x in v]
    return v


def test_two_semester_runs_are_logically_identical(two_runs):
    (runs, _) = two_runs
    a, _, _ = runs[0]
    b, _, _ = runs[1]
    key = lambda m: json.dumps({
        "params": m["params"],
        "lessons": [(x["class_id"], x["week"], x["lesson_title"], x["monday"])
                     for x in m["lessons"]],
        "bookings": [(x["label"], x["class_id"], x["resource_id"], x["date"],
                      x["start"], x["end"], x["final_status"])
                     for x in m["bookings"]],
        "boundaries": _strip_physical(m["boundaries"]),
        "source_sha": {k: v["sha256"] for k, v in m["source"]["sources"].items()},
        "inputs_digest": m["inputs_digest"],
    }, sort_keys=True)
    assert key(a) == key(b)
    # 物理 ID 必须不同（证明真的重建了，而不是复制了同一个库）
    assert a["lessons"][0]["lesson_id"] != b["lessons"][0]["lesson_id"]


def test_semester_lessons_carry_source_titles(two_runs):
    (runs, _) = two_runs
    m = runs[0][0]
    titles = [x["lesson_title"] for x in m["lessons"]]
    # 前 3 周来自 OULAD 学习活动样例
    assert "安全交底与工位检查" in titles
    assert "示教器基本操作" in titles
    assert "轨迹规划与碰撞检测" in titles
    # 没有对应活动的周次回落到默认标题，不能凭空编造
    assert "第 04 周" in titles


def test_schedule_conflict_is_rejected_and_leaves_no_extra_booking(two_runs):
    """核心验收：冲突来自排课输入，被正式规则拒绝，库里没有多余预约。"""
    (runs, _) = two_runs
    m = runs[0][0]
    sc = m["boundaries"]["schedule_conflict"]
    assert sc["rejected"] is True
    assert sc["reason_code"] == "resource_conflict"
    assert sc["source"] == "unitime.schedule"
    # 冲突条目的房间与基准条目相同，且时段确实重叠
    assert sc["conflict_entry"]["room_key"] == sc["base_entry"]["room_key"]
    assert sc["base_entry"]["interval"] == ["08:00", "10:00"]
    assert sc["conflict_entry"]["interval"] == ["09:00", "11:00"]
    # 库里没有多出预约
    counts = sc["booking_count"]
    assert counts["after_conflict"] == counts["after_base"]
    assert counts["after_base"] == counts["before_base"] + 1


def test_builtin_mode_still_works_and_declares_no_source(gen, tmp_path_factory):
    """旧默认命令必须继续可用，且不能冒充用了外部输入。"""
    base = tmp_path_factory.mktemp("sem2builtin")
    core = str(base / "core.db")
    biz = str(base / "biz.db")
    m = gen.generate(core, biz, gen.DEFAULT_START, gen.DEFAULT_WEEKS,
                     gen.DEFAULT_COURSE)
    assert m["params"]["source_mode"] == "builtin"
    assert m["source"]["used_for_generation"] is False
    assert "schedule_conflict" not in m["boundaries"]
    assert m["lessons"][0]["lesson_title"] == "第 01 周"


def test_unknown_source_mode_is_rejected(gen, tmp_path_factory):
    base = tmp_path_factory.mktemp("sem2bad")
    from src.contracts import ContractError
    with pytest.raises(ContractError):
        gen.generate(str(base / "c.db"), str(base / "b.db"),
                     gen.DEFAULT_START, 1, gen.DEFAULT_COURSE,
                     source_mode="nonsense")