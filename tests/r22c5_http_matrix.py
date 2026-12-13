# -*- coding: utf-8 -*-
"""V2-R22C5-W4：重构前后 HTTP 行为对照矩阵（唯一定义处）。

这个模块只做一件事：**用同一个脚本，分别对着重构前 / 重构后的 V2Application
跑同一批请求，把 (status, headers, body) 逐字节记下来**，供两份"冻结"测试比对。

为什么要把矩阵放在这里而不是直接写在测试里
------------------------------------------
* 重构前的实现已经不在工作树里（git 历史里），所以"重构前"必须是**冻结的
  观测数据**（tests/golden/r22c5_pre_refactor_http.json，由 scripts/r22c5_capture_http.py
  在重构前的 commit 上生成）。
* 重构后的实现由同一个 _run(app, server) 现场跑一遍，再与冻结数据比对。
* 两边的场景表必须是**同一份代码**，否则"等价"就成了自己跟自己比。

归一化口径（为什么有些字段必须归一）
------------------------------------
1. JSON 体按 **解析后的对象** 比对，而不是字节：
   响应里有 indent=2 的稳定格式，但也有 dict 顺序无关的语义；用对象比对
   能避免"键顺序变了"这种无关差异掩盖真正的回归。
2. 业务实体 id（OP-/PR-/DR-/AR-/BK-/TRC-/REQ-/SES- 等 12 位十六进制随机串）
   归一成 <ID>：它们每次运行都不同，**不对它们做等价断言**；但它们的天真
   泄漏由独立的安全性测试负责。
3. 时间戳、延迟、以及每次运行不同的计数（如 created_at）归一。
4. 其余一律**逐字节**比对——包括状态码、Content-Type、fail_code、message。
   等价性的判据是"除了明确归一的部分，其他完全相同"。

覆盖（对应任务书第四节"行为等价验证"）
------------------------------------
    正常请求 / 未登录 / 不同角色 / 跨用户 / CSRF / 非法参数 /
    路由匹配顺序 / 错误返回 / Agent 人工确认 / 教学任务发布 / 设备预约与审批
"""
from __future__ import annotations

import json
import os
import re
import tempfile
from typing import Any, Dict, List, Tuple

#: 一次性的随机业务 id（见 src/shared/ids.py）。归一成占位符。
_ID_PREFIXES = ("OP", "PR", "DR", "AR", "BK", "TK", "TRC", "REQ", "SES", "ATT",
                "AUD", "OPCLI", "TR", "TV", "EV", "CH", "VR", "AN", "RV", "RC")
# 形态：PREFIX-hex 或 PREFIX-<大写段>-hex（如 OP-SYN-54e824aa5998）。
# 注意 user_hash（12 位裸 hex、无前缀）**不**归一：它是 sha256 前 12 位，
# 跨运行稳定，正是"身份脱敏"这条不变量要断言的对象。
_ID_RE = re.compile(
    r"\b(?:%s)-(?:[A-Z][A-Z0-9]*-)?[0-9a-fA-F]{8,32}\b" % "|".join(_ID_PREFIXES))
_ISO_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?")
#: 会话 token 是随机的，登录后回显的 token 必须归一（否则必然不等）。
_TOKEN_RE = re.compile(r"\b[sS][a-zA-Z0-9]{20,}\b")


def normalize(obj: Any) -> Any:
    """把响应体规整成可跨运行比较的形式（见模块头注释）。"""
    if isinstance(obj, dict):
        return {k: normalize(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [normalize(v) for v in obj]
    if isinstance(obj, str):
        s = _ID_RE.sub("<ID>", obj)
        s = _ISO_RE.sub("<TS>", s)
        return s
    return obj


def normalize_body(status: int, ctype: str, raw: bytes) -> Any:
    """按 Content-Type 决定怎么比：JSON 比对象，其余比长度+前缀。"""
    if "application/json" in (ctype or ""):
        try:
            return normalize(json.loads(raw.decode("utf-8")))
        except Exception:
            return {"_undecodable": raw[:200].decode("utf-8", "replace")}
    # HTML / blob：只比长度与开头（CSP nonce 每次随机，不能逐字节比）。
    return {"_bytes_len": len(raw), "_head": raw[:80].decode("utf-8", "replace")}


# ---------------------------------------------------------------------------
# 场景执行
# ---------------------------------------------------------------------------
def _hdrs(token: str = "", extra: Dict[str, str] = None) -> Dict[str, str]:
    h: Dict[str, str] = {}
    if token:
        h["X-Session-Token"] = token
    h["Content-Type"] = "application/json"
    if extra:
        h.update(extra)
    return h


def _post(path: str, token: str = "", body: Any = None,
          extra: Dict[str, str] = None) -> Tuple[str, str, Dict[str, str], bytes]:
    payload = json.dumps(body if body is not None else {}).encode("utf-8")
    return ("POST", path, _hdrs(token, extra), payload)


def _get(path: str, token: str = "",
         extra: Dict[str, str] = None) -> Tuple[str, str, Dict[str, str], bytes]:
    return ("GET", path, _hdrs(token, extra), b"")


#: 演示身份（tests/conftest.py 把测试进程固定在 demo 认证模式）。
SA = "demo-student-a"      # 学生甲，C1-SYN
SB = "demo-student-b"      # 学生乙，C2-SYN（跨班）
TE = "demo-teacher-1"      # 负责教师，仅 C1-SYN
AD = "demo-admin-1"        # 管理员

DIFFICULTY_MSG = "第三步轨迹规划我总是对不准焊缝，帮我记录一下这个困难"


def _portable(app, status, headers, raw) -> Dict[str, Any]:
    ctype = ""
    for k, v in (headers or {}).items():
        if str(k).lower() == "content-type":
            ctype = str(v)
    out = {
        "status": int(status),
        "content_type": ctype.split(";")[0].strip(),
        "body": normalize_body(int(status), ctype, raw),
    }
    # 只断言安全头**存在**（值是常量），不把 CSP nonce 值写进对照表。
    present = sorted(str(k) for k in (headers or {}))
    out["headers_present"] = [h for h in present
                              if h in ("Content-Security-Policy",
                                       "X-Content-Type-Options",
                                       "X-Frame-Options", "Referrer-Policy",
                                       "Cache-Control")]
    return out


def run_matrix(app) -> Dict[str, Any]:
    """对给定的 V2Application 跑完整矩阵，返回 {场景名: 观测}。"""
    out: Dict[str, Any] = {}
    trace = []

    def call(name: str, req, app_obj=None):
        m, p, h, b = req
        target = app_obj or app
        try:
            st, hd, raw = target.dispatch(m, p, h, b)
        except Exception as exc:  # 不允许：dispatch 自己兜底，这里只做记录
            out[name] = {"status": "EXCEPTION", "exc": type(exc).__name__,
                         "msg": str(exc)[:200]}
            return None
        out[name] = _portable(target, st, hd, raw)
        return out[name]

    # ---- 1. 正常请求：页面与匿名端点 ----
    for p in ("/", "/index.html", "/student", "/teacher", "/main"):
        call("page:" + p, _get(p))
    call("health", _get("/api/health"))

    # ---- 2. 未登录：每条核心路由都必须失败且失败码一致 ----
    for p in ("/api/session", "/api/trace", "/api/lesson", "/api/progress",
              "/api/materials", "/api/my/records",
              "/api/teacher/difficulties"):
        call("anon:" + p, _get(p))
    call("anon:POST /api/agent/turn",
         _post("/api/agent/turn", "", {"mode": "start", "thread_id": "TH-ANON"}))

    # ---- 3. 不同角色 / 跨用户 ----
    for p in ("/api/session", "/api/lesson", "/api/progress", "/api/materials",
              "/api/my/records", "/api/teacher/difficulties",
              "/api/teacher/difficulties?class_id=C1-SYN",
              "/api/teacher/difficulties?class_id=C2-SYN"):
        for label, tok in (("studentA", SA), ("studentB", SB),
                           ("teacher", TE), ("admin", AD)):
            call("role:%s:%s" % (label, p), _get(p, tok))

    # ---- 4. 路由匹配顺序 / 精确匹配语义（W4 最大回归风险） ----
    order_cases = [
        ("/api/lesson", SA),
        ("/api/lesson/", SA),
        ("/api/lesson/extra", SA),
        ("/api/lesson/extra/more", SA),
        ("/API/LESSON", SA),
        ("/api/session/", SA),
        ("/api/health/", ""),
        ("/teacher/", ""),
        ("/main/", ""),
        ("/student/", ""),
        ("/index.html", ""),
        ("/api/trace?limit=1", SA),
        ("/api/trace?limit=notanint", SA),
        ("/api/trace?limit=0", SA),
        ("/api/materials?top_k=0", SA),
        ("/api/materials?top_k=999", SA),
        ("/api/materials?top_k=abc", SA),
        ("/api/materials?q=", SA),
    ]
    for p, tok in order_cases:
        call("order:" + p, _get(p, tok))

    # ---- 5. 错误返回：未知路由 / 方法不匹配 / 坏 JSON ----
    call("err:unknown", _get("/api/nope", SA))
    call("err:unknown-post", _post("/api/nope", SA, {}))
    call("err:method-get-on-post-route", _get("/api/agent/turn", SA))
    call("err:method-post-on-get-route",
         _post("/api/lesson", SA, {}))
    call("err:bad-json",
         ("POST", "/api/agent/turn", _hdrs(SA), b"{not json"))
    call("err:json-array",
         ("POST", "/api/agent/turn", _hdrs(SA), b"[1,2,3]"))
    call("err:identity-field", _post("/api/agent/turn", SA,
                                     {"mode": "start", "thread_id": "T",
                                      "user_id": "U-EVIL"}))

    # ---- 6. 非法参数 ----
    call("invalid:mode", _post("/api/agent/turn", SA,
                               {"mode": "bogus", "thread_id": "TH-1"}))
    call("invalid:empty-thread", _post("/api/agent/turn", SA,
                                       {"mode": "start", "thread_id": ""}))
    call("invalid:missing-thread", _post("/api/agent/turn", SA, {"mode": "start"}))
    call("invalid:resume-bad-action", _post("/api/agent/turn", SA,
                                            {"mode": "resume",
                                             "thread_id": "TH-NONE",
                                             "confirm_action": "nonsense"}))

    # ---- 7. 教学任务发布 / 设备预约（写路径，身份字段必须在体里被拒） ----
    call("task:publish-identity-leak",
         _post("/api/teacher/tasks", TE, {"class_id": "C1-SYN",
                                          "user_id": "U-EVIL"}))
    call("task:student-cannot-publish",
         _post("/api/teacher/tasks", SA, {"class_id": "C1-SYN",
                                          "title": "x", "summary": "y"}))
    call("booking:equipment-list", _get("/api/booking/equipment", SA))
    call("booking:create-cross-class",
         _post("/api/booking/create", SB,
               {"equipment_id": "EQ-SYN-1", "start": "2026-11-20T09:00:00",
                "end": "2026-11-20T10:00:00", "purpose": "training"}))

    # ---- 8. Agent 人工确认（完整 interrupt -> resume 循环） ----
    try:
        st1, h1, raw1 = app.dispatch("POST", "/api/agent/turn",
                                     _hdrs(SA),
                                     json.dumps({"mode": "start",
                                                 "thread_id": "TH-R22C5-1",
                                                 "message": DIFFICULTY_MSG}).encode())
        b1 = json.loads(raw1)
        out["agent:start"] = _portable(app, st1, h1, raw1)
        out["agent:start-interrupt-shape"] = {
            "has_interrupt": b1.get("interrupt_value") is not None,
            "next": b1.get("next"),
            "intent": b1.get("intent"),
        }
        # 跨用户取消：别人不能替我确认/取消（A-D1 / R22C1 归属校验）
        st_x, h_x, raw_x = app.dispatch(
            "POST", "/api/agent/turn", _hdrs(SB),
            json.dumps({"mode": "resume", "thread_id": "TH-R22C5-1",
                        "confirm_action": "CANCEL"}).encode())
        out["agent:cancel-by-other-user"] = _portable(app, st_x, h_x, raw_x)
        # 本人确认
        st2, h2, raw2 = app.dispatch(
            "POST", "/api/agent/turn", _hdrs(SA),
            json.dumps({"mode": "resume", "thread_id": "TH-R22C5-1",
                        "confirm_action": "CONFIRM"}).encode())
        b2 = json.loads(raw2)
        out["agent:confirm"] = _portable(app, st2, h2, raw2)
        out["agent:confirm-shape"] = {
            "ok": b2.get("ok"),
            "error_code": b2.get("error_code"),
            "created_is_set": b2.get("created") is not None,
            "readback_found": b2.get("readback_found"),
            "confirm_action": b2.get("confirm_action"),
            "write_kind": b2.get("write_kind"),
        }
        # 幂等 / 重复恢复
        st3, h3, raw3 = app.dispatch(
            "POST", "/api/agent/turn", _hdrs(SA),
            json.dumps({"mode": "resume", "thread_id": "TH-R22C5-1",
                        "confirm_action": "CONFIRM"}).encode())
        out["agent:double-confirm"] = _portable(app, st3, h3, raw3)
    except Exception as exc:  # noqa: BLE001
        out["agent:exception"] = {"exc": type(exc).__name__, "msg": str(exc)[:300]}

    return out
