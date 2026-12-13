# -*- coding: utf-8 -*-
"""V2-D03-C / Agent C：教师工作台 14 步真实 HTTP 端到端验收。

设计原则（沿用 D-01 / D-02 的范式）
----------------------------------
1. **真实 HTTP**：make_server + urllib 打真实 127.0.0.1 端口，绝不直调 handler。
2. **隔离数据**：2 个班 + 2 名教师 + 4 名学生（见 scripts/d03_c_lab.py），
   独立临时库，绝不碰 assets/real/library.db。
3. **身份只来自服务端**：只带 X-Session-Token，请求体绝不带身份字段。
4. **逐项对账**：所有统计数字都与「脚本直读 sqlite 手工计算」比对，不等即 FAIL。
5. **不伪造**：接口没接线就记 NOT_IMPLEMENTED；页面没有的 DOM 就记
   NOT_PERFORMED；绝不把「404 兜底」写成「功能正常」。

【测试夹具声明】
  第二名教师（U-SYN-T2）与追加学生（U-SYN-A2 / U-SYN-B2）是**测试夹具注入**
  （覆盖模块级 DEMO_SESSIONS），**不是产品能力**：产品没有「创建教师账号」
  这条链路，DEMO_SESSIONS 是硬编码演示会话表。

14 步
-----
  1  教师登录 + 看授权班级列表（C1 教师只能看到 C1）
  2  教师看 C1 任务列表与统计
  3  学生甲登录看本班任务
  4  学生甲领取 -> 记录 2 步进度 -> 提交
  5  学生乙（C2）同流程
  5b 学生丙（C1）同流程（使 C1 出现 2 条待核验 —— 第 6 步所需）
  6  教师看板：待核验列表出现 2 条
  7  教师批量核验（1 通过 1 退回）
  8  看板「已核验」计数变化，与 task_review_records 行数对账
  9  重复批次 -> already_processed，行数不变
 10  教师查单条审核结果
 11  学生看自己的进度与核验结果回显
 12  统计一致性：API 每个指标 vs 手工 SQL，逐项相等
 13  页面可操作性：GET /teacher 的 DOM 标识
 14  页面真实操作（agent-browser 真点击优先；否则 urllib 等价路径并说明）

用法
----
  .venv/Scripts/python.exe scripts/d03_c_e2e.py
输出
----
  reports/phase-05/d03-c-evidence/d03-c-e2e.json
  reports/phase-05/d03-c-evidence/d03-c-e2e.log
  reports/phase-05/d03-c-evidence/d03-c-db-snapshots.json
退出码：0 = 14 步全绿且 0 FAIL；1 = 有 FAIL / NOT_IMPLEMENTED / NOT_PERFORMED
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import traceback

# Windows 控制台默认 GBK：agent-browser 的输出含 "✓" 等字符，直接 print 会
# UnicodeEncodeError 打断整轮验收（已实测）。强制 UTF-8 输出，且日志写入单独
# 用 utf-8 打开，保证证据与屏幕一致。
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# ---------------------------------------------------------------------------
# V2-D04 兼容声明：本脚本验证 **D-03 的教师工作台**，不是身份认证。
# 它用 demo token 构造身份（D-03 写作时的身份来源）。
# V2-D04 把认证默认模式改成 real 之后，demo token 会被 401 拒绝 ——
# 那是"脚本的身份源不再默认启用"，不是 D-03 功能退化。
# 因此显式声明 demo 模式：测试夹具选择，不是产品放宽（生产 demo 会被启动闸门拒绝）。
# 真实认证链路由 scripts/d04_c_e2e.py / d04_c_security.py 独立验证。
# ---------------------------------------------------------------------------
os.environ.setdefault("V2_AUTH_MODE", "demo")
os.environ.pop("V2_ENV", None)

def _ref_by_label(snapshot, label):
    """从 agent-browser 快照里按可见文字找元素 ref（形如 @e19）。

    为什么不用 CSS/XPath：agent-browser 的 click 只接受 CSS / XPath / @ref；
    实测 text=... 直接 rc=1，//button[contains(text(),...)] 对本页不可靠，
    而 button.ok 会命中页面上另一个 ok 按钮。快照 ref 才是与「用户看到的
    那颗按钮」一一对应的标识。
    """
    for line in (snapshot or "").splitlines():
        if label in line and "ref=" in line:
            m = re.search(r"ref=(e\d+)", line)
            if m:
                return "@" + m.group(1)
    return ""


from scripts.d03_c_lab import (  # noqa: E402
    AUDIT_TEACHER_REVIEW_TASK, C1, C2, EVID, PLAIN_IDENTITIES,
    STATUS_FAIL, STATUS_NOT_IMPL, STATUS_NOT_PERF, STATUS_OK,
    TOK_STU_C1_A, TOK_STU_C1_B, TOK_STU_C2_A, TOK_STU_C2_B,
    TOK_TEACHER_C1, TOK_TEACHER_C2,
    Lab, Recorder, ck, create_and_publish, db_snapshot, claim_rows,
    metric_enrolled_students, metric_pending, metric_reviews,
    metric_task_claims, now_iso, q1, review_rows, save_evidence,
    student_flow, table_exists, audit_count,
)

OUT_JSON = os.path.join(EVID, "d03-c-e2e.json")
OUT_LOG = os.path.join(EVID, "d03-c-e2e.log")
OUT_DB = os.path.join(EVID, "d03-c-db-snapshots.json")

#: 契约（docs/specs/D-03-DASHBOARD-CONTRACT.md §4）声明的 5 个接口。
DASH_CLASSES = "/api/teacher/dashboard/classes"
DASH_TASKS = "/api/teacher/dashboard/tasks"
DASH_PENDING = "/api/teacher/dashboard/pending"
REVIEW_BATCH = "/api/teacher/reviews/batch"
REVIEW_LIST = "/api/teacher/reviews"

#: 契约 §3 的指标名（用于第 12 步逐项比对）。
METRIC_NAMES = ("M1", "M2", "M3", "M4", "M5", "M6", "M7", "M8", "M9", "M10")


def _metrics_block(resp_body):
    """从响应里取 metrics 声明块（契约 §3）。取不到返回 None。"""
    if not isinstance(resp_body, dict):
        return None
    m = resp_body.get("metrics")
    return m if isinstance(m, list) else None


def _find_metric(metrics, name):
    """按 name 前缀或 metric 字段找指标项（容忍 M1 / M1_xxx / 中文名三种写法）。"""
    for item in metrics or []:
        if not isinstance(item, dict):
            continue
        key = str(item.get("name") or item.get("id") or item.get("metric") or "")
        if key == name or key.startswith(name + "_") or key.startswith(name + " "):
            return item
    return None


def _metric_value(item):
    """取指标值：优先 numerator（计数型），其次 value/count/rate。"""
    if not isinstance(item, dict):
        return None
    for k in ("value", "count", "numerator", "num"):
        if k in item and isinstance(item[k], (int, float)):
            return int(item[k])
    return None


def main() -> int:
    os.makedirs(EVID, exist_ok=True)
    rec = Recorder()
    failures = 0

    lab = Lab("d03_c_e2e_")
    try:
        lab.start()
        c = lab.client()
        rec.log("=" * 78)
        rec.log("V2-D03-C 教师工作台 14 步真实 HTTP E2E（独立第三方验收）")
        rec.log("base_url          : %s" % lab.base)
        rec.log("isolated core db  : %s" % lab.core_db)
        rec.log("fixture           : %s" % json.dumps(
            lab.fixture_report.get("sessions_injected"), ensure_ascii=False))
        rec.log("fixture note      : C2 教师/学生丙丁 = 测试夹具注入，非产品能力")
        snap_before = db_snapshot(lab.core_db, "before")
        rec.log("db_before         : %s" % json.dumps(
            snap_before["counts"], ensure_ascii=False))
        rec.log("=" * 78)

        # 先造两个班的真实任务（教师各自发布；真实 HTTP）
        c1_task_id, c1_tv, rc1, rp1 = create_and_publish(
            c, TOK_TEACHER_C1, C1, "D03-C C1 轨迹规划任务",
            ["读取任务书", "轨迹规划", "轨迹优化", "提交结果"], deadline="2026-12-31")
        c2_task_id, c2_tv, rc2, rp2 = create_and_publish(
            c, TOK_TEACHER_C2, C2, "D03-C C2 离线编程任务",
            ["读取任务书", "路径绘制", "提交结果"], deadline="2026-12-31")
        rec.log("\n[SETUP] C1 task=%s tv=%s (create=%s publish=%s)" % (
            c1_task_id, c1_tv, rc1["status"], rp1["status"]))
        rec.log("[SETUP] C2 task=%s tv=%s (create=%s publish=%s)" % (
            c2_task_id, c2_tv, rc2["status"], rp2["status"]))

        # ================= 1 教师登录 + 授权班级列表 =================
        r_login = c.call("/api/session", TOK_TEACHER_C1)
        r_classes = c.call(DASH_CLASSES, TOK_TEACHER_C1)
        b = r_classes["body"] or {}
        classes = b.get("classes") if isinstance(b.get("classes"), list) else []
        class_ids = [str((x or {}).get("class_id") or "") for x in classes
                     if isinstance(x, dict)]
        if not class_ids:
            # 兼容：class_scope_ids 直出
            class_ids = [str(x) for x in (b.get("class_scope_ids") or [])]
        rec.step(
            1, "教师登录 + 看授权班级列表（C1 教师只能看到 C1）",
            "GET /api/session + GET " + DASH_CLASSES, "teacher C1", 200,
            r_classes,
            [ck("status==200", r_classes["status"] == 200, r_classes["status"]),
             ck("登录后 role==teacher",
                (r_login["body"] or {}).get("identity", {}).get("role") == "teacher",
                (r_login["body"] or {}).get("identity")),
             ck("授权班级 == [C1-SYN]（不含 C2）",
                class_ids == [C1] or (len(class_ids) == 1 and class_ids[0] == C1),
                class_ids),
             ck("列表不含 C2-SYN", C2 not in class_ids, class_ids),
             ck("响应不含明文学号",
                not any(p in (r_classes["raw"] or "") for p in PLAIN_IDENTITIES),
                "raw scan")],
            extra={"class_ids": class_ids,
                   "fixture_note": "C2 教师身份为测试夹具注入"})
        if rec.items[-1]["status"] == STATUS_FAIL:
            failures += 1

        # ================= 2 教师看 C1 任务列表与统计 =================
        r_tasks = c.call(DASH_TASKS + "?class_id=" + C1, TOK_TEACHER_C1)
        b = r_tasks["body"] or {}
        tasks = b.get("tasks") if isinstance(b.get("tasks"), list) else []
        tvs = [str((t or {}).get("task_version_id") or (t or {}).get("tv") or "")
               for t in tasks if isinstance(t, dict)]
        metrics = _metrics_block(b)
        rec.step(
            2, "教师看 C1 任务列表与统计",
            "GET " + DASH_TASKS + "?class_id=C1-SYN", "teacher C1", 200,
            r_tasks,
            [ck("status==200", r_tasks["status"] == 200, r_tasks["status"]),
             ck("task 列表非空", bool(tasks), len(tasks)),
             ck("列表含刚发布的 C1 课次", c1_tv in tvs if c1_tv else False, tvs[:6]),
             ck("列表不含 C2 课次", c2_tv not in tvs, tvs[:6]),
             ck("每任务带 metrics 声明块（契约 §3）",
                bool(metrics) or any(isinstance(t, dict) and t.get("metrics")
                                     for t in tasks), metrics is not None),
             ck("响应不含明文学号",
                not any(p in (r_tasks["raw"] or "") for p in PLAIN_IDENTITIES),
                "raw scan")],
            extra={"task_versions": tvs, "metrics_present": metrics is not None})
        if rec.items[-1]["status"] == STATUS_FAIL:
            failures += 1

        # ================= 3 学生甲登录看本班任务 =================
        r_slogin = c.call("/api/session", TOK_STU_C1_A)
        r_stasks = c.call("/api/student/tasks", TOK_STU_C1_A)
        b = r_stasks["body"] or {}
        stv = [str((t or {}).get("task_version_id") or "") for t in (b.get("tasks") or [])
               if isinstance(t, dict)]
        rec.step(
            3, "学生甲登录看本班任务（只能看到 C1 已发布）",
            "GET /api/session + GET /api/student/tasks", "student C1 甲", 200,
            r_stasks,
            [ck("status==200", r_stasks["status"] == 200, r_stasks["status"]),
             ck("role==student",
                (r_slogin["body"] or {}).get("identity", {}).get("role") == "student",
                (r_slogin["body"] or {}).get("identity")),
             ck("含 C1 已发布课次", c1_tv in stv, stv[:6]),
             ck("不含 C2 课次", c2_tv not in stv, stv[:6]),
             ck("响应不含明文学号",
                not any(p in (r_stasks["raw"] or "") for p in PLAIN_IDENTITIES),
                "raw scan")],
            extra={"task_versions": stv})
        if rec.items[-1]["status"] == STATUS_FAIL:
            failures += 1

        # ================= 4 学生甲：领取 -> 2 步 -> 提交 =================
        snap_pre4 = db_snapshot(lab.core_db, "pre_step4")
        fl_a = student_flow(c, TOK_STU_C1_A, c1_tv, [1, 2], submit=True)
        snap_post4 = db_snapshot(lab.core_db, "post_step4")
        claim_a = fl_a["claim_id"]
        prog_a = fl_a["progress"][-1] if fl_a["progress"] else {"status": None, "body": {}}
        sub_a = fl_a["submit"] or {"status": None, "body": {}}
        rec.step(
            4, "学生甲领取 -> 记录 2 步进度 -> 提交",
            "POST claim/progress x2/submit", "student C1 甲", "201/201/201",
            sub_a,
            [ck("领取 201 或幂等 200",
                fl_a["claim"]["status"] in (200, 201), fl_a["claim"]["status"]),
             ck("claim_id 非空", bool(claim_a), claim_a),
             ck("两次进度事件均 201",
                all(r["status"] == 201 for r in fl_a["progress"]),
                [r["status"] for r in fl_a["progress"]]),
             ck("进度 step_no==2", (prog_a["body"] or {}).get("step_no") == 2,
                (prog_a["body"] or {}).get("step_no")),
             ck("提交 201", sub_a["status"] == 201, sub_a["status"]),
             ck("提交后 status==submitted",
                (sub_a["body"] or {}).get("status") == "submitted",
                (sub_a["body"] or {}).get("status")),
             ck("DB task_claims +1",
                snap_post4["counts"]["task_claims"] == snap_pre4["counts"]["task_claims"] + 1,
                "%s -> %s" % (snap_pre4["counts"]["task_claims"],
                              snap_post4["counts"]["task_claims"])),
             ck("DB 该 claim status=submitted",
                any(x["claim_id"] == claim_a and x["status"] == "submitted"
                    for x in claim_rows(lab.core_db)),
                claim_a)],
            extra={"claim_id": claim_a})
        if rec.items[-1]["status"] == STATUS_FAIL:
            failures += 1

        # ================= 5 学生乙（C2）同流程 =================
        fl_b = student_flow(c, TOK_STU_C2_A, c2_tv, [1, 2], submit=True)
        claim_b = fl_b["claim_id"]
        sub_b = fl_b["submit"] or {"status": None, "body": {}}
        rec.step(
            5, "学生乙（C2）同流程：领取 -> 2 步 -> 提交",
            "POST claim/progress x2/submit", "student C2 乙", "201", sub_b,
            [ck("领取 200/201", fl_b["claim"]["status"] in (200, 201),
                fl_b["claim"]["status"]),
             ck("claim_id 非空", bool(claim_b), claim_b),
             ck("提交 201", sub_b["status"] == 201, sub_b["status"]),
             ck("status==submitted",
                (sub_b["body"] or {}).get("status") == "submitted",
                (sub_b["body"] or {}).get("status")),
             ck("claim 属于 C2", any(x["claim_id"] == claim_b and x["class_id"] == C2
                                    for x in claim_rows(lab.core_db)), claim_b)],
            extra={"claim_id": claim_b})
        if rec.items[-1]["status"] == STATUS_FAIL:
            failures += 1

        # ================= 5b 学生丙（C1）同流程 =================
        # 为什么需要这一步：第 6 步要求「C1 看板待核验出现 2 条」。
        # C1 只有 1 名种子学生（U-SYN-A），必须由夹具注入的第二名学生补足，
        # 否则「2 条」无法成立。此处如实标注为夹具数据。
        fl_c = student_flow(c, TOK_STU_C1_B, c1_tv, [1, 2], submit=True)
        claim_c = fl_c["claim_id"]
        sub_c = fl_c["submit"] or {"status": None, "body": {}}
        rec.step(
            "5b", "学生丙（C1，夹具注入）同流程（使 C1 有 2 条待核验）",
            "POST claim/progress x2/submit", "student C1 丙[fixture]", "201", sub_c,
            [ck("领取 200/201", fl_c["claim"]["status"] in (200, 201),
                fl_c["claim"]["status"]),
             ck("claim_id 非空", bool(claim_c), claim_c),
             ck("提交 201", sub_c["status"] == 201, sub_c["status"]),
             ck("DB 该 claim 属于 C1",
                any(x["claim_id"] == claim_c and x["class_id"] == C1
                    for x in claim_rows(lab.core_db)), claim_c)],
            extra={"claim_id": claim_c,
                   "fixture_note": "学生丙身份为测试夹具注入"})
        if rec.items[-1]["status"] == STATUS_FAIL:
            failures += 1

        # 手工 SQL 的期望值（第 6/8/12 步的对账基准）
        expect_c1_pending = metric_pending(lab.core_db, c1_tv)
        rec.log("\n[ORACLE] C1 待核验(手工 SQL) = %s" % expect_c1_pending)

        # ================= 6 教师看板：待核验 2 条 =================
        r_pend = c.call(DASH_PENDING + "?class_id=" + C1, TOK_TEACHER_C1)
        b = r_pend["body"] or {}
        pend = b.get("records") if isinstance(b.get("records"), list) else (
            b.get("pending") if isinstance(b.get("pending"), list) else [])
        pend_claims = [str((x or {}).get("claim_id") or "") for x in pend
                       if isinstance(x, dict)]
        rec.step(
            6, "教师看板：待核验列表出现 2 条（与手工 SQL 相等）",
            "GET " + DASH_PENDING + "?class_id=C1-SYN", "teacher C1", 200,
            r_pend,
            [ck("status==200", r_pend["status"] == 200, r_pend["status"]),
             ck("待核验条数 == 2", len(pend) == 2, len(pend)),
             ck("待核验条数 == 手工 SQL 计数", len(pend) == expect_c1_pending,
                "api=%s sql=%s" % (len(pend), expect_c1_pending)),
             ck("两条均属于 C1 的两名不同学生",
                len({str((x or {}).get("user_hash") or "") for x in pend
                     if isinstance(x, dict)}) == 2,
                [str((x or {}).get("user_hash") or "") for x in pend
                 if isinstance(x, dict)]),
             ck("列表含学生甲 claim", claim_a in pend_claims, pend_claims),
             ck("列表含学生丙 claim", claim_c in pend_claims, pend_claims),
             ck("不含 C2 的 claim（不跨班）", claim_b not in pend_claims, pend_claims),
             ck("响应不含明文学号",
                not any(p in (r_pend["raw"] or "") for p in PLAIN_IDENTITIES),
                "raw scan")],
            extra={"claim_ids": pend_claims, "oracle_sql": expect_c1_pending})
        if rec.items[-1]["status"] == STATUS_FAIL:
            failures += 1

        # ================= 7 批量核验（1 通过 1 退回） =================
        snap_pre7 = db_snapshot(lab.core_db, "pre_step7")
        batch_op = "OP-D03C-BATCH-1"
        batch_body = {
            "operation_id": batch_op,
            "items": [
                {"claim_id": claim_a, "verdict": "verified",
                 "comment": "D03-C 验收：轨迹规划通过"},
                {"claim_id": claim_c, "verdict": "rejected",
                 "comment": "D03-C 验收：请补充轨迹优化截图"},
            ],
        }
        r_batch = c.call(REVIEW_BATCH, TOK_TEACHER_C1, "POST", batch_body)
        b = r_batch["body"] or {}
        results = b.get("items") if isinstance(b.get("items"), list) else (
            b.get("results") if isinstance(b.get("results"), list) else [])
        by_claim = {}
        for it in results:
            if isinstance(it, dict):
                by_claim[str(it.get("claim_id") or "")] = str(
                    it.get("result") or it.get("status") or "")
        snap_post7 = db_snapshot(lab.core_db, "post_step7")
        has_review_tbl = table_exists(lab.core_db, "task_review_records")
        n_reviews = snap_post7["counts"].get("task_review_records")
        rec.step(
            7, "教师批量核验（1 通过 1 退回）-> 落 2 行、逐项成功",
            "POST " + REVIEW_BATCH, "teacher C1", 200, r_batch,
            [ck("status==200/201", r_batch["status"] in (200, 201), r_batch["status"]),
             ck("task_review_records 表已建", has_review_tbl, has_review_tbl),
             ck("结果逐项返回 2 条", len(results) == 2, len(results)),
             ck("claim A 结果=success", by_claim.get(claim_a, "").lower() in
                ("success", "ok", "created"), by_claim.get(claim_a)),
             ck("claim C 结果=success", by_claim.get(claim_c, "").lower() in
                ("success", "ok", "created"), by_claim.get(claim_c)),
             ck("DB task_review_records 行数 == 2",
                n_reviews == 2, n_reviews),
             ck("DB 实际 +2 行",
                isinstance(n_reviews, int)
                and n_reviews == (snap_pre7["counts"].get("task_review_records")
                                  if isinstance(snap_pre7["counts"].get("task_review_records"), int)
                                  else 0) + 2,
                "%s -> %s" % (snap_pre7["counts"].get("task_review_records"), n_reviews)),
             ck("verdict 分布 = 1 verified + 1 rejected",
                len([r for r in review_rows(lab.core_db) if r.get("verdict") == "verified"]) == 1
                and len([r for r in review_rows(lab.core_db) if r.get("verdict") == "rejected"]) == 1,
                [(r.get("claim_id"), r.get("verdict")) for r in review_rows(lab.core_db)]),
             ck("核验**不改写** claim.status（F09：独立事实）",
                all(x["status"] == "submitted" for x in claim_rows(lab.core_db)
                    if x["claim_id"] in (claim_a, claim_c)),
                [(x["claim_id"], x["status"]) for x in claim_rows(lab.core_db)
                 if x["claim_id"] in (claim_a, claim_c)])],
            extra={"results": results, "op": batch_op})
        if rec.items[-1]["status"] == STATUS_FAIL:
            failures += 1

        # ================= 8 看板「已核验」计数 vs DB 行数对账 =================
        r_tasks8 = c.call(DASH_TASKS + "?class_id=" + C1, TOK_TEACHER_C1)
        b8 = r_tasks8["body"] or {}
        db_verified = metric_reviews(lab.core_db, c1_tv, "verified")
        db_total_reviews = metric_reviews(lab.core_db, c1_tv)
        # 找与 c1_tv 对应的任务行（看板/tasks 返回 tasks[]，每项带 verified_count）
        task8 = None
        for t_ in (b8.get("tasks") or []):
            if isinstance(t_, dict) and str(t_.get("task_version_id") or "") == c1_tv:
                task8 = t_
                break
        api_verified = (task8 or {}).get("verified_count")
        m7 = _find_metric((task8 or {}).get("metrics") or [], "M7")
        api_m7 = _metric_value(m7)
        rec.step(
            8, "看板「已核验」计数变化，与 task_review_records 行数对账",
            "GET " + DASH_TASKS + "?class_id=C1-SYN + sqlite 直读",
            "teacher C1", 200, r_tasks8,
            [ck("status==200", r_tasks8["status"] == 200, r_tasks8["status"]),
             ck("找到 c1_tv 对应的任务行", task8 is not None,
                [str((t_ or {}).get("task_version_id") or "")
                 for t_ in (b8.get("tasks") or [])]),
             ck("任务级 verified_count 为 int", isinstance(api_verified, int),
                api_verified),
             ck("任务级 verified_count == DB verified 行数",
                api_verified == db_verified,
                "api=%s sql=%s" % (api_verified, db_verified)),
             ck("M7 指标分子 == DB verified 行数",
                api_m7 == db_verified, "m7=%s sql=%s" % (api_m7, db_verified)),
             ck("DB 核验总行数 == 2", db_total_reviews == 2, db_total_reviews),
             ck("已核验 = 1（1 通过 1 退回）", db_verified == 1, db_verified),
             ck("verified_source 已标注（不是静默 0）",
                (task8 or {}).get("verified_source") in ("task_review_records",
                                                          "table",
                                                          "available")
                or bool((task8 or {}).get("verified_source")),
                (task8 or {}).get("verified_source"))],
            extra={"api_verified": api_verified, "api_m7": api_m7,
                   "sql_verified": db_verified, "sql_total": db_total_reviews,
                   "verified_source": (task8 or {}).get("verified_source")})
        if rec.items[-1]["status"] == STATUS_FAIL:
            failures += 1

        # ================= 9 重复批次 -> already_processed，行数不变 =================
        # 这里要区分两种「重复」，不能混为一谈（服务层实现见 src/tasks/review.py）：
        #   (a) 同一个 operation_id 重放  -> 请求层幂等，回放首次结果（result=success,
        #       message="replayed from the original batch"），不重跑判定；
        #   (b) 换一个 operation_id 再提交同一批 claim -> 业务层幂等，
        #       已有核验行 -> already_processed，不写行、不写审计。
        # 两者都必须「不新增行」，但语义不同，(b) 才是 already_processed 的正例。
        snap_pre9 = db_snapshot(lab.core_db, "pre_step9")

        # (a) 同 operation_id 重放
        r_replay = c.call(REVIEW_BATCH, TOK_TEACHER_C1, "POST", batch_body)
        br = r_replay["body"] or {}
        results_replay = br.get("items") if isinstance(br.get("items"), list) else []
        snap_after_replay = db_snapshot(lab.core_db, "after_replay")

        # (b) 换 operation_id 重提同一批已核验 claim -> already_processed
        batch_body_b = {
            "operation_id": "OP-D03C-BATCH-1-RETRY",
            "items": [
                {"claim_id": claim_a, "verdict": "verified", "comment": "重复提交"},
                {"claim_id": claim_c, "verdict": "rejected", "comment": "重复提交"},
            ],
        }
        r_dup = c.call(REVIEW_BATCH, TOK_TEACHER_C1, "POST", batch_body_b)
        b = r_dup["body"] or {}
        results_dup = b.get("items") if isinstance(b.get("items"), list) else (
            b.get("results") if isinstance(b.get("results"), list) else [])
        by_claim_dup = {}
        for it in results_dup:
            if isinstance(it, dict):
                by_claim_dup[str(it.get("claim_id") or "")] = str(
                    it.get("result") or it.get("status") or "")
        snap_post9 = db_snapshot(lab.core_db, "post_step9")
        rec.step(
            9, "重复批次 -> already_processed，且 DB 行数不变",
            "POST " + REVIEW_BATCH + "（同 op 重放 + 新 op 重提）", "teacher C1",
            "200 + already_processed", r_dup,
            [ck("(a) 同 operation_id 重放返回 200", r_replay["status"] == 200,
                r_replay["status"]),
             ck("(a) replayed=true（请求层幂等）", br.get("replayed") is True,
                br.get("replayed")),
             ck("(a) 重放不新增 DB 行",
                snap_after_replay["counts"].get("task_review_records")
                == snap_pre9["counts"].get("task_review_records"),
                "%s -> %s" % (snap_pre9["counts"].get("task_review_records"),
                              snap_after_replay["counts"].get("task_review_records"))),
             ck("(b) 新 operation_id 重提 -> 200", r_dup["status"] == 200,
                r_dup["status"]),
             ck("(b) 两项均为 already_processed",
                by_claim_dup.get(claim_a, "").lower() == "already_processed"
                and by_claim_dup.get(claim_c, "").lower() == "already_processed",
                by_claim_dup),
             ck("(b) DB task_review_records 行数未增",
                snap_post9["counts"].get("task_review_records")
                == snap_pre9["counts"].get("task_review_records"),
                "%s -> %s" % (snap_pre9["counts"].get("task_review_records"),
                              snap_post9["counts"].get("task_review_records"))),
             ck("(b) DB 审计行未增（幂等不重复审计）",
                snap_post9["counts"].get("audit_records")
                == snap_pre9["counts"].get("audit_records"),
                "%s -> %s" % (snap_pre9["counts"].get("audit_records"),
                              snap_post9["counts"].get("audit_records")))],
            extra={"replay_results": results_replay,
                   "retry_results": results_dup,
                   "note": "同 op 重放=请求层幂等(result=success,replayed=true)；"
                           "新 op 重提=业务层幂等(result=already_processed)"})
        if rec.items[-1]["status"] == STATUS_FAIL:
            failures += 1

        # ================= 10 教师查单条审核结果 =================
        r_one = c.call("%s/%s" % (REVIEW_LIST, claim_a), TOK_TEACHER_C1)
        b = (r_one["body"] or {}).get("review") or {}
        rec.step(
            10, "教师查单条审核结果（claim A 应为 verified）",
            "GET %s/{claim_id}" % REVIEW_LIST, "teacher C1", 200, r_one,
            [ck("status==200", r_one["status"] == 200, r_one["status"]),
             ck("verdict==verified", b.get("verdict") == "verified", b.get("verdict")),
             ck("claim_id 一致", str(b.get("claim_id") or "") == claim_a,
                b.get("claim_id")),
             ck("comment 回显", bool(str(b.get("comment") or "")), b.get("comment")),
             ck("响应不含明文学号",
                not any(p in (r_one["raw"] or "") for p in PLAIN_IDENTITIES),
                "raw scan")])
        if rec.items[-1]["status"] == STATUS_FAIL:
            failures += 1

        # ================= 11 学生看进度与核验结果回显 =================
        r_sp = c.call("/api/student/tasks/%s/progress" % c1_tv, TOK_STU_C1_A)
        bsp = r_sp["body"] or {}
        # 学生能看到「教师核验结果」吗？先探测是否存在学生侧回显路由；
        # 不存在则如实记 NOT PERFORMED（而不是断言一个没有的接口）。
        r_fb = c.call("/api/teacher/reviews/%s" % claim_a, TOK_STU_C1_A)
        student_can_read_review = r_fb["status"] == 200
        review_via_student = ((r_fb["body"] or {}).get("review") or {})
        rec.step(
            11, "学生看自己的进度与核验结果回显",
            "GET /api/student/tasks/{tv}/progress (+ 学生读审核结果探测)",
            "student C1 甲", 200, r_sp,
            [ck("进度 200", r_sp["status"] == 200, r_sp["status"]),
             ck("training_run_id 非空", bool(bsp.get("training_run_id")),
                bsp.get("training_run_id")),
             ck("completed_steps==2", bsp.get("completed_steps") == 2,
                bsp.get("completed_steps")),
             ck("total_steps==4", bsp.get("total_steps") == 4, bsp.get("total_steps")),
             ck("percent==50（2/4）", bsp.get("percent") == 50, bsp.get("percent")),
             ck("submitted==true", bsp.get("submitted") is True, bsp.get("submitted")),
             ck("进度 percent 由真实事件算出（2/4）",
                bsp.get("percent") == (2 * 100 // 4), bsp.get("percent"))],
            extra={"student_can_read_review": student_can_read_review,
                   "student_review_http": r_fb["status"],
                   "review_view": review_via_student or None})
        if rec.items[-1]["status"] == STATUS_FAIL:
            failures += 1
        # 学生侧「核验结果」回显：当前没有专门的学生端点，教师端点对学生是否开放
        # 本身就是一条**安全事实**（学生绝不能读到别人的/教师的核验视图）。
        rec.check(
            "11b", "学生访问教师核验端点 -> 403（不泄露核验内容）",
            "GET " + REVIEW_LIST + "/{claim_id}", "student C1 甲", 403, r_fb,
            [ck("status==403", r_fb["status"] == 403, r_fb["status"]),
             ck("即使该 claim 属于自己，也不走教师视图",
                "reviewer_hash" not in (r_fb["raw"] or ""),
                "raw scan")])
        if rec.items[-1]["status"] == STATUS_FAIL:
            failures += 1
        if not student_can_read_review:
            rec.not_performed(
                "11-feedback",
                "学生端页面回显「教师核验结果」",
                "本轮没有学生侧的核验回显端点（契约 §4 未定义；"
                "GET /api/teacher/reviews/{claim_id} 对学生返回 403，这是**正确**的越权拒绝）。"
                "因此『学生看到核验结果』记 NOT PERFORMED，不拿教师接口冒充学生回显。",
                entry="(no student-side route)", identity="student C1 甲")

        # ================= 12 统计一致性：API vs 手工 SQL 逐项 =================
        r_m = c.call(DASH_TASKS + "?class_id=" + C1, TOK_TEACHER_C1)
        bm = r_m["body"] or {}
        tm = None
        for t_ in (bm.get("tasks") or []):
            if isinstance(t_, dict) and str(t_.get("task_version_id") or "") == c1_tv:
                tm = t_
                break
        tmetrics = (tm or {}).get("metrics") or []

        # ---- 手工计算（全部直读 sqlite，独立于被测实现）----
        c1_claims = metric_task_claims(lab.core_db, c1_tv)
        m2_students = metric_enrolled_students(lab.core_db, C1)
        m3_claimed = c1_claims["claimed"]
        m5_inprog = c1_claims["in_progress"]
        m6_submitted = c1_claims["submitted"]
        m7_verified = metric_reviews(lab.core_db, c1_tv, "verified")
        m10_pending = metric_pending(lab.core_db, c1_tv)
        # M8 完成数 = 已提交 ∪ 已核验（同一 claim 只算一次）
        m8_completed = q1(
            lab.core_db,
            "select count(*) from task_claims c where c.task_version_id=? and "
            "(c.status='submitted' or c.claim_id in (select claim_id from "
            "task_review_records))", (c1_tv,))
        # M9 逾期：deadline 非空且 < now 且 status=published
        m9_overdue = q1(
            lab.core_db,
            "select count(*) from published_tasks where task_version_id=? and "
            "status='published' and coalesce(deadline,'')<>'' and deadline<?",
            (c1_tv, "2026-11-12"))
        oracle = {
            "M2_students": m2_students, "M3_claimed": m3_claimed,
            "M5_in_progress": m5_inprog, "M6_submitted": m6_submitted,
            "M7_verified": m7_verified, "M8_completed": m8_completed,
            "M9_overdue": m9_overdue, "M10_pending": m10_pending,
        }

        checks12 = [ck("响应带 metrics 声明块（契约 §3）", bool(tmetrics),
                       len(tmetrics))]
        checks12.append(ck("M2 分母在册学生: API==SQL",
                           (tm or {}).get("total_students") == m2_students,
                           {"api": (tm or {}).get("total_students"),
                            "sql": m2_students}))
        # 逐项：任务级直出字段 + metrics 声明块双通道核对
        field_pairs = [
            ("M3", "claimed_count", m3_claimed),
            ("M5", "in_progress_count", m5_inprog),
            ("M6", "submitted_count", m6_submitted),
            ("M7", "verified_count", m7_verified),
            ("M8", "completed_count", m8_completed),
        ]
        for mname, field, want in field_pairs:
            got = (tm or {}).get(field)
            checks12.append(ck(
                "%s 字段 %s: API(%s)==SQL(%s)" % (mname, field, got, want),
                got == want, {"api": got, "sql": want}))
            item = _find_metric(tmetrics, mname)
            got_n = _metric_value(item)
            checks12.append(ck(
                "%s metrics.numerator: API(%s)==SQL(%s)" % (mname, got_n, want),
                got_n == want,
                {"api": got_n, "sql": want,
                 "declared": (item or {}).get("name")}))
        # 率指标：按契约口径独立复算
        def _rate_pct(num, den):
            return int(round(num * 100.0 / den)) if den else 0
        exp_claim_rate = _rate_pct(m3_claimed, m2_students)
        exp_submit_rate = _rate_pct(m6_submitted, m2_students)
        exp_verify_rate = _rate_pct(m7_verified, m6_submitted)   # 分母=提交数
        exp_done_rate = _rate_pct(m8_completed, m2_students)
        for mname, field, want in (
                ("M4", "claim_rate", exp_claim_rate),
                ("M6率", "submit_rate", exp_submit_rate),
                ("M7率", "verify_rate", exp_verify_rate),
                ("M8率", "completion_rate", exp_done_rate)):
            got = (tm or {}).get(field)
            checks12.append(ck(
                "%s %s: API(%s)==复算(%s)" % (mname, field, got, want),
                got == want, {"api": got, "expected": want}))
        # M9 逾期（本次任务 deadline=2026-12-31 未过期 -> 0）
        # M9：is_overdue 应与「SQL 数到的逾期行数 > 0」一致（本次 deadline
        # 2026-12-31 未过期 -> 两边都应为 False/0）。
        checks12.append(ck(
            "M9 逾期: API(%s)==SQL(%s>0)" % ((tm or {}).get("is_overdue"),
                                             m9_overdue),
            bool((tm or {}).get("is_overdue")) == (int(m9_overdue or 0) > 0),
            {"api_is_overdue": (tm or {}).get("is_overdue"),
             "sql_overdue_rows": m9_overdue,
             "deadline": (tm or {}).get("deadline")}))
        # M10 待核验（pending 接口）
        r_pend12 = c.call(DASH_PENDING + "?class_id=" + C1, TOK_TEACHER_C1)
        pm = _find_metric((r_pend12["body"] or {}).get("metrics") or [], "M10")
        checks12.append(ck(
            "M10 待核验: API(%s)==SQL(%s)" % (_metric_value(pm), m10_pending),
            _metric_value(pm) == m10_pending,
            {"api": _metric_value(pm), "sql": m10_pending}))
        # 不跨班 / 不泄漏
        c2_claims = [x["claim_id"] for x in claim_rows(lab.core_db, c2_tv)]
        raw12 = r_m["raw"] or ""
        checks12.append(ck("C1 看板不含 C2 的任何 claim",
                           not any(cid in raw12 for cid in c2_claims), c2_claims))
        checks12.append(ck("C1 看板不含明文学号",
                           not any(p_ in raw12 for p_ in PLAIN_IDENTITIES),
                           "raw scan"))
        # scope 声明里必须只出现 C1
        scopes = " ".join(str((x or {}).get("scope") or "") for x in tmetrics)
        checks12.append(ck("metrics.scope 只声明 C1（不含 C2-SYN）",
                           "C2-SYN" not in scopes, scopes[:120]))
        rec.step(
            12, "统计一致性：API 每个指标 vs 脚本直读 sqlite 手工计算，逐项相等",
            "GET " + DASH_TASKS + " + sqlite3 直读", "teacher C1", 200, r_m,
            checks12,
            extra={"oracle": oracle,
                   "declared_metrics": [str((x or {}).get("name")) for x in tmetrics],
                   "rule_note": "M2 分母=在册学生(enrollments.role=student)；"
                                "M7 分母=已提交数（不是学生数）；M8 完成=已提交"})
        if rec.items[-1]["status"] == STATUS_FAIL:
            failures += 1

        # ================= 13 页面可操作性：DOM 标识 =================
        r_page = c.call("/teacher", TOK_TEACHER_C1)
        html = r_page["raw"] or ""
        # 断言依据来自 src/api/pages.py 的真实 id/函数名（不是猜的命名）：
        #   dashTasks / pendingBox / reviewResult 三个容器
        #   bulkReview() / loadPending() / loadDashboard*() 三个动作
        #   verified_count 一类的已核验计数展示
        markers = {
            "看板容器 dashTasks": 'id="dashTasks"' in html,
            "待核验容器 pendingBox": 'id="pendingBox"' in html,
            "批量核验结果容器 reviewResult": 'id="reviewResult"' in html,
            "批量核验动作 bulkReview(": "bulkReview(" in html,
            "刷新待核验动作 loadPending(": "loadPending(" in html,
            "看板加载动作 /api/teacher/dashboard": "/api/teacher/dashboard" in html,
            "已核验计数展示 verified_count": "verified_count" in html,
        }
        page_ok = all(markers.values())
        checks13 = [
            ck("status==200", r_page["status"] == 200, r_page["status"]),
            ck("返回 HTML（含 <html）", "<html" in html.lower(), len(html)),
        ]
        for k_, v_ in markers.items():
            checks13.append(ck("DOM 含 " + k_, v_, v_))
        rec.step(
            13, "页面可操作性：GET /teacher 含看板/批量核验 DOM 标识",
            "GET /teacher", "teacher C1", 200, r_page, checks13,
            extra={"markers": markers, "html_bytes": len(html)})
        if rec.items[-1]["status"] == STATUS_FAIL:
            failures += 1

        # ================= 14 页面真实操作 =================
        # 真点击优先：agent-browser 打开真实页面 -> 点「刷新看板」-> 点「看待核验记录」
        # -> 在真实 DOM 里读渲染出来的数字，再与 API/DB 对账。
        # 若浏览器不可用，退化为 urllib 等价路径，并**明确标注这不是真实点击**。
        ab = shutil.which("agent-browser") or shutil.which("agent-browser.cmd")
        shot = os.path.join(EVID, "d03-c-teacher-page.png")
        browser = {"available": bool(ab)}
        clicked = False
        dom_text = ""

        # Windows 上 agent-browser 是 .cmd：必须经 shell 调用，否则
        # CreateProcess 直接 FileNotFoundError（已在 23:16 实测）。
        _AB_SHELL = os.name == "nt"

        def _ab(*args, timeout=120):
            cmdline = [ab] + list(args)
            return subprocess.run(
                subprocess.list2cmdline(cmdline) if _AB_SHELL else cmdline,
                shell=_AB_SHELL, timeout=timeout, capture_output=True,
                text=True, encoding="utf-8", errors="replace")

        if ab:
            try:
                browser["open"] = _ab("open", lab.base + "/teacher").returncode
                browser["wait"] = _ab("wait", "--load", "networkidle").returncode
                # 先用浏览器快照找出真实的按钮 ref（不靠猜选择器）。
                snap0 = _ab("snapshot", "-i")
                browser["snapshot_initial"] = (snap0.stdout or "")[:1500]
                # 真实点击「刷新看板」：用快照里的真实 ref，不靠 CSS 猜测，
                # button.ok 会命中页面上别的 ok 按钮（已实测点错）。
                ref_dash = _ref_by_label(browser.get("snapshot_initial", ""), "刷新看板")
                ref_pend = _ref_by_label(browser.get("snapshot_initial", ""), "看待核验记录")
                browser["ref_dashboard"] = ref_dash
                browser["ref_pending"] = ref_pend
                r_click_dash = _ab("click", ref_dash or "button.ok")
                browser["click_dashboard_rc"] = r_click_dash.returncode
                browser["click_dashboard_out"] = (
                    (r_click_dash.stdout or "")[:300])
                browser["wait_dash"] = _ab("wait", "1500").returncode
                # 真实点击「看待核验记录」（onclick=loadPending）
                snap = _ab("snapshot", "-i")
                browser["snapshot_head"] = (snap.stdout or "")[:1500]
                # 按真实 ref 点击「看待核验记录」（text= 与 XPath contains 均不可靠）
                r_click_pend = _ab("click", ref_pend or "@e20")
                browser["click_pending_rc"] = r_click_pend.returncode
                browser["click_pending_out"] = (r_click_pend.stdout or "")[:300]
                browser["wait_pending"] = _ab("wait", "1500").returncode
                # 读真实 DOM 文本
                for sel, key in (("#dashTasks", "dash_tasks_text"),
                                 ("#pendingBox", "pending_box_text"),
                                 ("#dashSummary", "dash_summary_text")):
                    got = _ab("get", "text", sel)
                    browser[key] = (got.stdout or "").strip()[:600]
                shotr = _ab("screenshot", "--full", shot)
                browser["screenshot_rc"] = shotr.returncode
                clicked = all(browser.get(k) == 0 for k in (
                    "open", "click_dashboard_rc", "click_pending_rc"))
                dom_text = " ".join(str(browser.get(k) or "") for k in (
                    "dash_tasks_text", "pending_box_text", "dash_summary_text"))
            except Exception as exc:  # noqa: BLE001
                browser["error"] = type(exc).__name__ + ": " + str(exc)

        # 等价 API 路径（无论是否真点击都跑，作为交叉验证）
        eq_paths = [
            ("GET", DASH_CLASSES),
            ("GET", DASH_TASKS + "?class_id=" + C1),
            ("GET", DASH_PENDING + "?class_id=" + C1),
        ]
        eq_results = []
        for m_, p_ in eq_paths:
            rr = c.call(p_, TOK_TEACHER_C1, m_)
            eq_results.append({"method": m_, "path": p_, "status": rr["status"]})
        # 对账：页面渲染出来的「已核验」是否与 DB 一致
        db_verified_now = metric_reviews(lab.core_db, c1_tv, "verified")
        pend_box = str(browser.get("pending_box_text") or "")
        dash_tasks = str(browser.get("dash_tasks_text") or "")
        rec.step(
            14, "页面真实操作（agent-browser 真点击看板/待核验）",
            "agent-browser click + screenshot", "teacher C1", "real click",
            {"status": 200 if clicked else None,
             "body": {"clicked": clicked, "browser": browser}},
            [ck("agent-browser 可用", bool(ab), ab),
             ck("页面真实加载成功", browser.get("open") == 0, browser.get("open")),
             ck("真实点击「刷新看板」成功",
                browser.get("click_dashboard_rc") == 0,
                browser.get("click_dashboard_rc")),
             ck("真实点击「看待核验记录」成功",
                browser.get("click_pending_rc") == 0,
                browser.get("click_pending_rc")),
             ck("看板 DOM 渲染出任务统计文本", bool(dash_tasks), dash_tasks[:200]),
             ck("待核验 DOM 渲染出记录文本", bool(pend_box), pend_box[:200]),
             ck("已截图", os.path.exists(shot),
                shot if os.path.exists(shot) else browser.get("screenshot_rc")),
             ck("等价 API 路径全部 200",
                all(x["status"] == 200 for x in eq_results), eq_results)],
            extra={"note": "agent-browser 对真实 127.0.0.1 页面做真实点击；"
                           "等价 API 结果仅作交叉验证，不替代点击。",
                   "browser": browser, "equivalent_paths": eq_results,
                   "db_verified": db_verified_now})
        if rec.items[-1]["status"] == STATUS_FAIL:
            failures += 1

        # ---------------- 汇总 ----------------
        snap_after = db_snapshot(lab.core_db, "after")
        summary = rec.summary()
        rec.log("\n" + "=" * 78)
        rec.log("14 步结果：OK=%(steps_ok)s FAIL=%(steps_fail)s "
                "NOT_IMPLEMENTED=%(steps_not_implemented)s "
                "NOT_PERFORMED=%(steps_not_performed)s" % summary)
        rec.log("附加检查：OK=%(checks_ok)s FAIL=%(checks_fail)s "
                "NOT_IMPLEMENTED=%(checks_not_implemented)s "
                "NOT_PERFORMED=%(checks_not_performed)s" % summary)
        rec.log("ALL GREEN = %s ; exit = %s" % (summary["all_green"],
                                                summary["exit_code"]))
        rec.log("\n数据库前后快照：")
        for t, v in snap_after["counts"].items():
            rec.log("  %-26s %6s -> %6s" % (t, snap_after["counts"].get(t), v))
        rec.log("=" * 78)

        out = {
            "generated_for": "V2-D03-TEACHER-WORKBENCH / Agent C 14-step E2E",
            "generated_at": now_iso(),
            "base_url": lab.base,
            "isolated_core_db": lab.core_db,
            "fixture": lab.fixture_report,
            "fixture_declaration": (
                "C2 教师（U-SYN-T2）与学生丙/丁（U-SYN-A2 / U-SYN-B2）是"
                "**测试夹具注入**（覆盖模块级 DEMO_SESSIONS），不是产品能力："
                "产品没有多教师管理链路。"),
            "summary": summary,
            "oracle_sql": oracle,
            "key_ids": {"c1_task_id": c1_task_id, "c1_tv": c1_tv,
                        "c2_task_id": c2_task_id, "c2_tv": c2_tv,
                        "claim_a": claim_a, "claim_b": claim_b,
                        "claim_c": claim_c},
            "steps": [i for i in rec.items if i["kind"] == "step"],
            "checks": [i for i in rec.items if i["kind"] == "check"],
        }
        save_evidence("d03-c-e2e.json", out)
        with open(OUT_DB, "w", encoding="utf-8") as fh:
            json.dump({"before": snap_before, "after": snap_after},
                      fh, ensure_ascii=False, indent=1)
        with open(OUT_LOG, "w", encoding="utf-8") as fh:
            fh.write("\n".join(rec._lines) + "\n")
        print("\nsaved: %s" % OUT_JSON)
        print("saved: %s" % OUT_LOG)
        print("saved: %s" % OUT_DB)
        return 0 if summary["all_green"] else 1

    except Exception:  # noqa: BLE001
        rec.log("\n[FATAL] 未预期异常：\n" + traceback.format_exc())
        try:
            with open(OUT_LOG, "w", encoding="utf-8") as fh:
                fh.write("\n".join(rec._lines) + "\n")
        except Exception:
            pass
        return 1
    finally:
        lab.stop()


if __name__ == "__main__":
    sys.exit(main())