# -*- coding: utf-8 -*-
"""V2-D05 / Agent B: ONE-SHOT synthetic demo-data bootstrap (EXPLICIT OPT-IN).

SAFETY GATES (all must pass, checked HERE and in compose profile=demo):
  * V2_DEMO_DATA=1                 AND
  * V2_ALLOW_TEST_IDENTITY_SEED=1   AND
  * V2_ENV not in production/prod/live
  * V2_AUTH_MODE must NOT be 'real' with a production posture (we refuse).
Refusal is a HARD FAIL (exit 2) with a clear reason; it is never a silent skip
that a deployer could mistake for "seeded OK".

The one-shot service seeds demo identities, courses, courseware, tasks and
legacy demo facts, configures the PostgreSQL checkpointer, and verifies counts.

REAL teaching material is NEVER written here. If a real library is mounted it
must be READ-ONLY and authorised BEFORE deploy (d05_deploy_preflight.py).
"""
from __future__ import annotations

import os
import sys
import traceback
from typing import Dict

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from scripts import d05_deploy_log as OPS  # noqa: E402

PRODUCTION = ("production", "prod", "live")
DEMO_PASSWORD_NOTE = "Test-Passw0rd!2026 (synthetic, test-only, see src/auth/seed.py)"


def _flag(name: str) -> bool:
    return (os.environ.get(name) or "").strip() in ("1", "true", "yes")


def assert_gates() -> Dict[str, str]:
    """Fail closed. Returns the resolved (non-secret) gate snapshot."""
    env = (os.environ.get("V2_ENV") or "").strip().lower()
    mode = (os.environ.get("V2_AUTH_MODE") or "real").strip().lower()
    gates = {
        "V2_DEMO_DATA": str(_flag("V2_DEMO_DATA")),
        "V2_ALLOW_TEST_IDENTITY_SEED": str(_flag("V2_ALLOW_TEST_IDENTITY_SEED")),
        "V2_ENV": env or "(unset)",
        "V2_AUTH_MODE": mode,
    }
    if not _flag("V2_DEMO_DATA"):
        raise RuntimeError("REFUSED: V2_DEMO_DATA must be 1 (explicit operator opt-in)")
    if not _flag("V2_ALLOW_TEST_IDENTITY_SEED"):
        raise RuntimeError("REFUSED: V2_ALLOW_TEST_IDENTITY_SEED must be 1")
    if env in PRODUCTION:
        raise RuntimeError("REFUSED: production environment must never receive synthetic demo data")
    if mode == "real" and env in PRODUCTION:
        raise RuntimeError("REFUSED: production+real is a real deployment, not a demo")
    return gates


def seed_accounts() -> Dict[str, int]:
    """Create the synthetic product classroom and legacy demo facts."""
    from sqlalchemy import select, func
    from src.persistence import make_engine, make_session_factory, target as TGT
    from src.persistence.models import EnrollmentRow
    from src.auth.models import UserRow
    from scripts.seed_learning_demo import seed_learning_demo
    from src.persistence.seed import seed_synthetic_p01

    engine = make_engine(TGT.core_url(os.path.join(ROOT, "var", "v2.db")))
    sf = make_session_factory(engine)
    with sf() as s:
        before_enrolls = s.scalar(select(func.count()).select_from(EnrollmentRow))
        before_users = s.execute(select(func.count()).select_from(UserRow)).scalar_one()
        seed_synthetic_p01(s)
        s.commit()
    seed_learning_demo(sf)
    with sf() as s:
        users = s.execute(select(func.count()).select_from(UserRow)).scalar_one()
        enrolls = s.execute(select(func.count()).select_from(EnrollmentRow)).scalar_one()
    engine.dispose()
    return {"users": users, "enrollments": enrolls,
            "created_users": users - before_users,
            "created_enrollments": enrolls - before_enrolls,
            "users_before": before_users}


def setup_checkpointer() -> str:
    """Create PostgresSaver tables (checkpoint_*) ONCE; idempotent."""
    dsn = (os.environ.get("V2_PG_CKPT_DSN") or "").strip()
    if not dsn:
        raise RuntimeError("V2_PG_CKPT_DSN is required to run PostgresSaver.setup()")
    from src.agent.checkpointer import make_checkpointer
    # make_checkpointer returns a context manager; entering it calls setup().
    with make_checkpointer(dsn, setup=True) as _saver:
        pass
    # Report ONLY the backend label, never the DSN.
    return "postgresql (PostgresSaver.setup() completed)"


def main() -> int:
    try:
        gates = assert_gates()
        OPS.emit("demo_init_start", **gates, password_note=DEMO_PASSWORD_NOTE)
        accounts = seed_accounts()
        OPS.emit("demo_accounts_seeded", **accounts)
        ckpt = setup_checkpointer()
        OPS.emit("demo_checkpoint_ready", checkpoint=ckpt)
        OPS.emit("demo_init_done", status="success", disposable_only=True)
        return 0
    except RuntimeError as exc:
        OPS.emit("demo_init_refused", level="ERROR", detail=str(exc))
        # A deliberate refusal is a real, visible non-zero result.
        return 2
    except Exception as exc:
        OPS.emit("demo_init_failed", level="ERROR", error=type(exc).__name__,
                 detail=str(exc)[:300])
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
