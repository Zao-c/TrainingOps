# -*- coding: utf-8 -*-
"""Round-8 / m04212 任务二: 教师「实际能做什么」。

Round 7 gave the teacher a read-only safety queue. That is not "handling" - the
teacher could look but not act, and the page said so. This file pins the real
action: an explicit verification that writes an INDEPENDENT verification row plus
an audit row.

The hard invariant (F09) that must survive every change:
    verification NEVER rewrites AnomalyReportRow.status.
A student's self-report stays student_reported forever; a teacher acknowledgement
is a separate fact. "The teacher looked at it" must never be reported as
"the system confirmed the device is safe".

REAL loopback HTTP + real SQLite business DB. NOT a PostgreSQL test.
"""
import json
import os
import sys
import threading
import warnings

warnings.filterwarnings("ignore", category=PendingDeprecationWarning)
import httpx
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from src.api.app import V2Application, make_server

SA = {"X-Session-Token": "demo-student-a"}
SB = {"X-Session-Token": "demo-student-b"}
TEACHER = {"X-Session-Token": "demo-teacher-1"}


@pytest.fixture()
def server(tmp_path):
    app = V2Application(str(tmp_path / "biz.db"), str(tmp_path / "ckpt.db"),
                        str(tmp_path / "trace.jsonl"))
    srv = make_server(app, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield "http://127.0.0.1:" + str(srv.server_address[1]), app
    srv.shutdown(); srv.server_close(); th.join(timeout=5)


def _report(c, headers=SA, category="SAFETY", severity=3,
            desc="设备冒烟并有焦味（合成）"):
    """Student proposes then confirms one anomaly. Returns the committed record id."""
    # NOTE: AnomalyInput is strict (extra=forbid) and deliberately has NO
    # class_id / user_id field - the class comes from TrustedContext, never the body.
    prop = c.post("/api/anomaly/propose", headers=headers,
                  json={"reporter_run_id": "TR-SYN-A",
                        "category": category, "severity": severity,
                        "description": desc, "image_ref": "",
                        "extracted_features": None}).json()["proposal"]
    out = c.post("/api/anomaly/commit", headers=headers,
                 json={"proposal": prop, "confirm_action": "CONFIRM"}).json()
    assert out["committed"] is True and out["writes"] == 1
    return out["result"]["record_id"]


def _verify(c, report_id, cls="C1-SYN", verdict="teacher_verified",
            op="OP-VERIFY-T1", headers=TEACHER):
    return c.post("/api/anomaly/verify", headers=headers,
                  json={"operation_id": op, "report_id": report_id,
                        "class_id": cls, "verdict": verdict})


def test_V1_teacher_verify_writes_verification_and_audit(server):
    base, app = server
    with httpx.Client(base_url=base, timeout=15) as c:
        rid = _report(c)
        before_v = app.extended.anomaly.count_verifications()
        before_a = app.extended.anomaly.count_audits()
        r = _verify(c, rid)
        assert r.status_code == 200
        j = r.json()
        assert j["ok"] is True and j["writes"] == 1
        assert j["result"]["status"] == "teacher_verified"
        assert j["result"]["created"] is True
        assert app.extended.anomaly.count_verifications() == before_v + 1
        assert app.extended.anomaly.count_audits() == before_a + 1


def test_V2_report_status_stays_student_reported_after_verify(server):
    """F09: a verification must never turn a self-report into a system fact."""
    base, app = server
    with httpx.Client(base_url=base, timeout=15) as c:
        rid = _report(c)
        _verify(c, rid)
        q = c.get("/api/anomaly/queue", params={"class_id": "C1-SYN"},
                  headers=TEACHER).json()
        row = [x for x in q["queue"] if x["record_id"] == rid][0]
        assert row["status"] == "student_reported"
        assert row["claim_status"] == "student_reported"
        assert row["verified"] is True          # the ack exists...
        assert row["category"] == "SAFETY"      # ...and the claim is still a claim


def test_V3_same_operation_id_is_idempotent(server):
    base, app = server
    with httpx.Client(base_url=base, timeout=15) as c:
        rid = _report(c)
        first = _verify(c, rid, op="OP-DUP-1").json()
        n = app.extended.anomaly.count_verifications()
        second = _verify(c, rid, op="OP-DUP-1").json()
        assert first["result"]["created"] is True
        assert second["result"]["created"] is False
        assert second["writes"] == 0
        assert second["result"]["record_id"] == first["result"]["record_id"]
        assert app.extended.anomaly.count_verifications() == n


def test_V4_student_cannot_verify(server):
    base, app = server
    with httpx.Client(base_url=base, timeout=15) as c:
        rid = _report(c)
        n = app.extended.anomaly.count_verifications()
        r = _verify(c, rid, headers=SA)
        assert r.status_code == 403
        assert r.json()["fail_code"] == "FAIL_AUTHZ"
        assert app.extended.anomaly.count_verifications() == n


def test_V5_teacher_cannot_verify_other_class(server):
    base, app = server
    with httpx.Client(base_url=base, timeout=15) as c:
        rid = _report(c)
        n = app.extended.anomaly.count_verifications()
        # C2-SYN is outside this teacher's TrustedContext scope -> must be refused
        r = _verify(c, rid, cls="C2-SYN", op="OP-OTHER-CLASS")
        assert r.status_code == 403
        assert r.json()["fail_code"] == "FAIL_AUTHZ"
        assert app.extended.anomaly.count_verifications() == n


def test_V6_verify_accepts_needs_revision_without_touching_status(server):
    base, app = server
    with httpx.Client(base_url=base, timeout=15) as c:
        rid = _report(c)
        j = _verify(c, rid, verdict="needs_revision", op="OP-REV-1").json()
        assert j["result"]["status"] == "needs_revision"
        q = c.get("/api/anomaly/queue", params={"class_id": "C1-SYN"},
                  headers=TEACHER).json()
        row = [x for x in q["queue"] if x["record_id"] == rid][0]
        assert row["status"] == "student_reported" and row["verified"] is True


def test_V7_verify_does_not_leak_plaintext_identity(server):
    base, app = server
    with httpx.Client(base_url=base, timeout=15) as c:
        rid = _report(c)
        r = _verify(c, rid, op="OP-LEAK-1")
        blob = json.dumps(r.json(), ensure_ascii=False)
        assert "USER-SYN-BUS-TEACH-1" not in blob
        assert "U-SYN-A" not in blob
        q = c.get("/api/anomaly/queue", params={"class_id": "C1-SYN"},
                  headers=TEACHER).json()
        assert "USER-SYN-BUS-STU-A" not in json.dumps(q, ensure_ascii=False)
        assert len([x for x in q["queue"] if x["record_id"] == rid][0]["reporter_hash"]) == 12


def test_V8_queue_shows_both_behaviours_for_teacher(server):
    """The teacher can (a) read a prioritised queue and (b) act on a row."""
    base, app = server
    with httpx.Client(base_url=base, timeout=15) as c:
        low = _report(c, category="EQUIPMENT", severity=1, desc="夹具轻微松动（合成）")
        high = _report(c, category="SAFETY", severity=3, desc="冒烟并有焦味（合成）")
        q = c.get("/api/anomaly/queue", params={"class_id": "C1-SYN"},
                  headers=TEACHER).json()
        ids = [x["record_id"] for x in q["queue"]]
        assert ids.index(high) < ids.index(low)
        assert all(x["status"] == "student_reported" for x in q["queue"])
        assert q["priority_rule"].startswith("category=SAFETY first")
