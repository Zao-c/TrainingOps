# 学生学习中心

`/app/learn` 是 TrainingOps 学生工作台。登录和静态页面由 `scripts/run_demo.py` 在同一个来源提供。课程、已发布课次和个人实训状态读取核心库。进度分子是本人已提交的当前课次任务数，分母是当前可见的已发布课次数。继续学习打开本人最近领取且尚未提交的当前课次。

## 在本地运行

在仓库根目录使用 PowerShell。先按根目录 README 准备 Python 环境，并使用 Node.js 22.12+。

```powershell
npm.cmd --prefix web ci
npm.cmd --prefix web run build

$env:V2_ENV = 'development'
$env:V2_AUTH_MODE = 'real'
$demo = "var/learning-$([guid]::NewGuid().ToString('N').Substring(0,8))"
python scripts/seed_learning_demo.py --db "$demo/core.db"
python scripts/run_demo.py --port 8765 --db "$demo/core.db" --ckpt "$demo/checkpoint.db" --trace "$demo/trace.jsonl" --rag-source none
```

打开 `http://127.0.0.1:8765/app/learn`。合成演示账号密码统一为 `Test-Passw0rd!2026`。

| 账号 | 案例 |
| --- | --- |
| `student_a` | 一班 3 门课程和 7 个课次。已提交 1 项，进行中 1 项。 |
| `student_c` | 同班同课程，本人没有已领取任务。 |
| `student_b` | 二班课程，可用深链检查一班学生访问限制。 |
| `student_empty` | 无学籍，可查看课程空态。 |

学生从 `/app/learn/bookings` 进入设备预约。三条课程接口为 `GET /api/student/learning/home`、`GET /api/student/courses` 和 `GET /api/student/courses/{project_id}`。从「工业机器人操作与编程」进入课次，再点「进入课件课堂」。课件支持全屏、翻页，以及在课件区域使用方向键。课件下方可以阅读配套资料和保存逐页私人笔记。位置和笔记写入核心库，刷新或重新登录后可从首页「继续学习」恢复。演示素材由项目自制，覆盖机器人操作和离线仿真共四章。其他课程有明确的待补课件状态。

课堂读取使用 `GET /api/student/lessons/{lesson_id}/learning`，保存使用 `PUT /api/student/lessons/{lesson_id}/learning/reading`。核心 Alembic 修订 `4b1cd80fa625` 新增课件和阅读状态，正式数据库沿用现有 core 迁移命令。SQLite 演示用新临时目录执行种子入口。

### 课程助教

从左侧「课程助教」选择课程和章节，或在课件页点击「问课程助教」。在机器人课程第一章可试问「请解释上机前安全检查」或「介绍工位检查记录模板」。点击回答中的出处即可查看对应课件页或资料正文。同章可用「具体一点」追问刚才找到的出处，切章后会开启新会话。浏览器当前窗口显示本次聊天内容，跨窗口续学仍使用服务端的课件页码。

助教沿用 `POST /api/agent/turn`。服务端按登录学生、学籍、当前发布版本及课次确定会话和来源。默认从课件本地摘录。开启真模型答疑后，由模型从已核验的节选中选择回答，服务端还原原文和引用。模型故障会显示 `DEGRADED`，答疑阶段故障可回退到已核验的原文。困难记录经人工确认后才写入。[真模型启动命令](../README.md#真模型课堂)

### 实训、预约与教师处理

学生 `student_a` 从「实训任务」打开「搬运节拍与程序调试」，领取后可逐步记录，提交后可刷新查看结果。任务内的「预约设备」自动关联本次领取。填写设备和时段后提交。教师 `teacher_a` 用相同合成密码登录 `/app/teach/approvals`，可批准、驳回预约并核验上报。学生刷新可看到对应状态，再登记仿真用机开始、结束和释放。

「实训上报」先展示预览，确认才写入。若服务重启使预览失效，重新生成预览即可。教师核验独立保存，学生页分别呈现自报与核验。实训提交使用逐步文字记录。


### 教师工作台

用 `teacher_a` 登录 `/app/teach`。可以查看任课班的待办、把已有学生账号加入班级、创建课次、保存并发布课件、发布实训任务和审核学生提交。学生从自己的任务详情查看审核反馈。

资源按班、设备和日期筛选预约月历，并单列实际使用记录。「异常工单」处理报修和核验。「教师助手」会先查证可用档期，明确保存方案修订后，再由教师点击批准发布。已保存的方案可以从列表读回指定修订。知识库查询依赖已配置的授权资产库及班级资料授权。

正式核心库升级到 Alembic `b2d6e71fa430`，在现有实训困难记录中保存转教师上下文。课件草稿与已发布课件分开存放，老师编辑的内容在明确发布后进入学生课堂。班级名册支持加入已有账号。


### 管理工作台

用 `admin_a` 登录 `/app/manage`。若希望开箱看到业务统计，在上文的本地启动命令中为 `seed_learning_demo.py` 加 `--with-operations`，并使用新目录。它会先通过现有学期生成器生成预约、用机和维修记录，再补入统一登录账号和课堂数据。师生也可以在这套演示数据中继续操作。

- 「运营总览」按租户或班级显示预约、用机、完成率、报修与异常。设备趋势按预约日期和用机开始日期统计。
- 「设备运营」可按班级、日期和设备筛选。点击预约编号可查看预约、审批、开始用机及释放设备等审计动作。用机行回链到原预约。
- 「运营问数」复用看板统计。可以问「C1-SYN 这个班预约几笔、实际使用几次？」，然后打开带相同筛选条件的明细。写操作问句会被拒绝。
- 「资料权限」可确认后新增或撤销本租户已确认班级的课程资料授权，也能查看已有的单份资料授权。新页面生成的授权审计在撤销后仍可查。
- 「操作审计」按编号查询预约、关联用机、课次、方案、任务、成果审核、维修和异常等已确认归属的事件。业务库中归属无法确认的旧记录不会出现在查询中。

利用率缺少可信的可用时段总量，界面展示实际用机和预约明细。无学生任务配对时，完成率显示暂无分母。趋势图使用固定版本 ECharts 6.0.0，Apache-2.0，通过独立按需模块加载。

开发时保持 Python 服务运行，在另一终端启动 Vite。打开 `http://127.0.0.1:5173/app/learn`。Vite 将 API 与既有预约入口转发到 `http://127.0.0.1:8765`，可用 `TRAININGOPS_API_TARGET` 指向不同本地端口。

```powershell
npm.cmd --prefix web run dev
```

## 复跑验收

保持已备好合成数据的同源后端运行，并安装 Chrome。若宿主配置了代理，在当前会话为回环测试设置 `NO_PROXY=*`。可通过 `TRAININGOPS_SCREENSHOT_DIR` 指定 Chrome 截图输出目录。

```powershell
$env:NO_PROXY = '*'
$env:TRAININGOPS_BASE_URL = 'http://127.0.0.1:8765'
npm.cmd --prefix web run typecheck
npm.cmd --prefix web run test:e2e -- learner-home
npm.cmd --prefix web run test:e2e -- classroom
npm.cmd --prefix web run test:e2e -- course-assistant
npm.cmd --prefix web run test:e2e -- student-practice
npm.cmd --prefix web run test:e2e -- teacher-workbench
# 使用 --with-operations 生成专用管理端演示库后执行
npm.cmd --prefix web run test:e2e -- operations-and-access
python -m pytest -q tests/unit/test_student_learning_api.py tests/unit/test_frontend_routes.py tests/unit/test_courseware.py tests/unit/test_d04_auth.py tests/unit/test_d04_rbac.py tests/unit/test_ta01_lesson_http.py tests/unit/test_semester_seed.py
```

## 素材

`src/assets/robotics-lab.webp` 是本阶段用 ImageGen 制作的合成封面。素材要求是写实校园工业实训车间、机械臂放在画面偏右、左侧留出文本区，无品牌标识和人脸。构建时随前端发布，用在首页、课程卡和登录页。
