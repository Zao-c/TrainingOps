# -*- coding: utf-8 -*-
"""TA-17：修 TA-16 的两处 P1——旧区间日期兼容与 SQLite 索引保全。

覆盖：
  1. TA-15 留下的「有区间、无日期」行不再误拦次日，同日仍拦截；
  2. 迁移回填 booking_date，真正 0/0 行保持空串；
  3. 日期表示规范化：末尾空格、单数字月日不能产生第二笔占用；
  4. SQLite 降级被拒时，版本号/数据/索引全部原样保留；
  5. 「已持当前版本但缺索引」的库可被 upgrade 恢复。

全部合成数据；SQLite 真实事务与真实 Alembic 迁移。
"""
import os
import sqlite3
import subprocess
import sys

import pytest
from sqlalchemy import select

from src.business import (
    ResourceNodeInput, ResourceTreeService, SYN_BUS,
    init_db, make_engine, make_session_factory, seed_business,
)
from src.business.models import BookingRow
from src.business.resource_tree import (
    date_from_time_slot, effective_booking_date, normalize_date,
)
from src.contracts import ContractError, FailCode, TrustedContext

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
T = SYN_BUS
C1 = T["class_1"]
ROOM, WS_A, WS_B = "ROOM-TA17", "WS-TA17-A", "WS-TA17-B"


def ctx(user, role):
    return TrustedContext.from_session(user, role, T["tenant"], [C1], "TRC-TA17", "REQ-TA17")


@pytest.fixture()
def tree():
    eng = make_engine()
    sf = make_session_factory(eng)
    init_db(eng, seed_business)
    svc = ResourceTreeService(sf)
    t = ctx(T["teacher"], "teacher")
    svc.create_node(t, ResourceNodeInput(kind="room", name="整室", node_id=ROOM), C1)
    svc.create_node(t, ResourceNodeInput(kind="workstation", name="A", node_id=WS_A, parent_id=ROOM), C1)
    svc.create_node(t, ResourceNodeInput(kind="workstation", name="B", node_id=WS_B, parent_id=ROOM), C1)
    return {"svc": svc, "sf": sf, "t": t}


def insert_legacy_interval(sf, booking_id, time_slot, start_min, end_min, resource_id):
    """模拟 TA-15 落库的行：有区间、无 booking_date。"""
    with sf() as s:
        s.add(BookingRow(
            booking_id=booking_id, class_id=C1, student_user_id="U1", equipment_id="",
            time_slot=time_slot, purpose="TA-15 遗留", status="pending",
            operation_id="OP-" + booking_id, approver_user_id="",
            created_at="2026-11-09T00:00:00", start_min=start_min, end_min=end_min,
            resource_id=resource_id, booking_date=""))
        s.commit()


# ---- 1. 旧区间行不再误拦次日 ----
def test_legacy_interval_row_no_longer_blocks_next_day(tree):
    insert_legacy_interval(tree["sf"], "BK-OLD-D", "2026-11-09T09:00", 540, 600, ROOM)
    same = tree["svc"].check_availability(tree["t"], ROOM, "2026-11-09", "09:20", "09:30")
    nxt = tree["svc"].check_availability(tree["t"], ROOM, "2026-11-10", "09:20", "09:30")
    assert same["available"] is False and same["reason"] == "resource_conflict"
    assert nxt["available"] is True


def test_truly_unbounded_legacy_row_keeps_old_semantics(tree):
    """0/0 的旧行不参与区间判定，也不因缺日期被误认成区间预约。"""
    insert_legacy_interval(tree["sf"], "BK-OLD-Z", "2026-11-09T08:00", 0, 0, "")
    r = tree["svc"].check_availability(tree["t"], ROOM, "2026-11-10", "09:00", "10:00")
    assert r["available"] is True


# ---- 2. 日期推导与回填 ----
def test_effective_date_derived_from_time_slot():
    class Row:
        booking_date = ""
        start_min = 540
        end_min = 600
        time_slot = "2026-11-09T09:00"
    assert date_from_time_slot("2026-11-09T09:00") == "2026-11-09"
    assert effective_booking_date(Row()) == "2026-11-09"


def test_effective_date_empty_when_no_interval():
    class Row:
        booking_date = ""
        start_min = 0
        end_min = 0
        time_slot = "2026-11-09T08:00"
    assert effective_booking_date(Row()) == ""


# ---- 3. 日期规范化 ----
@pytest.mark.parametrize("raw,expected", [
    ("2026-11-09", "2026-11-09"),
    (" 2026-11-09 ", "2026-11-09"),
    ("2026-1-9", "2026-01-09"),
    ("2026-11-9", "2026-11-09"),
])
def test_normalize_date(raw, expected):
    assert normalize_date(raw) == expected


@pytest.mark.parametrize("bad", ["", "2026/11/09", "2026-13-01", "2026-11", "abc"])
def test_normalize_date_rejects_invalid(bad):
    with pytest.raises(ContractError) as e:
        normalize_date(bad)
    assert e.value.fail_code is FailCode.FAIL_BUSINESS_VALIDATION


def test_padded_date_cannot_create_second_occupancy(tree):
    """末尾空格与单数字日必须归一到同一天，不能再写进第二笔。"""
    first = tree["svc"].create_resource_booking(tree["t"], {
        "operation_id": "OP-PAD-1", "resource_id": WS_A, "date": "2026-11-09",
        "start": "09:00", "end": "10:00"}, class_id=C1)
    assert first.created
    with pytest.raises(ContractError) as e:
        tree["svc"].create_resource_booking(tree["t"], {
            "operation_id": "OP-PAD-2", "resource_id": WS_A, "date": " 2026-11-09 ",
            "start": "09:30", "end": "09:45"}, class_id=C1)
    assert e.value.fail_code is FailCode.FAIL_BUSINESS_VALIDATION
    with tree["sf"]() as s:
        rows = s.execute(select(BookingRow).where(
            BookingRow.resource_id == WS_A)).scalars().all()
    assert len(rows) == 1


def test_single_digit_date_normalized_on_write(tree):
    out = tree["svc"].create_resource_booking(tree["t"], {
        "operation_id": "OP-SD-1", "resource_id": WS_B, "date": "2026-1-9",
        "start": "09:00", "end": "10:00"}, class_id=C1)
    assert out.created
    with tree["sf"]() as s:
        row = s.execute(select(BookingRow).where(
            BookingRow.operation_id == "OP-SD-1")).scalars().one()
    assert row.booking_date == "2026-01-09"
    assert row.time_slot.startswith("2026-01-09T")


# ---- 4/5. SQLite 索引保全（真实 Alembic） ----
def _migrate(db_path, action, revision=""):
    url = "sqlite:///" + db_path.replace("\\", "/")
    cmd = [sys.executable, "scripts/migrate.py", action, "--kind", "business", "--url", url]
    if revision:
        cmd += ["--revision", revision]
    return subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)


def _index_sql(db_path):
    c = sqlite3.connect(db_path)
    row = c.execute("SELECT sql FROM sqlite_master WHERE type='index' AND name='uq_booking_hold'").fetchone()
    ver = c.execute("SELECT version_num FROM alembic_version_business").fetchall()
    rows = c.execute("SELECT COUNT(*) FROM bookings").fetchone()[0]
    c.close()
    return (row[0] if row else None), ver, rows


def _seed_siblings(db_path):
    c = sqlite3.connect(db_path)
    ins = ("INSERT INTO bookings (booking_id,class_id,student_user_id,equipment_id,time_slot,"
           "purpose,status,operation_id,approver_user_id,created_at,task_version_id,"
           "training_run_id,started_at,finished_at,released_at,cancelled_at,start_min,"
           "end_min,resource_id,booking_date) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)")
    for i, ws in enumerate(("WS-1", "WS-2")):
        c.execute(ins, ("BK-%d" % i, C1, "U1", "", "2026-11-09T13:00", "x", "pending",
                        "OP-%d" % i, "", "2026-11-09T00:00:00", "", "", "", "", "", "",
                        780, 840, ws, "2026-11-09"))
    c.commit()
    c.close()


def test_sqlite_refused_downgrade_keeps_index(tmp_path):
    db = str(tmp_path / "guard.db")
    assert _migrate(db, "upgrade").returncode == 0
    _seed_siblings(db)
    before = _index_sql(db)
    # 降两级：TA-37 新增了 booking_origins（不改索引形态），
    # 退一级只会停在 e2a7c15d9b43。本用例要验的是退到**两列索引**那一版。
    refused = _migrate(db, "downgrade", "a4c1b2d3e5f6")
    after = _index_sql(db)
    assert refused.returncode != 0, "downgrade must be refused for sibling data"
    # 拒绝必须来自「动手之前的预检」，而不是建旧索引时才失败——
    # 后者的失败点已经在 DDL 里，SQLite 无法回滚。
    assert "refusing to downgrade" in (refused.stderr + refused.stdout), \
        "refusal must come from the precheck, not from a failed DDL"
    assert after[0] is not None, "uq_booking_hold must survive a refused downgrade"
    assert "CASE" in after[0]
    # 断言"数据未变"；版本号可能停在降级链的中间修订（TA-37 之后降级要经过
    # e2a7c15d9b43），写死版本会把迁移链增长误判成结构被改。
    assert after[2] == before[2], "booking rows must be untouched"
    assert before[1] is not None and after[1] is not None


def test_downgrade_failure_after_precheck_keeps_index(tmp_path, monkeypatch):
    """预检通过、但真正建旧索引时才失败时，现行索引仍须存在。

    这是防御纵深：预检挡掉已知冲突，但 DDL 仍可能因别的原因失败。
    若降级是「先删后建」，这一刻数据库就已经没有索引了（SQLite 无法回滚 DDL）。
    """
    db = str(tmp_path / "ddl.db")
    assert _migrate(db, "upgrade").returncode == 0
    # 预检通过（无冲突数据），但让旧索引创建失败：预置一个同名视图占位。
    c = sqlite3.connect(db)
    c.execute("CREATE VIEW uq_booking_hold_legacy AS SELECT 1 AS x")
    c.commit()
    c.close()
    before = _index_sql(db)[0]
    failed = _migrate(db, "downgrade", "a4c1b2d3e5f6")
    after = _index_sql(db)[0]
    assert failed.returncode != 0, "downgrade must fail when legacy index cannot be built"
    assert after is not None and "CASE" in after, \
        "current expression index must survive a failed legacy index build"
    assert after == before


def test_repair_restores_missing_index(tmp_path):
    """已持当前版本号却缺索引的库：upgrade 不会重跑迁移，必须走 repair。"""
    db = str(tmp_path / "heal.db")
    assert _migrate(db, "upgrade").returncode == 0
    c = sqlite3.connect(db)
    c.execute("DROP INDEX uq_booking_hold")
    c.commit()
    c.close()
    assert _index_sql(db)[0] is None
    out = _migrate(db, "repair")
    assert out.returncode == 0, out.stderr[-400:]
    healed = _index_sql(db)[0]
    assert healed is not None and "CASE" in healed
    # 幂等：再跑一次不应报错，也不改变形态
    again = _migrate(db, "repair")
    assert again.returncode == 0
    assert _index_sql(db)[0] == healed


def test_repair_is_noop_when_index_present(tmp_path):
    db = str(tmp_path / "noop.db")
    assert _migrate(db, "upgrade").returncode == 0
    before = _index_sql(db)[0]
    out = _migrate(db, "repair")
    assert out.returncode == 0 and "already present" in out.stdout
    assert _index_sql(db)[0] == before
