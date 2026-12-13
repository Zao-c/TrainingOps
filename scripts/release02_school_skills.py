# -*- coding: utf-8 -*-
"""按**官方参考教学档案**生成并校验校本 PPTX / DOCX。

唯一依据：training-ai-platform-v2/参考教学档案/
  * 工业机器人集成应用教案（课标项目任务版）.docx
  * 工业机器人集成应用授课计划表（课标项目任务版）.docx
  * 2024级工业机器人技术专业《工业机器人集成应用》课程标准.docx
  * 第2周_上课课件.pptx（版式与讲稿体例）
"""
import json, os, sys, hashlib
sys.path.insert(0, os.path.abspath("."))
from docx import Document
from pptx import Presentation
from src.generation.school_word_skill import (
    build_lesson_plan_docx, validate_lesson_plan_docx, LESSON_PLAN_SPEC)
from src.generation.school_ppt_skill import (
    build_ppt_deck, validate_ppt_deck, PPT_SPEC)

REF = os.path.join("参考教学档案")
OUT = os.path.join("reports", "core_business", "release02_school_assets")
os.makedirs(OUT, exist_ok=True)

# ---------- 0. 先复核官方模板规格（防止 spec 与实际漂移）----------
ref_lesson = os.path.join(REF, "工业机器人集成应用教案（课标项目任务版）.docx")
d = Document(ref_lesson)
sec = d.sections[0]
main = next((t for t in d.tables if len(t.columns) == 9), None)
ref_ppt = Presentation(os.path.join(REF, "第2周_上课课件.pptx"))
ref_facts = {
    "lesson_docx": {
        "file": os.path.basename(ref_lesson),
        "page_cm": [round(sec.page_width.cm, 2), round(sec.page_height.cm, 2)],
        "margins_cm": [round(sec.left_margin.cm, 2), round(sec.right_margin.cm, 2),
                       round(sec.top_margin.cm, 2), round(sec.bottom_margin.cm, 2)],
        "tables": len(d.tables),
        "main_table": ("%dx%d" % (len(main.rows), len(main.columns))) if main else None,
    },
    "courseware_pptx": {
        "file": "第2周_上课课件.pptx",
        "slides": len(ref_ppt.slides),
        "size_in": [round(ref_ppt.slide_width / 914400, 3),
                    round(ref_ppt.slide_height / 914400, 3)],
    },
}
print("REF FACTS:", json.dumps(ref_facts, ensure_ascii=False))

# ---------- 1. 课程内容（来自官方课标 table2 第一条任务）----------
COURSE = {
    "course_name": "工业机器人集成应用",
    "course_code": "ZYHX0203007",
    "major": "工业机器人技术（专业代码：460305）",
    "class_name": "24工业机器人（2）班",
    "student_count": "40",
    "location": "JD-B01-2",
}

LESSON = {
    "unit_name": "编制工作站集成方案并完成设备选型",
    "periods_count": "4",
    "class_name": "24工业机器人（2）班",
    "location": "JD-B01-2",
    "student_count": "40",
    "week": "第一周",
    "key_difficult": (
        "重点：工业机器人集成系统的概念、应用领域和核心优势；"
        "典型行业场景的需求识别与系统边界判断。\n"
        "难点：把行业需求准确转化为可实施的技术指标，并判断系统边界。"),
    "solutions": (
        "1.使用结构图、流程图、对比表和企业案例，将抽象知识转化为可观察的工作过程；\n"
        "2.教师分解示范需求识别步骤，学生按任务单逐项对标；\n"
        "3.设置正误对比案例，用\"为什么、怎样判断、异常怎么办\"三问推进。"),
    "methods": ("项目化教学、任务驱动法、案例教学法、理实一体化教学法、"
                "现场演示法、探究式学习、小组协作法"),
}

OBJECTIVES = {
    "知识目标": ("1.理解工业机器人集成系统的概念、应用领域和核心优势；\n"
                 "2.掌握典型行业场景的需求识别与系统边界判断方法；\n"
                 "3.了解集成项目实施流程与岗位分工。"),
    "能力目标": ("1.能结合任务资料识别、分析与本任务有关的设备、信号或工艺要素；\n"
                 "2.能按照安全与技术规范编制简要集成方案并完成设备选型；\n"
                 "3.能对照评价表自检并说明改进方向。"),
    "素质目标": ("1.培养需求导向、系统集成和工程闭环思维（科技报国）；\n"
                 "2.养成安全操作、规范记录、严谨细致和精益求精的习惯；\n"
                 "3.形成团队协作与工程表达能力。"),
}

CONTENTS = [
    "1.工业机器人集成系统的定义与行业应用场景（汽车制造、3C 电子、物流分拣等）；",
    "2.工作站工艺需求分析与系统边界确定；",
    "3.设备选型依据与关键技术参数；",
    "4.集成方案编制规范与交付物要求。",
]

RESOURCES = [
    "1.图书文献",
    "（1）《工业机器人工作站系统集成》，汪励、陈小艳主编，机械工业出版社；",
    "（2）《工业机器人集成应用技术》，祝春来、宋春胜、熊隽，哈尔滨工程大学出版社，2021.7。",
    "2.数字资源",
    "（1）超星泛雅（学习通）—— 本课程在线课程建设平台；",
    "（2）国家职业教育智慧教育平台；",
    "（3）智慧职教（www.icve.com.cn）专业教学资源库。",
    "3.实训条件：JD-B01-2 实训室，一人一机，RobotStudio 仿真软件。",
]

ACTIVITIES = [
    {"phase": "课前准备", "stage": "课前探究\n（课前）",
     "content": "1.阅读教材及任务单中\"集成系统概念与行业应用场景认知\"相关内容；\n2.观看教师发布的微课并完成课前诊断。",
     "teacher": "发布任务单、微课、案例和安全提示；在线答疑；汇总诊断结果与学生疑问；根据预习情况调整分组与任务难度。",
     "student": "自主预习、查阅资料、完成诊断；在学习平台提交疑问；组内初步分工，检查个人防护用品和学习工具。",
     "intent": "衔接前序知识，诊断学生基础，提前感知岗位任务和职业规范，为分层教学提供依据。"},
    {"phase": "课中实施", "stage": "任务导入\n（10分钟）",
     "content": "企业岗位情境：需要完成\"分析汽车制造、3C电子和物流分拣场景的集成需求\"，最终提交行业应用场景分析表。",
     "teacher": "展示企业案例、设备或故障现象，提出启发性问题；说明任务成果、评价标准和安全要求。",
     "student": "观察案例，联系前序知识回答问题；明确任务、成果、分工和安全要求。",
     "intent": "以真实岗位任务激活已有知识，明确学习目标和质量标准；融入职业责任与安全意识。"},
    {"phase": "", "period": "第一节课（40分钟）", "stage": "知识建构\n（20分钟）",
     "content": "讲解工业机器人集成系统的概念、应用领域和核心优势，梳理行业需求与集成系统功能。",
     "teacher": "运用结构图、流程图、实物和技术手册讲解；设置\"为什么、怎样判断、出现异常怎么办\"等问题。",
     "student": "听讲、记录、标注关键点；结合任务单完成概念—功能—标准对应表，回答启发性问题。",
     "intent": "形成完成任务所需的知识框架，突出重点概念、原理和工程规范。"},
    {"phase": "", "stage": "案例分析\n（10分钟）",
     "content": "分析典型案例中行业需求与集成系统功能的匹配关系和常见错误。",
     "teacher": "组织小组快速研判，追问方案依据；结合思政素材介绍我国工业机器人产业发展现状。",
     "student": "小组讨论并给出判断依据；记录案例中的规范做法、风险点和改进方向。",
     "intent": "通过对比和推理突破难点，培养系统思维、质量意识和技术自信。"},
    {"phase": "", "period": "第二节课（40分钟）", "stage": "规范示范\n（10分钟）",
     "content": "教师示范典型行业场景的需求识别与系统边界判断的关键步骤和操作规范。",
     "teacher": "按\"准备—操作—检查—记录\"顺序示范，边操作边说明工具使用、安全点、质量点和易错点。",
     "student": "观察示范，对照检查表记录步骤；复述关键操作与安全禁忌。",
     "intent": "把抽象方法转化为可模仿的规范动作，落实工匠精神和安全生产要求。"},
    {"phase": "", "stage": "引导训练\n（25分钟）",
     "content": "在教师指导下完成分析汽车制造、3C电子和物流分拣场景的集成需求的基础任务。",
     "teacher": "分发分层任务包；巡视指导，采用提问和提示纠错，不直接代替学生操作；记录共性问题。",
     "student": "按角色分工完成基础任务；使用检查表自检，记录数据、现象和问题。",
     "intent": "通过做中学、学中做形成初步技能，培养劳动习惯、规范意识和合作能力。"},
    {"phase": "", "stage": "阶段评价\n（5分钟）",
     "content": "对基础任务和行业应用场景分析表阶段成果进行快速检查。",
     "teacher": "抽查操作和记录，公布典型问题；按\"规范、准确、完整、安全\"四项给出即时反馈。",
     "student": "展示阶段成果，开展组内互检；根据反馈修正错误。",
     "intent": "及时发现偏差，防止错误累积，为后续综合训练做好准备。"},
    {"phase": "", "period": "第三节课（40分钟）", "stage": "综合训练\n（20分钟）",
     "content": "完成进阶任务：独立或小组协作完成分析三个场景的集成需求，形成完整行业应用场景分析表。",
     "teacher": "设置正常与异常两类条件，要求学生按流程实施；重点观察方案逻辑、操作规范和数据质量。",
     "student": "自主制定步骤、分工实施、记录过程；遇到问题先查手册、再组内讨论、最后请求教师支持。",
     "intent": "提升知识迁移、综合应用和自主解决问题能力，体现学生中心。"},
    {"phase": "", "stage": "问题诊断\n（10分钟）",
     "content": "诊断任务中出现的参数、接线、程序、流程或文档问题。",
     "teacher": "引导使用\"现象—原因—验证—处理—复测\"闭环分析；示范使用仪表、软件或检查清单。",
     "student": "依据证据定位问题，提出假设并验证；记录诊断过程与处理结果。",
     "intent": "突破综合难点，形成工程故障诊断和问题闭环意识。"},
    {"phase": "", "stage": "方案优化\n（10分钟）",
     "content": "依据诊断结果优化操作或方案，完善行业应用场景分析表。",
     "teacher": "提供优化提示，从安全、功能、效率、成本、可维护性等维度追问；实施分层指导。",
     "student": "比较优化前后结果，说明修改依据；对照标准完成再次自检。",
     "intent": "培养精益求精、持续改进和创新意识，提升成果质量。"},
    {"phase": "", "period": "第四节课（40分钟）", "stage": "成果展示\n（15分钟）",
     "content": "展示行业应用场景分析表及任务实施过程。",
     "teacher": "组织抽签汇报和现场演示；要求说明任务依据、关键步骤、数据结果、问题及改进。",
     "student": "小组展示、演示并答辩；其他小组记录亮点与疑问。",
     "intent": "以成果为证据检验目标达成，培养工程表达、沟通协作和责任担当。"},
    {"phase": "", "stage": "多元评价\n（10分钟）",
     "content": "依据任务评价表开展教师评价、小组互评和学生自评。",
     "teacher": "按专业技能60%（规范20、质量20、数据/文档10、问题解决10）和职业素养40%（安全等）组织评价。",
     "student": "客观自评、互评并说明证据；签字确认问题清单和改进任务。",
     "intent": "落实多主体、多维度评价，兼顾技能、素养和学习增值，形成评价闭环。"},
    {"phase": "", "stage": "总结拓展\n（15分钟）",
     "content": "归纳集成系统概念、应用领域和核心优势，以及典型场景的需求识别与系统边界判断；布置课后任务。",
     "teacher": "依据课堂证据总结重点难点，展示优秀做法与共性错误；发布课后任务，说明下次课衔接点。",
     "student": "使用思维导图整理知识与技能；完成\"我掌握了什么、仍需改进什么\"的学习反思。",
     "intent": "构建结构化知识，强化反思改进和终身学习意识，实现课内外衔接。"},
    {"phase": "课后拓展", "stage": "课后拓展\n（研学延伸）",
     "content": "1.根据评价意见修改并提交行业应用场景分析表；\n2.选择一个企业或实训室案例，分析本任务的技术要点与改进空间。",
     "teacher": "在平台发布成果模板、优秀案例和拓展资源；批改任务成果，针对共性问题录制微课；对未达标学生安排补练复测。",
     "student": "修改成果并按时提交；完成案例拓展与学习反思；根据反馈补练，准备下一任务。",
     "intent": "巩固课堂成果，促进岗位迁移、自主学习和增值发展。"},
]

REFLECTION = {
    "effect": "（授课后补写）预期：学生能准确识别工作站核心组成部件，理解各部件的功能，能描述典型工作站的结构特点。",
    "problems": "（授课后补写）预期：部分学生对各部件的协同工作逻辑理解不深入，在分析设计合理性时思路不清晰。",
    "improvements": "1.下节课开始前用 10 分钟进行知识回顾，通过简单提问强化协同逻辑认知；\n2.下一次相关任务增加结构对比练习。",
}

SOURCES = [
    {"kind": "课程标准", "ref": "2024级工业机器人技术专业《工业机器人集成应用》课程标准.docx",
     "note": "模块/项目/任务三级结构与学时分配（模块一 10 学时、模块二 38 学时）"},
    {"kind": "授课计划", "ref": "工业机器人集成应用授课计划表（课标项目任务版）.docx",
     "note": "周次、理论/实践课时安排"},
    {"kind": "教案模板", "ref": "工业机器人集成应用教案（课标项目任务版）.docx",
     "note": "九大章节结构与 9 列教学活动表（1/3/1/2/2 跨度）取自该官方模板"},
    {"kind": "课件版式", "ref": "第2周_上课课件.pptx（146 页）",
     "note": "标题框/分隔线/页码三件套版式与分级讲稿体例"},
    {"kind": "图片", "ref": "synthetic-shape://workcell-diagram",
     "note": "矢量示意图，非真实教学照片；本轮未取得授权真实图片，故不使用"},
]

DOCX_PATH = os.path.join(OUT, "校本教案_工业机器人集成应用_第一周.docx")
PPTX_PATH = os.path.join(OUT, "校本课件_工业机器人集成应用_第一周.pptx")

build_lesson_plan_docx(
    out_path=DOCX_PATH, course=COURSE, lesson=LESSON, objectives=OBJECTIVES,
    contents=CONTENTS, resources=RESOURCES, activities=ACTIVITIES,
    reflection=REFLECTION, sources=SOURCES)

SECTIONS = [
    {"title": "本次任务：编制工作站集成方案并完成设备选型",
     "bullets": ["岗位情境：承接一条产线的集成任务",
                 "交付物：行业应用场景分析表 + 设备选型说明",
                 "边界：4 课时，一人一机，按组协作"],
     "diagram": "任务闭环\n需求 → 方案 → 选型\n→ 验证 → 交付",
     "level": "A", "mins": 3, "topic": "任务导入",
     "notes": "先讲清\"要交什么\"，再讲\"怎么评\"。让学生明确本次课的终点。",
     "ask": "如果你是企业工程师，接到这条产线，第一步做什么？"},
    {"title": "什么是工业机器人集成系统",
     "bullets": ["机器人本体 + 末端 + 外围设备 + 控制系统 + 信息接口",
                 "集成 = 把标准部件组合成满足工艺的可用系统",
                 "三个关键词：工艺、节拍、可靠性"],
     "diagram": "系统构成\n本体 / 控制柜\n末端执行器\n安全围栏\n外围设备",
     "level": "A", "mins": 6, "topic": "概念建构",
     "notes": "用实物或视频建立直观印象，避免只念定义。强调\"为什么需要集成\"。",
     "ask": "为什么单买一台机器人不能直接投产？"},
    {"title": "典型行业场景与需求差异",
     "table": [["场景", "核心需求", "关键指标"],
               ["汽车制造", "高节拍、高重复精度", "CT、定位精度"],
               ["3C 电子", "小件、柔性换型", "换型时间、良率"],
               ["物流分拣", "大吞吐、连续运行", "分拣效率、可用率"]],
     "level": "A", "mins": 8, "topic": "行业认知",
     "notes": "横向对比三个场景，让学生看到\"同样是集成，指标完全不同\"。",
     "ask": "三个场景里，哪个对精度要求最高？依据是什么？"},
    {"title": "需求识别与系统边界判断",
     "bullets": ["从工艺卡/节拍要求反推能力需求",
                 "区分\"必须自研\"与\"可选标准件\"",
                 "边界不清会导致后期返工与超支"],
     "diagram": "边界判断\n工艺要求\n↓\n能力清单\n↓\n标准件 / 自研",
     "level": "B", "mins": 8, "topic": "方法讲解",
     "notes": "这是本次课的难点。用\"为什么、怎样判断、异常怎么办\"三问推进。",
     "ask": "客户只给了产量和节拍，你能推出哪些指标？"},
    {"title": "设备选型依据",
     "bullets": ["负载、臂展、重复定位精度是三条硬约束",
                 "末端工具与工件匹配优先于品牌偏好",
                 "预留 10%~20% 能力余量，避免长期满负荷"],
     "level": "B", "mins": 7, "topic": "选型方法",
     "notes": "强调选型是\"约束求解\"而非\"挑贵的\"。给出余量经验值。",
     "ask": "如果负载刚好卡在临界值，你会怎么选？"},
    {"title": "课堂任务与评价标准",
     "table": [["评价维度", "权重", "观察点"],
               ["规范", "20", "流程完整、记录规范"],
               ["质量", "20", "方案可行、参数合理"],
               ["数据/文档", "10", "分析表完整可读"],
               ["问题解决", "10", "能定位并说明改进"]],
     "level": "A", "mins": 5, "topic": "任务布置",
     "notes": "评价标准当场公布，让学生知道\"好\"的标准是什么。",
     "ask": "这四项里，哪一项最难拿满分？"},
    {"title": "小结与课后任务",
     "bullets": ["本次课：概念 → 场景 → 边界 → 选型",
                 "课后：修改并提交行业应用场景分析表",
                 "下次课：安装工作站机械部件并配置 I/O 信号"],
     "level": "A", "mins": 3, "topic": "小结",
     "notes": "小结不超过 3 分钟；课后任务与下次课入门检查挂钩。",
     "ask": "用一句话概括\"集成\"到底在解决什么问题？"},
]

build_ppt_deck(out_path=PPTX_PATH, course=COURSE, lesson=LESSON,
               sections=SECTIONS, sources=SOURCES)

ppt_rep = validate_ppt_deck(PPTX_PATH)
docx_rep = validate_lesson_plan_docx(DOCX_PATH)


def sha(p):
    return hashlib.sha256(open(p, "rb").read()).hexdigest()


summary = {
    "reference_facts": ref_facts,
    "generated": [
        {"file": PPTX_PATH, "bytes": os.path.getsize(PPTX_PATH),
         "sha256": sha(PPTX_PATH)[:16], "format": "OOXML .pptx（可编辑）"},
        {"file": DOCX_PATH, "bytes": os.path.getsize(DOCX_PATH),
         "sha256": sha(DOCX_PATH)[:16], "format": "OOXML .docx（可编辑）"},
    ],
    "ppt_validation": ppt_rep,
    "docx_validation": docx_rep,
    "ALL_PASS": bool(ppt_rep["all_ok"] and docx_rep["all_ok"]),
}
with open(os.path.join("reports", "core_business", "release02_school_skills.json"),
          "w", encoding="utf-8") as f:
    json.dump(summary, f, indent=2, ensure_ascii=False)

print("\nPPT all_ok:", ppt_rep["all_ok"], "| DOCX all_ok:", docx_rep["all_ok"])
for k, v in list(ppt_rep["checks"].items()):
    if not v["ok"]:
        print("  PPT FAIL:", k, v["detail"])
for k, v in list(docx_rep["checks"].items()):
    if not v["ok"]:
        print("  DOCX FAIL:", k, v["detail"])
print("ALL_PASS =", summary["ALL_PASS"])
