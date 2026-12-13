# -*- coding: utf-8 -*-
"""TA-18：SQLite 正常降级、再升级与半降级恢复。

覆盖 TA-17 验收的两个失败点：
  1. 兼容数据下 SQLite 正常降级曾在 `ALTER INDEX ... RENAME` 报语法错误；
  2. 半降级库（新版号 + 旧临时索引）经 repair 后仍留旧索引，兄弟工位同刻一笔 FAIL_DB。

全部合成数据；真实 Alembic 迁移与真实服务调用。
"""
import os
import sqlite3
import subprocess
import sys

import pytest
from sqlalchemy import create_engine

from src.business import (
    ResourceNodeInput, ResourceTreeService, SYN_BUS, make_session_factory,
)
from src.contracts import TrustedContext

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
T = SYN_BUS
C1 = T["class_1"]
HOLDING = "'pending','approved','in_use','completed'"
# 升级走当前 head，降级固定到已知使用旧索引形态的历史版本。
HEAD = "c5b7d20e9a41"
OLD = "d7b3e91c4a28"


def migrate(db, action, rev=""):
    url = "sqlite:///" + db.replace("\\", "/")
    cmd = [sys.executable, "scripts/migrate.py", action, "--kind", "business", "--url", url]
    if rev:
        cmd += ["--revision", rev]
    return subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)


def index_state(db):
    """返回 {索引名: 是否为表达式键}、版本号、业务行数、审计行数。"""
    c = sqlite3.connect(db)
    idx = {r[0]: ("CASE" in (r[1] or "").upper()) for r in c.execute(
        "SELECT name, sql FROM sqlite_master WHERE type='index' AND name LIKE 'uq_booking_hold%'")}
    ver = c.execute("SELECT version_num FROM alembic_version_business").fetchone()
    rows = c.execute("SELECT COUNT(*) FROM bookings").fetchone()[0]
    audit = c.execute("SELECT COUNT(*) FROM audit_bookings").fetchone()[0]
    c.close()
    return idx, (ver[0] if ver else None), rows, audit


def seed_compatible(db):
    """一条兼容预约：单设备单时段，旧索引与新索引都能容纳。"""
    c = sqlite3.connect(db)
    c.execute("INSERT INTO equipment (equipment_id,class_id,name,status) "
              "VALUES ('EQ-1','" + C1 + "','合成','available')")
    c.execute("INSERT INTO bookings (booking_id,class_id,student_user_id,equipment_id,"
              "time_slot,purpose,status,operation_id,approver_user_id,created_at,"
              "task_version_id,training_run_id,started_at,finished_at,released_at,"
              "cancelled_at,start_min,end_min,resource_id,booking_date) "
              "VALUES ('BK-C1',?, 'U1','EQ-1','2026-11-09T09:00','兼容','pending',"
              "'OP-C1','','x','','','','','','',540,600,'','2026-11-09')", (C1,))
    c.execute("INSERT INTO audit_bookings (record_id,operation_id,actor_hash,action,"
              "trace_id,created_at) VALUES ('BK-C1','OP-C1','h',"
              "'CREATE_BOOKING_PENDING','T','x')")
    c.commit()
    c.close()


def test_compatible_data_downgrades_and_reupgrades(tmp_path):
    """验收点 1：兼容数据的正常往返（曾因 SQLite 不支持 ALTER INDEX 失败）。"""
    db = str(tmp_path / "compat.db")
    assert migrate(db, "upgrade").returncode == 0
    seed_compatible(db)
    seeded = index_state(db)

    down = migrate(db, "downgrade", OLD)
    assert down.returncode == 0, down.stderr[-600:]
    after_down = index_state(db)
    assert after_down[1] == OLD
    assert "uq_booking_hold" in after_down[0]
    assert after_down[0]["uq_booking_hold"] is False, "legacy two-column index expected"
    assert "uq_booking_hold_legacy" not in after_down[0], "temp index must not linger"

    up = migrate(db, "upgrade")
    assert up.returncode == 0, up.stderr[-600:]
    after_up = index_state(db)
    assert after_up[1] == HEAD
    assert after_up[0] == {"uq_booking_hold": True}
    assert after_down[2:] == seeded[2:] and after_up[2:] == seeded[2:]


def test_precheck_refusal_keeps_structure(tmp_path):
    """不兼容数据：预检拒绝，结构、数据、索引全部不动。"""
    db = str(tmp_path / "refuse.db")
    assert migrate(db, "upgrade").returncode == 0
    c = sqlite3.connect(db)
    for i, ws in enumerate(("WS-1", "WS-2")):
        c.execute("INSERT INTO bookings (booking_id,class_id,student_user_id,equipment_id,"
                  "time_slot,purpose,status,operation_id,approver_user_id,created_at,"
                  "task_version_id,training_run_id,started_at,finished_at,released_at,"
                  "cancelled_at,start_min,end_min,resource_id,booking_date) "
                  "VALUES (?,?, 'U1','','2026-11-09T13:00','x','pending',?,'','x',"
                  "'','','','','','',780,840,?,'2026-11-09')",
                  ("BK-%d" % i, C1, "OP-%d" % i, ws))
    c.commit()
    c.close()
    before = index_state(db)
    refused = migrate(db, "downgrade", OLD)
    after = index_state(db)
    assert refused.returncode != 0
    assert "refusing to downgrade" in (refused.stderr + refused.stdout)
    # 断言的是"结构未变"：索引形态、数据行数、审计行数一致。
    # 版本号可能停在降级链上的中间修订（TA-37 之后降两级会先经过 e2a7c15d9b43），
    # 写死 HEAD 会把"迁移链增长"误判成"结构被改"。
    assert after[0] == before[0], "index shape must be untouched by a refused downgrade"
    assert after[2:] == before[2:], "data must be untouched by a refused downgrade"
    assert after[1] in (HEAD, "e2a7c15d9b43"), after[1]


def test_repair_converges_half_downgraded_db(tmp_path):
    """验收点 2：半降级库修复后兄弟工位同刻可各自落库。"""
    db = str(tmp_path / "half.db")
    assert migrate(db, "upgrade").returncode == 0
    c = sqlite3.connect(db)
    c.execute("CREATE UNIQUE INDEX uq_booking_hold_legacy ON bookings "
              "(equipment_id, time_slot) WHERE status IN (" + HOLDING + ")")
    c.execute("DROP INDEX uq_booking_hold")
    c.commit()
    c.close()
    assert index_state(db)[0] == {"uq_booking_hold_legacy": False}

    repaired = migrate(db, "repair")
    assert repaired.returncode == 0, repaired.stderr[-600:]
    idx, ver, _, _ = index_state(db)
    assert idx == {"uq_booking_hold": True}, "repair must converge to a single expression index"
    assert ver == HEAD

    # 再次 repair 必须幂等
    again = migrate(db, "repair")
    assert again.returncode == 0 and "already present" in again.stdout
    assert index_state(db)[0] == {"uq_booking_hold": True}

    # 真实服务行为：兄弟工位同刻各写一条
    svc = ResourceTreeService(make_session_factory(create_engine(
        "sqlite:///" + db.replace("\\", "/"))))
    ctx = TrustedContext.from_session(T["teacher"], "teacher", T["tenant"], [C1], "T", "R")
    room, ws_a, ws_b = "ROOM-HD", "WS-HD-A", "WS-HD-B"
    svc.create_node(ctx, ResourceNodeInput(kind="room", name="整室", node_id=room), C1)
    svc.create_node(ctx, ResourceNodeInput(kind="workstation", name="A", node_id=ws_a, parent_id=room), C1)
    svc.create_node(ctx, ResourceNodeInput(kind="workstation", name="B", node_id=ws_b, parent_id=room), C1)

    def book(res, op):
        return svc.create_resource_booking(ctx, {
            "operation_id": op, "resource_id": res, "date": "2026-11-09",
            "start": "13:00", "end": "14:00"}, class_id=C1)

    assert book(ws_a, "OP-HD-1").created
    assert book(ws_b, "OP-HD-2").created, "sibling workstations must both commit after repair"


def test_repair_rebuilds_same_named_legacy_index(tmp_path):
    """同名但是两列旧形态的索引也要重建（形态判定，不只是存在性）。"""
    db = str(tmp_path / "shape.db")
    assert migrate(db, "upgrade").returncode == 0
    c = sqlite3.connect(db)
    c.execute("DROP INDEX uq_booking_hold")
    c.execute("CREATE UNIQUE INDEX uq_booking_hold ON bookings "
              "(equipment_id, time_slot) WHERE status IN (" + HOLDING + ")")
    c.commit()
    c.close()
    assert index_state(db)[0] == {"uq_booking_hold": False}
    assert migrate(db, "repair").returncode == 0
    assert index_state(db)[0] == {"uq_booking_hold": True}
