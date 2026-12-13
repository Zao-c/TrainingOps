# -*- coding: utf-8 -*-
"""Agent A / V2-D05 item 5: REAL PostgreSQL backup/restore drill.

Creates a synthetic DB (users/teacher/students/tasks/progress/reviews/checkpoints),
dumps it with bundled pg_dump (custom format), restores into a BRAND-NEW isolated
UTF8 database with pg_restore, then verifies every table row count + content
fingerprints, re-login/authorization state, Alembic versions and checkpoint rows.
All commands and real exit codes are printed for the evidence log.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import d05_pg_env as E  # noqa: E402
from src.persistence import migrate as MIG, make_engine, make_session_factory  # noqa: E402
from src.contracts import CreateTaskInput, TaskStepInput, TrustedContext, Role  # noqa: E402
from src.tasks.publish import PublishService  # noqa: E402
from src.tasks.claim import ClaimService  # noqa: E402
from src.tasks.review import ReviewService, VERDICT_VERIFIED  # noqa: E402
from src.persistence.models import (  # noqa: E402
    AuditRecordRow, TaskClaimRow, TaskReviewRow, TrainingProgressEventRow,
)
from src.auth.service import AuthService  # noqa: E402
from src.auth.seed import seed_test_identities  # noqa: E402
from src.auth.models import UserRow  # noqa: E402
# pgserver 不再在模块级 import：它只是 Windows 本机演练时的「自带 bin 回退」，
# 生产/CI 上通常没有这个包，模块级强依赖会让脚本连 --help 都跑不起来。

SRC = "v2_d05_bak_src"
DST = "v2_d05_bak_dst"

#: 备份/恢复一致性清单：核心库 / 业务库 / 检查点库各自的代表性表。
#: 只登记「恢复后必须逐行一致」的表；新增关键表时补进来，演练会自动覆盖。
CONSISTENCY_CHECKLIST = {
    "core": ["users", "auth_sessions", "enrollments", "published_tasks",
             "task_claims", "training_progress_events",
             "task_review_records", "audit_records"],
    "business": ["equipment", "bookings", "time_slots", "anomaly_reports",
                 "verification_records"],
    "checkpoint": ["checkpoints", "checkpoint_blobs", "checkpoint_writes"],
}

#: Alembic 版本表 -> 上下文。恢复后两者都必须等于仓库当前 head。
VERSION_TABLES = {"core": "alembic_version_core",
                  "business": "alembic_version_business"}


def _bundled_bin():
    """pgserver 自带的 PostgreSQL bin 目录（存在才返回）。"""
    try:
        import pgserver
    except ImportError:
        return None
    return Path(pgserver.__file__).parent / "pginstall" / "bin"


def tool_candidates(name):
    """跨平台候选路径：PATH 优先（Linux 与 Windows 通用），再回退 pgserver 自带 bin。"""
    out = []
    found = shutil.which(name)
    if found:
        out.append(Path(found))
    bundled = _bundled_bin()
    if bundled is not None:
        out.append(bundled / name)
        out.append(bundled / (name + ".exe"))
    return out


def discover_tool(name, required=True):
    """按候选顺序探测可执行文件，返回首个真实存在的路径；找不到时给出可操作提示。"""
    tried = []
    for cand in tool_candidates(name):
        tried.append(str(cand))
        if cand.is_file():
            return cand
    if required:
        raise SystemExit("找不到 %s，已尝试：%s"
                         "（安装 postgresql-client，或把 PostgreSQL 的 bin 放进 PATH）"
                         % (name, ", ".join(tried)))
    return None


def pg_tools(required=True):
    """pg_dump / pg_restore 的实际路径（不再硬编码 .exe）。"""
    return {"pg_dump": discover_tool("pg_dump", required),
            "pg_restore": discover_tool("pg_restore", required)}


def expected_heads(overrides=None):
    """仓库当前 Alembic head：从迁移链动态解析，不硬编码版本号。

    允许调用方用 overrides 显式指定（例如演练一份历史备份时），默认取当前 head。
    """
    overrides = overrides or {}
    heads = {}
    for kind in MIG.KINDS:
        if overrides.get(kind):
            heads[kind] = overrides[kind]
            continue
        rows = MIG.history(kind)
        if not rows:
            raise SystemExit("迁移目录里找不到 %s 上下文的 revision" % kind)
        heads[kind] = rows[0]["revision"]
    return heads


def verify_consistency(src_counts, dst_counts, checklist=None):
    """核对核心/业务/检查点三库的代表性表是否恢复一致；返回漂移明细（空=一致）。"""
    checklist = checklist or CONSISTENCY_CHECKLIST
    drift = {}
    for scope in sorted(checklist):
        for table in checklist[scope]:
            if table not in src_counts:
                drift.setdefault(scope, []).append(table + " (源库缺该表)")
            elif src_counts.get(table) != dst_counts.get(table):
                drift.setdefault(scope, []).append(
                    "%s (源 %s != 恢复 %s)"
                    % (table, src_counts.get(table), dst_counts.get(table)))
    return drift


DUMP_FILE = Path(tempfile.gettempdir()) / "d05_pg_isolated" / "d05_backup.dump"


def log(label, value):
    print("\n[EVIDENCE] %s = %s" % (label, value), flush=True)


def run(cmd, *, env=None, label=None):
    shown = " ".join(str(x) for x in cmd)
    print("\n[CMD] " + shown, flush=True)
    cp = subprocess.run([str(x) for x in cmd], capture_output=True,
                        env=env or os.environ.copy())
    out = (cp.stdout + cp.stderr).decode("utf-8", errors="replace")
    print("[EXIT] %d" % cp.returncode, flush=True)
    if out.strip():
        print("[OUTPUT] " + out[-1200:], flush=True)
    if cp.returncode != 0:
        raise SystemExit("command failed (%s): %s" % (label or cmd[0], out[-800:]))
    return cp


def table_counts(url):
    import psycopg
    with psycopg.connect(E.plain(url)) as c:
        rows = c.execute("select tablename from pg_tables where schemaname='public' order by 1").fetchall()
        tables = [r[0] if isinstance(r[0], str) else r[0].decode() for r in rows]
        out = {}
        for t in tables:
            n = c.execute('select count(*) from public."%s"' % t).fetchone()[0]
            out[t] = int(n)
        return out


def table_fingerprint(url, table):
    import hashlib
    import psycopg
    with psycopg.connect(E.plain(url)) as c:
        cols = [r[0] if isinstance(r[0], str) else r[0].decode() for r in c.execute(
            "select column_name from information_schema.columns "
            "where table_schema='public' and table_name=%s order by ordinal_position",
            (table,))]
        rows = c.execute('select * from public."%s" order by 1' % table).fetchall()
    h = hashlib.sha256()
    for row in rows:
        h.update(("|".join("" if v is None else str(v) for v in row) + "\n").encode(
            "utf-8", errors="replace"))
    return {"columns": cols, "rows": len(rows), "sha256": h.hexdigest()[:16]}


def build_synthetic_source():
    info = E.create_db(SRC)
    url = info["sa_url"]
    MIG.upgrade("core", url)
    MIG.upgrade("business", url)
    eng = make_engine(url)
    sf = make_session_factory(eng)
    with sf() as s:
        seed_test_identities(s)
        s.commit()

    teacher = TrustedContext.from_session(
        "U-TEACH-A", Role.TEACHER, "TEN-SYN", ["C1-SYN"], "TRC-BAK", "REQ-BAK")
    student = TrustedContext.from_session(
        "U-STUD-A", Role.STUDENT, "TEN-SYN", ["C1-SYN"], "TRC-BAK", "REQ-BAK")
    pub = PublishService(sf)
    task = pub.create_task(teacher, CreateTaskInput(
        class_id="C1-SYN", title="备份演练合成任务", goal="验证恢复后数据一致",
        steps=[TaskStepInput(title="步骤一"), TaskStepInput(title="步骤二")]),
        operation_id="OP-BAK-CREATE")
    pub.publish_task(teacher, task["task_id"], operation_id="OP-BAK-PUBLISH")
    tv = pub.list_tasks(teacher)[0]["task_version_id"]

    claim = ClaimService(sf)
    claim.claim(student, tv, operation_id="OP-BAK-CLAIM")
    claim.record_progress(student, tv, step_no=1, event="step_done",
                          operation_id="OP-BAK-PRG")
    claim.submit(student, tv, operation_id="OP-BAK-SUBMIT")
    from sqlalchemy import select
    with sf() as s:
        cid = s.execute(select(TaskClaimRow)).scalars().first().claim_id
    ReviewService(sf).submit_batch(
        teacher, [{"claim_id": cid, "verdict": VERDICT_VERIFIED, "comment": "合成核验"}],
        operation_id="OP-BAK-REVIEW")

    # A REAL PostgresSaver checkpoint row in the same DB.
    from src.agent.checkpointer import make_checkpointer
    from datetime import datetime, timezone
    import uuid
    with make_checkpointer(E.dsn(SRC), setup=True) as saver:
        cfg = {"configurable": {"thread_id": "D05-BAK-CKPT", "checkpoint_ns": ""}}
        checkpoint = {
            "v": 1,
            "id": str(uuid.uuid4()),
            "ts": datetime.now(timezone.utc).isoformat(),
            "channel_values": {"marker": "synthetic-backup"},
            "channel_versions": {},
            "versions_seen": {},
            "pending_sends": [],
        }
        saver.put(cfg, checkpoint,
                  {"source": "input", "step": 0, "writes": {}, "parents": {}}, {})
    eng.dispose()
    log("source_db_encoding", info["encoding"])
    return url


def parse_args(argv=None):
    """--expect-core-head / --expect-biz-head 可显式覆盖预期版本，默认取当前 head。"""
    ap = argparse.ArgumentParser(description=
        "V2-D05 PostgreSQL 备份/恢复演练（默认校验当前迁移 head）")
    ap.add_argument("--expect-core-head", default=None,
                    help="core 预期版本号，默认取仓库当前 head")
    ap.add_argument("--expect-biz-head", default=None,
                    help="business 预期版本号，默认取仓库当前 head")
    return ap.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    DUMP_FILE.parent.mkdir(parents=True, exist_ok=True)
    tools = pg_tools()
    dump_bin = tools["pg_dump"]
    restore_bin = tools["pg_restore"]
    print("=== D-05 REAL PostgreSQL backup/restore drill ===", flush=True)
    print("server: " + E.state()["dsn_redacted"], flush=True)
    print("pg_dump: %s / pg_restore: %s" % (dump_bin, restore_bin), flush=True)

    src_url = build_synthetic_source()
    src_counts = table_counts(src_url)
    log("source_table_counts", json.dumps(src_counts, sort_keys=True))
    key_tables = [t for scope in sorted(CONSISTENCY_CHECKLIST)
                  for t in CONSISTENCY_CHECKLIST[scope]]
    src_fp = {t: table_fingerprint(src_url, t) for t in key_tables if t in src_counts}
    log("source_fingerprints", json.dumps(src_fp, sort_keys=True))

    env = dict(os.environ)
    port = str(E.state()["port"])
    run([dump_bin, "-h", "127.0.0.1", "-p", port, "-U", "postgres",
         "-d", SRC, "-Fc", "-f", str(DUMP_FILE)], env=env, label="pg_dump")
    log("dump_file_bytes", DUMP_FILE.stat().st_size)
    run([restore_bin, "-l", str(DUMP_FILE)], env=env, label="pg_restore -l (TOC)")

    E.create_db(DST)  # DROP IF EXISTS + CREATE UTF8 TEMPLATE template0
    log("restore_target", "brand-new isolated database " + DST + " (ENCODING UTF8 TEMPLATE template0)")
    run([restore_bin, "-h", "127.0.0.1", "-p", port, "-U", "postgres",
         "-d", DST, "--no-owner", "--no-privileges", str(DUMP_FILE)],
        env=env, label="pg_restore")
    dst_url = E.sa(E.dsn(DST))

    dst_counts = table_counts(dst_url)
    log("restored_table_counts", json.dumps(dst_counts, sort_keys=True))
    log("table_sets_equal", set(src_counts) == set(dst_counts))
    log("row_counts_equal", src_counts == dst_counts)
    assert set(src_counts) == set(dst_counts), (set(src_counts) ^ set(dst_counts))
    assert src_counts == dst_counts, (src_counts, dst_counts)

    # 一致性清单：核心库 / 业务库 / 检查点库都要对上，而不只是「表集合相等」。
    drift = verify_consistency(src_counts, dst_counts)
    log("consistency_checklist_drift", json.dumps(drift, sort_keys=True))
    assert not drift, drift

    dst_fp = {t: table_fingerprint(dst_url, t) for t in src_fp}
    log("fingerprints_equal", src_fp == dst_fp)
    log("restored_fingerprints", json.dumps(dst_fp, sort_keys=True))
    assert src_fp == dst_fp, "row CONTENT must match, not just counts"

    import psycopg
    with psycopg.connect(E.plain(dst_url)) as c:
        vc = c.execute("select version_num from alembic_version_core").fetchone()[0]
        vb = c.execute("select version_num from alembic_version_business").fetchone()[0]
        uq = [r[0] for r in c.execute(
            "select conname from pg_constraint where conrelid='task_claims'::regclass "
            "and contype='u'")]
        uq = [x.decode() if isinstance(x, bytes) else x for x in uq]
    vc = vc.decode() if isinstance(vc, bytes) else vc
    vb = vb.decode() if isinstance(vb, bytes) else vb
    log("restored_alembic_versions", (vc, vb))
    log("restored_unique_constraints", uq)
    # 预期版本来自迁移链（或显式参数），不再硬编码历史迁移号。
    heads = expected_heads({"core": args.expect_core_head,
                            "business": args.expect_biz_head})
    log("expected_alembic_heads", heads)
    assert (vc, vb) == (heads["core"], heads["business"]), \
        ("恢复后的版本与当前 head 不一致", (vc, vb), heads)
    assert "uq_claim_user_task" in uq

    eng2 = make_engine(dst_url)
    sf2 = make_session_factory(eng2)
    auth2 = AuthService(sf2)
    lr = auth2.login("student_a", "Test-Passw0rd!2026", client_hint="d05-restore")
    p = auth2.validate(lr.token) if lr.ok else None
    log("restored_login_ok", lr.ok)
    log("restored_principal", p.masked() if p else None)
    assert lr.ok is True and p is not None
    from src.auth.rbac import resolve_class_scope
    from sqlalchemy import select, func
    with sf2() as s:
        u = s.execute(select(UserRow).where(
            UserRow.username == "teacher_a")).scalars().first()
        scope = resolve_class_scope(s, u)
        n_claim = s.execute(select(func.count(TaskClaimRow.id))).scalar_one()
        n_review = s.execute(select(func.count(TaskReviewRow.id))).scalar_one()
        n_prog = s.execute(select(func.count(TrainingProgressEventRow.id))).scalar_one()
        n_audit = s.execute(select(func.count(AuditRecordRow.id))).scalar_one()
    log("restored_teacher_scope", scope)
    log("restored_business_state", (n_claim, n_prog, n_review, n_audit))
    assert scope == ["C1-SYN"], scope
    assert (n_claim, n_prog, n_review) == (1, 1, 1)
    eng2.dispose()

    log("checkpoint_rows_restored", dst_counts.get("checkpoints"))
    assert dst_counts.get("checkpoints", 0) >= 1
    print("\n[EVIDENCE] CHECKPOINT_POLICY = use pg_dump -Fc while the API is quiesced;", flush=True)
    print("  PostgresSaver.setup() is idempotent (CREATE TABLE IF NOT EXISTS), so a", flush=True)
    print("  restored DB can always re-init its checkpoint schema. For a HOT backup", flush=True)
    print("  use --exclude-table-data=checkpoints plus saver.setup() after restore.", flush=True)

    print("\n=== DRILL RESULT: PASS (all assertions green) ===", flush=True)
    E.drop_db(DST)
    E.drop_db(SRC)
    DUMP_FILE.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
