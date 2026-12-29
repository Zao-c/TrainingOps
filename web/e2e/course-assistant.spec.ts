import { expect, test, type Page } from '@playwright/test';
import { mkdir } from 'node:fs/promises';
import { join } from 'node:path';

async function login(page: Page, user: string) {
  await page.goto('/app/learn');
  await page.getByLabel('账号').fill(user);
  await page.getByLabel('密码', { exact: true }).fill('Test-Passw0rd!2026');
  await page.getByRole('button', { name: '登录', exact: true }).click();
  await expect(page.getByRole('heading', { name: '我的学习' })).toBeVisible();
}

async function ask(page: Page, text: string) {
  await page.getByPlaceholder('输入你的课程问题').fill(text);
  await page.getByRole('button', { name: '发送问题' }).click();
}

test('chapter assistant follows up, opens the actual source, and isolates chapter context', async ({ page, browser, baseURL }) => {
  await login(page, 'student_a');
  await page.getByRole('link', { name: /工业机器人操作与编程/ }).click();
  await page.getByRole('navigation', { name: '课次目录' }).locator('a').first().click();
  await page.getByRole('link', { name: /进入课件课堂/ }).click();
  await page.getByRole('button', { name: /问课程助教/ }).click();
  await ask(page, '请解释上机前安全检查');
  const source = page.getByRole('link', { name: /上机前安全检查 · 第 2 页/ });
  await expect(source).toHaveCount(1);
  await ask(page, '具体一点');
  await expect(source).toHaveCount(2);
  const dir = process.env.TRAININGOPS_SCREENSHOT_DIR;
  if (dir) {
    await mkdir(dir, { recursive: true });
    await page.screenshot({ path: join(dir, 'course-assistant.png'), animations: 'disabled' });
  }
  await source.last().click();
  const citation = page.getByRole('region', { name: '课件出处' });
  await expect(citation.getByRole('heading', { name: /上机前安全检查 · 第 2 页/ })).toBeVisible();
  await expect(citation).toContainText('确认安全区内无人');
  const citeLink = page.url();
  await page.getByRole('navigation', { name: '课堂章节' }).getByRole('link', { name: /示教器操作与轨迹编程/ }).click();
  await page.getByRole('button', { name: /问课程助教/ }).click();
  await ask(page, '具体一点');
  await expect(page.getByText(/请补充/)).toBeVisible();
  await ask(page, '请解释记录关键点与动作');
  await expect(page.getByRole('link', { name: /记录关键点与动作 · 第 2 页/ })).toBeVisible();

  const other = await browser.newPage({ baseURL });
  try {
    await login(other, 'student_b');
    await other.goto(citeLink);
    await expect(other.getByText('你没有权限查看此课程')).toBeVisible();
  } finally { await other.close(); }
});

test('the dedicated assistant selects a course and opens accompanying materials', async ({ page }) => {
  await login(page, 'student_a');
  await page.getByRole('link', { name: '课程助教', exact: true }).click();
  await expect(page.getByRole('heading', { name: '课程 AI 助教' })).toBeVisible();
  await page.getByRole('combobox', { name: '选择课程' }).selectOption({ label: '工业机器人操作与编程' });
  await ask(page, '介绍工位检查记录模板');
  await page.getByRole('link', { name: /工位检查记录模板 · 配套资料/ }).click();
  const citation = page.getByRole('region', { name: '课件出处' });
  await expect(citation.getByRole('heading', { name: /工位检查记录模板/ })).toBeVisible();
  await expect(citation).toContainText('工位编号、检查项、检查人');
});
