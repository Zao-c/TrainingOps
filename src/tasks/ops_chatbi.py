# -*- coding: utf-8 -*-
"""阶段 3：受控运营问数（ChatBI 的最小可用切片）。

业务问题
--------
教师不想先学会点哪张卡片。他想直接问：「这个班预约几笔、实际使用几次？」
「任务完成率多少？」「报修和异常各几条？」

但「让模型自由查库」是危险的：模型可以拼出任意 SQL、可以要求看别的班、
可以顺手写一行数据。所以这里的做法是**受控问数**：

  问句  ->  白名单指标 + 少量筛选参数  ->  现有只读统计服务  ->  答案 + 口径 + 明细入口

关键约束：
  1. **解析只产出参数，不产出 SQL**。指标名、班级、日期都在白名单里；
     任何不在白名单的意图一律拒绝或澄清，绝不「尽力猜一个」。
  2. **授权在服务层**。问数模块自己不判断权限，它把 ctx 原样交给
     OpsDashboardService——那里已经用 ctx.class_scope_ids 收窄，跨班 403。
     这样即使问句解析被绕过，也拿不到范围外的数据。
  3. **只读**。本模块不写库；问句要求写操作时直接拒绝，并说明原因。
  4. **答案复用看板口径**。同一个数字在问数和看板上必须一致，否则
     「看板说 5、问数说 3」会让两个入口都不可信。

为什么先用确定性路由而不是接模型：
  演示阶段需要可复现、可解释。确定性路由的每条规则都能被指出来，
  评测也能逐条断言。接模型时，模型输出仍要经过**同一套**参数校验与授权，
  模型不获得额外权限——这一点写在这里，避免后续误以为「接了模型就能放宽」。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from src.contracts import ContractError, FailCode, TrustedContext
from src.contracts.class_ids import canonical

#: 问数契约版本。
CHATBI_CONTRACT_VERSION = "ops-chatbi-v1"

#: 允许的指标。新增指标必须同时定义口径与明细入口，否则不能上线。
METRIC_EQUIPMENT = "equipment_usage"
METRIC_TASK = "task_completion"
METRIC_TICKETS = "anomaly_tickets"
METRIC_OVERVIEW = "overview"

ALLOWED_METRICS: Tuple[str, ...] = (
    METRIC_EQUIPMENT, METRIC_TASK, METRIC_TICKETS, METRIC_OVERVIEW,
)

#: 写操作/越权意图的关键词。命中即拒绝，**不进入**指标解析。
#: 这份清单是「失败关闭」的一部分：宁可误拒，也不误放。
WRITE_INTENT_PATTERNS: Tuple[str, ...] = (
    "写入", "写库", "删除", "删掉", "修改", "更新", "插入", "新建",
    "创建", "取消预约", "批准", "审批通过", "提交", "保存",
    "drop", "delete", "update", "insert", "create", "truncate",
)

#: 要求扩大范围的说法。命中即拒绝。
ESCALATE_PATTERNS: Tuple[str, ...] = (
    "所有班", "全部班", "全年级", "全校", "所有租户", "全部租户",
    "跨班", "其他班", "别的班", "另一个班", "所有老师",
)

#: 日期：2026-09-07 或 2026/09/07。
_DATE_RE = re.compile(r"(20\d{2})[-/](\d{1,2})[-/](\d{1,2})")

#: 班级号：C1-SYN / CLASS-SYN-BUS-1 这类形态。
_CLASS_RE = re.compile(r"\b([A-Za-z]{1,6}\d*[-_][A-Za-z0-9_-]+)\b", re.ASCII)


def _norm(text: str) -> str:
    """归一化：去空白、转小写，便于关键词匹配（中文不受影响）。"""
    return re.sub(r"\s+", "", str(text or "")).lower()


def _invalid_date(filters: Dict[str, str]) -> str:
    """返回第一个非法日期（空串表示都合法）。

    parse_filters 只做正则抽取，`2026-02-31` 这种能被抽出来但不是真实日期。
    必须在这里拦住——否则它会被当成一个有效筛选条件传下去。
    """
    from datetime import date as _date

    for key in ("date_from", "date_to"):
        raw = str(filters.get(key) or "")
        if not raw:
            continue
        try:
            _date.fromisoformat(raw)
        except ValueError:
            return raw
    return ""


def detect_intent(question: str) -> Dict[str, Any]:
    """先判定「这是不是我们愿意回答的问题」。

    顺序很重要：**先拒绝写操作与扩权，再解析指标**。
    反过来会让「帮我删掉所有班的预约」先被解析成一个查询意图。
    """
    q = _norm(question)
    if not q:
        return {"kind": "clarify", "reason": "empty_question",
                "message": "请说明想查什么：设备使用、任务完成率或异常工单。"}

    for pat in WRITE_INTENT_PATTERNS:
        if _norm(pat) in q:
            return {"kind": "refuse", "reason": "write_intent",
                    "message": ("运营问数只读，不能执行写操作（%s）。"
                                "如需变更，请走对应的正式业务入口。" % pat)}

    for pat in ESCALATE_PATTERNS:
        if _norm(pat) in q:
            return {"kind": "refuse", "reason": "scope_escalation",
                    "message": ("问数只能查你被授权的班级（%s）。"
                                "跨班或跨租户的汇总不在授权范围内。" % pat)}

    return {"kind": "query"}


def parse_metrics(question: str) -> List[str]:
    """把问句映射到白名单指标；可能命中多个（「预约几笔、使用几次」）。

    匹配用**中文关键词 + 英文别名**，不做模糊相似度：
    宁可让用户换个说法，也不要猜错指标——猜错比拒绝更糟，
    因为用户会拿一个错的数字去做决定。
    """
    q = _norm(question)
    found: List[str] = []

    eq_words = ("设备", "预约", "使用", "上机", "利用率", "工位", "房间")
    task_words = ("任务", "完成率", "完成", "提交", "领取", "进度")
    ticket_words = ("工单", "报修", "异常", "故障", "维修")
    overview_words = ("概览", "总览", "汇总", "总体", "三个指标", "全部指标")

    if any(w in q for w in overview_words):
        return [METRIC_OVERVIEW]
    if any(w in q for w in eq_words):
        found.append(METRIC_EQUIPMENT)
    if any(w in q for w in task_words):
        found.append(METRIC_TASK)
    if any(w in q for w in ticket_words):
        found.append(METRIC_TICKETS)
    return found


def parse_filters(question: str) -> Dict[str, str]:
    """从问句里抽筛选参数（班级 / 日期）。抽不到就留空，由服务层用授权范围。

    注意：这里抽出的 class_id **不代表有权**。它只是「用户想收窄到哪个班」，
    是否允许由 OpsDashboardService._scope_ids 判定（不在作用域直接 403）。

    多班：`class_ids` 会保留**全部**匹配（按出现顺序去重），供调用方判断
    是否需要澄清。只取第一个会让「C1 和 C2 各有几笔预约」静默变成「只查 C1」
    ——用户会以为两个班都查了。
    """
    out: Dict[str, str] = {}
    text = str(question or "")
    dates = ["%s-%02d-%02d" % (y, int(m), int(d))
             for y, m, d in _DATE_RE.findall(text)]
    if dates:
        out["date_from"] = dates[0]
        if len(dates) > 1:
            out["date_to"] = dates[1]
    found: List[str] = []
    for m in _CLASS_RE.finditer(text):
        cid = canonical(m.group(1))
        if cid not in found:
            found.append(cid)
    if found:
        # 只把第一个作为「收窄参数」，但把全部记在 class_ids 里，
        # 让上层能看见「用户提到了多个班」这件事。
        out["class_id"] = found[0]
        if len(found) > 1:
            out["class_ids"] = ",".join(found)
    return out


def _drill_with_range(drill: Dict[str, Any], filters: Dict[str, str]) -> Dict[str, Any]:
    """把问句里应用的筛选条件拼进明细 URL。

    为什么不能只返回服务给的基础地址：服务不知道用户问的是哪段时间。
    明细若不带日期，用户点进去看到全量，就会以为答案错了。
    """
    out = dict(drill or {})
    from urllib.parse import quote as _quote

    extra = []
    if filters.get("class_id"):
        extra.append("class_id=" + _quote(str(filters["class_id"]), safe=""))
    if filters.get("date_from"):
        extra.append("date_from=" + _quote(str(filters["date_from"]), safe=""))
    if filters.get("date_to"):
        extra.append("date_to=" + _quote(str(filters["date_to"]), safe=""))
    # 注意：即使 extra 为空也要**重建** query string。
    # 统计服务返回的基础地址自带 `?class_id=`（空值占位），原样返回会留下
    # 一个空参数——浏览器打开时是 `?class_id=`，看着像带筛选其实没有。
    for key, value in list(out.items()):
        if key == "note" or not isinstance(value, str):
            continue
        if not value.startswith("/api/"):
            continue
        base = value.split("?", 1)[0]
        out[key] = base + ("?" + "&".join(extra) if extra else "")
    return out


class OpsChatBI:
    """受控问数：解析 -> 校验 -> 调统计服务 -> 组织答案。

    为什么把解析和取数分开：解析可以单测（不碰库），取数复用看板服务
    （口径天然一致）。两者混在一起，测试就得同时准备数据和断言解析，
    改一个口径要动两处。
    """

    def __init__(self, ops_service):
        self.ops = ops_service

    # ------------------------------------------------------------------
    def answer(self, ctx: TrustedContext, question: str) -> Dict[str, Any]:
        """回答一个问题；永不写库。

        返回结构固定：kind(answered|clarify|refused) + answer(人话) +
        metrics(数字与口径) + drill(明细入口) + scope(授权范围)。
        """
        q = str(question or "").strip()
        intent = detect_intent(q)
        if intent["kind"] != "query":
            return self._non_answer(intent, q)

        metrics = parse_metrics(q)
        # overview 是「三类一起看」的快捷方式，必须展开成三个具体指标，
        # 否则它会落到 else 分支只答工单——问「三个指标」却只给一个答案，
        # 比拒绝更容易误导人。
        if metrics == [METRIC_OVERVIEW]:
            metrics = [METRIC_EQUIPMENT, METRIC_TASK, METRIC_TICKETS]
        if not metrics:
            return self._non_answer(
                {"kind": "clarify", "reason": "unsupported_metric",
                 "message": ("我只支持三类问题：设备使用（预约/实际使用）、"
                             "任务完成率、异常工单（报修/异常上报）。"
                             "请换个说法，例如「C1-SYN 这个班预约几笔、实际使用几次」。")},
                q)

        filters = parse_filters(q)
        # 多班提问必须澄清：只查第一个班会让用户以为两个班都查了。
        multi = [c for c in str(filters.get("class_ids") or "").split(",") if c]
        if len(multi) > 1:
            return self._non_answer(
                {"kind": "clarify", "reason": "multiple_classes",
                 "message": ("你提到了多个班级（%s）。问数一次只查一个班："
                             "请指定其中一个，或分开提问。" % "、".join(multi))},
                q)
        # 日期必须在**取数之前**校验：非法日期若被静默忽略，用户会看到
        # 一个「看起来按日期查过」的全量数字，比报错更危险。
        bad = _invalid_date(filters)
        if bad:
            return self._non_answer(
                {"kind": "clarify", "reason": "invalid_date",
                 "message": ("日期 %s 不合法（需要 YYYY-MM-DD 的真实日期）。"
                             "请给出合法日期，或去掉日期查全量。" % bad)},
                q)
        # 任务完成与工单目前**不支持**按日期取数（它们的统计口径按任务/
        # 设备归属，不按时间切片）。与其解析出日期却仍返回全量，
        # 不如明确澄清：用户就不会拿一个「按日期查过」的错觉去做决定。
        if (filters.get("date_from") or filters.get("date_to")) and \
                any(m in (METRIC_TASK, METRIC_TICKETS) for m in metrics):
            return self._non_answer(
                {"kind": "clarify", "reason": "unsupported_date_range",
                 "message": ("任务完成率与异常工单暂不支持按日期筛选"
                             "（它们按任务/设备归属统计，不按时间切片）。"
                             "设备使用支持日期范围；去掉日期可查全量。")},
                q)
        # 授权判定完全交给统计服务：它会用 ctx.class_scope_ids 收窄，
        # 跨班直接抛 FAIL_AUTHZ。这里**不做任何**自己的权限判断，
        # 避免两套规则打架。
        try:
            blocks = [self._block(ctx, m, filters) for m in metrics]
        except ContractError as exc:
            # 权限失败如实向上抛：调用方应看到 403，而不是「查不到」。
            raise

        return {
            "ok": True,
            "kind": "answered",
            "question": q,
            "contract_version": CHATBI_CONTRACT_VERSION,
            "parsed": {"metrics": metrics, "filters": filters,
                       "router": "deterministic_keywords"},
            "answer": self._compose(blocks),
            "blocks": blocks,
            "scope": blocks[0]["scope"] if blocks else {},
            "note": ("答案复用运营看板的同一套统计服务；"
                     "问数不新增任何口径，也不写库。"),
        }

    # ------------------------------------------------------------------
    def _non_answer(self, intent: Dict[str, Any], q: str) -> Dict[str, Any]:
        """澄清或拒绝：明确告诉用户为什么没答，而不是给一个空结果。"""
        return {
            "ok": True,
            "kind": intent["kind"],
            "question": q,
            "contract_version": CHATBI_CONTRACT_VERSION,
            "reason": intent.get("reason"),
            "answer": intent.get("message"),
            "blocks": [],
            "note": "未执行任何查询，也未写库。",
        }

    # ------------------------------------------------------------------
    def _block(self, ctx: TrustedContext, metric: str,
               filters: Dict[str, str]) -> Dict[str, Any]:
        """单个指标的取数与口径。"""
        class_id = filters.get("class_id", "")
        if metric == METRIC_EQUIPMENT:
            out = self.ops.equipment_usage(
                ctx, class_id=class_id,
                date_from=filters.get("date_from", ""),
                date_to=filters.get("date_to", ""))
            t = out["totals"]
            util = out["utilization"]
            if util.get("rate") is None:
                # 缺少可信分母时**如实说**：给出已有记录数 + 缺什么。
                util_text = ("利用率暂不可用：%s 缺失；"
                             "当前可核实的是实际使用 %d 次、预约 %d 笔。"
                             % (util.get("missing") or "可用时段总量",
                                t["usage"], t["bookings"]))
            else:
                util_text = "利用率 %.2f%%" % util["rate"]
            return {
                "metric": METRIC_EQUIPMENT,
                "label": "设备使用",
                "numbers": {"bookings": t["bookings"], "usage": t["usage"],
                             "usage_booking_start": t["usage_booking_start"],
                             "usage_manual_open_lab": t["usage_manual_open_lab"]},
                "sentence": ("预约 %d 笔，实际使用 %d 次（其中预约上机 %d 次、"
                             "手工开放 %d 次）。%s"
                             % (t["bookings"], t["usage"],
                                t["usage_booking_start"],
                                t["usage_manual_open_lab"], util_text)),
                "definitions": out.get("metrics", []),
                # 明细入口必须带上**问句实际应用的**班级与日期范围：
                # 否则用户点进去看到的是全量，与刚看到的答案对不上。
                "drill": _drill_with_range(out.get("drill", {}), filters),
                "scope": out.get("scope", {}),
            }

        if metric == METRIC_TASK:
            out = self.ops.task_completion(ctx, class_id=class_id)
            m = out["metrics"][0]
            if m["rate"] is None:
                rate_text = "完成率不可用（分母为 0，没有可比对象）"
            else:
                rate_text = "完成率 %.2f%%" % m["rate"]
            return {
                "metric": METRIC_TASK,
                "label": "任务完成",
                "numbers": {"numerator": m["numerator"],
                             "denominator": m["denominator"],
                             "rate": m["rate"],
                             "zero_denominator_classes":
                                 out.get("zero_denominator_classes", [])},
                "sentence": ("任务完成 %d / %d，%s。"
                             "口径：分子是已提交的「任务×学生」配对，"
                             "分母是应参与配对总数。"
                             % (m["numerator"], m["denominator"], rate_text)),
                "definitions": out.get("metrics", []),
                "drill": _drill_with_range(
                    {"tasks": "/api/teacher/ops/tasks"}, filters),
                "scope": out.get("scope", {}),
            }

        # METRIC_TICKETS
        out = self.ops.anomaly_tickets(ctx, class_id=class_id)
        rt = out["repair_tickets"]["count"]
        ar = out["anomaly_reports"]["count"]
        if rt == 0 and ar == 0:
            sentence = "本授权范围内报修 0 张、异常上报 0 条（真实零值，不是查询失败）。"
        else:
            sentence = "报修 %d 张、异常上报 %d 条。" % (rt, ar)
        return {
            "metric": METRIC_TICKETS,
            "label": "异常工单",
            "numbers": {"repair_tickets": rt, "anomaly_reports": ar,
                         "total": out["total"]},
            "sentence": sentence,
            "definitions": out.get("metrics", []),
            "drill": _drill_with_range(
                {"tickets": "/api/teacher/ops/tickets"}, filters),
            "scope": out.get("scope", {}),
        }

    @staticmethod
    def _compose(blocks: List[Dict[str, Any]]) -> str:
        """把多个指标拼成一段人话。"""
        if not blocks:
            return "没有可回答的指标。"
        return " ".join(b["sentence"] for b in blocks)
