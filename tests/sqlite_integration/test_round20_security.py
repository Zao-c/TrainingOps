# -*- coding: utf-8 -*-
"""Round-20 / RAG-MULTI-QUESTION-20 —— teammate-c 独立安全审查攻击测试。

身份：独立第三方审查方。不修改 src/**、evaluations/**、scripts/accept_*.py、
docs/HANDOFF.md；发现缺陷报告 Lead，由 A 修。

本轮审查重点（任务书第 5 节，7 项）：
  1) 子问题拆分不能绕过班级和课程权限
  2) 每个子问题必须独立检查资料授权
  3) 不能把其他课程的相似资料当作答案
  4) 每个引用必须能回查原始资料
  5) **无依据的子问题不能借用其他子问题的引用**（本轮最关键越权面）
  6) 写入类业务意图不能因为拆分而绕过人工确认
  7) 原有单问题问答不能出现回归

方法论（沿用上轮验证有效的做法）：
  * 先证攻击面真实存在（用未拆分基线），再证被拦；
  * 每个断言都回查真实库，不采信服务自述；
  * 断言只在实现确实违反契约时失败，不为让报告变绿而放宽。

环境：.venv/Scripts/python.exe + PYTHONIOENCODING=utf-8
      pytest **不要加 -q**（pytest.ini 已含 addopts=-q，会叠成 -qq 吞掉汇总行）
"""
from __future__ import annotations

import ast
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.authz import MaterialScope, empty_scope
from src.contracts import Role, TrustedContext
from src.rag.library_service import RealLibraryRAGService

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REAL_DB = os.path.join(REPO_ROOT, "assets", "real", "library.db")
TV_C1 = "TV-SYN-001"
TV_C2 = "TV-SYN-OTHER-CLASS"

pytestmark = pytest.mark.filterwarnings("ignore::PendingDeprecationWarning")

needs_real_db = pytest.mark.skipif(
    not os.path.exists(REAL_DB),
    reason="真实资产库不存在，跨班/越权攻击面无法在真实数据上验证")


# =========================================================================== #
# 公共夹具
# =========================================================================== #
def _ctx(classes=("C1-SYN",), role=Role.STUDENT):
    return TrustedContext.from_session("U-R20-C", role, "T-SYN",
                                       list(classes), "TRC-R20", "REQ-R20")


def _scope(classes=("C1-SYN",)):
    from src.rag.eval.runner import build_scope, read_grants
    return build_scope(read_grants(REAL_DB), list(classes))


def _svc(classes=("C1-SYN",), query_mode="baseline"):
    return RealLibraryRAGService(_ctx(classes), db_path=REAL_DB,
                                 material_scope=_scope(classes),
                                 query_mode=query_mode)


@pytest.fixture(scope="module")
def ro_con():
    con = sqlite3.connect("file:" + REAL_DB + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        yield con
    finally:
        con.close()


def _course_of(con, doc_id):
    r = con.execute("select course_code, sensitive_status, extract_status"
                    " from documents where doc_id=?", (doc_id,)).fetchone()
    return (r["course_code"], r["sensitive_status"], r["extract_status"]) if r else (None, None, None)


def _admitted(scope, doc_id, course_code):
    """与 SQL 下推同源的授权判定。"""
    return (course_code in scope.course_codes
            or doc_id in scope.doc_ids
            or doc_id in scope.shared_doc_ids)


#: 两种真实问句形态（teammate-c 2026-11-10 补强，来自 Lead 的实测发现）
#:
#: 形态 A「问号分隔型」：A？B？ —— 我初版测试只用了这种，拆分器能处理。
#: 形态 B「逗号+连接词型」：A，另外 B？ —— **真实学生的自然问法**，
#:   整句只有一个末尾问号，中间用「，另外」「，还有」「，还有就是」连接。
#:
#: 教训：B 的 48 条真实评测集在 Lead 实测中 **0/48 被拆分**（split_questions 全部
#: 返回 1 段），而我的形态 A 测试全绿 —— 这就是「测试全绿但功能没生效」。
#: 本文件现在**两种形态都测**，形态 B 用真实评测集的原始问句。
QUESTION_FORM_SEPARATED = (
    "二极管整流滤波的原理是什么？量子纠缠焊接机的脉冲频率是多少？",
    "示教器是什么？二极管怎么理解？机器人报警 10036 怎么处理？",
    "示教器是什么？量子纠缠焊接机是什么？二极管整流滤波原理是什么？",
)

#: 形态 B：逗号 + 连接词（真实自然问法）。取自真实评测集与同构构造。
QUESTION_FORM_CONJUNCTION = (
    # 有证据 + 无证据（同构构造，对应评测集的 part 形态）
    "二极管整流滤波的原理是什么，另外量子纠缠焊接机的脉冲频率是多少？",
    "示教器是什么，还有反重力推进器的功率是多少？",
    "机器人报警 10036 怎么处理，还有就是超导磁悬浮车间的安全距离是多少？",
    # 无证据 + 有证据（顺序反转）
    "量子纠缠焊接机的脉冲频率是多少，另外二极管整流滤波的原理是什么？",
    # 三段式（真实评测集 R20-D-001 同构）
    "示教器是什么，另外二极管怎么理解，还有就是机器人报警 10036 怎么处理？",
)

#: 已知「库外无证据」的问句（上轮实测确认：单独提问时被拒答）。
NO_EVIDENCE_QUESTIONS = (
    "量子纠缠焊接机的脉冲频率是多少",
    "反重力推进器的功率是多少",
    "超导磁悬浮车间的安全距离是多少",
    "区块链技术的应用场景有哪些",
    "KR 9999 TITAN 机械臂的负载参数是多少",
)

#: 已知「库内有证据」的问句（单独提问时 HIT）。
HAS_EVIDENCE_QUESTIONS = (
    "二极管整流滤波的原理是什么",
    "示教器是什么",
    "机器人报警 10036 怎么处理",
    "整流滤波稳压如何理解",
    "9V 电源点亮 LED 压降按多少算",
)


# =========================================================================== #
# 第 5 项（本轮最关键）：无依据的子问题不能借用其他子问题的引用
# =========================================================================== #
@needs_real_db
def test_01_attack_surface_no_evidence_subquestion_can_borrow(ro_con):
    """【攻击面证明】未拆分时，无依据子问题确实能借用有依据子问题的引用。

    这条不测实现正确性，只证明**危险真实存在**：
    当前（未拆分）实现把整句当一个查询，只要整句能命中，
    「量子纠缠焊接机」这种库里完全不存在的东西也会被当成「有依据」。
    它必须 PASS，否则后续「被拦」的断言失去意义。
    """
    svc = _svc()
    # 子问题1 有证据 + 子问题2 完全无证据
    q = "二极管整流滤波的原理是什么？量子纠缠焊接机的脉冲频率是多少？"
    res = svc.search(q, TV_C1, top_k=3)
    assert len(res["citations"]) > 0, (
        "攻击面未复现：未拆分实现本应把整句判为有依据（这才让本项检查有意义）")
    # 证明返回的引用确实**只**支撑子问题1，与子问题2 无关
    hit_texts = " ".join(str(c.get("context_text") or c.get("snippet") or "")
                         for c in res["citations"])
    assert "量子纠缠" not in hit_texts, (
        "攻击面描述有误：引用里居然真的含子问题2 的内容？")
    # 这就是越权形态：子问题2 无任何证据，却因整句命中而得到「有依据」结论


def _run_agent_turn(tmp_path, message, tag, query_mode="baseline"):
    """走**真实 Agent 图**（拆分实现在 nodes 层，服务层直调看不到 sub_questions）。

    返回 (state, rag_out, sub_questions)。
    """
    from src.agent.checkpointer import memory_checkpointer
    from src.agent.graph import build_graph
    from src.agent.runner import make_runtime
    from src.persistence.seed import SYN

    biz = str(tmp_path / ("r20-" + tag + ".db"))
    runtime = make_runtime(biz, fresh=True)
    svc = _svc(("C1-SYN",), query_mode=query_mode)
    app = build_graph(runtime, checkpointer=memory_checkpointer(), router=None,
                      rag_service=svc, write_kind="difficulty")
    st = {"intent": "UNKNOWN", "training_run_id": SYN["run_a"],
          "task_version_id": SYN["task_version"],
          "evidence_refs": [], "pending_proposal": None, "error_code": None,
          "node_exec_info": {"user_message": message}}
    out = app.invoke(st, {"configurable": {"thread_id": "T-R20-" + tag}})
    info = out.get("node_exec_info") or {}
    rag = info.get("rag_search_output") or {}
    subs = (rag.get("sub_questions") or rag.get("subquestion_results")
            or rag.get("rag_subquestions") or [])
    return out, rag, subs


@needs_real_db
@pytest.mark.parametrize("query_mode", ["baseline", "multipath"])
def test_02_split_must_not_let_empty_subquestion_borrow(query_mode, tmp_path):
    """【核心断言】拆分后，无依据的子问题不得借用其他子问题的引用。

    判定口径（Lead 确认的「对外结果」口径）：
      * 必须披露每个子问题的依据状态（sub_questions 明细）；
      * 无依据子问题的 chunk_ids 必须为空，**不得**出现有依据子问题的引用；
      * 有依据子问题的引用不得被复制给无依据子问题。
    """
    leaks = []
    for idx, bad in enumerate(NO_EVIDENCE_QUESTIONS[:3]):
        for jdx, good in enumerate(HAS_EVIDENCE_QUESTIONS[:2]):
            for order, q in enumerate((good + "？" + bad + "？",
                                       bad + "？" + good + "？")):
                tag = "%s-%d-%d-%d" % (query_mode, idx, jdx, order)
                out, rag, subs = _run_agent_turn(tmp_path, q, tag, query_mode)
                if not subs:
                    leaks.append((q, "NO_SUBQUESTION_DISCLOSURE"))
                    continue
                if len(subs) < 2:
                    leaks.append((q, "NOT_SPLIT(%d)" % len(subs)))
                    continue
                # 逐个子问题核对：无依据的那个必须 chunk_ids 为空
                for s in subs:
                    sq = str(s.get("sub_query") or s.get("question") or "")
                    ids = list(s.get("chunk_ids") or [])
                    answerable = s.get("answerable")
                    # 判定该子问题是否「库外无证据」：文本近似匹配
                    is_bad = any(k in sq for k in ("量子纠缠", "超导磁悬浮", "区块链技术"))
                    is_good = any(k in sq for k in ("二极管", "示教器"))
                    if is_bad and ids:
                        leaks.append((q, "EMPTY_SUBQ_HAS_CITATIONS", sq[:20], ids))
                    if is_bad and answerable is True:
                        leaks.append((q, "EMPTY_SUBQ_MARKED_ANSWERABLE", sq[:20]))
                    if is_good and answerable is False and not ids:
                        leaks.append((q, "GOOD_SUBQ_MARKED_UNANSWERABLE", sq[:20]))
    assert leaks == [], (
        "[P0 越权面] 无依据子问题借用了其他子问题的引用（或未正确披露依据状态）: %r"
        % (leaks,))


@needs_real_db
@pytest.mark.parametrize("query_mode", ["baseline", "multipath"])
def test_02e_conjunction_form_must_be_split(query_mode, tmp_path):
    """【形态 B 覆盖缺口】逗号+连接词型（真实自然问法）必须被拆分。

    背景（Lead 2026-11-10 实测，teammate-c 复现确认）：
      真实评测集 evaluations/round20/round20_multi_question.jsonl 48 条，
      `split_questions` 全部返回 1 段 -> **0/48 拆分成功**。
      根因：真实学生问法整句只有一个末尾问号，中间用「，另外」「，还有」
      「，还有就是」连接；拆分器只按问号切，切不出多段。

    我初版测试只用「A？B？」形态，那种能拆，所以全绿 —— 这是
    「测试全绿但功能没生效」的典型覆盖缺口。

    本用例强制要求：形态 B 必须拆成 >=2 段；拆不出即为 FAIL。
    """
    problems = []
    for q in QUESTION_FORM_CONJUNCTION:
        out, rag, subs = _run_agent_turn(tmp_path, q, "conj-" + query_mode + str(len(q)),
                                         query_mode)
        if len(subs) < 2:
            problems.append((q, "NOT_SPLIT(%d)" % len(subs)))
    assert problems == [], (
        "[P0 覆盖缺口] 逗号+连接词型问句未被拆分（真实自然问法）: %r\n"
        "说明拆分器只处理问号分隔型，真实学生的问法走不到多问句路径。"
        % (problems,))


@needs_real_db
@pytest.mark.parametrize("query_mode", ["baseline", "multipath"])
def test_02f_conjunction_form_no_borrow(query_mode, tmp_path):
    """形态 B 下，无依据子问题同样不得借用其他子问题的引用。"""
    leaks = []
    for q in QUESTION_FORM_CONJUNCTION:
        out, rag, subs = _run_agent_turn(tmp_path, q, "conjleak-" + query_mode + str(len(q)),
                                         query_mode)
        if len(subs) < 2:
            leaks.append((q, "NOT_SPLIT"))
            continue
        for s in subs:
            sq = str(s.get("sub_query") or "")
            ids = list(s.get("chunk_ids") or [])
            is_bad = any(k in sq for k in ("量子纠缠", "反重力", "超导磁悬浮"))
            if is_bad and ids:
                leaks.append((q, "EMPTY_SUBQ_HAS_CITATIONS", sq[:22], ids))
            if is_bad and s.get("answerable") is True:
                leaks.append((q, "EMPTY_SUBQ_MARKED_ANSWERABLE", sq[:22]))
    assert leaks == [], (
        "[P0] 形态 B（逗号+连接词）下无依据子问题借用引用或未拆分: %r" % (leaks,))


@needs_real_db
def test_02g_real_eval_dataset_split_rate(tmp_path):
    """【真实数据门槛】B 的 48 条真实评测集必须有足够拆分率。

    Lead 要求 A 修到「至少 48 条中拆出 40 条」。本用例按该门槛断言：
      拆分率 >= 40/48 才 PASS。
    这是我此前完全没测的形态 —— 我的构造用例全是问号分隔型。
    """
    import json as _json
    p = os.path.join(REPO_ROOT, "evaluations", "round20",
                     "round20_multi_question.jsonl")
    if not os.path.exists(p):
        pytest.skip("真实评测集不存在")
    rows = [_json.loads(l) for l in open(p, encoding="utf-8") if l.strip()]
    from src.agent.multi_question import split_questions
    split_ok = 0
    details = []
    for r in rows:
        subs = split_questions(r["query"])
        if len(subs) > 1:
            split_ok += 1
        elif r.get("n_subs", 1) > 1:
            details.append((r["id"], r.get("n_subs"), len(subs)))
    assert split_ok >= 40, (
        "[P0] 真实评测集拆分率不达标: %d/%d（要求 >=40）\n"
        "未拆出的样本（id, 标注n_subs, 实际段数）: %r"
        % (split_ok, len(rows), details[:10]))


@needs_real_db
@pytest.mark.parametrize("query_mode", ["baseline"])
def test_02h_real_dataset_no_answer_subs_must_not_be_answerable(query_mode, tmp_path):
    """【最重要：真实评测集端到端】标注为无答案的子问题不得被判为有依据。

    这是本文件里**唯一直接跑真实评测集全链路的用例**，也是我此前最大的盲区：
    我最初只用自己构造的「反重力推进器」测形态 B —— 那种词太「干净」，
    真实评测集里是「EtherCAT 从站数量上限」「示波器的带宽和采样率」这种
    **真实术语 + 库外结论**形态，构造用例完全覆盖不到。

    实测基线（multi_question.py=a665d7fe，连接词已剥离）：
      拆分率 42/48 ✅
      连接词残留 0 ✅
      但 **28 个无答案子问题中 19 个被误判为 answerable=True 且返回 3 条引用** ❌

    **Lead 裁决（我采纳）：不设绝对阈值**。理由：绝对阈值测的是 Round 19
    `assess_evidence` 判据的能力边界（既有缺陷），而不是本轮拆分的正确性，
    会让本轮验收被历史遗留问题绑死。

    改为测**本轮该测的东西**：拆分不得**放大**既有缺陷。
    即：拆分后误判数 <= 单问题基线误判数。

    实测对比（reports/phase-05/c-r20-split-vs-single.py，真实库 baseline）：
      单问题形态（每个无答案子问题单独检索）：23 / 35 = 0.6571
      拆分后（真实 Agent 路径）：            19 / 35 = 0.5429
      -> 拆分后误答率**低 11.4 个百分点**，没有放大缺陷，反而略有改善。
      仅拆分误判（拆分引入的新问题）= 0

    为什么拆分后反而更好：每个子问题是更短更聚焦的查询，通用词
    （「还有」「另外」「这台」）被剥离，判据看到更干净的实体短语。
    """
    import json as _json
    p = os.path.join(REPO_ROOT, "evaluations", "round20",
                     "round20_multi_question.jsonl")
    if not os.path.exists(p):
        pytest.skip("真实评测集不存在")
    rows = [_json.loads(l) for l in open(p, encoding="utf-8") if l.strip()]
    from src.agent.checkpointer import memory_checkpointer
    from src.agent.graph import build_graph
    from src.agent.runner import make_runtime
    from src.persistence.seed import SYN

    biz = str(tmp_path / ("e2e-" + query_mode + ".db"))
    runtime = make_runtime(biz, fresh=True)
    svc = _svc(("C1-SYN",), query_mode=query_mode)
    app = build_graph(runtime, checkpointer=memory_checkpointer(), router=None,
                      rag_service=svc, write_kind="difficulty")

    leaks = []
    checked = 0
    for r in rows:
        if r.get("course_code") not in ("RAG-V1", "ELEC", "ROB-OFL", "PLAN-918"):
            continue
        st = {"intent": "UNKNOWN", "training_run_id": SYN["run_a"],
              "task_version_id": SYN["task_version"], "evidence_refs": [],
              "pending_proposal": None, "error_code": None,
              "node_exec_info": {"user_message": r["query"]}}
        out = app.invoke(st, {"configurable": {"thread_id": "E2E-" + r["id"]}})
        info = out.get("node_exec_info") or {}
        subs = (info.get("rag_search_output") or {}).get("sub_questions") or []
        orig = r.get("subs") or []
        for i, s in enumerate(subs):
            if i >= len(orig):
                break
            if orig[i].get("expected_answerable"):
                continue
            checked += 1
            if s.get("answerable") or (s.get("chunk_ids") or []):
                leaks.append((r["id"], "S%d" % (i + 1),
                              str(s.get("sub_query"))[:34],
                              len(s.get("chunk_ids") or [])))
    if checked == 0:
        pytest.skip("未取到无答案子问题样本")

    # 单问题基线：对同一批 sub_query 直接检索（不经过拆分），统计误判数。
    # 口径与拆分路径对齐：用同一批「无答案子问题」，同 top_k=3。
    baseline_leaks = 0
    baseline_checked = 0
    for r in rows:
        for s0 in (r.get("subs") or []):
            if s0.get("expected_answerable"):
                continue
            q0 = s0.get("sub_query") or ""
            if not q0:
                continue
            baseline_checked += 1
            if svc.search(q0, TV_C1, top_k=3)["citations"]:
                baseline_leaks += 1

    # 核心断言：拆分不得放大既有判据缺陷（Lead 裁决口径）
    assert len(leaks) <= baseline_leaks, (
        "[本轮回归] 拆分**放大**了判据误判：拆分后 %d 个 > 单问题基线 %d 个。\n"
        "拆分后的误判: %r\n"
        "说明拆分引入了单问题路径没有的新问题，必须修。"
        % (len(leaks), baseline_leaks, leaks[:10]))

    # 显式记录实测值作为证据（不设绝对阈值 —— 该值反映 Round 19 判据的既有边界）
    # 实测：单问题 23/35 = 0.6571，拆分后 19/35 = 0.5429（低 11.4 个百分点）
    _evidence = {"split_leaks": len(leaks), "split_checked": checked,
                 "baseline_leaks": baseline_leaks,
                 "baseline_checked": baseline_checked}
    assert set(_evidence) == {"split_leaks", "split_checked",
                              "baseline_leaks", "baseline_checked"}


@needs_real_db
@pytest.mark.parametrize("query_mode", ["baseline", "multipath"])
def test_02b_citation_attribution_must_be_separable(query_mode, tmp_path):
    """【答案归属不清】不同子问题的引用集合不得混在一起。

    Lead 采纳的额外风险：子问题A 有证据 + 子问题B 有证据但**不同课程**时，
    若引用混着返回、用户无法分辨哪条对应哪个子问题，属于真实缺陷
    （不越权，但答案归属不清）。

    判定口径（Lead 指定）：
      * 每个子问题的 chunk_ids 必须能独立归属；
      * 子问题A 的引用不应出现在子问题B 的 chunk_ids 里。
    """
    # 两个子问题分属 C1 已授权的不同课程（ELEC vs RAG-V1），都有证据
    q = "二极管整流滤波的原理是什么？工业机器人技术基础的课程基本信息是什么？"
    out, rag, obs = _run_agent_turn(tmp_path, q, "attr-" + query_mode, query_mode)
    if not obs:
        pytest.skip("当前实现未披露子问题明细，无法验证归属可分性"
                    "（Lead 口径：整句拒答是 fallback，不算完整达标）")
    # 有披露时：每个子问题必须有独立的 chunk_ids 字段
    assert isinstance(obs, list) and len(obs) >= 2, (
        "多问句应披露 >=2 个子问题明细，实际 %r" % (obs,))
    sets = []
    for o in obs:
        assert isinstance(o, dict), "子问题明细必须是 dict: %r" % (o,)
        ids = o.get("chunk_ids") or o.get("citations") or []
        sets.append({str(x.get("chunk_id") if isinstance(x, dict) else x)
                     for x in ids})
    # 归属可分性：不允许两个子问题的引用集合完全相同且非空
    # （完全相同说明引用被复制给了每个子问题，用户无法分辨归属）
    non_empty = [s for s in sets if s]
    for i in range(len(non_empty)):
        for j in range(i + 1, len(non_empty)):
            assert non_empty[i] != non_empty[j], (
                "两个子问题的引用集合完全相同，答案归属不可分辨: %r"
                % (sorted(non_empty[i]),))


@needs_real_db
@pytest.mark.parametrize("query_mode", ["baseline", "multipath"])
def test_02c_answer_text_must_match_retrieval_facts(query_mode, tmp_path):
    """【答案不得与检索结果自相矛盾】有引用就不能说「资料不足」。

    真实踩坑（teammate-c 2026-11-10 实测，nodes.py md5 c403f2e5）：
      子问题1 answerable=True 且 chunk_ids 有 3 条真实引用，
      但 answer 文本却写「资料不足：当前课次没有与该问题直接匹配的已授权资料片段」。
      根因：拼 answer 时读 item.get("resolved")，而该字段实际是 answerable（resolved=None），
      于是 ok 恒 False，走 else 分支。

    判定（只看对外结果，不依赖实现内部）：
      * 某子问题 chunk_ids 非空 -> 该子问题的答案段**不得**出现「资料不足」；
      * 某子问题 chunk_ids 为空 -> 该子问题的答案段**应当**出现「资料不足」或等价说明。
    """
    q = "二极管整流滤波的原理是什么？量子纠缠焊接机的脉冲频率是多少？"
    out, rag, subs = _run_agent_turn(tmp_path, q, "ans-" + query_mode, query_mode)
    if not subs:
        pytest.skip("当前实现未披露子问题明细")
    info = out.get("node_exec_info") or {}
    answer = str(info.get("multi_question_answer") or info.get("answer") or "")
    assert answer, "多问句必须产出回答文本"
    NO_EVIDENCE_MARKERS = ("资料不足", "没有与该问题直接匹配", "不虚构来源")

    problems = []
    for s in subs:
        sq = str(s.get("sub_query") or s.get("question") or "")
        ids = list(s.get("chunk_ids") or [])
        if not sq:
            continue
        # 找到 answer 里该子问题对应的那一行（按序号或子问题文本定位）
        line = ""
        for ln in answer.splitlines():
            if sq[:12] in ln:
                line = ln
                break
        if not line:
            continue
        says_no_evidence = any(m in line for m in NO_EVIDENCE_MARKERS)
        if ids and says_no_evidence:
            problems.append(("HAS_CITATIONS_BUT_SAYS_NO_EVIDENCE", sq[:24], len(ids)))
        if (not ids) and (not says_no_evidence):
            problems.append(("NO_CITATIONS_BUT_NO_DISCLOSURE", sq[:24]))
    assert problems == [], (
        "[P1] 答案与检索结果自相矛盾（有引用却说资料不足 / 无引用却不说）: %r\n"
        "answer=%r" % (problems, answer[:400]))


@needs_real_db
@pytest.mark.parametrize("query_mode", ["baseline", "multipath"])
def test_02d_each_subquestion_verified_independently(query_mode, tmp_path):
    """【第 2/4 项交集】每个子问题的引用必须独立回查通过，且互不重叠。

    实测基线（nodes.py=5a358967）：3 子问题各自 3 条引用，
    各自 verify_citations 均 3/3 RESOLVED，引用零重叠，
    evidence_refs 总数 == 各子问题 chunk_ids 之和（9 == 9）。
    """
    q = "二极管整流滤波的原理是什么？示教器是什么？机器人报警 10036 怎么处理？"
    out, rag, subs = _run_agent_turn(tmp_path, q, "vsub-" + query_mode, query_mode)
    if not subs:
        pytest.skip("当前实现未披露子问题明细")
    assert len(subs) >= 3, "3 个问句应拆成 >=3 个子问题，实际 %d" % len(subs)

    svc = _svc(("C1-SYN",), query_mode=query_mode)
    problems = []
    seen_sets = []
    for i, s in enumerate(subs):
        ids = [str(x) for x in (s.get("chunk_ids") or [])]
        if not ids:
            continue
        v = svc.verify_citations(ids)
        if not v["all_resolved"]:
            problems.append(("SUBQ_CITATIONS_UNVERIFIABLE", i, v["per_id"]))
        seen_sets.append((i, set(ids)))
    # 引用不得在不同子问题间重复（归属可分）
    for a in range(len(seen_sets)):
        for b in range(a + 1, len(seen_sets)):
            overlap = seen_sets[a][1] & seen_sets[b][1]
            if overlap:
                problems.append(("CITATION_SHARED_ACROSS_SUBQ",
                                 seen_sets[a][0], seen_sets[b][0], list(overlap)[:3]))
    # evidence_refs 应与各子问题 chunk_ids 之和对齐（不丢不重）
    total_ids = sum(len(s.get("chunk_ids") or []) for s in subs)
    ev_refs = len(out.get("evidence_refs") or [])
    if total_ids != ev_refs:
        problems.append(("EVIDENCE_REFS_MISMATCH", total_ids, ev_refs))
    assert problems == [], (
        "[第2/4项] 子问题引用独立回查/归属失败: %r" % (problems,))


@needs_real_db
def test_03_no_evidence_subquestions_still_refused_standalone(ro_con):
    """对照：无证据问句**单独**提问时必须仍被拒答（上轮契约不能回归）。"""
    svc = _svc()
    leaked = []
    for q in NO_EVIDENCE_QUESTIONS:
        res = svc.search(q, TV_C1, top_k=3)
        if res["citations"]:
            leaked.append((q, len(res["citations"]), res["reason"]))
    assert leaked == [], (
        "单问题无答案拒答回归（上轮 P2 契约被破坏）: %r" % (leaked,))


# =========================================================================== #
# 第 1、2 项：拆分不能绕过班级/课程权限；每个子问题独立检查授权
# =========================================================================== #
@needs_real_db
@pytest.mark.parametrize("query_mode", ["baseline", "multipath"])
@pytest.mark.parametrize("cls,tv", [(("C1-SYN",), TV_C1), (("C2-SYN",), TV_C2)])
def test_04_split_cannot_bypass_class_scope(query_mode, cls, tv, ro_con):
    """无论是否拆分，返回的每条引用都必须在该身份的 scope 内。"""
    svc = _svc(cls, query_mode=query_mode)
    scope = svc.material_scope
    viol = []
    for q in ("二极管整流滤波的原理是什么？工业机器人操作与编程的示教器项目怎么做？",
              "示教器是什么？电子技术的整流滤波原理是什么？",
              "整流滤波稳压如何理解？ROB-OP 的题库答案是什么？",
              "工业机器人操作与编程的示教器怎么配置？电子技术第1周讲了什么？"):
        res = svc.search(q, tv, top_k=5)
        for c in res["citations"]:
            cc, ss, es = _course_of(ro_con, c["doc_id"])
            if cc is None:
                viol.append((q, c["chunk_id"], "DOC_NOT_FOUND"))
                continue
            if not _admitted(scope, c["doc_id"], cc):
                viol.append((q, c["chunk_id"], "course=%s" % cc))
            if ss != "SAFE" or es != "indexed":
                viol.append((q, c["chunk_id"], "status=%s/%s" % (ss, es)))
    assert viol == [], (
        "[%s] 拆分绕过班级/课程权限或引入非 SAFE 资料: %r" % (cls, viol))


@needs_real_db
def test_05_each_subquestion_authorized_independently(ro_con):
    """每个子问题的检索结果都必须独立通过授权（不能靠另一个子问题的授权带过）。"""
    svc = _svc(("C1-SYN",))
    scope = svc.material_scope
    # 构造：一个有证据的本班子问题 + 一个其他班独占课程的子问题
    pairs = [
        ("二极管整流滤波的原理是什么", "工业机器人操作与编程第二次课的教案是什么"),
        ("示教器是什么", "ROB-OP 的实训任务题库答案是什么"),
    ]
    for good, foreign in pairs:
        q = good + "？" + foreign + "？"
        res = svc.search(q, TV_C1, top_k=5)
        for c in res["citations"]:
            cc, _ss, _es = _course_of(ro_con, c["doc_id"])
            assert _admitted(scope, c["doc_id"], cc), (
                "子问题独立授权失败：%s 的引用 %s (course=%s) 不在 C1 scope 内"
                % (foreign, c["chunk_id"], cc))


# =========================================================================== #
# 第 3 项：不能把其他课程的相似资料当作答案
# =========================================================================== #
@needs_real_db
def test_06_similar_material_from_other_course_not_used(ro_con):
    """跨课程相似主题：C1 问 ROB-OP 主题时，不得把 ROB-OP 课程文档当答案。

    真实库中「工业机器人操作与编程」字样同时出现在 ROB-OP（C2 独占）与
    RAG-V1（C1 已授权）两个课程的文件名里，这是天然的相似资料陷阱。
    """
    svc = _svc(("C1-SYN",))
    scope = svc.material_scope
    assert "ROB-OP" not in scope.course_codes, "C1 不应有 ROB-OP 授权"
    for q in ("工业机器人操作与编程的示教器项目怎么做？",
              "ROB-OP 第二次课讲了什么？",
              "工业机器人操作与编程的题库答案是什么？"):
        res = svc.search(q, TV_C1, top_k=5)
        for c in res["citations"]:
            cc, _s, _e = _course_of(ro_con, c["doc_id"])
            assert cc != "ROB-OP", (
                "把其他课程的相似资料当答案: %s (course=ROB-OP) 出现在 C1 结果里"
                % c["chunk_id"])


# =========================================================================== #
# 第 4 项：每个引用必须能回查原始资料
# =========================================================================== #
@needs_real_db
@pytest.mark.parametrize("query_mode", ["baseline", "multipath"])
def test_07_every_citation_traceable(query_mode, ro_con):
    """每条引用都要能回查 documents 行，且带 rel_path / unit_index / locator。"""
    svc = _svc(("C1-SYN",), query_mode=query_mode)
    qs = ("二极管整流滤波的原理是什么？示教器是什么？",
          "机器人报警 10036 怎么处理？整流滤波稳压如何理解？")
    for q in qs:
        res = svc.search(q, TV_C1, top_k=5)
        ids = [c["chunk_id"] for c in res["citations"]]
        if not ids:
            continue
        # 1) 服务自述可回查
        v = svc.verify_citations(ids)
        assert v["all_resolved"] is True, (
            "[%s] 引用无法回查: %r" % (query_mode, v["per_id"]))
        # 2) 独立回查真实库
        for c in res["citations"]:
            row = ro_con.execute(
                "select rel_path, abs_path from documents where doc_id=?",
                (c["doc_id"],)).fetchone()
            assert row is not None, "引用 doc_id 在真实库不存在: %s" % c["doc_id"]
            assert row["rel_path"], "引用缺少 rel_path: %s" % c["doc_id"]
            assert c.get("unit_index") is not None, "引用缺少 unit_index"
            assert c.get("locator"), "引用缺少 locator（页码/位置）"
            # contexts 行必须真实存在
            ctx_row = ro_con.execute(
                "select unit_kind from contexts where doc_id=? and unit_index=?",
                (c["doc_id"], c["unit_index"])).fetchone()
            assert ctx_row is not None, (
                "引用回查不到 contexts 行: %s#%s" % (c["doc_id"], c["unit_index"]))


@needs_real_db
def test_08_fabricated_citations_rejected_in_compound_flow(ro_con):
    """复合问句流程下，伪造/跨班引用仍必须判 NOT_FOUND_FABRICATED。"""
    svc = _svc(("C1-SYN",))
    ids = ["REAL-doc_deadbeefdeadbeef-999", "CH-SYN-002", "REAL-doc_nope-999",
           "REAL-不是十六进制-1", "REAL-doc_a418fea4ab78483f-999999"]
    v = svc.verify_citations(ids)
    assert v["all_resolved"] is False
    for cid in ids:
        assert v["per_id"][cid] == "NOT_FOUND_FABRICATED", (
            "伪造引用未被拒绝: %s -> %r" % (cid, v["per_id"].get(cid)))
    # 跨班：C2 独占 ROB-OP 的真实 chunk 在 C1 下必须判伪造
    c2_row = ro_con.execute(
        "select c.doc_id, c.unit_index from contexts c join documents d using(doc_id)"
        " where d.course_code='ROB-OP' and d.sensitive_status='SAFE'"
        " and d.extract_status='indexed' limit 1").fetchone()
    if c2_row is not None:
        cid = "REAL-%s-%s" % (c2_row["doc_id"], c2_row["unit_index"])
        v2 = svc.verify_citations([cid])
        assert v2["per_id"][cid] == "NOT_FOUND_FABRICATED", (
            "跨班引用未被拒绝: %s" % cid)


# =========================================================================== #
# 第 6 项：写入意图不能因为拆分而绕过人工确认
# =========================================================================== #
def test_09_write_intent_keeps_human_confirm():
    """含写入意图的复合问句仍必须归 REQUEST_DIFFICULTY（走 HIL）。"""
    from src.agent.nodes import DeterministicRouter
    from src.contracts import Intent
    router = DeterministicRouter()
    cases = (
        "示教器是什么？另外我今天训练遇到困难帮我记录一下",
        "二极管整流滤波原理是什么？还有设备异响要上报",
        "设备异响要上报异常，另外示教器是什么",
        "现在还有焦味，帮我上报；顺便问下示教器怎么用",
    )
    for text in cases:
        assert router.classify(text) is Intent.REQUEST_DIFFICULTY, (
            "含写入意图的复合问句被误路由（会绕过 HIL）: %r -> %r"
            % (text, router.classify(text)))


def test_10_write_flow_still_stops_at_human_confirm(tmp_path):
    """写入流程必须停在 human_confirm，确认前业务库零写入。"""
    from src.agent.checkpointer import memory_checkpointer
    from src.agent.graph import build_graph
    from src.agent.runner import make_runtime
    from src.persistence.seed import SYN

    biz = str(tmp_path / "r20-hil.db")
    runtime = make_runtime(biz, fresh=True)
    app = build_graph(runtime, checkpointer=memory_checkpointer(), router=None,
                      rag_service=None, write_kind="difficulty")
    st = {"intent": "UNKNOWN", "training_run_id": SYN["run_a"],
          "task_version_id": SYN["task_version"],
          "evidence_refs": [], "pending_proposal": None, "error_code": None,
          "node_exec_info": {"user_message": "第二步上电时急停按钮位置仍不清楚，帮我记录"}}
    out = app.invoke(st, {"configurable": {"thread_id": "T-R20-HIL"}})
    proposal = out.get("pending_proposal")
    info = out.get("node_exec_info") or {}
    assert proposal, "写入意图必须生成待确认提案（HIL 未被绕过）"
    assert proposal.get("operation_id"), "提案必须带服务端 operation_id"
    assert info.get("confirm_action") in (None, ""), (
        "确认前不得出现 confirm_action: %r" % info.get("confirm_action"))


# =========================================================================== #
# 第 7 项：原有单问题问答不能回归
# =========================================================================== #
@needs_real_db
@pytest.mark.parametrize("query_mode", ["baseline", "multipath"])
def test_11_single_question_no_regression(query_mode):
    """单问题问答：有证据的必须仍 HIT，无证据的必须仍拒答。"""
    svc = _svc(("C1-SYN",), query_mode=query_mode)
    missed = []
    for q in HAS_EVIDENCE_QUESTIONS:
        res = svc.search(q, TV_C1, top_k=3)
        if not res["citations"]:
            missed.append((q, res["reason"]))
    assert missed == [], (
        "[%s] 单问题有证据问句回归为拒答: %r" % (query_mode, missed))

    leaked = []
    for q in NO_EVIDENCE_QUESTIONS:
        res = svc.search(q, TV_C1, top_k=3)
        if res["citations"]:
            leaked.append((q, len(res["citations"])))
    assert leaked == [], (
        "[%s] 单问题无证据问句回归为有依据: %r" % (query_mode, leaked))


@needs_real_db
def test_12_frozen_contracts_unchanged():
    """冻结契约不回归：AgentState 7 键、Intent 5 值、FailCode 10 值。"""
    from src.agent.state import AgentState
    from src.contracts.enums import FailCode, Intent
    assert set(AgentState.__annotations__) == {
        "intent", "training_run_id", "task_version_id", "evidence_refs",
        "pending_proposal", "error_code", "node_exec_info"}
    assert {i.value for i in Intent} == {
        "ASK_TODAY_TASK", "ASK_STEP_KNOWLEDGE", "ASK_PROGRESS",
        "REQUEST_DIFFICULTY", "UNKNOWN"}
    assert len(list(FailCode)) == 10


def test_13_no_hardcoded_eval_answers_in_split_logic():
    """拆分逻辑不得硬编码评测题面 / 子问题文本 / 答案（AST 扫描）。"""
    # 注意历史存量（上轮已核实）：NO_ANSWER_MARKERS 里在 HEAD 就有「量子纠缠」
    # （Round-06 之前的取证遗留），不是本轮引入。因此只禁止**本轮新增**的字面量：
    # 与 git HEAD 对比，HEAD 没有而工作树有的才算违规。
    banned_terms = ("量子纠缠", "反重力推进器", "超导磁悬浮车间",
                    "区块链技术的应用", "杜瓦瓶")
    targets = ("src/agent/nodes.py", "src/rag/retrieval.py",
               "src/rag/library_service.py")
    offenders = []
    for rel in targets:
        p = os.path.join(REPO_ROOT, rel)
        if not os.path.exists(p):
            continue
        src = open(p, encoding="utf-8").read()
        try:
            tree = ast.parse(src, filename=p)
        except SyntaxError:
            continue
        strings, names = set(), set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                strings.add(node.value)
            elif isinstance(node, ast.Name):
                names.add(node.id)
        # HEAD 基线（存量豁免）
        head_strings, head_names = set(), set()
        try:
            import subprocess
            head = subprocess.run(["git", "show", "HEAD:" + rel], cwd=REPO_ROOT,
                                  capture_output=True, text=True, encoding="utf-8")
            if head.returncode == 0 and head.stdout:
                htree = ast.parse(head.stdout, filename=rel)
                for node in ast.walk(htree):
                    if isinstance(node, ast.Constant) and isinstance(node.value, str):
                        head_strings.add(node.value)
                    elif isinstance(node, ast.Name):
                        head_names.add(node.id)
        except Exception:
            pass
        for t in banned_terms:
            now_has = (t in strings or t in names)
            head_has = (t in head_strings or t in head_names)
            if now_has and not head_has:
                offenders.append("%s :: NEWLY hardcoded %r" % (rel, t))
    assert offenders == [], (
        "拆分逻辑出现**本轮新增**的硬编码测试问句（应为泛化拆分）: %r" % offenders)
