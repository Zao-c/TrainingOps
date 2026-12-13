# -*- coding: utf-8 -*-
"""T1-C：结构化赛规巡检与错题归因引擎（确定性，离线可用）。

定位
----
一个**纯函数式**的评分核算器：吃「外置 rubric(JSON) + 学生提交记录」，吐
结构化巡检报告（逐项判定 / 扣分明细 / 总分 / 错题归因 / 改进建议）。
不写库、不起事务、不调 LLM，因此同一份输入永远得到同一份报告——这是能进
自动化回归与赛后申诉复核的前提。

为什么规则全放 JSON（策略与执行解耦）
-----------------------------------
红线要求「引擎里不硬编码任何扣分点」。真实赛规每年改版、各赛项细则不同，
把阈值写死在 if 分支里，改细则就等于改代码+重新回归，而且没法拿给命题专家审。
本引擎只认六个**检查原语**（见 RULES），细则把「检查项 → 原语 + 参数」声明在
assets/competition/scoring_rubric.json 里。新增一个扣分点=改 JSON，不动 Python。
备选方案被拒绝：(a) 把细则写成 Python 常量——等于硬编码；(b) 用 eval/规则
表达式执行 JSON 里的谓词串——离线细则文件一旦被篡改就是任意代码执行，赛规
文件恰恰是要发给外部裁判的，不能给执行权。

缺证据为什么不给分（MISSING_EVIDENCE）
-------------------------------------
「没提交证据」和「提交了但合规」是两件事。若把缺证据判成 PASS，学生只要交
空表就能拿满分，巡检报告立刻失去意义；反过来判成 DEDUCT 也不对——那是把
「未取证」和「确实做错」混为一谈，扣分会失真。因此单列 MISSING_EVIDENCE：
该分**不计入已确认得分**，并在报告里明确「可确认上限」。

LLM 兜底说明
-----------
任务允许「辅以 LLM 归类」，但本机断网、且评测要求可重复，所以本模块**不做**
任何 LLM 调用：归因完全由 rubric 的 common_causes / reference 字段确定性产出。
将来若要加分项语义归类，应在上层另写可降级的旁路，绝不能让它成为打分的
必要条件（否则离线环境直接不可用）。

授权
----
跨班一律 ContractError(FAIL_AUTHZ)，复用 src.business.service.require_class，
不另起一套权限判断。请求里出现 IDENTITY_FIELDS（含嵌套位置）直接 FAIL_SCHEMA。
"""
from __future__ import annotations

import json
import os
from typing import Any, Callable, Dict, List, Optional, Tuple

from src.business.service import require_class
from src.contracts import IDENTITY_FIELDS, ContractError, FailCode, TrustedContext

#: 仓库根：与 src/rag/library_service.py 同口径，保证从任意 cwd 启动都能找到细则。
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEFAULT_RUBRIC_PATH = os.path.join(REPO_ROOT, "assets", "competition", "scoring_rubric.json")

STATUS_PASS = "PASS"
STATUS_DEDUCT = "DEDUCT"
STATUS_MISSING = "MISSING_EVIDENCE"

#: 提交记录允许的顶层字段白名单。未知字段一律报错而不是忽略：
#: 学生把 "params" 写成 "param" 时，若静默忽略，报告会退化成"全项缺证据"，
#: 看起来像"没交作业"而不是"字段拼错"，排障成本极高。
SUBMISSION_FIELDS = frozenset({
    "grade_id", "class_id", "task_version_id",
    "operation_log", "params", "checklist",
})

#: 三类取证来源。缺任何一个来源都不算错，只是依赖它的检查项会 MISSING。
SOURCE_KEYS = {"operation_log": "operation_log", "params": "params", "checklist": "checklist"}


class _Missing(object):
    """哨兵：区分「字段不存在」与「字段存在但值为 None/False」。

    这是 MISSING_EVIDENCE 与 DEDUCT 的唯一分界线，因此不能复用 None——
    学生完全可能显式提交 checklist.safety_guard_confirmed = null 表示
    "我确认不了"，那应该判缺证据而不是判错。
    """

    def __repr__(self) -> str:
        return "<MISSING>"


MISSING = _Missing()


# ---------------------------------------------------------------------------
# 检查原语：只做"对一个已取到的证据值做确定性判定"，不含任何具体赛规数值。
# 每个原语返回 (是否通过, 观测明细)。观测明细会进报告，方便学生和教师复盘。
# ---------------------------------------------------------------------------
def _as_number(value: Any) -> Optional[float]:
    """把证据值转成数字；bool 必须挡掉。

    因为 Python 里 True == 1，若不挡，`speed_ratio: true` 会被当成 1 倍速
    通过 5%~30% 的区间检查——这是真实会发生的脏数据，必须显式排除。
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip().rstrip("%"))
        except ValueError:
            return None
    return None


def _seq_text(value: Any) -> str:
    """把"顺序"类证据归一成可比字符串：列表按顺序拼接，字符串去空白。

    这样细则可以声明 expected="主控_伺服_气源"，学生交数组或交下划线串都算对，
    不用在细则里为两种格式各写一个扣分点。
    """
    if isinstance(value, (list, tuple)):
        return "_".join(str(part).strip() for part in value)
    return str(value).strip().replace(" ", "")


def _rule_is_true(actual: Any, rule: Dict[str, Any]) -> Tuple[bool, Dict[str, Any]]:
    # 必须是布尔真值："已确认"不能被 "也许""大概"之类的字符串蒙混过去。
    return actual is True, {"expect": "true", "actual": actual}


def _rule_equals(actual: Any, rule: Dict[str, Any]) -> Tuple[bool, Dict[str, Any]]:
    expected = rule.get("value")
    got = _seq_text(actual)
    return got == _seq_text(expected), {"expect": _seq_text(expected), "actual": got}


def _rule_list_length_min(actual: Any, rule: Dict[str, Any]) -> Tuple[bool, Dict[str, Any]]:
    minimum = int(rule.get("min", 0))
    if isinstance(actual, bool):
        return False, {"expect": ">=%d" % minimum, "actual": actual}
    if isinstance(actual, int):  # 学生可能直接交"示教点个数"而不是点列表
        return actual >= minimum, {"expect": ">=%d" % minimum, "actual": actual}
    if isinstance(actual, (list, tuple)):
        return len(actual) >= minimum, {"expect": ">=%d" % minimum, "actual": len(actual)}
    return False, {"expect": ">=%d" % minimum, "actual": actual}


def _rule_number_range(actual: Any, rule: Dict[str, Any]) -> Tuple[bool, Dict[str, Any]]:
    low = float(rule.get("min", float("-inf")))
    high = float(rule.get("max", float("inf")))
    number = _as_number(actual)
    if number is None:
        return False, {"expect": "[%g, %g]" % (low, high), "actual": actual}
    return low <= number <= high, {"expect": "[%g, %g]" % (low, high), "actual": number}


def _rule_log_event_present(actual: Any, rule: Dict[str, Any]) -> Tuple[bool, Dict[str, Any]]:
    """操作日志里必须存在指定类型的事件。

    actual 是 operation_log 的事件表。事件可以是 {"type"/"event_type": ...} 字典，
    也可以是纯字符串——现场日志两种都常见，硬要求结构化反而会逼学生改日志格式。
    """
    want = str(rule.get("event_type") or "").strip().lower()
    # 现场日志常见两种形态：裸事件数组，或 {"events": [...]} 包裹一层。
    # 两种都接受，避免为了迁就引擎格式去改造学生已有的日志导出。
    if isinstance(actual, dict) and isinstance(actual.get("events"), (list, tuple)):
        actual = actual.get("events")
    elif isinstance(actual, dict) and actual and "event_type" not in actual and "type" not in actual:
        # 形如 {"dry_run": true} 的事件表：按 key 当作已发生的事件名。
        actual = [key for key, flag in actual.items() if flag]
    events = actual if isinstance(actual, (list, tuple)) else [actual]
    seen = []
    for event in events:
        if isinstance(event, dict):
            name = event.get("event_type") or event.get("type") or event.get("event") or ""
        else:
            name = event
        name = str(name).strip().lower()
        if name:
            seen.append(name)
        if want and name == want:
            return True, {"expect": want, "found": seen}
    return False, {"expect": want, "found": seen}


#: 原语注册表。**新增原语必须在这里显式登记**，未知 kind 会直接报错（见 _compile），
#: 不允许"默认通过"或"默认扣分"这种静默兜底——细则写错了要立刻暴露。
RULES = {
    "is_true": _rule_is_true,
    "equals": _rule_equals,
    "list_length_min": _rule_list_length_min,
    "number_range": _rule_number_range,
    "log_event_present": _rule_log_event_present,
}

#: 细则文件进程内缓存。细则随发布走只读，反复读盘没有收益；
#: 缓存键用绝对路径，测试可以把缓存清掉换一份细则。
_RUBRIC_CACHE: Dict[str, Dict[str, Any]] = {}


def load_rubric(path: Optional[str] = None) -> Dict[str, Any]:
    """读并校验细则文件；结构不合法直接抛 ContractError（细则坏了不能静默降级）。"""
    target = os.path.abspath(path or DEFAULT_RUBRIC_PATH)
    cached = _RUBRIC_CACHE.get(target)
    if cached is not None:
        return cached
    try:
        with open(target, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except OSError as exc:
        raise ContractError(FailCode.FAIL_DB, "scoring rubric unreadable: %s" % exc)
    except ValueError as exc:
        raise ContractError(FailCode.FAIL_DB, "scoring rubric is not valid JSON: %s" % exc)
    _validate_rubric(data)
    _RUBRIC_CACHE[target] = data
    return data


def clear_rubric_cache() -> None:
    """测试用：换细则前清缓存。生产路径无需调用。"""
    _RUBRIC_CACHE.clear()


def _validate_rubric(data: Any) -> None:
    """细则自检：满分与逐项分之和必须一致，检查项 ID 不得重复。

    这两条在人工改 JSON 时最容易出错（复制粘贴漏改 ID / 改分数忘记对总数），
    而且一旦出错，报告数字会"看起来正常"却算错总数，比直接报错危险得多。
    """
    if not isinstance(data, dict):
        raise ContractError(FailCode.FAIL_DB, "scoring rubric must be a JSON object")
    for key in ("rubric_id", "full_score", "modules"):
        if key not in data:
            raise ContractError(FailCode.FAIL_DB, "scoring rubric missing field: %s" % key)
    modules = data.get("modules")
    if not isinstance(modules, list) or not modules:
        raise ContractError(FailCode.FAIL_DB, "scoring rubric has no modules")
    seen_ids = set()
    total = 0
    for module in modules:
        items = module.get("items") if isinstance(module, dict) else None
        if not isinstance(items, list) or not items:
            raise ContractError(FailCode.FAIL_DB,
                                "scoring rubric module without items: %s" % (module or {}).get("module_id"))
        for item in items:
            item_id = str(item.get("item_id") or "")
            if not item_id:
                raise ContractError(FailCode.FAIL_DB, "scoring rubric item without item_id")
            if item_id in seen_ids:
                raise ContractError(FailCode.FAIL_DB, "duplicate rubric item_id: %s" % item_id)
            seen_ids.add(item_id)
            kind = (item.get("check") or {}).get("kind")
            if kind not in RULES:
                raise ContractError(FailCode.FAIL_DB,
                                    "rubric item %s uses unknown check kind: %s" % (item_id, kind))
            total += int(item.get("full_score") or 0)
    if total != int(data.get("full_score") or 0):
        raise ContractError(FailCode.FAIL_DB,
                            "rubric full_score %s != sum of items %s"
                            % (data.get("full_score"), total))


def _reject_identity(value: Any, path: str = "submission") -> None:
    """递归扫身份字段。

    只查顶层是不够的：把 user_id 塞进 params 里同样能越过"身份只能服务端注入"
    的约定，而 params 是任意的机器人参数表，正好是最容易藏东西的地方。
    """
    if isinstance(value, dict):
        for key, inner in value.items():
            if str(key) in IDENTITY_FIELDS:
                raise ContractError(
                    FailCode.FAIL_SCHEMA,
                    "identity fields are server-injected and cannot appear in a submission: %s.%s"
                    % (path, key),
                    detail={"leaked_identity_fields": [str(key)], "path": path,
                            "also": FailCode.FAIL_AUTHZ.value},
                )
            _reject_identity(inner, "%s.%s" % (path, key))
    elif isinstance(value, (list, tuple)):
        for index, inner in enumerate(value):
            _reject_identity(inner, "%s[%d]" % (path, index))


def _walk(source: Any, dotted: str) -> Any:
    """按 "a.b.c" 取证据；任一段缺失返回 MISSING（不是 None）。

    空 path 表示"整份证据就是它"，例如 operation_log 不做二次定位时，
    直接把事件表交给 log_event_present 原语。少了这个分支，所有不带 path 的
    检查项都会恒判 MISSING_EVIDENCE。
    """
    dotted = str(dotted or "").strip()
    if not dotted:
        return MISSING if source is None else source
    current = source
    for part in dotted.split("."):
        if not isinstance(current, dict) or part not in current:
            return MISSING
        current = current[part]
    return MISSING if current is None else current


class CompetitionInspector(object):
    """无状态巡检器：一个实例可反复 inspect 不同学生、不同班级。

    不持有 session_factory——本引擎不碰数据库，授权靠 ctx，数据靠入参。
    """

    def __init__(self, rubric: Optional[Dict[str, Any]] = None,
                 rubric_path: Optional[str] = None) -> None:
        self.rubric = rubric if rubric is not None else load_rubric(rubric_path)
        _validate_rubric(self.rubric)

    # ------------------------------------------------------------------
    # 对外唯一入口
    # ------------------------------------------------------------------
    def inspect(self, ctx: TrustedContext, submission: Dict[str, Any]) -> Dict[str, Any]:
        """按细则逐项确定性核查，返回结构化巡检报告（不写库、无副作用）。"""
        data = self._normalize(ctx, submission)
        items: List[Dict[str, Any]] = []
        module_reports: List[Dict[str, Any]] = []

        for module in self.rubric["modules"]:
            module_items = []
            for item in module["items"]:
                result = self._judge(item, data)
                items.append(result)
                module_items.append(result)
            module_reports.append({
                "module_id": module.get("module_id"),
                "module": module.get("module"),
                "module_full_score": int(module.get("module_full_score") or 0),
                "earned_score": sum(r["awarded_score"] for r in module_items),
                "missing_score": sum(r["unscored_score"] for r in module_items),
                "items": module_items,
            })

        scoring = self._score(items)
        return {
            "ok": True,
            "rubric_id": self.rubric.get("rubric_id"),
            "rubric_version": self.rubric.get("version"),
            "synthetic_notice": self.rubric.get("synthetic_notice"),
            "grade_id": data["grade_id"],
            "class_id": data["class_id"],
            "task_version_id": data.get("task_version_id") or "",
            "scoring": scoring,
            "modules": module_reports,
            "deductions": [i for i in items if i["status"] != STATUS_PASS],
            "attribution": self._attribution(items),
            "next_actions": self._next_actions(items),
            "llm_used": False,
        }

    # ------------------------------------------------------------------
    # 入参校验与授权
    # ------------------------------------------------------------------
    def _normalize(self, ctx: TrustedContext, submission: Any) -> Dict[str, Any]:
        if not isinstance(submission, dict):
            raise ContractError(FailCode.FAIL_SCHEMA, "submission must be a JSON object")
        _reject_identity(submission)
        unknown = sorted(set(submission) - SUBMISSION_FIELDS)
        if unknown:
            raise ContractError(
                FailCode.FAIL_SCHEMA,
                "unknown submission fields: " + ", ".join(unknown),
                detail={"allowed": sorted(SUBMISSION_FIELDS), "unknown": unknown},
            )
        grade_id = submission.get("grade_id")
        if not isinstance(grade_id, str) or not grade_id.strip():
            raise ContractError(FailCode.FAIL_SCHEMA, "grade_id is required")
        class_id = submission.get("class_id")
        if not isinstance(class_id, str) or not class_id.strip():
            raise ContractError(FailCode.FAIL_SCHEMA, "class_id is required")
        for key in SOURCE_KEYS:
            value = submission.get(key)
            if value is not None and not isinstance(value, (dict, list)):
                raise ContractError(FailCode.FAIL_SCHEMA,
                                    "%s must be an object or array" % key)
        # 跨班必须显硬拒绝：复用 business 层同一口径，不在此处另写班级判断。
        require_class(ctx, class_id)
        return submission

    # ------------------------------------------------------------------
    # 逐项判定
    # ------------------------------------------------------------------
    def _judge(self, item: Dict[str, Any], data: Dict[str, Any]) -> Dict[str, Any]:
        evidence = item.get("evidence") or {}
        source_key = evidence.get("source")
        if source_key not in SOURCE_KEYS:
            raise ContractError(FailCode.FAIL_DB,
                                "rubric item %s references unknown evidence source: %s"
                                % (item.get("item_id"), source_key))
        container = data.get(source_key)
        actual = MISSING if container is None else _walk(container, evidence.get("path") or "")
        check = dict(item.get("check") or {})
        if not check.get("event_type") and evidence.get("event_type"):
            # 事件类型声明在 evidence 上（它是"去哪儿取证"），执行时并入 check。
            check["event_type"] = evidence.get("event_type")

        common = {
            "item_id": item.get("item_id"),
            "module_id": item.get("module_id"),
            "title": item.get("title"),
            "full_score": int(item.get("full_score") or 0),
            "evidence_source": source_key,
            "evidence_path": evidence.get("path") or "",
        }

        if actual is MISSING or actual == []:
            # 空数组同样视为"没交证据"：交了个空日志表不等于做了操作。
            return self._result(common, STATUS_MISSING, None,
                                "缺少 %s 中的证据 %s" % (source_key, evidence.get("path") or "-"),
                                item)
        try:
            passed, observed = RULES[str(check["kind"])](actual, check)
        except KeyError:  # 细则在 load 阶段已校验，这里只是兜底防御性对齐
            raise ContractError(FailCode.FAIL_DB,
                                "rubric item %s uses unknown check kind: %s"
                                % (item.get("item_id"), check.get("kind")))
        except (TypeError, ValueError) as exc:
            raise ContractError(FailCode.FAIL_DB,
                                "rubric item %s check failed: %s" % (item.get("item_id"), exc))
        common["observed"] = observed
        if passed:
            return self._result(common, STATUS_PASS, observed, "", item)
        return self._result(common, STATUS_DEDUCT, observed,
                            (item.get("deduct") or {}).get("trigger") or "不符合该检查项要求",
                            item)

    @staticmethod
    def _result(common: Dict[str, Any], status: str, observed: Any, reason: str,
                item: Dict[str, Any]) -> Dict[str, Any]:
        """把判定落成分数。只有 PASS 才计入 awarded_score，这是"缺证据不给分"的落点。"""
        full = common["full_score"]
        result = dict(common)
        result.update({
            "status": status,
            "awarded_score": full if status == STATUS_PASS else 0,
            "deducted_score": full if status == STATUS_DEDUCT else 0,
            "unscored_score": full if status == STATUS_MISSING else 0,
            "reason": reason,
            "common_causes": list(item.get("common_causes") or []),
            "reference": dict(item.get("reference") or {}),
            "advice": item.get("advice") or "",
        })
        return result

    # ------------------------------------------------------------------
    # 汇总 / 归因 / 建议
    # ------------------------------------------------------------------
    def _score(self, items: List[Dict[str, Any]]) -> Dict[str, Any]:
        full = int(self.rubric.get("full_score") or 0)
        earned = sum(i["awarded_score"] for i in items)
        missing = sum(i["unscored_score"] for i in items)
        deducted = sum(i["deducted_score"] for i in items)
        obtainable = full - missing
        return {
            "full_score": full,
            # earned_score 只含"已确认合规"的分；缺证据的分不在这里。
            "earned_score": earned,
            "deducted_score": deducted,
            "missing_score": missing,
            # 可确认上限：交齐证据理论上能拿到的最高分。
            "obtainable_score": obtainable,
            # 定档口径：缺证据一律按不得分算，与赛事"未完成即无分"的直觉一致。
            "score_ratio": _ratio(earned, full),
            # 复核口径：在已交证据范围内做对了多少，用于区分"不会做"和"没交材料"。
            "confirmed_ratio": _ratio(earned, obtainable),
            "pass_count": len([i for i in items if i["status"] == STATUS_PASS]),
            "deduct_count": len([i for i in items if i["status"] == STATUS_DEDUCT]),
            "missing_count": len([i for i in items if i["status"] == STATUS_MISSING]),
            "grade": self._grade(earned, full),
        }

    def _grade(self, earned: int, full: int) -> str:
        """定档阈值来自 rubric.grade_bands，不在代码里写死 90/80/60。"""
        bands = self.rubric.get("grade_bands") or []
        ratio = _ratio(earned, full)
        for band in sorted(bands, key=lambda b: float(b.get("min_ratio") or 0), reverse=True):
            if ratio >= float(band.get("min_ratio") or 0):
                return str(band.get("grade") or "")
        return ""

    @staticmethod
    def _attribution(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """错题归因：检查项 ID + 手册/知识点出处 + 常见错因。只列非 PASS 项。"""
        out = []
        for item in items:
            if item["status"] == STATUS_PASS:
                continue
            out.append({
                "item_id": item["item_id"],
                "module_id": item["module_id"],
                "title": item["title"],
                "status": item["status"],
                "score_impact": item["deducted_score"] or item["unscored_score"],
                "reason": item["reason"],
                "common_causes": item["common_causes"],
                "reference": item["reference"],
            })
        return out

    @staticmethod
    def _next_actions(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """改进建议排序：先补证据（否则分根本算不出来），再改扣分项。

        这个顺序是有意的——学生最需要知道的是"明天就能拿回来的分"，
        措辞里带上出处，避免"多练习"这种无法执行的建议。
        """
        missing = [i for i in items if i["status"] == STATUS_MISSING]
        deducted = [i for i in items if i["status"] == STATUS_DEDUCT]
        ranked = sorted(missing, key=lambda i: i["unscored_score"], reverse=True) \
            + sorted(deducted, key=lambda i: i["deducted_score"], reverse=True)
        actions = []
        for index, item in enumerate(ranked, start=1):
            reference = item["reference"] or {}
            actions.append({
                "priority": index,
                "item_id": item["item_id"],
                "status": item["status"],
                "score_at_stake": item["unscored_score"] or item["deducted_score"],
                "action": item["advice"],
                "reference": reference,
            })
        return actions


def _ratio(numerator: int, denominator: int) -> float:
    """得分率，保留 4 位小数避免浮点噪声污染报告与断言。"""
    if not denominator:
        return 0.0
    return round(float(numerator) / float(denominator), 4)

