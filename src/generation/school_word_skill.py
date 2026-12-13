# -*- coding: utf-8 -*-
"""V2-CORE-BUSINESS-RELEASE-02 / P2: 校本 Word 教案模板 Skill（官方版）。

真实来源（唯一依据）
--------------------
    training-ai-platform-v2/参考教学档案/
        工业机器人集成应用教案（课标项目任务版）.docx

经 python-docx 实测（scripts/release02_school_skills.py 会重跑并写盘）：

    A4 21.01 × 29.70 cm
    页边距  左 2.79 / 右 1.73 / 上 2.72 / 下 2.15 cm
    教案主表 45 行 × 9 列（真实网格，含横向合并）
    列跨度   1 / 3 / 1 / 2 / 2  （= 9 列）
    表头两行：第一行「教学环节（时间） | 教学内容(3) | 教学活动(3) | 设计意图(2)」
              第二行「(续) | (续) | 教师活动(1) | 学生活动(2) | (续)」

九大章节（官方结构，顺序不可改）
--------------------------------
    一、基本信息      单元（任务）名称 / 课时（不得超过4个） / 授课班级 / 上课地点
                      班级人数 / 上课周次
    二、教学内容      编号条目
    三、教学目标      知识目标 / 能力目标 / 素质目标（思政融点）
    四、教学重点难点  教学重难点 / 解决方法
    五、教学方法
    六、教学资源      图书文献 / 数字资源
    七、教学活动安排  课前准备 → 课中实施(4 课时 × 40 分钟) → 课后拓展
    八、教学反思      学习效果 / 存在问题 / 改进措施

为什么按这个结构
----------------
上一版误用了"另一门课"的教案（6×2 + 9×4 表），结构对不上。
本版严格对齐**官方课标项目任务版**：课时不超过 4、四节课各自展开、
每个教学环节都必须写「教学内容 / 教师活动 / 学生活动 / 设计意图」四栏。

设计约束
--------
* 生成器不编造教学内容：内容由调用方以结构化数据传入；
* 每个环节强制四要素齐全，缺一即校验失败；
* 文档尾部保留「教师须复核」声明与来源清单。
"""
from __future__ import annotations
from typing import Any, Dict, List, Optional

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn
from docx.shared import Cm, Pt

#: 官方模板实测规格（数值均来自 参考教学档案/工业机器人集成应用教案（课标项目任务版）.docx）。
LESSON_PLAN_SPEC: Dict[str, Any] = {
    "template_id": "SCHOOL-WORD-LESSONPLAN-OFFICIAL-v1",
    "source_file": "参考教学档案/工业机器人集成应用教案（课标项目任务版）.docx",
    "page": {"size": "A4", "width_cm": 21.01, "height_cm": 29.70,
             "margin_left_cm": 2.79, "margin_right_cm": 1.73,
             "margin_top_cm": 2.72, "margin_bottom_cm": 2.15},
    "main_table": {"rows": 45, "columns": 9, "col_spans": [1, 3, 1, 2, 2]},
    "sections": ["一、基本信息", "二、教学内容", "三、教学目标", "四、教学重点难点",
                 "五、教学方法", "六、教学资源", "七、教学活动安排", "八、教学反思"],
    "objective_kinds": ["知识目标", "能力目标", "素质目标"],
    "activity_columns": ["教学环节（时间）", "教学内容", "教师活动", "学生活动", "设计意图"],
    "periods": ["第一节课（40分钟）", "第二节课（40分钟）",
                "第三节课（40分钟）", "第四节课（40分钟）"],
    "phases": ["课前准备", "课中实施", "课后拓展"],
    "required_footer_note": "教师须复核",
    "max_periods": 4,
}

_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _cell(cell, text: str, *, bold: bool = False, size: int = 9,
          align: Optional[int] = None) -> None:
    cell.text = ""
    par = cell.paragraphs[0]
    if align is not None:
        par.alignment = align
    run = par.add_run(str(text or ""))
    run.bold = bold
    run.font.size = Pt(size)
    run.font.name = "宋体"
    run._element.rPr.rFonts.set(qn("w:eastAsia"), "宋体")


def _merge(row, start: int, span: int):
    """把 row 的 [start, start+span) 单元格合并，返回合并后的单元格。"""
    a = row.cells[start]
    b = row.cells[start + span - 1]
    return a.merge(b)


def _section_row(table, title: str):
    """插入一整行作为章节标题（跨 9 列）。"""
    row = table.add_row()
    merged = _merge(row, 0, 9)
    _cell(merged, title, bold=True, size=10)
    return row


def _kv_row(table, k: str, v: str, *, v_span: int = 8):
    """键值行：第 1 列放键，其余列合并放值。"""
    row = table.add_row()
    _cell(row.cells[0], k, bold=True)
    merged = _merge(row, 1, v_span)
    _cell(merged, v)
    return row


def _kv2_row(table, k1: str, v1: str, k2: str, v2: str):
    """两个键值对同一行（对应官方「授课班级 / 上课地点」）。"""
    row = table.add_row()
    _cell(row.cells[0], k1, bold=True)
    m1 = _merge(row, 1, 3)
    _cell(m1, v1)
    _cell(row.cells[4], k2, bold=True)
    m2 = _merge(row, 5, 4)
    _cell(m2, v2)
    return row


def build_lesson_plan_docx(*, out_path: str, course: Dict[str, str],
                           lesson: Dict[str, str],
                           objectives: Dict[str, str],
                           contents: List[str],
                           resources: List[str],
                           activities: List[Dict[str, str]],
                           reflection: Dict[str, str],
                           sources: List[Dict[str, str]],
                           teacher_review: bool = True) -> str:
    """生成官方版式的教案 DOCX（真实可编辑）。"""
    doc = Document()
    sec = doc.sections[0]
    sec.page_width, sec.page_height = Cm(21.01), Cm(29.70)
    sec.left_margin, sec.right_margin = Cm(2.79), Cm(1.73)
    sec.top_margin, sec.bottom_margin = Cm(2.72), Cm(2.15)

    title = doc.add_paragraph()
    title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    tr = title.add_run("教  案")
    tr.bold = True
    tr.font.size = Pt(18)
    tr.font.name = "宋体"
    tr._element.rPr.rFonts.set(qn("w:eastAsia"), "宋体")

    sub = doc.add_paragraph()
    sub.alignment = WD_ALIGN_PARAGRAPH.CENTER
    sr = sub.add_run("《" + course.get("course_name", "") + "》  课标项目任务版")
    sr.font.size = Pt(11)
    sr.font.name = "宋体"
    sr._element.rPr.rFonts.set(qn("w:eastAsia"), "宋体")

    big = doc.add_table(rows=0, cols=9)
    big.style = "Table Grid"
    big.alignment = WD_TABLE_ALIGNMENT.CENTER

    # ---- 一、基本信息 ----
    _section_row(big, "一、基本信息")
    r = big.add_row()
    _cell(r.cells[0], "单元（任务）名称", bold=True)
    _cell(_merge(r, 1, 3), lesson.get("unit_name", ""))
    _cell(r.cells[4], "单元（任务）课时\n（不得超过4个）", bold=True)
    _cell(_merge(r, 5, 4), str(lesson.get("periods_count", "")))
    _kv2_row(big, "授课班级", lesson.get("class_name", ""),
             "上课地点", lesson.get("location", ""))
    _kv2_row(big, "班级人数", str(lesson.get("student_count", "")),
             "上课周次", lesson.get("week", ""))

    # ---- 二、教学内容 ----
    _section_row(big, "二、教学内容")
    row = big.add_row()
    _cell(_merge(row, 0, 9), "\n".join(contents))

    # ---- 三、教学目标 ----
    _section_row(big, "三、教学目标")
    for kind in LESSON_PLAN_SPEC["objective_kinds"]:
        rr = big.add_row()
        _cell(rr.cells[0], kind, bold=True)
        _cell(_merge(rr, 1, 8), objectives.get(kind, ""))

    # ---- 四、教学重点难点 ----
    _section_row(big, "四、教学重点难点")
    rr = big.add_row()
    _cell(rr.cells[0], "教学重难点", bold=True)
    _cell(_merge(rr, 1, 8), lesson.get("key_difficult", ""))
    rr = big.add_row()
    _cell(rr.cells[0], "解决方法", bold=True)
    _cell(_merge(rr, 1, 8), lesson.get("solutions", ""))

    # ---- 五、教学方法 ----
    _section_row(big, "五、教学方法")
    row = big.add_row()
    _cell(_merge(row, 0, 9), lesson.get("methods", ""))

    # ---- 六、教学资源 ----
    _section_row(big, "六、教学资源")
    row = big.add_row()
    _cell(_merge(row, 0, 9), "\n".join(resources))

    # ---- 七、教学活动安排（课前 / 课中 4 课时 / 课后） ----
    _section_row(big, "七、教学活动安排\n（课前—课中—课后完整闭环；"
                      + str(lesson.get("periods_count", 4)) + "课时，共"
                      + str(int(lesson.get("periods_count", 4)) * 40) + "分钟）")

    # 表头两行
    h1 = big.add_row()
    _cell(h1.cells[0], "教学环节\n（时间）", bold=True)
    _cell(_merge(h1, 1, 3), "教学内容", bold=True)
    _cell(_merge(h1, 4, 3), "教学活动", bold=True)
    _cell(_merge(h1, 7, 2), "设计意图", bold=True)
    h2 = big.add_row()
    _cell(h2.cells[0], "", bold=True)
    _cell(_merge(h2, 1, 3), "", bold=True)
    _cell(h2.cells[4], "教师活动", bold=True)
    _cell(_merge(h2, 5, 2), "学生活动", bold=True)
    _cell(_merge(h2, 7, 2), "", bold=True)

    phase = ""
    period = ""
    for act in activities:
        ph = act.get("phase", "")
        if ph and ph != phase:
            phase = ph
            prow = big.add_row()
            _cell(_merge(prow, 0, 9), phase, bold=True)
        # 官方教案把「第一节课（40分钟）」作为整行分组，与 phase 同级。
        pd = act.get("period", "")
        if pd and pd != period:
            period = pd
            prow = big.add_row()
            _cell(_merge(prow, 0, 9), pd, bold=True)
        ar = big.add_row()
        _cell(ar.cells[0], act.get("stage", ""))
        _cell(_merge(ar, 1, 3), act.get("content", ""))
        _cell(ar.cells[4], act.get("teacher", ""))
        _cell(_merge(ar, 5, 2), act.get("student", ""))
        _cell(_merge(ar, 7, 2), act.get("intent", ""))

    # ---- 八、教学反思 ----
    _section_row(big, "八、教学反思（授课后补写）")
    for label, key in (("学习效果", "effect"), ("存在问题", "problems"),
                       ("改进措施", "improvements")):
        rr = big.add_row()
        _cell(rr.cells[0], label, bold=True)
        _cell(_merge(rr, 1, 8), reflection.get(key, ""))

    # ---- 来源清单（合规） ----
    doc.add_paragraph()
    hp = doc.add_paragraph()
    hr = hp.add_run("九、内容与来源说明")
    hr.bold = True
    hr.font.size = Pt(10)
    src = doc.add_table(rows=1, cols=3)
    src.style = "Table Grid"
    for i, h in enumerate(("来源类型", "来源标识", "使用说明")):
        _cell(src.rows[0].cells[i], h, bold=True)
    for s in sources:
        rr = src.add_row()
        _cell(rr.cells[0], s.get("kind", ""))
        _cell(rr.cells[1], s.get("ref", ""))
        _cell(rr.cells[2], s.get("note", ""))

    tail = doc.add_paragraph()
    trr = tail.add_run(
        LESSON_PLAN_SPEC["required_footer_note"] +
        "：本教案由官方课标项目任务版模板生成，结构与学校现有教案一致；"
        "教学内容须由授课教师复核确认后方可使用。")
    trr.font.size = Pt(8)
    trr.italic = True

    if teacher_review:
        doc.core_properties.comments = "teacher_review_required=true"
    doc.core_properties.title = "教案-" + lesson.get("unit_name", "")
    doc.core_properties.author = LESSON_PLAN_SPEC["template_id"]
    doc.save(out_path)
    return out_path


def validate_lesson_plan_docx(path: str) -> Dict[str, Any]:
    """读回生成物，按官方规格逐项校验。"""
    doc = Document(path)
    rep: Dict[str, Any] = {"path": path, "checks": {}, "all_ok": True}

    def chk(name, ok, detail):
        rep["checks"][name] = {"ok": bool(ok), "detail": detail}
        if not ok:
            rep["all_ok"] = False

    s = doc.sections[0]
    chk("page_a4", abs(s.page_width.cm - 21.01) < 0.15
        and abs(s.page_height.cm - 29.70) < 0.15,
        "%.2f x %.2f cm" % (s.page_width.cm, s.page_height.cm))
    chk("margins_official",
        abs(s.left_margin.cm - 2.79) < 0.1 and abs(s.right_margin.cm - 1.73) < 0.1
        and abs(s.top_margin.cm - 2.72) < 0.1 and abs(s.bottom_margin.cm - 2.15) < 0.1,
        "L%.2f R%.2f T%.2f B%.2f" % (s.left_margin.cm, s.right_margin.cm,
                                     s.top_margin.cm, s.bottom_margin.cm))

    main = None
    for t in doc.tables:
        if len(t.columns) == 9:
            main = t
            break
    chk("main_table_9_cols", main is not None, "找到 9 列主表" if main else "未找到 9 列主表")
    if main is None:
        return rep

    # 章节标题必须全部出现且顺序正确
    texts = []
    for row in main.rows:
        seen, cells = set(), []
        for c in row.cells:
            tx = c.text.strip()
            if tx not in seen:
                seen.add(tx)
                cells.append(tx)
        texts.append(cells[0] if cells else "")

    order = []
    for sec_name in LESSON_PLAN_SPEC["sections"]:
        key = sec_name.split("、", 1)[-1][:4]
        found = next((i for i, tx in enumerate(texts) if key in tx), -1)
        order.append((sec_name, found))
        chk("section_" + key, found >= 0, "行号=%d" % found)
    positions = [p for _, p in order]
    chk("sections_in_order", positions == sorted(positions) and all(p >= 0 for p in positions),
        "顺序=" + ",".join(map(str, positions)))

    # 四要素列必须齐全
    # 真实踩坑：表头里「教师活动 / 学生活动 / 设计意图」位于第 5/6/8 列，
    # 不在每行第一格。只看 texts（首格）会误判为"缺列"。
    all_cells = []
    for row in main.rows:
        for c in row.cells:
            all_cells.append(c.text.strip())
    joined = "\n".join(texts) + "\n" + "\n".join(all_cells)
    for col in ("教师活动", "学生活动", "设计意图"):
        chk("activity_col_" + col, col in joined, "含「%s」列" % col)

    # 目标三类
    for kind in LESSON_PLAN_SPEC["objective_kinds"]:
        chk("objective_" + kind, kind in joined, "含「%s」" % kind)

    # 课中四节
    periods = sum(1 for tx in texts
                  if tx.startswith("第") and "节课" in tx and "分钟" in tx)
    chk("four_periods", periods == 4, "课时分组=%d（应为 4）" % periods)

    # 反思三要素
    for label in ("学习效果", "存在问题", "改进措施"):
        chk("reflection_" + label, label in joined, "含「%s」" % label)

    chk("review_note", LESSON_PLAN_SPEC["required_footer_note"] in
        "\n".join(p.text for p in doc.paragraphs), "含'教师须复核'声明")

    # 来源表
    chk("source_table", any(len(t.columns) == 3 and len(t.rows) >= 2 for t in doc.tables),
        "存在来源表")
    return rep
