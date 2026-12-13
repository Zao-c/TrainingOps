# -*- coding: utf-8 -*-
"""TO-01 部署/恢复卫生：容器评分规则、CI 防跳过门禁、恢复脚本动态迁移号。

三条缺陷各自对应一组断言，全部是「读真实文件 + 跑真实逻辑」，不复制被测逻辑：

1. DEP-01：`Dockerfile` 必须显式 COPY `assets/competition/scoring_rubric.json`。
   `src/teaching/competition_inspector.py` 在构造 inspector 时就按
   REPO_ROOT/assets/competition/scoring_rubric.json 读取并校验细则，读不到直接
   抛 ContractError，干净容器启动即 exit 1。这里既断言 COPY 存在、文件存在、
   COPY 发生在 chown/非 root 之前，也复用 CI 里那段静态校验脚本做正负对照。

2. QA-02：CI 的防跳过门禁过去只 grep 终端文本，PG 用例全跳过也返回 0。
   现在从 `.github/workflows/ci.yml` 里**原样抽出**门禁 Python 脚本，喂合成的
   JUnit XML 执行，断言 skipped>0 / failures>0 / tests=0 / XML 缺失一律非零退出，
   全绿时退出 0。抽的是 CI 里真正会跑的那段代码，不是这里另写一份。

3. QA-01：`scripts/d05_pg_backup_restore.py` 过去硬编码旧迁移号与 .exe 工具名。
   断言预期 head 由迁移链动态解析、与当前 head 一致，且源码里不再残留旧版本号
   与 .exe 硬编码；工具探测跨平台（PATH 优先，找不到时给出可操作提示）。
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Optional

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
CI_YML = ROOT / ".github" / "workflows" / "ci.yml"
DOCKERFILE = ROOT / "Dockerfile"
RUBRIC = ROOT / "assets" / "competition" / "scoring_rubric.json"
RESTORE_SCRIPT = ROOT / "scripts" / "d05_pg_backup_restore.py"

RUBRIC_COPY = "assets/competition/scoring_rubric.json"
#: 脚本里被判定为「过期硬编码」的历史迁移号（修复前断言的就是这两个）。
STALE_REVISIONS = ("c9d1e5f2a3b4", "92c3f41da314")


def _ci_workflow():
    with open(CI_YML, encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def _ci_step(job: str, name_contains: str):
    """按 job 名 + step 名子串取出 step 定义，取不到直接失败（防止改名后静默失效）。"""
    steps = _ci_workflow()["jobs"][job]["steps"]
    for step in steps:
        if name_contains in str(step.get("name", "")):
            return step
    raise AssertionError("CI job %r 里找不到名字含 %r 的 step" % (job, name_contains))


def _heredoc_body(run_text: str) -> str:
    """从 `python - <<'PY' ... PY` 里取出脚本正文（就是 CI 实际执行的代码）。"""
    lines = run_text.splitlines()
    start = None
    for idx, line in enumerate(lines):
        if line.strip().startswith("python - <<'PY'"):
            start = idx + 1
            break
    if start is None:
        raise AssertionError("该 step 里没有 python heredoc")
    for idx in range(start, len(lines)):
        if lines[idx].strip() == "PY":
            return "\n".join(lines[start:idx])
    raise AssertionError("heredoc 没有 PY 结束标记")


def _run_python(script: str, tmp_path: Path, *, cwd: Optional[Path] = None,
                env_extra: Optional[dict] = None) -> subprocess.CompletedProcess:
    script_path = tmp_path / "ci_extracted_step.py"
    script_path.write_text(script, encoding="utf-8")
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    if env_extra:
        env.update(env_extra)
    return subprocess.run([sys.executable, str(script_path)],
                          cwd=str(cwd or tmp_path), capture_output=True,
                          text=True, encoding="utf-8", env=env)


def _write_junit(path: Path, *, tests: int = 6, failures: int = 0, errors: int = 0,
                 skipped: int = 0, suites: int = 1, root_tag: str = "testsuites") -> Path:
    suite = ("<testsuite name=\"pytest\" tests=\"%d\" failures=\"%d\" "
             "errors=\"%d\" skipped=\"%d\" />" % (tests, failures, errors, skipped))
    if root_tag == "testsuite":
        body = suite
    else:
        body = "<%s>%s</%s>" % (root_tag, suite * suites, root_tag)
    path.write_text("<?xml version=\"1.0\" encoding=\"utf-8\"?>\n" + body,
                    encoding="utf-8")
    return path


def _gate_result(tmp_path: Path, xml: Optional[Path]) -> subprocess.CompletedProcess:
    """跑 CI 里那段真实的防跳过门禁脚本。"""
    run_text = _ci_step("postgres_integration", "Anti-skip gate")["run"]
    script = _heredoc_body(run_text)
    env = {"V2_PG_JUNIT_XML": str(xml) if xml is not None else str(tmp_path / "missing.xml")}
    return _run_python(script, tmp_path, env_extra=env)


# ---------------------------------------------------------------------------
# 1) DEP-01：Dockerfile 必须打包评分细则
# ---------------------------------------------------------------------------
def test_scoring_rubric_file_exists_in_repo():
    assert RUBRIC.is_file(), "仓库里必须存在评分细则: %s" % RUBRIC
    assert RUBRIC.stat().st_size > 0


def test_dockerfile_copies_scoring_rubric():
    lines = DOCKERFILE.read_text(encoding="utf-8").splitlines()
    copies = [ln for ln in lines if ln.startswith("COPY") and RUBRIC_COPY in ln]
    assert copies, "Dockerfile 必须显式 COPY %s" % RUBRIC_COPY
    # 目标路径必须是 /app/assets/competition/...（与 REPO_ROOT 推导一致）。
    assert any("/app/" + RUBRIC_COPY in ln for ln in copies), copies


def test_dockerfile_rubric_readable_by_non_root_user():
    """COPY 必须早于 chown -R v2:v2 /app，且最终 USER 不是 root，非特权用户才读得到。"""
    lines = DOCKERFILE.read_text(encoding="utf-8").splitlines()
    copy_idx = next(i for i, ln in enumerate(lines)
                    if ln.startswith("COPY") and RUBRIC_COPY in ln)
    chown_idx = next(i for i, ln in enumerate(lines) if "chown -R v2:v2 /app" in ln)
    assert copy_idx < chown_idx, "COPY 必须在 chown 之前，否则文件不属于 v2 用户"
    users = [ln for ln in lines if ln.startswith("USER ")]
    assert users and users[-1].split()[-1] != "root", users


def test_ci_static_dockerfile_check_has_rubric_negative_control():
    """CI 的 Dockerfile 静态校验必须把评分细则列为必检项（负对照）。"""
    run_text = _ci_step("build_config", "Static Dockerfile validation")["run"]
    assert RUBRIC_COPY in run_text, "CI 静态校验缺少评分细则这一项"
    assert "SystemExit" in run_text, "校验失败必须非零退出，不能只打印"


def test_ci_static_check_passes_on_real_dockerfile(tmp_path):
    run_text = _ci_step("build_config", "Static Dockerfile validation")["run"]
    script = _heredoc_body(run_text)
    (tmp_path / "Dockerfile").write_text(
        DOCKERFILE.read_text(encoding="utf-8"), encoding="utf-8")
    done = _run_python(script, tmp_path, cwd=tmp_path)
    assert done.returncode == 0, done.stdout + done.stderr


def test_ci_static_check_fails_when_rubric_copy_removed(tmp_path):
    """负对照：删掉那行 COPY，CI 静态校验必须真的失败（而不是永远绿）。"""
    run_text = _ci_step("build_config", "Static Dockerfile validation")["run"]
    script = _heredoc_body(run_text)
    text = DOCKERFILE.read_text(encoding="utf-8")
    stripped = "\n".join(ln for ln in text.splitlines() if RUBRIC_COPY not in ln)
    assert RUBRIC_COPY not in stripped
    (tmp_path / "Dockerfile").write_text(stripped, encoding="utf-8")
    done = _run_python(script, tmp_path, cwd=tmp_path)
    assert done.returncode != 0, "缺少评分细则时静态校验仍然通过: " + done.stdout


# ---------------------------------------------------------------------------
# 2) QA-02：CI 防跳过门禁（JUnit XML 严格校验）
# ---------------------------------------------------------------------------
def test_ci_pg_step_emits_junit_xml():
    step = _ci_step("postgres_integration", "REAL PostgreSQL integration tests")
    run_text = step["run"]
    assert "--junitxml" in run_text, "PG 集成测试必须输出 JUnit XML 供门禁读取"
    for required in ("test_courseware_pg.py", "test_d05_pg_checkpoint.py",
                     "test_ta03_publish_pg.py"):
        assert required in run_text, "必跑用例 %s 没有被纳入单次运行" % required


def test_ci_fake_grep_gate_is_removed():
    """旧的「grep 终端输出」假门禁必须已经消失。"""
    text = CI_YML.read_text(encoding="utf-8")
    assert "Confirm PG tests were NOT silently skipped" not in text
    assert "grep -q \"NOT PERFORMED\"" not in text


def test_gate_passes_when_all_tests_executed(tmp_path):
    xml = _write_junit(tmp_path / "all_pass.xml", tests=6)
    done = _gate_result(tmp_path, xml)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "tests=6" in done.stdout


def test_gate_passes_for_bare_testsuite_root(tmp_path):
    """根节点是 <testsuite> 时也要能统计（pytest 版本差异）。"""
    xml = _write_junit(tmp_path / "bare.xml", tests=3, root_tag="testsuite")
    done = _gate_result(tmp_path, xml)
    assert done.returncode == 0, done.stdout + done.stderr


def test_gate_passes_across_multiple_testsuites(tmp_path):
    xml = _write_junit(tmp_path / "multi.xml", tests=2, suites=3)
    done = _gate_result(tmp_path, xml)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "tests=6" in done.stdout


def test_gate_fails_when_one_test_skipped(tmp_path):
    """核心回归：skipped=1 必须让门禁非零退出（过去这里返回 0）。"""
    xml = _write_junit(tmp_path / "skipped.xml", tests=6, skipped=1)
    done = _gate_result(tmp_path, xml)
    assert done.returncode != 0, "skipped>0 被放行了: " + done.stdout
    assert "skipped" in done.stdout


def test_gate_fails_when_xml_missing(tmp_path):
    done = _gate_result(tmp_path, None)
    assert done.returncode != 0, "XML 缺失被放行了: " + done.stdout


def test_gate_fails_when_xml_unparsable(tmp_path):
    broken = tmp_path / "broken.xml"
    broken.write_text("<testsuites><testsuite", encoding="utf-8")
    done = _gate_result(tmp_path, broken)
    assert done.returncode != 0, "损坏的 XML 被放行了: " + done.stdout


def test_gate_fails_when_zero_tests_ran(tmp_path):
    xml = _write_junit(tmp_path / "empty.xml", tests=0)
    done = _gate_result(tmp_path, xml)
    assert done.returncode != 0, "一个用例都没跑却被放行: " + done.stdout


def test_gate_fails_on_failures_and_errors(tmp_path):
    failed = _write_junit(tmp_path / "failed.xml", tests=6, failures=1)
    assert _gate_result(tmp_path, failed).returncode != 0
    errored = _write_junit(tmp_path / "errored.xml", tests=6, errors=1)
    assert _gate_result(tmp_path, errored).returncode != 0


# ---------------------------------------------------------------------------
# 3) QA-01：恢复脚本动态迁移号 + 跨平台工具探测
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def restore_mod():
    for extra in (str(ROOT), str(ROOT / "scripts")):
        if extra not in sys.path:
            sys.path.insert(0, extra)
    import d05_pg_backup_restore as mod
    return mod


def test_no_stale_revision_literals_in_script():
    text = RESTORE_SCRIPT.read_text(encoding="utf-8")
    for stale in STALE_REVISIONS:
        assert stale not in text, "脚本里仍残留过期迁移号 %s" % stale


def test_no_hardcoded_windows_tool_names():
    text = RESTORE_SCRIPT.read_text(encoding="utf-8")
    assert '"pg_dump.exe"' not in text
    assert '"pg_restore.exe"' not in text
    assert "shutil.which" in text, "必须走跨平台探测"


def test_expected_heads_match_current_migration_chain(restore_mod):
    from src.persistence import migrate as MIG
    heads = restore_mod.expected_heads()
    assert set(heads) == set(MIG.KINDS), heads
    for kind in MIG.KINDS:
        chain = MIG.history(kind)
        assert chain, "%s 迁移链为空" % kind
        assert heads[kind] == chain[0]["revision"], (kind, heads[kind], chain[0])
        assert heads[kind] not in STALE_REVISIONS, (kind, heads[kind])


def test_expected_heads_accept_explicit_override(restore_mod):
    overridden = restore_mod.expected_heads({"core": "deadbeefcafe"})
    assert overridden["core"] == "deadbeefcafe"
    from src.persistence import migrate as MIG
    assert overridden["business"] == MIG.history("business")[0]["revision"]


def test_tool_candidates_prefers_path_then_bundled(restore_mod):
    cands = restore_mod.tool_candidates("pg_dump")
    assert cands, "候选列表不能为空（至少应有 PATH 或 pgserver 回退）"
    names = [c.name for c in cands]
    assert "pg_dump" in names
    # 若自带 bin 存在，则应同时给出裸名与 .exe 两种形态（Linux/Windows 通用）。
    if len(names) > 1:
        assert "pg_dump.exe" in names, names


def test_discover_tool_returns_none_when_optional_and_missing(restore_mod):
    assert restore_mod.discover_tool(
        "definitely-not-a-real-pg-binary-xyz", required=False) is None


def test_discover_tool_raises_actionable_error_when_required(restore_mod):
    with pytest.raises(SystemExit) as exc:
        restore_mod.discover_tool("definitely-not-a-real-pg-binary-xyz")
    message = str(exc.value)
    assert "definitely-not-a-real-pg-binary-xyz" in message
    assert "PATH" in message, "报错要告诉运维怎么修"


def test_pg_tools_resolves_both_binaries(restore_mod):
    tools = restore_mod.pg_tools(required=False)
    assert set(tools) == {"pg_dump", "pg_restore"}
    found = restore_mod.pg_tools()  # 本机/CI 都应能解析到真实二进制
    assert Path(str(found["pg_dump"])).is_file()
    assert Path(str(found["pg_restore"])).is_file()


def test_parse_args_accepts_expected_head_overrides(restore_mod):
    args = restore_mod.parse_args(
        ["--expect-core-head", "aaaa1111", "--expect-biz-head", "bbbb2222"])
    assert args.expect_core_head == "aaaa1111"
    assert args.expect_biz_head == "bbbb2222"
    defaults = restore_mod.parse_args([])
    assert defaults.expect_core_head is None and defaults.expect_biz_head is None


def test_consistency_checklist_covers_three_databases(restore_mod):
    checklist = restore_mod.CONSISTENCY_CHECKLIST
    assert set(checklist) == {"core", "business", "checkpoint"}
    assert "task_claims" in checklist["core"]
    assert "bookings" in checklist["business"]
    assert "checkpoints" in checklist["checkpoint"]


def test_verify_consistency_detects_row_drift(restore_mod):
    """行数漂移必须被发现；这里用只含三张表的窄清单，隔离默认清单的影响。"""
    checklist = {"core": ["users"], "business": ["bookings"],
                 "checkpoint": ["checkpoints"]}
    src = {"users": 3, "bookings": 2, "checkpoints": 5}
    same = dict(src)
    assert restore_mod.verify_consistency(src, same, checklist) == {}
    drifted = dict(src)
    drifted["bookings"] = 1
    out = restore_mod.verify_consistency(src, drifted, checklist)
    assert "business" in out and "bookings" in out["business"][0]


def test_verify_consistency_flags_missing_table(restore_mod):
    out = restore_mod.verify_consistency({}, {})
    assert out, "源库连表都没有时必须报漂移，不能静默通过"
    assert "core" in out
