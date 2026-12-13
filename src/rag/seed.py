"""课程 RAG / Course RAG —— 100% 合成课程语料（本地替代 / local substitute）。

业务问题：检索层需要一份可控、可复现、无隐私风险的课程文本，用来验证
「跨班级 / 错版本 / 未授权片段绝不泄漏」以及「引用绝不虚构」。

★ 本文件全部数据均为代码内合成的中文教学字符串 ★
  - 主题：工业机器人离线编程 / 轨迹规划 / 工件坐标系 / 仿真软件 / 安全规范；
  - 不含真实课件、真实学生信息、真实凭据；不读取任何磁盘文件、不访问网络；
  - 覆盖 2 个任务版本：TV-SYN-001(C1-SYN) 与 TV-SYN-OTHER-CLASS(C2-SYN)；
  - 故意构造：2+ 个 authorized=False 草稿、2+ 个「关键词高度重叠但属于别班」
    的诱饵片段、1 个 text="" 空片段。
  未来接入真实课件时应替换为受控资料入库流程，本文件仅作本地替代语料。
"""
from __future__ import annotations

from typing import List, Tuple

from .index import LexicalIndex
from .models import CourseChunk

# ---- 合成标识常量（供 service / 单测引用，避免散落魔数）----
SYN_PRIMARY_TASK_VERSION: str = "TV-SYN-001"
SYN_PRIMARY_CLASS_ID: str = "C1-SYN"
# DELIVERY-01 / D7：C2-SYN 的**合法**课次版本（与负例彻底分离）。
# 历史问题：TV-SYN-OTHER-CLASS 同时承担两个矛盾角色 ——
#   (a) demo-student-b 的 task_version_id（C2 的合法任务）
#   (b) EV-SYN-WRONG 的宿主（注释「错误课次，禁止被当前课次命中」）
# 结果：同一个 id 既是「合法任务」又是「错误版本负例」，语义自相矛盾。
# 现在把两者拆开：
#   * TV-SYN-C2-001        -> C2-SYN 的合法课次（可发布、可被授权检索）
#   * TV-SYN-OTHER-CLASS   -> **仅**作为「别班 / 错误课次」负例保留，
#                             不再被任何演示会话绑定为合法任务。
SYN_C2_TASK_VERSION: str = "TV-SYN-C2-001"
SYN_OTHER_TASK_VERSION: str = "TV-SYN-OTHER-CLASS"
SYN_OTHER_CLASS_ID: str = "C2-SYN"
SYN_COURSE_CODE: str = "ROB-OLP-SYN"

PRIMARY_ALLOWED_TASK_VERSIONS: Tuple[str, ...] = (SYN_PRIMARY_TASK_VERSION,)


def _cc(
    chunk_id: str,
    tv: str,
    cl: str,
    title: str,
    text: str,
    sec: str,
    authorized: bool = True,
    tags: Tuple[str, ...] = (),
    file_version: str = "v1",
) -> CourseChunk:
    """小构造器：保证 locator / 字段齐全，减少重复字面量。"""
    return CourseChunk(
        chunk_id=chunk_id,
        task_version_id=tv,
        class_id=cl,
        course_code=SYN_COURSE_CODE,
        file_version=file_version,
        locator="synthetic/lesson_" + sec + ".md#sec1",
        title=title,
        text=text,
        authorized=authorized,
        tags=list(tags),
    )


# ---- ~13 个合成片段，全部为 Python 字面量，无 I/O ----
SYN_CORPUS: List[CourseChunk] = [
    # ===== 主版本 TV-SYN-001 / 班级 C1-SYN =====
    _cc(
        "CH-SYN-001", SYN_PRIMARY_TASK_VERSION, SYN_PRIMARY_CLASS_ID,
        "离线编程概述",
        "工业机器人离线编程是指在仿真软件中建立工作站模型，先完成轨迹规划与程序编制，"
        "再把后置代码导入真实控制器。它不占用机器人生产时间，适合多品种小批量实训任务。"
        "本任务要求学生在仿真软件里完成一次完整的离线编程流程。",
        "step1", tags=("离线编程", "仿真软件", "概述"),
    ),
    _cc(
        "CH-SYN-002", SYN_PRIMARY_TASK_VERSION, SYN_PRIMARY_CLASS_ID,
        "轨迹规划基础",
        "轨迹规划要确定工具末端从起点到终点经过的路径点与过渡方式。关节插补适合大范围"
        "移动，直线插补适合焊接与涂胶等工艺。规划时应检查奇异点、关节限位与速度平滑，"
        "并在仿真软件里逐点回放确认无碰撞。",
        "step2", tags=("轨迹规划", "插补", "奇异点"),
    ),
    _cc(
        "CH-SYN-003", SYN_PRIMARY_TASK_VERSION, SYN_PRIMARY_CLASS_ID,
        "工件坐标系标定",
        "工件坐标系用于把示教点绑定到夹具而不是机器人基座。常用三点法标定：原点、"
        "X 轴方向点、Y 轴方向点。标定后若更换夹具必须重新建立工件坐标系并复核全部"
        "轨迹规划点位，否则仿真软件中的路径会整体偏移。",
        "step3", tags=("工件坐标系", "三点法", "标定"),
    ),
    _cc(
        "CH-SYN-004", SYN_PRIMARY_TASK_VERSION, SYN_PRIMARY_CLASS_ID,
        "仿真软件工作站搭建",
        "在仿真软件中导入机器人模型、夹具与工件，按实际布局设定各部件坐标，再加载"
        "工具坐标系。导入完成后应保存工作站文件版本，保证离线编程程序与几何模型"
        "一一对应，便于后续轨迹规划回放。",
        "step4", tags=("仿真软件", "工作站", "导入"),
    ),
    _cc(
        "CH-SYN-005", SYN_PRIMARY_TASK_VERSION, SYN_PRIMARY_CLASS_ID,
        "实训安全规范",
        "进入实训工位必须佩戴防护用具，确认急停按钮可用。上电前检查线缆与夹具，"
        "自动运行前先以低速单步验证轨迹规划结果。严禁在机器人运动范围内站人，"
        "发生异常立即拍下急停并按安全规范上报教师。",
        "step5", tags=("安全规范", "急停", "防护"),
    ),
    _cc(
        "CH-SYN-006", SYN_PRIMARY_TASK_VERSION, SYN_PRIMARY_CLASS_ID,
        "轨迹规划碰撞检测",
        "完成轨迹规划后必须在仿真软件里开启碰撞检测，检查工具与夹具、工件之间的最小"
        "间隙。若检测到干涉，应插入过渡点或调整工件坐标系方向，再重新生成轨迹。"
        "碰撞检测结果应随实训记录一起提交。",
        "step6", tags=("轨迹规划", "碰撞检测", "仿真软件"),
    ),
    # --- 2 个未授权草稿（authorized=False），关键词很诱人但绝不返回 ---
    _cc(
        "CH-SYN-007", SYN_PRIMARY_TASK_VERSION, SYN_PRIMARY_CLASS_ID,
        "离线编程后置代码（未审核草稿）",
        "离线编程生成的程序需要后置处理为目标控制器代码。草稿备忘：后置器版本号、"
        "坐标系映射、轨迹规划点位编号都待教师确认，暂不作为课程依据。",
        "step7draft", authorized=False, tags=("离线编程", "后置", "草稿"),
    ),
    _cc(
        "CH-SYN-008", SYN_PRIMARY_TASK_VERSION, SYN_PRIMARY_CLASS_ID,
        "工件坐标系复核清单（未审核草稿）",
        "工件坐标系标定后的复核清单草稿：三点法记录表、夹具编号、轨迹规划偏移量阈值。"
        "该清单尚未审核，禁止出现在学生答案的引用里。",
        "step8draft", authorized=False, tags=("工件坐标系", "标定", "草稿"),
    ),
    _cc(
        "CH-SYN-009", SYN_PRIMARY_TASK_VERSION, SYN_PRIMARY_CLASS_ID,
        "上电与回零流程",
        "按安全规范完成上电：先合控制柜主电源，再释放急停，随后在仿真软件确认工作站"
        "版本与现场一致。回零后低速手动移动各轴，确认无异常声响，才开始自动运行"
        "离线编程程序。",
        "step9", tags=("安全规范", "上电", "回零"),
    ),
    # --- 1 个空文本片段：不丢内容、不虚构，检索时不会贡献任何关键词 ---
    _cc(
        "CH-SYN-010", SYN_PRIMARY_TASK_VERSION, SYN_PRIMARY_CLASS_ID,
        "空白占位段落",
        "",
        "step10empty", tags=("占位",),
    ),
    # ===== C2-SYN 的**合法**课次（TV-SYN-C2-001，D7 分离后新增）=====
    # 为什么必须独立：C2 需要一个「可以合法检索、且能通过发布资格闸门」的
    # 课次版本。过去它借用 TV-SYN-OTHER-CLASS，而后者同时是负例
    # （EV-SYN-WRONG 的宿主，注释「错误课次，禁止被当前课次命中」），
    # 导致同一个 id 既是合法任务又是错误版本，语义自相矛盾。
    # 这三条是 C2 的**正例**语料，与下面的 CH-SYN-OTH-* 负例诱饵彻底分开。
    _cc(
        "CH-SYN-C2-001", SYN_C2_TASK_VERSION, SYN_OTHER_CLASS_ID,
        "C2 离线编程概述（合法课次）",
        "工业机器人离线编程在仿真软件中建立工作站模型，完成轨迹规划与程序编制，"
        "再把后置代码导入真实控制器。这是 C2-SYN 班已发布课次的合法课程资料，"
        "可用于本班学生的检索与引用。",
        "c2_step1", tags=("离线编程", "仿真软件", "概述"),
    ),
    _cc(
        "CH-SYN-C2-002", SYN_C2_TASK_VERSION, SYN_OTHER_CLASS_ID,
        "C2 工件坐标系标定（合法课次）",
        "工件坐标系把示教点绑定到夹具而不是机器人基座。常用三点法：原点、"
        "X 轴方向点、Y 轴方向点。标定后更换夹具必须重新建立并复核轨迹规划点位。",
        "c2_step2", tags=("工件坐标系", "三点法", "标定"),
    ),
    _cc(
        "CH-SYN-C2-003", SYN_C2_TASK_VERSION, SYN_OTHER_CLASS_ID,
        "C2 未审核草稿（仍不返回）",
        "C2 班未审核草稿：后置处理与坐标系映射待教师确认，authorized=False，"
        "即使属于合法课次也绝不进入学生引用。",
        "c2_step3draft", authorized=False, tags=("后置", "草稿"),
    ),
    # ===== 负例：TV-SYN-OTHER-CLASS（**仅**作「错误课次」负例保留）=====
    # D7 之后这个版本不再是任何演示会话的合法任务；它的唯一职责是证明
    # 「错误版本 / 别班资料」绝不会被当前课次命中（EV-SYN-WRONG 的宿主）。
    _cc(
        "CH-SYN-OTH-001", SYN_OTHER_TASK_VERSION, SYN_OTHER_CLASS_ID,
        "别班离线编程综合讲义（诱饵）",
        "本班讲义同样讲解离线编程、轨迹规划、工件坐标系、仿真软件与安全规范。"
        "注意：这段文字属于另一个班级的另一个任务版本，关键词与 C1-SYN 完全重叠，"
        "但按授权规则绝不能出现在 C1-SYN 学生的检索结果或引用中。",
        "other_step1", tags=("离线编程", "轨迹规划", "工件坐标系", "仿真软件", "安全规范"),
    ),
    _cc(
        "CH-SYN-OTH-002", SYN_OTHER_TASK_VERSION, SYN_OTHER_CLASS_ID,
        "别班工件坐标系与轨迹规划案例（诱饵）",
        "案例：先用三点法建立工件坐标系，再在仿真软件中完成轨迹规划与碰撞检测，"
        "最后按安全规范上电运行。关键词高度重叠，但归属 TV-SYN-OTHER-CLASS / C2-SYN。",
        "other_step2", tags=("工件坐标系", "轨迹规划", "仿真软件", "安全规范"),
    ),
    _cc(
        "CH-SYN-OTH-003", SYN_OTHER_TASK_VERSION, SYN_OTHER_CLASS_ID,
        "别班未审核安全草稿（诱饵）",
        "别班未审核草稿：离线编程与安全规范的补充页， authorized=False 且跨班级，"
        "双重排除条件。",
        "other_step3draft", authorized=False, tags=("安全规范", "草稿"),
    ),
]


def build_syn_index() -> LexicalIndex:
    """把全部合成语料装入一个内存 LexicalIndex（本地替代，无磁盘/无网络）。"""
    idx = LexicalIndex()
    for chunk in SYN_CORPUS:
        idx.add(chunk)
    return idx
