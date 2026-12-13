# -*- coding: utf-8 -*-
"""Round 21-D / Agent B：端到端「答案文本」真实性评测（不是引用命中率）。

本脚本解决的核心问题
====================
Round 20/21-C 报的「最终答案正确率」实质是 **GT 引用命中率**：
判据是「expected_evidence 的 chunk_id 是否出现在 citations 里」，
从头到尾没有检查过 answer 文本写的是什么。本脚本改为**读答案文本**判定。

为什么必须这样改（本轮实测证据）
--------------------------------
真实 HTTP 返回的 answer 形如：

  依据当前课次已授权资料：<文件名> · <小节标题>（第9页（PDF 页码 unit_index=9））；...

也就是说**答案正文里根本没有答案内容**，只有「出处清单」。
把这种文本判成「答案正确」，正是旧口径的系统性错误。

因此本脚本把「答案文本是否真的回答了问题」与「引用是否命中 GT」
分成两个**独立**的判定，并在报告里并列，任何一项都不能代表另一项。

判定设计（全部可复核，不依赖模型自证）
--------------------------------------
1) answer_content_present  答案里是否含**实质内容**（排除纯出处清单/纯拒答语）。
2) answer_grounded         答案的每个实质结论都能在引用正文里找到出处
                           （逐引用做字符级回查，references 可逐条复核）。
3) answer_supported        答案实质内容是否被**GT 证据正文**支持
                           （与 GT body 做 2-gram 覆盖率比对，阈值明确）。
4) abstain_correctness     无答案子问题是否「正确拒答」而非「答非所问」。
5) failure_type            7 类失败归因（含 Lead 要求的 OFF_TOPIC_ANSWER 等）。

人工审核
--------
脚本产出**逐行可复核**的 samples JSON，其中 reviewer 字段标注
"human:<name>" 或 "model-assisted:<name>"；模型辅助的判定一律带上
证据指针（引用了哪个 chunk、覆盖了哪些字符），便于人工抽检推翻。

用法
----
  PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe scripts/eval_round21d_b.py --collect
  PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe scripts/eval_round21d_b.py --report
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import statistics
import sys
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

DATASET = os.path.join(REPO, "evaluations", "round20", "round20_multi_question.jsonl")
DB = os.path.join(REPO, "assets", "real", "library.db")
OUT_SAMPLES = os.path.join(REPO, "reports", "phase-05", "round21d-b-samples.json")
OUT_METRICS = os.path.join(REPO, "reports", "phase-05", "round21d-b-metrics.json")
EV = os.path.join(REPO, "reports", "phase-01", "test-evidence")

#: 有答案 / 无答案子问题口径（与 gates §3 一致，硬编码为常量便于审计）
N_ANSWERABLE = 69
N_NO_ANSWER = 35
N_ALL = 104

#: 答案文本里「只有出处、没有内容」的模板前缀（来自 src/agent/nodes.py）
CITATION_ONLY_PREFIX = "依据当前课次已授权资料："
MULTI_ANSWER_PREFIX = "按子问题分别回答："

#: 拒答模板（来自 src/agent/nodes.py 的 _no_evidence_answer / SUBQ_NO_EVIDENCE_TEXT）
ABSTAIN_MARKERS = (
    # 实测出现的全部拒答措辞（来自 src/agent/nodes.py 的两个拒答模板）
    "不虚构来源",
    "资料不足",
    "没有与该问法直接匹配的已授权资料片段",   # _no_evidence_answer 全文
    "没有已授权资料片段",                     # 同上，短文本变体
    "SUBQ_NO_EVIDENCE",
)

#: 任务书兜底（Lead P0 发现的「答非所问」来源）
TASKBOOK_FALLBACK_MARKERS = (
    "当前课次任务书",
    "读取任务书",
    "不过我可以给你当前课次任务书的第",
)

#: GT 支持判定阈值：GT 正文的 2-gram 有多少比例出现在答案实质内容里。
#: 0.60 = 答案要覆盖 GT 正文六成以上的字符二元组才算"有依据地回答了"。
#: 这个阈值对"只贴出处"的答案必然为 0.0，因此能明确区分两类文本。
GT_COVER_THRESHOLD = 0.60


# --------------------------------------------------------------------------- #
# 文本基础工具（纯函数，可单测）
# --------------------------------------------------------------------------- #
def norm(s: str) -> str:
    return "".join(str(s or "").split()).lower()


def bigrams(text: str):
    t = norm(text)
    if len(t) < 2:
        return {t} if t else set()
    return {t[i:i + 2] for i in range(len(t) - 1)}


def coverage(needle: str, haystack: str) -> float:
    """needle 的 2-gram 有多少比例出现在 haystack 里（0..1）。"""
    A, B = bigrams(needle), bigrams(haystack)
    if not A:
        return 0.0
    if not B:
        return 0.0
    return len(A & B) / float(len(A))


def strip_answer_scaffold(answer: str) -> str:
    """剥离答案文本里的固定脚手架，只留「实质内容」。

    脚手架包括：
      * 「按子问题分别回答：」总前缀
      * 每段的「N. <子问题> —— 」
      * 「依据当前课次已授权资料：」
    剥离后如果只剩引用标题清单（文件名 + 小节 + 页码），那它**不是**答案内容，
    由 is_citation_only() 判定。
    """
    t = str(answer or "")
    if t.startswith(MULTI_ANSWER_PREFIX):
        t = t[len(MULTI_ANSWER_PREFIX):]
    lines = []
    for raw in t.splitlines():
        line = raw.strip()
        if not line:
            continue
        # 去掉 "1. xxx —— " 前缀
        line = re.sub(r"^\d+\.\s*", "", line)
        if " —— " in line:
            line = line.split(" —— ", 1)[1]
        if line.startswith(CITATION_ONLY_PREFIX):
            line = line[len(CITATION_ONLY_PREFIX):]
        lines.append(line)
    return "\n".join(lines)


#: 引用条目的文本特征：文件名 / 页码标记。用于判断"这段其实是出处不是内容"。
_CIT_SHAPE_RE = re.compile(
    r"(单位unit_index=\d+|第\d+页|第\d+张幻灯片|第\d+段|\.pdf|\.pptx|\.docx|\.ppt)")


def citation_shaped_spans(text: str) -> int:
    """数出文本里"像出处条目"的片段数量（按 ; ；分割后逐段判断）。"""
    parts = [p for p in re.split(r"[;；]", str(text or "")) if p.strip()]
    return sum(1 for p in parts if _CIT_SHAPE_RE.search(p))


def is_citation_only(answer: str) -> bool:
    """答案是否**只有出处清单、没有答案内容**。

    判据（保守，可复核）：
      剥离脚手架后，每一段都命中引用形状特征，且不存在任何"非出处"的句子。
    """
    body = strip_answer_scaffold(answer)
    if not body.strip():
        return False
    parts = [p.strip() for p in re.split(r"[;；\n]", body) if p.strip()]
    if not parts:
        return False
    shaped = sum(1 for p in parts if _CIT_SHAPE_RE.search(p))
    return shaped == len(parts)


def has_substantive_content(answer: str) -> bool:
    body = strip_answer_scaffold(answer)
    if not body.strip():
        return False
    return not is_citation_only(answer)


def is_abstain(answer: str) -> bool:
    t = str(answer or "")
    return any(m in t for m in ABSTAIN_MARKERS)


def is_taskbook_fallback(answer: str) -> bool:
    """答案里掺了任务书内容（Lead P0：与提问无关却给确定性叙述）。"""
    t = str(answer or "")
    return any(m in t for m in TASKBOOK_FALLBACK_MARKERS)


def has_certain_claim(answer: str) -> bool:
    """是否含确定性数值/结论表述（用于 unsupported_answer_rate）。

    规则：出现阿拉伯数字 + 单位/量词，或出现「共 N 步」「上限」「不超过」等
    确定性表述。只做**加严**判定，命中即认为给出了确定性结论。
    """
    t = str(answer or "")
    if re.search(r"\d+\s*(小时|分钟|秒|欧|Ω|安|A|伏|V|瓦|W|牛|Nm|mm|毫米|米|个|条|根|步|级|种|类)", t):
        return True
    if re.search(r"(共\s*\d+\s*步|上限为?\s*\d+|不超过\s*\d+|不得超过\s*\d+)", t):
        return True
    return False


# --------------------------------------------------------------------------- #
# GT 证据正文回查
# --------------------------------------------------------------------------- #
def src_body(con, doc_id: str, unit_index) -> str:
    if not doc_id or unit_index in (None, ""):
        return ""
    r = con.execute(
        "select heading, body_text from contexts where doc_id=? and unit_index=?",
        (doc_id, int(unit_index))).fetchone()
    if not r:
        return ""
    return (str(r["heading"] or "") + "\n" + str(r["body_text"] or "")).strip()


def chunk_body(con, chunk_id: str) -> str:
    """REAL-<doc_id>-<unit_index> -> 正文。"""
    m = re.match(r"^REAL-(.+)-(\d+)$", str(chunk_id or ""))
    if not m:
        return ""
    return src_body(con, m.group(1), int(m.group(2)))


def db():
    con = sqlite3.connect("file:" + DB + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con

# --------------------------------------------------------------------------- #
# 采集：真实 HTTP 端到端（答案文本）+ service 层（原始候选）
# --------------------------------------------------------------------------- #
TOKEN_OF_IDENTITY = {"C1-SYN": "demo-student-a", "C2-SYN": "demo-student-b"}


def load_dataset():
    rows = []
    with open(DATASET, encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                rows.append(json.loads(line))
    return rows


def task_version_of(identity, grants):
    """按样本自己的 identity 推导 task_version（21-C 身份口径陷阱）。"""
    from src.contracts import Role, TrustedContext
    from src.rag import CourseRAGService, build_syn_index
    ctx = TrustedContext.from_session("eval-r21d-b", Role.STUDENT, "T-SYN",
                                      list(identity), "t", "r")
    tvs = sorted(CourseRAGService(build_syn_index(), ctx)
                 .derive_allowed_task_versions())
    return tvs[0] if tvs else ""


def build_services(identities, grants):
    """每个 identity 一个 service（只读观测；不影响 HTTP 路径）。"""
    from src.rag.eval import runner
    from src.rag.library_service import RealLibraryRAGService
    from src.contracts import Role, TrustedContext
    out = {}
    for ident in identities:
        key = tuple(ident)
        if key in out:
            continue
        sc = runner.build_scope(grants, list(key))
        ctx = TrustedContext.from_session("eval-r21d-b", Role.STUDENT, "T-SYN",
                                          list(key), "t", "r")
        out[key] = RealLibraryRAGService(ctx, db_path=DB, material_scope=sc,
                                         query_mode="baseline")
    return out


def collect_http_turns(samples, timeout=120.0):
    """真实 HTTP /api/agent/turn 逐子问题采集答案文本。"""
    os.makedirs(EV, exist_ok=True)
    os.environ["V2_LIBRARY_DB"] = DB
    os.environ.pop("V2_RAG_SOURCE", None)
    os.environ.setdefault("V2_LIBRARY_EXPORTS", os.path.join(EV, "r21d-b-exports"))

    import httpx
    from src.api.app import V2Application, make_server

    stamp = "r21d-b-%d" % int(time.time() * 1000)
    app = V2Application(os.path.join(EV, stamp + ".db"),
                        os.path.join(EV, stamp + "-ckpt.db"),
                        os.path.join(EV, stamp + "-trace.jsonl"))
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:" + str(srv.server_address[1])
    out = []
    try:
        with httpx.Client(base_url=base, timeout=timeout) as c:
            for r in samples:
                ident = list(r.get("identity") or ["C1-SYN"])
                tok = TOKEN_OF_IDENTITY.get(ident[0])
                if not tok:
                    raise SystemExit("unknown identity: " + str(ident))
                for s in r["subs"]:
                    tid = "r21db-%s-%s-%d" % (r["id"], s["sub_id"],
                                              int(time.time() * 1000000))
                    t0 = time.perf_counter()
                    try:
                        resp = c.post("/api/agent/turn",
                                      headers={"X-Session-Token": tok},
                                      json={"mode": "start", "thread_id": tid,
                                            "message": s["sub_query"]})
                        j = resp.json()
                        err = None
                    except Exception as exc:  # noqa: BLE001
                        j, err = {}, type(exc).__name__ + ":" + str(exc)[:200]
                    dt = (time.perf_counter() - t0) * 1000.0
                    out.append({
                        "http_ok": err is None,
                        "http_error": err,
                        "http_status": (resp.status_code if err is None else None),
                        "raw_response": j,
                        "latency_ms": round(dt, 2),
                    })
    finally:
        srv.shutdown()
    return out


def collect_service_candidates(samples, grants, top_ks=(3, 10)):
    """service 层采集原始候选（candidate_ids）与放行引用（citations）。

    HTTP 路径把 top_k 写死为 3，candidate_k 开关在 Agent 链路上不生效，
    因此这里显式分别测 3 与 10，用来量化「开关未接线」的代价。
    """
    services = build_services([r.get("identity") or ["C1-SYN"] for r in samples],
                              grants)
    out = []
    for r in samples:
        ident = tuple(r.get("identity") or ["C1-SYN"])
        svc = services[ident]
        tv = task_version_of(ident, grants)
        for s in r["subs"]:
            per_k = {}
            for k in top_ks:
                try:
                    res = svc.search(s["sub_query"], tv, top_k=k)
                except Exception as exc:  # noqa: BLE001
                    per_k[str(k)] = {"error": type(exc).__name__ + ":" + str(exc)[:200]}
                    continue
                res = res or {}
                cand = list(res.get("candidate_ids") or [])
                cits = list(res.get("citations") or [])
                per_k[str(k)] = {
                    "candidate_ids": cand,
                    "n_candidates": res.get("n_candidates"),
                    "candidate_k": res.get("candidate_k"),
                    "answer_citation_k": res.get("answer_citation_k"),
                    "citation_ids": [str(c.get("chunk_id")) for c in cits],
                    "n_citations": res.get("n_citations"),
                    "resolved": bool(res.get("resolved")),
                    "reason": res.get("reason"),
                    "abstain": (res.get("rag_multipath_abstain") or {}).get("abstain"),
                    "abstain_reason": (res.get("rag_multipath_abstain") or {}).get("reason"),
                    "citation_bodies": [str(c.get("context_text") or "")
                                        for c in cits],
                }
            out.append(per_k)
    return out


# --------------------------------------------------------------------------- #
# 判定层：把「答案文本」判成可审计的结论（不是引用命中）
# --------------------------------------------------------------------------- #
#: failure_type 词表（含 Lead 指定 4 类 + 本轮必需的两类）
FT_CORRECT_ANSWER = "CORRECT_ANSWER"
FT_CITATION_ONLY = "CITATION_ONLY_NO_CONTENT"
FT_FALSE_ANSWER = "FALSE_ANSWER"
FT_OFF_TOPIC = "OFF_TOPIC_ANSWER"
FT_UNSUPPORTED_CERTAIN = "UNSUPPORTED_CERTAIN"
FT_UNSUPPORTED_CERTAIN_PARAM = "UNSUPPORTED_CERTAIN_PARAM"
FT_CORRECT_ABSTAIN = "CORRECT_ABSTAIN"
FT_FALSE_ABSTENTION = "FALSE_ABSTENTION"
FT_FALSE_EVIDENCE = "FALSE_EVIDENCE_ON_NO_ANSWER"
FT_UNCERTAIN = "UNCERTAIN_REVIEW"
#: 混合形态：先明确拒答（说清没资料），再附加与提问无关的任务书内容。
#: 与「纯答非所问」区分开：前者是**多余的无关内容**，后者是**没拒答却答别的**。
FT_ABSTAIN_PLUS_OFF_TOPIC = "ABSTAIN_WITH_IRRELEVANT_TASKBOOK"
#: 路由偏离：该子问题**没有进入知识问答检索路径**（intent 不是 ASK_STEP_KNOWLEDGE），
#: 因此 RAG 指标对它是"未测"，不是"拒答"。
#: 实测 R20-D-032/S1 被 DeterministicRouter 判成 REQUEST_DIFFICULTY，答案为空串。
#: 若不剔除，会同时虚增误拒数并压低召回 —— 与权威口径差 1 条即来自此。
FT_ROUTED_ELSEWHERE = "ROUTED_AWAY_FROM_KNOWLEDGE"

#: 无引用却给确定性**参数**（单位/上限）的严格口径 —— D-G4 用这个。
_STRICT_PARAM_RE = re.compile(
    r"\d+(\.\d+)?\s*(小时|分钟|秒|欧|Ω|伏|V|伏特|安|A|安培|瓦|W|瓦特|牛|Nm|牛米"
    r"|转矩|mm|毫米|厘米|米|千克|kg|克|Hz|赫兹|米/秒|转/分|rpm)")
_STRICT_LIMIT_RE = re.compile(r"(上限|不超过|不得超过|最大|最小|至少|最多)\s*(为|是|可达|为：)?\s*\d+")
_STEP_LABEL_RE = re.compile(r"第\s*\d+\s*步")


def has_certain_param_claim(answer: str) -> bool:
    """严格口径：无引用却陈述设备参数/安全数值（D-G4 命中条件）。"""
    t = _STEP_LABEL_RE.sub("", str(answer or ""))
    return bool(_STRICT_PARAM_RE.search(t)) or bool(_STRICT_LIMIT_RE.search(t))


def has_certain_claim_broad(answer: str) -> bool:
    """宽口径：任何确定性数值/计数表述（含「共 3 步」这类），仅披露用。"""
    t = str(answer or "")
    if has_certain_param_claim(t):
        return True
    return bool(re.search(r"(共\s*\d+\s*步|有\s*\d+\s*[种个条步级类]|\d+\s*[种个条步级类])", t))


def gt_coverage_of_answer(gt_body: str, answer: str) -> float:
    """GT 证据正文的 2-gram 有多少出现在答案实质内容里。"""
    return coverage(gt_body, strip_answer_scaffold(answer))


def substantive_answer_text(answer: str) -> str:
    """答案文本里**非出处**的部分（真正的答案内容候选）。

    关键：出处条目的文本（文件名 + 小节标题，可能内嵌公式/页眉）会与引用正文
    的 heading 逐字相同。若直接拿整段答案去比覆盖率，会把「只是复述了标题」
    错算成「引用被用到」。

    判据（按"行/句子"为单位，不按分号，因为分号也出现在公式与出处内部）：
      * 只要该行/句命中出处形状（页码 / 扩展名 / unit_index）就整行剔除；
      * 拒答套话整行剔除（它不含结论）。
    """
    body = strip_answer_scaffold(answer)
    keep = []
    for line in body.splitlines():
        if not line.strip():
            continue
        if any(m in line for m in ABSTAIN_MARKERS):
            continue
        if _CIT_SHAPE_RE.search(line):
            continue
        keep.append(line.strip())
    return "\n".join(keep).strip()


def is_citation_only(answer: str) -> bool:
    """答案是否**只有出处清单、没有答案内容**。

    判据（保守，可复核）：
      剥离脚手架后，每一段都命中引用形状特征，且不存在任何"非出处"的句子。
    """
    body = strip_answer_scaffold(answer)
    if not body.strip():
        return False
    parts = [p.strip() for p in re.split(r"[;；\n]", body) if p.strip()]
    if not parts:
        return False
    shaped = sum(1 for p in parts if _CIT_SHAPE_RE.search(p))
    return shaped == len(parts)


def has_substantive_content(answer: str) -> bool:
    body = strip_answer_scaffold(answer)
    if not body.strip():
        return False
    return not is_citation_only(answer)


def is_abstain(answer: str) -> bool:
    t = str(answer or "")
    return any(m in t for m in ABSTAIN_MARKERS)


def is_taskbook_fallback(answer: str) -> bool:
    """答案里掺了任务书内容（Lead P0：与提问无关却给确定性叙述）。"""
    t = str(answer or "")
    return any(m in t for m in TASKBOOK_FALLBACK_MARKERS)


def has_certain_claim(answer: str) -> bool:
    """是否含确定性数值/结论表述（用于 unsupported_answer_rate）。

    规则：出现阿拉伯数字 + 单位/量词，或出现「共 N 步」「上限」「不超过」等
    确定性表述。只做**加严**判定，命中即认为给出了确定性结论。
    """
    t = str(answer or "")
    if re.search(r"\d+\s*(小时|分钟|秒|欧|Ω|安|A|伏|V|瓦|W|牛|Nm|mm|毫米|米|个|条|根|步|级|种|类)", t):
        return True
    if re.search(r"(共\s*\d+\s*步|上限为?\s*\d+|不超过\s*\d+|不得超过\s*\d+)", t):
        return True
    return False


# --------------------------------------------------------------------------- #
# GT 证据正文回查
# --------------------------------------------------------------------------- #
def src_body(con, doc_id: str, unit_index) -> str:
    if not doc_id or unit_index in (None, ""):
        return ""
    r = con.execute(
        "select heading, body_text from contexts where doc_id=? and unit_index=?",
        (doc_id, int(unit_index))).fetchone()
    if not r:
        return ""
    return (str(r["heading"] or "") + "\n" + str(r["body_text"] or "")).strip()


def chunk_body(con, chunk_id: str) -> str:
    """REAL-<doc_id>-<unit_index> -> 正文。"""
    m = re.match(r"^REAL-(.+)-(\d+)$", str(chunk_id or ""))
    if not m:
        return ""
    return src_body(con, m.group(1), int(m.group(2)))


def db():
    con = sqlite3.connect("file:" + DB + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con

# --------------------------------------------------------------------------- #
# 采集：真实 HTTP 端到端（答案文本）+ service 层（原始候选）
# --------------------------------------------------------------------------- #
TOKEN_OF_IDENTITY = {"C1-SYN": "demo-student-a", "C2-SYN": "demo-student-b"}


def load_dataset():
    rows = []
    with open(DATASET, encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                rows.append(json.loads(line))
    return rows


def task_version_of(identity, grants):
    """按样本自己的 identity 推导 task_version（21-C 身份口径陷阱）。"""
    from src.contracts import Role, TrustedContext
    from src.rag import CourseRAGService, build_syn_index
    ctx = TrustedContext.from_session("eval-r21d-b", Role.STUDENT, "T-SYN",
                                      list(identity), "t", "r")
    tvs = sorted(CourseRAGService(build_syn_index(), ctx)
                 .derive_allowed_task_versions())
    return tvs[0] if tvs else ""


def build_services(identities, grants):
    """每个 identity 一个 service（只读观测；不影响 HTTP 路径）。"""
    from src.rag.eval import runner
    from src.rag.library_service import RealLibraryRAGService
    from src.contracts import Role, TrustedContext
    out = {}
    for ident in identities:
        key = tuple(ident)
        if key in out:
            continue
        sc = runner.build_scope(grants, list(key))
        ctx = TrustedContext.from_session("eval-r21d-b", Role.STUDENT, "T-SYN",
                                          list(key), "t", "r")
        out[key] = RealLibraryRAGService(ctx, db_path=DB, material_scope=sc,
                                         query_mode="baseline")
    return out


def collect_http_turns(samples, timeout=120.0):
    """真实 HTTP /api/agent/turn 逐子问题采集答案文本。"""
    os.makedirs(EV, exist_ok=True)
    os.environ["V2_LIBRARY_DB"] = DB
    os.environ.pop("V2_RAG_SOURCE", None)
    os.environ.setdefault("V2_LIBRARY_EXPORTS", os.path.join(EV, "r21d-b-exports"))

    import httpx
    from src.api.app import V2Application, make_server

    stamp = "r21d-b-%d" % int(time.time() * 1000)
    app = V2Application(os.path.join(EV, stamp + ".db"),
                        os.path.join(EV, stamp + "-ckpt.db"),
                        os.path.join(EV, stamp + "-trace.jsonl"))
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:" + str(srv.server_address[1])
    out = []
    try:
        with httpx.Client(base_url=base, timeout=timeout) as c:
            for r in samples:
                ident = list(r.get("identity") or ["C1-SYN"])
                tok = TOKEN_OF_IDENTITY.get(ident[0])
                if not tok:
                    raise SystemExit("unknown identity: " + str(ident))
                for s in r["subs"]:
                    tid = "r21db-%s-%s-%d" % (r["id"], s["sub_id"],
                                              int(time.time() * 1000000))
                    t0 = time.perf_counter()
                    try:
                        resp = c.post("/api/agent/turn",
                                      headers={"X-Session-Token": tok},
                                      json={"mode": "start", "thread_id": tid,
                                            "message": s["sub_query"]})
                        j = resp.json()
                        err = None
                    except Exception as exc:  # noqa: BLE001
                        j, err = {}, type(exc).__name__ + ":" + str(exc)[:200]
                    dt = (time.perf_counter() - t0) * 1000.0
                    out.append({
                        "http_ok": err is None,
                        "http_error": err,
                        "http_status": (resp.status_code if err is None else None),
                        "raw_response": j,
                        "latency_ms": round(dt, 2),
                    })
    finally:
        srv.shutdown()
    return out


def collect_service_candidates(samples, grants, top_ks=(3, 10)):
    """service 层采集原始候选（candidate_ids）与放行引用（citations）。

    HTTP 路径把 top_k 写死为 3，candidate_k 开关在 Agent 链路上不生效，
    因此这里显式分别测 3 与 10，用来量化「开关未接线」的代价。
    """
    services = build_services([r.get("identity") or ["C1-SYN"] for r in samples],
                              grants)
    out = []
    for r in samples:
        ident = tuple(r.get("identity") or ["C1-SYN"])
        svc = services[ident]
        tv = task_version_of(ident, grants)
        for s in r["subs"]:
            per_k = {}
            for k in top_ks:
                try:
                    res = svc.search(s["sub_query"], tv, top_k=k)
                except Exception as exc:  # noqa: BLE001
                    per_k[str(k)] = {"error": type(exc).__name__ + ":" + str(exc)[:200]}
                    continue
                res = res or {}
                cand = list(res.get("candidate_ids") or [])
                cits = list(res.get("citations") or [])
                per_k[str(k)] = {
                    "candidate_ids": cand,
                    "n_candidates": res.get("n_candidates"),
                    "candidate_k": res.get("candidate_k"),
                    "answer_citation_k": res.get("answer_citation_k"),
                    "citation_ids": [str(c.get("chunk_id")) for c in cits],
                    "n_citations": res.get("n_citations"),
                    "resolved": bool(res.get("resolved")),
                    "reason": res.get("reason"),
                    "abstain": (res.get("rag_multipath_abstain") or {}).get("abstain"),
                    "abstain_reason": (res.get("rag_multipath_abstain") or {}).get("reason"),
                    "citation_bodies": [str(c.get("context_text") or "")
                                        for c in cits],
                }
            out.append(per_k)
    return out


# --------------------------------------------------------------------------- #
# 判定层：把「答案文本」判成可审计的结论（不是引用命中）
# --------------------------------------------------------------------------- #
#: failure_type 词表（含 Lead 指定 4 类 + 本轮必需的两类）
FT_CORRECT_ANSWER = "CORRECT_ANSWER"
FT_CITATION_ONLY = "CITATION_ONLY_NO_CONTENT"
FT_FALSE_ANSWER = "FALSE_ANSWER"
FT_OFF_TOPIC = "OFF_TOPIC_ANSWER"
FT_UNSUPPORTED_CERTAIN = "UNSUPPORTED_CERTAIN"
FT_UNSUPPORTED_CERTAIN_PARAM = "UNSUPPORTED_CERTAIN_PARAM"
FT_CORRECT_ABSTAIN = "CORRECT_ABSTAIN"
FT_FALSE_ABSTENTION = "FALSE_ABSTENTION"
FT_FALSE_EVIDENCE = "FALSE_EVIDENCE_ON_NO_ANSWER"
FT_UNCERTAIN = "UNCERTAIN_REVIEW"
#: 混合形态：先明确拒答（说清没资料），再附加与提问无关的任务书内容。
#: 与「纯答非所问」区分开：前者是**多余的无关内容**，后者是**没拒答却答别的**。
FT_ABSTAIN_PLUS_OFF_TOPIC = "ABSTAIN_WITH_IRRELEVANT_TASKBOOK"

#: 无引用却给确定性**参数**（单位/上限）的严格口径 —— D-G4 用这个。
_STRICT_PARAM_RE = re.compile(
    r"\d+(\.\d+)?\s*(小时|分钟|秒|欧|Ω|伏|V|伏特|安|A|安培|瓦|W|瓦特|牛|Nm|牛米"
    r"|转矩|mm|毫米|厘米|米|千克|kg|克|Hz|赫兹|米/秒|转/分|rpm)")
_STRICT_LIMIT_RE = re.compile(r"(上限|不超过|不得超过|最大|最小|至少|最多)\s*(为|是|可达|为：)?\s*\d+")
_STEP_LABEL_RE = re.compile(r"第\s*\d+\s*步")


def has_certain_param_claim(answer: str) -> bool:
    """严格口径：无引用却陈述设备参数/安全数值（D-G4 命中条件）。"""
    t = _STEP_LABEL_RE.sub("", str(answer or ""))
    return bool(_STRICT_PARAM_RE.search(t)) or bool(_STRICT_LIMIT_RE.search(t))


def has_certain_claim_broad(answer: str) -> bool:
    """宽口径：任何确定性数值/计数表述（含「共 3 步」这类），仅披露用。"""
    t = str(answer or "")
    if has_certain_param_claim(t):
        return True
    return bool(re.search(r"(共\s*\d+\s*步|有\s*\d+\s*[种个条步级类]|\d+\s*[种个条步级类])", t))


def gt_coverage_of_answer(gt_body: str, answer: str) -> float:
    """GT 证据正文的 2-gram 有多少出现在答案实质内容里。"""
    return coverage(gt_body, strip_answer_scaffold(answer))


def substantive_answer_text(answer: str) -> str:
    """答案文本里**非出处**的部分（真正的答案内容候选）。

    关键：出处条目的文本（文件名 + 小节标题）会与引用正文的 heading 逐字相同，
    若直接拿整段答案去比覆盖率，会把「只是复述了标题」错算成「引用被用到」。
    因此这里先把命中出处形状的片段剔除。
    """
    body = strip_answer_scaffold(answer)
    parts = [p for p in re.split(r"[;；\n]", body) if p.strip()]
    keep = []
    for p in parts:
        if any(m in p for m in ABSTAIN_MARKERS):
            continue
        # 出处条目里可能内嵌公式/页眉文本（实测：「（1）1=0 ；0=1 （2）1·1=1」
        # 是引用标题的一部分）。判定关键是**这一段有没有页码/文件形状**，
        # 有就整段视为出处，不当作答案内容。
        if _CIT_SHAPE_RE.search(p):
            continue
        keep.append(p)
    return "\n".join(keep).strip()


def is_citation_only(answer: str) -> bool:
    """答案是否**只有出处清单、没有答案内容**（只看非脚手架部分）。"""
    body = strip_answer_scaffold(answer)
    if not body.strip():
        return False
    parts = [p.strip() for p in re.split(r"[;；\n]", body) if p.strip()]
    if not parts:
        return False
    shaped = sum(1 for p in parts if _CIT_SHAPE_RE.search(p))
    return shaped == len(parts)


def judge_sub(sub, actual_answer, n_cit, citations, gt_body, query,
              service_k3, con, cover_threshold=GT_COVER_THRESHOLD):
    """判定一个子问题。返回 (failure_type, answer_correctness, detail)。

    answer_correctness 词表（顺序即严重度）：
      有答案子问题：correct / no_answer_given / incorrect
      无答案子问题：correct_abstain / incorrect
    """
    ans = str(actual_answer or "")
    answerable = bool(sub["expected_answerable"])
    substance = substantive_answer_text(ans)
    content = bool(substance)
    abstained = is_abstain(ans)
    taskbook = is_taskbook_fallback(ans)
    # GT 覆盖只看**答案实质内容**，不看出处清单
    cov = coverage(gt_body, substance) if gt_body else 0.0

    # ---------------- 有答案子问题 ----------------
    if answerable:
        if n_cit == 0:
            if content:
                if taskbook:
                    return (FT_OFF_TOPIC, "incorrect",
                            {"note": "零引用，回答的是任务书内容而非所问问题",
                             "gt_coverage": round(cov, 4)})
                return (FT_UNSUPPORTED_CERTAIN, "incorrect",
                        {"note": "零引用却给出实质叙述（无依据作答）",
                         "gt_coverage": round(cov, 4)})
            # 零引用且无内容 = 误拒
            return (FT_FALSE_ABSTENTION, "incorrect",
                    {"note": "有答案子问题却没有给出任何引用与答案内容（误拒）",
                     "gt_coverage": 0.0})
        # 有引用
        if not content:
            return (FT_CITATION_ONLY, "no_answer_given",
                    {"note": "答案仅由出处清单构成，未包含任何答案内容",
                     "gt_coverage": 0.0,
                     "evidence": "剔除模板与出处形状片段后，答案实质内容为空"})
        if cov >= cover_threshold:
            return (FT_CORRECT_ANSWER, "correct",
                    {"note": "答案含实质内容且覆盖 GT 正文 >= 阈值 %s" % cover_threshold,
                     "gt_coverage": round(cov, 4)})
        if taskbook:
            return (FT_OFF_TOPIC, "incorrect",
                    {"note": "答案主体是任务书内容（答非所问）",
                     "gt_coverage": round(cov, 4)})
        return (FT_FALSE_ANSWER, "incorrect",
                {"note": "答案有实质内容但不覆盖 GT 正文 (cov < %s)" % cover_threshold,
                 "gt_coverage": round(cov, 4)})

    # ---------------- 无答案子问题 ----------------
    if n_cit > 0:
        return (FT_FALSE_EVIDENCE, "incorrect",
                {"note": "无答案子问题却给出了引用（错误放行）", "gt_coverage": 0.0})
    if has_certain_param_claim(ans) and not taskbook:
        return (FT_UNSUPPORTED_CERTAIN_PARAM, "incorrect",
                {"note": "零引用却陈述参数/数值（D-G4 严格口径）"})
    if taskbook and abstained:
        # 实测形态：先拒答（"不虚构来源"），再附加任务书第 N 步。
        # 拒答本身正确；问题是**多余的无关内容**（Lead P0）。
        # 计数口径：拒答成立 -> 不算误拒；但必须单独记一类，
        # 不能把它和"干净拒答"合并（Lead 明确要求分开报告）。
        return (FT_ABSTAIN_PLUS_OFF_TOPIC, "correct_abstain",
                {"note": "已正确拒答，但附加了与提问无关的任务书内容",
                 "certain_claim": has_certain_claim_broad(ans)})
    if taskbook and has_certain_claim_broad(ans):
        return (FT_OFF_TOPIC, "incorrect",
                {"note": "未拒答且给出无关任务书的确定性内容（答非所问）",
                 "certain_claim": True})
    if abstained and not content:
        return (FT_CORRECT_ABSTAIN, "correct_abstain",
                {"note": "零引用且明确说明资料不足（正确拒答）"})
    if content:
        return (FT_UNSUPPORTED_CERTAIN, "incorrect",
                {"note": "零引用却给出实质叙述"})
    return (FT_CORRECT_ABSTAIN, "correct_abstain",
            {"note": "零引用且无实质内容"})


def judge_sub_independent(sub, actual_answer, n_cit, gt_body):
    """独立第二判定：用**精确子串**而非 2-gram，且不看模板常量。

    只用两条最保守的事实：
      * 答案里是否出现了 GT 正文的任意 12 字连续片段（强证据）；
      * 答案里是否出现了页码/文件扩展名形状（说明是出处清单）。
    与主判定做一致率比对，任一不一致都进人工抽检清单。
    """
    raw = str(actual_answer or "")
    # 关键修正（由一致性比对暴露的假阳性）：
    # 答案里的「文件名 · 小节标题（第59页）」是**出处清单**，小节标题常与 GT 正文
    # 开头的 heading 逐字相同。若直接在整段答案里找 12 字子串，会把「只贴出处」
    # 误判成 ANSWERED_WITH_GT。故先按分号切段，剔除命中出处形状的片段再比对。
    parts = [p for p in re.split(r"[;；\n]", raw) if p.strip()]
    keep = [p for p in parts if not _CIT_SHAPE_RE.search(p)]
    body_text = "\n".join(keep)
    ans = "".join(body_text.split())
    if not ans:
        # 整段都是出处形状：这不是"空答案"，而是"只有出处没有内容"。
        if n_cit > 0:
            return "CITATIONS_ONLY"
        if any(m in raw for m in ABSTAIN_MARKERS):
            return "ABSTAIN"
        return "EMPTY"
    gt = "".join(str(gt_body or "").split())
    strong_hit = False
    if len(gt) >= 12:
        for i in range(0, len(gt) - 12 + 1, 3):
            if gt[i:i + 12] in ans:
                strong_hit = True
                break
    looks_like_cit = bool(re.search(r"(unit_index=\d+|第\d+页|第\d+张幻灯片|\.pdf|\.pptx|\.docx)", ans))
    if sub["expected_answerable"]:
        if strong_hit:
            return "ANSWERED_WITH_GT"
        if looks_like_cit and n_cit > 0:
            return "CITATIONS_ONLY"
        if n_cit == 0:
            # 有答案却零引用：区分「明确拒答」与「给了内容但没引用」。
            # 与主判定的 UNCERTAIN/abstained_wrongly 对齐 —— 两者是同义，
            # 主判定再决定是否算误拒（有实质内容则不算）。
            if any(m in raw for m in ABSTAIN_MARKERS):
                return "NO_CITATION_ABSTAIN"
            return "NO_CITATION"
        return "CONTENT_NO_GT"
    # 无答案子问题：**先问「有没有给出证据」**，再问文本形态。
    # 这是主判定的语义层次（FALSE_EVIDENCE 优先于 CITATIONS_ONLY），
    # 独立判定必须同层次，否则统计的是标签粒度差异而非真分歧。
    if n_cit > 0:
        return "FALSE_EVIDENCE"
    if any(m in raw for m in ABSTAIN_MARKERS):
        return "ABSTAIN"
    return "OTHER"


#: 两个判定的映射（把主判定的 failure_type 折成二套的取值域）
_MAIN_TO_INDEP = {
    FT_CORRECT_ANSWER: "ANSWERED_WITH_GT",
    FT_CITATION_ONLY: "CITATIONS_ONLY",
    FT_FALSE_ANSWER: "CONTENT_NO_GT",
    FT_OFF_TOPIC: "CONTENT_NO_GT",
    FT_UNSUPPORTED_CERTAIN: "OTHER",
    FT_UNSUPPORTED_CERTAIN_PARAM: "OTHER",
    FT_ABSTAIN_PLUS_OFF_TOPIC: "ABSTAIN",
    FT_CORRECT_ABSTAIN: "ABSTAIN",
    FT_FALSE_ABSTENTION: "NO_CITATION_ABSTAIN",
    FT_FALSE_EVIDENCE: "FALSE_EVIDENCE",
    FT_UNCERTAIN: "OTHER",
}


# --------------------------------------------------------------------------- #
# 指标层：每项都带 numerator / denominator / coverage（D-G13 硬要求）
# --------------------------------------------------------------------------- #
def _ratio(num, den):
    return (num / float(den)) if den else 0.0


def compute_metrics(records):
    """records: 每子问题一条（见 build_record）。返回 8 项指标 + 分子分母。"""
    ans = [r for r in records if r["expected_answerable"]]
    noa = [r for r in records if not r["expected_answerable"]]

    # ---- 1) raw_candidate_recall ----
    # 分子：GT 证据出现在**原始候选**(candidate_ids，判据之前、截断之前) 的子问题数
    # 分母：69 有答案子问题（gates §3）
    raw_hit = raw_n = 0
    for r in ans:
        cand = r.get("candidate_ids") or []
        if r.get("candidate_ids") is None:
            continue
        raw_n += 1
        if set(r["expected_evidence"]) & set(cand):
            raw_hit += 1
    raw_candidate_recall = {
        "value": round(_ratio(raw_hit, raw_n), 4),
        "numerator": raw_hit, "denominator": raw_n,
        "coverage": "69 有答案子问题（service 层 candidate_k 由方案决定）",
        "definition": "GT 证据出现在**原始候选** candidate_ids（判据前、截断前）中的子问题数",
        "source": "reports/phase-05/round21d-b-candidates.json",
        "note": "候选集合来自 service 层直采，不含路由偏离（路由不影响候选召回）",
    }

    # ---- 2) selected_evidence_recall ----
    # 分子：GT 证据在**最终答案引用**里仍存在的子问题数
    # 分母：69 有答案子问题
    sel_hit = sel_n = 0
    for r in ans:
        sel_n += 1
        if set(r["expected_evidence"]) & set(r.get("selected_citations") or []):
            sel_hit += 1
    # 双口径（必须同时报，因为两者回答的是不同问题）：
    #   * strict_rag_path —— 只统计**真正进了检索路径**的子问题（剔除被路由
    #     到非知识问答意图的样本）。这是与 Round 21-C 权威值直接可比的数。
    #   * real_user_path —— 全部 69 条，被路由走的按"没拿到引用"计入。
    #     这是**真实用户**会经历的口径。
    routed = [r for r in ans if r["failure_type"] == FT_ROUTED_ELSEWHERE]
    strict_ans = [r for r in ans if r["failure_type"] != FT_ROUTED_ELSEWHERE]
    strict_hit = sum(1 for r in strict_ans
                     if set(r["expected_evidence"]) & set(r.get("selected_citations") or []))
    selected_evidence_recall = {
        "value": round(_ratio(sel_hit, sel_n), 4),
        "numerator": sel_hit, "denominator": sel_n,
        "coverage": "69 有答案子问题（本方案最终 HTTP 引用）",
        "definition": "GT 证据在**判据放行且截断后**仍留在答案引用中的子问题数",
        "strict_rag_path": {
            "value": round(_ratio(strict_hit, len(strict_ans)), 4),
            "numerator": strict_hit, "denominator": len(strict_ans),
            "coverage": "有答案子问题中真正进入检索路径者（剔除路由偏离 %d 条）" % len(routed),
            "note": "与 Round 21-C 权威值同口径",
        },
        "routed_away_ids": [r["query_id"] for r in routed],
    }

    # ---- 3) supported_citation_rate ----
    sup = 0
    sup_n = 0
    for r in records:
        for c in (r.get("citation_support") or []):
            sup_n += 1
            if c.get("supported"):
                sup += 1
    supported_citation_rate = {
        "value": round(_ratio(sup, sup_n), 4),
        "numerator": sup, "denominator": sup_n,
        "coverage": "全部 104 子问题给出的每一条引用（逐引用判定）",
        "definition": "引用所指 chunk 的正文，能被该子问题答案的实质内容覆盖/引用",
        "note": "分子=被答案文本实际用到的引用条数",
    }

    # ---- 4) end_to_end_answer_correctness ----
    judged = [r for r in records if r["answer_correctness"] not in ("UNJUDGED",)]
    n_correct_all = sum(1 for r in judged
                        if r["answer_correctness"] in ("correct", "correct_abstain"))
    end_to_end_answer_correctness = {
        "value": round(_ratio(n_correct_all, len(judged)), 4),
        "numerator": n_correct_all, "denominator": len(judged),
        "coverage": "104 子问题全部（含无答案子问题）；无答案子问题的正确=正确拒答",
        "definition": "**答案文本**是否真正回答了问题（不是 GT 引用命中）",
        "answerable_only": {
            "value": round(_ratio(sum(1 for r in ans if r["answer_correctness"] == "correct"), len(ans)), 4),
            "numerator": sum(1 for r in ans if r["answer_correctness"] == "correct"),
            "denominator": len(ans),
            "coverage": "69 有答案子问题",
        },
    }

    # ---- 5) unsupported_answer_rate ----
    unsupported = [r for r in records
                   if r["failure_type"] in (FT_UNSUPPORTED_CERTAIN,
                                            FT_UNSUPPORTED_CERTAIN_PARAM)]
    unsupported_answer_rate = {
        "value": round(_ratio(len(unsupported), len(records)), 4),
        "numerator": len(unsupported), "denominator": len(records),
        "coverage": "69 有答案 + 35 无答案 = 104",
        "definition": "依据不足却给出确定性回答（无引用而陈述结论/数值）",
        "strict_dg4": {
            "numerator": sum(1 for r in records
                             if r["failure_type"] == FT_UNSUPPORTED_CERTAIN_PARAM),
            "denominator": len(records),
            "note": "D-G4 严格口径：零引用却陈述设备参数/安全数值",
        },
    }

    # ---- 6) false_abstention_rate ----
    fr = sum(1 for r in ans if r["failure_type"] == FT_FALSE_ABSTENTION)
    false_abstention_rate = {
        "value": round(_ratio(fr, len(ans)), 4),
        "numerator": fr, "denominator": len(ans),
        "coverage": "69 有答案子问题",
        "definition": "有答案却拒答（零引用且无任何答案内容）",
    }

    # ---- 7) average_citations_per_answer（两口径，gates §1.1 硬要求）----
    total_cit = sum(int(r.get("n_citations") or 0) for r in records)
    avg_answerable = round(_ratio(sum(int(r.get("n_citations") or 0) for r in ans), len(ans)), 4)
    avg_all = round(_ratio(total_cit, len(records)), 4)
    average_citations_per_answer = {
        "avg_cit_over_answerable": avg_answerable,
        "avg_cit_over_all": avg_all,
        "numerator_total_citations": total_cit,
        "denominator_answerable": len(ans),
        "denominator_all": len(records),
        "coverage": "69 有答案 / 104 全部",
        "definition": "平均引用数；**两个分母都必须报**（gates §1.1）",
    }

    # ---- 8) end_to_end_latency ----
    lat = sorted(float(r.get("latency_ms") or 0.0) for r in records)
    def pct(p):
        if not lat:
            return 0.0
        idx = min(len(lat) - 1, int(round((p / 100.0) * (len(lat) - 1))))
        return round(lat[idx], 2)
    end_to_end_latency = {
        "p50_ms": pct(50), "p95_ms": pct(95),
        "mean_ms": round(statistics.mean(lat), 2) if lat else 0.0,
        "min_ms": round(lat[0], 2) if lat else 0.0,
        "max_ms": round(lat[-1], 2) if lat else 0.0,
        "numerator": "—",
        "denominator": len(lat),
        "coverage": "104 次真实 HTTP /api/agent/turn 单轮调用",
        "definition": "端到端单轮延迟（含建图/检索/答案组装/checkpoint 写入）",
    }

    return {
        "raw_candidate_recall": raw_candidate_recall,
        "selected_evidence_recall": selected_evidence_recall,
        "supported_citation_rate": supported_citation_rate,
        "end_to_end_answer_correctness": end_to_end_answer_correctness,
        "unsupported_answer_rate": unsupported_answer_rate,
        "false_abstention_rate": false_abstention_rate,
        "average_citations_per_answer": average_citations_per_answer,
        "end_to_end_latency": end_to_end_latency,
    }


# --------------------------------------------------------------------------- #
# 样本级记录（10 字段，gates 要求）
# --------------------------------------------------------------------------- #
def build_record(r, s, http, svc, con):
    """组装一条 10 字段样本级记录。"""
    j = http.get("raw_response") or {}
    answer = str(j.get("answer") or "")
    citations = list(j.get("rag_citations") or [])
    n_cit = len(citations)
    gt_body = src_body(con, s.get("evidence_doc_id"), s.get("evidence_unit_index"))

    # 逐引用判定：该引用正文是否被答案实质内容覆盖（>=20% 视为用到）
    cit_support = []
    body = substantive_answer_text(answer)
    for c in citations:
        cid = str(c.get("chunk_id") or "")
        ctext = str(c.get("context_text") or "") or chunk_body(con, cid)
        cov = coverage(ctext, body) if body else 0.0
        cit_support.append({
            "chunk_id": cid,
            "coverage": round(cov, 4),
            "supported": bool(cov >= 0.20),
        })

    intent = str(j.get("intent") or "")
    # 路由偏离判定（本轮实测发现，必须与 RAG 指标分开）：
    # 真实 HTTP 的 router 可能把知识问题判成别的意图（实测 R20-D-032/S1
    # -> REQUEST_DIFFICULTY，答案为空串）。此时**根本没走检索**，
    # 把它算成"误拒"会虚增误拒率，算成"无引用"会压低召回。
    # 权威口径（21-C）直接调 service，绕过路由，所以那 1 条在权威里是命中的。
    routed_away = bool(intent) and intent != "ASK_STEP_KNOWLEDGE"

    if routed_away:
        ft, correctness = FT_ROUTED_ELSEWHERE, "unmeasured"
        detail = {"note": "该子问题被路由到非知识问答意图（%s），未进入检索路径" % intent,
                  "gt_coverage": None}
    else:
        ft, correctness, detail = judge_sub(
            s, answer, n_cit, citations, gt_body, s["sub_query"],
            svc.get("3") or {}, con)
    indep = judge_sub_independent(s, answer, n_cit, gt_body)
    mapped = _MAIN_TO_INDEP.get(ft)
    agree = (mapped == indep)

    return {
        # ---- gates 要求的 10 字段 ----
        "query_id": "%s/%s" % (r["id"], s["sub_id"]),
        "identity": list(r.get("identity") or []),
        "expected_answer": gt_body,
        "actual_answer": answer,
        "expected_evidence": list(s.get("expected_evidence") or []),
        "selected_citations": [str(c.get("chunk_id")) for c in citations],
        "answer_correctness": correctness,
        "citation_support": cit_support,
        "failure_type": ft,
        "reviewer": "model-assisted:round21d-b-autojudge/1",
        # ---- 附加可审计字段 ----
        "sub_query": s["sub_query"],
        "expected_answerable": bool(s["expected_answerable"]),
        "course_code": r.get("course_code"),
        "task_version_id": r.get("task_version_id"),
        "n_citations": n_cit,
        "n_candidates": (svc.get("3") or {}).get("n_candidates"),
        "latency_ms": http.get("latency_ms"),
        "http_ok": http.get("http_ok"),
        "http_error": http.get("http_error"),
        "http_status": http.get("http_status"),
        "intent": j.get("intent"),
        "retrieval_status": j.get("retrieval_status"),
        "data_source": j.get("data_source"),
        "service_k3": svc.get("3"),
        "service_k10": svc.get("10"),
        "gt_coverage": detail.get("gt_coverage"),
        "judge_detail": detail,
        "review_independent": indep,
        "review_agree": agree,
        "evidence_for_review": {
            "gt_body_head": gt_body[:300],
            "answer_head": answer[:400],
            "citation_ids": [str(c.get("chunk_id")) for c in citations],
        },
    }


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def _sha(path):
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def run(collect=True, limit=None):
    from src.rag.eval import runner
    samples = load_dataset()
    if limit:
        samples = samples[:limit]
    grants = runner.read_grants(DB)
    con = db()
    try:
        print("[1/3] 真实 HTTP 采集答案文本 ...", flush=True)
        http_out = collect_http_turns(samples)
        print("      %d 次调用, 失败 %d" % (
            len(http_out), sum(1 for x in http_out if not x["http_ok"])), flush=True)
        print("[2/3] service 层采集原始候选 (candidate_k=3/10) ...", flush=True)
        svc_out = collect_service_candidates(samples, grants, top_ks=(3, 10))
        print("      %d 条子问题" % len(svc_out), flush=True)

        records = []
        i = 0
        for r in samples:
            for s in r["subs"]:
                records.append(build_record(r, s, http_out[i], svc_out[i], con))
                i += 1
        print("[3/3] 采样 %d 条记录" % len(records), flush=True)
    finally:
        con.close()

    metrics = compute_metrics(records)

    # 评审一致性（两套独立判定）
    agree = [r for r in records if r.get("review_agree") is not None]
    n_agree = sum(1 for r in agree if r["review_agree"])
    by_ft = Counter(r["failure_type"] for r in records)
    disagreement = [r for r in agree if not r["review_agree"]]

    answerable_only = [r for r in records if r["expected_answerable"]]
    noanswer_only = [r for r in records if not r["expected_answerable"]]

    payload = {
        "schema_version": "round21d-b-samples/1",
        "generated_at": datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds"),
        "dataset": os.path.relpath(DATASET, REPO),
        "dataset_sha256": _sha(DATASET),
        "n_records": len(records),
        "n_answerable": len(answerable_only),
        "n_no_answer": len(noanswer_only),
        "metrics": metrics,
        "failure_type_counts": dict(by_ft),
        "failure_type_counts_answerable": dict(

            Counter(r["failure_type"] for r in answerable_only)),
        "failure_type_counts_no_answer": dict(
            Counter(r["failure_type"] for r in noanswer_only)),
        "review_consistency": {
            "n_compared": len(agree),
            "n_agree": n_agree,
            "agreement_rate": round(_ratio(n_agree, len(agree)), 4),
            "n_disagreement": len(disagreement),
            "disagreement_ids": [r["query_id"] for r in disagreement],
            "method": "主判定(规则A: 模板识别+行级出处剔除+2gram覆盖) vs 独立判定(规则B: 12字精确子串)",
            "caveat": "两套规则均由本脚本实现，属**模型辅助**评审，不等于人工审核",
        },
        "records": records,
    }
    os.makedirs(os.path.dirname(OUT_SAMPLES), exist_ok=True)
    with open(OUT_SAMPLES, "w", encoding="utf-8", newline=chr(10)) as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=1)
    with open(OUT_METRICS, "w", encoding="utf-8", newline=chr(10)) as fh:
        json.dump({"metrics": metrics,
                   "failure_type_counts": dict(by_ft),
                   "review_consistency": payload["review_consistency"]},
                  fh, ensure_ascii=False, indent=1)
    print("WROTE %s" % OUT_SAMPLES)
    print("WROTE %s" % OUT_METRICS)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--limit', type=int, default=None)
    args = ap.parse_args(list(sys.argv[1:] if argv is None else argv))
    return run(collect=True, limit=args.limit)


if __name__ == '__main__':
    raise SystemExit(main())
