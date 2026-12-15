"""RAG-REAL-DEFAULT-01：真实教学资产库接入 Agent 默认 RAG 的回归测试。

真实 HTTP：真实 ThreadingHTTPServer（127.0.0.1 回环）+ httpx + 真实 SQLite
迷你资产库（与 assets/real/library.db 同表结构 / 同 bigram FTS / 同溯源字段），
不是 Mock。全量 491 份真实库的 HTTP 验收另见 scripts/accept_real_default.py
与 reports/phase-01/test-evidence/ 下的原始 stdout/stderr/退出码。

覆盖任务书第三节 10 条测试要求：
  R1  不指定 scope 时默认真实资产库（Agent 主图，而非独立 API）
  R2  显式旧语料回退（synthetic / none / V2_RAG_SOURCE）+ 失败关闭
  R3  不同学生课程/资料权限边界（服务端注入、派生白名单、不可绕过）
  R4  NEEDS_REVIEW / BLOCKED / 未检查 / pending / 未授权根 不进普通检索
  R5  引用可回查原始文档及页码；伪造引用 NOT_FOUND_FABRICATED
  R6  Office 转换副本来源追溯（不冒充原始 PPT/Word）
  R7  真实库未命中 -> 任务书兜底，绝不引用合成资料
  R8  真实库不可用 -> 明确 FAIL_DB / REAL_LIBRARY_UNAVAILABLE，不静默回退
  R9  冻结契约不回归（AgentState 7 字段 / FailCode 10 值 / 图节点集合一致）
  R10 真实 HTTP 证据；PostgreSQL 集成在无凭证时诚实 NOT PERFORMED

诚实声明：当前真实库是「共享 SAFE 索引」，两名学生各自通过服务端注入的
task_version 都能检索到同一批 SAFE 文档；本轮只断言**实际强制**的边界，
不虚构不存在的 class->course 分区（缺口见 HANDOFF 风险清单
per_class_real_course_authorization）。
"""
from __future__ import annotations

import json
import os
import sys
import threading
import warnings
from contextlib import contextmanager

warnings.filterwarnings("ignore", category=PendingDeprecationWarning)
import httpx
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.api.app import V2Application, make_server
from src.contracts import TrustedContext, FailCode, ContractError
from src.contracts.enums import FailCode as FailCodeEnum
from src.persistence.seed import SYN
from src.agent.state import AgentState
from src.agent.graph import build_graph
from src.library.db import init_db
from src.library.search import expand_for_fts
from src.library.authz import AUTHORIZED_ROOTS, ALLOWED_BY_DEFAULT, can_send_external
from src.rag import CourseRAGService, build_syn_index
from src.rag.source import (DEFAULT_RAG_SOURCE, VALID_RAG_SOURCES,
                            resolve_rag_source, build_rag_service, library_available)
from src.rag.library_service import RealLibraryRAGService
from src.authz.internal import internal_scope

SA = {"X-Session-Token": "demo-student-a"}
SB = {"X-Session-Token": "demo-student-b"}
TEACHER = {"X-Session-Token": "demo-teacher-1"}

TV_A = "TV-SYN-001"
TV_B = "TV-SYN-OTHER-CLASS"


# --------------------------------------------------------------------------- #
# 迷你真实库：同表结构 / 同 FTS / 同溯源字段。刻意放入必须被过滤掉的行。
# --------------------------------------------------------------------------- #
def _png_bytes() -> bytes:
    from io import BytesIO
    from PIL import Image
    im = Image.new("RGB", (64, 48), (30, 60, 90))
    buf = BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _build(db_path, tmp_path):
    obj_dir = tmp_path / "objects"
    obj_dir.mkdir(exist_ok=True)
    obj = obj_dir / "img_ok.png"
    png = _png_bytes()
    obj.write_bytes(png)
    con = init_db(db_path)
    for root in ("电子技术", "工业机器人离线编程"):
        con.execute(
            "INSERT INTO sources(root_name,root_path,school_year,permission,"
            " denied_permission,sensitive_check_status,authorization_status,"
            " authorized_at,authorization_ref,notes) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (root, "D:/sources/" + root, "2026-2027-1", '["local_read"]',
             '["modify"]', "未检查（按文件逐个检查）", "已授权（本地只读）",
             "2026-11-09 04:49:31+0800",
             "user-message-2026-11-09-v2-asset-authorization", "测试登记"))
    conv_warning = json.dumps([
        "pdf images: 28 on scanned pages, 26 extracted",
        "转换副本：原件 D:/sources/工业机器人离线编程/PPT/第八周/主要上课内容吸盘组件创建.ppt（.ppt）只读打开后由 Office 导出 PDF",
    ], ensure_ascii=False)
    # did, root, rel, abs, cls, ext, sha, code, name, title, slides, pages,
    # imgs, extract_status, sensitive_status, warnings
    docs = [
        ("doc_ok", "电子技术", "PPT/第1周/示例.pptx",
         "D:/sources/电子技术/PPT/第1周/示例.pptx", "slide", ".pptx", "sha-ok",
         "ELEC", "电子技术", "第1周 示教器", 1, 0, 1, "indexed", "SAFE", "[]"),
        ("doc_conv", "工业机器人离线编程",
         "PPT/第八周/主要上课内容吸盘组件创建.ppt（转换副本）.pdf",
         "D:/sources/工业机器人离线编程/converted/4488b27402db.pdf",
         "document", ".pdf", "sha-conv", "ROB-OFL", "工业机器人离线编程",
         "吸盘组件创建（转换副本）", 0, 28, 0, "indexed", "SAFE", conv_warning),
        ("doc_review", "电子技术", "教案/待复核.docx",
         "D:/sources/电子技术/教案/待复核.docx", "document", ".docx", "sha-review",
         "ELEC", "电子技术", "待复核教案", 0, 0, 0, "indexed", "NEEDS_REVIEW", "[]"),
        ("doc_blocked", "电子技术", "耗材报销/刷卡记录.docx",
         "D:/sources/电子技术/耗材报销/刷卡记录.docx", "document", ".docx",
         "sha-blocked", "ELEC", "电子技术", "刷卡记录", 0, 0, 0, "indexed",
         "BLOCKED:bank_card", "[]"),
        ("doc_unchecked", "电子技术", "未检查/草稿.docx",
         "D:/sources/电子技术/未检查/草稿.docx", "document", ".docx",
         "sha-unchecked", "ELEC", "电子技术", "草稿", 0, 0, 0, "indexed",
         "未检查", "[]"),
        ("doc_pending", "电子技术", "处理中/未入库.docx",
         "D:/sources/电子技术/处理中/未入库.docx", "document", ".docx",
         "sha-pending", "ELEC", "电子技术", "未入库", 0, 0, 0, "pending",
         "SAFE", "[]"),
        ("doc_badroot", "未授权外部资料", "外来/未授权.docx",
         "D:/elsewhere/外来/未授权.docx", "document", ".docx", "sha-badroot",
         "EXT", "外部", "未授权", 0, 0, 0, "indexed", "SAFE", "[]"),
    ]
    for (did, root, rel, absp, cls, ext, sha, code, name, title,
         slides, pages, imgs, extract, sens, warn) in docs:
        con.execute(
            "INSERT INTO documents(doc_id,source_root,rel_path,abs_path,file_class,ext,"
            "size_bytes,mtime,sha256,course_code,course_name,title,slide_count,page_count,"
            "image_occurrences,unique_images,extract_status,sensitive_status,sensitive_hits,"
            "warnings,indexed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (did, root, rel, absp, cls, ext, 1024, "2026-11-01T00:00:00", sha,
             code, name, title, slides, pages, imgs, imgs, extract, sens, "[]",
             warn, "2026-11-09T00:00:00"))

    body_ok = "示教器急停按钮与手动操纵杆，操作前先做安全确认。"
    body_excl = "示教器急停按钮与手动操纵杆"
    body_conv = "二极管 转换副本 吸盘组件创建，原件为 PPT，由 Office 只读导出 PDF。"
    # cid, did, unit_index, unit_kind, heading, body, section
    ctxs = [
        ("ctx_ok", "doc_ok", 1, "slide", "示教器组成", body_ok, "第一章 认识示教器"),
        ("ctx_conv", "doc_conv", 2, "page", "吸盘组件创建", body_conv, "第八章 吸盘组件"),
        ("ctx_review", "doc_review", 1, "document", "示教器组成", body_excl, "待复核章节"),
        ("ctx_blocked", "doc_blocked", 1, "document", "示教器组成", body_excl, "报销章节"),
        ("ctx_unchecked", "doc_unchecked", 1, "document", "示教器组成", body_excl, "草稿章节"),
        ("ctx_pending", "doc_pending", 1, "document", "示教器组成", body_excl, "处理中章节"),
        ("ctx_badroot", "doc_badroot", 1, "document", "示教器组成", body_excl, "外部章节"),
    ]
    for (cid, did, ui, kind, heading, body, section) in ctxs:
        con.execute(
            "INSERT INTO contexts(context_id,doc_id,unit_index,unit_kind,heading,body_text,"
            "notes_text,prev_heading,next_heading,section,char_count) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (cid, did, ui, kind, heading, body, "", "课程导入", "示教器按键",
             section, len(body)))
        kp = "二极管 转换副本" if did == "doc_conv" else "示教器 急停"
        con.execute(
            "INSERT INTO assets_fts(doc_id,unit_index,heading,body,notes,kp,label)"
            " VALUES(?,?,?,?,?,?,?)",
            (did, ui, expand_for_fts(heading), expand_for_fts(body), "",
             expand_for_fts(kp), heading))

    con.execute("INSERT INTO document_paths VALUES(?,?,?,?,?)",
                ("doc_ok", "电子技术", "PPT/第1周/示例.pptx",
                 "D:/sources/电子技术/PPT/第1周/示例.pptx", 1024))
    con.execute("INSERT INTO assets(asset_id,sha256,ext,content_type,byte_count,width_px,"
                "height_px,store_path,first_doc_id,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                ("img_ok", "sha-img", ".png", "image/png", len(png), 64, 48,
                 str(obj), "doc_ok", "2026-11-09T00:00:00"))
    con.execute("INSERT INTO occurrences(occurrence_id,doc_id,asset_id,slide_index,page_index,"
                "paragraph_index,z_order,size_kind,shape_name) VALUES(?,?,?,?,?,?,?,?,?)",
                ("occ1", "doc_ok", "img_ok", 1, None, None, 1, "large", "Picture 1"))
    con.execute("INSERT INTO annotations(annotation_id,asset_id,doc_id,slide_index,method,"
                "model,label,description,teaching_use,confidence,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                ("ann1", "img_ok", "doc_ok", 1, "local_rule", "rules-v1", "示教器组成",
                 "示教器组成示意图，标注了急停按钮位置", "讲解急停位置时可直接使用",
                 0.5, "2026-11-09T00:00:00"))
    con.execute("INSERT INTO knowledge_points(asset_id,point,source) VALUES(?,?,?)",
                ("img_ok", "示教器", "context"))
    con.commit()
    con.close()
    # DELIVERY-01 / D6：给迷你库补真实的任务发布注册表。
    # 修复后，真实库路径的**课次绑定问答**必须由 published_tasks 核实
    # （查不到即拒绝，fail closed）。本 fixture 建的是资产库（只有课件表），
    # 不补发布行的话，凡是「已发布课次应当可检索」的正例都会因 fail closed
    # 转红 —— 那测的是「没有发布注册表也能检索」这个错误前提。
    # 这里发布 C1 主课次 + C2 合法课次（D7 分离后），负例 TV-SYN-OTHER-CLASS
    # 刻意不发布，保留其「错误课次」语义。
    # 用文件路径显式加载辅助模块：pytest 的 sys.path 不保证包含 tests/unit。
    import importlib.util as _ilu
    _spec = _ilu.spec_from_file_location(
        "_publish_fixture",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "_publish_fixture.py"))
    _pf = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_pf)
    _pf.ensure_two_class_publish(db_path)
    return db_path


@contextmanager
def _running(app):
    srv = make_server(app, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield "http://127.0.0.1:" + str(srv.server_address[1])
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=5)


def _app(tmp_path, monkeypatch, db, tag="main", **kw):
    monkeypatch.delenv("V2_RAG_SOURCE", raising=False)
    monkeypatch.setenv("V2_LIBRARY_DB", db)
    monkeypatch.setenv("V2_LIBRARY_EXPORTS", str(tmp_path / ("exports-" + tag)))
    return V2Application(str(tmp_path / ("biz-" + tag + ".db")),
                         str(tmp_path / ("ckpt-" + tag + ".db")),
                         str(tmp_path / ("trace-" + tag + ".jsonl")), **kw)


@pytest.fixture()
def library_db(tmp_path):
    return _build(str(tmp_path / "library.db"), tmp_path)


@pytest.fixture()
def server(tmp_path, monkeypatch, library_db):
    app = _app(tmp_path, monkeypatch, library_db)
    with _running(app) as base:
        yield base, app, library_db, tmp_path


def _ctx_a():
    return TrustedContext.from_session(SYN["student_a"], "student", SYN["tenant"],
                                       [SYN["class_1"]], "TRC-A", "REQ-A")


def _ctx_b():
    return TrustedContext.from_session(SYN["student_b"], "student", SYN["tenant"],
                                       [SYN["class_2"]], "TRC-B", "REQ-B")


def _post(c, tid, message, headers=SA, **extra):
    body = {"mode": "start", "thread_id": tid, "message": message}
    body.update(extra)
    return c.post("/api/agent/turn", headers=headers, json=body)


def _turn(c, tid, message, headers=SA, **extra):
    return _post(c, tid, message, headers=headers, **extra).json()


# =========================================================================== #
# R1 —— 不指定 scope 时，默认使用真实资产库（Agent 主图）
# =========================================================================== #
def test_r1_health_reports_real_library_as_default(server):
    base, app, db, _ = server
    with httpx.Client(base_url=base, timeout=10) as c:
        h = c.get("/api/health").json()
    assert h["rag_source"] == "library"
    assert h["rag_default"] == DEFAULT_RAG_SOURCE == "library"
    assert h["rag_library_available"] is True
    assert h["rag_enabled"] is True
    assert library_available(db) is True


def test_r1_agent_turn_defaults_to_real_library_with_real_citations(server):
    base, _, _, _ = server
    with httpx.Client(base_url=base, timeout=10) as c:
        j = _turn(c, "T-R1", "示教器怎么理解")
    assert j["ok"] is True
    assert j["intent"] == "ASK_STEP_KNOWLEDGE"
    assert j["rag_source"] == "library"
    assert j["rag_library_available"] is True
    assert j["retrieval_status"] == "HIT"
    assert j["data_source"] == "authorized_course_material"
    assert j["error_code"] in (None, "")
    assert j["rag_citations"], "Agent 主图必须返回可回查的真实引用"
    assert all(x["chunk_id"].startswith("REAL-") for x in j["rag_citations"])
    assert "依据当前课次已授权资料" in j["answer"]
    assert "示例.pptx" in j["answer"]
    assert "CH-SYN" not in json.dumps(j, ensure_ascii=False)
    # bare /api/rag/search 的合成语料标记是顶层键 local_substitute；
    # Agent 响应里的 router_mode / router_is_local_substitute 是确定性路由标记，
    # 二者含义不同，不能用来判定检索来源。
    assert "local_substitute" not in j


def test_retrieval_denial_preserves_failure_code(server, monkeypatch):
    base, _, _, _ = server

    def deny_search(self, *args, **kwargs):
        raise ContractError(FailCode.FAIL_AUTHZ, "task outside class scope")

    monkeypatch.setattr(RealLibraryRAGService, "search", deny_search)
    with httpx.Client(base_url=base, timeout=10) as client:
        response = _post(client, "T-DENIED", "示教器怎么理解")

    assert response.status_code == 200
    result = response.json()
    assert result["error_code"] == "FAIL_AUTHZ"
    assert "task outside class scope" in result["answer"]
    assert result["rag_citations"] == []


def test_unverified_citations_are_not_published(server, monkeypatch):
    base, _, _, _ = server

    with httpx.Client(base_url=base, timeout=10) as client:
        normal = _turn(client, "T-VERIFY-OK", "示教器怎么理解")
        assert normal["rag_citations"]

        def reject_citations(self, ids):
            assert ids
            return {"all_resolved": False, "checked": len(ids),
                    "reason": "UNRESOLVED_REAL_CITATIONS"}

        monkeypatch.setattr(RealLibraryRAGService, "verify_citations", reject_citations)
        rejected = _turn(client, "T-VERIFY-REJECTED", "示教器怎么理解")

    assert rejected["error_code"] == "FAIL_LLM_ROUTE"
    assert rejected["rag_citations"] == []


def test_r1_bare_platform_rag_search_still_synthetic(server):
    """冻结契约：独立 HTTP API 不带 scope 仍走合成语料，本轮不改它。"""
    base, _, _, _ = server
    with httpx.Client(base_url=base, timeout=10) as c:
        j = c.get("/api/rag/search", params={"q": "轨迹规划"}, headers=TEACHER).json()
    assert j.get("local_substitute") is True
    assert "scope" not in j


# =========================================================================== #
# R2 —— 显式旧语料回退（可控、可回滚、失败关闭）
# =========================================================================== #
def test_r2_resolve_source_priority_and_fail_closed(library_db):
    assert resolve_rag_source() == "library"
    assert resolve_rag_source(use_rag=True) == "synthetic"
    assert resolve_rag_source(use_rag=False) == "none"
    assert resolve_rag_source(rag_source="synthetic") == "synthetic"
    assert resolve_rag_source(rag_source="none") == "none"
    assert resolve_rag_source(env={"V2_RAG_SOURCE": "synthetic"}) == "synthetic"
    # 显式构造参数 > 环境变量
    assert resolve_rag_source(rag_source="library",
                              env={"V2_RAG_SOURCE": "synthetic"}) == "library"
    assert VALID_RAG_SOURCES == ("library", "synthetic", "none")
    with pytest.raises(ContractError) as ei:
        resolve_rag_source(rag_source="bogus")
    assert ei.value.fail_code == FailCode.FAIL_SCHEMA
    assert "fail closed" in json.dumps(ei.value.detail)
    # 三种来源构造出的服务类型正确
    assert isinstance(build_rag_service("library", _ctx_a(), db_path=library_db,
                                        material_scope=internal_scope("test-legacy-baseline")),
                      RealLibraryRAGService)
    assert isinstance(build_rag_service("synthetic", _ctx_a(),
                                        material_scope=internal_scope("test-legacy-baseline")), CourseRAGService)
    assert build_rag_service("none", _ctx_a(), material_scope=internal_scope("test-legacy-baseline")) is None
    with pytest.raises(ContractError) as ei2:
        build_rag_service("bogus", _ctx_a(), material_scope=internal_scope("test-legacy-baseline"))
    assert ei2.value.fail_code == FailCode.FAIL_SCHEMA


def test_r2_explicit_synthetic_rollback_works_over_http(tmp_path, monkeypatch, library_db):
    app = _app(tmp_path, monkeypatch, library_db, tag="syn", use_rag=True)
    assert app.rag_source == "synthetic"
    with _running(app) as base:
        with httpx.Client(base_url=base, timeout=10) as c:
            assert c.get("/api/health").json()["rag_source"] == "synthetic"
            j = _turn(c, "T-SYN", "轨迹规划如何理解")
    assert j["rag_source"] == "synthetic"
    assert j["intent"] == "ASK_STEP_KNOWLEDGE"
    assert "synthetic/" in j["answer"], "旧 CH-SYN-* 语料必须仍然工作"
    assert "REAL-" not in json.dumps(j, ensure_ascii=False)


def test_r2_explicit_none_rollback_uses_business_stub(tmp_path, monkeypatch, library_db):
    app = _app(tmp_path, monkeypatch, library_db, tag="none", rag_source="none")
    assert app.rag_source == "none"
    with _running(app) as base:
        with httpx.Client(base_url=base, timeout=10) as c:
            assert c.get("/api/health").json()["rag_source"] == "none"
            j = _turn(c, "T-NONE", "轨迹规划如何理解")
    assert j["rag_source"] == "none"
    assert j["rag_citations"] == []
    assert "REAL-" not in json.dumps(j, ensure_ascii=False)
    assert "CH-SYN" not in json.dumps(j, ensure_ascii=False)


def test_r2_env_override_selects_source_for_dev_test(tmp_path, monkeypatch, library_db):
    monkeypatch.setenv("V2_LIBRARY_DB", library_db)
    monkeypatch.setenv("V2_LIBRARY_EXPORTS", str(tmp_path / "exports-env"))
    monkeypatch.setenv("V2_RAG_SOURCE", "none")
    app = V2Application(str(tmp_path / "biz-env.db"), str(tmp_path / "ckpt-env.db"),
                        str(tmp_path / "trace-env.jsonl"))
    assert app.rag_source == "none", "dev/test 环境可单独指定检索来源"
    assert app.health()["rag_source"] == "none"


# =========================================================================== #
# R3 —— 不同学生之间的课程与资料权限边界
# =========================================================================== #
def test_r3_per_student_derived_task_version_allowlist(library_db):
    a = RealLibraryRAGService(_ctx_a(), db_path=library_db, material_scope=internal_scope("test-legacy-baseline"))
    b = RealLibraryRAGService(_ctx_b(), db_path=library_db, material_scope=internal_scope("test-legacy-baseline"))
    assert a._allowed_task_versions == frozenset({TV_A})
    # DELIVERY-01 / D7：C2-SYN 现在有**两个**注册版本：
    #   * TV-SYN-C2-001      —— 合法课次（有发布行，演示会话绑定它）
    #   * TV-SYN-OTHER-CLASS —— 负例版本（仅证明「错误课次不被命中」，不发布）
    # 班级层白名单是「注册关系」而不是「发布状态」，因此两者都在这里出现；
    # 发布资格由 _authorize_published 单独判定（见 D6）。这个断言如实反映分离结果。
    assert b._allowed_task_versions == frozenset({TV_B, "TV-SYN-C2-001"}), (
        "C2 的班级层白名单应包含负例版本与新的合法课次；实际 %r"
        % (sorted(b._allowed_task_versions),))
    assert a._allowed_task_versions != b._allowed_task_versions
    # 跨 task_version 使用一律 FAIL_AUTHZ（服务端注入的 class_scope_ids 推导）
    with pytest.raises(ContractError) as ea:
        a.search("示教器", TV_B)
    assert ea.value.fail_code == FailCode.FAIL_AUTHZ
    with pytest.raises(ContractError) as eb:
        b.search("示教器", TV_A)
    assert eb.value.fail_code == FailCode.FAIL_AUTHZ
    # 各自白名单内可用；空 scope 推导为空集合 -> FAIL_AUTHZ
    empty = TrustedContext.from_session("U-NONE", "student", SYN["tenant"],
                                        [], "TRC-E", "REQ-E")
    ce = RealLibraryRAGService(empty, db_path=library_db, material_scope=internal_scope("test-legacy-baseline"))
    assert ce._allowed_task_versions == frozenset()
    with pytest.raises(ContractError) as ec:
        ce.search("示教器", TV_A)
    assert ec.value.fail_code == FailCode.FAIL_AUTHZ


def test_r3_identity_and_source_cannot_be_overridden_by_request(server):
    base, _, _, _ = server
    with httpx.Client(base_url=base, timeout=10) as c:
        forged = _post(c, "T-FORGE", "示教器怎么理解",
                       user_id="U-SYN-B", class_scope_ids=["C2-SYN"])
        assert forged.status_code == 400
        fj = forged.json()
        assert fj["fail_code"] == "FAIL_SCHEMA"
        assert "class_scope_ids" in fj["detail"]["leaked_identity_fields"]
        # rag_source 是系统配置，不读请求体
        j = _turn(c, "T-SRC", "示教器怎么理解", rag_source="synthetic",
                  scope="synthetic", V2_RAG_SOURCE="synthetic")
        assert j["rag_source"] == "library"
        # task_version_id 同样服务端注入，客户端伪造不会改变授权结果
        j2 = _turn(c, "T-TV", "示教器怎么理解", task_version_id=TV_B)
        assert j2["rag_source"] == "library"
        assert j2["error_code"] in (None, "")
        assert all(x["sensitive_status"] == "SAFE" for x in j2["rag_citations"])
        # 学生 B 的会话也拿不到合成资料、也拿不到非 SAFE 资料
        jb = _turn(c, "T-SB", "示教器怎么理解", headers=SB)
        assert jb["rag_source"] == "library"
        assert "CH-SYN" not in json.dumps(jb, ensure_ascii=False)
        assert all(x["sensitive_status"] == "SAFE" for x in jb["rag_citations"])


def test_r3_no_external_egress_for_unreviewed_material(server):
    assert "external_model" not in ALLOWED_BY_DEFAULT
    assert can_send_external("SAFE") is True
    for status in ("NEEDS_REVIEW", "BLOCKED", "BLOCKED:bank_card", "未检查"):
        assert can_send_external(status) is False
    base, _, _, _ = server
    with httpx.Client(base_url=base, timeout=10) as c:
        assert c.get("/api/library/sensitive", headers=SA).status_code == 403


# =========================================================================== #
# R4 —— NEEDS_REVIEW / BLOCKED / 未检查 / pending / 未授权根 不进普通检索
# =========================================================================== #
def test_r4_agent_service_excludes_non_safe_unindexed_and_bad_root(library_db):
    svc = RealLibraryRAGService(_ctx_a(), db_path=library_db, material_scope=internal_scope("test-legacy-baseline"))
    res = svc.search("示教器", TV_A, top_k=10)
    ids = [x["doc_id"] for x in res["citations"]]
    assert ids == ["doc_ok"], ids
    assert all(x["sensitive_status"] == "SAFE" for x in res["citations"])
    assert all(x["extract_status"] == "indexed" for x in res["citations"])
    assert all(x["source_root"] in AUTHORIZED_ROOTS for x in res["citations"])
    assert svc.last_search["rag_source"] == "library"


def test_r4_standalone_rag_library_is_safe_only(server):
    base, _, _, _ = server
    with httpx.Client(base_url=base, timeout=10) as c:
        j = c.get("/api/rag/library", params={"q": "示教器", "limit": 20},
                  headers=SA).json()
        # scope=library 显式入口同样是 SAFE-only
        j2 = c.get("/api/rag/search",
                   params={"q": "示教器", "scope": "library", "limit": 20},
                   headers=SA).json()
    chunks = j["chunks"]
    assert chunks
    assert all(x["sensitive_status"] == "SAFE" for x in chunks)
    assert all(x["extract_status"] == "indexed" for x in chunks)
    got = {x["doc_id"] for x in chunks}
    for forbidden in ("doc_review", "doc_blocked", "doc_unchecked", "doc_pending"):
        assert forbidden not in got, forbidden + " 进入了面向学生的普通检索"
    assert "doc_ok" in got
    assert j2["real"] is True and j2["scope"] == "library"
    assert all(x["sensitive_status"] == "SAFE" for x in j2["result"]["chunks"])


def test_r4_teacher_search_still_sees_all_statuses(server):
    """敏感筛查规则未改：教师端仍可浏览全部标注状态（有冻结回归锁住）。"""
    base, _, _, _ = server
    with httpx.Client(base_url=base, timeout=10) as c:
        j = c.get("/api/library/search", params={"q": "示教器", "limit": 20},
                  headers=TEACHER).json()
    got = {x["doc_id"] for x in j["contexts"]}
    assert "doc_ok" in got
    assert "doc_blocked" in got, "教师端既有行为不能因 safe_only 而退化"


# =========================================================================== #
# R5 —— 引用可回查原始文档及页码；伪造引用一律 NOT_FOUND_FABRICATED
# =========================================================================== #
def test_r5_citations_traceable_to_original_doc_and_page(server, library_db):
    base, _, _, _ = server
    with httpx.Client(base_url=base, timeout=10) as c:
        j = _turn(c, "T-R5", "示教器怎么理解")
    ch = j["rag_citations"][0]
    assert ch["chunk_id"] == "REAL-doc_ok-1"
    assert ch["doc_id"] == "doc_ok"
    assert ch["rel_path"].endswith("示例.pptx")
    assert ch["unit_index"] == 1
    assert ch["slide_index"] == 1
    assert ch["source_path"].endswith("示例.pptx")
    assert ch["retrieval_copy_path"].endswith("示例.pptx")
    assert ch["source_type"] == "original_presentation"
    assert ch["is_converted_copy"] is False
    assert ch["locator"] == "第1张幻灯片（unit_index=1）"
    assert "示教器" in ch["context_text"]
    assert ch["sensitive_status"] == "SAFE"
    # 独立 HTTP 入口按同一 (doc_id, unit_index) 回查得到一致来源
    with httpx.Client(base_url=base, timeout=10) as c:
        lib = c.get("/api/rag/library", params={"q": "示教器"}, headers=SA).json()
    same = [x for x in lib["chunks"] if x["chunk_id"] == "REAL-doc_ok-1"]
    assert same and same[0]["source_path"] == ch["source_path"]
    assert same[0]["unit_index"] == ch["unit_index"]
    # Agent 主图的 verify_citations：真实 id 回读成功，伪造/非 SAFE 一律失败
    svc = RealLibraryRAGService(_ctx_a(), db_path=library_db, material_scope=internal_scope("test-legacy-baseline"))
    ok = svc.verify_citations(["REAL-doc_ok-1"])
    assert ok["all_resolved"] is True
    assert ok["per_id"] == {"REAL-doc_ok-1": "RESOLVED"}
    bad = svc.verify_citations(["REAL-doc_ok-1", "REAL-doc_nope-999",
                                "REAL-doc_blocked-1", "CH-SYN-002"])
    assert bad["all_resolved"] is False
    assert bad["reason"] == "UNRESOLVED_REAL_CITATIONS"
    assert bad["per_id"]["REAL-doc_ok-1"] == "RESOLVED"
    assert bad["per_id"]["REAL-doc_nope-999"] == "NOT_FOUND_FABRICATED"
    assert bad["per_id"]["REAL-doc_blocked-1"] == "NOT_FOUND_FABRICATED"
    assert bad["per_id"]["CH-SYN-002"] == "NOT_FOUND_FABRICATED"


def test_r5_agent_main_graph_verifies_real_citations(server):
    """HIT 答案能生成，本身即证明 verify_citations 已在主图中真实回读。"""
    base, _, _, _ = server
    with httpx.Client(base_url=base, timeout=10) as c:
        j = _turn(c, "T-R5B", "示教器怎么理解")
    assert j["error_code"] in (None, "")
    assert "无已授权依据" not in j["answer"]
    assert "依据当前课次已授权资料" in j["answer"]


# =========================================================================== #
# R6 —— Office 转换副本来源追溯正确（不冒充原始 PPT/Word）
# =========================================================================== #
def test_r6_office_conversion_copy_provenance_in_agent_answer(server):
    base, _, _, _ = server
    with httpx.Client(base_url=base, timeout=10) as c:
        j = _turn(c, "T-R6", "二极管转换副本怎么理解")
    assert j["intent"] == "ASK_STEP_KNOWLEDGE"
    assert j["rag_citations"], "转换副本必须能作为真实引用进入 Agent 主图"
    ch = [x for x in j["rag_citations"] if x["doc_id"] == "doc_conv"]
    assert ch, "应命中 Office 转换副本"
    ch = ch[0]
    assert ch["is_converted_copy"] is True
    assert ch["source_type"] == "office_conversion_copy"
    assert ch["original_path"] and ch["original_path"].endswith(".ppt")
    assert ch["retrieval_copy_path"].endswith(".pdf")
    assert ch["source_path"].endswith(".ppt")
    assert ch["page_index"] == 2
    assert ch["locator"].startswith("第2页")
    assert ch["title"].startswith("【转换副本】")
    assert "转换副本" in ch["rel_path"]
    assert any("转换副本" in w for w in ch["conversion_warnings"])
    assert "【转换副本】" in j["answer"]
    assert "原件" in ch["source_path"] or ch["original_path"].endswith(".ppt")


def test_r6_office_conversion_copy_provenance_standalone(server):
    base, _, _, _ = server
    with httpx.Client(base_url=base, timeout=10) as c:
        j = c.get("/api/rag/library", params={"q": "二极管 转换副本"},
                  headers=SA).json()
    ch = [x for x in j["chunks"] if x["doc_id"] == "doc_conv"]
    assert ch
    ch = ch[0]
    assert ch["chunk_id"] == "REAL-doc_conv-2"
    assert ch["is_converted_copy"] is True
    assert ch["source_type"] == "office_conversion_copy"
    assert ch["original_path"].endswith(".ppt")
    assert ch["retrieval_copy_path"].endswith(".pdf")
    assert ch["title"].startswith("【转换副本】")
    assert ch["locator"].startswith("第2页")
    assert ch["conversion_warnings"]


# =========================================================================== #
# R7 —— 真实库未命中：任务书兜底，绝不引用合成资料
# =========================================================================== #
def test_r7_real_miss_falls_back_to_taskbook_not_synthetic(server):
    base, _, _, _ = server
    with httpx.Client(base_url=base, timeout=10) as c:
        j = _turn(c, "T-R7", "QXZZVNV怎么理解")
    assert j["intent"] == "ASK_STEP_KNOWLEDGE"
    assert j["rag_source"] == "library"
    assert j["retrieval_status"] == "MISS_TASKBOOK_FALLBACK"
    assert j["data_source"] == "current_task_book"
    assert j["failure_kind"] == "RETRIEVAL_MISS"
    assert j["error_code"] == "FAIL_LLM_ROUTE"
    assert "任务书" in j["answer"]
    assert "不是检索到的资料片段" in j["answer"]
    assert j["rag_citations"] == []
    assert "CH-SYN" not in json.dumps(j, ensure_ascii=False)
    assert "synthetic/" not in json.dumps(j, ensure_ascii=False)
    assert "REAL-" not in json.dumps(j, ensure_ascii=False)


def test_r7_service_miss_never_returns_synthetic_ids(library_db):
    svc = RealLibraryRAGService(_ctx_a(), db_path=library_db, material_scope=internal_scope("test-legacy-baseline"))
    res = svc.search("QXZZVNV怎么理解", TV_A)
    assert res["citations"] == []
    assert res["resolved"] is False
    assert res["reason"] == "NO_AUTHORIZED_EVIDENCE"
    assert res["data_source"] == "none"
    assert res["rag_source"] == "library"
    assert "CH-SYN" not in json.dumps(res, ensure_ascii=False)
    assert "synthetic" not in json.dumps(res, ensure_ascii=False)
    # 回退到合成语料必须显式配置：默认解析绝不产出 synthetic
    assert resolve_rag_source() == "library"
    assert resolve_rag_source(use_rag=True) == "synthetic"


# =========================================================================== #
# R8 —— 真实库不可用：明确错误 + 可观测状态，不静默回退
# =========================================================================== #
def test_r8_missing_library_service_fails_explicitly(tmp_path):
    missing = str(tmp_path / "nope.db")
    svc = RealLibraryRAGService(_ctx_a(), db_path=missing, material_scope=internal_scope("test-legacy-baseline"))
    assert svc.available() is False
    assert library_available(missing) is False
    with pytest.raises(ContractError) as ei:
        svc.search("示教器", TV_A)
    assert ei.value.fail_code == FailCode.FAIL_DB
    assert "不会改用合成资料冒充真实引用" in ei.value.message
    assert ei.value.detail["library_available"] is False


def test_r8_missing_library_http_gives_observable_error(tmp_path, monkeypatch):
    missing = str(tmp_path / "does-not-exist" / "library.db")
    app = _app(tmp_path, monkeypatch, missing, tag="missing")
    assert app.health()["rag_library_available"] is False
    with _running(app) as base:
        with httpx.Client(base_url=base, timeout=10) as c:
            r = _post(c, "T-R8", "示教器怎么理解")
            assert r.status_code == 200 and r.json()["ok"] is True
            j = r.json()
    assert j["rag_source"] == "library", "不可用不能悄悄切到 synthetic/none"
    assert j["rag_library_available"] is False
    assert j["error_code"] == "FAIL_DB"
    assert j["retrieval_status"] == "REAL_LIBRARY_UNAVAILABLE"
    assert j["data_source"] == "none"
    assert j["failure_kind"] == "REAL_LIBRARY_UNAVAILABLE"
    assert "no synthetic fallback" in j["failure_reason"]
    assert "不会改用合成资料冒充真实引用" in j["answer"]
    assert j["rag_citations"] == []
    assert "CH-SYN" not in json.dumps(j, ensure_ascii=False)
    assert "synthetic/" not in json.dumps(j, ensure_ascii=False)


def test_r8_missing_library_standalone_503_and_bare_search_unaffected(tmp_path, monkeypatch):
    missing = str(tmp_path / "does-not-exist" / "library.db")
    app = _app(tmp_path, monkeypatch, missing, tag="missing2")
    with _running(app) as base:
        with httpx.Client(base_url=base, timeout=10) as c:
            r = c.get("/api/rag/library", params={"q": "示教器"}, headers=TEACHER)
            assert r.status_code == 503
            assert r.json()["error"]["code"] == "FAIL_NOT_FOUND"
            # 独立合成 API 与真实库是否可用无关，冻结行为不变
            bare = c.get("/api/rag/search", params={"q": "轨迹规划"},
                         headers=TEACHER).json()
            assert bare.get("local_substitute") is True
            assert "scope" not in bare


# =========================================================================== #
# R9 —— 冻结契约不回归（业务流程 / AgentState / 图结构）
# =========================================================================== #
def test_r9_frozen_contracts_unchanged(tmp_path, library_db, server):
    assert set(AgentState.__annotations__) == {
        "intent", "training_run_id", "task_version_id", "evidence_refs",
        "pending_proposal", "error_code", "node_exec_info",
    }
    assert len(list(FailCodeEnum)) == 10
    # 三种 rag_service 模式编译出的图节点集合完全一致（未重写 Agent / 未改 State）
    from src.persistence import (make_engine, make_session_factory, init_db as init_biz,
                                 seed_synthetic_p01, TrainingRepository)
    from src.tools.runtime import ToolRuntime
    from src.contracts import JsonlTraceSink
    eng = make_engine()
    sf = make_session_factory(eng)
    init_biz(eng, seed_synthetic_p01)
    runtime = ToolRuntime(ctx=_ctx_a(), repo=TrainingRepository(sf),
                          trace=JsonlTraceSink(str(tmp_path / "gtrace.jsonl")))
    nodes_real = set(build_graph(runtime,
                     rag_service=RealLibraryRAGService(
                         _ctx_a(), db_path=library_db,
                         material_scope=internal_scope("test-legacy-baseline"))
                     ).get_graph().nodes)
    nodes_syn = set(build_graph(runtime,
                    rag_service=CourseRAGService(build_syn_index(), _ctx_a())).get_graph().nodes)
    nodes_none = set(build_graph(runtime, rag_service=None).get_graph().nodes)
    assert nodes_real == nodes_syn == nodes_none
    assert "ask_step_knowledge" in nodes_real and "verify_citations" in nodes_real
    # 既有业务资料桩 /api/materials 仍是 EV-SYN-*
    base, _, _, _ = server
    with httpx.Client(base_url=base, timeout=10) as c:
        m = c.get("/api/materials", headers=SA).json()
    assert "EV-SYN-" in json.dumps(m, ensure_ascii=False)
    # 任务书兜底仍可作答（原有 AskStepKnowledge 回归）
    with httpx.Client(base_url=base, timeout=10) as c:
        t = _turn(c, "T-R9", "QXZZVNV怎么理解")
    assert "任务书" in t["answer"]


# =========================================================================== #
# R10 —— 真实 HTTP 证据（非 Mock）；PostgreSQL 无凭证时诚实 NOT PERFORMED
# =========================================================================== #
def test_r10_real_http_wire_response_not_mock(server):
    base, _, _, _ = server
    with httpx.Client(base_url=base, timeout=10) as c:
        r = c.get("/api/health")
        assert "application/json" in r.headers.get("content-type", "")
        assert r.headers.get("content-length") == str(len(r.content))
        # 同一 thread_id 的第二轮 turn 走真实持久 checkpoint，不是桩函数
        first = _post(c, "T-R10", "示教器怎么理解")
        assert first.status_code == 200
        second = c.post("/api/agent/turn", headers=SA,
                        json={"mode": "turn", "thread_id": "T-R10",
                              "message": "示教器怎么理解"}).json()
        assert second["ok"] is True and second["thread_id"] == "T-R10"


def test_r10_postgresql_integration_gate_is_honest():
    """不得用 SQLite/回环结果冒充 PostgreSQL 集成证据。

    仓库既有约定见 tests/integration/test_pg_web_flow.py:38-45 与
    reports/phase-01/test-evidence/round10-pg-evidence.md。
    """
    dsn = os.environ.get("V2_PG_MIG_DSN", "")
    if not dsn:
        pytest.skip("real PostgreSQL integration gated: V2_PG_MIG_DSN not set "
                    "-> NOT PERFORMED (SQLite/loopback results are NOT PostgreSQL evidence)")
    assert dsn.startswith(("postgresql://", "postgresql+psycopg://"))
