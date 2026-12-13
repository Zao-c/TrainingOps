# -*- coding: utf-8 -*-
"""V2-D05 / Agent B: structured JSON logging + non-secret health snapshot.

Why this module exists
----------------------
The application (src/api/app.py) already emits a TRUTHFUL /api/health with
non-sensitive fields (db backends, auth mode, router mode, RAG source, vision
mode). This module is the OPS side:

  * one-line JSON events to stdout (container/CI friendly, no secrets),
  * a /api/health poller that checks the REAL endpoint (never a guessed label),
  * a compact monitoring summary (non-secret backend / revision / auth_mode),
  * explicit exit codes so a failed probe is never reported as success.

No password, token, DSN or key is ever logged. DSNs are reduced through
src.persistence.target.redact_dsn() before they can appear anywhere.
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

LOG_FORMAT = (os.environ.get("V2_LOG_FORMAT") or "json").strip().lower()
LOG_LEVEL = (os.environ.get("V2_LOG_LEVEL") or "INFO").strip().upper()
REVISION = os.environ.get("V2_REVISION") or "unknown"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def emit(event: str, level: str = "INFO", **fields: Any) -> None:
    """Emit ONE structured JSON line. Unknown fields are passed through as-is
    but the caller MUST only pass non-secret values (see redacted())."""
    row: Dict[str, Any] = {
        "ts": _now(),
        "level": level,
        "event": event,
        "service": "v2-api",
        "revision": REVISION,
    }
    row.update(fields)
    if LOG_FORMAT == "json":
        line = json.dumps(row, ensure_ascii=False, sort_keys=True, default=str)
    else:  # human-readable fallback, still no secrets
        line = "%s %-5s %-28s %s" % (
            row["ts"], level, event,
            " ".join("%s=%s" % (k, v) for k, v in fields.items()))
    print(line, file=sys.stdout, flush=True)


def redacted() -> Dict[str, Any]:
    """Non-secret target snapshot, safe for logs and monitoring."""
    try:
        from src.persistence import target as TGT
        return TGT.describe()
    except Exception as exc:  # defensive: never crash the monitor
        return {"error": type(exc).__name__}


#: 探针默认消费**就绪**接口而不是存活接口。
#:
#: TO-02 / PERF-01：/api/health 是存活 + 能力披露端点，它不检查数据库，
#: 所以"健康检查通过"曾经可以在核心库已挂的情况下依然成立。容器
#: HEALTHCHECK 与部署校验真正想知道的是"这个实例现在能不能接流量"，
#: 那是 /readyz 的语义：依赖不可用时它返回 503。
DEFAULT_READINESS_PATH = "/readyz"


def probe(base_url: str, timeout: float = 3.0,
          path: str = DEFAULT_READINESS_PATH) -> Dict[str, Any]:
    """GET the REAL readiness endpoint. Returns status + parsed body + latency.

    A connection error / non-200 / body without ok=true is a REAL failure:
    the caller must propagate a non-zero exit code, never soften it to a skip.
    A 503 from /readyz is a *successful probe of an unready instance*: the
    instance is reachable and truthfully says it cannot serve traffic yet.
    """
    if not path.startswith("/"):
        path = "/" + path
    url = base_url.rstrip("/") + path
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            body = json.loads(raw) if raw.strip().startswith(("{", "[")) else {"_raw": raw[:400]}
            ms = round((time.perf_counter() - t0) * 1000, 1)
            ok = resp.status == 200 and bool(body.get("ok") is True)
            return {"ok": ok, "http_status": resp.status, "latency_ms": ms,
                    "body": body, "error": None, "path": path}
    except urllib.error.HTTPError as exc:
        ms = round((time.perf_counter() - t0) * 1000, 1)
        # 503 必须把响应体读出来：不读就看不到到底是哪个依赖没就绪，
        # 运维只能看到一个裸的 "HTTPError"。仍然只解析 JSON，绝不复述
        # 服务端可能带出的敏感文本。
        body: Dict[str, Any] = {}
        try:
            raw = exc.read().decode("utf-8", "replace")
            if raw.strip().startswith(("{", "[")):
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    body = parsed
        except Exception:  # noqa: BLE001 - 诊断信息拿不到不能变成探针崩溃
            body = {}
        return {"ok": False, "http_status": exc.code, "latency_ms": ms,
                "body": body, "error": "HTTPError", "path": path}
    except Exception as exc:
        ms = round((time.perf_counter() - t0) * 1000, 1)
        return {"ok": False, "http_status": None, "latency_ms": ms,
                "body": {}, "error": type(exc).__name__ + ": " + str(exc)[:160],
                "path": path}


def monitoring_summary(base_url: str,
                      path: str = DEFAULT_READINESS_PATH) -> Dict[str, Any]:
    """Compact NON-SENSITIVE ops view: readiness / components / revision.

    Intentionally excludes: DSNs, tokens, password hashes, rate-limit numbers,
    key fingerprints, user identities. Consumes /readyz by default; the
    component map it reports is the non-secret status strings only.
    """
    h = probe(base_url, path=path)
    body = h["body"] or {}
    auth = body.get("auth") or {}
    persistence = body.get("persistence") or redacted()
    return {
        "revision": REVISION,
        "probe_path": h["path"],
        "health_ok": h["ok"],
        "http_status": h["http_status"],
        "latency_ms": h["latency_ms"],
        "auth_mode": auth.get("mode"),
        "is_real_authentication": auth.get("is_real_authentication"),
        "is_production": auth.get("is_production"),
        "db_backend": (persistence.get("core") or {}).get("backend"),
        "checkpoint_backend": (persistence.get("checkpoint") or {}).get("backend"),
        "rag_source": body.get("rag_source"),
        "rag_default": body.get("rag_default"),
        "router_mode": body.get("router_mode"),
        "vision": body.get("vision"),
        # TO-02：就绪报告里的组件状态（只有 ok/degraded/unavailable 三种
        # 字符串，不含异常 message，因此可以安全落日志）。
        "components": body.get("components") or {},
        "checks": body.get("checks") or {},
        "error": h["error"],
    }


def _parse_args(argv: List[str]) -> Tuple[str, str]:
    """极简参数解析：位置参数 base_url + 可选 --readiness-path。

    刻意不用 argparse 的默认错误行为：容器里探针参数写错时，我们希望
    拿到明确退出码，而不是一串 usage 文本被当成健康输出。
    """
    base = "http://127.0.0.1:8765"
    path = DEFAULT_READINESS_PATH
    rest: List[str] = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--readiness-path":
            if i + 1 >= len(argv):
                raise SystemExit("--readiness-path requires a value")
            path = argv[i + 1]
            i += 2
            continue
        if arg.startswith("--readiness-path="):
            path = arg.split("=", 1)[1]
            i += 1
            continue
        rest.append(arg)
        i += 1
    if rest:
        base = rest[0]
    return base, path


if __name__ == "__main__":
    # Standalone monitor:
    #   python scripts/d05_deploy_log.py [base_url] [--readiness-path /readyz]
    base_url, readiness_path = _parse_args(sys.argv[1:])
    summary = monitoring_summary(base_url, path=readiness_path)
    emit("readiness_probe", "INFO" if summary["health_ok"] else "ERROR",
         **summary)
    # 非零退出码是契约的一部分：503（依赖未就绪）/ 连不上 / 非 200 都算失败。
    sys.exit(0 if summary["health_ok"] else 1)
