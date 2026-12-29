import { expect, test, type Page } from '@playwright/test';
import { mkdir } from 'node:fs/promises';
import { join } from 'node:path';

async function login(page: Page, account: string) {
  await page.goto('/app/learn');
  await page.getByLabel('账号').fill(account);
  await page.getByLabel('密码', { exact: true }).fill('Test-Passw0rd!2026');
  await page.getByRole('button', { name: '登录', exact: true }).click();
  await expect(page.getByRole('heading', { name: '我的学习' })).toBeVisible();
}

async function openCourse(page: Page, name = /工业机器人操作与编程/) {
  await page.getByRole('link', { name }).click();
  await page.getByRole('navigation', { name: '课次目录' }).locator('a').first().click();
  await page.getByRole('link', { name: /进入课件课堂|查看课件状态/ }).click();
}

test('play courseware, keep a page note, change chapter, then resume after fresh login', async ({ page, browser, baseURL }) => {
  await login(page, 'student_a');
  await openCourse(page);
  const fullscreen = page.getByRole('button', { name: /切换全屏/ });
  await fullscreen.click();
  await expect.poll(() => page.evaluate(() => Boolean(document.fullscreenElement))).toBe(true);
  await fullscreen.click();
  await expect.poll(() => page.evaluate(() => Boolean(document.fullscreenElement))).toBe(false);
  await expect(page.getByRole('heading', { name: '认识机器人实训工位' })).toBeVisible();
  await page.getByRole('button', { name: /下一页/ }).click();
  await expect(page.getByRole('heading', { name: '上机前安全检查' })).toBeVisible();
  await expect(page.getByRole('heading', { name: '工位检查记录模板' })).toBeVisible();
  const room = page.url();
  await page.getByRole('tab', { name: '我的笔记' }).click();
  await page.getByLabel('第 2 页的私人笔记').fill('预约之前先核对工位。');
  await page.getByRole('button', { name: '保存笔记' }).click();
  await expect(page.getByRole('status')).toContainText('已保存');
  const dir = process.env.TRAININGOPS_SCREENSHOT_DIR;
  if (dir) {
    await mkdir(dir, { recursive: true });
    await page.getByRole('tab', { name: '教材与资料' }).click();
    await page.screenshot({ path: join(dir, 'classroom-courseware.png'), fullPage: true, animations: 'disabled' });
  }
  await page.reload();
  await expect(page.getByRole('heading', { name: '上机前安全检查' })).toBeVisible();
  await page.getByRole('tab', { name: '我的笔记' }).click();
  await expect(page.getByLabel('第 2 页的私人笔记')).toHaveValue('预约之前先核对工位。');
  await page.getByRole('navigation', { name: '课堂章节' })
    .getByRole('link', { name: /示教器操作与轨迹编程/ }).click();
  await expect(page.getByRole('heading', { name: '从任务要求拆出轨迹' })).toBeVisible();
  await page.getByRole('button', { name: /下一页/ }).click();
  await expect(page.getByRole('heading', { name: '记录关键点与动作' })).toBeVisible();

  await page.getByRole('button', { name: '退出登录' }).click();
  const fresh = await browser.newPage({ baseURL });
  try {
    await login(fresh, 'student_a');
    const resume = fresh.getByRole('link', { name: /继续学习/ });
    await resume.click();
    await expect(fresh.getByRole('heading', { name: '记录关键点与动作' })).toBeVisible();
  } finally { await fresh.close(); }
  const member = await browser.newPage({ baseURL });
  try {
    await login(member, 'student_c');
    await member.goto(room);
    await expect(member.getByRole('heading', { name: '认识机器人实训工位' })).toBeVisible();
    await member.getByRole('button', { name: /下一页/ }).click();
    await member.getByRole('tab', { name: '我的笔记' }).click();
    await expect(member.getByLabel('第 2 页的私人笔记')).toHaveValue('');
  } finally { await member.close(); }
});

test('mobile page retries failed saves, shows missing courseware and blocks the other class', async ({ page, browser, baseURL }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await login(page, 'student_a');
  await openCourse(page, /机器视觉质检/);
  await expect(page.getByText('本章暂无课件')).toBeVisible();
  const other = await browser.newPage({ baseURL });
  let otherRoom = '';
  try {
    await login(other, 'student_b');
    await openCourse(other, /机器人离线仿真实训/);
    await expect(other.getByRole('heading', { name: '建立离线仿真工作单元' })).toBeVisible();
    otherRoom = other.url();
  } finally { await other.close(); }
  await page.goto(otherRoom);
  await expect(page.getByText('你没有权限查看此课程')).toBeVisible();

  const menuBtn = page.getByRole('button', { name: /全部菜单/ });
  if (await menuBtn.isVisible()) await menuBtn.click();
  await page.getByRole('navigation', { name: '学习导航' }).getByRole('link', { name: '学习首页' }).click();
  await openCourse(page);
  const next = page.getByRole('button', { name: /下一页/ });
  const prev = page.getByRole('button', { name: /上一页/ });
  await expect(page.locator('.slide h2')).toBeVisible();
  if (await prev.isEnabled()) {
    await prev.click();
    await expect(page.getByRole('heading', { name: '认识机器人实训工位' })).toBeVisible();
  }
  await page.route('**/learning/reading', route => route.fulfill({ status: 503 }), { times: 1 });
  await next.click();
  await expect(page.getByText('保存失败，当前位置保留。')).toBeVisible();
  await expect(page.getByRole('heading', { name: '认识机器人实训工位' })).toBeVisible();
  await page.getByRole('button', { name: '重试保存' }).click();
  await expect(page.getByRole('heading', { name: '上机前安全检查' })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(390);
  if (process.env.TRAININGOPS_SCREENSHOT_DIR) {
    await page.screenshot({ path: join(process.env.TRAININGOPS_SCREENSHOT_DIR, 'classroom-mobile.png'), fullPage: true });
  }
});

test('two browser sessions preserve the latest page and keep a stale note as a draft', async ({ page, browser, baseURL }) => {
  await login(page, 'student_b');
  await openCourse(page, /机器人离线仿真实训/);
  await expect(page.getByRole('heading', { name: '建立离线仿真工作单元' })).toBeVisible();
  await expect(page.getByRole('button', { name: /下一页/ })).toBeEnabled();
  const stale = await browser.newPage({ baseURL });
  try {
    await login(stale, 'student_b');
    await stale.goto(page.url());
    await stale.getByRole('tab', { name: '我的笔记' }).click();
    await stale.getByLabel('第 1 页的私人笔记').fill('保留旧页草稿。');
    await page.getByRole('button', { name: /下一页/ }).click();
    await expect(page.getByRole('heading', { name: '验证仿真工作范围' })).toBeVisible();
    await stale.getByRole('button', { name: '保存笔记' }).click();
    await expect(stale.getByText('另一处会话已更新，已加载服务器位置。')).toBeVisible();
    await expect(stale.getByRole('heading', { name: '验证仿真工作范围' })).toBeVisible();
    await expect(stale.getByLabel('第 2 页的私人笔记')).toHaveValue('');
    await expect(stale.getByText('保留旧页草稿。')).toBeVisible();
    await stale.getByRole('button', { name: '保存到原页' }).click();
    await expect(stale.getByLabel('第 1 页的私人笔记')).toHaveValue('保留旧页草稿。');
  } finally { await stale.close(); }
});

test('unsaved notes survive cancelled history and chapter navigation', async ({ page }) => {
  await login(page, 'student_a');
  await page.getByRole('link', { name: /工业机器人操作与编程/ }).click();
  const course = page.url();
  await page.getByRole('link', { name: /进入课件课堂/ }).click();
  await page.getByRole('tab', { name: '我的笔记' }).click();
  const room = page.url();
  const note = page.getByLabel(/第 \d+ 页的私人笔记/);
  const original = await note.inputValue();
  await note.fill('尚未保存的课堂观察');
  const dialog = page.getByRole('dialog', { name: '当前笔记尚未保存' });

  await page.goBack();
  await expect(dialog).toBeVisible();
  await dialog.getByRole('button', { name: '留在本页' }).click();
  await expect(page).toHaveURL(room);
  await expect(note).toHaveValue('尚未保存的课堂观察');

  await page.getByRole('navigation', { name: '课堂章节' })
    .locator('a:not([aria-current])').first().click();
  await dialog.getByRole('button', { name: '留在本页' }).click();
  await expect(note).toHaveValue('尚未保存的课堂观察');

  await page.goBack();
  await dialog.getByRole('button', { name: '放弃修改并离开' }).click();
  await expect(page).toHaveURL(course);
  await page.goForward();
  await expect(page).toHaveURL(room);
  await page.getByRole('tab', { name: '我的笔记' }).click();
  await expect(note).toHaveValue(original);
});
