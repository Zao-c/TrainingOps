import { expect, test, type Page } from '@playwright/test';
import { mkdir } from 'node:fs/promises';
import { join } from 'node:path';

async function login(page: Page, name: string, path = '/app/manage') {
  await page.goto(path);
  await page.getByLabel('账号').fill(name);
  await page.getByLabel('密码', { exact: true }).fill('Test-Passw0rd!2026');
  await page.getByRole('button', { name: '登录', exact: true }).click();
}

const menu = (page: Page, name: string) =>
  page.getByRole('navigation', { name: '管理导航' }).getByRole('link', { name, exact: true });

test('management chart, question and booking audit read the same business records', async ({ page }) => {
  await login(page, 'admin_a');
  await expect(page.getByRole('heading', { name: '运营总览' })).toBeVisible();
  await expect(page.locator('.manage-chart canvas').first()).toBeVisible();
  const dir = process.env.TRAININGOPS_SCREENSHOT_DIR;
  if (dir) {
    await mkdir(dir, { recursive: true });
    await page.screenshot({ path: join(dir, 'management-overview.png'), fullPage: true, animations: 'disabled' });
  }

  const { totals } = await page.evaluate(() => fetch('/api/teacher/ops/equipment?class_id=C1-SYN')
    .then(response => response.json()));
  expect(totals.usage).toBeGreaterThan(0);
  await menu(page, '运营问数').click();
  await page.getByLabel('问题', { exact: true }).fill('C1-SYN 这个班预约几笔、实际使用几次？');
  await page.getByRole('button', { name: '查询', exact: true }).click();
  await expect(page.getByText(`预约 ${totals.bookings} 笔，实际使用 ${totals.usage} 次`, { exact: false })).toBeVisible();
  await page.getByRole('link', { name: '用机明细' }).click();
  await expect(page).toHaveURL(/class_id=C1-SYN.*mode=usage/);
  const usage = page.getByRole('link', { name: /^USE-/ }).first();
  await expect(usage).toBeVisible();
  const id = await usage.innerText();
  await page.reload();
  await page.getByRole('link', { name: id, exact: true }).click();
  await expect(page.getByRole('heading', { name: id + ' 的操作记录' })).toBeVisible();
  for (const action of ['提交预约', '批准预约', '开始用机']) {
    await expect(page.getByText(action, { exact: true })).toBeVisible();
  }
  if (dir) await page.screenshot({ path: join(dir, 'management-booking-audit.png'), fullPage: true, animations: 'disabled' });

  await menu(page, '设备运营').click();
  await page.getByLabel('开始日期').fill('2026-09-07');
  await page.getByLabel('结束日期').fill('2026-09-07');
  await page.getByRole('button', { name: '应用日期' }).click();
  await expect(page).toHaveURL(/date_from=2026-09-07.*date_to=2026-09-07/);
  await expect(page.getByText('查看每日数据')).toBeVisible();
  await page.getByText('查看每日数据').click();
  await expect(page.getByRole('row').filter({ hasText: '2026-09-07' }).first()).toBeVisible();
  await menu(page, '任务完成率').click();
  await expect(page.getByText('范围内完成率', { exact: false })).toBeVisible();
  await page.getByRole('button', { name: '展开行' }).first().click();
  await expect(page.getByRole('link', { name: /^TV-/ }).first()).toBeVisible();
  await menu(page, '维修与异常').click();
  await expect(page.getByRole('link', { name: /^TK-/ }).first()).toBeVisible();

  await menu(page, '运营问数').click();
  await page.getByLabel('问题', { exact: true }).fill('删除所有班的预约');
  await page.getByRole('button', { name: '查询', exact: true }).click();
  await expect(page.getByRole('heading', { name: '请求已拒绝' })).toBeVisible();
  await expect(page.getByRole('link', { name: '预约明细' })).toHaveCount(0);
});

test('course access requires confirmation and withdrawal remains auditable', async ({ page }) => {
  await login(page, 'admin_a', '/app/manage/access');
  await expect(page.getByRole('heading', { name: '资料权限' })).toBeVisible();
  await page.getByRole('combobox', { name: '授权班级' }).click();
  await page.getByText('C2-SYN', { exact: true }).last().click();
  await page.getByRole('combobox', { name: '资料课程' }).click();
  await page.getByText('ELEC', { exact: true }).last().click();
  await page.getByRole('button', { name: '新增授权' }).click();
  await expect(page.getByRole('dialog', { name: '确认新增授权' })).toBeVisible();
  await page.getByRole('button', { name: '确认操作' }).click();
  await expect(page.getByText('授权已生效', { exact: true })).toBeVisible();
  await page.getByRole('row').filter({ hasText: /C2-SYN.*ELEC/ }).getByRole('button', { name: '撤销' }).click();
  await page.getByRole('button', { name: '确认操作' }).click();
  await expect(page.getByText('授权已撤销', { exact: true })).toBeVisible();
  await page.getByRole('link', { name: /^GRC-/ }).click();
  await expect(page.getByText('授予课程资料访问权', { exact: true })).toBeVisible();
  await expect(page.getByText('撤销课程资料访问权', { exact: true })).toBeVisible();
});

test('switching from an admin session removes management access for a student and teacher', async ({ page }) => {
  await login(page, 'admin_a', '/app/manage/audit');
  await expect(page.getByRole('heading', { name: '操作审计' })).toBeVisible();
  await page.getByRole('button', { name: '退出登录' }).click();
  await login(page, 'student_a');
  await expect(page.getByRole('navigation', { name: '学习导航' })).toBeVisible();
  await page.goto('/app/manage/audit');
  await expect(page.getByText('此入口供管理员使用')).toBeVisible();
  expect(await page.evaluate(() => fetch('/api/admin/grants').then(response => response.status))).toBe(403);
  await page.getByRole('button', { name: '退出登录' }).click();
  await login(page, 'teacher_a');
  await expect(page.getByRole('navigation', { name: '教学导航' })).toBeVisible();
  expect(await page.evaluate(() => fetch('/api/admin/grants').then(response => response.status))).toBe(403);
  expect(await page.evaluate(() => fetch('/api/teacher/ops/trends?class_id=C2-SYN').then(response => response.status))).toBe(403);
});
