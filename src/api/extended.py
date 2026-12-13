"""V2 集成层：把四个辅助 bounded context 接到 HTTP API（主代理集成，LOCAL SUBSTITUTE）。

接入模块（各自独立实例，绝不与核心域共用 DeclarativeBase / 跨库外键）：
  - 课程 RAG 检索       src.rag        （FILTER BEFORE RANK + 可回查引用，不虚构来源）
  - 教学图片资产         src.assets     （硬门禁：未授权/未复核一律 FAIL_AUTHZ）
  - 任务书/教案/PPT 生成 src.generation （确定性规则纯函数，非 LLM）
  - 业务域服务           src.business   （教师核验 F09 / 异常上报 / 预约审批报修）

身份边界：身份只有一个来源——DEMO_SESSIONS 解析出的 TrustedContext（服务端注入）。
业务域是独立 bounded context（自己的库/自己的 DeclarativeBase），但**复用同一个
user_id / role / tenant / trace_id / request_id**（Round-10 / A3 取消了硬编码的
_USER-SYN-BUS-* 身份映射，见 _bctx()）。班级编号统一为唯一内部 ID（C1-SYN / C2-SYN），
旧行的 CLASS-SYN-BUS-* 由 class_ids.expand() 在读路径兼容。

安全不变量：
  - RAG 的 FAIL_AUTHZ detail 含明文 user_id，交给 app._err 前必须剥离（_safe）。
  - 所有新响应带 local_substitute=True；100% 合成数据；绝不读 assets/ 与五个原始目录。
  - 第十轮起业务库可以是真实 PostgreSQL 16（配 V2_PG_BIZ_DSN）；未配置时是 SQLite。
  - 第十一轮起可注入真实视觉模型（Phase 02）：它只报告看到什么，类别/严重度由服务端
    可解释规则推导，写入仍需学生本人确认，任何模型无权把设备标为已核验安全。
"""
from __future__ import annotations
from dataclasses import asdict
from typing import Any, Dict, Optional, Tuple

from sqlalchemy import select, func

from src.contracts import ContractError, FailCode, TrustedContext
from src.business import (
    make_engine, make_session_factory, init_db, seed_business,
    SYN_BUS, EquipmentRow,
    VerificationService, AnomalyService, BookingService,
    ResourceTreeService, ResourceNodeInput,
)
from src.rag import build_syn_index, CourseRAGService
from src.assets import seed_catalog
from src.generation import (
    MaterialRef, GenerationRequest, generate_teaching_pack, GENERATOR_ID,
)
from src.persistence.seed import SYN
from src.api import classes as CLS
from src.agent import proposal_ownership as POWN


class ExtendedHandlers:
    """四个辅助模块的 HTTP 适配层，一个 V2Application 实例对应一组独立实例。"""

    def __init__(self, db_path: str, core_session_factory=None):
        # R22C1: the anomaly domain lives in the BUSINESS db, but "who owns
        # reporter_run_id" is recorded in training_runs (CORE db). The optional
        # factory lets ownership be proven across the two databases instead of
        # silently failing closed on every legacy anomaly proposal.
        self.core_Session = core_session_factory
        # Round-9: one resolver decides the business-domain target.
        # No V2_PG_BIZ_DSN -> exactly the old "<db_path>-bus.db" SQLite file.
        from src.persistence import target as TGT
        url = TGT.business_url(db_path)
        self.bus_engine = make_engine(url)
        self.Session = make_session_factory(self.bus_engine)
        # seed_business 无幂等守卫，而进程重启会再次 init_db；这里加一层守卫。
        init_db(self.bus_engine, self._seed_business_once)
        self.verification = VerificationService(self.Session)
        self.anomaly = AnomalyService(self.Session)
        self.booking = BookingService(self.Session)
        # WP02 / TA-21：房间 → 工位 → 设备资源树（区间预约的读取与写入入口）。
        # 与 BookingService 共用同一个 session factory，因此一条预约连同审计
        # 要么一起写入、要么整体回滚，不存在「占了资源但没留痕」的中间态。
        self.resource_tree = ResourceTreeService(self.Session)
        # V2-CORE-BUSINESS-RELEASE-02 / P1: 自然语言预约协调层。
        # 服务端持有待确认提案（按 proposal_id），确认后才调用确定性服务落库。
        # 模型/前端永远拿不到写库能力，只能拿到一个需人工确认的提案。
        from src.business.booking_coordinator import BookingCoordinator
        self.booking_coord = BookingCoordinator(self.booking)
        self._pending_proposals = {}
        self.rag_index = build_syn_index()
        self.catalog = seed_catalog()
        self._equipment_class = {
            SYN_BUS["equipment_1"]: SYN_BUS["class_1"],
            SYN_BUS["equipment_2"]: SYN_BUS["class_1"],
            SYN_BUS["equipment_3"]: SYN_BUS["class_2"],
        }

    @staticmethod
    def _seed_business_once(session) -> None:
        n = int(session.execute(select(func.count(EquipmentRow.id))).scalar_one())
        if n > 0:
            return
        seed_business(session)

    def _biz_class_id(self, class_id: str) -> str:
        """任意写法 -> **落库用的唯一内部班级 ID**（canonical）。

        Round-10 / A3: 这里以前返回业务域编号 CLASS-SYN-BUS-1，导致新写入的行
        继续产生第二种编号。现在写路径一律 canonical()：库里只出现
        C1-SYN / C2-SYN；旧行仍是别名，由读路径 expand() 兼容。
        未知 ID 原样返回，仍由服务端 require_class/require_teacher 兜底拒绝。
        """
        return CLS.canonical(str(class_id or ""))

    def _with_core_aliases(self, bctx: TrustedContext) -> TrustedContext:
        """把业务域 ctx 的班级作用域补齐别名（C1-SYN ↔ CLASS-SYN-BUS-1）。

        为什么需要：Agent 路径（核心域 ctx）写异常记录时用的是 C1-SYN，
        而业务域 API 路径写的是 CLASS-SYN-BUS-1；读侧要能看到两条路径的写入，
        就必须让读 ctx 同时覆盖两个编号。授权仍是服务端判定：
        expand_scope 只对**原本就在作用域内**的班补别名，跨班请求依然 FAIL_AUTHZ。
        """
        return TrustedContext.from_session(
            bctx.user_id, bctx.role, bctx.tenant_id, CLS.expand_scope(bctx.class_scope_ids),
            bctx.trace_id, bctx.request_id)

    def _bctx(self, ctx: TrustedContext) -> TrustedContext:
        """核心域身份 -> 业务域上下文。

        Round-10 / A3: 以前这里把身份硬编码成 synthetic_contexts() 的三个工厂
        （教师->teacher_c1、U-SYN-B 之外的任何学生->student_a）。那意味着业务域表
        里的 reporter_user_id / teacher_user_id 与真实登录身份无关，只要有第三个
        学生就会把记录记到别人名下。现在改成**透传服务端注入的身份**，只把班级
        作用域规范化（canonical + 别名），因此：
          - user_id / role / tenant 全部来自 TrustedContext（永不来自 payload）；
          - 班级编号与核心域等值可比；
          - trace_id / request_id 保持不变，便于跨域串联。
        """
        return TrustedContext.from_session(
            ctx.user_id, ctx.role, ctx.tenant_id, CLS.expand_scope(ctx.class_scope_ids),
            ctx.trace_id, ctx.request_id)

    def _safe(self, exc: ContractError, ctx: TrustedContext) -> None:
        """app._err 会原样回显 detail；RAG FAIL_AUTHZ 的 detail.user_id 必须剥离。"""
        d = dict(exc.detail or {})
        d.pop("user_id", None)
        uid = ctx.user_id or ""

        def scrub(v):
            if isinstance(v, str):
                return v.replace(uid, "[REDACTED]") if uid and uid in v else v
            if isinstance(v, list):
                return [scrub(x) for x in v]
            if isinstance(v, dict):
                return {k: scrub(x) for k, x in v.items()}
            return v

        exc.detail = {k: scrub(v) for k, v in d.items()}
        raise exc

    def _rag(self, ctx: TrustedContext) -> CourseRAGService:
        return CourseRAGService(self.rag_index, ctx)

    def dispatch(self, method: str, pathname: str, query: Dict[str, Any],
                 ctx: TrustedContext, body: Dict[str, Any]) -> Optional[Tuple[int, Any]]:
        try:
            return self._inner(method, pathname, query, ctx, body)
        except ContractError as exc:
            self._safe(exc, ctx)

    def _inner(self, method: str, pathname: str, query: Dict[str, Any],
               ctx: TrustedContext, body: Dict[str, Any]) -> Optional[Tuple[int, Any]]:
        q = query or {}
        b = body or {}
        tag = {"ok": True, "local_substitute": True}

        # ---------------- 课程 RAG ----------------
        if method == "GET" and pathname == "/api/rag/search":
            # ⚠ 口径声明（RAG-EVIDENCE-SELECTION-04 / Round 21-D 审计修正）：
            # 本端点是**合成语料调试端点**，走 CourseRAGService（rag_index），
            # **不接真实库 assets/real/library.db**，也不读任何服务端配置
            # （V2_RAG_CANDIDATE_K / V2_RAG_ANSWER_CITATION_K 在这里完全无效）。
            # 这里的 3 是该合成路径的固定语义参数，**不是**「真实库检索被截断
            # 成 3 条」的证据。真实库链路的候选数/引用数请在
            # RealLibraryRAGService.search() 的观测面（candidate_k /
            # n_candidates / n_citations）上审计。
            res = self._rag(ctx).search(
                str(q.get("q") or "轨迹规划 碰撞检测"),
                str(q.get("task_version_id") or "TV-SYN-001"), 3)
            return 200, {**tag, "result": res.model_dump(),
                         "note": ("FILTER BEFORE RANK：越权/未授权片段连 idf 统计量"
                                  "都不参与。注意：本端点为合成语料调试口径，"
                                  "不代表真实库检索的候选数/引用数。")}
        if method == "GET" and pathname == "/api/rag/answer":
            text = self._rag(ctx).answer_with_evidence(
                str(q.get("q") or "工件坐标系如何标定"),
                str(q.get("task_version_id") or "TV-SYN-001"))
            return 200, {**tag, "answer": text,
                         "note": "逐条回查 chunk_id，resolved 才引用，否则不虚构来源。"}
        if method == "POST" and pathname == "/api/rag/verify":
            ids = b.get("citation_ids") or []
            if not isinstance(ids, list):
                raise ContractError(FailCode.FAIL_SCHEMA, "citation_ids must be a list")
            res = self._rag(ctx).verify_citations([str(x) for x in ids])
            return 200, {**tag, "result": res}

        # ---------------- 任务书 / 教案 / PPT 生成 ----------------
        if method == "GET" and pathname == "/api/generate/pack":
            tv = str(q.get("task_version_id") or "TV-SYN-001")
            if tv not in self._rag(ctx).derive_allowed_task_versions():
                raise ContractError(FailCode.FAIL_AUTHZ,
                                    "task_version_id not authorized for this class scope")
            req = GenerationRequest(
                task_version_id=tv,
                lesson_title="工业机器人离线编程 · 合成课次（本地替代）",
                goal="理解轨迹规划、工件坐标系标定与碰撞检测",
                steps=["阅读已发布课次任务书", "标定工件坐标系", "规划示教轨迹并避碰", "回放并核对结果"],
                materials=[
                    MaterialRef(evidence_id="EV-SYN-001", title="合成任务书（已授权）",
                                task_version_id=tv, authorized=True, summary="课次目标与步骤"),
                    MaterialRef(evidence_id="EV-SYN-DRAFT", title="未授权草稿",
                                task_version_id=tv, authorized=False, summary="草稿，应忽略"),
                    MaterialRef(evidence_id="EV-SYN-WRONG", title="别班资料",
                                task_version_id="TV-SYN-OTHER-CLASS", authorized=True,
                                summary="版本不匹配，应忽略"),
                ],
                class_id="C1-SYN", period_minutes=45)
            res = generate_teaching_pack(req)
            return 200, {**tag, "generator": GENERATOR_ID, "result": res.model_dump(),
                         "note": "确定性规则生成（非 LLM）；未授权/版本不符资料被忽略；needs_human_review 恒真。"}

        # ---------------- 教学图片资产 ----------------
        if method == "GET" and pathname == "/api/assets":
            entries = self.catalog.search(str(q.get("q") or ""), authorized_only=True)
            return 200, {**tag, "count": len(entries),
                         "assets": [e.model_dump() for e in entries],
                         "note": "只返回已授权资产；真实盘点 36,283 条仍全部待人工确认。"}
        if method == "GET" and pathname == "/api/assets/manifest":
            return 200, {**tag, "manifest": self.catalog.export_manifest(),
                         "note": "导出白名单，不含授权状态/敏感检查状态/来源备注。"}
        if method == "POST" and pathname == "/api/assets/reuse":
            rec = self.catalog.reuse(str(b.get("asset_id") or ""),
                                     str(b.get("target") or ""), ctx=ctx)
            return 200, {**tag, "reuse": rec.model_dump(),
                         "note": "教师权限 + 合规硬门禁；未授权/未复核一律 FAIL_AUTHZ。"}

        # ---------------- 异常上报 ----------------
        if method == "POST" and pathname == "/api/anomaly/propose":
            prop = self.anomaly.build_anomaly_proposal(self._bctx(ctx), b)
            return 200, {**tag, "proposal": prop, "writes": 0,
                         "note": "仅生成提案，绝不写业务表；须 CONFIRM 才落库。"}
        if method == "POST" and pathname == "/api/anomaly/commit":
            # R22C1: this is the OTHER resume-style entry point (the GUI posts a
            # proposal dict straight to commit, bypassing the graph). Without an
            # ownership check here, commit_anomaly() stamps reporter_user_id =
            # whoever is calling, so a foreign proposal would be written under
            # the attacker's name. Fail-closed: a legacy proposal is accepted
            # only when training_runs proves who owns reporter_run_id.
            #
            # CANCEL/MODIFY are checked too: they write nothing, but they are the
            # same confirmation surface and must not become an oracle for other
            # people's proposals.
            incoming = b.get("proposal") or {}
            _allowed, _evidence, _why = POWN.authorize_proposal(
                incoming, self._bctx(ctx),
                core_session_factory=self.core_Session,
                business_session_factory=self.anomaly.Session)
            if not _allowed:
                raise ContractError(
                    FailCode.FAIL_AUTHZ, POWN.failure_message(_why),
                    detail={"operation_id": _why.get("operation_id"),
                            "reason": _why.get("reason"),
                            "evidence": _why.get("evidence")})
            out = self.anomaly.commit_anomaly(self._bctx(ctx), b.get("proposal") or {},
                                              str(b.get("confirm_action") or ""))
            if out is None:
                return 200, {**tag, "committed": False, "writes": 0,
                             "note": "CANCEL/MODIFY 不写业务表。"}
            return 200, {**tag, "committed": True, "writes": 1, "result": asdict(out)}

        if method == "GET" and pathname == "/api/anomaly/queue":
            # Round-7: 教师侧「安全优先队列」（SAFETY 先、severity 降序）。
            # 越权 -> FAIL_AUTHZ（不是空列表、不是 404）；状态恒 student_reported。
            raw_cid = str(q.get("class_id") or "")
            # 同一个班在演示里有两个命名空间（核心 C1-SYN / 业务 CLASS-SYN-BUS-1），
            # 写侧两条路径都用过，所以读侧按别名一起查（服务端仍逐条校验作用域）。
            items = self.anomaly.list_safety_queue(
                self._with_core_aliases(self._bctx(ctx)),
                CLS.expand(raw_cid) or [raw_cid])
            return 200, {**tag, "count": len(items), "queue": items,
                         "priority_rule": "category=SAFETY first, then severity desc, then newest",
                         "class_aliases": CLS.describe()["version"],
                         "note": "status 恒为 student_reported；verified 只反映是否存在教师核验行；本接口不写业务表（F09）。"}

        if method == "POST" and pathname == "/api/anomaly/verify":
            # Round-8: 教师「实际能做什么」的写入入口。核验落独立表
            # （AnomalyVerificationRow + AnomalyAuditRow），**绝不改动**
            # AnomalyReportRow.status —— 学生自报永远不会被自动升级（F09）。
            # 权限：require_teacher(ctx, class_id)，跨班一律 FAIL_AUTHZ。
            payload = dict(b or {})
            cid = str(payload.get("class_id") or "")
            if cid:
                payload["class_id"] = self._biz_class_id(cid)
            out = self.anomaly.verify_anomaly(self._bctx(ctx), payload)
            return 200, {**tag, "result": asdict(out), "writes": 1 if out.created else 0,
                         "note": "教师核验写独立表；报告状态仍为 student_reported（F09）；同一 operation_id 幂等。"}

        # ---------------- 预约 / 审批 / 设备 / 报修 / 训练生命周期 ----------------
        # V2-CORE-BUSINESS-REBASE：真实业务链（学生选任务 -> 看设备/工位 -> 查时段
        # -> 提交预约 -> 教师审批 -> 训练开始/结束 -> 释放设备 -> 教师查看记录）。
        # 人机安全边界：只操作合成/模拟设备，绝不驱动真实硬件、绝不自动判定设备安全。
        # 合成学校规则（SYNTHETIC SCHOOL RULE，非真实校规）：见 booking.py 模块头。
        SYNTH_RULE = ("合成学校规则（SYNTHETIC SCHOOL RULE，非真实校规）："
                      "R1 学生预约需本班教师审批；R2 同一设备同一时段排他；"
                      "R3 检修设备不可预约；R4 训练结束必须显式释放设备；"
                      "R5 取消仅 pending/approved 且立即释放占用。真实规则待人工确认。")
        bctx = self._bctx(ctx)

        if method == "GET" and pathname == "/api/booking/equipment":
            scope = set(bctx.class_scope_ids)
            eqs = [{"equipment_id": e, "class_id": c,
                    "status": self.booking.equipment_status(e)}
                   for e, c in self._equipment_class.items() if c in scope]
            return 200, {**tag, "equipment": eqs,
                         "note": "仅列出本班合成/模拟设备；跨班设备不出现在结果里。",
                         "synthetic_school_rule": SYNTH_RULE}

        # 查询可用时段（真实时段资源模型，只读；设备 available + 无占用 + 未检修）。
        if method == "GET" and pathname == "/api/booking/slots":
            rows = self.booking.slots.list_slots(
                bctx, str(q.get("equipment_id") or ""), str(q.get("date") or ""))
            return 200, {**tag, "count": len(rows), "slots": rows,
                         "available_count": sum(1 for r in rows if r["available"]),
                         "synthetic_school_rule": SYNTH_RULE,
                         "note": "可用=设备 available 且该时段无 pending/approved/in_use/completed 占用且未被检修阻断。"}

        # ---------------- WP02 / TA-21：资源树与区间预约 ----------------
        # 教师入口：先看资源树与档期，再决定批准或改约。
        # 读取一律带硬班级作用域（跨班 FAIL_AUTHZ，不静默过滤成空列表）。
        if method == "GET" and pathname == "/api/teacher/resources":
            cid = str(q.get("class_id") or (bctx.class_scope_ids[0] if bctx.class_scope_ids else ""))
            nodes = self.resource_tree.list_nodes(bctx, cid)
            return 200, {**tag, "class_id": cid, "count": len(nodes), "nodes": nodes,
                         "synthetic_school_rule": SYNTH_RULE,
                         "note": "本班资源树（整室 -> 工位 -> 设备）。chain 为祖先链，"
                                 "用于解释父子占用如何传导。"}

        if method == "GET" and pathname == "/api/teacher/resource_availability":
            # 单资源某一天的档期：占用行 + 请求区间是否可用。
            # 只读，绝不写库；与提交路径共用同一套判定函数，避免"查询说能约、提交被拒"。
            resource_id = str(q.get("resource_id") or "")
            date = str(q.get("date") or "")
            start = str(q.get("start") or "")
            end = str(q.get("end") or "")
            verdict = None
            if start and end:
                verdict = self.resource_tree.check_availability(
                    bctx, resource_id, date, start, end)
            return 200, {**tag, "resource_id": resource_id, "date": date,
                         "verdict": verdict,
                         "synthetic_school_rule": SYNTH_RULE,
                         "note": "available=false 时 reason 区分 resource_conflict 与 "
                                 "resource_in_maintenance；附带冲突预约与区间，便于改约。"}

        if method == "POST" and pathname == "/api/booking/resource_create":
            # 按资源节点 + 半开区间预约（status=pending，仍需教师审批）。
            # 冲突/检修 -> 400 FAIL_BUSINESS_VALIDATION（与既有 create 同语义）。
            # 并发下由服务层的祖先链互斥锁 + 区间判定保证恰一笔成功（TA-20）。
            out = self.resource_tree.create_resource_booking(bctx, b)
            return 200, {**tag, "result": asdict(out),
                         "synthetic_school_rule": SYNTH_RULE,
                         "note": "按资源节点预约；冲突或检修拒绝。并发争用下只有一笔成功。"}

        # 教师查看记录（列表 / 单条详情 / 审计链）。
        if method == "GET" and pathname == "/api/booking/list":
            cid = str(q.get("class_id") or (bctx.class_scope_ids[0] if bctx.class_scope_ids else ""))
            rows = self.booking.list_bookings(bctx, cid)
            return 200, {**tag, "count": len(rows), "bookings": rows,
                         "synthetic_school_rule": SYNTH_RULE,
                         "note": "教师查看本班预约记录；硬班级作用域，跨班 FAIL_AUTHZ。"}
        if method == "GET" and pathname == "/api/booking/detail":
            detail = self.booking.booking_detail(bctx, str(q.get("booking_id") or ""))
            audits = []
            if bctx.is_teacher():
                try:
                    audits = self.booking.list_audits(bctx, str(q.get("booking_id") or ""))
                except ContractError:
                    audits = []
            return 200, {**tag, "booking": detail, "audits": audits,
                         "synthetic_school_rule": SYNTH_RULE,
                         "note": "详情含 task_version_id/training_run_id 字符串镜像与生命周期时间戳；审计 actor_hash 已脱敏。"}

        if method == "POST" and pathname == "/api/booking/create":
            # 可选 task_version_id / slot_date / slot_start / slot_end 由 payload 传入
            # （纯字符串镜像，不建跨库 FK）；身份字段绝不接受。
            out = self.booking.create_booking(bctx, b)
            return 200, {**tag, "result": asdict(out),
                         "synthetic_school_rule": SYNTH_RULE}
        if method == "POST" and pathname == "/api/booking/approve":
            out = self.booking.approve_booking(bctx,
                                               str(b.get("booking_id") or ""),
                                               str(b.get("decision") or ""))
            return 200, {**tag, "result": asdict(out),
                         "note": "仅教师可审批；仅 pending 可迁移（合成规则 R1）。",
                         "synthetic_school_rule": SYNTH_RULE}

        # 训练生命周期：start(approved->in_use) / end|finish(in_use->completed)
        # / release(completed->released) / cancel(pending|approved->cancelled)。
        # 每个动作要求 operation_id（幂等键）+ booking_id；start 可带 training_run_id。
        if method == "POST" and pathname == "/api/booking/start":
            out = self.booking.start_training(bctx, b)
            return 200, {**tag, "result": asdict(out), "synthetic_school_rule": SYNTH_RULE,
                         "note": "approved->in_use；记录 training_run_id 字符串镜像。"}
        if method == "POST" and pathname in ("/api/booking/end", "/api/booking/finish"):
            out = self.booking.finish_training(bctx, b)
            return 200, {**tag, "result": asdict(out), "synthetic_school_rule": SYNTH_RULE,
                         "note": "in_use->completed；设备仍占用，须显式 release。"}
        if method == "POST" and pathname == "/api/booking/release":
            out = self.booking.release_equipment(bctx, b)
            return 200, {**tag, "result": asdict(out), "synthetic_school_rule": SYNTH_RULE,
                         "note": "completed->released；释放设备，时段重新可用。"}
        if method == "POST" and pathname == "/api/booking/cancel":
            out = self.booking.cancel_booking(bctx, b)
            return 200, {**tag, "result": asdict(out), "synthetic_school_rule": SYNTH_RULE,
                         "note": "pending/approved->cancelled；立即释放占用（合成规则 R5）。"}

        if method == "POST" and pathname == "/api/booking/repair":
            out = self.booking.report_repair(bctx, b)
            return 200, {**tag, "result": asdict(out),
                         "synthetic_school_rule": SYNTH_RULE,
                         "note": "教师/学生显式报修 -> 模拟设备 in_repair；绝不驱动真实硬件。"}
        if method == "POST" and pathname == "/api/booking/close":
            out = self.booking.close_repair(bctx, str(b.get("ticket_id") or ""))
            return 200, {**tag, "result": asdict(out),
                         "note": "仅教师可关闭工单并恢复模拟设备 available（显式动作）。",
                         "synthetic_school_rule": SYNTH_RULE}

        # ---------------- P1: 自然语言预约入口（Agent 交互） ----------------
        # 三段式：查询(只读) -> 提案(不写库) -> 确认(调确定性服务落库)。
        # 冻结契约不变：不新增 ToolName/AgentState/FailCode，模型只读 + 人工确认。
        if method == "POST" and pathname == "/api/booking/nl_query":
            utterance = str(b.get("utterance") or "")
            equipment_id = str(b.get("equipment_id") or "")
            date = str(b.get("date") or "") or self.booking_coord.parse_date(utterance)
            intent = self.booking_coord.detect_intent(utterance)
            res = self.booking_coord.query_availability(bctx, equipment_id, date)
            return 200, {**tag, "intent": intent, "utterance": utterance,
                         "options": res["options"],
                         "available_count": res["available_count"],
                         "total_slots": res["total_slots"],
                         "unavailable": res["unavailable"],
                         "rules": res["rules"], "rule_source": res["rule_source"],
                         "synthetic_school_rule": SYNTH_RULE,
                         "note": "只读查询；未写入任何记录。模型/前端随后可提出\"预约第N个时段\"。"}

        if method == "POST" and pathname == "/api/booking/nl_propose":
            utterance = str(b.get("utterance") or "")
            equipment_id = str(b.get("equipment_id") or "")
            date = str(b.get("date") or "") or self.booking_coord.parse_date(utterance)
            intent = self.booking_coord.detect_intent(utterance)
            ordinal = self.booking_coord.parse_ordinal(utterance) or int(b.get("ordinal") or 1)
            qres = self.booking_coord.query_availability(bctx, equipment_id, date)
            prop = self.booking_coord.build_proposal(
                bctx, equipment_id=equipment_id, date=date,
                options=qres["options"], ordinal=ordinal,
                purpose=str(b.get("purpose") or ""),
                task_version_id=str(b.get("task_version_id") or ""))
            # 服务端持有提案：确认时必须回传同一 proposal_id，防止伪造字段。
            self._pending_proposals[prop.proposal_id] = prop
            return 200, {**tag, "intent": intent, "proposal": prop.as_dict(),
                         "preview_text": prop.preview_text(),
                         "writes": 0,
                         "synthetic_school_rule": SYNTH_RULE,
                         "note": "结构化提案已生成，确认前不写入任何业务记录。"}

        if method == "POST" and pathname == "/api/booking/nl_confirm":
            pid = str(b.get("proposal_id") or "")
            decision = str(b.get("decision") or "confirm")
            prop = self._pending_proposals.get(pid)
            if prop is None:
                return 404, {**tag, "error": "proposal_not_found",
                             "note": "提案须由服务端生成；不接受客户端自造提案。"}
            res = self.booking_coord.confirm(bctx, prop, decision)
            if decision == "confirm":
                self._pending_proposals.pop(pid, None)
            return 200, {**tag, "result": res,
                         "synthetic_school_rule": SYNTH_RULE,
                         "note": "确认后由服务端确定性服务落库并写审计；权限与冲突在服务端重新判定。"}

        # ---------------- 教师核验 / 状态 ----------------
        if method == "POST" and pathname == "/api/teacher/verify_difficulty":
            # Round-9: 与队列读侧同一条规则 —— 教师可以用「核心域编号 C1-SYN」或
            # 「业务域编号 CLASS-SYN-BUS-1」指称同一个班。expand 只给**已在作用域内**
            # 的班补别名，跨班仍然 FAIL_AUTHZ。不是特殊映射，是同一张权威表。
            out = self.verification.verify_difficulty(
                self._with_core_aliases(self._bctx(ctx)), b)
            return 200, {**tag, "result": asdict(out),
                         "note": "教师显式核验落独立表；学生自报 student_reported 绝不自动升级（F09）。"}
        if method == "GET" and pathname == "/api/teacher/difficulty_status":
            st = self.verification.difficulty_status_for_teacher(
                self._with_core_aliases(self._bctx(ctx)), str(q.get("class_id") or ""),
                str(q.get("record_id") or ""))
            return 200, {**tag, "status": st,
                         "note": "claim_status 恒 student_reported；verified 只由教师核验行决定（F09）。"}

        return None