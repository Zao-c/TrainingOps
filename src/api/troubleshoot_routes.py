# -*- coding: utf-8 -*-
"""T1 子任务 B：手册排障闭环的 **HTTP 接入层**。

这一层只做四件事：路由匹配、身份字段检查、把 body 解成业务入参、原样返回
状态机结果。**不含任何业务判定**——状态迁移全部在
`src.agent.troubleshoot_flow.TroubleshootFlow` 里，所以页面看到的行为与单测
断言的行为是同一份代码。

路由
----
    POST /api/troubleshoot/start    学生输入症状/报警码 -> 分步清单（带手册页码）
    POST /api/troubleshoot/from-image  上传 Base64 图片 -> 进入同一排障流程或引导重拍
    POST /api/troubleshoot/step     学生提交一步反馈 -> 确定性推进状态
    GET  /api/troubleshoot/state    读回会话（刷新/重连恢复现场）

关键纪律（与 T1-SHARED-CONTRACT §1/§3 一致）
--------------------------------------------
* 身份只能来自服务端注入的 ctx；body 里出现 IDENTITY_FIELDS 一律拒绝
  （先于任何业务处理，避免"先查了库再说非法"）。
* ContractError **原样抛出**，由 app.`_err` 统一映射状态码；这里绝不自己拼
  错误响应体，否则两套错误口径迟早分叉。
* 不归我管的路径一律返回 None，交回上层；不在 handler 里猜客户端意图。
"""
from __future__ import annotations

import os
from functools import cached_property
from typing import Any, Dict, Optional, Tuple

from src.contracts import ContractError, FailCode, IDENTITY_FIELDS, TrustedContext
from src.agent.troubleshoot_flow import DEFAULT_MAX_ATTEMPTS, TroubleshootFlow, step_receipt

#: 路径前缀。用前缀而不是精确匹配，才能同时容纳 /start、/step、/state。
_PREFIX = "/api/troubleshoot"

HTTP_OK = 200
HTTP_CREATED = 201

#: 环境变量名：升级阈值是部署期配置，不该硬编码进代码。
MAX_ATTEMPTS_ENV = "TROUBLESHOOT_MAX_ATTEMPTS"


def _resolve_max_attempts(explicit: Optional[int]) -> int:
    """显式参数 > 环境变量 > 默认值。

    环境变量非法时**直接拒绝启动**（抛 ContractError 而不是静默回落默认值）：
    阈值关系到"多久升级到教师"，静默纠正等于悄悄改了安全策略。
    """
    raw = explicit if explicit is not None else os.getenv(MAX_ATTEMPTS_ENV)
    if raw is None or raw == "":
        return DEFAULT_MAX_ATTEMPTS
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ContractError(FailCode.FAIL_SCHEMA,
                            MAX_ATTEMPTS_ENV + " 必须是正整数")
    if value < 1:
        raise ContractError(FailCode.FAIL_SCHEMA, MAX_ATTEMPTS_ENV + " 必须 >= 1")
    return value


class TroubleshootHandlers:
    """排障闭环的 HTTP 适配层。无状态，每次调用由状态机自己开新 session。"""

    def __init__(self, session_factory, max_attempts: Optional[int] = None,
                 retriever: Any = None, *, image_extractor: Any = None) -> None:
        self.Session = session_factory
        # app.py 的 _try_build_handler 只传 session_factory；阈值走环境变量，
        # 因此正式装配与测试可以用同一份构造逻辑，不必为测试另开分支。
        self.max_attempts = _resolve_max_attempts(max_attempts)
        self.flow = TroubleshootFlow(session_factory, retriever=retriever,
                                     max_attempts=self.max_attempts)
        self.image_extractor = image_extractor

    @staticmethod
    def image_request_limit(method: str, pathname: str) -> Optional[int]:
        if (method, pathname) != ("POST", _PREFIX + "/from-image"):
            return None
        from src.vision.troubleshoot_bridge import MAX_IMAGE_REQUEST_BYTES

        return MAX_IMAGE_REQUEST_BYTES

    @cached_property
    def image_bridge(self):
        from src.vision.troubleshoot_bridge import TroubleshootBridge

        return TroubleshootBridge(self.flow, extractor=self.image_extractor)

    # ------------------------------------------------------------------
    def dispatch(self, method: str, pathname: str, query: Dict[str, Any],
                 ctx: TrustedContext, body: Dict[str, Any]) -> Optional[Tuple[int, Any]]:
        if not str(pathname or "").startswith(_PREFIX):
            return None
        return self._inner(method, pathname, query or {}, ctx, body or {})

    # ------------------------------------------------------------------
    def _inner(self, method: str, pathname: str, query: Dict[str, Any],
               ctx: TrustedContext, body: Dict[str, Any]) -> Optional[Tuple[int, Any]]:
        # 身份字段检查必须在最前面：入参里出现身份字段本身就是要拒绝的意图，
        # 不该先跑一遍业务再报错。
        self._reject_identity(body)

        if (method, pathname) == ("POST", _PREFIX + "/from-image"):
            return HTTP_OK, self.image_bridge.from_image(ctx, body)

        rest = str(pathname or "")[len(_PREFIX):].strip("/")

        if rest == "start":
            if method != "POST":
                return None
            return HTTP_OK, self._start(ctx, body)
        if rest == "step":
            if method != "POST":
                return None
            return self._step(ctx, body)
        if rest == "state":
            if method != "GET":
                return None
            return HTTP_OK, self._state(ctx, query)
        # 空前缀或未知子路径：不归我管，交回上层 404，绝不返回"成功但空"。
        return None

    # ------------------------------------------------------------------
    def _start(self, ctx: TrustedContext, body: Dict[str, Any]):
        out = self.flow.start(
            ctx,
            class_id=_text(body, "class_id"),
            symptom=_text(body, "symptom"),
            alarm_code=_text_opt(body, "alarm_code"),
            task_version_id=_text_opt(body, "task_version_id"),
        )
        return {"ok": True, "max_attempts": self.max_attempts, **out}

    def _step(self, ctx: TrustedContext, body: Dict[str, Any]):
        submission = dict(
            class_id=_text(body, "class_id"),
            session_id=_text(body, "session_id"),
            step_index=_int(body, "step_index"),
            outcome=_text(body, "outcome"),
            note=_text_opt(body, "note"),
            operation_id=_text_opt(body, "operation_id"),
            manual_refs=_refs(body.get("manual_refs")),
        )
        out = self.flow.submit_step(ctx, **submission)
        receipt = step_receipt(out, submission)
        if receipt == "conflict":
            return 409, {"ok": False, "receipt": receipt, "idempotent_replay": False,
                         "detail": {"reason_code": "STEP_CONFLICT"}}
        return HTTP_OK, {"ok": True, "receipt": receipt, **out}

    def _state(self, ctx: TrustedContext, query: Dict[str, Any]):
        session_id = str(query.get("session_id") or "").strip()
        if not session_id:
            raise ContractError(FailCode.FAIL_SCHEMA, "session_id 必填")
        return {"ok": True, **self.flow.get_state(ctx, session_id)}

    # ------------------------------------------------------------------
    @staticmethod
    def _reject_identity(body: Dict[str, Any]) -> None:
        """body 里出现 IDENTITY_FIELDS -> 拒绝。

        与 `src.contracts.errors.assert_no_identity_fields` 同口径，但这里额外把
        FAIL_AUTHZ 也写进 detail：这两件事同时发生（越权意图 + schema 违规），
        审计时不该只看到其中一半。
        """
        if not isinstance(body, dict):
            raise ContractError(FailCode.FAIL_SCHEMA, "请求体必须是 JSON 对象")
        leaked = sorted(set(body) & set(IDENTITY_FIELDS))
        if leaked:
            raise ContractError(
                FailCode.FAIL_SCHEMA,
                "身份字段由服务端注入，不得出现在请求体中: " + ", ".join(leaked),
                detail={"leaked_identity_fields": leaked,
                        "also": FailCode.FAIL_AUTHZ.value},
            )


# ---------------------------------------------------------------------------
# 入参解包：缺失/类型不对一律 FAIL_SCHEMA，绝不猜默认值
# ---------------------------------------------------------------------------
def _text(body: Dict[str, Any], key: str) -> str:
    raw = body.get(key)
    if raw is None or str(raw).strip() == "":
        raise ContractError(FailCode.FAIL_SCHEMA, key + " 必填")
    return str(raw).strip()


def _text_opt(body: Dict[str, Any], key: str) -> str:
    raw = body.get(key)
    return "" if raw is None else str(raw).strip()


def _int(body: Dict[str, Any], key: str) -> int:
    raw = body.get(key)
    if raw is None:
        raise ContractError(FailCode.FAIL_SCHEMA, key + " 必填")
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise ContractError(FailCode.FAIL_SCHEMA, key + " 必须是整数")


def _refs(raw: Any):
    """manual_refs 允许省略；给了就必须是对象数组。

    这里只做形状校验，不校验页码真实性——页码是否可信由检索器负责，
    路由层替检索器"作证"会把两层职责混在一起。
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ContractError(FailCode.FAIL_SCHEMA, "manual_refs 必须是数组")
    out = []
    for item in raw:
        if not isinstance(item, dict):
            raise ContractError(FailCode.FAIL_SCHEMA, "manual_refs 元素必须是对象")
        out.append(dict(item))
    return out


__all__ = ["TroubleshootHandlers", "MAX_ATTEMPTS_ENV"]
