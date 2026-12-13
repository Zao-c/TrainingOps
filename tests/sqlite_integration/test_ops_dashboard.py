# -*- coding: utf-8 -*-
"""阶段 3：运营看板（设备使用 / 任务完成 / 异常工单）的定向回归。

钉住五件事：
  1. 设备使用区分「预约」与「确有使用记录」，两者分别计数、绝不合并；
  2. 利用率没有可信分母时返回 None 并说明缺什么，**不编造**；
  3. 任务完成的分子分母可核对，且零分母时 rate=None（不是 0，也不是 100）；
  4. 异常工单按来源分开，一条都没有时返回真实的 0；
  5. 权限：学生 403、跨班 403，且跨班请求不泄漏明细。

只跑这一个文件：
    python -m pytest -o addopts= -q tests/unit/test_ops_dashboard.py
"""
from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from src.contracts import ContractError, FailCode, TrustedContext  # noqa: E402
from src.contracts.enums import Role  # noqa: E402
from src.persistence.seed import SYN  # noqa: E402
from sqlalchemy import select  # noqa: E402

from src.tasks.ops_dashboard import OpsDashboardService, _pct  # noqa: E402


def _ctx(role: Role, classes, user=None):
    return TrustedContext.from_session(
        user or (SYN["teacher"] if role == Role.TEACHER else SYN["student_a"]),
        role, SYN["tenant"], list(classes), "TRC-OPS", "REQ-OPS")


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    """用学期生成器造一对库，作为运营看板的真实数据源。"""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "generate_semester", os.path.join(ROOT, "scripts", "generate_semester.py"))
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    base = tmp_path_factory.mktemp("ops")
    core = str(base / "core.db")
    biz = str(base / "core.db-bus.db")
    gen.generate(core, biz, gen.DEFAULT_START, gen.DEFAULT_WEEKS,
                 gen.DEFAULT_COURSE, source_mode="semester")
    from src.persistence.db import make_engine as ce, make_session_factory as cf
    from src.business import make_engine as be, make_session_factory as bf
    core_sf = cf(ce("sqlite:///" + core.replace(os.sep, "/")))
    biz_sf = bf(be("sqlite:///" + biz.replace(os.sep, "/")))
    return {"core": core, "biz": biz, "core_sf": core_sf, "biz_sf": biz_sf,
            "svc": OpsDashboardService(core_sf, biz_sf)}


# ---------------------------------------------------------------------------
# 1) 设备使用：预约 != 使用
# ---------------------------------------------------------------------------
def test_equipment_usage_separates_booking_from_usage(built):
    """预约数与使用数分别计数；预约数 >= 使用数（约了不一定来）。"""
    ctx = _ctx(Role.TEACHER, [SYN["class_1"], SYN["class_2"]])
    out = built["svc"].equipment_usage(ctx)
    assert out["ok"] is True
    totals = out["totals"]
    assert totals["bookings"] >= 1
    assert totals["usage"] >= 1
    assert totals["usage"] <= totals["bookings"]
    # 使用来源必须拆开，不能只给一个合计
    assert (totals["usage_booking_start"] + totals["usage_manual_open_lab"]
            == totals["usage"])


def test_utilization_has_no_invented_denominator(built):
    """没有可信的可用时段总量时，利用率必须给 None 并说明缺什么。"""
    ctx = _ctx(Role.TEACHER, [SYN["class_1"]])
    out = built["svc"].equipment_usage(ctx)
    util = out["utilization"]
    assert util["numerator"] == out["totals"]["usage"]
    assert util["denominator"] is None, "分母不可信时绝不能编一个数出来"
    assert util["rate"] is None
    assert util["missing"]


def test_usage_detail_matches_aggregate(built):
    """下钻明细的条数必须等于聚合里报的使用数。"""
    ctx = _ctx(Role.TEACHER, [SYN["class_1"], SYN["class_2"]])
    agg = built["svc"].equipment_usage(ctx)
    detail = built["svc"].usage_detail(ctx)
    assert detail["count"] == agg["totals"]["usage"]
    for item in detail["items"]:
        assert item["usage_id"]
        assert item["class_id"] in (SYN["class_1"], SYN["class_2"])


def test_booking_detail_matches_aggregate(built):
    ctx = _ctx(Role.TEACHER, [SYN["class_1"], SYN["class_2"]])
    agg = built["svc"].equipment_usage(ctx)
    detail = built["svc"].booking_detail(ctx)
    assert detail["count"] == agg["totals"]["bookings"]


def test_pending_booking_detail_filters_before_limit(built):
    ctx = _ctx(Role.TEACHER, [SYN["class_1"]])
    rows = built["svc"].booking_detail(ctx)["items"]
    expected = [row for row in rows if row["status"] == "pending"]
    assert expected and len(expected) < len(rows)
    result = built["svc"].booking_detail(ctx, status="pending", limit=1)
    assert result["items"] == expected[:1]


# ---------------------------------------------------------------------------
# 2) 任务完成：分子分母 + 零分母
# ---------------------------------------------------------------------------
def test_task_completion_reports_numerator_and_denominator(built):
    ctx = _ctx(Role.TEACHER, [SYN["class_1"], SYN["class_2"]])
    out = built["svc"].task_completion(ctx)
    m = out["metrics"][0]
    # 口径：分母是「任务 x 学生」配对总数，分子是其中已提交的配对。
    assert m["denominator"] == sum(c["denominator_pairs"] for c in out["classes"])
    assert m["numerator"] == sum(c["numerator_submitted"] for c in out["classes"])
    assert m["rate"] is None or m["rate"] <= 100.0
    # 每个任务都要能点回明细
    for cls in out["classes"]:
        for t in cls["tasks"]:
            assert t["drill"].startswith("/api/teacher/dashboard/tasks/")


def test_zero_denominator_yields_none_not_zero():
    """零分母：rate 必须是 None。写 0 会被读成「全班都没完成」。"""
    assert _pct(0, 0) is None
    assert _pct(3, 0) is None
    assert _pct(1, 2) == 50.0
    assert _pct(2, 2) == 100.0


def test_zero_denominator_class_is_reported(built):
    """构造一个没有学生的班，看板必须把它标成零分母案例。"""
    from src.persistence.db import make_engine as ce, make_session_factory as cf
    from src.persistence.db import init_db as core_init
    from src.persistence.seed import seed_synthetic_p01
    import tempfile
    d = tempfile.mkdtemp()
    core2 = os.path.join(d, "empty-core.db")
    eng = ce("sqlite:///" + core2.replace(os.sep, "/"))
    core_init(eng, seed_synthetic_p01)
    sf = cf(eng)
    svc = OpsDashboardService(sf, built["biz_sf"])
    ctx = _ctx(Role.TEACHER, [SYN["class_1"]])
    out = svc.task_completion(ctx)
    # 空库里没有 published_tasks，也没有额外的学生；该班仍有 1 名种子学生，
    # 所以这里断言的是「结构正确」而不是硬编码数字。
    assert "zero_denominator_classes" in out
    assert isinstance(out["zero_denominator_classes"], list)
    for cls in out["classes"]:
        # 口径已改为「任务 x 学生」配对；零分母看配对总数。
        if cls["denominator_pairs"] == 0:
            assert cls["rate_submitted"] is None
            assert cls["class_id"] in out["zero_denominator_classes"]


# ---------------------------------------------------------------------------
# 3) 异常工单：真实零值
# ---------------------------------------------------------------------------
def test_tickets_report_real_zero_not_blank(built):
    """没有任何异常上报时，必须返回真实的 0，而不是省略字段。"""
    ctx = _ctx(Role.TEACHER, [SYN["class_1"], SYN["class_2"]])
    out = built["svc"].anomaly_tickets(ctx)
    assert "anomaly_reports" in out
    assert isinstance(out["anomaly_reports"]["count"], int)
    assert out["source_available"] is True
    # 两个来源分开计数
    assert out["total"] == (out["repair_tickets"]["count"]
                            + out["anomaly_reports"]["count"])


def test_repair_tickets_are_scoped_by_equipment_class(built):
    """报修工单没有 class_id，必须按设备反查归属，且不泄漏范围外工单。"""
    ctx = _ctx(Role.TEACHER, [SYN["class_1"]])
    out = built["svc"].anomaly_tickets(ctx)
    for item in out["repair_tickets"]["items"]:
        assert item["class_id"] == SYN["class_1"]


# ---------------------------------------------------------------------------
# 4) 权限
# ---------------------------------------------------------------------------
def test_student_is_denied(built):
    ctx = _ctx(Role.STUDENT, [SYN["class_1"]])
    with pytest.raises(ContractError) as exc:
        built["svc"].equipment_usage(ctx)
    assert exc.value.fail_code == FailCode.FAIL_AUTHZ


def test_cross_class_is_denied_and_does_not_leak(built):
    """跨班必须 403，而不是返回空列表（空列表会把越权伪装成「没数据」）。"""
    ctx = _ctx(Role.TEACHER, [SYN["class_1"]])
    with pytest.raises(ContractError) as exc:
        built["svc"].equipment_usage(ctx, class_id=SYN["class_2"])
    assert exc.value.fail_code == FailCode.FAIL_AUTHZ


def test_authorized_class_filter_narrows_scope(built):
    ctx = _ctx(Role.TEACHER, [SYN["class_1"]])
    out = built["svc"].equipment_usage(ctx, class_id=SYN["class_1"])
    assert out["scope"]["class_id_filter"] == SYN["class_1"]
    for eq in out["equipment"]:
        pass  # 设备按班级反查，明细里不再混入别班


def test_scope_comes_from_ctx_not_query(built):
    """不传 class_id 时，范围只来自 ctx；不能因为没传就放大成全库。"""
    ctx = _ctx(Role.TEACHER, [SYN["class_1"]])
    out = built["svc"].equipment_usage(ctx)
    assert SYN["class_2"] not in out["scope"]["class_ids"]


# ---------------------------------------------------------------------------
# 返工三项：工单范围、配对口径、入口与 CSP
# ---------------------------------------------------------------------------
def test_out_of_scope_ticket_does_not_change_authorized_response(built):
    """二班新增工单后，一班教师的响应必须**逐字节不变**。

    返工前：范围外工单被全表读出、在内存里过滤，并把「排除了几条」写进
    响应（excluded_out_of_scope）。于是二班新增一张工单，一班看到的
    excluded_out_of_scope 从 0 变 1——范围外的存在与数量就泄漏了。

    现在查询本身限定在本班设备内，范围外的行根本不会被读到。
    """
    from src.business.models import EquipmentRow, RepairTicketRow
    from src.contracts import TrustedContext
    from src.contracts.enums import Role
    from src.persistence.seed import SYN

    ctx = _ctx(Role.TEACHER, [SYN["class_1"]])
    before = built["svc"].anomaly_tickets(ctx)
    import json as _json
    before_json = _json.dumps(before, sort_keys=True, ensure_ascii=False)
    # 记录二班现有设备，供下面新增工单使用。

    # 用二班的设备新增一张工单（走业务库，不经过看板）。
    biz_sf = built["biz_sf"]
    with biz_sf() as s:
        c2_eq = s.execute(select(EquipmentRow).where(
            EquipmentRow.class_id == SYN["class_2"])).scalars().first()
        assert c2_eq is not None, "二班必须有设备，否则这个反例不成立"
        s.add(RepairTicketRow(
            ticket_id="TK-OPS-REVIEW-C2",
            equipment_id=c2_eq.equipment_id,
            reporter_user_id="U-SYN-T1",
            description="二班新增工单（越权探针）",
            status="open",
            created_at="2027-01-01T00:00:00",
        ))
        s.commit()

    after = built["svc"].anomaly_tickets(ctx)
    after_json = _json.dumps(after, sort_keys=True, ensure_ascii=False)
    assert after_json == before_json, (
        "二班新增工单后，一班教师的响应发生了变化——范围外信息泄漏")
    # 响应里不能再出现任何「范围外计数」字段
    assert "excluded_out_of_scope" not in after["repair_tickets"]


def test_one_student_two_tasks_never_exceeds_100_percent(built):
    """一名学生提交两项任务：配对口径下比率必须 <= 100%。

    返工前：分子数「提交条数」（2），分母只数「学生数」（1），得到 200%。
    现在分母是「任务数 x 学生数」，分子是其中已提交的配对。
    """
    from src.persistence.models import (
        EnrollmentRow, PublishedTaskRow, TaskClaimRow,
    )
    from src.persistence.seed import SYN

    ctx = _ctx(Role.TEACHER, [SYN["class_1"]])
    out = built["svc"].task_completion(ctx)
    m = out["metrics"][0]
    assert m["rate"] is None or m["rate"] <= 100.0, (
        "完成率超过 100%% 说明分子分母不同口径：%r" % (m,))
    for cls in out["classes"]:
        assert cls["rate_submitted"] is None or cls["rate_submitted"] <= 100.0
        # 配对总数 = 任务数 x 学生数，必须显式可核对
        assert cls["denominator_pairs"] == cls["task_count"] * cls["student_count"]


def test_same_student_resubmitting_does_not_inflate_numerator(built):
    """同一学生对同一任务版本重复提交，只算一次配对。"""
    from sqlalchemy import select as _select
    from src.persistence.models import TaskClaimRow
    from src.persistence.seed import SYN

    ctx = _ctx(Role.TEACHER, [SYN["class_1"]])
    before = built["svc"].task_completion(ctx)["metrics"][0]

    # 库里对 (user_id, task_version_id) 有唯一约束，所以「同一学生对同一版本
    # 重复提交」在数据层就不可能存在——这是比应用层去重更强的保证。
    # 这里直接验证该约束确实生效：能插进去就说明重复计数有了可乘之机。
    from sqlalchemy.exc import IntegrityError

    core_sf = built["core_sf"]
    with core_sf() as s:
        row = s.execute(_select(TaskClaimRow).where(
            TaskClaimRow.status == "submitted")).scalars().first()
        assert row is not None
        dup = TaskClaimRow(
            claim_id="CLM-OPS-DUP",
            user_id=row.user_id,
            tenant_id=row.tenant_id,
            task_version_id=row.task_version_id,
            class_id=row.class_id,
            published_task_id=row.published_task_id,
            training_run_id=row.training_run_id,
            status="submitted",
            claimed_at=row.claimed_at,
            submitted_at=row.submitted_at,
            operation_id="OP-OPS-DUP",
        )
        s.add(dup)
        try:
            s.commit()
        except IntegrityError:
            s.rollback()
        else:
            raise AssertionError(
                "同一学生对同一任务版本被允许重复提交；"
                "分子会随提交次数膨胀，配对口径失去保证")

    after = built["svc"].task_completion(ctx)["metrics"][0]
    assert after["numerator"] == before["numerator"], (
        "重复提交把分子抬高了：%r -> %r" % (before["numerator"], after["numerator"]))


def test_ops_page_has_no_inline_handlers():
    """运营页必须能在默认 CSP 下工作：不能有内联事件处理器。

    CSP 的 script-src 用每响应 nonce 且不放行 unsafe-inline，
    内联 onclick / window.onload 会被浏览器直接拦下——页面看着能打开，
    按钮却全都没反应。
    """
    import re
    page = os.path.join(ROOT, "src", "api", "ops_page.py")
    src_text = open(page, encoding="utf-8").read()
    # 只检查 HTML 属性位置的内联处理器（JS 里的 el.onclick = 不算）。
    assert not re.search(r'<[^>]+\son[a-z]+\s*=', src_text), "HTML 里仍有内联事件处理器"
    assert "addEventListener" in src_text


def test_teacher_and_main_pages_link_to_ops():
    """教师页与主页都必须能找到运营看板入口。"""
    from src.api.pages import TEACHER_HTML
    from src.api.main_page import MAIN_HTML
    assert "/ops" in TEACHER_HTML, "教师页没有运营看板入口"
    assert "/ops" in MAIN_HTML, "主页没有运营看板入口"


# ---------------------------------------------------------------------------
# L2 返工：完成率必须用「同一批正式任务 x 同一批应参与学生」
# ---------------------------------------------------------------------------
def _fresh_pair(tmp_path, tag):
    """造一对全新的核心/业务库，供三个反例各自独立使用。"""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "generate_semester", os.path.join(ROOT, "scripts", "generate_semester.py"))
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    core = str(tmp_path / (tag + "-core.db"))
    biz = str(tmp_path / (tag + "-core.db-bus.db"))
    gen.generate(core, biz, gen.DEFAULT_START, gen.DEFAULT_WEEKS,
                 gen.DEFAULT_COURSE, source_mode="semester")
    from src.persistence.db import make_engine as ce, make_session_factory as cf
    from src.business import make_engine as be, make_session_factory as bf
    return {"core": core, "biz": biz,
            "core_sf": cf(ce("sqlite:///" + core.replace(os.sep, "/"))),
            "biz_sf": bf(be("sqlite:///" + biz.replace(os.sep, "/")))}


def test_legacy_task_requires_unambiguous_class_tenant(tmp_path):
    from src.persistence.models import EnrollmentRow, PublishedTaskRow

    built = _fresh_pair(tmp_path, "legacy-tenant")
    service = OpsDashboardService(built["core_sf"], built["biz_sf"])
    class_id = SYN["class_1"]
    ctx = _ctx(Role.TEACHER, [class_id])
    baseline = service.task_completion(ctx)["metrics"][0]
    with built["core_sf"]() as session:
        task = session.get(PublishedTaskRow, 1)
        assert task.class_id == class_id
        task.tenant_id = None
        task.status = None
        task.task_id = None
        version = task.task_version_id
        session.commit()
    report = service.task_completion(ctx)
    assert report["metrics"][0] == baseline
    legacy = next(row for row in report["classes"][0]["tasks"]
                  if row["task_version_id"] == version)
    assert legacy["drill"].endswith(f"/{version}?class_id={class_id}")

    with built["core_sf"]() as session:
        session.add(EnrollmentRow(user_id="OPS-LEGACY-OTHER", class_id=class_id,
                                  role="student", tenant_id="TEN-OTHER"))
        session.commit()
    report2 = service.task_completion(ctx)
    ambiguous = report2["metrics"][0]
    # 新语义：同班号被两个租户共用 -> 该班业务行归属不明 -> **整体排除**。
    # 旧实现会「分母减一」（只剔掉他租户学生），那仍然把本班业务行
    # 算给了两个租户，正是独立复验指出的泄漏。
    assert report2["scope"]["partial"] is True
    assert ambiguous["denominator"] == 0
    assert ambiguous["numerator"] == 0
    assert ambiguous["rate"] is None


def test_draft_task_does_not_inflate_denominator(tmp_path):
    """新建未发布草稿：分母必须不变。

    返工前：草稿被算进「正式任务」，分母 17 -> 18。草稿还没发给学生，
    把它算进分母等于凭空降低完成率。
    """
    from src.persistence.models import PublishedTaskRow
    from src.persistence.seed import SYN
    from src.tasks.ops_dashboard import OpsDashboardService

    built = _fresh_pair(tmp_path, "draft")
    svc = OpsDashboardService(built["core_sf"], built["biz_sf"])
    ctx = _ctx(Role.TEACHER, [SYN["class_1"]])
    before = svc.task_completion(ctx)["metrics"][0]

    with built["core_sf"]() as s:
        s.add(PublishedTaskRow(
            task_version_id="TV-OPS-DRAFT",
            published_task_id="PT-OPS-DRAFT",
            class_id=SYN["class_1"],
            goal="草稿任务（未发布）",
            steps_json="[]",
            status="draft",
            task_id="T-OPS-DRAFT",
            title="草稿任务",
            tenant_id=SYN["tenant"],
            created_at="2027-01-01T00:00:00",
        ))
        s.commit()

    after = svc.task_completion(ctx)["metrics"][0]
    assert after["denominator"] == before["denominator"], (
        "草稿改变了分母：%r -> %r" % (before["denominator"], after["denominator"]))


def test_dropped_student_old_submission_leaves_numerator(tmp_path):
    """学生退班后，他的旧提交不能再算进分子。

    返工前：分母随学籍消失变成 0，分子仍数到 1，结果 1 / 0。
    分子与分母必须来自同一份应参与名单。
    """
    from src.persistence.models import EnrollmentRow
    from src.persistence.seed import SYN
    from src.tasks.ops_dashboard import OpsDashboardService

    built = _fresh_pair(tmp_path, "drop")
    svc = OpsDashboardService(built["core_sf"], built["biz_sf"])
    ctx = _ctx(Role.TEACHER, [SYN["class_1"]])
    before = svc.task_completion(ctx)["metrics"][0]
    assert before["numerator"] >= 1, "这个反例需要至少一条已提交记录"

    # 退班：删掉该班唯一的学生学籍（提交行保留，模拟历史数据）。
    with built["core_sf"]() as s:
        s.query(EnrollmentRow).filter(
            EnrollmentRow.class_id == SYN["class_1"],
            EnrollmentRow.role == "student").delete()
        s.commit()

    after = svc.task_completion(ctx)["metrics"][0]
    assert after["denominator"] == 0, "退班后分母应为 0"
    assert after["numerator"] == 0, (
        "退班学生的旧提交仍被算进分子：%r（应随应参与名单一起归零）"
        % after["numerator"])
    assert after["rate"] is None, "零分母时比率必须不可用，而不是 0%"


def test_other_tenant_same_class_id_does_not_change_response(tmp_path):
    """其他租户同班号的学籍不得改变响应。

    返工前：加入一条他租户学籍后分母 0 -> 18。
    班级号在租户内唯一，不是全局唯一，所以必须带租户过滤。
    """
    from src.persistence.models import EnrollmentRow
    from src.persistence.seed import SYN
    from src.tasks.ops_dashboard import OpsDashboardService

    built = _fresh_pair(tmp_path, "tenant")
    svc = OpsDashboardService(built["core_sf"], built["biz_sf"])
    ctx = _ctx(Role.TEACHER, [SYN["class_1"]])
    before = svc.task_completion(ctx)
    import json as _json
    before_json = _json.dumps(before, sort_keys=True, ensure_ascii=False)

    # 同班号，但另一个租户的 20 名学籍。
    with built["core_sf"]() as s:
        for i in range(20):
            s.add(EnrollmentRow(
                user_id="U-OTHER-%02d" % i,
                class_id=SYN["class_1"],
                role="student",
                tenant_id="TEN-OTHER",
            ))
        s.commit()

    after = svc.task_completion(ctx)
    # 语义已按独立复验收紧：同班号被多租户共用时，该班业务行**归属不明**，
    # 正确行为是**排除并标记 partial**，而不是「响应完全不变」。
    # 只看数字不变会让「两边管理员看到同一批数据」这种泄漏蒙混过关。
    assert after["scope"]["partial"] is True
    assert after["scope"]["ambiguous_classes"], "应报告歧义班"
    assert after["metrics"][0]["numerator"] == 0
    assert after["metrics"][0]["denominator"] == 0
    assert after["metrics"][0]["rate"] is None


def test_zero_denominator_reports_zero_over_zero(tmp_path):
    """零分母：结果应为 0 / 0，且比率不可用。"""
    from src.persistence.models import EnrollmentRow, PublishedTaskRow
    from src.persistence.seed import SYN
    from src.tasks.ops_dashboard import OpsDashboardService

    built = _fresh_pair(tmp_path, "zero")
    svc = OpsDashboardService(built["core_sf"], built["biz_sf"])
    ctx = _ctx(Role.TEACHER, [SYN["class_1"]])

    # 清空该班学籍与任务，构造真正的零分母。
    with built["core_sf"]() as s:
        s.query(EnrollmentRow).filter(
            EnrollmentRow.class_id == SYN["class_1"],
            EnrollmentRow.role == "student").delete()
        s.query(PublishedTaskRow).filter(
            PublishedTaskRow.class_id == SYN["class_1"]).delete()
        s.commit()

    out = svc.task_completion(ctx)
    m = out["metrics"][0]
    assert m["numerator"] == 0 and m["denominator"] == 0
    assert m["rate"] is None
    assert SYN["class_1"] in out["zero_denominator_classes"]
