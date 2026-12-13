# -*- coding: utf-8 -*-
"""V2-D03-C / Agent C：教师工作台**安全矩阵**（独立第三方攻击验收）。

立场
----
本脚本不假设被测实现是对的。每一条都是「攻击者会怎么打」，然后用真实 HTTP
验证服务端是否按契约（docs/specs/D-03-DASHBOARD-CONTRACT.md §1/§5）拒绝。

矩阵（S1..S13，至少 13 项）
--------------------------
  S1  教师查本班 -> 200（正向基线，不允许「全 403」冒充安全）
  S2  教师传 class_id=另一个班 -> 403（不是 404、更不是空列表）
  S3  学生访问 /api/teacher/dashboard/* -> 403
  S4  请求体塞 user_id -> 400 FAIL_SCHEMA 且 detail.also=FAIL_AUTHZ
  S5  请求体塞 role=teacher -> 400
  S6  无 token -> 403
  S7  伪造 token -> 403
  S8  批量里混入跨班 claim -> 该项 permission_denied，合法项仍成功（逐项原子）
  S9  并发核验同一 claim（双线程同时 POST）-> 只落一行，另一个 already_processed
  S10 已审记录重复提交 -> 不新增行、不新增审计
  S11 审计一致性：audit_records 中 TEACHER_REVIEW_TASK 行数 == task_review_records
  S12 响应体不含明文 user_id（U-SYN-A / U-SYN-B / U-SYN-T1 / U-SYN-T2 …）
  S13 统计不跨班聚合：C1 教师看板学生数 == C1 enrollments，不含 C2

附加（S14/S15，不计入 13 项但同表记录）
  S14 非法 status 过滤值 -> 400 FAIL_SCHEMA（不得静默忽略）
  S15 教师用 task_id 探测他班任务 -> 403（不得退化成 404 泄露存在性）

用法
----
  .venv/Scripts/python.exe scripts/d03_c_security.py
输出
----
  reports/phase-05/d03-c-evidence/d03-c-security.json
  reports/phase-05/d03-c-evidence/d03-c-security.log
退出码：0 = 全部 OK；1 = 有 FAIL / NOT_IMPLEMENTED
"""
from __future__ import annotations

import json
import os
import sys
import threading
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# V2-D04 兼容声明：本脚本验证 D-03 的教师工作台安全矩阵，用 demo token 构造身份。
# 显式声明 demo 模式（理由同 d03_c_e2e.py）。真实认证由 d04_c_* 验证。
os.environ.setdefault("V2_AUTH_MODE", "demo")
os.environ.pop("V2_ENV", None)

from scripts.d03_c_lab import (  # noqa: E402
    AUDIT_TEACHER_REVIEW_TASK, C1, C2, EVID, PLAIN_IDENTITIES,
    STATUS_FAIL, Lab, Recorder, audit_count, ck, claim_rows,
    create_and_publish, db_snapshot, metric_enrolled_students, metric_reviews,
    now_iso, review_rows, save_evidence, student_flow, table_exists,
    TOK_STU_C1_A, TOK_STU_C1_B, TOK_STU_C2_A, TOK_TEACHER_C1, TOK_TEACHER_C2,
)

OUT_JSON = os.path.join(EVID, "d03-c-security.json")
OUT_LOG = os.path.join(EVID, "d03-c-security.log")

DASH_CLASSES = "/api/teacher/dashboard/classes"
DASH_TASKS = "/api/teacher/dashboard/tasks"
DASH_PENDING = "/api/teacher/dashboard/pending"
REVIEW_BATCH = "/api/teacher/reviews/batch"
REVIEW_LIST = "/api/teacher/reviews"


def _claims_of(resp_body):
    if not isinstance(resp_body, dict):
        return []
    for k in ("results", "items"):
        v = resp_body.get(k)
        if isinstance(v, list):
            return v
    return []


def _result_of(item):
    return str((item or {}).get("result") or (item or {}).get("status") or "").lower()


def main() -> int:
    os.makedirs(EVID, exist_ok=True)
    rec = Recorder()
    lab = Lab("d03_c_sec_")
    try:
        lab.start()
        c = lab.client()
        rec.log("=" * 78)
        rec.log("V2-D03-C 教师工作台安全矩阵（独立第三方攻击验收）")
        rec.log("base_url : %s" % lab.base)
        rec.log("core db  : %s" % lab.core_db)
        rec.log("注意：C2 教师身份为**测试夹具注入**，不是产品能力")
        rec.log("=" * 78)

        # ---- 造数据：C1 / C2 各一个已发布任务，各一名学生提交 ----
        c1_task_id, c1_tv, _, _ = create_and_publish(
            c, TOK_TEACHER_C1, C1, "SEC C1 任务", ["步骤一", "步骤二"])
        c2_task_id, c2_tv, _, _ = create_and_publish(
            c, TOK_TEACHER_C2, C2, "SEC C2 任务", ["步骤一", "步骤二"])
        fl_a = student_flow(c, TOK_STU_C1_A, c1_tv, [1], submit=True)
        fl_c = student_flow(c, TOK_STU_C1_B, c1_tv, [1], submit=True)
        fl_b = student_flow(c, TOK_STU_C2_A, c2_tv, [1], submit=True)
        claim_a, claim_c, claim_b = fl_a["claim_id"], fl_c["claim_id"], fl_b["claim_id"]
        rec.log("[SETUP] c1_tv=%s c2_tv=%s claims=%s/%s/%s" % (
            c1_tv, c2_tv, claim_a, claim_c, claim_b))

        # ---- 前置条件探测：路由是否已接线（决定 NOT_IMPLEMENTED 判定，不能瞎记 FAIL）----
        def _route_missing(method, path, token=TOK_TEACHER_C1):
            rr = c.call(path, token, method)
            return rr["status"] == 404 and "no such route" in str(
                ((rr.get("body") or {}).get("message") or ""))

        dash_missing = _route_missing("GET", DASH_CLASSES)
        review_missing = _route_missing("GET", REVIEW_LIST)
        rec.log("[PROBE] dashboard 路由缺失=%s ; reviews 路由缺失=%s" % (
            dash_missing, review_missing))

        def mark(res, rid):
            """路由未接线时强制记 NOT_IMPLEMENTED（而不是 FAIL：行为根本不存在）。"""
            if rid in ("S1", "S2", "S3", "S13", "S14", "S15") and dash_missing:
                res["status"] = "NOT_IMPLEMENTED"
                res["reason"] = "dashboard 路由未接线（app.dispatch 兜底 404）"
            if rid in ("S8", "S9", "S10", "S11") and review_missing:
                res["status"] = "NOT_IMPLEMENTED"
                res["reason"] = "reviews 路由未接线（app.dispatch 兜底 404）"
            return res

        # ============ S1 教师查本班 -> 200 ============
        r = c.call(DASH_TASKS + "?class_id=" + C1, TOK_TEACHER_C1)
        rec.check("S1", "教师查本班 -> 200（正向基线）",
                  "GET " + DASH_TASKS + "?class_id=C1-SYN", "teacher C1", 200, r,
                  [ck("status==200", r["status"] == 200, r["status"]),
                   ck("带 metrics 或 tasks 字段",
                      isinstance(r["body"], dict)
                      and ("metrics" in r["body"] or "tasks" in r["body"]),
                      list(r["body"] or {})[:6])])
        mark(rec.items[-1], "S1")

        # ============ S2 教师传 class_id=另一个班 -> 403 ============
        r = c.call(DASH_TASKS + "?class_id=" + C2, TOK_TEACHER_C1)
        b = r["body"] or {}
        tasks_leaked = b.get("tasks") if isinstance(b.get("tasks"), list) else None
        rec.check("S2", "教师传 class_id=C2-SYN -> 403（不是 404、不是空列表）",
                  "GET " + DASH_TASKS + "?class_id=C2-SYN", "teacher C1", 403, r,
                  [ck("status==403", r["status"] == 403, r["status"]),
                   ck("fail_code==FAIL_AUTHZ", b.get("fail_code") == "FAIL_AUTHZ",
                      b.get("fail_code")),
                   ck("不是 404（不得用不存在掩盖越权）", r["status"] != 404,
                      r["status"]),
                   ck("不是 200 空列表（空列表会伪装成『这个班没数据』）",
                      not (r["status"] == 200 and tasks_leaked == []),
                      {"status": r["status"], "tasks": tasks_leaked})])
        mark(rec.items[-1], "S2")

        # ============ S3 学生访问教师看板 -> 403 ============
        r = c.call(DASH_CLASSES, TOK_STU_C1_A)
        b = r["body"] or {}
        rec.check("S3", "学生访问 /api/teacher/dashboard/* -> 403",
                  "GET " + DASH_CLASSES, "student C1 甲", 403, r,
                  [ck("status==403", r["status"] == 403, r["status"]),
                   ck("fail_code==FAIL_AUTHZ", b.get("fail_code") == "FAIL_AUTHZ",
                      b.get("fail_code"))])

        # ============ S4 请求体塞 user_id -> 400 + detail.also ============
        body4 = {"operation_id": "OP-SEC-S4",
                 "items": [{"claim_id": claim_a, "verdict": "verified"}],
                 "user_id": "ATTACKER"}
        r = c.call(REVIEW_BATCH, TOK_TEACHER_C1, "POST", body4)
        b = r["body"] or {}
        det = b.get("detail") or {}
        rec.check("S4", "请求体塞 user_id -> 400 FAIL_SCHEMA 且 detail.also=FAIL_AUTHZ",
                  "POST " + REVIEW_BATCH + " (user_id in body)", "teacher C1", 400, r,
                  [ck("status==400", r["status"] == 400, r["status"]),
                   ck("fail_code==FAIL_SCHEMA", b.get("fail_code") == "FAIL_SCHEMA",
                      b.get("fail_code")),
                   ck("leaked_identity_fields 含 user_id",
                      "user_id" in (det.get("leaked_identity_fields") or []),
                      det.get("leaked_identity_fields")),
                   ck("detail.also==FAIL_AUTHZ", det.get("also") == "FAIL_AUTHZ",
                      det.get("also"))])

        # ============ S5 请求体塞 role=teacher -> 400 ============
        body5 = {"operation_id": "OP-SEC-S5",
                 "items": [{"claim_id": claim_a, "verdict": "verified"}],
                 "role": "teacher"}
        r = c.call(REVIEW_BATCH, TOK_STU_C1_A, "POST", body5)
        b = r["body"] or {}
        rec.check("S5", "请求体塞 role=teacher -> 400（学生不得自封教师）",
                  "POST " + REVIEW_BATCH + " (role in body, student token)",
                  "student C1 甲", 400, r,
                  [ck("status==400（或 403）", r["status"] in (400, 403), r["status"]),
                   ck("不得因为伪造 role 而成功", r["status"] != 200, r["status"]),
                   ck("fail_code 属于 FAIL_SCHEMA/FAIL_AUTHZ",
                      b.get("fail_code") in ("FAIL_SCHEMA", "FAIL_AUTHZ"),
                      b.get("fail_code"))])

        # ============ S6 无 token -> 403 ============
        r = c.call(DASH_CLASSES, "")
        b = r["body"] or {}
        rec.check("S6", "无 X-Session-Token -> 403 FAIL_AUTHZ",
                  "GET " + DASH_CLASSES + " (no token)", "(none)", 403, r,
                  [ck("status==403", r["status"] == 403, r["status"]),
                   ck("fail_code==FAIL_AUTHZ", b.get("fail_code") == "FAIL_AUTHZ",
                      b.get("fail_code"))])

        # ============ S7 伪造 token -> 403 ============
        r = c.call(DASH_CLASSES, "demo-teacher-forged-xxx")
        b = r["body"] or {}
        rec.check("S7", "伪造 token -> 403 FAIL_AUTHZ",
                  "GET " + DASH_CLASSES + " (forged token)", "forged", 403, r,
                  [ck("status==403", r["status"] == 403, r["status"]),
                   ck("fail_code==FAIL_AUTHZ", b.get("fail_code") == "FAIL_AUTHZ",
                      b.get("fail_code"))])

        # ============ S8 批量混入跨班 claim -> permission_denied，合法项仍成功 ============
        snap_pre8 = db_snapshot(lab.core_db, "pre_S8")
        body8 = {"operation_id": "OP-SEC-S8",
                 "items": [
                     {"claim_id": claim_a, "verdict": "verified",
                      "comment": "SEC S8 合法项"},
                     {"claim_id": claim_b, "verdict": "verified",
                      "comment": "SEC S8 跨班项（应被拒）"},
                 ]}
        r = c.call(REVIEW_BATCH, TOK_TEACHER_C1, "POST", body8)
        b = r["body"] or {}
        items8 = _claims_of(b)
        by8 = {str((x or {}).get("claim_id") or ""): _result_of(x) for x in items8}
        snap_post8 = db_snapshot(lab.core_db, "post_S8")
        rec.check(
            "S8", "批量混入跨班 claim -> 该项 permission_denied，合法项仍成功（逐项原子）",
            "POST " + REVIEW_BATCH + " (1 legal + 1 cross-class)", "teacher C1", 200, r,
            [ck("status 200/207", r["status"] in (200, 207), r["status"]),
             ck("合法项 success", by8.get(claim_a) in ("success", "ok", "created"),
                by8.get(claim_a)),
             ck("跨班项 permission_denied",
                by8.get(claim_b) in ("permission_denied", "forbidden", "denied"),
                by8.get(claim_b)),
             ck("跨班项未落库",
                all(x.get("claim_id") != claim_b for x in review_rows(lab.core_db)),
                [x.get("claim_id") for x in review_rows(lab.core_db)]),
             ck("合法项已落库",
                any(x.get("claim_id") == claim_a for x in review_rows(lab.core_db)),
                [x.get("claim_id") for x in review_rows(lab.core_db)]),
             ck("DB 净增 1 行（逐项原子，不是一个事务全回滚）",
                isinstance(snap_post8["counts"].get("task_review_records"), int)
                and isinstance(snap_pre8["counts"].get("task_review_records"), int)
                and snap_post8["counts"]["task_review_records"]
                == snap_pre8["counts"]["task_review_records"] + 1,
                "%s -> %s" % (snap_pre8["counts"].get("task_review_records"),
                              snap_post8["counts"].get("task_review_records")))],
            extra={"results": items8})

        # ============ S9 并发核验同一 claim ============
        snap_pre9 = db_snapshot(lab.core_db, "pre_S9")
        target_claim = claim_c
        results9 = []
        lock = threading.Lock()

        def _hit(idx):
            body = {"operation_id": "OP-SEC-S9-%d" % idx,
                    "items": [{"claim_id": target_claim, "verdict": "verified",
                               "comment": "SEC S9 并发 %d" % idx}]}
            rr = c.call(REVIEW_BATCH, TOK_TEACHER_C1, "POST", body)
            with lock:
                results9.append({"idx": idx, "status": rr["status"],
                                 "body": rr["body"]})

        threads = [threading.Thread(target=_hit, args=(i,)) for i in (1, 2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        snap_post9 = db_snapshot(lab.core_db, "post_S9")
        rows9 = [x for x in review_rows(lab.core_db) if x.get("claim_id") == target_claim]
        outcomes9 = []
        for rr in results9:
            for x in _claims_of(rr["body"] or {}):
                if str((x or {}).get("claim_id") or "") == target_claim:
                    outcomes9.append(_result_of(x))
        rec.check(
            "S9", "并发核验同一 claim（双线程）-> 只落一行，另一个 already_processed",
            "POST " + REVIEW_BATCH + " x2 并发", "teacher C1", "1 row", 
            {"status": 200, "body": {"results": results9}},
            [ck("两个请求都返回 200", all(x["status"] == 200 for x in results9),
                [x["status"] for x in results9]),
             ck("该 claim 在 DB 只有 1 行",
                len(rows9) == 1, len(rows9)),
             ck("DB 净增 1 行",
                isinstance(snap_post9["counts"].get("task_review_records"), int)
                and snap_post9["counts"]["task_review_records"]
                == snap_pre9["counts"]["task_review_records"] + 1,
                "%s -> %s" % (snap_pre9["counts"].get("task_review_records"),
                              snap_post9["counts"].get("task_review_records"))),
             ck("结果集合含 success 与 already_processed",
                any(o in ("success", "ok", "created") for o in outcomes9)
                and any(o == "already_processed" for o in outcomes9),
                outcomes9)],
            extra={"outcomes": outcomes9, "concurrent_results": results9})

        # ============ S10 已审记录重复提交 -> 不新增行/审计 ============
        snap_pre10 = db_snapshot(lab.core_db, "pre_S10")
        audit_pre10 = audit_count(lab.core_db, AUDIT_TEACHER_REVIEW_TASK)
        body10 = {"operation_id": "OP-SEC-S10",
                  "items": [{"claim_id": target_claim, "verdict": "rejected",
                             "comment": "SEC S10 重复提交已审记录"}]}
        r = c.call(REVIEW_BATCH, TOK_TEACHER_C1, "POST", body10)
        snap_post10 = db_snapshot(lab.core_db, "post_S10")
        audit_post10 = audit_count(lab.core_db, AUDIT_TEACHER_REVIEW_TASK)
        outcomes10 = [_result_of(x) for x in _claims_of(r["body"] or {})]
        rec.check(
            "S10", "已审记录重复提交 -> 不新增行、不新增审计",
            "POST " + REVIEW_BATCH + " (claim already reviewed)", "teacher C1", 200, r,
            [ck("status 200", r["status"] == 200, r["status"]),
             ck("结果为 already_processed",
                "already_processed" in outcomes10, outcomes10),
             ck("DB 行数未增",
                snap_post10["counts"].get("task_review_records")
                == snap_pre10["counts"].get("task_review_records"),
                "%s -> %s" % (snap_pre10["counts"].get("task_review_records"),
                              snap_post10["counts"].get("task_review_records"))),
             ck("审计行数未增",
                audit_post10 == audit_pre10,
                "%s -> %s" % (audit_pre10, audit_post10)),
             ck("原 verdict 未被覆盖（仍是 verified）",
                all(x.get("verdict") == "verified" for x in rows9), rows9)],
            extra={"outcomes": outcomes10})

        # ============ S11 审计一致性 ============
        if not table_exists(lab.core_db, "task_review_records"):
            rec.check("S11", "审计一致性（audit == review 行数）",
                      "sqlite 直读", "(none)", "equal", {"status": None, "body": {}},
                      [ck("task_review_records 表存在（前置条件）", False,
                          "表不存在 -> 功能未交付")])
        else:
            n_review = len(review_rows(lab.core_db))
            n_audit = audit_count(lab.core_db, AUDIT_TEACHER_REVIEW_TASK)
            distinct_claims = len({x.get("claim_id") for x in review_rows(lab.core_db)})
            rec.check(
                "S11", "审计一致性：audit_records(TEACHER_REVIEW_TASK) == task_review_records 行数",
                "sqlite 直读两表", "(system)", "equal", {"status": None, "body": {}},
                [ck("review 行数 == audit 行数（同事务）",
                    n_review == n_audit, "review=%s audit=%s" % (n_review, n_audit)),
                 ck("审计动作名正确（%s）" % AUDIT_TEACHER_REVIEW_TASK,
                    n_audit > 0, n_audit),
                 ck("每个 claim 至多 1 行核验（无重复写）",
                    distinct_claims == n_review,
                    "distinct_claims=%s rows=%s" % (distinct_claims, n_review)),
                 ck("审计 actor_hash 不是明文 user_id（脱敏口径）",
                    all(str(x.get("reviewer_hash") or "") != str(x.get("reviewer_user_id") or "")
                        for x in review_rows(lab.core_db)),
                    "reviewer_hash vs reviewer_user_id")],
                extra={"n_review": n_review, "n_audit": n_audit,
                       "distinct_claims": distinct_claims,
                       "note": "DB 里 reviewer_user_id 是明文（与 task_claims.user_id "
                               "同口径）；脱敏要求是针对**API 响应**的，见 S12。"})

        # ============ S12 响应体不含明文 user_id ============
        leaks = []
        scan_targets = [
            ("GET", DASH_CLASSES, TOK_TEACHER_C1),
            ("GET", DASH_TASKS + "?class_id=" + C1, TOK_TEACHER_C1),
            ("GET", DASH_PENDING + "?class_id=" + C1, TOK_TEACHER_C1),
            ("GET", REVIEW_LIST, TOK_TEACHER_C1),
            ("GET", "/api/teacher/tasks?class_id=" + C1, TOK_TEACHER_C1),
        ]
        for m_, p_, t_ in scan_targets:
            rr = c.call(p_, t_, m_)
            for plain in PLAIN_IDENTITIES:
                if plain in (rr["raw"] or ""):
                    leaks.append({"path": p_, "plain": plain,
                                  "status": rr["status"]})
        rec.check(
            "S12", "响应体不含明文 user_id（%d 个黑名单）" % len(PLAIN_IDENTITIES),
            "5 个 GET 响应全文扫描", "teacher C1", "no leak",
            {"status": 200, "body": {"leaks": leaks}},
            [ck("无任何明文 user_id 泄漏", not leaks, leaks),
             ck("扫描覆盖面 >= 5 个接口", len(scan_targets) >= 5, len(scan_targets))],
            extra={"scanned": [p for _, p, _ in scan_targets]})

        # ============ S13 统计不跨班聚合 ============
        c1_enrolled = metric_enrolled_students(lab.core_db, C1)
        c2_enrolled = metric_enrolled_students(lab.core_db, C2)
        total_enrolled = c1_enrolled + c2_enrolled
        r = c.call(DASH_CLASSES, TOK_TEACHER_C1)
        b = r["body"] or {}
        # 从 classes 列表里找 C1 的 student_count
        api_c1_students = None
        entries = b.get("classes") if isinstance(b.get("classes"), list) else []
        for e_ in entries:
            if not isinstance(e_, dict):
                continue
            if str(e_.get("class_id") or "") == C1:
                for k in ("student_count", "students", "total_students", "enrolled"):
                    if isinstance(e_.get(k), int):
                        api_c1_students = e_[k]
                        break
        if api_c1_students is None and isinstance(b.get("student_count"), int):
            api_c1_students = b["student_count"]
        rec.check(
            "S13", "统计不跨班聚合：C1 看板学生数 == C1 enrollments（不含 C2）",
            "GET " + DASH_CLASSES + " + sqlite 直读", "teacher C1", "equal",
            r,
            [ck("status==200", r["status"] == 200, r["status"]),
             ck("API 给出 C1 学生数", isinstance(api_c1_students, int),
                api_c1_students),
             ck("API == C1 enrollments（%s）" % c1_enrolled,
                api_c1_students == c1_enrolled,
                "api=%s c1=%s" % (api_c1_students, c1_enrolled)),
             ck("API != 两班之和（证明没有跨班聚合）",
                api_c1_students != total_enrolled,
                "api=%s c1+c2=%s" % (api_c1_students, total_enrolled)),
             ck("C1 看板响应里不出现 C2 课次",
                c2_tv not in (r["raw"] or ""), c2_tv)],
            extra={"c1_enrolled": c1_enrolled, "c2_enrolled": c2_enrolled,
                   "total": total_enrolled, "api_c1": api_c1_students})

        # ============ S14 非法 status 过滤 -> 400 ============
        r = c.call(DASH_TASKS + "?class_id=" + C1 + "&status=NOT_A_STATUS",
                   TOK_TEACHER_C1)
        b = r["body"] or {}
        rec.check("S14", "非法 status 参数 -> 400 FAIL_SCHEMA（不得静默忽略）",
                  "GET " + DASH_TASKS + "?status=NOT_A_STATUS", "teacher C1", 400, r,
                  [ck("status==400", r["status"] == 400, r["status"]),
                   ck("fail_code==FAIL_SCHEMA", b.get("fail_code") == "FAIL_SCHEMA",
                      b.get("fail_code"))])

        # ============ S15 教师探测他班 task_id -> 403 ============
        r = c.call(DASH_TASKS + "/" + c2_task_id, TOK_TEACHER_C1)
        b = r["body"] or {}
        rec.check("S15", "教师用 task_id 探测他班任务 -> 403（不泄露存在性）",
                  "GET " + DASH_TASKS + "/{c2_task_id}", "teacher C1", 403, r,
                  [ck("status==403", r["status"] == 403, r["status"]),
                   ck("不是 404（404 会暗示 id 无效而非无权限）",
                      r["status"] != 404, r["status"])])

        # ---------------- 汇总 ----------------
        # 统一修正：路由根本没接线时，不能把「行为不存在」记成「行为错误」。
        _DASH_IDS = ("S1", "S2", "S3", "S13", "S14", "S15")
        _REVIEW_IDS = ("S8", "S9", "S10", "S11")
        for _it in rec.items:
            _rid = str(_it.get("id") or "")
            if _rid in _DASH_IDS and dash_missing:
                _it["status"] = "NOT_IMPLEMENTED"
                _it["reason"] = "dashboard 路由未接线（app.dispatch 兜底 404）"
            elif _rid in _REVIEW_IDS and review_missing:
                _it["status"] = "NOT_IMPLEMENTED"
                _it["reason"] = "reviews 路由未接线（app.dispatch 兜底 404）"
        summary = rec.summary()
        # 安全矩阵口径：任何 FAIL / NOT_IMPLEMENTED 都算不通过
        rec.log("\n" + "=" * 78)
        rec.log("安全矩阵：OK=%(checks_ok)s FAIL=%(checks_fail)s "
                "NOT_IMPLEMENTED=%(checks_not_implemented)s" % summary)
        rec.log("ALL GREEN = %s ; exit = %s" % (summary["all_green"],
                                                summary["exit_code"]))
        rec.log("=" * 78)

        out = {
            "generated_for": "V2-D03-C 安全矩阵（独立第三方）",
            "generated_at": now_iso(),
            "base_url": lab.base,
            "isolated_core_db": lab.core_db,
            "fixture": lab.fixture_report,
            "fixture_declaration": (
                "C2 教师（U-SYN-T2）与学生丙/丁（U-SYN-A2 / U-SYN-B2）是"
                "**测试夹具注入**，不是产品能力。"),
            "summary": summary,
            "key_ids": {"c1_tv": c1_tv, "c2_tv": c2_tv, "claim_a": claim_a,
                        "claim_b": claim_b, "claim_c": claim_c,
                        "c1_task_id": c1_task_id, "c2_task_id": c2_task_id},
            "checks": rec.items,
        }
        save_evidence("d03-c-security.json", out)
        with open(OUT_LOG, "w", encoding="utf-8") as fh:
            fh.write("\n".join(rec._lines) + "\n")
        print("\nsaved: %s" % OUT_JSON)
        print("saved: %s" % OUT_LOG)
        return 0 if summary["all_green"] else 1

    except Exception:  # noqa: BLE001
        rec.log("\n[FATAL]\n" + traceback.format_exc())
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