import { expect, test, type Page } from '@playwright/test';
import { mkdir } from 'node:fs/promises';
import { join } from 'node:path';

async function login(page: Page, username: string, target = '/app/learn') {
  await page.goto(target);
  await page.getByLabel('账号').fill(username);
  await page.getByLabel('密码', { exact: true }).fill('Test-Passw0rd!2026');
  await page.getByRole('button', { name: '登录', exact: true }).click();
}
const nav = (page: Page, name: string) => page.getByRole('navigation', { name: '学习导航' }).getByRole('link', { name, exact: true });

test('courseware, assistant and three roles complete one real practice booking', async ({ page, browser, baseURL }) => {
  test.setTimeout(60_000);
  await login(page, 'student_a');
  await page.getByRole('link', { name: /工业机器人操作与编程/ }).click();
  await page.getByRole('navigation', { name: '课次目录' }).locator('a').first().click();
  await page.getByRole('link', { name: /进入课件课堂/ }).click();
  const firstSlide = page.getByRole('heading', { name: '认识机器人实训工位' });
  const secondSlide = page.getByRole('heading', { name: '上机前安全检查' });
  await expect(firstSlide.or(secondSlide)).toBeVisible();
  if (await firstSlide.isVisible()) await page.getByRole('button', { name: '下一页' }).click();
  await expect(secondSlide).toBeVisible();
  await page.reload();
  await expect(secondSlide).toBeVisible();
  await page.getByRole('button', { name: '问课程助教' }).click();
  await page.getByPlaceholder('输入你的课程问题').fill('请解释上机前安全检查');
  await page.getByRole('button', { name: '发送问题' }).click();
  await page.getByRole('link', { name: /上机前安全检查 · 第 2 页/ }).click();
  await expect(page.getByRole('region', { name: '课件出处' })).toContainText('确认安全区内无人');
  await nav(page, '实训任务').click();
  await page.getByRole('link', { name: '搬运节拍与程序调试' }).click();
  const taskUrl = page.url();
  await page.getByRole('button', { name: '领取任务' }).click();
  await expect(page.getByText('步骤完成 0 / 2')).toBeVisible();
  await page.getByLabel('步骤 1 记录').fill('已核对模拟工位的安全状态');
  await page.getByRole('button', { name: '标记完成' }).first().click();
  await expect(page.getByText('步骤完成 1 / 2')).toBeVisible();
  await page.getByRole('link', { name: '预约设备' }).click();
  await page.getByLabel('设备', { exact: true }).selectOption('EQ-SYN-BUS-001');
  await page.getByLabel('预约日期').fill('2030-04-08');
  await page.getByRole('button', { name: '查询可用性' }).click();
  await expect(page.getByText('当前时段可预约')).toBeVisible();
  await page.getByRole('button', { name: '提交预约' }).click();
  const row = page.locator('article').filter({ hasText: 'EQ-SYN-BUS-001' });
  await expect(row).toContainText('待审批');
  const id = await row.getByRole('heading').innerText();

  const teacher = await browser.newPage({ baseURL });
  const classmate = await browser.newPage({ baseURL });
  const admin = await browser.newPage({ baseURL });
  try {
    await login(teacher, 'teacher_a', '/app/teach/approvals');
    await expect(teacher.getByRole('heading', { name: '实训审批与核验' })).toBeVisible();
    const teacherRow = teacher.locator('article').filter({ hasText: id });
    await teacherRow.getByRole('button', { name: '批准预约' }).click();
    await expect(teacherRow).toContainText('已批准');
    await page.reload();
    const booking = page.locator('article').filter({ hasText: id });
    await booking.getByRole('button', { name: '登记开始' }).click();
    await expect(booking).toContainText('使用中');
    await booking.getByRole('button', { name: '登记结束' }).click();
    await booking.getByRole('button', { name: '释放设备' }).click();
    await expect(booking).toContainText('已释放');
    const dir = process.env.TRAININGOPS_SCREENSHOT_DIR;
    if (dir) {
      await mkdir(dir, { recursive: true });
      await page.screenshot({ path: join(dir, 'practice-booking.png'), fullPage: true, animations: 'disabled' });
    }

    await page.goto(taskUrl);
    await page.getByRole('link', { name: '上报实训异常' }).click();
    await page.getByLabel('现场描述').fill('仿真工位提示连接异常，已报告现场教师。');
    await page.getByRole('button', { name: '预览上报' }).click();
    await expect(page.getByText('上报预览，请确认现场描述')).toBeVisible();
    await expect(page.getByText('暂无上报记录')).toBeVisible();
    await page.getByRole('button', { name: '确认上报' }).click();
    const report = page.locator('article').filter({ hasText: '仿真工位提示连接异常' });
    await expect(report).toContainText('待教师核验');
    await teacher.reload();
    const teacherReport = teacher.locator('article').filter({ hasText: '仿真工位提示连接异常' });
    await teacherReport.getByRole('button', { name: '核验通过' }).click();
    await expect(teacherReport).toContainText('教师已核验');
    if (dir) await teacher.screenshot({ path: join(dir, 'practice-teacher.png'), fullPage: true, animations: 'disabled' });
    await page.reload();
    await expect(report).toContainText('学生自报');
    await expect(report).toContainText('教师已核验');

    await page.goto(taskUrl);
    await page.getByRole('button', { name: '标记完成' }).click();
    await expect(page.getByText('步骤完成 2 / 2')).toBeVisible();
    await page.getByRole('button', { name: '提交实训' }).click();
    await page.getByRole('button', { name: '确认提交' }).click();
    await expect(page.getByText('已提交', { exact: true })).toBeVisible();
    await page.reload();
    await expect(page.getByText('已提交', { exact: true })).toBeVisible();
    await expect(page.getByText('已核对模拟工位的安全状态')).toBeVisible();
    await login(classmate, 'student_c');
    await nav(classmate, '设备预约').click();
    await expect(classmate.getByText('暂无预约')).toBeVisible();
    await expect(classmate.getByText(id, { exact: true })).toHaveCount(0);

    await login(admin, 'admin_a', '/app/manage/equipment?class_id=C1-SYN&mode=usage');
    const used = admin.getByRole('row').filter({ hasText: id });
    await expect(used).toContainText('已释放');
    await used.getByRole('link', { name: id, exact: true }).click();
    await expect(admin.getByRole('heading', { name: id + ' 的操作记录' })).toBeVisible();
    for (const action of ['提交预约', '批准预约', '开始用机', '释放设备']) {
      await expect(admin.getByText(action, { exact: true })).toBeVisible();
    }
    if (dir) await admin.screenshot({ path: join(dir, 'practice-management-audit.png'), fullPage: true, animations: 'disabled' });
  } finally { await teacher.close(); await classmate.close(); await admin.close(); }
});


test('student, teacher and admin entry points fit a phone viewport', async ({ browser, baseURL }) => {
  for (const role of [
    { user: 'student_a', route: '/app/learn', heading: '我的学习' },
    { user: 'teacher_a', route: '/app/teach', heading: '教师总览' },
    { user: 'admin_a', route: '/app/manage', heading: '运营总览' },
  ]) {
    const page = await browser.newPage({ baseURL, viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });
    try {
      await login(page, role.user, role.route);
      await expect(page.getByRole('heading', { name: role.heading, exact: true })).toBeVisible();
      if (role.user === 'admin_a') {
        const chart = page.locator('.manage-chart canvas').first();
        await expect(chart.or(page.getByText('此范围暂无预约或用机记录'))).toBeVisible();
      }
      await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
      const dir = process.env.TRAININGOPS_SCREENSHOT_DIR;
      if (dir) {
        await mkdir(dir, { recursive: true });
        await page.screenshot({ path: join(dir, role.user + '-mobile.png'), animations: 'disabled' });
      }
    } finally {
      await page.close();
    }
  }
});
