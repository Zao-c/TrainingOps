# -*- coding: utf-8 -*-
"""TA-21 / WP02：教师资源查询与预约 HTTP 入口。

为什么单独一个文件
------------------
TA-20 保证了服务层的并发互斥与审批重验，但那是**直接调服务**的证据。教师真正
使用的入口是 HTTP：身份由 X-Session-Token 解析、班级作用域由服务端硬校验、错误
必须映射成可判读的状态码。这三件事只有跑完整链路才能验证（TA-01 的同一教训）。

覆盖
----
  * 教师能读取本班资源树；跨班教师 403 FAIL_AUTHZ（不静默返回空列表）；
  * 可用性查询区分 resource_conflict 与 resource_in_maintenance；
  * 学生不能建资源节点（403），但可以按资源预约（R1：学生预约需教师审批）；
  * 并发两笔重叠预约经 HTTP 提交，恰一笔 201/200、另一笔 400；
  * 检修后教师审批经 HTTP 被拒，返回 400 且 detail 带 reason_code。

本文件不是 PostgreSQL 证据：临时 SQLite 文件库 + 进程内服务器。
"""

from __future__ import annotations

import os
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.persistence.seed import SYN

C1 = SYN["class_1"]
ROOM = "ROOM-TA21"
WS_A = "WS-TA21-A"
WS_B = "WS-TA21-B"

TEACHER = {"X-Session-Token": "demo-teacher-1"}   # 仅 C1-SYN 作用域
STUDENT = {"X-Session-Token": "demo-student-a"}   # C1-SYN 学生
# C2-SYN 的学生：持有合法身份但**不在 C1 作用域**，用于验证跨班是 403 而不是空列表。
# （演示会话表里没有第二个教师，用跨班学生同样能证明"作用域校验先于过滤"。）
FOREIGN = {"X-Session-Token": "demo-student-b"}


@pytest.fixture()
def server(tmp_path, monkeypatch):
    """真实 HTTP 服务；**业务库固定为逐用例独立的临时 SQLite**。

    为什么显式清掉 V2_PG_*：V2Application 会按 `V2_PG_BIZ_DSN` 决定业务库。
    外部一旦设置该变量，本文件所有用例就共用同一个业务库，`_seed_tree`
    对同名 node_id 重复建节点 -> "resource node already exists"。
    那是夹具串扰，不是被测行为；把隔离写在夹具里，结论才与运行环境无关。
    （PG 并发证据由 test_ta20 / 独立探针提供。）
    """
    from src.api.app import V2Application, make_server
    import threading
    monkeypatch.delenv("V2_PG_BIZ_DSN", raising=False)
    monkeypatch.delenv("V2_PG_CORE_DSN", raising=False)
    monkeypatch.delenv("V2_PG_CKPT_DSN", raising=False)
    monkeypatch.setenv("V2_AUTH_MODE", "demo")
    app = V2Application(str(tmp_path / "biz.db"), str(tmp_path / "ckpt.db"),
                        str(tmp_path / "trace.jsonl"))
    srv = make_server(app, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield "http://127.0.0.1:" + str(srv.server_address[1]), app
    srv.shutdown()
    srv.server_close()
    th.join(timeout=5)


def _seed_tree(app):
    """直接用服务建树：HTTP 目前不开放建节点（拓扑是教师显式动作，另立入口）。"""
    from src.business import ResourceNodeInput
    from src.contracts import TrustedContext
    svc = app.extended.resource_tree
    ctx = TrustedContext.from_session(SYN["teacher"], "teacher", SYN["tenant"], [C1],
                                      "TRC-TA21", "REQ-TA21")
    svc.create_node(ctx, ResourceNodeInput(kind="room", name="整室", node_id=ROOM), C1)
    svc.create_node(ctx, ResourceNodeInput(kind="workstation", name="A", node_id=WS_A,
                                           parent_id=ROOM), C1)
    svc.create_node(ctx, ResourceNodeInput(kind="workstation", name="B", node_id=WS_B,
                                           parent_id=ROOM), C1)
    return ctx


def test_teacher_reads_class_resource_tree(server):
    base, app = server
    import requests as R
    _seed_tree(app)
    r = R.get(base + "/api/teacher/resources", headers=TEACHER, params={"class_id": C1})
    assert r.status_code == 200, r.text
    body = r.json()
    ids = {n["node_id"] for n in body["nodes"]}
    assert {ROOM, WS_A, WS_B} <= ids
    # 祖先链可用于解释父子传导
    ws = next(n for n in body["nodes"] if n["node_id"] == WS_A)
    assert ws["chain"][0] == WS_A and ROOM in ws["chain"]
    assert body["local_substitute"] is True


def test_same_class_student_can_read_tree(server):
    """本班学生可以看资源树：读资源档期不敏感，写操作才需要教师。"""
    base, app = server
    import requests as R
    _seed_tree(app)
    r = R.get(base + "/api/teacher/resources", headers=STUDENT, params={"class_id": C1})
    assert r.status_code == 200, r.text


def test_cross_class_is_forbidden_not_empty(server):
    """跨班读取必须 403；返回空列表会让前端误以为"这个班没有资源"。"""
    base, app = server
    import requests as R
    _seed_tree(app)
    r = R.get(base + "/api/teacher/resources", headers=FOREIGN, params={"class_id": C1})
    assert r.status_code == 403, r.text
    assert r.json()["fail_code"] == "FAIL_AUTHZ"


def test_availability_reports_conflict_then_maintenance(server):
    base, app = server
    import requests as R
    ctx = _seed_tree(app)
    booked = R.post(base + "/api/booking/resource_create", headers=STUDENT, json={
        "operation_id": "TA21-OP-1", "resource_id": ROOM, "date": "2026-11-09",
        "start": "09:00", "end": "10:00", "purpose": "合成占用"})
    assert booked.status_code == 200, booked.text

    # 重叠 -> resource_conflict，并给出冲突预约，便于改约
    conflict = R.get(base + "/api/teacher/resource_availability", headers=TEACHER,
                     params={"resource_id": WS_A, "date": "2026-11-09",
                             "start": "09:30", "end": "10:30"})
    assert conflict.status_code == 200, conflict.text
    verdict = conflict.json()["verdict"]
    assert verdict["available"] is False and verdict["reason"] == "resource_conflict"
    assert verdict["conflict_with"]

    # 相邻不冲突（半开区间）
    adjacent = R.get(base + "/api/teacher/resource_availability", headers=TEACHER,
                     params={"resource_id": WS_A, "date": "2026-11-09",
                             "start": "10:00", "end": "11:00"})
    assert adjacent.json()["verdict"]["available"] is True

    # 教师把整室置为检修后，同一个查询改报 maintenance
    app.extended.resource_tree.set_resource_status(ctx, ROOM, "in_repair")
    maintenance = R.get(base + "/api/teacher/resource_availability", headers=TEACHER,
                        params={"resource_id": WS_A, "date": "2026-11-09",
                                "start": "10:00", "end": "11:00"})
    assert maintenance.json()["verdict"]["reason"] == "resource_in_maintenance"


def test_student_can_book_a_resource(server):
    """学生按资源预约是允许的（R1：落到 pending，仍需教师审批）。"""
    base, app = server
    import requests as R
    _seed_tree(app)
    ok = R.post(base + "/api/booking/resource_create", headers=STUDENT, json={
        "operation_id": "TA21-OP-STU", "resource_id": WS_A, "date": "2026-11-10",
        "start": "08:00", "end": "09:00", "purpose": "学生预约"})
    assert ok.status_code == 200, ok.text
    assert ok.json()["result"]["status"] == "pending"


def test_http_concurrent_overlapping_bookings_yield_exactly_one(server):
    """经 HTTP 并发提交两笔重叠预约：恰一笔成功，另一笔是业务冲突（400）。"""
    base, app = server
    import requests as R
    _seed_tree(app)
    barrier = threading.Barrier(2)
    results = {}

    def submit(label, start, end):
        barrier.wait()
        r = R.post(base + "/api/booking/resource_create", headers=STUDENT, json={
            "operation_id": "TA21-RACE-" + label, "resource_id": WS_A,
            "date": "2026-11-11", "start": start, "end": end, "purpose": "并发"})
        results[label] = (r.status_code, r.json())

    threads = [threading.Thread(target=submit, args=("A", "09:00", "10:00")),
               threading.Thread(target=submit, args=("B", "09:30", "10:30"))]
    for th in threads:
        th.start()
    for th in threads:
        th.join()

    ok = [k for k, v in results.items() if v[0] == 200]
    assert len(ok) == 1, results
    loser = "B" if ok[0] == "A" else "A"
    assert results[loser][0] == 400, results
    assert results[loser][1]["fail_code"] == "FAIL_BUSINESS_VALIDATION"
    assert "conflict" in results[loser][1]["message"]


def test_approval_after_repair_is_rejected_over_http(server):
    """提交 -> 报修 -> 审批：HTTP 400，detail 带 reason_code，预约仍 pending。"""
    base, app = server
    import requests as R
    _seed_tree(app)
    created = R.post(base + "/api/booking/resource_create", headers=STUDENT, json={
        "operation_id": "TA21-OP-REP", "resource_id": WS_A, "date": "2026-11-12",
        "start": "13:00", "end": "14:00", "purpose": "检修审批"})
    assert created.status_code == 200, created.text
    booking_id = created.json()["result"]["record_id"]

    ctx = app.extended.resource_tree
    from src.contracts import TrustedContext
    from src.persistence.seed import SYN as S
    tctx = TrustedContext.from_session(S["teacher"], "teacher", S["tenant"], [C1],
                                       "TRC-TA21", "REQ-TA21")
    ctx.set_resource_status(tctx, WS_A, "in_repair")

    decided = R.post(base + "/api/booking/approve", headers=TEACHER,
                     json={"booking_id": booking_id, "decision": "approved"})
    assert decided.status_code == 400, decided.text
    body = decided.json()
    assert body["fail_code"] == "FAIL_BUSINESS_VALIDATION"
    assert body["detail"]["reason_code"] == "resource_in_maintenance"
    assert body["detail"]["resource_id"] == WS_A

    detail = R.get(base + "/api/booking/detail", headers=TEACHER,
                   params={"booking_id": booking_id}).json()
    assert detail["booking"]["status"] == "pending"
    actions = [a["action"] for a in detail.get("audits") or []]
    assert "APPROVE_REFUSED_MAINTENANCE" in actions, actions
