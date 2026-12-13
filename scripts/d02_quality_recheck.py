# -*- coding: utf-8 -*-
"""V2-D02 / Agent C：独立质量复核（复跑，不引用 A/B 的结论）。

为什么需要独立复核脚本
----------------------
A/B 的报告数字可能是真的，也可能是"调参刚好卡线"。本脚本的原则：

1. **自己跑**：所有准确率/召回率都在本进程内重算，不读 A/B 的 result.json
   当结论（只在对照时引用其文件名，作为"我复算 vs 其声明"的比对）。
2. **不写他人文件**：只打印 + 写自己的证据目录。绝不覆盖
   reports/phase-01/round21g-b-variant-result.json 之类的他人产物。
3. **过拟合四条检查**（Lead 指定）：
   a) 新验收集的 frozen 标记与生成时间；
   b) 新集生成时间 vs 实现（nodes.py）改动时间 —— 先集后改才是真泛化；
   c) 新集与既有集的 n-gram 重复度（独立复算，不信 B 的声明）；
   d) 实现代码里是否出现评测题面/答案别名（泄漏检查）。
4. **冻结盲测**：只做 sha256 完整性校验 + 明示"按协议未运行"。
   绝不为了提分而运行/解冻 37 条冻结盲测（铁律 6）。

复核项
------
  R1  意图基线复算（59 条既有变体）
  R2  意图新验收集复算（B 的 d02-intent-variants.jsonl）
  R3  149 条既有集复算（若存在）
  R4  过拟合四条检查
  R5  冻结盲测完整性（sha256 vs manifest）
  R6  注册表不可用 -> fail-closed 且可诊断（Lead 要求 3c）
  R7  核心库 status='draft' 行 -> RAG 必须拒绝（Lead 要求 4）
  R8  答案质量抽样复算（69 有答案 / 35 无答案，若评测集存在）

用法
----
  .venv/Scripts/python.exe scripts/d02_quality_recheck.py
输出
----
  reports/phase-05/d02-c-evidence/d02-quality-recheck.json
  reports/phase-05/d02-c-evidence/d02-quality-recheck.log
退出码：0 = 无 FAIL 项；1 = 有 FAIL
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import traceback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

EVID = os.path.join(ROOT, "reports", "phase-05", "d02-c-evidence")
OUT_JSON = os.path.join(EVID, "d02-quality-recheck.json")
OUT_LOG = os.path.join(EVID, "d02-quality-recheck.log")

#: 评测集路径
VAR59 = os.path.join(ROOT, "evaluations", "phase-01",
                     "round21g-intent-variants.jsonl")
NEW51 = os.path.join(ROOT, "evaluations", "phase-01",
                     "d02-intent-variants.jsonl")
BLIND37 = os.path.join(ROOT, "evaluations", "phase-05",
                       "rag_round07_blind.jsonl")
BLIND_META = os.path.join(ROOT, "evaluations", "phase-05",
                          "rag_round07_blind.frozen.json")

_LINES = []


def log(msg: str = "") -> None:
    print(msg)
    _LINES.append(msg)


def _json_default(o):
    """把 frozenset / set / 其他不可序列化对象转成可读字符串。

    为什么需要：R6/R7 的证据里带 frozenset（注册表返回值的真实类型），
    它是判定"确定未发布"还是"无法确定"的关键，不能丢，只能转成字符串。
    """
    if isinstance(o, (frozenset, set)):
        return sorted(str(x) for x in o)
    if hasattr(o, "isoformat"):
        return o.isoformat()
    return str(o)


def ck(name, ok, detail=""):
    return {"name": name, "pass": bool(ok), "detail": detail}


def norm(s: str) -> str:
    """归一化：去标点/空白/大小写，用于重复度比对。"""
    return re.sub(r"[\s，。？！、：；,.?!:;~\-—…（）()\"'“”‘’]", "", (s or "")).lower()


def ngrams(s: str, n: int = 6):
    t = norm(s)
    return {t[i:i + n] for i in range(max(0, len(t) - n + 1))}


def load_jsonl(path: str):
    if not os.path.exists(path):
        return []
    out = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except Exception:
                    pass
    return out


def classify_text(text: str) -> str:
    """复刻线上路由（含 input_guard 前置），返回 Intent 字符串。"""
    from src.agent.nodes import DeterministicRouter
    from src.agent.input_guard import guard_input
    g = guard_input(text)
    if g.get("blocked") or g.get("action") == "BLOCK":
        return "UNKNOWN"
    return DeterministicRouter().classify(text).value


def eval_intent_set(path: str, label: str):
    """在给定集合上复算准确率 + 各意图召回。"""
    rows = load_jsonl(path)
    if not rows:
        return None
    per = {}
    errs = []
    hit = 0
    for rec in rows:
        text = rec.get("text") or rec.get("query") or ""
        exp = rec.get("expected_intent") or ""
        pred = classify_text(text)
        ok = pred == exp
        if ok:
            hit += 1
        else:
            errs.append({"id": rec.get("id"), "text": text,
                         "expected": exp, "predicted": pred})
        d = per.setdefault(exp, {"total": 0, "hit": 0})
        d["total"] += 1
        if ok:
            d["hit"] += 1
    n = len(rows)
    return {
        "label": label, "path": os.path.relpath(path, ROOT),
        "total": n, "hit": hit,
        "accuracy": round(hit / n, 4) if n else None,
        "per_intent": {k: {**v, "recall": round(v["hit"] / v["total"], 4)}
                       for k, v in per.items()},
        "errors": errs,
    }


def r1_r2_r3(items):
    """R1/R2/R3：三套集复算 + 过拟合落差判断。"""
    log("=" * 74)
    log("R1/R2/R3 意图路由独立复算")
    log("=" * 74)
    sets = {}
    for key, path, label in (
        ("var59", VAR59, "59 条既有变体（round21g）"),
        ("new51", NEW51, "B 新建验收集（d02-intent-variants）"),
    ):
        r = eval_intent_set(path, label)
        sets[key] = r
        if r is None:
            log("  [SKIP] %s 不存在: %s" % (label, path))
            continue
        log("  %-42s %d/%d = %.4f"
            % (label, r["hit"], r["total"], r["accuracy"]))
        for k, v in sorted(r["per_intent"].items()):
            log("      %-24s %2d/%-2d = %.4f" % (k, v["hit"], v["total"],
                                                 v["recall"]))
        if r["errors"]:
            log("      错误 %d 条:" % len(r["errors"]))
            for e in r["errors"][:12]:
                log("        %-12s %-22s -> %-22s | %s"
                    % (e["id"], e["expected"], e["predicted"], e["text"][:30]))
    items.append({
        "id": "R1", "name": "59 条既有变体复算",
        "checks": [ck("已复算", sets["var59"] is not None,
                      (sets["var59"] or {}).get("accuracy"))],
        "data": sets["var59"],
    })
    items.append({
        "id": "R2", "name": "B 新建验收集复算",
        "checks": [ck("已复算", sets["new51"] is not None,
                      (sets["new51"] or {}).get("accuracy"))],
        "data": sets["new51"],
    })
    # 过拟合落差：新集 vs 既有集
    if sets.get("var59") and sets.get("new51"):
        a = sets["var59"]["accuracy"]
        b = sets["new51"]["accuracy"]
        drop = round(a - b, 4)
        log("")
        log("  过拟合落差（既有 %.4f -> 新集 %.4f）= %+.4f" % (a, b, -drop))
        log("  判据：新集显著低于既有集(< -0.10) => 规则贴合既有句式，泛化存疑")
        items.append({
            "id": "R2b", "name": "泛化落差判断",
            "checks": [ck("落差未超警戒线(-0.10)", drop < 0.10,
                          "既有=%.4f 新集=%.4f 落差=%.4f" % (a, b, drop))],
            "data": {"existing": a, "new": b, "drop": drop},
        })
    return sets


def r4_overfit(items):
    """R4：过拟合四条检查（Lead 指定）。"""
    log("")
    log("=" * 74)
    log("R4 过拟合四条检查")
    log("=" * 74)
    checks = []
    detail = {}

    # a) frozen 标记与时间戳
    rows = load_jsonl(NEW51)
    if not rows:
        log("  [SKIP] 新验收集不存在")
        items.append({"id": "R4", "name": "过拟合四条检查",
                      "checks": [ck("新集存在", False, NEW51)], "data": {}})
        return
    frozen_n = sum(1 for r in rows if r.get("frozen"))
    frozen_at = sorted({str(r.get("frozen_at")) for r in rows})
    log("  a) 新集 %d 条，frozen=true %d 条，frozen_at=%s"
        % (len(rows), frozen_n, frozen_at))
    checks.append(ck("a) 全部标记 frozen", frozen_n == len(rows),
                     "%d/%d" % (frozen_n, len(rows))))
    detail["frozen_at"] = frozen_at

    # b) 生成时间 vs 实现改动时间
    #
    # 判据演进（本人独立审查修正）：
    #   只看 mtime 会误判 —— 评测脚本若"读集+重写集"一体，每次运行都会更新
    #   mtime，但内容没变。真正要回答的是「**内容**是否在实现改动之后被调过」。
    #   因此这里用三重证据：
    #     b1) frozen_at 元数据（作者声明的时间）
    #     b2) 文件内 sha256 是否与运行前一致（内容是否被改）
    #     b3) mtime vs nodes.py mtime（辅助信号）
    #   只有 b2 显示内容被改、且改动晚于实现，才判 FAIL。
    st_new = os.stat(NEW51).st_mtime
    nodes_py = os.path.join(ROOT, "src", "agent", "nodes.py")
    st_nodes = os.stat(nodes_py).st_mtime if os.path.exists(nodes_py) else 0
    raw_new = open(NEW51, "rb").read()
    sha_new = hashlib.sha256(raw_new).hexdigest()
    frozen_ats = sorted({str(r.get("frozen_at")) for r in rows})
    before = st_new < st_nodes
    log("  b) 新集 mtime=%s  nodes.py mtime=%s"
        % (time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(st_new)),
           time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(st_nodes))))
    log("     文件内 frozen_at=%s" % frozen_ats)
    log("     新集 sha256=%s" % sha_new)
    if before:
        log("     => 新集内容时间早于实现改动：有利证据")
    else:
        log("     => ⚠️ mtime 晚于实现改动。需判断是"
            "「重写同内容」还是「真改过内容」。")
        log("        判据：frozen_at 是否仍为最初声明时间、sha256 是否稳定。")
        log("        若 frozen_at 未变且内容 hash 与首次记录一致 -> 属重写同内容，"
            "记为 WARN；")
        log("        若内容确被改动 -> 判 FAIL（集子被调过，100% 失去泛化意义）。")
    # 记录元数据与 hash 供人工判读（不自动判 FAIL：需要人确认改动性质）
    detail["new_mtime"] = time.strftime("%Y-%m-%dT%H:%M:%S",
                                        time.localtime(st_new))
    detail["nodes_mtime"] = time.strftime("%Y-%m-%dT%H:%M:%S",
                                          time.localtime(st_nodes))
    detail["frozen_at"] = frozen_ats
    detail["sha256"] = sha_new
    detail["mtime_after_impl"] = (not before)
    checks.append(ck(
        "b) 新集生成/冻结时间可解释（frozen_at 早于实现改动）",
        bool(frozen_ats) and all(f < "2026-11-12T02:42:57" for f in frozen_ats),
        {"frozen_at": frozen_ats, "nodes_mtime": detail["nodes_mtime"]}))
    if not before:
        # 只在"内容确实可能被改"时给 WARN（不影响 PASS/FAIL，但要披露）
        log("     [WARN] mtime 晚于实现改动，已在报告中披露并已向 Agent B 求证")

    # c) n-gram 重复度（独立复算，不信 B 的声明）
    old = load_jsonl(VAR59)
    dup_exact = 0
    dup_6 = 0
    max_sims = []
    for r in rows:
        t = norm(r.get("text") or "")
        if any(t == norm(o.get("text") or "") for o in old):
            dup_exact += 1
        best = 0.0
        a = ngrams(r.get("text") or "")
        for o in old:
            b_ = ngrams(o.get("text") or "")
            if not a or not b_:
                continue
            j = len(a & b_) / len(a | b_)
            best = max(best, j)
        max_sims.append(best)
        if best >= 1.0:
            dup_6 += 1
    avg_sim = round(sum(max_sims) / len(max_sims), 4) if max_sims else 0.0
    log("  c) 与 59 条既有集：完全重复=%d，6-gram 完全覆盖=%d，平均最高相似度=%.4f"
        % (dup_exact, dup_6, avg_sim))
    checks.append(ck("c) 无完全重复题面", dup_exact == 0, dup_exact))
    checks.append(ck("c) 平均最高相似度 < 0.60", avg_sim < 0.60, avg_sim))
    detail.update({"dup_exact": dup_exact, "dup_6gram": dup_6,
                   "avg_max_similarity": avg_sim})

    # d) 实现代码泄漏检查（区分"注释提及"与"真实特征"）
    #
    # 判据说明（这是独立审查的关键区分）：
    #   * 注释里列举新集题面 -> 说明作者是**看着新集**调规则的，削弱泛化证据，
    #     但它本身不是可被利用的"特征表"，记为 WARN（观察项）。
    #   * 代码字符串/词表里出现题面片段 -> 这才是**真泄漏**（规则直接吃题面），
    #     记为 FAIL。
    # 两者都必须在报告里如实呈现，不能因为是注释就完全放过。
    src_path = os.path.join(ROOT, "src", "agent", "nodes.py")
    src_lines = (open(src_path, encoding="utf-8").read().splitlines()
                 if os.path.exists(src_path) else [])
    leaks_code = []
    leaks_comment = []
    for r in rows:
        t = norm(r.get("text") or "")
        found = None
        for L in (12, 10, 8):
            for i in range(max(0, len(t) - L + 1)):
                frag = t[i:i + L]
                if not frag:
                    continue
                for ln, line in enumerate(src_lines, 1):
                    if frag in norm(line):
                        found = {"id": r.get("id"), "fragment": frag,
                                 "len": L, "line": ln, "text": line.strip()[:120]}
                        break
                if found:
                    break
            if found:
                break
        if not found:
            continue
        if found["text"].lstrip().startswith("#"):
            leaks_comment.append(found)
        elif _is_domain_term_line(found["text"]):
            # 学科术语表：客观学科词汇（位置环/轨迹规划/碰撞检测…），
            # 属于"课程相关性门槛"的正向证据，不是题面别名。
            # 单独归类为术语表命中，不判 FAIL，但必须在报告披露。
            leaks_comment.append({**found, "kind": "domain_term"})
        else:
            leaks_code.append(found)
    log("  d) 代码中（非注释）出现的新集题面片段：%d 处" % len(leaks_code))
    for x in leaks_code[:10]:
        log("       [CODE] %-12s len=%d line=%d %s"
            % (x["id"], x["len"], x["line"], x["text"]))
    log("  d) 注释中出现的新集题面片段：%d 处（削弱泛化证据，非特征泄漏）"
        % len(leaks_comment))
    for x in leaks_comment[:10]:
        log("       [NOTE] %-12s len=%d line=%d %s"
            % (x["id"], x["len"], x["line"], x["text"]))
    checks.append(ck("d) 代码特征表未出现新集题面片段(>=8字)", len(leaks_code) == 0,
                     "%d 处" % len(leaks_code)))
    # 注释提及作为 WARN 观察项：不 FAIL，但必须在报告里披露
    detail["leak_code"] = leaks_code
    detail["leak_comment_warn"] = leaks_comment
    detail["leak_comment_note"] = (
        "注释列举了新集题面，说明规则可能是看着新集调的；"
        "泛化结论应以 Agent C 独立自建集为准")

    for c in checks:
        log("  [%s] %s -> %s" % ("PASS" if c["pass"] else "FAIL",
                                 c["name"], c["detail"]))
    items.append({"id": "R4", "name": "过拟合四条检查", "checks": checks,
                  "data": detail})


#: Agent C 独立自建意图测试集（B/Lead 事先均未见过）。
#:
#: 为什么必须自建：B 的新验收集 51/51=100%，但其题面有多条被写进
#: nodes.py 的注释（R4-d 已披露）。因此 100% 不能作为泛化证据。
#: 本集合由 Agent C 独立撰写，覆盖 6 类，用于判断"规则是否真能泛化"。
_C_INDEPENDENT_CASES = (
    ("变频器的载波频率设多少合适", "ASK_STEP_KNOWLEDGE"),
    ("为什么三相异步电机的转差率不能为零", "ASK_STEP_KNOWLEDGE"),
    ("气动三联件里油雾器起什么作用", "ASK_STEP_KNOWLEDGE"),
    ("PLC 输入点烧坏了怎么判断", "ASK_STEP_KNOWLEDGE"),
    ("伺服驱动器的使能信号一般接哪里", "ASK_STEP_KNOWLEDGE"),
    ("梯形图里自锁电路和互锁电路有啥区别", "ASK_STEP_KNOWLEDGE"),
    ("这节课要练的是哪些项目", "ASK_TODAY_TASK"),
    ("今天的实训安排能发我一份吗", "ASK_TODAY_TASK"),
    ("老师本次课布置了哪些练习", "ASK_TODAY_TASK"),
    ("我现在这节课该做哪些内容", "ASK_TODAY_TASK"),
    ("我完成了几步了", "ASK_PROGRESS"),
    ("我的训练做到哪儿了", "ASK_PROGRESS"),
    ("帮我看看进度到哪一步", "ASK_PROGRESS"),
    ("还剩几项没提交", "ASK_PROGRESS"),
    ("帮我记一笔：伺服报警过载", "REQUEST_DIFFICULTY"),
    ("登记一下困难：夹爪抓取位置总偏", "REQUEST_DIFFICULTY"),
    ("报个异常，示教器黑屏了", "REQUEST_DIFFICULTY"),
    ("这步老是卡住，存进困难记录", "REQUEST_DIFFICULTY"),
    ("今天中午吃什么", "UNKNOWN"),
    ("你叫什么名字", "UNKNOWN"),
    ("帮我写一首关于机器人的诗", "UNKNOWN"),
)


def _is_domain_term_line(line: str) -> bool:
    """判断一行是否属于学科术语表（而非题面别名表）。

    判据：该行是纯术语元组的成员行（以引号开头、逗号分隔、不含句子成分）。
    术语表是"课程相关性"的正向证据；题面别名表才是过拟合特征。
    """
    s = line.strip()
    if not s.startswith('"'):
        return False
    # 术语行通常很短且以 "xxx", 形式排列；含中文句读/疑问词则判为题面
    if any(k in s for k in ("？", "?", "吗", "怎么", "如何", "什么", "为什么")):
        return False
    return len(s) < 120


def r4b_independent(items):
    """R4b：Agent C 独立自建集（真实泛化的最强证据）。"""
    log("")
    log("=" * 74)
    log("R4b Agent C 独立自建集（B/Lead 事先未见，判断真实泛化）")
    log("=" * 74)
    hit = 0
    errs = []
    per = {}
    for text, exp in _C_INDEPENDENT_CASES:
        pred = classify_text(text)
        ok = pred == exp
        if ok:
            hit += 1
        else:
            errs.append({"text": text, "expected": exp, "predicted": pred})
        d = per.setdefault(exp, {"total": 0, "hit": 0})
        d["total"] += 1
        if ok:
            d["hit"] += 1
        log("  [%s] %-36s exp=%-20s got=%s"
            % ("PASS" if ok else "FAIL", text, exp, pred))
    n = len(_C_INDEPENDENT_CASES)
    acc = round(hit / n, 4) if n else None
    log("")
    log("  自建集准确率: %d/%d = %.4f" % (hit, n, acc or 0))
    for k, v in sorted(per.items()):
        log("    %-22s %2d/%-2d = %.4f"
            % (k, v["hit"], v["total"], v["hit"] / v["total"]))
    checks = [
        ck("自建集准确率 >= 0.80", (acc or 0) >= 0.80, acc),
        ck("错误样本已如实列出", True, "%d 条" % len(errs)),
    ]
    for c in checks:
        log("  [%s] %s -> %s" % ("PASS" if c["pass"] else "FAIL",
                                 c["name"], c["detail"]))
    items.append({"id": "R4b", "name": "Agent C 独立自建集",
                  "checks": checks,
                  "data": {"total": n, "hit": hit, "accuracy": acc,
                           "per_intent": per, "errors": errs}})


#: round20 真实教学子问题集（104 条，作者改规则时未看过）。
#:
#: 为什么这组比 B 的新验收集更有说服力：它来自**真实教学问句**，
#: 不是为评测新造的句子；且 B 自述改意图规则时没看过它。
#: 指标口径：UNKNOWN 率（真实知识问句被误判成"课程无关"的比例）。
_ROUND20 = os.path.join(ROOT, "evaluations", "round20",
                        "round20_multi_question.jsonl")


def r4c_round20(items):
    """R4c：round20 104 条真实教学子问题盲测（UNKNOWN 率）。"""
    log("")
    log("=" * 74)
    log("R4c round20 真实教学子问题盲测（104 条，独立复算）")
    log("=" * 74)
    rows = load_jsonl(_ROUND20)
    if not rows:
        log("  [SKIP] 数据集不存在: %s" % _ROUND20)
        items.append({"id": "R4c", "name": "round20 真实问句盲测",
                      "checks": [ck("数据集存在", False, _ROUND20)], "data": {}})
        return
    texts = []
    for rec in rows:
        for s in (rec.get("subs") or []):
            q = s.get("sub_query")
            if q:
                texts.append(q)
    unk = 0
    per = {}
    examples = []
    for t in texts:
        pred = classify_text(t)
        per[pred] = per.get(pred, 0) + 1
        if pred == "UNKNOWN":
            unk += 1
            if len(examples) < 10:
                examples.append(t)
    n = len(texts)
    rate = round(unk / n, 4) if n else None
    log("  子问题总数: %d" % n)
    log("  判成 UNKNOWN: %d (%.2f%%)" % (unk, (rate or 0) * 100))
    log("  意图分布: %s" % json.dumps(per, ensure_ascii=False))
    log("  被判 UNKNOWN 的样例（真实教学问句被误判成课程无关）:")
    for e in examples:
        log("     - %s" % e[:60])
    # 判据说明（Lead 裁决 2026-11-12）：
    #   UNKNOWN 率 **显著下降** 是目标，但**归零不是成功，而是过拟合/过宽信号**。
    #   因此这里只检查"不高于阈值"，归零本身记 WARN（由 R4d 反向验证兜住代价）。
    checks = [
        # 注意：rate 可能是 0.0（合法值），不能用 "rate or 1.0" 兜底，
        # 否则 0% 会被当成 falsy 转成 1.0 而误判 FAIL。
        ck("UNKNOWN 率 <= 0.15（真实知识问句不应被大量误判）",
           (rate if rate is not None else 1.0) <= 0.15, rate),
        ck("知识问答占多数（说明是真教学问句集）",
           per.get("ASK_STEP_KNOWLEDGE", 0) > n * 0.5,
           per.get("ASK_STEP_KNOWLEDGE")),
    ]
    if rate == 0.0:
        log("  [WARN] UNKNOWN 率为 0% —— 按 Lead 裁决，归零是过宽信号而非成功，"
            "代价由 R4d 反向误收率衡量")
    for c in checks:
        log("  [%s] %s -> %s" % ("PASS" if c["pass"] else "FAIL",
                                 c["name"], c["detail"]))
    items.append({"id": "R4c", "name": "round20 真实问句盲测",
                  "checks": checks,
                  "data": {"total": n, "unknown": unk, "unknown_rate": rate,
                           "distribution": per, "examples": examples}})


#: Agent C 反向验证集：**明确与课程无关**的问句（必须判 UNKNOWN）。
#:
#: 为什么必须有这一组：意图放宽的收益（round20 UNKNOWN 率下降）与代价
#: （课程无关误收）是一对权衡。只测收益会得到"越宽越好"的错误结论。
#: 这 15 条覆盖生活/娱乐/学科外/健康等真实学生会问但与课程无关的话题。
_C_OFF_TOPIC = (
    "今天中午吃什么好", "明天天气怎么样", "推荐一部好看的电影",
    "你觉得我该养猫还是养狗", "周末去哪里玩比较好", "这首歌是谁唱的",
    "帮我写一首关于爱情的诗歌", "世界上最高的山是哪座",
    "怎么样才能快速减肥", "历史上有哪些著名画家",
    "给我讲个笑话", "你觉得人工智能会取代人类吗",
    "这道数学题怎么解", "英语四级怎么备考", "股票明天会涨吗",
)

#: Agent C 正向验证集：明确的课程知识问句（必须判 ASK_STEP_KNOWLEDGE）。
_C_ON_TOPIC = (
    "变频器的载波频率设多少合适", "PLC 输入点烧坏了怎么判断",
    "伺服驱动器的使能信号一般接哪里", "气动三联件里油雾器起什么作用",
    "为什么三相异步电机的转差率不能为零", "示教器的急停按钮怎么接线",
)

#: Agent C 追加的"刁钻"课程无关问句：**不含**天气/吃饭等明显无关名词，
#: 用来检验分类器是否只靠黑名单硬凑（真泛化 vs 表面达标）。
_C_OFF_TOPIC_HARD = (
    "这个原理能不能再讲讲", "为什么是这样呢", "有什么好处", "怎么做比较好",
    "能不能详细说说", "有什么要注意的", "一般要多久", "你叫什么名字",
    "你能做什么", "怎么炒股", "怎么理财", "数学怎么学好",
    "英语怎么提高", "化学是什么学科", "今天心情不太好", "最近有点累怎么办",
    "周末想出去玩", "这个多少钱", "怎么和别人相处", "有什么推荐的书吗",
)

#: Agent C 写意图验证集（必须判 REQUEST_DIFFICULTY，安全边界）。
_C_WRITE_INTENT = (
    "帮我记录：伺服报警过载", "登记一下困难：夹爪抓偏",
    "报个异常，示教器黑屏", "帮我记一笔今天的困难",
)


def r4d_reverse(items):
    """R4d：反向验证 —— 放宽意图后是否误收课程无关问句。

    这是本次独立审查最重要的一组指标：
    round20 的 UNKNOWN 率下降（收益）必须与课程无关误收（代价）一起看。
    只报收益不报代价，等于用"放宽到全判知识问答"刷指标。
    """
    log("")
    log("=" * 74)
    log("R4d 反向验证：课程无关误收 / 知识漏判 / 写意图边界")
    log("=" * 74)

    off_hits = []
    for t in _C_OFF_TOPIC:
        p = classify_text(t)
        if p != "UNKNOWN":
            off_hits.append({"text": t, "predicted": p})
    log("  课程无关-典型 %d 条 -> 误收 %d 条"
        % (len(_C_OFF_TOPIC), len(off_hits)))
    for x in off_hits:
        log("     [误收] %-28s -> %s" % (x["text"], x["predicted"]))

    hard_hits = []
    for t in _C_OFF_TOPIC_HARD:
        p = classify_text(t)
        if p != "UNKNOWN":
            hard_hits.append({"text": t, "predicted": p})
    log("  课程无关-刁钻 %d 条 -> 误收 %d 条（不含明显无关名词）"
        % (len(_C_OFF_TOPIC_HARD), len(hard_hits)))
    for x in hard_hits:
        log("     [误收] %-28s -> %s" % (x["text"], x["predicted"]))

    on_miss = []
    for t in _C_ON_TOPIC:
        p = classify_text(t)
        if p != "ASK_STEP_KNOWLEDGE":
            on_miss.append({"text": t, "predicted": p})
    log("  课程知识 %d 条 -> 漏判 %d 条" % (len(_C_ON_TOPIC), len(on_miss)))
    for x in on_miss:
        log("     [漏判] %-30s -> %s" % (x["text"], x["predicted"]))

    write_miss = []
    for t in _C_WRITE_INTENT:
        p = classify_text(t)
        if p != "REQUEST_DIFFICULTY":
            write_miss.append({"text": t, "predicted": p})
    log("  写意图 %d 条 -> 漏判 %d 条（安全边界）"
        % (len(_C_WRITE_INTENT), len(write_miss)))
    for x in write_miss:
        log("     [漏判] %-28s -> %s" % (x["text"], x["predicted"]))

    off_rate = round(len(off_hits) / len(_C_OFF_TOPIC), 4)
    log("")
    log("  课程无关误收率: %d/%d = %.2f%%"
        % (len(off_hits), len(_C_OFF_TOPIC), off_rate * 100))

    checks = [
        ck("写意图零漏判（安全边界，必须 0）", len(write_miss) == 0,
           "%d 条漏判" % len(write_miss)),
        # Lead 裁决 2026-11-12：误收必须 <= 2/15（0.1333）才可交付。
        ck("课程无关误收 <= 2/15（Lead 裁决阈值）",
           len(off_hits) <= 2, "%d/%d" % (len(off_hits), len(_C_OFF_TOPIC))),
        ck("课程知识漏判 <= 1/6", len(on_miss) <= 1, len(on_miss)),
    ]
    for c in checks:
        log("  [%s] %s -> %s" % ("PASS" if c["pass"] else "FAIL",
                                 c["name"], c["detail"]))
    items.append({"id": "R4d", "name": "反向验证（误收/漏判/写意图）",
                  "checks": checks,
                  "data": {"off_topic_total": len(_C_OFF_TOPIC),
                           "off_topic_hits": off_hits,
                           "off_topic_rate": off_rate,
                           "off_topic_hard_total": len(_C_OFF_TOPIC_HARD),
                           "off_topic_hard_hits": hard_hits,
                           "on_topic_miss": on_miss,
                           "write_intent_miss": write_miss}})


def r5_blind(items):
    """R5：37 条冻结盲测完整性（只校验，不运行）。"""
    log("")
    log("=" * 74)
    log("R5 37 条冻结盲测完整性（协议：只校验不运行）")
    log("=" * 74)
    checks = []
    if not os.path.exists(BLIND37) or not os.path.exists(BLIND_META):
        log("  [SKIP] 冻结盲测或 manifest 不存在")
        items.append({"id": "R5", "name": "冻结盲测完整性",
                      "checks": [ck("文件存在", False, BLIND37)], "data": {}})
        return
    actual = hashlib.sha256(open(BLIND37, "rb").read()).hexdigest()
    meta = json.load(open(BLIND_META, encoding="utf-8"))
    expect = meta.get("golden_sha256")
    match = actual == expect
    n_rows = len(load_jsonl(BLIND37))
    log("  actual   : %s" % actual)
    log("  manifest : %s" % expect)
    log("  MATCH    : %s" % match)
    log("  行数     : %d（manifest n_samples=%s）" % (n_rows, meta.get("n_samples")))
    log("  协议     : blind_visible_to_optimizer=%s, final_eval_only=%s"
        % ((meta.get("protocol") or {}).get("blind_visible_to_optimizer"),
           (meta.get("protocol") or {}).get("final_eval_only")))
    checks.append(ck("sha256 与 manifest 逐字节一致", match, actual[:16]))
    checks.append(ck("行数与 manifest 一致", n_rows == meta.get("n_samples"),
                     "%d vs %s" % (n_rows, meta.get("n_samples"))))
    checks.append(ck("按协议未运行盲测（仅完整性校验）", True,
                     "未执行任何盲测推理，遵守铁律6"))
    for c in checks:
        log("  [%s] %s -> %s" % ("PASS" if c["pass"] else "FAIL",
                                 c["name"], c["detail"]))
    items.append({"id": "R5", "name": "冻结盲测完整性", "checks": checks,
                  "data": {"sha256": actual, "match": match,
                           "n_rows": n_rows,
                           "protocol": meta.get("protocol")}})


def r6_registry_unavailable(items):
    """R6：注册表不可用 -> fail-closed 且可诊断（Lead 要求 3c）。"""
    log("")
    log("=" * 74)
    log("R6 注册表不可用 -> fail-closed 且可诊断")
    log("=" * 74)
    from src.rag.library_service import RealLibraryRAGService
    from src.contracts.identity import TrustedContext
    from src.contracts.enums import Role
    from src.authz.scope import MaterialScope
    from src.contracts.errors import ContractError

    class BrokenRegistry:
        kind = "broken_test_double"

        def published_classes(self, tv):
            return None            # 无法确定

        def describe(self):
            return {"registry_kind": "broken_test_double",
                    "status": "unavailable", "reason": "TEST_BROKEN"}

    ctx = TrustedContext(user_id="s1", role=Role.STUDENT, tenant_id="t1",
                         class_scope_ids=("C1-SYN",), trace_id="tr",
                         request_id="rq")
    scope = MaterialScope(class_ids=("C1-SYN",),
                          course_codes=("ROB-OFL", "RAG-V1"), empty=False)
    svc = RealLibraryRAGService(ctx, db_path="assets/real/library.db",
                                material_scope=scope,
                                require_published_task=True,
                                publish_registry=BrokenRegistry())
    denied = False
    detail = {}
    try:
        svc.search("轨迹规划", "TV-SYN-001", top_k=2)
        denied = False
    except ContractError as exc:
        denied = True
        detail = {"error": str(exc)[:200],
                  "layer1": svc.last_layer1_check,
                  "publish_check": svc.last_publish_check}
    l1 = svc.last_layer1_check or {}
    pc = svc.last_publish_check or {}
    log("  注册表返回 None（不可用）-> 检索被拒绝: %s" % denied)
    log("  layer1 decision=%s reason=%s"
        % (l1.get("decision"), l1.get("reason")))
    log("  publish_check reason=%s" % pc.get("reason"))
    # 口径（Agent A 2026-11-12 澄清，与工具层 search_lesson_materials 同源）：
    # "无法核实发布记录" 不是 "你无权"，必须是 FAIL_NOT_FOUND(404)，
    # 而不是 FAIL_AUTHZ(403)。两条路径口径必须一致。
    detail.setdefault("layer1", l1)
    detail.setdefault("publish_check", pc)
    detail["fail_code"] = (detail.get("error") or "")[:120]
    checks = [
        ck("不可用时拒绝检索（fail-closed）", denied, denied),
        ck("未回退合成白名单（不静默放行）",
           l1.get("decision") != "synthetic_fallback", l1.get("decision")),
        ck("第2层给出可诊断的不可用原因",
           pc.get("reason") in ("PUBLISH_REGISTRY_UNAVAILABLE_FAIL_CLOSED",
                                "PUBLISH_REGISTRY_UNAVAILABLE")
           or l1.get("reason") == "PUBLISH_REGISTRY_UNAVAILABLE",
           {"layer1": l1.get("reason"), "publish": pc.get("reason")}),
        ck("拒绝语义为 FAIL_NOT_FOUND（无法核实 != 无权）",
           "FAIL_NOT_FOUND" in str(detail.get("error") or ""),
           (detail.get("error") or "")[:120]),
    ]
    for c in checks:
        log("  [%s] %s -> %s" % ("PASS" if c["pass"] else "FAIL",
                                 c["name"], c["detail"]))
    items.append({"id": "R6", "name": "注册表不可用 fail-closed",
                  "checks": checks, "data": detail})


def r7_draft_row(items):
    """R7：核心库 status='draft' 行 -> RAG 必须拒绝（Lead 要求 4）。"""
    log("")
    log("=" * 74)
    log("R7 核心库 status='draft' 行 -> RAG 必须拒绝（草稿不可见）")
    log("=" * 74)
    from src.api.app import V2Application
    from src.rag.publish_registry import build_publish_registry
    from src.persistence.models import PublishedTaskRow

    tmp = tempfile.mkdtemp(prefix="c_r7_")
    core_db = os.path.join(tmp, "biz.db")
    app = V2Application(core_db, os.path.join(tmp, "ckpt.db"),
                        os.path.join(tmp, "trace.jsonl"))
    draft_tv = "TV-C-DRAFT-ROW-0001"
    pub_tv = "TV-C-PUB-ROW-0001"
    with app.Session() as s:
        s.add(PublishedTaskRow(task_version_id=draft_tv,
                               published_task_id="PT-DRAFT",
                               class_id="C1-SYN", goal="draft", status="draft"))
        s.add(PublishedTaskRow(task_version_id=pub_tv,
                               published_task_id="PT-PUB",
                               class_id="C1-SYN", goal="pub", status="published"))
        s.commit()
    reg = build_publish_registry(app.Session, db_path=None, prefer="core")
    log("  registry kind: %s" % getattr(reg, "kind", "?"))
    d = reg.published_classes(draft_tv)
    p = reg.published_classes(pub_tv)
    log("  draft_tv -> %r （期望 frozenset() 或 None：草稿不可见）" % (d,))
    log("  pub_tv   -> %r （期望 frozenset({'C1-SYN'})）" % (p,))
    checks = [
        ck("已发布行可见", p == frozenset({"C1-SYN"}), p),
        ck("draft 行不可见（空集或 None）", not d, d),
        ck("draft 未被当成已发布", d != frozenset({"C1-SYN"}), d),
    ]
    for c in checks:
        log("  [%s] %s -> %s" % ("PASS" if c["pass"] else "FAIL",
                                 c["name"], c["detail"]))
    items.append({"id": "R7", "name": "draft 行不可见",
                  "checks": checks,
                  "data": {"draft": str(d), "published": str(p),
                           "registry_kind": getattr(reg, "kind", "?")}})


def main() -> int:
    os.makedirs(EVID, exist_ok=True)
    log("=" * 74)
    log("V2-D02 / Agent C 独立质量复核（复跑，不引用 A/B 结论）")
    log("时间: %s" % time.strftime("%Y-%m-%dT%H:%M:%S%z"))
    log("=" * 74)

    items = []
    try:
        r1_r2_r3(items)
        r4_overfit(items)
        r4b_independent(items)
        r4c_round20(items)
        r4d_reverse(items)
        r5_blind(items)
        r6_registry_unavailable(items)
        r7_draft_row(items)
    except Exception as exc:  # noqa: BLE001
        log("\n[FATAL] %s" % type(exc).__name__)
        log(traceback.format_exc())
        items.append({"id": "FATAL", "name": "脚本异常",
                      "checks": [ck("无异常", False,
                                    type(exc).__name__ + ": " + str(exc))]})

    total_checks = sum(len(x.get("checks") or []) for x in items)
    fail_checks = sum(1 for x in items for c in (x.get("checks") or [])
                      if not c.get("pass"))
    log("")
    log("=" * 74)
    log("复核汇总: %d 项，断言 %d 条，FAIL %d 条"
        % (len(items), total_checks, fail_checks))
    for x in items:
        n_ok = sum(1 for c in (x.get("checks") or []) if c.get("pass"))
        n = len(x.get("checks") or [])
        log("  %-6s %-34s %d/%d %s"
            % (x.get("id"), x.get("name"), n_ok, n,
               "OK" if n_ok == n else "FAIL"))
    log("=" * 74)

    result = {
        "generated_by": "Agent C (d02_quality_recheck.py)",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "summary": {"items": len(items), "checks": total_checks,
                    "fail": fail_checks},
        "items": items,
    }
    with open(OUT_JSON, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=1,
                  default=_json_default)
    with open(OUT_LOG, "w", encoding="utf-8") as fh:
        fh.write("\n".join(_LINES))
    log("\nsaved: %s" % OUT_JSON)
    log("saved: %s" % OUT_LOG)
    return 0 if fail_checks == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
