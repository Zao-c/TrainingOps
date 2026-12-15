# 参与 TrainingOps

## 选择一个可验证的改动

先读 [项目入口](README.md) 和 [系统架构](docs/ARCHITECTURE.md)。复现缺陷时写出角色、起始数据、操作和预期结果。新增功能请说明谁遇到了什么问题，以及怎样判断改动有用。小型文档修正可以直接提 PR。

所有公开材料使用合成数据。请勿粘贴真实学生信息、课件、连接串、会话令牌或完整日志。涉及安全或隐私的问题请先通过维护者提供的私密渠道沟通，避免公开披露细节。业务边界见 [安全说明](docs/SECURITY.md)。

## 建立本地环境

以下 Bash 命令从仓库根目录执行。使用独立虚拟环境，CI 的参考版本为 Python 3.9 和 Node.js 24。只修改后端时可跳过前端安装。

```bash
git switch -c fix/classroom-navigation
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
npm --prefix web ci
```

按[测试指南](tests/README.md)选择覆盖改动的最小测试集。修复缺陷时尽量先写出能在原版本失败的用例，再记录修复后的结果。涉及资源互斥或数据迁移时，提供 PostgreSQL 验证。涉及角色切换时，分别检查允许与拒绝的路径。

## 提交供评审的证据

- 让一个 PR 回答一个主要问题。写明用户影响、关键取舍、复现方式和撤回方案。尚未执行的验证请标明原因。
- 修改 API、存储边界或确认流程时，参考 [ADR 索引](docs/adr/README.md)，在 PR 中列出备选方案和决策依据。候选方案应保留其评审状态。
- 性能数据附上提交号、机器规格、数据量、并发、成功及冲突数、分位延迟和一致性检查。合成压测与真实试用分别报告。
- 提交前用 `git diff --cached --check` 和 `git diff --cached --stat` 核对暂存区。不要提交测试数据库、凭据、浏览器会话或临时截图。

## 记录版本

用户可感知的变化写入 [变更记录](CHANGELOG.md) 的「未发布」部分。准备发布时，维护者核对目标提交的 CI、升级与恢复步骤，把已合并条目归入对应版本并关联 tag。仅在实际发布后填写发布日期。
