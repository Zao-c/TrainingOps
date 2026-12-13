"""真实教学资产库的 HTTP 端到端测试（真实 ThreadingHTTPServer + httpx + SQLite）。

测试数据不是 100% 合成样例，而是「迷你版真实库」：同样的表结构、同样的中文
bigram FTS 索引、同样的对象库布局，只是文件只有两份、图片只有一张，这样断言
可以精确到字节和页号。真实全量库（491 份文档 / 3296 张图）的症状由
scripts/probe_lib_api.py 另行验证，这里保证协议形状与权限不被改坏。
"""
import os
import sys
import threading
import warnings

warnings.filterwarnings("ignore", category=PendingDeprecationWarning)
import httpx
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from src.api.app import V2Application, make_server
from src.library.db import init_db
from src.library.search import expand_for_fts

SA = {"X-Session-Token": "demo-student-a"}
TEACHER = {"X-Session-Token": "demo-teacher-1"}
# HARDEN-03：admin 是唯一能看全库聚合面（stats / authorization）的角色，
# 但检索类入口它同样受 class_scope_ids 约束（契约 §1.2 末条）。
ADMIN = {"X-Session-Token": "demo-admin-1"}

def _png_bytes() -> bytes:
    """真实可解码的 PNG：2×2 手写字节容易造假，测试也必须能真正被 PPTX 读进去。"""
    from io import BytesIO
    from PIL import Image
    im = Image.new("RGB", (64, 48), (30, 60, 90))
    buf = BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def build_library(path, object_path, png):
    con = init_db(path)
    con.execute(
        "INSERT INTO sources(root_name, root_path, school_year, permission,"
        " denied_permission, sensitive_check_status, authorization_status,"
        " authorized_at, authorization_ref, notes) VALUES(?,?,?,?,?,?,?,?,?,?)",
        ("电子技术", "D:/sources/电子技术", "2026-2027-1", '["local_read"]',
         '["modify"]', "未检查（按文件逐个检查）", "已授权（本地只读）",
         "2026-11-09 04:49:31+0800",
         "user-message-2026-11-09-v2-asset-authorization", "测试登记"))
    docs = [
        ("doc_ok", "电子技术", "PPT/第1周/示例.pptx", "D:/sources/电子技术/PPT/第1周/示例.pptx",
         "slide", ".pptx", "sha-ok", "ELEC", "电子技术", "indexed", "SAFE", 1),
        ("doc_blocked", "电子技术", "耗材报销/刷卡记录.docx", "D:/sources/电子技术/耗材报销/刷卡记录.docx",
         "document", ".docx", "sha-blocked", "ELEC", "电子技术", "indexed",
         'BLOCKED:bank_card', 0),
    ]
    for (did, root, rel, abs_path, cls, ext, sha, code, name, status, sens, imgs) in docs:
        con.execute(
            "INSERT INTO documents(doc_id,source_root,rel_path,abs_path,file_class,ext,"
            "size_bytes,mtime,sha256,course_code,course_name,title,slide_count,page_count,"
            "image_occurrences,unique_images,extract_status,sensitive_status,sensitive_hits,"
            "warnings,indexed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (did, root, rel, abs_path, cls, ext, 1024, "2026-11-01T00:00:00", sha, code,
             name, "第1周 示教器", 1 if cls == "slide" else 0, 0, imgs, imgs,
             status, sens, "[]", "[]", "2026-11-09T00:00:00"))
    con.execute("INSERT INTO document_paths VALUES(?,?,?,?,?)",
                ("doc_ok", "电子技术", "PPT/第1周/示例.pptx",
                 "D:/sources/电子技术/PPT/第1周/示例.pptx", 1024))
    con.execute("INSERT INTO assets(asset_id,sha256,ext,content_type,byte_count,width_px,"
                "height_px,store_path,first_doc_id,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                ("img_ok", "sha-img", ".png", "image/png", len(png), 64, 48,
                 object_path, "doc_ok", "2026-11-09T00:00:00"))
    con.execute("INSERT INTO occurrences(occurrence_id,doc_id,asset_id,slide_index,page_index,"
                "paragraph_index,z_order,size_kind,shape_name) VALUES(?,?,?,?,?,?,?,?,?)",
                ("occ1", "doc_ok", "img_ok", 1, None, None, 1, "large", "Picture 1"))
    heading = "示教器组成"
    body = "示教器急停按钮与手动操纵杆，操作前先做安全确认。"
    con.execute("INSERT INTO contexts(context_id,doc_id,unit_index,unit_kind,heading,body_text,"
                "notes_text,prev_heading,next_heading,section,char_count)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                ("ctx1", "doc_ok", 1, "slide", heading, body, "", "课程导入", "示教器按键",
                 "第一章 认识示教器", len(body)))
    con.execute("INSERT INTO assets_fts(doc_id,unit_index,heading,body,notes,kp,label)"
                " VALUES(?,?,?,?,?,?,?)",
                ("doc_ok", 1, expand_for_fts(heading), expand_for_fts(body), "",
                 expand_for_fts("示教器 急停"), heading))
    con.execute("INSERT INTO annotations(annotation_id,asset_id,doc_id,slide_index,method,"
                "model,label,description,teaching_use,confidence,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                ("ann1", "img_ok", "doc_ok", 1, "local_rule", "rules-v1", heading,
                 "示教器组成示意图，标注了急停按钮位置", "讲解急停位置时可直接使用", 0.5,
                 "2026-11-09T00:00:00"))
    con.execute("INSERT INTO knowledge_points(asset_id,point,source) VALUES(?,?,?)",
                ("img_ok", "示教器", "context"))
    # PHASE-02 R2（Lead 裁决）：R2 新口径下 asset() 只回显 VERIFIED 真实来源行。
    # 补上该知识点在 doc_ok / unit_index=1 的 VERIFIED 来源，L178 断言
    # knowledge_points == ["示教器"] 的语义完全保留且更强（只回显有可信来源的点）。
    con.execute(
        "INSERT INTO knowledge_point_sources("
        "kp_id,asset_id,point,doc_id,unit_index,source_kind,"
        "review_status,evidence,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
        ("kp_fix_library_real", "img_ok", "示教器", "doc_ok", 1, "context",
         "VERIFIED", "fixture: real source of this knowledge point",
         "2026-11-09T00:00:00"))
    con.commit()
    con.close()


@pytest.fixture()
def server(tmp_path, monkeypatch):
    obj_dir = tmp_path / "objects"
    obj_dir.mkdir()
    obj = obj_dir / "img_ok.png"
    png = _png_bytes()
    obj.write_bytes(png)
    db = str(tmp_path / "library.db")
    build_library(db, str(obj), png)
    monkeypatch.setenv("V2_LIBRARY_DB", db)
    monkeypatch.setenv("V2_LIBRARY_EXPORTS", str(tmp_path / "exports"))
    app = V2Application(str(tmp_path / "biz.db"), str(tmp_path / "ckpt.db"),
                        str(tmp_path / "trace.jsonl"))
    srv = make_server(app, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield "http://127.0.0.1:" + str(srv.server_address[1]), app, tmp_path
    srv.shutdown()
    srv.server_close()
    th.join(timeout=5)


def test_stats_reports_real_library(server):
    """HARDEN-03 契约 §1.2：teacher 的 stats 是 **scope 内聚合**，不是全库。

    旧断言（teacher 拿到 assets/annotations 全库计数）本轮废止：库规模本身就是
    越权信息。教师端只保留与其授权范围同口径的文档面计数；全库视图只给 admin，
    且必须显式 authz_full_library=true。
    """
    base, _, _ = server
    with httpx.Client(base_url=base, timeout=10) as c:
        r = c.get("/api/library/stats", headers=TEACHER)
        assert r.status_code == 200
        j = r.json()
        assert j["real"] is True
        assert j["authz_enforced"] is True
        assert j["authz_full_library"] is False, "教师分支不得是全库口径"
        assert j["stats"]["documents"] == 2
        # scope 内聚合只给文档面计数；assets/annotations 属全库规模，教师端不返回
        assert "assets" not in j["stats"], "assets 是全库规模，不能出现在教师分支"
        assert "annotations" not in j["stats"]
        assert j["sources"] and j["sources"][0]["authorization_status"] == "已授权（本地只读）"
        assert any(x["course_code"] == "ELEC" for x in j["by_course"])

        # 全库视图：只有 admin 能拿到，且显式标注
        a = c.get("/api/library/stats", headers=ADMIN)
        assert a.status_code == 200
        ja = a.json()
        assert ja["authz_full_library"] is True
        assert ja["stats"]["assets"] >= 1
        assert ja["stats"]["annotations"] >= 1


def test_search_finds_context_and_asset(server):
    base, _, _ = server
    with httpx.Client(base_url=base, timeout=10) as c:
        j = c.get("/api/library/search", params={"q": "示教器急停"}, headers=SA).json()
        assert j["ok"] and j["real"]
        assert j["counts"]["contexts"] >= 1
        ctx = j["contexts"][0]
        assert ctx["heading"] == "示教器组成"
        assert ctx["rel_path"].endswith("示例.pptx")
        assert ctx["unit_index"] == 1
        assert j["counts"]["assets"] >= 1
        a = j["assets"][0]
        assert a["asset_id"] == "img_ok"
        assert a["section"] == "第一章 认识示教器"
        assert a["label"] == "示教器组成"


def test_asset_detail_carries_source_and_annotation(server):
    base, _, _ = server
    with httpx.Client(base_url=base, timeout=10) as c:
        j = c.get("/api/library/asset", params={"asset_id": "img_ok"}, headers=SA).json()
        a = j["asset"]
        assert a["rel_path"].endswith("示例.pptx")
        assert a["unit_index"] == 1
        assert a["heading"] == "示教器组成"
        assert "示教器急停" in a["body_text"]
        assert a["course_name"] == "电子技术"
        assert a["annotations"][0]["label"] == "示教器组成"
        assert a["knowledge_points"] == ["示教器"]
        assert a["image_url"] == "/api/library/image?asset_id=img_ok"


def test_image_stream_is_real_png_bytes(server):
    base, _, _ = server
    with httpx.Client(base_url=base, timeout=10) as c:
        r = c.get("/api/library/image", params={"asset_id": "img_ok"}, headers=SA)
        assert r.status_code == 200
        assert r.headers["content-type"] == "image/png"
        assert r.content[:8] == b"\x89PNG\r\n\x1a\n"
        assert c.get("/api/library/image", params={"asset_id": "nope"},
                     headers=SA).status_code == 404


def test_reuse_is_teacher_only_and_produces_downloadable_pptx(server):
    base, _, tmp = server
    with httpx.Client(base_url=base, timeout=60) as c:
        denied = c.post("/api/library/reuse", json={"asset_ids": ["img_ok"]}, headers=SA)
        assert denied.status_code == 403
        assert denied.json()["error"]["code"] == "FAIL_AUTHZ"
        ok = c.post("/api/library/reuse",
                    json={"asset_ids": ["img_ok"], "title": "测试复用"}, headers=TEACHER)
        assert ok.status_code == 200
        j = ok.json()
        assert j["slides"] == 2  # 封面 + 一图一页
        assert j["placed"][0]["unit_index"] == 1
        assert j["skipped"] == []
        out = tmp / "exports" / j["file"]
        assert out.exists() and out.stat().st_size > 1000
        dl = c.get("/api/library/download", params={"name": j["file"]}, headers=TEACHER)
        assert dl.status_code == 200
        assert dl.content[:2] == b"PK"  # pptx 是 zip


def test_download_rejects_traversal(server):
    base, _, _ = server
    with httpx.Client(base_url=base, timeout=10) as c:
        r = c.get("/api/library/download", params={"name": "../library.db"}, headers=TEACHER)
        assert r.status_code == 400
        r2 = c.get("/api/library/download", params={"name": "x.exe"}, headers=TEACHER)
        assert r2.status_code == 400


def test_sensitive_list_is_teacher_only_and_hides_values(server):
    base, _, _ = server
    with httpx.Client(base_url=base, timeout=10) as c:
        assert c.get("/api/library/sensitive", headers=SA).status_code == 403
        j = c.get("/api/library/sensitive", headers=TEACHER).json()
        assert j["counts"].get("BLOCKED") == 1
        doc = j["documents"][0]
        assert doc["rel_path"].endswith("刷卡记录.docx")
        assert doc["reasons"] == ["bank_card"] or "bank_card" in doc["reasons"]
        assert "sensitive_hits" not in doc


def test_rag_library_chunks_are_traceable(server):
    base, _, _ = server
    with httpx.Client(base_url=base, timeout=10) as c:
        j = c.get("/api/rag/library", params={"q": "示教器"}, headers=TEACHER).json()
        assert j["chunks"], j
        ch = j["chunks"][0]
        assert ch["chunk_id"].startswith("REAL-doc_ok-")
        assert ch["rel_path"].endswith("示例.pptx")
        assert ch["unit_index"] == 1
        assert "示教器" in ch["text"]


def test_platform_rag_search_can_switch_to_real_library(server):
    base, _, _ = server
    with httpx.Client(base_url=base, timeout=10) as c:
        j = c.get("/api/rag/search", params={"q": "示教器", "scope": "library"},
                  headers=TEACHER).json()
        assert j["real"] is True and j["scope"] == "library"
        assert j["result"]["count"] == len(j["result"]["chunks"]) >= 1
        assert j["result"]["chunks"][0]["chunk_id"].startswith("REAL-doc_ok-")
        # 不带 scope 时仍走平台既有（合成语料）实现，不能被资产库悄悄替换
        default = c.get("/api/rag/search", params={"q": "轨迹规划"},
                        headers=TEACHER).json()
        assert default.get("local_substitute") is True
        assert "scope" not in default


def test_authorization_endpoint_lists_five_roots(server):
    """HARDEN-03 契约 §1.2：授权登记只对 **admin** 开放。

    旧断言（TEACHER 直接 200 拿到全库授权登记）本轮废止：授权登记会暴露
    「库里有哪五个来源根、各自何时授权」，属于全库级信息。
    现在 teacher/student 一律 403，且 403 响应体不含任何目录名。
    """
    base, _, _ = server
    with httpx.Client(base_url=base, timeout=10) as c:
        t = c.get("/api/library/authorization", headers=TEACHER)
        s = c.get("/api/library/authorization", headers=SA)
        j = c.get("/api/library/authorization", headers=ADMIN).json()
    assert t.status_code == 403, "teacher 不得读取全库授权登记"
    assert s.status_code == 403, "student 不得读取全库授权登记"
    # 403 响应体不得回显任何来源根名称（避免「403 但带名称」泄漏）
    assert "电子技术" not in t.text and "live" not in t.json()
    names = {x["root_name"] for x in j["live"]}
    assert names == {"918制教学计划表及教案", "Rag class", "电子技术",
                     "工业机器人操作与编程", "工业机器人离线编程"}
    assert j["authz_full_library"] is True
    assert all("modify" in x["denied_permission"] for x in j["live"])
    assert j["stored"], "授权登记必须同时落到库内 sources 表"


def test_missing_library_returns_503_not_synthetic_data(tmp_path, monkeypatch):
    from src.api.library_api import LibraryHandlers
    h = LibraryHandlers(db_path=str(tmp_path / "nope.db"))
    status, body = h.dispatch("GET", "/api/library/stats", {}, None, {})
    assert status == 503
    assert body["error"]["code"] == "FAIL_NOT_FOUND"


def test_unknown_library_route_is_404(server):
    base, _, _ = server
    with httpx.Client(base_url=base, timeout=10) as c:
        r = c.get("/api/library/nope", headers=TEACHER)
        assert r.status_code == 404
