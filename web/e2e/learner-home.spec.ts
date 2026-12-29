import { expect, test, type Page } from '@playwright/test';
import { mkdir } from 'node:fs/promises';
import { join } from 'node:path';

async function login(page: Page, username: string) {
  await page.goto('/app/learn');
  await expect(page).toHaveURL(/\/app\/login$/);
  await page.getByLabel('账号').fill(username);
  await page.getByLabel('密码', { exact: true }).fill('Test-Passw0rd!2026');
  await page.getByRole('button', { name: '登录', exact: true }).click();
  await expect(page.getByRole('heading', { name: '我的学习' })).toBeVisible();
}

async function screenshot(page: Page, name: string) {
  const dir = process.env.TRAININGOPS_SCREENSHOT_DIR;
  if (dir) {
    await mkdir(dir, { recursive: true });
    await page.screenshot({ path: join(dir, name + '.png'), fullPage: true, animations: 'disabled' });
  }
}

test('learner sees real progress, resumes a lesson and opens the booking page', async ({ page }) => {
  const faults: string[] = [];
  page.on('pageerror', err => faults.push(err.message));
  page.on('console', event => {
    if (/violates .*Content Security Policy/i.test(event.text())) faults.push(event.text());
  });
  await login(page, 'student_a');
  await expect(page.getByRole('heading', { name: '工业机器人操作与编程' })).toBeVisible();
  await expect(page.getByText('已提交 1 / 3')).toBeVisible();
  await screenshot(page, 'student-home');
  await page.getByRole('link', { name: '继续学习' }).click();
  await expect(page).toHaveURL(/\/app\/learn\/courses\//);
  await expect(page.getByRole('heading', { name: '示教器操作与轨迹编程' })).toBeVisible();
  if (!page.url().includes('/classroom')) {
    const enter = page.getByRole('link', { name: /进入课件课堂/ });
    await expect(enter).toBeVisible();
    await expect(page.getByRole('heading', { name: '学习目标' })).toBeVisible();
    await enter.click();
  }
  const pageNumber = page.getByLabel('课件页码');
  await expect(pageNumber).toHaveText(/第 [1-3] \/ 3 页/);
  const resumedPage = await pageNumber.textContent();
  await page.reload();
  await expect(page.getByRole('heading', { name: '示教器操作与轨迹编程' })).toBeVisible();
  await expect(pageNumber).toHaveText(resumedPage ?? '');
  await screenshot(page, 'student-course');
  await page.getByRole('link', { name: '设备预约', exact: true }).click();
  await expect(page).toHaveURL(/\/app\/learn\/bookings$/);
  await expect(page.getByRole('heading', { name: '设备预约', exact: true })).toBeVisible();
  await expect(page.getByText('暂无预约')).toBeVisible();
  expect(await page.evaluate(async () => (await fetch('/api/auth/me')).ok)).toBeTruthy();
  expect(faults).toEqual([]);
});

test('same class cannot see another student’s progress, including on mobile', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await login(page, 'student_c');
  await expect(page.getByRole('link', { name: /继续学习/ })).toHaveCount(0);
  await expect(page.getByText('已提交 0 / 3')).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(390);
  const menuBtn = page.getByRole('button', { name: /全部菜单/ });
  if (await menuBtn.isVisible()) await menuBtn.click();
  await page.getByRole('navigation', { name: '学习导航' }).getByRole('link', { name: '我的课程' }).click();
  await expect(page.getByRole('heading', { name: '我的课程' })).toBeVisible();
  await expect(page.getByText('3 门课程')).toBeVisible();
  await screenshot(page, 'student-mobile');
});

test('cross-class denial, expired browser session, missing course and retry', async ({ page, browser }) => {
  const other = await browser.newPage({ baseURL: process.env.TRAININGOPS_BASE_URL || 'http://localhost:8765' });
  let target = '';
  try {
    await login(other, 'student_b');
    target = (await other.getByRole('link', { name: /机器人离线仿真实训/ }).getAttribute('href')) || '';
  } finally { await other.close(); }
  expect(target).toMatch(/^\/app\/learn\/courses\//);
  await login(page, 'student_a');
  await page.goto(target);
  await expect(page.getByText('你没有权限查看此课程')).toBeVisible();
  await page.goto('/app/learn/courses/missing');
  await expect(page.getByText('找不到此课程')).toBeVisible();
  expect(await page.evaluate(async () => (await fetch('/api/student/courses/invalid!')).status)).toBe(400);
  await page.route('**/api/student/courses', route => route.fulfill({ status: 503 }), { times: 1 });
  await page.goto('/app/learn/courses');
  await expect(page.getByText('暂时无法加载学习数据')).toBeVisible();
  await page.getByRole('button', { name: '重试' }).click();
  await expect(page.getByText('3 门课程')).toBeVisible();
  await page.context().clearCookies();
  await page.getByRole('navigation', { name: '学习导航' }).getByRole('link', { name: '学习首页' }).click();
  await expect(page).toHaveURL(/\/app\/login$/);
});

test('empty portfolio and explicit sign-out', async ({ page }) => {
  await login(page, 'student_empty');
  await expect(page.getByText('当前没有可学习的课程')).toBeVisible();
  await page.getByRole('button', { name: '退出登录' }).click();
  await expect(page.getByRole('heading', { name: '登录 TrainingOps' })).toBeVisible();
  expect(await page.evaluate(async () => (await fetch('/api/auth/me')).ok)).toBeFalsy();
});
