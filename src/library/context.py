"""图片与课程上下文关联 / Bind images to the teaching context that surrounds them.

目标：教师搜到一张图时，能立刻看到「这张图在哪份课件第几页、这一页讲什么、
前后页讲什么、属于哪个章节、对应哪些知识点、原始文件在哪」。

关联规则（全部可解释）：
  * unit（页/段）级上下文的 heading：优先用标题占位符，其次用首个短文本行，
    再其次用备注首行；都没有就留空并标记 unknown——不编造标题。
  * prev/next：同一文档内的相邻单元标题，用于回答"这张图前后在讲什么"。
  * section：用常见中文课件章节词（复习/新授/实训/小结/作业/考核/安全…）
    对 heading 做前缀匹配；匹配不到沿用上一单元，仍无则 "未分章"。
  * 知识点：命中课程术语词典的短语（最长优先、不重叠），同时保留备注里的
    "要点：" 列表项，作为教师视角的知识点标注。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

SECTION_WORDS: Sequence[str] = (
    "课程导入", "导入", "复习", "回顾", "新授", "讲授", "实训", "练习", "任务",
    "小结", "总结", "作业", "考核", "评价", "安全", "拓展", "案例", "项目",
)

# 课程术语词典（从真实课件里高频出现的技术词抽取；用于知识点打标，不做语义猜测）。
TERMS: Dict[str, Sequence[str]] = {
    "ROB-OP": (
        "示教器", "点动", "上电", "急停", "安全", "I/O", "输入输出", "数字量", "模拟量",
        "坐标", "关节", "线性运动", "圆弧运动", "程序", "模块", "例行程序", "指令",
        "数据定义", "赋值", "VAR", "PERS", "CONST", "num", "bool", "string",
        "IF", "Compact IF", "ELSE", "FOR", "WHILE", "TEST", "CASE",
        "调试", "验收", "备份", "恢复", "示教", "轨迹", "速度", "负载", "工具坐标系",
        "工件坐标系", "标定", "零点", "报警", "故障", "循环", "中断",
    ),
    "ROB-OFL": (
        "离线编程", "仿真", "工作站", "机器人系统", "导轨", "工具", "工件", "建模",
        "布局", "坐标系", "示教目标点", "运动指令", "同步", "后置处理", "RAPID",
        "RobotStudio", "路径", "碰撞", "节拍", "离线调试", "信号", "事件",
    ),
    "ELEC": (
        "电路", "电阻", "电容", "电感", "二极管", "三极管", "晶体管", "稳压",
        "整流", "放大", "运放", "反馈", "滤波", "电源", "变压器", "交流", "直流",
        "欧姆定律", "基尔霍夫", "节点", "回路", "万用表", "示波器", "焊接", "测量",
        "数字电路", "逻辑门", "触发器", "时序", "组合逻辑", "真值表", "卡诺图",
        "单片机", "传感器", "PCB", "安全用电",
    ),
    "PLAN-918": (
        "教学计划", "教案", "课时", "学期", "周次", "考核", "课程目标", "教学方法",
        "学情分析", "课程标准", "人才培养方案", "实训安排", "评价方式",
    ),
    "RAG-V1": (
        "检索", "语料", "向量", "知识库", "问答", "助教", "索引", "分块",
    ),
}

_SECTION_RE = re.compile(r"^\s*[0-9一二三四五六七八九十]*[、.．)]?\s*(" + "|".join(SECTION_WORDS) + ")")
_POINTS_RE = re.compile(r"要点[:：]\s*(.+)")


@dataclass
class ContextRecord:
    context_id: str
    doc_id: str
    unit_index: int
    unit_kind: str
    heading: str = ""
    body_text: str = ""
    notes_text: str = ""
    prev_heading: str = ""
    next_heading: str = ""
    section: str = "未分章"
    knowledge_points: List[str] = field(default_factory=list)

    def char_count(self) -> int:
        return len(self.heading) + len(self.body_text) + len(self.notes_text)


def guess_heading(text_items: Sequence[str], notes: str = "", explicit_title: str = "") -> str:
    if explicit_title and explicit_title.strip():
        return explicit_title.strip()[:120]
    for t in text_items:
        line = (t or "").strip().split("\n")[0].strip()
        if 2 <= len(line) <= 40:
            return line[:120]
    if notes:
        first = notes.strip().split("\n")[0].strip()
        if 2 <= len(first) <= 40:
            return first[:120]
    return ""


def guess_section(heading: str, fallback: str = "未分章") -> str:
    m = _SECTION_RE.match(heading or "")
    if m:
        return m.group(1)
    for w in SECTION_WORDS:
        if w in (heading or ""):
            return w
    return fallback


def extract_points(notes: str) -> List[str]:
    """从讲稿备注里的『要点：①…②…③…』抽取教师视角知识点。"""
    out: List[str] = []
    for m in _POINTS_RE.finditer(notes or ""):
        chunk = m.group(1)
        parts = re.split(r"[①②③④⑤⑥⑦⑧⑨⑩]|\d[.、)]|\s{2,}", chunk)
        for p in parts:
            p = p.strip(" ，,、;；")
            if 2 <= len(p) <= 30:
                out.append(p)
    return out[:8]


def match_terms(text: str, course_code: str, limit: int = 8) -> List[str]:
    """最长优先、不重叠地匹配课程术语。"""
    vocab = sorted(set(TERMS.get(course_code, ())), key=len, reverse=True)
    lowered = (text or "").lower()
    found: List[str] = []
    used: List[Tuple[int, int]] = []
    for term in vocab:
        start = 0
        needle = term.lower()
        while True:
            i = lowered.find(needle, start)
            if i < 0:
                break
            j = i + len(needle)
            if all(j <= a or i >= b for a, b in used):
                found.append(term)
                used.append((i, j))
                if len(found) >= limit:
                    return found
            start = j
    return found


def build_contexts(doc_id: str, *, course_code: str, units: Sequence[Dict[str, str]],
                   unit_kind: str = "slide") -> List[ContextRecord]:
    """units: 每项 {heading, body_text, notes_text}，已按文档顺序排列。

    纯渲染页（正文为空、只有整页图）不编造标题：heading 留空，section 记为
    "整页图（待视觉标注）"，这样教师一眼能看出该页内容来自图片而非文字。
    """
    headings = [guess_heading([u.get("body_text", "")], u.get("notes_text", ""), u.get("heading", "")) for u in units]
    out: List[ContextRecord] = []
    section = "未分章"
    for i, u in enumerate(units):
        heading = headings[i]
        rendered_only = bool(u.get("rendered_only")) and not heading
        if rendered_only:
            section = "整页图（待视觉标注）"
        else:
            section = guess_section(heading, section)
        points: List[str] = []
        for p in extract_points(u.get("notes_text", "")):
            if p not in points:
                points.append(p)
        for t in match_terms(heading + "\n" + u.get("body_text", ""), course_code):
            if t not in points:
                points.append(t)
        out.append(ContextRecord(
            context_id="%s#%04d" % (doc_id, i),
            doc_id=doc_id,
            unit_index=i,
            unit_kind=unit_kind,
            heading=heading,
            body_text=u.get("body_text", ""),
            notes_text=u.get("notes_text", ""),
            prev_heading=headings[i - 1] if i > 0 else "",
            next_heading=headings[i + 1] if i + 1 < len(headings) else "",
            section=section,
            knowledge_points=points[:12],
        ))
    return out
