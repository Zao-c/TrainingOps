# -*- coding: utf-8 -*-
"""阶段 2：最小学期生成入口的定向回归。

钉住三件事：
  1. 同一组参数从两个空库生成，**逻辑清单完全一致**（物理 ID 不参与比较）；
  2. 记录数与业务关系稳定（课次 / 修订 / 预约 / 使用）；
  3. 三个边界成立：重叠被拒、相邻成功、检修中新预约与批准都被拒。

只跑这一个文件：
    python -m pytest -o addopts= -q tests/unit/test_semester_seed.py
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))


def _load_generator():
    """按路径加载 scripts/generate_semester.py（scripts 不是包）。"""
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    path = os.path.join(root, "scripts", "generate_semester.py")
    spec = importlib.util.spec_from_file_location("generate_semester", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _logical(m):
    """只取逻辑键：物理 ID 与时间戳不参与比较。"""
    return {
        "params": m["params"],
        "lessons": [(x["class_id"], x["week"], x["lesson_title"], x["monday"])
                    for x in m["lessons"]],
        "revisions": [(x["class_id"], x["week"]) for x in m["revisions"]],
        "bookings": [(x["label"], x["class_id"], x["resource_id"], x["date"],
                      x["start"], x["end"], x["final_status"], x["owner"])
                     for x in m["bookings"]],
        "boundaries": {k: {kk: vv for kk, vv in v.items()
                       if kk not in ("booking_id", "ticket_id")}
                       for k, v in m["boundaries"].items()},
    }


@pytest.fixture(scope="module")
def two_runs(tmp_path_factory):
    gen = _load_generator()
    base = tmp_path_factory.mktemp("semester")
    out = []
    for tag in ("a", "b"):
        core = str(base / (tag + "-core.db"))
        biz = str(base / (tag + "-biz.db"))
        m = gen.generate(core, biz, gen.DEFAULT_START, gen.DEFAULT_WEEKS,
                         gen.DEFAULT_COURSE)
        out.append((m, core, biz))
    return out, gen


def test_two_runs_are_logically_identical(two_runs):
    """同一组参数 + 两个空库 = 相同的业务清单。"""
    (runs, gen) = two_runs
    a, _, _ = runs[0]
    b, _, _ = runs[1]
    assert _logical(a) == _logical(b)
    # 物理 ID 必须不同（不参与比较，但必须证明它们确实不同）
    assert a["bookings"][0]["booking_id"] != b["bookings"][0]["booking_id"]
    assert a["lessons"][0]["lesson_id"] != b["lessons"][0]["lesson_id"]


def test_record_counts_and_relations(two_runs):
    """记录数与业务关系稳定。"""
    (runs, gen) = two_runs
    m, core, biz = runs[0]
    s = gen.summarize(m)
    assert s["classes"] == 2
    assert s["lessons"] == 32, "2 班 x 16 周"
    assert s["revisions"] == 32
    assert s["per_class_lessons"] == {gen.DEFAULT_CLASSES[0]: 16,
                                      gen.DEFAULT_CLASSES[1]: 16}
    assert s["week_range"] == ["2026-09-07", "2026-12-21"]
    assert s["bookings_samples"] == 2
    assert s["bookings_total"] == 4

    from sqlalchemy import text
    from src.persistence.db import make_engine as ce_, make_session_factory as cs_
    from src.business import make_engine as be_, make_session_factory as bs_
    cs = cs_(ce_("sqlite:///" + core.replace(os.sep, "/")))
    bs = bs_(be_("sqlite:///" + biz.replace(os.sep, "/")))
    with cs() as sess:
        assert sess.execute(text("select count(*) from lessons")).scalar() == 32
        assert sess.execute(text("select count(*) from lesson_task_versions")).scalar() == 32
    with bs() as sess:
        assert sess.execute(text("select count(*) from equipment_usage")).scalar() == 1
        # 预约与训练运行的关联：已使用那条必须有 training_run_id
        rows = sess.execute(text(
            "select purpose, training_run_id, status from bookings ")).all()
    used = [r for r in rows if r[0].startswith("SEM-USED")][0]
    assert used[1], "已使用的预约必须绑定训练运行"
    assert used[2] == "released"


def test_three_boundaries(two_runs):
    """重叠被拒 / 相邻成功 / 检修新预约与批准都被拒。"""
    (runs, gen) = two_runs
    b = runs[0][0]["boundaries"]
    assert b["overlap"]["rejected"] is True
    assert b["overlap"]["reason_code"] == "resource_conflict"
    assert b["adjacent"]["accepted"] is True
    assert b["maintenance_new"]["rejected"] is True
    assert b["maintenance_new"]["reason_code"] == "resource_in_maintenance"
    assert b["maintenance_approve"]["rejected"] is True
    assert b["maintenance_approve"]["reason_code"] == "resource_in_maintenance"


def test_used_and_booking_only_are_distinguishable(two_runs):
    """两条记录能从正式读取入口区分开：一条有使用事实，一条没有。"""
    (runs, gen) = two_runs
    m, core, biz = runs[0]
    from src.persistence.db import make_engine as ce_, make_session_factory as cs_
    from src.business import make_engine as be_, make_session_factory as bs_
    from src.contracts import TrustedContext
    from src.contracts.enums import Role
    from src.persistence.seed import SYN
    from src.teaching.student_facts import StudentFactsService
    cs = cs_(ce_("sqlite:///" + core.replace(os.sep, "/")))
    bs = bs_(be_("sqlite:///" + biz.replace(os.sep, "/")))
    svc = StudentFactsService(cs, bs)
    ctx = TrustedContext.from_session(SYN["student_a"], Role.STUDENT,
                                      SYN["tenant"], [SYN["class_1"]], "T", "R")
    used = next(x for x in m["bookings"] if x["label"] == "used")
    only = next(x for x in m["bookings"] if x["label"] == "booking_only")

    fu = svc.collect(ctx, used["task_version_id"],
                     training_run_id=used["training_run_id"])
    assert fu["facts"]["equipment_usage"] is not None
    assert fu["facts"]["equipment_usage"]["count"] >= 1
    rec = fu["facts"]["equipment_usage"]["records"][0]
    assert rec["source"] == "booking_start"
    assert rec["status"] == "released"

    fo = svc.collect(ctx, used["task_version_id"], booking_id=only["booking_id"])
    assert fo["facts"]["booking"]["status"] == "approved"
    assert fo["facts"]["booking"]["interval"] == [840, 960]
    assert fo["facts"]["equipment_usage"] is None, "只预约不应有使用记录"


def test_refuses_to_overwrite_existing_output(two_runs):
    """目标已存在时拒绝生成，且原文件内容不被改动。"""
    (runs, gen) = two_runs
    m, core, biz = runs[0]
    before = os.path.getmtime(core)
    before_size = os.path.getsize(core)
    from src.contracts import ContractError
    with pytest.raises(ContractError) as exc:
        gen.generate(core, biz, gen.DEFAULT_START, gen.DEFAULT_WEEKS,
                     gen.DEFAULT_COURSE)
    assert exc.value.fail_code.value == "FAIL_BUSINESS_VALIDATION"
    assert exc.value.detail.get("reason_code") == "output_exists"
    # 原文件必须原封不动
    assert os.path.getmtime(core) == before
    assert os.path.getsize(core) == before_size


def test_rejects_identical_output_paths(tmp_path):
    """core 与 biz 指向同一路径时必须拒绝（否则一个库会被写两遍）。"""
    gen = _load_generator()
    from src.contracts import ContractError
    same = str(tmp_path / "same.db")
    with pytest.raises(ContractError) as exc:
        gen.generate(same, same, gen.DEFAULT_START, 2, gen.DEFAULT_COURSE)
    assert exc.value.fail_code.value == "FAIL_SCHEMA"
    assert not os.path.exists(same), "拒绝时不得留下文件"


def test_rejects_invalid_params(tmp_path):
    """日期非法 / 周数越界都必须拒绝，且不产生文件。"""
    gen = _load_generator()
    from src.contracts import ContractError
    core = str(tmp_path / "p-core.db")
    biz = str(tmp_path / "p-biz.db")
    with pytest.raises(ContractError):
        gen.generate(core, biz, "2027-13-45", 2, gen.DEFAULT_COURSE)
    with pytest.raises(ContractError):
        gen.generate(core, biz, gen.DEFAULT_START, 999, gen.DEFAULT_COURSE)
    assert not os.path.exists(core)


def test_custom_semester_moves_dates(tmp_path):
    """自定义 --start 时，课表与**预约**都要跟着走（不能有一处硬编码）。"""
    gen = _load_generator()
    core = str(tmp_path / "c-core.db")
    biz = str(tmp_path / "c-biz.db")
    m = gen.generate(core, biz, "2027-03-01", 2, gen.DEFAULT_COURSE)
    assert m["lessons"][0]["monday"] == "2027-03-01"
    assert len(m["lessons"]) == 4, "2 班 x 2 周"
    for b in m["bookings"]:
        assert b["date"] == "2027-03-01", \
            "预约日期必须跟随 --start，不能硬编码"


def test_every_class_has_mounted_equipment(two_runs):
    """每个班都必须有实际挂载的设备（C2 曾因跨班挂载而挂成 0 台）。"""
    (runs, gen) = two_runs
    m, core, biz = runs[0]
    mounted = m.get("mounted_equipment", {})
    for cid in gen.DEFAULT_CLASSES:
        assert mounted.get(cid), "%s 没有挂载设备" % cid
    # C2 只有 equipment_3 属于它，不能把 C1 的设备挂过去
    assert mounted[gen.DEFAULT_CLASSES[1]] == ["EQ-SYN-BUS-003"]


def test_maintenance_is_closed_and_equipment_available(two_runs):
    """检修用例收尾后，工单必须 closed、设备必须回到 available。"""
    (runs, gen) = two_runs
    m, core, biz = runs[0]
    closed = m["boundaries"].get("maintenance_closed")
    assert closed is not None, "收尾信息缺失"
    assert closed["ticket_status"] == "closed"
    assert closed["equipment_status"] == "available"

    from sqlalchemy import text
    from src.business import make_engine as be_, make_session_factory as bs_
    bs = bs_(be_("sqlite:///" + biz.replace(os.sep, "/")))
    with bs() as s:
        rows = s.execute(text("select status from repair_tickets")).all()
    assert rows and all(r[0] == "closed" for r in rows)
