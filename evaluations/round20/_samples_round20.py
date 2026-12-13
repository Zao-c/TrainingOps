# -*- coding: utf-8 -*-
"""Round-20 复杂多问句评测集样本表（人写题面 + 逐子问题证据定位）。

设计原则
--------
1) 每条 query 是**一句话包含 2-4 个子问题**，自然连贯，不是把多个独立问题用分号拼起来。
2) 每个子问题独立标注：expected_answerable / expected_evidence / source_page。
3) 三种情况都要覆盖：
   (a) all   —— 全部子问题有答案
   (b) part  —— 部分有答案（本轮最关键，测「该答的答、该拒的拒」）
   (c) none  —— 全部无答案（整句应整体拒答）
4) 证据单元一律用 (doc_id, unit_index) 精确定位，构建器 SQL 回查真实库。
5) 禁止复用 Round 19 冻结盲测（phase-05/rag_round07_blind.jsonl）的任何 query 或证据；
   构建器做零重叠校验，不通过就拒绝写出。
6) 无答案子问题必须带 anchor 锚词，校验「该课程 SAFE indexed 中 0 命中」，
   确保是「库里确实没有」而不是「我们没找到」。

字段
----
SAMPLE = (id, course, identity, category, case, subs)
  subs: [(sub_id, sub_query, answerable, chunk_or_None, anchor_or_None, note)]
"""

SPLIT = 'dev'  # round-20 首批全部进 dev（本轮不冻结盲测；拆分功能未就绪，盲测留到验收轮）
AUDITOR = 'teammate-b'
AUDITED_AT = '2026-11-10T22:05:00+08:00'
AUDIT_METHOD = ('SQL 回查 contexts(doc_id,unit_index) 存在 + documents.sensitive_status=SAFE'
                ' + extract_status=indexed + course_code 一致；无答案子问题锚词全库 0 命中')

SAMPLES = []

# ============================================================
# (a) all：全部子问题有答案
# ============================================================

SAMPLES += [
    # ---------- RAG-V1 ----------
    dict(id='R20-D-001', query='我想弄明白时序电路分析一般要先写出哪几种方程，另外用集成计数器做任意进制计数器时同步级联有哪两种接法，还有就是简易频率计数码管不显示的时候应该按什么顺序逐级排查？', course='RAG-V1', identity=['C1-SYN'], category='multi_concept', case='all', subs=[
        ('S1', '时序电路分析时一般要先写出哪几种方程？', True, 'doc_8ccfb7faf0205483#9', None, '分析步骤'),
        ('S2', '用集成计数器做任意进制计数器时，同步级联有哪两种接法？', True, 'doc_8ccfb7faf0205483#58', None, '级联方式'),
        ('S3', '简易频率计数码管不显示时应该按什么顺序逐级排查？', True, 'doc_8ccfb7faf0205483#132', None, '检修顺序'),
    ]),
    dict(id='R20-D-002', query='用万用表怎么区分双向晶闸管的门极和主端子，另外双向可控硅的四种触发方式分别落在哪个象限？', course='RAG-V1', identity=['C1-SYN'], category='multi_procedure', case='all', subs=[
        ('S1', '用万用表怎么区分双向晶闸管的门极和主端子？', True, 'doc_c13c98465a5c390f#49', None, '器件检测'),
        ('S2', '双向可控硅的四种触发方式分别落在哪个象限？', True, 'doc_c13c98465a5c390f#22', None, '触发方式'),
    ]),
    dict(id='R20-D-003', query='电力安全工作规程里哪些工作应该填用第二种工作票，还有雷雨天巡视室外高压设备要穿什么、要离哪些设备远一点？', course='RAG-V1', identity=['C1-SYN'], category='multi_safety', case='all', subs=[
        ('S1', '电力安全工作规程里哪些工作应该填用第二种工作票？', True, 'doc_418d45c42eab58c6#55', None, '工作票制度'),
        ('S2', '雷雨天巡视室外高压设备要穿什么、要离哪些设备远一点？', True, 'doc_418d45c42eab58c6#48', None, '绝缘靴场景'),
    ]),
    dict(id='R20-D-004', query='逻辑代数里的变量能取哪些值、0 和 1 是不是表示数值大小，同时二极管的单向导电性在正偏和反偏时分别是什么表现？', course='RAG-V1', identity=['C1-SYN'], category='multi_concept', case='all', subs=[
        ('S1', '逻辑代数里的变量能取哪些值，0 和 1 表示数值大小吗？', True, 'doc_cc538688833ba5cf#27', None, '逻辑变量'),
        ('S2', '二极管的单向导电性在正偏和反偏时分别是什么表现？', True, 'doc_cc538688833ba5cf#40', None, '单向导电'),
    ]),
    dict(id='R20-D-005', query='发光二极管正向导通电压大概多少、正常工作电流范围是多少，另外理想运放的几个理想化参数分别趋向什么值？', course='RAG-V1', identity=['C1-SYN'], category='multi_param', case='all', subs=[
        ('S1', '发光二极管正向导通电压大概多少、正常工作电流范围是多少？', True, 'doc_a8b8642ea125a53b#29', None, 'LED 参数'),
        ('S2', '理想运放的几个理想化参数分别趋向什么值？', True, 'doc_b4e3d8d54ae3673d#27', None, '理想运放'),
    ]),
    dict(id='R20-D-006', query='工业机器人手动运行这一章建议多少课时、授课地点在哪，同时 I/O 通信设置这一章建议多少课时、要掌握哪块标准 I/O 板？', course='RAG-V1', identity=['C1-SYN'], category='multi_plan', case='all', subs=[
        ('S1', '工业机器人手动运行这一章建议多少课时、授课地点在哪？', True, 'doc_772e6098bf7f81c1#1', None, '课程计划'),
        ('S2', 'I/O 通信设置这一章建议多少课时、要掌握哪块标准 I/O 板？', True, 'doc_93379c66a4647558#1', None, '课程计划'),
    ]),

    # ---------- ELEC ----------
    dict(id='R20-D-007', query='做实验时电源输出、电压、限流、接线这几步的正确先后顺序是什么，还有用万用表二极管档判断整流管正负极时红黑表笔怎么接、正常读数多少？', course='ELEC', identity=['C1-SYN'], category='multi_procedure', case='all', subs=[
        ('S1', '做实验时电源输出、电压、限流、接线这几步的正确先后顺序是什么？', True, 'doc_9f2e23661b5f84d6#6', None, '六步操作'),
        ('S2', '用万用表二极管档判断整流管正负极时红黑表笔怎么接、正常读数多少？', True, 'doc_9f2e23661b5f84d6#13', None, '二极管档'),
    ]),
    dict(id='R20-D-008', query='直流稳压电源一般由哪几个环节组成、每个环节把电压变成什么样，另外往硅或锗里掺五价元素和掺三价元素时多数载流子分别是什么？', course='ELEC', identity=['C1-SYN'], category='multi_concept', case='all', subs=[
        ('S1', '直流稳压电源一般由哪几个环节组成，每个环节把电压变成什么样？', True, 'doc_caebd8beb40c8b40#62', None, '电源组成'),
        ('S2', '往硅或锗里掺五价元素和掺三价元素，多数载流子分别是什么？', True, 'doc_caebd8beb40c8b40#10', None, 'N/P 型'),
    ]),
    dict(id='R20-D-009', query='共射放大电路里集电极电阻和基极电阻各自起什么作用，同时什么叫反馈、正反馈和负反馈分别让输出量怎么变？', course='ELEC', identity=['C1-SYN'], category='multi_concept', case='all', subs=[
        ('S1', '共射放大电路里集电极电阻和基极电阻各自起什么作用？', True, 'doc_e9a304e1f62c4c83#27', None, '元件作用'),
        ('S2', '什么叫反馈，正反馈和负反馈分别让输出量怎么变？', True, 'doc_e9a304e1f62c4c83#73', None, '反馈概念'),
    ]),
    dict(id='R20-D-010', query='工作点过低引起的失真叫什么、NPN 和 PNP 管分别在哪一侧失真，还有测得三极管三个电极电位后怎么判断它工作在放大、饱和还是截止？', course='ELEC', identity=['C1-SYN'], category='multi_troubleshoot', case='all', subs=[
        ('S1', '工作点过低引起的失真叫什么，NPN 和 PNP 管分别在哪一侧失真？', True, 'doc_e9a304e1f62c4c83#48', None, '截止失真'),
        ('S2', '测得三极管三个电极电位后，怎么判断它工作在放大、饱和还是截止？', True, 'doc_e9a304e1f62c4c83#16', None, '状态判据'),
    ]),
    dict(id='R20-D-011', query='画放大电路交流通路有哪两条原则，另外滞回比较器靠什么产生回差、改变什么可以调整门限电平？', course='ELEC', identity=['C1-SYN'], category='multi_procedure', case='all', subs=[
        ('S1', '画放大电路交流通路有哪两条原则？', True, 'doc_e9a304e1f62c4c83#37', None, '交流通路'),
        ('S2', '滞回比较器靠什么产生回差，改变什么可以调整门限电平？', True, 'doc_e9a304e1f62c4c83#88', None, '滞回比较器'),
    ]),
    dict(id='R20-D-012', query='三极管内部三块半导体的结构特点是什么、基区为什么要做得很薄，同时电容滤波时电容什么时候充电、什么时候放电？', course='ELEC', identity=['C1-SYN'], category='multi_concept', case='all', subs=[
        ('S1', '三极管内部三块半导体的结构特点是什么，基区为什么要做得很薄？', True, 'doc_e9a304e1f62c4c83#5', None, '三极管结构'),
        ('S2', '电容滤波时电容什么时候充电、什么时候放电？', True, 'doc_1f9e1d31cf6df4a6#102', None, '滤波充放电'),
    ]),

    # ---------- ROB-OFL ----------
    dict(id='R20-D-013', query='产线上直接拿真机调程序会付出哪几类代价，还有仿真通过和真机能干活之间差哪几步？', course='ROB-OFL', identity=['C1-SYN'], category='multi_concept', case='all', subs=[
        ('S1', '产线上直接拿真机调程序会付出哪几类代价？', True, 'doc_3e46bb9bddc8fe88#9', None, '离线编程必要性'),
        ('S2', 'RobotStudio 能提前回答哪几个工程问题？', True, 'doc_3e46bb9bddc8fe88#11', None, '仿真解决的问题'),
    ]),
    dict(id='R20-D-014', query='六轴机器人为什么正好六根轴、自由度和位置姿态怎么对应，另外机器人描述一个目标位姿要给出几个数、分别是哪几个？', course='ROB-OFL', identity=['C1-SYN'], category='multi_concept', case='all', subs=[
        ('S1', '六轴机器人为什么正好六根轴，自由度和位置姿态怎么对应？', True, 'doc_3e46bb9bddc8fe88#15', None, '六轴自由度'),
        ('S2', '机器人描述一个目标位姿要给出几个数、分别是哪几个？', True, 'doc_3e46bb9bddc8fe88#14', None, '位姿表示'),
    ]),
    dict(id='R20-D-015', query='MoveJ 走什么路径、适合什么场合、有什么风险，同时 MoveL 走什么路径、适合什么工艺、前提条件是什么？', course='ROB-OFL', identity=['C1-SYN'], category='multi_compare', case='all', subs=[
        ('S1', 'MoveJ 走什么路径、适合什么场合、有什么风险？', True, 'doc_3e46bb9bddc8fe88#18', None, 'MoveJ'),
        ('S2', 'MoveL 走什么路径、适合什么工艺、前提条件是什么？', True, 'doc_3e46bb9bddc8fe88#19', None, 'MoveL'),
    ]),
    dict(id='R20-D-016', query='ABB 那款离线仿真软件有哪些编程、布局和碰撞校验功能，还有安川那款仿真软件能在电脑上做哪些事、配什么软件可以少润色载入控制器？', course='ROB-OFL', identity=['C1-SYN'], category='multi_fact', case='all', subs=[
        ('S1', 'ABB 那款离线仿真软件有哪些编程、布局和碰撞校验功能？', True, 'doc_3a42bf097806475f#31', None, 'RobotStudio'),
        ('S2', '安川那款仿真软件能在电脑上做哪些事，配什么软件可以少润色载入控制器？', True, 'doc_3a42bf097806475f#27', None, 'MotoSim'),
    ]),
    dict(id='R20-D-017', query='吸盘模块由哪四个子组件构成、各自起什么作用，另外吸盘有吸取命令但检测输出仍为 0 时应优先检查哪些位置？', course='ROB-OFL', identity=['C1-SYN'], category='multi_procedure', case='all', subs=[
        ('S1', '吸盘模块由哪四个子组件构成，各自起什么作用？', True, 'doc_aa5e44091909db96#7', None, '吸盘子组件'),
        ('S2', '吸盘有吸取命令但检测输出仍为 0，应优先检查哪些位置？', True, 'doc_aa5e44091909db96#27', None, '吸盘排障'),
    ]),
    dict(id='R20-D-018', query='把队首件移出队列和暂停队列线性运动对集合里其余工件影响有什么不同，同时第九周基础供料和本节定时供料在触发方式上有什么不同？', course='ROB-OFL', identity=['C1-SYN'], category='multi_compare', case='all', subs=[
        ('S1', '把队首件移出队列和暂停队列线性运动，对集合里其余工件影响有什么不同？', True, 'doc_aa5e44091909db96#41', None, 'Dequeue/Execute'),
        ('S2', '第九周基础供料和本节定时供料在触发方式上有什么不同？', True, 'doc_aa5e44091909db96#29', None, '供料方案'),
    ]),

    # ---------- ROB-OP ----------
    dict(id='R20-D-019', query='RAPID 里 VAR、PERS、CONST 三种存储类型在初值和保持性上有什么区别，另外本次课要掌握的 5 种常用数据分别是什么、各自范围是什么？', course='ROB-OP', identity=['C2-SYN'], category='multi_compare', case='all', subs=[
        ('S1', 'RAPID 里 VAR、PERS、CONST 三种存储类型在初值和保持性上有什么区别？', True, 'doc_d53efe9e977434e0#15', None, '存储类型'),
        ('S2', '本次课要掌握的 5 种常用数据分别是什么、各自范围是什么？', True, 'doc_d53efe9e977434e0#16', None, '五种数据'),
    ]),
    dict(id='R20-D-020', query='RAPID 程序架构由哪几部分组成、为什么只能有一个主程序，还有程序调不通时应该按什么顺序排查、原则是什么？', course='ROB-OP', identity=['C2-SYN'], category='multi_procedure', case='all', subs=[
        ('S1', 'RAPID 程序架构由哪几部分组成，为什么只能有一个主程序？', True, 'doc_d53efe9e977434e0#5', None, '程序架构'),
        ('S2', '程序调不通时应该按什么顺序排查，原则是什么？', True, 'doc_d53efe9e977434e0#36', None, '排查顺序'),
    ]),
    dict(id='R20-D-021', query='只判断一次、多分支、条件重复、次数已知、按值分多路分别该选哪条逻辑指令，同时每个逻辑程序都要回答哪三个问题？', course='ROB-OP', identity=['C2-SYN'], category='multi_compare', case='all', subs=[
        ('S1', '只判断一次、多分支、条件重复、次数已知、按值分多路，分别该选哪条逻辑指令？', True, 'doc_07951ac9f780657c#13', None, '指令选型'),
        ('S2', '每个逻辑程序都要回答哪三个问题？', True, 'doc_07951ac9f780657c#4', None, '三问'),
    ]),
    dict(id='R20-D-022', query='给数据赋初值和在程序里用赋值符号改值分别适合什么场景，另外新建例行程序并调试有哪 5 个步骤？', course='ROB-OP', identity=['C2-SYN'], category='multi_procedure', case='all', subs=[
        ('S1', '给数据赋初值和在程序里用赋值符号改值分别适合什么场景？', True, 'doc_d53efe9e977434e0#19', None, '两种赋值'),
        ('S2', '新建例行程序并调试有哪 5 个步骤？', True, 'doc_d53efe9e977434e0#7', None, '新建例行程序'),
    ]),
    dict(id='R20-D-023', query='开机恢复这 20 分钟怎么分四段、每段做什么，同时开学第一课要恢复哪三项操作肌肉记忆、每项怎么验证？', course='ROB-OP', identity=['C2-SYN'], category='multi_procedure', case='all', subs=[
        ('S1', '验收标准里安全规范、程序结构、逻辑正确各占多少分？', True, 'doc_d53efe9e977434e0#37', None, '验收标准'),
        ('S2', '开学第一课要恢复哪三项操作肌肉记忆、每项怎么验证？', True, 'doc_d53efe9e977434e0#12', None, '肌肉记忆'),
    ]),

    # ---------- PLAN-918 ----------
    dict(id='R20-D-024', query='项目二单管音频放大电路这个教案安排几课时、知识目标里要掌握哪些器件特性，还有项目三单级集成音频放大电路的知识目标里要掌握运放的哪些内容？', course='PLAN-918', identity=['C1-SYN'], category='multi_plan', case='all', subs=[
        ('S1', '项目二单管音频放大电路这个教案安排几课时、知识目标里要掌握哪些器件特性？', True, 'doc_522118f3f7ef6334#29', None, '教案条目'),
        ('S2', '项目三单级集成音频放大电路的知识目标里要掌握运放的哪些内容？', True, 'doc_522118f3f7ef6334#35', None, '教案条目'),
    ]),
    dict(id='R20-D-025', query='项目五正弦波振荡器要掌握哪两种振荡电路相关内容，另外项目八数码显示器的知识目标里要掌握哪几类编解码器件？', course='PLAN-918', identity=['C1-SYN'], category='multi_plan', case='all', subs=[
        ('S1', '项目五正弦波振荡器要掌握哪两种振荡电路相关内容？', True, 'doc_522118f3f7ef6334#47', None, '教案条目'),
        ('S2', '项目八数码显示器的知识目标里要掌握哪几类编解码器件？', True, 'doc_522118f3f7ef6334#66', None, '教案条目'),
    ]),
]

# ============================================================
# (b) part：部分子问题有答案 —— 本轮最关键，测「该答的答、该拒的拒」
# ============================================================
SAMPLES += [
    dict(id='R20-D-026', query='时序电路分析一般要先写出哪几种方程，顺便问一下这套设备的谐波减速器设计寿命是多少小时？', course='RAG-V1', identity=['C1-SYN'], category='multi_partial', case='part', subs=[
        ('S1', '时序电路分析一般要先写出哪几种方程？', True, 'doc_8ccfb7faf0205483#9', None, '有答案'),
        ('S2', '这套设备的谐波减速器设计寿命是多少小时？', False, None, ['谐波减速器', '设计寿命'], '库内无该寿命结论'),
    ]),
    dict(id='R20-D-027', query='双向可控硅的四种触发方式分别落在哪个象限，还有这台机器人控制柜的 EtherCAT 从站数量上限是多少，另外用万用表区分双向晶闸管门极和主端子的具体步骤是什么？', course='RAG-V1', identity=['C1-SYN'], category='multi_partial', case='part', subs=[
        ('S1', '双向可控硅的四种触发方式各对应什么主端子和门极极性？', True, 'doc_c13c98465a5c390f#22', None, '有答案'),
        ('S2', '这台机器人控制柜的 EtherCAT 从站数量上限是多少？', False, None, ['EtherCAT', '从站'], '库内无总线配置'),
        ('S3', '万用表区分双向晶闸管门极和主端子的具体步骤是什么？', True, 'doc_c13c98465a5c390f#49', None, '有答案'),
    ]),
    dict(id='R20-D-028', query='雷雨天巡视室外高压设备要穿什么，同时 GB/T 12345 规定的接地电阻上限是多少欧？', course='RAG-V1', identity=['C1-SYN'], category='multi_partial', case='part', subs=[
        ('S1', '雷雨天巡视室外高压设备要穿什么？', True, 'doc_418d45c42eab58c6#48', None, '有答案'),
        ('S2', 'GB/T 12345 规定的接地电阻上限是多少欧？', False, None, ['GB/T 12345', '接地电阻'], '虚构标准号'),
    ]),
    dict(id='R20-D-029', query='直流稳压电源由哪几个环节组成，另外实验室那台示波器的带宽和采样率是多少，还有电容滤波时电容什么时候充电？', course='ELEC', identity=['C1-SYN'], category='multi_partial', case='part', subs=[
        ('S1', '直流稳压电源由哪几个环节组成？', True, 'doc_caebd8beb40c8b40#62', None, '有答案'),
        ('S2', '实验室那台示波器的带宽和采样率是多少？', False, None, ['示波器', '带宽', '200MHz'], '设备规格库内无'),
        ('S3', '电容滤波时电容什么时候充电？', True, 'doc_1f9e1d31cf6df4a6#102', None, '有答案'),
    ]),
    dict(id='R20-D-030', query='共射放大电路里集电极电阻起什么作用，顺便问这只 NTC 热敏电阻的 B 值是多少、怎么代入公式算温度？', course='ELEC', identity=['C1-SYN'], category='multi_partial', case='part', subs=[
        ('S1', '共射放大电路里集电极电阻起什么作用？', True, 'doc_e9a304e1f62c4c83#27', None, '有答案'),
        ('S2', '这只 NTC 热敏电阻的 B 值是多少、怎么代入公式算温度？', False, None, ['热敏电阻', 'B值'], '库内无具体 B 值'),
    ]),
    dict(id='R20-D-031', query='工作点过低引起的失真叫什么，另外用 SiC MOSFET 做 Buck 电路时开关频率一般取多少？', course='ELEC', identity=['C1-SYN'], category='multi_partial', case='part', subs=[
        ('S1', '工作点过低引起的失真叫什么？', True, 'doc_e9a304e1f62c4c83#48', None, '有答案'),
        ('S2', '用 SiC MOSFET 做 Buck 电路时开关频率一般取多少？', False, None, ['SiC MOSFET', '开关频率'], '库内无设计结论'),
    ]),
    dict(id='R20-D-032', query='产线上直接拿真机调程序会付出哪几类代价，还有仿真里测出的这条轨迹节拍是多少秒？', course='ROB-OFL', identity=['C1-SYN'], category='multi_partial', case='part', subs=[
        ('S1', '为什么不能一直拿真机器人试程序，停机撞机这些代价指什么？', True, 'doc_3e46bb9bddc8fe88#9', None, '有答案'),
        ('S2', '仿真里测出的这条轨迹节拍是多少秒？', False, None, ['节拍', '仿真', '秒'], '库内无具体节拍'),
    ]),
    dict(id='R20-D-033', query='MoveL 走什么路径、适合什么工艺，另外 RoboGuide 喷涂模块里喷枪扇形宽度在哪个菜单设置，还有 MoveJ 适合什么场合、有什么风险？', course='ROB-OFL', identity=['C1-SYN'], category='multi_partial', case='part', subs=[
        ('S1', 'MoveL 走什么路径、适合什么工艺？', True, 'doc_3e46bb9bddc8fe88#19', None, '有答案'),
        ('S2', 'RoboGuide 喷涂模块里喷枪扇形宽度在哪个菜单设置？', False, None, ['RoboGuide', '喷涂'], '软件模块不在库'),
        ('S3', 'MoveJ 适合什么场合、有什么风险？', True, 'doc_3e46bb9bddc8fe88#18', None, '有答案'),
    ]),
    dict(id='R20-D-034', query='吸盘模块由哪四个子组件构成，同时 Delmia 里做焊枪碰撞检测要打开哪个许可模块？', course='ROB-OFL', identity=['C1-SYN'], category='multi_partial', case='part', subs=[
        ('S1', '吸盘模块由哪四个子组件构成？', True, 'doc_aa5e44091909db96#7', None, '有答案'),
        ('S2', 'Delmia 里做焊枪碰撞检测要打开哪个许可模块？', False, None, ['Delmia', '焊枪'], '软件资料不在授权范围'),
    ]),
    dict(id='R20-D-035', query='RAPID 里 VAR、PERS、CONST 三种存储类型有什么区别，另外 KUKA 的 KR HX 系列手腕允许最大扭矩是多少牛米？', course='ROB-OP', identity=['C2-SYN'], category='multi_partial', case='part', subs=[
        ('S1', 'RAPID 里 VAR、PERS、CONST 三种存储类型有什么区别？', True, 'doc_d53efe9e977434e0#15', None, '有答案'),
        ('S2', 'KUKA 的 KR HX 系列手腕允许最大扭矩是多少牛米？', False, None, ['KR', 'HX'], '虚构型号'),
    ]),
    dict(id='R20-D-036', query='程序调不通时应该按什么顺序排查，还有控制柜报 ALM 7742 是哪个轴的伺服报警？', course='ROB-OP', identity=['C2-SYN'], category='multi_partial', case='part', subs=[
        ('S1', '程序调不通时应该按什么顺序排查？', True, 'doc_d53efe9e977434e0#36', None, '有答案'),
        ('S2', 'ALM 7742 这个报警指向哪一根伺服轴？', False, None, ['ALM', '7742'], '虚构报警号'),
    ]),
    dict(id='R20-D-037', query='本次课要掌握的 5 种常用数据分别是什么，同时这套机器人用 Profinet 通信时设备名和 IP 怎么分配？', course='ROB-OP', identity=['C2-SYN'], category='multi_partial', case='part', subs=[
        ('S1', '本次课要掌握的 5 种常用数据分别是什么？', True, 'doc_d53efe9e977434e0#16', None, '有答案'),
        ('S2', '这套机器人用 Profinet 通信时设备名和 IP 怎么分配？', False, None, ['Profinet', '地址'], '库内无 Profinet 配置'),
    ]),
    dict(id='R20-D-038', query='项目二单管音频放大电路这个教案安排几课时，另外这份教学计划里教学督导的听课评价结论写了什么？', course='PLAN-918', identity=['C1-SYN'], category='multi_partial', case='part', subs=[
        ('S1', '项目二单管音频放大电路这个教案安排几课时？', True, 'doc_522118f3f7ef6334#29', None, '有答案'),
        ('S2', '教学督导对这门课的听课评价结论是什么？', False, None, ['教学督导', '听课评价'], '计划表不含督导评价'),
    ]),
    dict(id='R20-D-039', query='项目八数码显示器的知识目标里要掌握哪几类器件，还有这门课要求配套机房有多少个工位，另外项目五正弦波振荡器要掌握哪两种振荡电路？', course='PLAN-918', identity=['C1-SYN'], category='multi_partial', case='part', subs=[
        ('S1', '项目八数码显示器的知识目标里要掌握哪几类器件？', True, 'doc_522118f3f7ef6334#66', None, '有答案'),
        ('S2', '这门课要求配套机房有多少个工位？', False, None, ['机房', '工位', '数量'], '计划表不含工位数量'),
        ('S3', '项目五正弦波振荡器要掌握哪两种振荡电路？', True, 'doc_522118f3f7ef6334#47', None, '有答案'),
    ]),

# ============================================================
# (c) none：全部子问题无答案 —— 整句应整体拒答
# ============================================================
    dict(id='R20-D-040', query='IRB6700 作为七轴机器人它的第七轴减速比是多少，另外 KUKA 的 KR HX 系列手腕允许最大扭矩是多少？', course='RAG-V1', identity=['C1-SYN'], category='multi_none', case='none', subs=[
        ('S1', 'IRB6700 作为七轴机器人它的第七轴减速比是多少？', False, None, ['IRB6700', '第七轴'], '虚构型号'),
        ('S2', 'KUKA 的 KR HX 系列手腕允许最大扭矩是多少？', False, None, ['KR', 'HX'], '虚构型号'),
    ]),
    dict(id='R20-D-041', query='示教器报出报警码 E9001 时按哪个步骤复位，还有控制柜报 ALM 4471 对应的故障原因是什么，另外液氮杜瓦瓶真空度低于多少必须重新抽真空？', course='RAG-V1', identity=['C1-SYN'], category='multi_none', case='none', subs=[
        ('S1', '示教器报出报警码 E9001 时按哪个步骤复位？', False, None, ['报警码', 'E9001'], '虚构报警码'),
        ('S2', '控制柜报 ALM 4471 对应的故障原因是什么？', False, None, ['ALM', '4471'], '虚构报警号'),
        ('S3', '液氮杜瓦瓶真空度低于多少必须重新抽真空？', False, None, ['液氮', '真空度'], '库内无该阈值'),
    ]),
    dict(id='R20-D-042', query='LM317 这只三端稳压器最大能输出多大电流，同时按 GB/T 12345 要求这套实训台接地电阻不能超过多少欧？', course='ELEC', identity=['C1-SYN'], category='multi_none', case='none', subs=[
        ('S1', 'LM317 这只三端稳压器最大能输出多大电流？', False, None, ['LM317', '输出电流'], '器件不在库'),
        ('S2', '按 GB/T 12345 要求这套实训台接地电阻不能超过多少欧？', False, None, ['GB/T 12345', '接地电阻'], '虚构标准号'),
    ]),
    dict(id='R20-D-043', query='STM32F407 的 ADC 采样时钟最高能配到多少兆，另外画这块板 PCB 时走线线宽按多少 mil 设计，还有这只 NTC 热敏电阻的 B 值是多少？', course='ELEC', identity=['C1-SYN'], category='multi_none', case='none', subs=[
        ('S1', 'STM32F407 的 ADC 采样时钟最高能配到多少兆？', False, None, ['STM32F407', 'ADC'], 'MCU 不在库'),
        ('S2', '画这块板 PCB 时走线线宽按多少 mil 设计？', False, None, ['PCB', '线宽'], '库内无 PCB 工艺参数'),
        ('S3', '这只 NTC 热敏电阻的 B 值是多少？', False, None, ['热敏电阻', 'B值'], '库内无具体 B 值'),
    ]),
    dict(id='R20-D-044', query='Delmia 里做焊枪碰撞检测要打开哪个许可模块，还有 RoboGuide 喷涂模块里喷枪扇形宽度在哪个菜单？', course='ROB-OFL', identity=['C1-SYN'], category='multi_none', case='none', subs=[
        ('S1', 'Delmia 里做焊枪碰撞检测要用哪个许可模块？', False, None, ['Delmia', '焊枪'], '软件不在授权范围'),
        ('S2', 'RoboGuide 喷涂模块里喷枪扇形宽度在哪个菜单？', False, None, ['RoboGuide', '喷涂'], '软件模块不在库'),
    ]),
    dict(id='R20-D-045', query='仿真里测出的这条轨迹节拍是多少秒，另外涂装机器人雾化器的转速一般设到多少？', course='ROB-OFL', identity=['C1-SYN'], category='multi_none', case='none', subs=[
        ('S1', '这条轨迹在仿真里跑出来的节拍是多少秒？', False, None, ['节拍', '仿真', '秒'], '库内无具体节拍'),
        ('S2', '涂装机器人雾化器的转速一般设到多少？', False, None, ['涂装', '雾化'], '库内无涂装参数'),
    ]),
    dict(id='R20-D-046', query='KRL 语言里声明全局变量要用哪个关键字，同时 KUKA KRC4 控制柜蓄电池组更换周期是多少？', course='ROB-OP', identity=['C2-SYN'], category='multi_none', case='none', subs=[
        ('S1', 'KRL 语言里声明全局变量要用哪个关键字？', False, None, ['KRL', '全局变量'], '本课程只教 RAPID'),
        ('S2', 'KUKA KRC4 控制柜蓄电池组更换周期是多少？', False, None, ['KRC4', '蓄电池'], '设备手册不在库'),
    ]),
    dict(id='R20-D-047', query='这套机器人用 Profinet 通信时设备名怎么分配，还有控制柜报 ALM 7742 是哪个轴的伺服报警？', course='ROB-OP', identity=['C2-SYN'], category='multi_none', case='none', subs=[
        ('S1', '这套机器人用 Profinet 通信时设备名怎么分配？', False, None, ['Profinet', '地址'], '库内无 Profinet 配置'),
        ('S2', '控制柜报 ALM 7742 时是哪一根轴的伺服报警？', False, None, ['ALM', '7742'], '虚构报警号'),
    ]),
    dict(id='R20-D-048', query='这份教学计划里教学督导的听课评价结论写了什么，另外这门课要求配套机房有多少个工位，还有这门课指定教材的 ISBN 号是多少？', course='PLAN-918', identity=['C1-SYN'], category='multi_none', case='none', subs=[
        ('S1', '这份教学计划里教学督导的听课评价结论写了什么？', False, None, ['教学督导', '听课评价'], '计划表不含督导评价'),
        ('S2', '配套机房一共要配多少个工位？', False, None, ['机房', '工位', '数量'], '计划表不含工位数'),
        ('S3', '这门课指定教材的 ISBN 号是多少？', False, None, ['教材', 'ISBN'], '计划表不含 ISBN'),
    ]),
]
