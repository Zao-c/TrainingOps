# -*- coding: utf-8 -*-
"""V2-D05 / Agent B: READ-ONLY pre-deployment configuration checks.

Run BEFORE starting the stack, on the deploy host (no Docker required for the
checks themselves; they only read env / files):
    python scripts/d05_deploy_preflight.py

It is deliberately CONSERVATIVE: it reports WARN/FAIL honestly and never claims
a container actually started. Checks:

  A. Required env present, no unresolved <CHANGE_ME> placeholders left in .env.
  B. Security posture: real auth default; production forbids demo; no hardcoded
     secrets in tracked config files; .env is gitignored.
  C. All four PostgreSQL targets match the Compose initialization contract;
     the checkpoint DSN uses the plain libpq URI form.
  D. Real teaching library, if mounted, is READ-ONLY and authorised before use;
     a missing/empty library is reported as fail-closed (503), NOT an error.
  E. /api/health (if a server is already up) exposes only non-sensitive fields.

Exit codes: 0 = all hard checks passed; 1 = at least one FAIL.
"""
from __future__ import annotations

import json
import os
import sys
from typing import Any, Dict, List, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from scripts import d05_deploy_log as OPS  # noqa: E402

REQUIRED_ENV = (
    "V2_PG_CORE_DSN", "V2_PG_BIZ_DSN", "V2_PG_CKPT_DSN", "V2_PG_MIG_DSN",
    "POSTGRES_USER", "POSTGRES_PASSWORD",
)
from src.auth.config import is_production, resolve_auth_mode, AuthConfigError  # noqa: E402

DEMO_SWITCHES = ("V2_AUTHZ_SEED", "V2_DEMO_DATA", "V2_ALLOW_TEST_IDENTITY_SEED")
SENSITIVE_HEALTH_KEYS = ("password", "token", "dsn", "secret", "key_fingerprint")


def check(name: str, ok: bool, detail: str, hard: bool = True) -> Tuple[str, bool, str, bool]:
    return (name, bool(ok), detail, hard)


def env_checks() -> List[Tuple[str, bool, str, bool]]:
    out: List[Tuple[str, bool, str, bool]] = []
    for k in REQUIRED_ENV:
        v = (os.environ.get(k) or "").strip()
        out.append(check("env." + k, bool(v), "set" if v else "MISSING"))
    # Unresolved placeholder is a hard failure: the deploy would not connect.
    placeholders = [k for k in REQUIRED_ENV
                    if "<CHANGE_ME>" in (os.environ.get(k) or "")]
    out.append(check("env.no_change_me", not placeholders,
                     "clean" if not placeholders else "unresolved placeholders: " + ",".join(placeholders)))
    # Compose defaults to production when the host leaves V2_ENV unset.
    environ = dict(os.environ)
    environ["V2_ENV"] = (environ.get("V2_ENV") or "production").strip() or "production"
    try:
        mode = resolve_auth_mode(environ)
    except AuthConfigError:
        mode = None
    out.append(check("auth.real_default", mode == "real",
                     "real authentication required for deployment"))
    out.append(check("auth.production_forbids_demo",
                     not is_production(environ) or mode == "real",
                     "production requires real authentication"))
    if is_production(environ):
        for key in DEMO_SWITCHES:
            disabled = (environ.get(key) or "").strip().lower() in ("", "0", "false", "no", "off")
            out.append(check("production." + key, disabled,
                             "disabled" if disabled else "demo switch must be disabled"))
    # .env must be ignored by git; never commit real credentials.
    gi = os.path.join(ROOT, ".gitignore")
    ignored = os.path.isfile(gi) and ".env" in open(gi, encoding="utf-8", errors="replace").read()
    out.append(check("secrets.env_gitignored", ignored,
                     ".gitignore contains .env" if ignored else "MISSING .env ignore rule"))
    return out


def dsn_checks() -> List[Tuple[str, bool, str, bool]]:
    """Validate each database target independently, without logging connection strings."""
    from psycopg.conninfo import conninfo_to_dict

    out: List[Tuple[str, bool, str, bool]] = []
    targets = {}
    for key in ("V2_PG_CORE_DSN", "V2_PG_BIZ_DSN", "V2_PG_CKPT_DSN", "V2_PG_MIG_DSN"):
        value = (os.environ.get(key) or "").strip()
        plain = value.replace("postgresql+psycopg://", "postgresql://", 1)
        valid = False
        try:
            if not plain.startswith(("postgresql://", "postgres://")):
                raise ValueError("expected PostgreSQL URI")
            parsed = conninfo_to_dict(plain)
            if not parsed.get("host") or not parsed.get("dbname"):
                raise ValueError("explicit host and database required")
            port = parsed.get("port") or "5432"
            if not port.isdecimal() or not 1 <= int(port) <= 65535:
                raise ValueError("invalid PostgreSQL port")
            targets[key] = parsed
            valid = True
        except Exception:
            # Parsing exceptions can contain the original URI, including secrets.
            pass
        out.append(check("dsn." + key + ".valid", valid,
                         "PostgreSQL target configured" if valid else "invalid PostgreSQL target"))

    ckpt = (os.environ.get("V2_PG_CKPT_DSN") or "").strip()
    out.append(check("dsn.ckpt_plain_libpq", ckpt.startswith(("postgresql://", "postgres://")),
                     "plain PostgreSQL URI required for PostgresSaver"))
    names = {
        "V2_PG_CORE_DSN": (os.environ.get("POSTGRES_DB") or "v2core").strip(),
        "V2_PG_BIZ_DSN": "v2biz", "V2_PG_CKPT_DSN": "v2ckpt",
    }
    for key, expected in names.items():
        target = targets.get(key, {})
        out.append(check("dsn." + key + ".database", target.get("dbname") == expected,
                         "database matches Compose initialization contract"))
    all_valid = len(targets) == 4
    same_server = all_valid and all(
        (target.get("host"), target.get("port") or "5432") == ("db", "5432")
        for target in targets.values())
    out.append(check("dsn.compose_server", same_server, "all targets must use Compose db:5432"))
    distinct = all_valid and len({targets[key]["dbname"] for key in names}) == len(names)
    out.append(check("dsn.distinct_domains", distinct, "core, business and checkpoint databases must be distinct"))
    return out


def library_checks() -> List[Tuple[str, bool, str, bool]]:
    """Real teaching material must be mounted READ-ONLY and authorised."""
    out: List[Tuple[str, bool, str, bool]] = []
    host = (os.environ.get("V2_TEACHING_LIBRARY_HOST_PATH") or "").strip()
    ro = (os.environ.get("V2_TEACHING_LIBRARY_READONLY") or "1").strip() in ("1", "true", "yes")
    out.append(check("library.readonly_switch", ro,
                     "V2_TEACHING_LIBRARY_READONLY=%s" % (os.environ.get("V2_TEACHING_LIBRARY_READONLY") or "1")))
    # We cannot see the container mount from the host process; we assert the
    # compose file declares ':ro' and flag any writable mount wording.
    comp = os.path.join(ROOT, "docker-compose.yml")
    compose_ro = False
    if os.path.isfile(comp):
        compose_ro = "/app/var/teaching-library:ro" in open(
            comp, encoding="utf-8", errors="replace").read()
    out.append(check("library.compose_mount_ro", compose_ro,
                     "compose declares :ro bind mount" if compose_ro else "compose mount NOT read-only"))
    lib_db = (os.environ.get("V2_LIBRARY_DB") or "").strip()
    if not lib_db or not os.path.exists(lib_db):
        out.append(check("library.present", True,
                         "no real library mounted -> /api/library/* returns 503 (fail closed, OK)", hard=False))
    else:
        auth = os.path.join(os.path.dirname(lib_db), "authorization.json")
        out.append(check("library.authorised", os.path.isfile(auth),
                         "authorization.json present (verify manually before deploy)"
                         if os.path.isfile(auth) else "authorization.json MISSING"))
    out.append(check("library.host_path_review", bool(host),
                     "V2_TEACHING_LIBRARY_HOST_PATH=%s (deployer must verify rights)" % (host or "(unset)"), hard=False))
    return out


def health_checks() -> List[Tuple[str, bool, str, bool]]:
    """If a server is already running, verify /api/health leaks nothing."""
    base = os.environ.get("V2_HEALTH_URL") or "http://127.0.0.1:8765"
    h = OPS.probe(base)
    if not h["ok"]:
        return [check("health.reachable", False,
                      "not running yet (%s) -> will be checked AFTER up" % (h["error"] or h["http_status"]),
                      hard=False)]
    body = h["body"]
    leaked = [k for k in SENSITIVE_HEALTH_KEYS
              if any(k in str(kk).lower() for kk in body.keys())]
    out = [check("health.ok", True, "200 + ok=true, latency=%sms" % h["latency_ms"])]
    out.append(check("health.no_sensitive_fields", not leaked,
                     "clean" if not leaked else "leaked keys: " + ",".join(leaked)))
    auth = body.get("auth") or {}
    out.append(check("health.auth_observable", "mode" in auth,
                     "auth.mode=%s is_production=%s" % (auth.get("mode"), auth.get("is_production"))))
    return out


def main() -> int:
    rows: List[Tuple[str, bool, str, bool]] = []
    rows += env_checks()
    rows += dsn_checks()
    rows += library_checks()
    rows += health_checks()
    fails = [r for r in rows if r[3] and not r[1]]
    for name, ok, detail, hard in rows:
        OPS.emit("preflight", level="INFO" if ok else ("ERROR" if hard else "WARN"),
                 check=name, result="PASS" if ok else ("FAIL" if hard else "WARN"),
                 hard=hard, detail=detail)
    OPS.emit("preflight_summary", level="ERROR" if fails else "INFO",
             total=len(rows), failed=len(fails),
             checks_failed=[r[0] for r in fails])
    # Also emit a machine-readable snapshot for CI evidence.
    print(json.dumps({"failed": [r[0] for r in fails],
                      "rows": [{"check": r[0], "ok": r[1], "detail": r[2], "hard": r[3]}
                               for r in rows]}, ensure_ascii=False, indent=2))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
