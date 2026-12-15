"""RAG-REAL-AUTHZ-02 —— HTTP 层「班级资料隔离」验收测试（真实服务器 + 真实 SQLite）。

这份测试跑的是**真实 HTTP**：真实 ThreadingHTTPServer（127.0.0.1 回环）+ httpx +
真实 V2Application + 真实 SQLite（迷你真实库，表结构/FTS/溯源字段与
assets/real/library.db 完全一致），不使用 Mock、不替换业务函数。

覆盖任务书验收第 1-10 条（编号 A1-A10）：
  A1  一班学生能检索到本班已授权课程的真实资料（/api/agent/turn + /api/rag/library）
  A2  二班检索一班独有资料 0 命中，响应里不出现一班的 doc_id / chunk_id
  A3  公共资料仅在 material_shares 显式授权下共享（两个班都能看到那一份）
  A4  SAFE ≠ 可访问：SAFE 且 indexed 但未授权的文档，对任何班都不可检索
  A5  未授权资料不进知识回答与引用（检索路径 + verify 回查路径）
  A6  直连 /api/library/documents|asset|image|reuse、/api/rag/library 不能绕过授权；
      越权与「不存在」必须返回同一响应形态（不泄漏存在性）
  A7  已授权资料仍能完成问答 → 证据回查 → 来源定位（不因加权限而废掉主链路）
  A8  旧检索回退（V2_RAG_SOURCE=synthetic / use_rag=True）与任务书兜底不回归
  A9  伪造身份字段 400 FAIL_SCHEMA；伪造/跨班引用 NOT_FOUND_FABRICATED
  A10 教师 /api/library/search 的既有可见性不回归，且教师不是全库放行

诚实声明：mini 库只放可精确断言的少量文件，不声称覆盖真实全量库（530 documents /
98,466 contexts）；本文件只声称覆盖**授权边界在 HTTP 入口上的强制位置**。
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
import warnings
from contextlib import contextmanager

warnings.filterwarnings("ignore", category=PendingDeprecationWarning)

import httpx
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.api.app import DEMO_SESSIONS, V2Application, make_server
from src.authz import resolve_material_scope
from src.contracts import TrustedContext
from src.library.db import init_db
from src.library.search import expand_for_fts
from src.persistence.seed import SYN, SAMPLE_SHARED_DOC_ID
from src.rag.library_service import RealLibraryRAGService

SA = {"X-Session-Token": "demo-student-a"}      # U-SYN-A / C1-SYN
SB = {"X-Session-Token": "demo-student-b"}      # U-SYN-B / C2-SYN
TEACHER = {"X-Session-Token": "demo-teacher-1"}  # U-SYN-T1 / C1-SYN

TV_A = "TV-SYN-001"
TV_B = "TV-SYN-OTHER-CLASS"
C2_TASK_VERSION = "TV-SYN-C2-001"

# --------------------------------------------------------------------------- #
# 迷你真实库的固定标识。共享 doc 必须用 seed 里那条真实 share id，
# 否则「显式共享 → 可见」这条链路根本触发不到。
# --------------------------------------------------------------------------- #
DOC_ELEC = "doc_api_elec"            # ELEC，仅 C1 有课程授权
DOC_ROBOP = "doc_api_robop"          # ROB-OP，仅 C2 有课程授权
DOC_SHARED = SAMPLE_SHARED_DOC_ID    # doc_df530d4ea4f229c3，显式公共共享（ELEC 课程）
DOC_UNAUTH = "doc_api_unauth"        # EXT-ONLY：SAFE + indexed，但无人被授权
DOC_REVIEW = "doc_api_review"        # ELEC / NEEDS_REVIEW（教师可见性回归用）

ASSET_ELEC = "img_api_elec"
ASSET_ROBOP = "img_api_robop"
ASSET_SHARED = "img_api_shared"

ALL_DOCS = (DOC_ELEC, DOC_ROBOP, DOC_SHARED, DOC_UNAUTH, DOC_REVIEW)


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
    png = _png_bytes()
    store = {}
    for aid in (ASSET_ELEC, ASSET_ROBOP, ASSET_SHARED):
        p = obj_dir / (aid + ".png")
        p.write_bytes(png)
        store[aid] = str(p)

    con = init_db(db_path)
    for root in ("电子技术", "工业机器人操作与编程"):
        con.execute(
            "INSERT INTO sources(root_name,root_path,school_year,permission,"
            " denied_permission,sensitive_check_status,authorization_status,"
            " authorized_at,authorization_ref,notes) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (root, "D:/sources/" + root, "2026-2027-1", '["local_read"]',
             '["modify"]', "未检查（按文件逐个检查）", "已授权（本地只读）",
             "2026-11-09 04:49:31+0800",
             "user-message-2026-11-09-v2-asset-authorization", "测试登记"))

    # did, root, rel_path, course_code, course_name, title, file_class, ext,
    # extract_status, sensitive_status
    docs = [
        (DOC_ELEC, "电子技术", "PPT/第1周/示教器.pptx", "ELEC", "电子技术",
         "第1周 示教器组成", "slide", ".pptx", "indexed", "SAFE"),
        (DOC_ROBOP, "工业机器人操作与编程", "PPT/第2周/夹爪.pdf", "ROB-OP",
         "工业机器人操作与编程", "第2周 夹爪装配", "document", ".pdf",
         "indexed", "SAFE"),
        (DOC_SHARED, "电子技术", "共享/公共安全讲义.pptx", "ELEC", "电子技术",
         "公共安全讲义", "slide", ".pptx", "indexed", "SAFE"),
        (DOC_UNAUTH, "电子技术", "外部/外购讲义.pptx", "EXT-ONLY", "外部课程",
         "外购讲义", "slide", ".pptx", "indexed", "SAFE"),
        (DOC_REVIEW, "电子技术", "教案/待复核.docx", "ELEC", "电子技术",
         "待复核教案", "document", ".docx", "indexed", "NEEDS_REVIEW"),
    ]
    for (did, root, rel, code, name, title, cls, ext, extract, sens) in docs:
        slides = 1 if cls == "slide" else 0
        con.execute(
            "INSERT INTO documents(doc_id,source_root,rel_path,abs_path,file_class,ext,"
            "size_bytes,mtime,sha256,course_code,course_name,title,slide_count,page_count,"
            "image_occurrences,unique_images,extract_status,sensitive_status,sensitive_hits,"
            "warnings,indexed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (did, root, rel, "D:/sources/" + root + "/" + rel, cls, ext, 1024,
             "2026-11-01T00:00:00", "sha-" + did, code, name, title, slides, 0, 0, 0,
             extract, sens, "[]", "[]", "2026-11-09T00:00:00"))

    bodies = {
        DOC_ELEC: "示教器急停按钮与手动操纵杆，操作前先做安全确认。",
        DOC_ROBOP: "夹爪气缸装配与气路检查，断电挂牌后再动手。",
        DOC_SHARED: "安全帽与防护眼镜佩戴要求，进入实训区必须穿戴。",
        DOC_UNAUTH: "外购保密讲义，未获任何班级授权。",
        DOC_REVIEW: "待复核教案批注，敏感检查未通过审核。",
    }
    for did in ALL_DOCS:
        title = [d[5] for d in docs if d[0] == did][0]
        kind = "slide" if did in (DOC_ELEC, DOC_SHARED, DOC_UNAUTH) else "document"
        body = bodies[did]
        con.execute(
            "INSERT INTO contexts(context_id,doc_id,unit_index,unit_kind,heading,body_text,"
            "notes_text,prev_heading,next_heading,section,char_count)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("ctx_" + did, did, 1, kind, title, body, "", "课程导入", "下一节",
             "第一章 " + title, len(body)))
        con.execute(
            "INSERT INTO assets_fts(doc_id,unit_index,heading,body,notes,kp,label)"
            " VALUES(?,?,?,?,?,?,?)",
            (did, 1, expand_for_fts(title), expand_for_fts(body), "",
             expand_for_fts(title), title))

    for aid, did, heading in ((ASSET_ELEC, DOC_ELEC, "示教器组成"),
                              (ASSET_ROBOP, DOC_ROBOP, "夹爪装配"),
                              (ASSET_SHARED, DOC_SHARED, "公共安全讲义")):
        con.execute(
            "INSERT INTO assets(asset_id,sha256,ext,content_type,byte_count,width_px,"
            "height_px,store_path,first_doc_id,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (aid, "sha-" + aid, ".png", "image/png", len(png), 64, 48,
             store[aid], did, "2026-11-09T00:00:00"))
        con.execute(
            "INSERT INTO occurrences(occurrence_id,doc_id,asset_id,slide_index,page_index,"
            "paragraph_index,z_order,size_kind,shape_name) VALUES(?,?,?,?,?,?,?,?,?)",
            ("occ_" + aid, did, aid, 1, None, None, 1, "large", "Picture 1"))
        con.execute(
            "INSERT INTO annotations(annotation_id,asset_id,doc_id,slide_index,method,"
            "model,label,description,teaching_use,confidence,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("ann_" + aid, aid, did, 1, "local_rule", "rules-v1", heading,
             heading + "示意图", "讲解时可直接使用", 0.5, "2026-11-09T00:00:00"))
        con.execute("INSERT INTO knowledge_points(asset_id,point,source) VALUES(?,?,?)",
                    (aid, heading, "context"))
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
    # Keep the seeded SQLite users and grants isolated from the PG integration job.
    for name in ("V2_PG_CORE_DSN", "V2_PG_BIZ_DSN", "V2_PG_CKPT_DSN"):
        monkeypatch.delenv(name, raising=False)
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


@pytest.fixture()
def published_c2_server(server):
    """Give the second class a valid current task in the core registry."""
    from src.persistence.models import PublishedTaskRow

    _, app, _, _ = server
    with app.Session() as session:
        session.add(PublishedTaskRow(
            task_version_id=C2_TASK_VERSION,
            published_task_id="PT-SYN-C2-001",
            task_id="TASK-SYN-C2-001",
            class_id=SYN["class_2"],
            tenant_id=SYN["tenant"],
            course_code="ROB-OP",
            goal="二班轨迹规划练习",
            steps_json=json.dumps([
                {"step_no": 1, "title": "确认工件坐标系", "detail": "检查当前课次任务书"},
            ], ensure_ascii=False),
            status="published",
            version=1,
        ))
        session.commit()
    return server


def _post(c, tid, message, headers=SA, **extra):
    body = {"mode": "start", "thread_id": tid, "message": message}
    body.update(extra)
    return c.post("/api/agent/turn", headers=headers, json=body)


def _turn(c, tid, message, headers=SA, **extra):
    return _post(c, tid, message, headers=headers, **extra).json()


def _chunk_doc_ids(payload) -> set:
    """从 /api/rag/library 的 chunks 里取 doc_id 集合。"""
    return {str(x.get("doc_id")) for x in (payload.get("chunks") or [])}


def _citation_ids(turn_json) -> list:
    return [str(x.get("chunk_id")) for x in (turn_json.get("rag_citations") or [])]


def _ctx_from_demo(token: str) -> TrustedContext:
    d = DEMO_SESSIONS[token]
    return TrustedContext.from_session(d["user_id"], d["role"], SYN["tenant"],
                                       d["class_scope_ids"], "TRC-API", "REQ-API")


# =========================================================================== #
# A1 —— 一班能检索到本班已授权课程的真实资料（检索路径 + 问答路径）
# =========================================================================== #
def test_a1_class_one_retrieves_its_authorized_material(server):
    base, _, _, _ = server
    with httpx.Client(base_url=base, timeout=15) as c:
        r = c.get("/api/rag/library", params={"q": "示教器"}, headers=SA)
        assert r.status_code == 200
        j = r.json()
        assert j["ok"] and j["real"] is True
        assert DOC_ELEC in _chunk_doc_ids(j), "一班必须能检索本班已授权课程的真实片段"
        chunk = [x for x in j["chunks"] if x["doc_id"] == DOC_ELEC][0]
        # 来源可定位：chunk_id 可回查、rel_path/locator 指向原始课件
        assert str(chunk["chunk_id"]).startswith("REAL-" + DOC_ELEC + "-")
        assert chunk["rel_path"].endswith("示教器.pptx")
        assert chunk["locator"]

        t = _turn(c, "T-A1", "示教器怎么理解")
    assert t["ok"] is True
    assert t["intent"] == "ASK_STEP_KNOWLEDGE"
    assert t["rag_source"] == "library"
    assert t["retrieval_status"] == "HIT"
    assert t["data_source"] == "authorized_course_material"
    ids = _citation_ids(t)
    assert ids and all(i.startswith("REAL-" + DOC_ELEC + "-") for i in ids)
    assert "依据当前课次已授权资料" in t["answer"]


# =========================================================================== #
# A2 —— 二班检索一班独有资料：0 命中，且响应里不出现一班的 doc_id
# =========================================================================== #
def test_a2_class_two_cannot_retrieve_class_one_material(published_c2_server):
    base, _, _, _ = published_c2_server
    with httpx.Client(base_url=base, timeout=15) as c:
        r = c.get("/api/rag/library", params={"q": "示教器"}, headers=SB)
        assert r.status_code == 200, "越权检索不得 403（403 本身就是命中证据）"
        j = r.json()
        assert j["chunks"] == [], "二班对一班的独有资料必须 0 命中"
        assert DOC_ELEC not in r.text, "响应体不得出现一班的 doc_id"

        t = _turn(c, "T-A2", "示教器怎么理解", headers=SB)
    assert t["ok"] is True
    assert _citation_ids(t) == []
    assert t["data_source"] != "authorized_course_material"
    assert t["rag_task_version_id"] == C2_TASK_VERSION
    assert t["error_code"] == "FAIL_LLM_ROUTE"
    assert t["retrieval_status"] in ("MISS_NO_MATCH", "MISS_TASKBOOK_FALLBACK")
    assert t["failure_kind"] == "RETRIEVAL_MISS"
    assert DOC_ELEC not in json.dumps(t, ensure_ascii=False)
    assert "REAL-" + DOC_ELEC not in json.dumps(t, ensure_ascii=False)


# =========================================================================== #
# A3 —— 公共资料仅在显式 material_shares 授权下共享
# =========================================================================== #
def test_a3_shared_material_is_visible_to_both_classes_via_explicit_share(server):
    base, _, _, _ = server
    with httpx.Client(base_url=base, timeout=15) as c:
        for headers, who in ((SA, "一班"), (SB, "二班")):
            j = c.get("/api/rag/library", params={"q": "安全帽"}, headers=headers).json()
            assert DOC_SHARED in _chunk_doc_ids(j), who + " 必须看到显式共享的公共资料"
    # 反向：共享只覆盖那一份，共享文档所在课程的其它文档不会跟着变成公共资料。
    with httpx.Client(base_url=base, timeout=15) as c:
        j = c.get("/api/rag/library", params={"q": "示教器"}, headers=SB).json()
        assert DOC_ELEC not in _chunk_doc_ids(j), \
            "share 只授权单文档，不得把该文档所在课程整门变成公共课"


# =========================================================================== #
# A4 —— SAFE ≠ 可访问：SAFE + indexed 但未授权的文档对任何班都不可检索
# =========================================================================== #
def test_a4_safe_status_alone_does_not_grant_access(server, library_db):
    """SAFE 是「内容安全」，不是「对谁可见」。两者绝不能混为一谈。

    前提用**直连库**证明（库内容事实），可见性用**端点行为**证明（授权事实）。
    刻意不用「教师能搜到 → 所以它在库里」来当前提：那等于反向索要一次放宽。
    """
    base, live_app, _, _ = server

    # ---- 前提（库内容事实）：这份文档真的存在、SAFE、已索引、只缺授权 ----
    con = sqlite3.connect(str(library_db))
    try:
        row = con.execute(
            "select sensitive_status, extract_status, course_code from documents"
            " where doc_id=?", (DOC_UNAUTH,)).fetchone()
    finally:
        con.close()
    assert row == ("SAFE", "indexed", "EXT-ONLY"),         "前提不成立：DOC_UNAUTH 必须真实存在、SAFE、indexed，只有 course_code=EXT-ONLY 无人授权"

    # ---- 端点行为：任何身份都拿不到它 ----
    with httpx.Client(base_url=base, timeout=15) as c:
        for headers, who in ((SA, "一班"), (SB, "二班"), (TEACHER, "教师")):
            j = c.get("/api/rag/library", params={"q": "外购保密"}, headers=headers).json()
            assert DOC_UNAUTH not in _chunk_doc_ids(j), who + " 不得检索未授权的 SAFE 文档"
            assert DOC_UNAUTH not in json.dumps(j, ensure_ascii=False)

    # ---- 授权模型层再锁一次：SAFE≠可访问在 scope 上就必须成立 ----
    with live_app.Session() as session:
        teacher_scope = resolve_material_scope(session, _ctx_from_demo("demo-teacher-1"))
        assert "EXT-ONLY" not in teacher_scope.course_codes,             "教师也受班级 scope 约束：EXT-ONLY 不在其授权课程内"
        assert teacher_scope.admits_doc(DOC_UNAUTH, "EXT-ONLY") is False


# =========================================================================== #
# A5 —— 未授权资料不进知识回答与引用（检索 + verify 双路径）
# =========================================================================== #
def test_a5_unauthorized_material_never_enters_answer_or_citations(server):
    base, app, _, _ = server
    with httpx.Client(base_url=base, timeout=15) as c:
        t = _turn(c, "T-A5", "外购保密讲义讲了什么")
    assert t["ok"] is True
    assert _citation_ids(t) == [], "未授权资料不得成为引用"
    assert DOC_UNAUTH not in json.dumps(t, ensure_ascii=False)

    # verify 路径：即使手里有未授权 chunk 的 id，回查也必须失败（不区分不存在/无权）。
    with app.Session() as session:
        for token, tv in (("demo-student-a", TV_A), ("demo-student-b", TV_B)):
            ctx = _ctx_from_demo(token)
            scope = resolve_material_scope(session, ctx)
            svc = RealLibraryRAGService(ctx, db_path=app.library.db_path,
                                        material_scope=scope)
            res = svc.verify_citations(["REAL-%s-1" % DOC_UNAUTH])
            assert res["all_resolved"] is False
            assert res["per_id"]["REAL-%s-1" % DOC_UNAUTH] == "NOT_FOUND_FABRICATED"


# =========================================================================== #
# A6 —— 直连 library 路由不能绕过权限；越权与不存在不可区分
# =========================================================================== #
def test_a6_asset_and_image_denials_do_not_leak_existence(server):
    base, _, _, _ = server
    with httpx.Client(base_url=base, timeout=15) as c:
        for path in ("/api/library/asset", "/api/library/image"):
            denied = c.get(path, params={"asset_id": ASSET_ELEC}, headers=SB)
            missing = c.get(path, params={"asset_id": "img_nope_does_not_exist"},
                            headers=SB)
            assert denied.status_code == 404, path + " 越权必须 404，不能 403"
            assert missing.status_code == 404
            dj, mj = denied.json(), missing.json()
            assert dj["error"]["code"] == mj["error"]["code"] == "FAIL_NOT_FOUND"
            # 同一响应形态：把调用方自己传的 id 归一后必须完全一致
            dm = dj["error"]["message"].replace(ASSET_ELEC, "<ID>")
            mm = mj["error"]["message"].replace("img_nope_does_not_exist", "<ID>")
            assert dm == mm, "越权与不存在的响应体必须不可区分（否则泄漏存在性）"
            assert "rel_path" not in denied.text and "source_root" not in denied.text
            assert DOC_ELEC not in denied.text

        # 已授权的那一份仍然可用（不是把整条链路关死）
        ok = c.get("/api/library/asset", params={"asset_id": ASSET_ELEC}, headers=SA)
        assert ok.status_code == 200
        assert ok.json()["asset"]["rel_path"].endswith("示教器.pptx")


def test_a6_documents_listing_is_scope_filtered(server):
    base, _, _, _ = server
    with httpx.Client(base_url=base, timeout=15) as c:
        j = c.get("/api/library/documents", params={"limit": 500}, headers=SB).json()
        present = {d["doc_id"] for d in j["documents"]}
        assert DOC_ELEC not in present, "二班不得在文件盘点里看到一班的独有资料"
        assert DOC_ROBOP in present, "二班必须能看到本班已授权资料"
        assert DOC_UNAUTH not in present, "未授权资料不得出现在文件盘点"
        # total 必须按过滤后计，不能泄漏「本来有 N 个文件」
        assert j["total"] == len(j["documents"]), \
            "total 必须按授权过滤后计数（否则泄漏全库规模）"
        assert j["total"] < len(ALL_DOCS)


def test_a6_reuse_cannot_export_unauthorized_asset(server):
    base, _, _, _ = server
    with httpx.Client(base_url=base, timeout=15) as c:
        # 教师属于 C1-SYN：C2 独有的 ROB-OP 素材不在其授权范围内。
        r = c.post("/api/library/reuse", headers=TEACHER,
                   json={"asset_ids": [ASSET_ROBOP], "title": "越权复用"})
        assert r.status_code == 403, "教师也不得把跨班素材导出成课件"
        assert r.json()["error"]["code"] == "FAIL_AUTHZ"
        assert ASSET_ROBOP not in r.text or "越权复用" in r.text
        # 反向：本班授权素材仍然可以导出（功能不回归）
        ok = c.post("/api/library/reuse", headers=TEACHER,
                    json={"asset_ids": [ASSET_ELEC], "title": "本班复用"})
        assert ok.status_code == 200
        assert ok.json()["slides"] >= 1


def test_a6_rag_endpoints_cannot_bypass_scope(server):
    base, _, _, _ = server
    with httpx.Client(base_url=base, timeout=15) as c:
        for url in ("/api/rag/library", "/api/rag/search"):
            params = {"q": "示教器"}
            if url.endswith("/search"):
                params["scope"] = "library"
            r = c.get(url, params=params, headers=SB)
            assert r.status_code == 200, url + " 越权必须 200 + 空结果，不能 403"
            body = r.json()
            text = json.dumps(body, ensure_ascii=False)
            assert DOC_ELEC not in text
            if url.endswith("/library"):
                assert body["chunks"] == []
            else:
                assert body["result"]["chunks"] == []


# =========================================================================== #
# A7 —— 已授权资料仍能完成问答 → 证据回查 → 来源定位
# =========================================================================== #
def test_a7_authorized_flow_still_closes_the_loop(server):
    base, app, _, _ = server
    with httpx.Client(base_url=base, timeout=15) as c:
        t = _turn(c, "T-A7", "示教器怎么理解")
        assert t["retrieval_status"] == "HIT"
        ids = _citation_ids(t)
        assert ids
        cid = ids[0]
        # 证据回查：用 chunk_id 反解 doc_id / unit_index，回到真实库
        assert cid == "REAL-%s-1" % DOC_ELEC
        with app.Session() as session:
            ctx = _ctx_from_demo("demo-student-a")
            scope = resolve_material_scope(session, ctx)
            svc = RealLibraryRAGService(ctx, db_path=app.library.db_path,
                                        material_scope=scope)
            ver = svc.verify_citations(ids)
        assert ver["all_resolved"] is True
        assert ver["reason"] == "OK"
        # 来源定位：引用本身带可读的位置信息
        cit = t["rag_citations"][0]
        assert cit["rel_path"].endswith("示教器.pptx")
        assert cit["locator"]
        assert str(cit["chunk_id"]).startswith("REAL-")


# =========================================================================== #
# A8 —— 旧检索回退与既有流程不回归
# =========================================================================== #
def test_a8_synthetic_fallback_still_works(tmp_path, monkeypatch, library_db):
    app = _app(tmp_path, monkeypatch, library_db, tag="syn", rag_source="synthetic")
    with _running(app) as base:
        with httpx.Client(base_url=base, timeout=15) as c:
            t = _turn(c, "T-A8S", "示教器怎么理解")
    assert t["rag_source"] == "synthetic"
    assert "synthetic/" in t["answer"]
    assert all(not i.startswith("REAL-") for i in _citation_ids(t))


def test_a8_use_rag_true_still_uses_synthetic(tmp_path, monkeypatch, library_db):
    app = _app(tmp_path, monkeypatch, library_db, tag="urag", use_rag=True)
    with _running(app) as base:
        with httpx.Client(base_url=base, timeout=15) as c:
            t = _turn(c, "T-A8U", "示教器怎么理解")
    assert t["rag_source"] == "synthetic"
    assert "synthetic/" in t["answer"]


def test_a8_task_book_fallback_and_misses_stay_authorized(published_c2_server):
    """未命中走任务书兜底；即使命中，引用也只能来自二班被授权的那几份。

    注意：不允许断言「二班必然 MISS」——二班被授予 ROB-OP 课程，且公共讲义
    是显式共享给所有班级的，两者都可能包含「示教器」字样而合法命中。真正的
    不变量是「命中的东西必须在授权范围内」，而不是「一定不命中」。
    """
    base, _, _, _ = published_c2_server
    with httpx.Client(base_url=base, timeout=15) as c:
        t = _turn(c, "T-A8F", "示教器怎么理解", headers=SB)
    assert t["rag_task_version_id"] == C2_TASK_VERSION
    assert t["answer"], "未命中不得变成空回答（任务书兜底/明确说明二者之一）"
    assert t["error_code"] in (None, "", "FAIL_LLM_ROUTE")
    allowed = {DOC_ROBOP, DOC_SHARED}
    ids = _citation_ids(t)
    if t["retrieval_status"] == "HIT":
        assert ids
        for cid in ids:
            doc = cid[len("REAL-"):].rsplit("-", 1)[0]
            assert doc in allowed, "二班命中了一班独有资料: " + cid
        assert DOC_ELEC not in json.dumps(t, ensure_ascii=False)
    else:
        # V2-D02 / L1 第 3 层：同 A2，授权拒绝现在有更准确的标签
        # （NO_AUTHORIZED_MATERIAL），而不是被吞成"检索未命中"。
        assert t["retrieval_status"] in ("NO_AUTHORIZED_MATERIAL",
                                         "MISS_NO_MATCH", "MISS_TASKBOOK_FALLBACK")
        # 安全语义不变：没有引用就是没有引用。
        assert ids == []


# =========================================================================== #
# A9 —— 伪造身份字段 400；伪造/跨班引用 NOT_FOUND_FABRICATED
# =========================================================================== #
def test_unpublished_c2_task_preserves_gate_error(server):
    from src.persistence.models import PublishedTaskRow

    base, app, _, _ = server
    with app.Session() as session:
        assert session.query(PublishedTaskRow).filter_by(
            task_version_id=C2_TASK_VERSION).first() is None

    with httpx.Client(base_url=base, timeout=15) as client:
        result = _turn(client, "T-A2-UNPUBLISHED", "示教器怎么理解", headers=SB)

    assert result["rag_task_version_id"] == C2_TASK_VERSION
    assert result["error_code"] == "FAIL_NOT_FOUND"
    assert result["rag_publish_check"]["reason"] == "NOT_PUBLISHED"
    assert result["rag_citations"] == []
    assert result["failure_kind"] != "RETRIEVAL_MISS"


def test_a9_identity_fields_in_body_are_rejected(server):
    base, _, _, _ = server
    with httpx.Client(base_url=base, timeout=15) as c:
        r = _post(c, "T-A9", "示教器怎么理解", user_id="U-SYN-B",
                  class_scope_ids=["C1-SYN"])
    assert r.status_code == 400
    j = r.json()
    assert j["fail_code"] == "FAIL_SCHEMA"
    assert set(j["detail"]["leaked_identity_fields"]) >= {"user_id", "class_scope_ids"}


def test_a9_fabricated_and_cross_class_citations_are_not_resolved(server):
    base, app, _, _ = server
    with app.Session() as session:
        ctx_a = _ctx_from_demo("demo-student-a")
        ctx_b = _ctx_from_demo("demo-student-b")
        svc_a = RealLibraryRAGService(ctx_a, db_path=app.library.db_path,
                                      material_scope=resolve_material_scope(session, ctx_a))
        svc_b = RealLibraryRAGService(ctx_b, db_path=app.library.db_path,
                                      material_scope=resolve_material_scope(session, ctx_b))
        fab = svc_a.verify_citations(["REAL-doc_api_nope-999"])
        assert fab["all_resolved"] is False
        assert fab["per_id"]["REAL-doc_api_nope-999"] == "NOT_FOUND_FABRICATED"
        # 一班真实存在的 chunk 在二班上下文里同样不可解析（跨班伪造）
        cross = svc_b.verify_citations(["REAL-%s-1" % DOC_ELEC])
        assert cross["all_resolved"] is False
        assert cross["per_id"]["REAL-%s-1" % DOC_ELEC] == "NOT_FOUND_FABRICATED"


# =========================================================================== #
# A10 —— 教师端既有可见性不回归，且教师不是全库放行
# =========================================================================== #
def test_a10_teacher_search_keeps_existing_visibility(server):
    """/api/library/search 是教师浏览入口：不过滤敏感状态（既有行为，不回归）。"""
    base, _, _, _ = server
    with httpx.Client(base_url=base, timeout=15) as c:
        j = c.get("/api/library/search", params={"q": "待复核"}, headers=TEACHER).json()
        assert j["counts"]["contexts"] >= 1, "教师必须仍能看到 NEEDS_REVIEW 教案（既有能力）"
        assert any(x["doc_id"] == DOC_REVIEW for x in j["contexts"])


def test_a10_teacher_is_not_a_full_library_pass(server):
    """教师仍受自身 class scope 约束：C1 教师不得浏览另一个班独有的课程资料。"""
    base, _, _, _ = server
    with httpx.Client(base_url=base, timeout=15) as c:
        j = c.get("/api/library/search", params={"q": "夹爪"}, headers=TEACHER).json()
        got = {x["doc_id"] for x in j["contexts"]}
        assert DOC_ROBOP not in got, \
            "教师不是全库放行：C1 教师不得看到 C2 独占的 ROB-OP 资料（否则是 regression）"
        # 教师自己的班（C1）必须正常可见
        mine = c.get("/api/library/search", params={"q": "示教器"}, headers=TEACHER).json()
        assert any(x["doc_id"] == DOC_ELEC for x in mine["contexts"])
