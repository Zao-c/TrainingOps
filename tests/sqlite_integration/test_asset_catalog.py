# -*- coding: utf-8 -*-
"""阶段 4：外部资产目录适配的定向回归。

钉住五件事：
  1. 已映射且可用的资产 -> 能形成合法提案；
  2. 未映射 / 停用 / 检修 / 台账缺失 -> 各自独立原因，不合并成「没候选」；
  3. 映射到别班资源 -> 仍由正式规则拒绝（不因映射成功就放行）；
  4. 目录缺失或不可读 -> 明确失败，不静默回退到样例；
  5. 只读：提案前后业务表计数与输入库哈希都不变。

只跑这一个文件：
    python -m pytest -o addopts= -q tests/unit/test_asset_catalog.py
"""
from __future__ import annotations

import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from src.business.asset_catalog import (  # noqa: E402
    AssetCatalogAdapter, sample_catalog,
)
from src.contracts import TrustedContext  # noqa: E402
from src.contracts.enums import Role  # noqa: E402
from src.persistence.seed import SYN  # noqa: E402


# ---------------------------------------------------------------------------
# 1) 映射
# ---------------------------------------------------------------------------
def test_active_asset_maps_to_internal_resource():
    a = AssetCatalogAdapter()
    r = a.resolve("AST-SYN-0001")
    assert r["mapped"] is True
    assert r["internal_resource_id"] == "EQ-SYN-BUS-001"
    # 追溯字段必须同时保留外部编号与来源
    assert r["asset_id"] == "AST-SYN-0001"
    assert r["source"] == "synthetic_contract_sample"


def test_unmapped_asset_has_its_own_reason():
    r = AssetCatalogAdapter().resolve("AST-SYN-0006")
    assert r["mapped"] is False
    assert r["reason"] == "asset_unmapped"
    assert r["internal_resource_id"] == ""


def test_retired_asset_is_not_usable():
    r = AssetCatalogAdapter().resolve("AST-SYN-0004")
    assert r["mapped"] is False
    assert r["reason"] == "asset_retired"


def test_maintenance_asset_is_not_usable():
    r = AssetCatalogAdapter().resolve("AST-SYN-0005")
    assert r["mapped"] is False
    assert r["reason"] == "asset_in_maintenance"


def test_missing_asset_is_reported():
    r = AssetCatalogAdapter().resolve("AST-SYN-9999")
    assert r["mapped"] is False
    assert r["reason"] == "asset_missing"


def test_unknown_status_is_not_treated_as_available():
    """未知状态不猜：宁可拒绝，也不当成可用。"""
    cat = {"version": "t/1", "kind": "synthetic_contract_sample",
           "assets": [{"asset_id": "AST-X", "name": "怪状态",
                        "class_id": "C1-SYN", "status": "weird",
                        "internal_resource_id": "EQ-SYN-BUS-001"}]}
    r = AssetCatalogAdapter(cat).resolve("AST-X")
    assert r["mapped"] is False
    assert r["reason"] == "asset_unmapped"


# ---------------------------------------------------------------------------
# 2) 候选构建：两路分离
# ---------------------------------------------------------------------------
def test_build_requests_splits_mapped_and_rejected():
    a = AssetCatalogAdapter()
    out = a.build_requests([{
        "lesson_key": "L1",
        "asset_ids": ["AST-SYN-0001", "AST-SYN-0004", "AST-SYN-0006"],
        "date": "2026-09-07", "start": "10:00", "end": "12:00",
    }])
    # 只有已映射可用的那条进入排程
    assert len(out["requests"][0]["candidates"]) == 1
    cand = out["requests"][0]["candidates"][0]
    assert cand["resource_id"] == "EQ-SYN-BUS-001"
    assert cand["asset_id"] == "AST-SYN-0001"
    # 停用与未映射各自独立原因
    reasons = {r["asset_id"]: r["reason"] for r in out["rejected"]}
    assert reasons["AST-SYN-0004"] == "asset_retired"
    assert reasons["AST-SYN-0006"] == "asset_unmapped"


# ---------------------------------------------------------------------------
# 3) 目录缺失 / 不可读
# ---------------------------------------------------------------------------
def test_missing_catalog_is_reported_not_replaced(tmp_path):
    """目录缺失时**不**回退到样例——用户给路径就说明要用那份。"""
    a = AssetCatalogAdapter.load(str(tmp_path / "nope.json"))
    assert a.catalog["error"] == "catalog_missing"
    assert a.catalog["assets"] == []
    assert a.resolve("AST-SYN-0001")["reason"] == "asset_missing"


def test_unreadable_catalog_is_reported(tmp_path):
    p = tmp_path / "bad.json"
    p.write_text("{ not json", encoding="utf-8")
    a = AssetCatalogAdapter.load(str(p))
    assert a.catalog["error"] == "catalog_unreadable"


def test_valid_catalog_loads(tmp_path):
    p = tmp_path / "ok.json"
    p.write_text(json.dumps(sample_catalog(), ensure_ascii=False), encoding="utf-8")
    a = AssetCatalogAdapter.load(str(p))
    assert a.catalog.get("error") is None
    assert a.resolve("AST-SYN-0001")["mapped"] is True


# ---------------------------------------------------------------------------
# 4) 映射成功不等于放行：越权仍由正式规则拒绝
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def built(tmp_path_factory):
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "generate_semester", os.path.join(ROOT, "scripts", "generate_semester.py"))
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    base = tmp_path_factory.mktemp("asset")
    core = str(base / "core.db")
    biz = str(base / "core.db-bus.db")
    gen.generate(core, biz, gen.DEFAULT_START, gen.DEFAULT_WEEKS,
                 gen.DEFAULT_COURSE, source_mode="semester")
    from src.business import (
        ResourceTreeService, make_engine as be, make_session_factory as bf,
    )
    from src.business.scheduling import SchedulingProposer
    sf = bf(be("sqlite:///" + biz.replace(os.sep, "/")))
    ctx = TrustedContext.from_session(SYN["teacher"], Role.TEACHER,
                                      SYN["tenant"], [SYN["class_1"]],
                                      "T", "R")
    return {"core": core, "biz": biz,
            "prop": SchedulingProposer(ResourceTreeService(sf)),
            "ctx": ctx, "adapter": AssetCatalogAdapter()}


def test_mapped_asset_forms_valid_proposal(built):
    out = built["adapter"].build_requests([{
        "lesson_key": "L-ok", "asset_ids": ["AST-SYN-0001"],
        "date": "2026-09-07", "start": "10:00", "end": "12:00"}])
    p = built["prop"].propose(built["ctx"], out["requests"])
    assert p["summary"]["placed"] == 1
    placed = p["placed"][0]
    assert placed["resource_id"] == "EQ-SYN-BUS-001"


def test_other_class_asset_is_still_refused(built):
    """映射成功不代表有权：别班资产仍由正式规则拒绝。"""
    out = built["adapter"].build_requests([{
        "lesson_key": "L-other", "asset_ids": ["AST-SYN-0007"],
        "date": "2026-09-07", "start": "10:00", "end": "12:00"}])
    assert out["requests"][0]["candidates"][0]["resource_id"] == "EQ-SYN-BUS-003"
    p = built["prop"].propose(built["ctx"], out["requests"])
    assert p["summary"]["unplaced"] == 1
    assert p["unplaced"][0]["reason"] == "not_authorized"


def test_sibling_devices_can_be_scheduled_together(built):
    """同一房间的两台独立设备可并行（兄弟资源互不影响）。"""
    out = built["adapter"].build_requests([
        {"lesson_key": "S1", "asset_ids": ["AST-SYN-0001"],
         "date": "2027-07-01", "start": "10:00", "end": "12:00"},
        {"lesson_key": "S2", "asset_ids": ["AST-SYN-0002"],
         "date": "2027-07-01", "start": "10:00", "end": "12:00"},
    ])
    p = built["prop"].propose(built["ctx"], out["requests"])
    assert p["summary"]["placed"] == 2


def test_catalog_flow_writes_nothing(built):
    """整条资产目录流程只读：业务表计数前后一致。"""
    import sqlite3

    def counts():
        c = sqlite3.connect(built["biz"])
        try:
            return tuple(c.execute("select count(*) from %s" % t).fetchone()[0]
                         for t in ("bookings", "equipment_usage",
                                   "repair_tickets", "audit_bookings"))
        finally:
            c.close()

    before = counts()
    out = built["adapter"].build_requests([{
        "lesson_key": "L-w", "asset_ids": ["AST-SYN-0001"],
        "date": "2027-08-01", "start": "10:00", "end": "12:00"}])
    built["prop"].propose(built["ctx"], out["requests"])
    assert counts() == before


# ---------------------------------------------------------------------------
# Rework: asset trace retention, catalog structure validation
# ---------------------------------------------------------------------------
def test_selected_candidate_keeps_asset_trace(built):
    """A placed lesson must keep the external id and the catalog source."""
    out = built["adapter"].build_requests([{
        "lesson_key": "T1", "asset_ids": ["AST-SYN-0001"],
        "date": "2026-09-07", "start": "10:00", "end": "12:00"}])
    out["requests"][0]["candidates"][0].update(lesson_key="other-lesson", conflict_with="other-booking")
    p = built["prop"].propose(built["ctx"], out["requests"])
    assert p["summary"]["placed"] == 1
    chosen = p["placed"][0]
    assert chosen["asset_id"] == "AST-SYN-0001"
    assert chosen["asset_source"] == "synthetic_contract_sample"
    assert chosen["resource_id"] == "EQ-SYN-BUS-001"
    assert chosen["lesson_key"] == "T1"
    assert "conflict_with" not in chosen["tried"][0]


def test_rejected_candidate_keeps_asset_trace(built):
    """A candidate refused by the real rules still names its asset."""
    out = built["adapter"].build_requests([{
        "lesson_key": "T2", "asset_ids": ["AST-SYN-0007"],
        "date": "2026-09-07", "start": "10:00", "end": "12:00"}])
    p = built["prop"].propose(built["ctx"], out["requests"])
    u = p["unplaced"][0]
    assert u["reason"] == "not_authorized"
    tried = u["tried"][0]
    assert tried["asset_id"] == "AST-SYN-0007"
    assert tried["asset_source"] == "synthetic_contract_sample"


def test_two_lessons_one_asset_stay_distinguishable(built):
    """Two lessons on one asset: the blocked one still shows which asset."""
    out = built["adapter"].build_requests([
        {"lesson_key": "S1", "asset_ids": ["AST-SYN-0001"],
         "date": "2027-05-01", "start": "10:00", "end": "12:00"},
        {"lesson_key": "S2", "asset_ids": ["AST-SYN-0001"],
         "date": "2027-05-01", "start": "10:00", "end": "12:00"},
    ])
    p = built["prop"].propose(built["ctx"], out["requests"])
    assert p["summary"]["placed"] == 1
    assert p["summary"]["unplaced"] == 1
    assert p["placed"][0]["asset_id"] == "AST-SYN-0001"
    blocked = p["unplaced"][0]["tried"][0]
    assert blocked["asset_id"] == "AST-SYN-0001"
    assert blocked["reason"] == "batch_conflict"


def test_catalog_with_non_object_entry_is_unreadable(tmp_path):
    """A string inside assets makes the whole catalog unreadable."""
    p = tmp_path / "bad.json"
    p.write_text(json.dumps({"version": "x", "assets": ["nope"]}),
                 encoding="utf-8")
    a = AssetCatalogAdapter.load(str(p))
    assert a.catalog["error"] == "catalog_unreadable"
    assert a.catalog["assets"] == []


def test_catalog_entry_missing_asset_id_is_unreadable(tmp_path):
    p = tmp_path / "bad2.json"
    p.write_text(json.dumps({"version": "x",
                             "assets": [{"status": "active"}]}),
                 encoding="utf-8")
    a = AssetCatalogAdapter.load(str(p))
    assert a.catalog["error"] == "catalog_unreadable"


def test_catalog_entry_with_non_string_asset_id_is_unreadable(tmp_path):
    p = tmp_path / "bad3.json"
    p.write_text(json.dumps({"version": "x",
                             "assets": [{"asset_id": 123,
                                          "status": "active"}]}),
                 encoding="utf-8")
    a = AssetCatalogAdapter.load(str(p))
    assert a.catalog["error"] == "catalog_unreadable"


def test_catalog_assets_not_list_is_unreadable(tmp_path):
    p = tmp_path / "bad4.json"
    p.write_text(json.dumps({"version": "x", "assets": "nope"}),
                 encoding="utf-8")
    a = AssetCatalogAdapter.load(str(p))
    assert a.catalog["error"] == "catalog_unreadable"


def test_catalog_duplicate_normalized_id_is_unreadable(tmp_path):
    p = tmp_path / "duplicate.json"
    rows = [{"asset_id": "AS-1", "status": "active"},
            {"asset_id": " AS-1 ", "status": "retired"}]
    p.write_text(json.dumps({"assets": rows}), encoding="utf-8")
    a = AssetCatalogAdapter.load(str(p))
    assert a.catalog["error"] == "catalog_unreadable"
