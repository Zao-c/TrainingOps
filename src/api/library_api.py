"""真实教学资产库的 HTTP 接口（不是合成演示数据）。

为什么单独一个模块
    src/api/extended.py 里的 /api/assets 走的是内存目录 + 合成 SVG，仅用于演示
    契约形状；本模块读的是 assets/real/library.db——614 份真实课件、3296 张
    真实图片、8179 条上下文。两者并存但**绝不互相冒充**：每个响应都带
   "real": true 与库路径，教师一眼能看出数据来自真实课件还是合成样例。

路由一览（全部需要 X-Session-Token）
   GET  /api/library/stats            库规模 + 按课程分布 + 授权登记
   GET  /api/library/search           ?q=&course=&section=&knowledge_point=&limit=
   GET  /api/library/asset            ?asset_id=  单张素材的全部来源与标注
   GET  /api/library/image            ?asset_id=  图片字节流（带正确 Content-Type）
   GET  /api/library/documents        ?course=&status=&limit= 文件级盘点
   GET  /api/library/sensitive        被拦下 / 待复核的文件及原因（不含敏感值）
   GET  /api/library/knowledge-points 高频知识点
   GET  /api/library/authorization    授权登记（Live registry + 库内记录）
   POST /api/library/reuse            教师把选中素材导成可放映的 .pptx
   GET  /api/library/download         ?name= 下载刚才导出的文件
   GET  /api/rag/library              ?q= 把真实课件上下文作为 RAG 片段返回
   GET  /api/rag/search?scope=library  平台 RAG 入口切到真实课件（默认仍是合成语料）

安全边界
   * 只读：本模块只执行 SELECT；唯一写操作（reuse）只往 assets/real/exports/ 写新文件。
   * 原始教学文件永远不被修改；图片字节从对象库副本读出。
   * 外发（视觉模型）不在这里发生；这里的 sensitive 状态来自入库时的本地检查。
"""
from __future__ import annotations

import os
from typing import Any, Dict, Optional, Tuple

from src.contracts.class_ids import canonical
from src.tasks.class_scope import class_tenant_evidence

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEFAULT_DB = os.path.join(REPO_ROOT, "assets", "real", "library.db")
DEFAULT_EXPORT_DIR = os.path.join(REPO_ROOT, "assets", "real", "exports")

_IMAGE_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif", ".bmp": "image/bmp", ".webp": "image/webp",
    ".tif": "image/tiff", ".tiff": "image/tiff", ".emf": "image/emf",
    ".wmf": "image/wmf",
}

# 教师选素材时一次最多导出多少张：太多了不是「复用」而是「倒库」。
MAX_REUSE_ASSETS = 40

# 越权与「不存在」必须同形，否则 404 文案本身就是存在性探针。
ASSET_NOT_FOUND_MESSAGE = "素材不存在或无权访问: "

# 导出件归属前缀：<user_hash>-<timestamp>-<slug>.<ext>。user_hash 由服务端从
# TrustedContext 推导（12 hex），客户端无法伪造，因此 download 可以用它做归属白名单，
# 而不必新建 owner 表或迁移（超范围）。仍然是 basename 匹配，穿越防护不丢。
EXPORT_OWNER_SEPARATOR = "-"

# 契约 §1.2：这些入口越权时返回 403，且响应体不得含任何真实计数/名称。
STATS_FORBIDDEN_MESSAGE = "库规模统计只对管理员开放；教师可用 /api/library/documents 查看本班范围"
AUTHORIZATION_FORBIDDEN_MESSAGE = "授权登记只对管理员开放"
SENSITIVE_FORBIDDEN_MESSAGE = "敏感检查清单只对教师开放（可能包含个人信息的文件定位）"
DOWNLOAD_NOT_FOUND_MESSAGE = "导出文件不存在: "


class _FailClosedScope:
    """scope_resolver 抛异常时的兜底：空授权集合（fail closed）。

    它不是「放行」，也不是「没配授权」——它是「解析失败就当作什么都没授权」。
    只有真正的空 scope 会走到这里，绝不退化成全库可见。
    """

    empty = True
    course_codes: Tuple[str, ...] = ()
    doc_ids: Tuple[str, ...] = ()
    shared_doc_ids: Tuple[str, ...] = ()
    class_ids: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {"contract_version": "material-scope-v1", "class_ids": [],
                "course_codes": [], "doc_ids": [], "shared_doc_ids": [],
                "empty": True}

    def admits_doc(self, doc_id: Any, course_code: Any = None) -> bool:
        return False

    def __bool__(self) -> bool:
        return False


class LibraryHandlers:
    """真实资产库路由；返回 None 表示「这个路径不归我管」。"""

    def __init__(self, db_path: Optional[str] = None, export_dir: Optional[str] = None,
                 scope_resolver: Optional[Any] = None,
                 admin_service: Optional[Any] = None,
                 authz_session_factory: Optional[Any] = None):
        # 测试与多环境都可以用环境变量指向别的库/导出目录；默认是仓库内的真实库。
        self.db_path = db_path or os.environ.get("V2_LIBRARY_DB") or DEFAULT_DB
        self.export_dir = (export_dir or os.environ.get("V2_LIBRARY_EXPORTS")
                           or DEFAULT_EXPORT_DIR)
        # RAG-REAL-AUTHZ-02：scope_resolver(ctx) -> MaterialScope，由服务端装配
        # （app.py 把「session factory + ctx」封成它）。本模块**不自己解析授权**，
        # 也不从 query/body 里读课程或班级——客户端参数永远不能放大可见范围。
        # None = 兼容路径（直接 new LibraryHandlers 的老测试）：行为与今日一致，
        # 但响应必须显式标注 authz_enforced=false，绝不假装已经在鉴权。
        self.scope_resolver = scope_resolver
        # RAG-AUTHZ-HARDEN-03 §2.5：正式授权写入口的装配点。
        # admin_service 由 app.py 注入，必须提供 call(ctx, body) -> (status, payload)；
        # 未注入时两个授权写路由一律 503（fail closed），绝不假装成功、也不静默跳过。
        self.admin_service = admin_service
        # core 库（授权三表所在）的 session 工厂：callable() -> context manager。
        # app.py 传 self.Session；测试传内存库工厂。未注入时授权写入口 503（fail closed）。
        self.authz_session_factory = authz_session_factory

    # ---------- 授权（观测面 + SQL 下推的唯一来源） ----------
    def _scope_for(self, ctx: Any) -> Optional[Any]:
        """每请求解析一次授权集合；解析失败一律 fail closed 成空 scope。"""
        resolver = self.scope_resolver
        if resolver is None:
            return None
        try:
            scope = resolver(ctx)
        except Exception:  # pragma: no cover - 防御性：解析故障不等于放行
            return _FailClosedScope()
        if scope is None:
            # resolver 返回 None 只能解释为「本调用方未被授权」，而不是「不限」。
            return _FailClosedScope()
        return scope

    def _authz_fields(self, scope: Optional[Any]) -> Dict[str, Any]:
        """只读观测字段：证明这次响应到底按什么授权跑的。

        它们**不参与任何放行判断**；删改这些字段不会扩大可见范围。
        """
        if scope is None:
            return {"authz_enforced": False, "authz_scope": None, "authz_contract_version": None}
        data = scope.to_dict() if hasattr(scope, "to_dict") else None
        version = getattr(scope, "contract_version", None)
        if not isinstance(version, str) or not version:
            version = (data or {}).get("contract_version") if isinstance(data, dict) else None
        return {"authz_enforced": True, "authz_scope": data,
                "authz_contract_version": version}

    def _with_authz(self, payload: Dict[str, Any], scope: Optional[Any]) -> Dict[str, Any]:
        if isinstance(payload, dict):
            payload.update(self._authz_fields(scope))
        return payload

    # ---------- 角色判定（契约 §1.2） ----------
    @staticmethod
    def _role_of(ctx: Any) -> str:
        """服务端身份里的角色字符串；取不到就是空串（按最低权限处理）。"""
        role = getattr(ctx, "role", None)
        value = getattr(role, "value", role)
        return "" if value is None else str(value).strip().lower()

    def _is_admin(self, ctx: Any) -> bool:
        """是���是 admin。admin 唯一特权是 stats / authorization 的全库视图与授权管理。"""
        return self._role_of(ctx) == "admin"

    @staticmethod
    def _forbidden(message: str, **extra: Any) -> Tuple[int, Any]:
        """403 响应体：只有错误形状，**绝不含**任何真实计数/名称/库路径。

        契约 §1.4：聚合类入口越权时不得带真实数字，否则「403 + 数字」本身就是泄漏。
        因此这里刻意不调用 _with_authz()——不暴露 scope 明细（课程码/文档 id）。
        """
        payload: Dict[str, Any] = {"ok": False, "real": True,
                                   "error": {"code": "FAIL_AUTHZ", "message": message}}
        payload.update(extra)
        return 403, payload

    # ---------- 基础设施 ----------
    def available(self) -> bool:
        return os.path.exists(self.db_path)

    def _lib(self):
        from src.library.search import Library
        return Library(self.db_path)

    def _unavailable(self) -> Tuple[int, Any]:
        return 503, {"ok": False, "real": True, "error": {
            "code": "FAIL_NOT_FOUND",
            "message": "真实资产库尚未建立（未找到 %s）。先运行 scripts/probe_ingest_all.py。" % self.db_path}}

    def _scope_sql(self, scope: Optional[Any], alias: str = "d"):
        """把授权集合渲染成 SQL 片段——全模块只有这一个渲染入口。

        scope 为 None 时返回 ("", [])，SQL 与今日逐字节一致；
        scope 为空集合时返回 ("and 0 ", [])，由数据库自己给出 0 行，
        这样「空授权」永远是 fail closed，而不是「没条件就当全放」。
        """
        from src.library.search import scope_conditions
        return scope_conditions(scope, alias)

    def _asset_path(self, asset_id: str, scope: Optional[Any] = None
                    ) -> Optional[Dict[str, Any]]:
        lib = self._lib()
        try:
            return lib.asset(asset_id, material_scope=scope)
        finally:
            lib.close()

    # ---------- 分发 ----------
    def dispatch(self, method: str, pathname: str, query: Dict[str, Any],
                 ctx: Any, body: Dict[str, Any]) -> Optional[Tuple[int, Any]]:
        q = query or {}
        b = body or {}
        wanted = (pathname.startswith("/api/library")
                  or pathname == "/api/rag/library"
                  or (pathname == "/api/rag/search"
                      and str(q.get("scope") or "") == "library"))
        if not wanted:
            return None
        if not self.available():
            return self._unavailable()

        if method == "GET" and pathname == "/api/rag/search" and str(q.get("scope") or "") == "library":
            # 平台既有 RAG 默认仍走合成语料；显式 scope=library 才切到真实课件。
            # 用同一个入口的好处是前端/调用方不必为真实库再记一条路径。
            return self._rag_search(q, ctx)
        if method == "GET" and pathname == "/api/library/stats":
            return self._stats(ctx)
        if method == "GET" and pathname == "/api/library/search":
            return self._search(q, ctx)
        if method == "GET" and pathname == "/api/library/asset":
            return self._asset(q, ctx)
        if method == "GET" and pathname == "/api/library/image":
            return self._image(q, ctx)
        if method == "GET" and pathname == "/api/library/documents":
            return self._documents(q, ctx)
        if method == "GET" and pathname == "/api/library/sensitive":
            return self._sensitive(q, ctx)
        if method == "GET" and pathname == "/api/library/knowledge-points":
            return self._knowledge_points(q, ctx)
        if method == "GET" and pathname == "/api/library/authorization":
            return self._authorization(ctx)
        if method == "POST" and pathname in ("/api/library/authorization/grant",
                                             "/api/library/authorization/revoke"):
            return self._authorization_write(
                "grant" if pathname.endswith("/grant") else "revoke", b, ctx)
        if method == "POST" and pathname == "/api/library/reuse":
            return self._reuse(b, ctx)
        if method == "GET" and pathname == "/api/library/download":
            return self._download(q, ctx)
        if method == "GET" and pathname == "/api/rag/library":
            return self._rag(q, ctx)
        return 404, {"ok": False, "real": True,
                     "error": {"code": "FAIL_NOT_FOUND", "message": "未知的资产库路由: " + pathname}}

    # ---------- 各路由 ----------
    def _stats(self, ctx: Any) -> Tuple[int, Any]:
        """库规模统计（契约 §1.2 矩阵）。

        student          -> 403（不得读取任何库规模信息）
        teacher(本班/跨班) -> **scope 内聚合**，不是全库
        admin            -> 全库，且必须显式标注 authz_full_library=true

        为什么教师不是「看全库」：库规模本身就是越权信息（别班有多少份课件、
        多少个知识点）。教师的可见范围必须与检索范围同口径，否则统计口成了旁路。
        """
        if not (self._role_of(ctx) in ("teacher", "admin")):
            return self._forbidden(STATS_FORBIDDEN_MESSAGE)
        is_admin = self._is_admin(ctx)
        scope = self._scope_for(ctx)

        if is_admin:
            lib = self._lib()
            try:
                stats = lib.stats()
                by_course = lib.by_course()
                sources = [dict(r) for r in lib.con.execute(
                    "select root_name, authorization_status, authorized_at, authorization_ref,"
                    " sensitive_check_status, permission, denied_permission from sources"
                    " order by root_name")]
            finally:
                lib.close()
            payload = {"ok": True, "real": True, "db": self.db_path,
                       "stats": stats, "by_course": by_course, "sources": sources,
                       # 显式标注：这条分支故意读全库，可审计、不静默放宽
                       "authz_full_library": True,
                       "note": ("全部数字来自真实课件入库结果；图片为可复用的对象库副本，"
                                "原始文件未被改动。admin 全库视图。")}
            return 200, self._with_authz(payload, scope)

        # teacher：同一份 scope_conditions 渲染器下推，口径与检索完全一致
        frag, frag_params = self._scope_sql(scope, "documents")
        lib = self._lib()
        try:
            con = lib.con

            def one(sql: str, *a: object) -> int:
                return con.execute(sql, a).fetchone()[0]

            stats = {
                "documents": one("select count(*) from documents where 1=1 " + frag,
                                 *frag_params),
                "documents_indexed": one(
                    "select count(*) from documents where extract_status='indexed' " + frag,
                    *frag_params),
                "documents_unsupported": one(
                    "select count(*) from documents where extract_status='unsupported' " + frag,
                    *frag_params),
                "documents_failed": one(
                    "select count(*) from documents where extract_status='failed' " + frag,
                    *frag_params),
                "sensitive_blocked": one(
                    "select count(*) from documents where sensitive_status like 'BLOCKED%' " + frag,
                    *frag_params),
                "sensitive_review": one(
                    "select count(*) from documents where sensitive_status like 'NEEDS_REVIEW%' "
                    + frag, *frag_params),
            }
            # 知识点口径（PHASE-02 R2，单点扩权）：只统计 knowledge_point_sources
            # 中 VERIFIED 且 doc_id 在 scope 内的真实来源行。表不存在 / 无 VERIFIED
            # 行 -> 0（fail closed），绝不回退 occurrences EXISTS 跨班宽松绕法。
            kp_frag, kp_params = self._scope_sql(scope, "d")
            kp_table = con.execute(
                "select 1 from sqlite_master where type='table'"
                " and name='knowledge_point_sources'").fetchone()
            if kp_table is None:
                stats["knowledge_points"] = 0
            else:
                stats["knowledge_points"] = one(
                    "select count(distinct k.point) from knowledge_points k"
                    " where exists(select 1 from knowledge_point_sources s"
                    " join documents d on d.doc_id=s.doc_id"
                    " where s.asset_id=k.asset_id and s.point=k.point"
                    "   and s.review_status='VERIFIED' and s.doc_id is not null"
                    "   and s.doc_id<>'' " + kp_frag + ")", *kp_params)
            by_course = [dict(r) for r in con.execute(
                "select course_code, course_name, count(*) docs,"
                " sum(image_occurrences) imgs from documents where 1=1 " + frag +
                " group by 1,2 order by docs desc", frag_params)]
            # sources 是目录级登记（五个一级目录），不是某班的资料内容；
            # 但它会透露「库里有哪些来源根」，教师端同样按 scope 收敛为「本班涉及到的根」。
            allowed_roots = {r["source_root"] for r in con.execute(
                "select distinct source_root from documents where 1=1 " + frag, frag_params)}
            source_rows = [dict(r) for r in con.execute(
                "select root_name, authorization_status, authorized_at, authorization_ref,"
                " sensitive_check_status, permission, denied_permission from sources"
                " order by root_name")]
            sources = [r for r in source_rows if r["root_name"] in allowed_roots]
        finally:
            lib.close()
        payload = {"ok": True, "real": True,
                   "stats": stats, "by_course": by_course, "sources": sources,
                   # 明确声明这不是全库口径（与 admin 分支形成可审计对比）
                   "authz_full_library": False,
                   "scope_note": "统计口径=本调用方授权范围内的文档；非全库。",
                   "note": "全部数字来自真实课件入库结果；图片为可复用的对象库副本，原始文件未被改动。"}
        return 200, self._with_authz(payload, scope)

    def _search(self, q: Dict[str, Any], ctx: Any) -> Tuple[int, Any]:
        query = str(q.get("q") or "").strip()
        course = str(q.get("course") or "") or None
        section = str(q.get("section") or "") or None
        kp = str(q.get("knowledge_point") or "") or None
        limit = min(max(int(q.get("limit") or 12), 1), 60)
        # 教师端与学员端走同一条 SQL 下推路径：class 授权是上限，角色只决定
        # 「敏感清单」这类教师专属入口，不决定「能看多少课程」。
        scope = self._scope_for(ctx)
        lib = self._lib()
        try:
            hits = lib.search_contexts(query, course=course, section=section, limit=limit,
                                       material_scope=scope)
            assets = lib.search_assets(query, course=course, knowledge_point=kp,
                                       section=section, limit=limit,
                                       material_scope=scope)
        finally:
            lib.close()
        return 200, self._with_authz({
            "ok": True, "real": True, "query": query,
            "counts": {"contexts": len(hits), "assets": len(assets)},
            "contexts": [h.to_dict() for h in hits],
            "assets": [a.to_dict() for a in assets],
            "note": ("检索用中文 bigram + FTS5 召回，再按命中覆盖率重排；"
                     "每张图都带 rel_path 与 unit_index，可回到原始课件对应页。"),
        }, scope)

    def _asset(self, q: Dict[str, Any], ctx: Any) -> Tuple[int, Any]:
        aid = str(q.get("asset_id") or "")
        if not aid:
            return 400, {"ok": False, "error": {"code": "FAIL_SCHEMA", "message": "asset_id 必填"}}
        scope = self._scope_for(ctx)
        d = self._asset_path(aid, scope)
        if d is None:
            # 越权与不存在必须同形：文案只回显调用方自己给的 id，不透露库里有没有。
            return 404, {**self._authz_fields(scope), "ok": False, "error": {
                "code": "FAIL_NOT_FOUND", "message": ASSET_NOT_FOUND_MESSAGE + aid}}
        d["image_url"] = "/api/library/image?asset_id=" + aid
        return 200, self._with_authz({"ok": True, "real": True, "asset": d}, scope)

    def _image(self, q: Dict[str, Any], ctx: Any) -> Tuple[int, Any]:
        aid = str(q.get("asset_id") or "")
        if not aid:
            return 400, {"ok": False, "error": {"code": "FAIL_SCHEMA", "message": "asset_id 必填"}}
        scope = self._scope_for(ctx)
        d = self._asset_path(aid, scope)
        if d is None:
            return 404, {**self._authz_fields(scope), "ok": False, "error": {
                "code": "FAIL_NOT_FOUND", "message": ASSET_NOT_FOUND_MESSAGE + aid}}
        path = str(d.get("store_path") or "")
        if not path or not os.path.exists(path):
            return 404, {"ok": False, "error": {"code": "FAIL_NOT_FOUND",
                                                "message": "对象库文件缺失: " + path}}
        ext = str(d.get("ext") or os.path.splitext(path)[1]).lower()
        ctype = _IMAGE_TYPES.get(ext, "application/octet-stream")
        if not ctype.startswith("image/"):
            return 415, {"ok": False, "error": {"code": "FAIL_SCHEMA",
                                                "message": "不是可直接预览的图片格式: " + ext}}
        with open(path, "rb") as fh:
            blob = fh.read()
        # 三元素返回 = 原始字节流，由 app.dispatch 直接写出，不做 JSON 包装。
        return ("blob", ctype, blob)  # type: ignore[return-value]

    def _documents(self, q: Dict[str, Any], ctx: Any) -> Tuple[int, Any]:
        course = str(q.get("course") or "") or None
        status = str(q.get("status") or "") or None
        limit = min(max(int(q.get("limit") or 100), 1), 500)
        scope = self._scope_for(ctx)
        frag, scope_params = self._scope_sql(scope, "documents")
        sql = ("select doc_id, source_root, rel_path, ext, file_class, size_bytes,"
               " course_code, course_name, slide_count, page_count, image_occurrences,"
               " rendered_slides, text_slides, extract_status, sensitive_status"
               " from documents where 1=1 " + frag)
        params: list = list(scope_params)
        if course:
            sql += " and course_code=?"
            params.append(course)
        if status:
            sql += " and sensitive_status like ?"
            params.append(status + "%")
        sql += " order by source_root, rel_path limit ?"
        params.append(limit)
        # total 必须与本次授权同口径，否则「总共有 491 份」本身就是越权信息。
        count_sql = "select count(*) from documents where 1=1 " + frag
        count_params: list = list(scope_params)
        if course:
            count_sql += " and course_code=?"
            count_params.append(course)
        if status:
            count_sql += " and sensitive_status like ?"
            count_params.append(status + "%")
        lib = self._lib()
        try:
            rows = [dict(r) for r in lib.con.execute(sql, params)]
            total = lib.con.execute(count_sql, count_params).fetchone()[0]
        finally:
            lib.close()
        return 200, self._with_authz(
            {"ok": True, "real": True, "total": total, "shown": len(rows),
             "documents": rows}, scope)

    def _sensitive(self, q: Dict[str, Any], ctx: Any) -> Tuple[int, Any]:
        """敏感清单（契约 §1.2）：student 403；teacher 仅 **scope 内**；admin 同 scope。

        旧实现只判 is_teacher() 就返回**全库** BLOCKED/NEEDS_REVIEW 清单——
        教师能据此看到别班有哪些文件被拦下、叫什么名字，属于跨班泄漏。
        现在把「哪些文档」这一步收进 Library.needs_review_documents()，与其余检索
        入口共用同一个 scope_conditions 渲染器；跨班教师的 scope 为空 -> 空列表。
        """
        if not getattr(ctx, "is_teacher", lambda: False)():
            return self._forbidden(SENSITIVE_FORBIDDEN_MESSAGE)
        import json as _json
        scope = self._scope_for(ctx)
        lib = self._lib()
        try:
            rows = lib.needs_review_documents(material_scope=scope)
        finally:
            lib.close()
        out = []
        for r in rows:
            hits = _json.loads(r.pop("sensitive_hits") or "[]")
            # 只回传「命中了哪一类」，不回传命中的原文或样本片段。
            reasons = sorted({h.get("kind", "?") for h in hits if isinstance(h, dict)})
            if not reasons and ":" in str(r["sensitive_status"]):
                # 老记录只有 BLOCKED:kind 摘要、没存逐条 hits；摘要本身就是结论。
                reasons = sorted(set(str(r["sensitive_status"]).split(":", 1)[1].split(",")))
            r["reasons"] = reasons
            out.append(r)
        counts: Dict[str, int] = {}
        for r in out:
            key = str(r["sensitive_status"]).split(":")[0]
            counts[key] = counts.get(key, 0) + 1
        return 200, self._with_authz(
            {"ok": True, "real": True, "counts": counts, "documents": out,
             "note": "BLOCKED 的文件不参与视觉外发；未检查的文件只保留本地提取结果。"},
            scope)

    def _knowledge_points(self, q: Dict[str, Any], ctx: Any) -> Tuple[int, Any]:
        """高频知识点（契约 §1.2 + §1.3）：**所有身份都受 scope 约束**。

        旧实现不接 ctx、不做 scope，直接全库聚合 -> 任何班级都能看到别班文档的
        知识点名称与词频（跨班泄漏）。admin 也不例外：admin 的特权只有
        stats / authorization 两格，检索类入口一律受 scope 约束（§1.2 末条），
        否则「管理员」会成为检索旁路。
        """
        limit = min(max(int(q.get("limit") or 40), 1), 200)
        scope = self._scope_for(ctx)
        lib = self._lib()
        try:
            rows = lib.top_knowledge_points(limit, material_scope=scope)
        finally:
            lib.close()
        return 200, self._with_authz(
            {"ok": True, "real": True, "knowledge_points": rows}, scope)

    def _authorization(self, ctx: Any) -> Tuple[int, Any]:
        """授权登记（契约 §1.2）：**只有 admin** 可以读全库授权登记。

        student / teacher 一律 403，且响应体不含任何目录名或授权明细——
        旧实现完全没有角色判定，任何登录用户都能读到全库授权登记。
        """
        if not self._is_admin(ctx):
            return self._forbidden(AUTHORIZATION_FORBIDDEN_MESSAGE)
        from src.library.authz import default_registry
        reg = default_registry()
        rows = reg.as_rows()
        for r in rows:
            r["permission"] = list(r["permission"])
            r["denied_permission"] = list(r["denied_permission"])
        lib = self._lib()
        try:
            stored = [dict(r) for r in lib.con.execute("select * from sources order by root_name")]
        finally:
            lib.close()
        return 200, {"ok": True, "real": True,
                     "live": rows, "stored": stored,
                     # 显式标注全库视图（与 stats 的 admin 分支同一口径，可审计）
                     "authz_full_library": True,
                     "note": ("授权只覆盖本地只读访问/盘点/解析/图片提取/索引/资产库开发；"
                              "修改、移动、删除原始资料与写 V1 仓库一律禁止；"
                              "外发外部模型仍需逐文件敏感检查通过。")}

    def _default_admin_service(self) -> Optional[Any]:
        """用注入的 session 工厂 + A 的 src.authz.admin 组装默认授权服务。

        返回 None 表示「本实例没有写授权的能力」（未装配 session 工厂），
        调用方据此回 503 —— fail closed，绝不假装成功。
        服务函数的角色判定（admin 任意班 / teacher 本班 / student 拒绝）全部在
        src.authz.admin 内部完成，这里不做第二套规则。
        """
        factory = self.authz_session_factory
        if factory is None:
            return None

        def service(action: str, ctx: Any, class_id: str, *,
                    course_code: Optional[str] = None,
                    doc_id: Optional[str] = None,
                    operation_id: Optional[str] = None):
            from src.authz import admin as admin_mod
            fn_course = {"grant": admin_mod.grant_course_admin,
                         "revoke": admin_mod.revoke_course_admin}[action]
            fn_doc = {"grant": admin_mod.grant_material_admin,
                      "revoke": admin_mod.revoke_material_admin}[action]
            with factory() as session:
                if doc_id:
                    outcome = fn_doc(session, ctx, class_id, doc_id,
                                     course_code=course_code or "",
                                     operation_id=operation_id,
                                     library_db_path=self.db_path)
                else:
                    outcome = fn_course(session, ctx, class_id, course_code or "",
                                        operation_id=operation_id)
                session.commit()
                data = outcome.to_dict()
                # 验收脚本（accept_rag_authz_03）按顶层读取 created / removed，
                # 所以把 outcome 的字段平铺到响应顶层，同时保留 outcome 子对象便于
                # 调用方拿到完整形状。created/removed 由 reason 如实推导：
                #   created  -> 本次真的新建了授权行
                #   removed  -> 本次真的删掉了授权行
                #   duplicate / operation_replay / not_found -> 幂等，未改动任何行
                reason = str(data.get("reason") or "")
                created = data.get("ok") is True and reason == "created"
                removed = data.get("ok") is True and reason == "removed"
                payload = {"ok": True, "real": True, "created": created,
                           "removed": removed, "outcome": data}
                payload.update(data)
                return 200, payload
        return service

    # ---------- 授权写入口（契约 §2.5，服务由 A 提供） ----------
    def _authorization_write(self, action: str, body: Dict[str, Any],
                             ctx: Any) -> Tuple[int, Any]:
        """POST /api/library/authorization/{grant,revoke}。

        403 非授权角色；400 参数缺失；200 返回 outcome.to_dict()。
        实际判定（admin 可管任意班 / teacher 只管自己班 / student FAIL_AUTHZ）
        由 src.authz.admin 的服务函数负责——本模块只做 HTTP 形状与装配，
        绝不在这里放宽或猜测角色权限。
        """
        if not getattr(ctx, "is_teacher", lambda: False)() and not self._is_admin(ctx):
            # student 根本没资格碰授权管理（服务层也会拒，这里是第二道）
            return self._forbidden("无权管理资料授权")
        service = self.admin_service or self._default_admin_service()
        if service is None:
            return 503, {"ok": False, "real": True, "error": {
                "code": "FAIL_DB",
                "message": "授权管理服务未装配（admin_service 未注入），本实例不能写授权"}}
        # 参数缺失 -> 400，且不回显任何库内事实
        class_id = str(body.get("class_id") or "").strip()
        course_code = str(body.get("course_code") or "").strip()
        doc_id = str(body.get("doc_id") or "").strip()
        if not class_id:
            return 400, {"ok": False, "error": {
                "code": "FAIL_SCHEMA", "message": "class_id 必填"}}
        if not course_code and not doc_id:
            return 400, {"ok": False, "error": {
                "code": "FAIL_SCHEMA",
                "message": "course_code 与 doc_id 至少提供一个"}}
        if self.authz_session_factory is not None:
            owners = class_tenant_evidence(self.authz_session_factory).get(canonical(class_id))
            if owners != {ctx.tenant_id}:
                return self._forbidden("班级不在当前租户的已确认范围内")
        try:
            status, payload = service(action, ctx, class_id,
                                      course_code=course_code or None,
                                      doc_id=doc_id or None,
                                      operation_id=(str(body.get("operation_id") or "")
                                                    or None))
        except Exception as exc:  # pragma: no cover - 服务层异常不得变成 500 泄漏
            return 500, {"ok": False, "error": {
                "code": "FAIL_DB", "message": "授权操作失败: " + type(exc).__name__}}
        return status, payload

    # ---------- 导出件命名（归属嵌入文件名，不新建 owner 表） ----------
    @staticmethod
    def _owner_prefix(ctx: Any) -> str:
        """本调用方的导出归属前缀（12 hex）；取不到就是空串（等于谁都匹配不了）。"""
        fn = getattr(ctx, "user_hash", None)
        if not callable(fn):
            return ""
        try:
            value = str(fn() or "").strip()
        except Exception:  # pragma: no cover - 防御性：算不出归属就不许下载
            return ""
        return value

    def _export_name(self, ctx: Any, title: str, ext: str = ".pptx") -> str:
        """生成 <user_hash>-<timestamp>-<slug><ext> 形式的导出文件名。

        user_hash 由服务端从 TrustedContext 推导，**客户端无法伪造**；把它嵌进
        文件名后，download 就有了归属判据，不需要新建 owner 表或迁移。
        slug 只保留 ASCII 安全字符，避免中文/空格/路径分隔符进入文件名。
        """
        import re as _re
        import time as _time
        owner = self._owner_prefix(ctx) or "anonymous"
        slug = _re.sub(r"[^A-Za-z0-9_.-]+", "_", str(title or "")).strip("_")[:40] or "export"
        stamp = _time.strftime("%Y%m%d%H%M%S")
        return "%s%s%s%s%s%s" % (owner, EXPORT_OWNER_SEPARATOR, stamp,
                                 EXPORT_OWNER_SEPARATOR, slug, ext)

    def _download(self, q: Dict[str, Any], ctx: Any) -> Tuple[int, Any]:
        """下载自己导出的文件（契约 §1.2「仅自己导出」，admin 也不例外）。

        归属判据 = 文件名以本调用方 user_hash 前缀开头。不匹配时**与不存在同形**
        （同一个 404 + 同一 message 模板，只回显调用方给的 name），否则 404 与
        403 的差异就能被用来枚举别人导出过哪些文件。

        路径穿越防护保留：仍然先 basename() 消毒，再用扩展名白名单。
        """
        name = os.path.basename(str(q.get("name") or ""))
        if not name or not name.lower().endswith((".pptx", ".json")):
            return 400, {"ok": False, "error": {"code": "FAIL_SCHEMA",
                                                "message": "只允许下载导出目录里的 .pptx/.json"}}
        owner = self._owner_prefix(ctx)
        # 关键：归属不符与文件不存在走**完全相同**的返回路径
        if not owner or not name.startswith(owner + EXPORT_OWNER_SEPARATOR):
            return self._download_not_found(name)
        path = os.path.join(self.export_dir, name)
        if not os.path.exists(path):
            return self._download_not_found(name)
        ctype = ("application/vnd.openxmlformats-officedocument.presentationml.presentation"
                 if name.lower().endswith(".pptx") else "application/json")
        with open(path, "rb") as fh:
            blob = fh.read()
        return ("blob", ctype, blob)  # type: ignore[return-value]

    @staticmethod
    def _download_not_found(name: str) -> Tuple[int, Any]:
        """下载越权/不存在的统一形状：只回显调用方给的 name。"""
        return 404, {"ok": False, "error": {"code": "FAIL_NOT_FOUND",
                                            "message": DOWNLOAD_NOT_FOUND_MESSAGE + name}}

    def _reuse(self, b: Dict[str, Any], ctx: Any) -> Tuple[int, Any]:
        if not getattr(ctx, "is_teacher", lambda: False)():
            return 403, {"ok": False, "error": {
                "code": "FAIL_AUTHZ", "message": "只有教师可以把素材复用到新课件"}}
        scope = self._scope_for(ctx)
        ids = b.get("asset_ids") or []
        if isinstance(ids, str):
            ids = [x for x in ids.replace(",", " ").split() if x]
        ids = [str(x) for x in ids][:MAX_REUSE_ASSETS]
        if not ids:
            return 400, {"ok": False, "error": {"code": "FAIL_SCHEMA",
                                                "message": "asset_ids 不能为空"}}
        # 复用是「把素材复制进新课件」，越权复用等于把内容外带：整批拒绝，
        # 且不回报是哪个 id 不存在/越权（否则可用来枚举素材库）。
        for aid in ids:
            if self._asset_path(aid, scope) is None:
                return 403, {**self._authz_fields(scope), "ok": False, "error": {
                    "code": "FAIL_AUTHZ",
                    "message": "包含无权复用或不存在的素材，已整批拒绝"}}
        title = str(b.get("title") or "教学素材复用课件")
        subtitle = str(b.get("subtitle") or "")
        from src.library.reuse import build_reuse_deck
        # 归属嵌入文件名：<user_hash>-<timestamp>-<slug>.pptx（服务端注入，客户端不可伪造）
        out_path = os.path.join(self.export_dir, self._export_name(ctx, title, ".pptx"))
        lib = self._lib()
        try:
            # HARDEN-03：导出必须与「校验越权用的 scope」是同一个对象，
            # 否则会出现「校验按 scope A、取数据按全库」的错配。
            res = build_reuse_deck(lib, ids, out_path, title=title, subtitle=subtitle,
                                   material_scope=scope)
        finally:
            lib.close()
        if not os.path.exists(out_path):
            return 500, {"ok": False, "error": {"code": "FAIL_DB",
                                                "message": "导出失败，未生成文件"}}
        name = os.path.basename(out_path)
        return 200, self._with_authz(
            {"ok": True, "real": True, "slides": res.slides,
             "placed": res.placed, "skipped": res.skipped,
             "file": name,
             "download_url": "/api/library/download?name=" + name,
             "note": "图片按原始宽高比放置；来源写进每页备注；原始课件未被修改。"},
            scope)

    def _rag_search(self, q: Dict[str, Any], ctx: Any) -> Tuple[int, Any]:
        status, payload = self._rag(q, ctx)
        if status != 200:
            return status, payload
        chunks = payload["chunks"]
        return 200, {"ok": True, "real": True, "scope": "library",
                     "result": {"query": payload["query"], "chunks": chunks,
                                "count": len(chunks)},
                     "authz_enforced": payload.get("authz_enforced", False),
                     "authz_scope": payload.get("authz_scope"),
                     "authz_contract_version": payload.get("authz_contract_version"),
                     "note": "真实课件片段（scope=library）；chunk_id=REAL-<doc_id>-<unit_index>。"}

    def _rag(self, q: Dict[str, Any], ctx: Any) -> Tuple[int, Any]:
        """把真实课件上下文当作 RAG 片段：带来源、章节、页号，可直接回查原文。

        RAG-REAL-DEFAULT-01：RAG 面向的片段只取 SAFE 且 indexed 的文档单元
        （safe_only=True），并补齐完整溯源。教师端 /api/library/search 不走
        这里，保持原有「可浏览全部标注状态」的行为不变。
        """
        query = str(q.get("q") or "").strip()
        if not query:
            return 400, {"ok": False, "error": {"code": "FAIL_SCHEMA", "message": "q 必填"}}
        limit = min(max(int(q.get("limit") or 5), 1), 20)
        # empty scope 在这里就是 0 片段 —— 短路到 chunks=[]，不查库、不报错。
        scope = self._scope_for(ctx)
        lib = self._lib()
        try:
            hits = lib.search_contexts(query, limit=limit, safe_only=True,
                                       material_scope=scope)
            chunks = []
            for h in hits:
                p = lib.provenance(h.doc_id, h.unit_index, material_scope=scope) or {}
                chunks.append({
                    "chunk_id": "REAL-%s-%s" % (h.doc_id, h.unit_index),
                    "text": h.snippet,
                    "source_root": h.source_root,
                    "rel_path": h.rel_path,
                    "unit_index": h.unit_index,
                    "heading": h.heading,
                    "section": h.section,
                    "course_code": h.course_code,
                    "score": round(h.score, 3),
                    "asset_ids": h.asset_ids,
                    # ---- 来源追溯（任务书第四节） ----
                    "doc_id": h.doc_id,
                    "source_path": p.get("source_path", ""),
                    "retrieval_copy_path": p.get("retrieval_copy_path", ""),
                    "original_path": p.get("original_path"),
                    "page_index": p.get("page_index"),
                    "slide_index": p.get("slide_index"),
                    "paragraph_index": p.get("paragraph_index"),
                    "page_count": p.get("page_count"),
                    "slide_count": p.get("slide_count"),
                    "context_text": p.get("context_text", h.snippet),
                    "notes_text": p.get("notes_text", ""),
                    "sensitive_status": p.get("sensitive_status", ""),
                    "extract_status": p.get("extract_status", ""),
                    "is_converted_copy": bool(p.get("is_converted_copy", False)),
                    "source_type": p.get("source_type", ""),
                    "conversion_warnings": p.get("conversion_warnings", []),
                    "locator": p.get("locator", ""),
                    "title": p.get("title", h.rel_path),
                })
        finally:
            lib.close()
        return 200, self._with_authz(
            {"ok": True, "real": True, "query": query, "chunks": chunks,
             "note": "片段来自真实课件解析结果（SAFE）；chunk_id 可用 doc_id + unit_index 回查原页；转换副本显式标注，不冒充原始 PPT/Word。"},
            scope)
