import { expect, test, type Page } from '@playwright/test';
import { mkdir } from 'node:fs/promises';
import { join } from 'node:path';

async function login(page: Page, account: string, path = '/app/teach') {
  await page.goto(path);
  await page.getByLabel('账号').fill(account);
  await page.getByLabel('密码', { exact: true }).fill('Test-Passw0rd!2026');
  await page.getByRole('button', { name: '登录', exact: true }).click();
}
const nav = (page: Page, label: string) => page.getByRole('navigation', { name: '教学导航' }).getByRole('link', { name: label, exact: true });

test('teacher publishes a lesson and sees student submission through to review', async ({ page, browser, baseURL }) => {
  test.setTimeout(75_000);
  await login(page, 'teacher_a');
  await expect(page.getByRole('heading', { name: '教师总览' })).toBeVisible();
  await nav(page, '班级与学生').click();
  await page.getByRole('link', { name: '查看班级名册' }).click();
  await page.getByLabel('已有学生账号').fill('student_empty');
  await page.getByRole('button', { name: '加入班级' }).click();
  await expect(page.getByRole('heading', { name: 'student_empty', exact: true })).toBeVisible();
  await nav(page, '课程课件').click();
  await page.getByRole('combobox', { name: '课程', exact: true }).selectOption({label: '工业机器人操作与编程'});
  await page.getByLabel('课次标题').fill('末端夹具检查课堂');
  await page.getByRole('button', { name: '创建课次' }).click();
  await page.getByLabel('课件来源').fill('教师编制演示课件');
  await page.getByLabel('页标题').fill('夹具连接检查');
  await page.getByLabel('页面正文').fill('对照工位记录确认夹具连接状态。');
  await page.getByRole('button', { name: '保存课件草稿' }).click();
  await expect(page.getByText('草稿修订 1 · 已发布修订 0')).toBeVisible();
  await page.getByRole('button', { name: '发布课件' }).click();
  await expect(page.getByText('草稿修订 1 · 已发布修订 1')).toBeVisible();
  await nav(page, '任务发布').click();
  await page.getByRole('combobox', { name: '课次' }).selectOption({label: '末端夹具检查课堂'});
  await page.getByLabel('任务名称').fill('夹具检查实训成果');
  await page.getByLabel('学习目标').fill('完成一份夹具连接状态记录');
  await page.getByLabel('实训步骤（每行一条）').fill('核对连接状态');
  await page.getByRole('button', { name: '保存任务草稿' }).click();
  const task = page.locator('article').filter({ hasText: '夹具检查实训成果' });
  await task.getByRole('button', { name: '发布到所选课次' }).click();
  await expect(task).toContainText('已发布');
  const version = (await task.locator('small').innerText()).trim();
  expect(version).toMatch(/^TV-/);

  const student = await browser.newPage({ baseURL });
  try {
    await login(student, 'student_a', '/app/learn');
    await student.getByRole('link', { name: /工业机器人操作与编程/ }).click();
    await student.getByRole('link', { name: /末端夹具检查课堂/ }).click();
    await student.getByRole('link', { name: /进入课件课堂/ }).click();
    await expect(student.getByRole('heading', { name: '夹具连接检查' })).toBeVisible();
    await student.goto('/app/learn/tasks/' + version);
    await student.getByRole('button', { name: '领取任务' }).click();
    const record = '夹具连接已核对，状态与任务要求一致。';
    const step = student.getByLabel('步骤 1 记录');
    await step.fill(record);
    await student.getByRole('button', { name: '提交实训' }).click();
    await expect(student.getByText(/无法直接提交/)).toBeVisible();
    await expect(student.getByRole('button', { name: '确认提交' })).toHaveCount(0);
    await student.getByRole('button', { name: '继续记录' }).click();
    await expect(step).toHaveValue(record);
    await student.getByRole('button', { name: '标记完成' }).click();
    await expect(student.getByText('步骤完成 1 / 1')).toBeVisible();
    await student.getByRole('button', { name: '提交实训' }).click();
    await student.getByRole('button', { name: '确认提交' }).click();
    await expect(student.getByText('已提交', { exact: true })).toBeVisible();

    await nav(page, '成果审核').click();
    const submission = page.locator('article').filter({hasText: '夹具检查实训成果'});
    await submission.getByRole('button', { name: '查看提交详情' }).click();
    await expect(submission).toContainText('锁定任务版本');
    await expect(submission).toContainText(record);
    await submission.getByRole('button', { name: '收起提交详情' }).click();
    await submission.getByLabel('审核反馈').fill('记录清晰，可以通过。');
    await submission.getByRole('button', { name: '审核通过' }).click();
    await expect(submission).toContainText('记录清晰，可以通过。');
    await student.reload();
    await expect(student.getByText('教师审核通过')).toBeVisible();
    await expect(student.getByText('记录清晰，可以通过。')).toBeVisible();
    const dir = process.env.TRAININGOPS_SCREENSHOT_DIR;
    if (dir) {
      await mkdir(dir, { recursive: true });
      await page.screenshot({ path: join(dir, 'teacher-reviews.png'), fullPage: true });
    }
  } finally { await student.close(); }
});

test('teacher cannot view the other class and can process a device repair', async ({ page }) => {
  await login(page, 'teacher_a', '/app/teach/classes/C2-SYN');
  await expect(page.getByText('此班级不在任课范围')).toBeVisible();
  await nav(page, '资源排期').click();
  const device = page.getByRole('combobox', { name: '筛选设备' });
  await device.selectOption('EQ-SYN-BUS-001');
  await page.getByLabel('报修说明').fill('教师工作台仿真报修');
  await page.getByRole('button', { name: '提交设备报修' }).click();
  await expect(device.locator('option', { hasText: '检修' })).toHaveCount(1);
  await nav(page, '异常工单').click();
  const ticket = page.locator('article').filter({hasText: '教师工作台仿真报修'});
  await ticket.getByRole('button', { name: '关闭工单' }).click();
  await expect(ticket).toContainText('已关闭');
});


test('teacher previews a plan, reopens its saved revision and explicitly publishes the reservation', async ({ page }) => {
  await login(page, 'teacher_a', '/app/teach/assistant');
  await page.getByRole('combobox', { name: '课次' }).selectOption({ label: '工作站与安全规范' });
  await page.getByLabel('日期', { exact: true }).fill('2030-04-10');
  await page.getByLabel('教学目标').fill('夹具检查课程排期');
  await page.getByRole('button', { name: '生成排期建议' }).click();
  await expect(page.getByText('已生成待审阅方案')).toBeVisible();
  await expect(page.getByRole('button', { name: '批准并发布排期' })).toHaveCount(0);
  await page.getByRole('button', { name: '保存为待批方案' }).click();
  await expect(page.getByText('方案已保存，等待批准')).toBeVisible();
  await page.reload();
  await page.getByRole('button', { name: '读取该修订' }).click();
  await page.getByRole('button', { name: '批准并发布排期' }).click();
  await expect(page.getByText(/夹具检查课程排期.*修订 1/)).toContainText('已发布');
  await nav(page, '资源排期').click();
  await page.getByLabel('预约日期').fill('2030-04-10');
  await expect(page.getByText(/2030-04-10 09:00/)).toBeVisible();
});
