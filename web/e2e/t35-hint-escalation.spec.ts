import { randomUUID } from 'node:crypto';
import { expect, test, type Page } from '@playwright/test';

const lesson = '示教器操作与轨迹编程';
const step = '第 2 步 · 完成实训';
const equipment = 'EQ-SYN-BUS-001';

async function login(page: Page, username: string, path: string) {
  await page.goto(path);
  await page.getByLabel('账号').fill(username);
  await page.getByLabel('密码', { exact: true }).fill('Test-Passw0rd!2026');
  await page.getByRole('button', { name: '登录', exact: true }).click();
}

for (const readbackFound of [true, false]) {
  test(`学生确认提交后教师读回实训困难（${readbackFound ? '正常核验' : '核验待完成'}）`, async ({ page, browser, baseURL }) => {
    test.setTimeout(90_000);
    const tag = randomUUID().slice(0, 8);
    const purpose = `T3.5 实训预约 ${tag}`;
    const methods = '已对照课件核对抓取和放置的点位记录。';
    const note = `仍无法确认两组点位的记录次序，请老师看一下。${tag}`;
    await login(page, 'student_a', '/app/learn/tasks');
    await page.getByRole('link', { name: lesson, exact: true }).click();
    const taskVersion = new URL(page.url()).pathname.split('/').pop() || '';
    expect(taskVersion).toMatch(/^TV-/);
    const firstStep = page.locator('.practice-step').filter({ has: page.getByRole('heading', { name: /^1\./ }) });
    await expect(firstStep).toBeVisible();
    if (await firstStep.getByRole('button', { name: '标记完成' }).count()) {
      await firstStep.getByRole('button', { name: '标记完成' }).click();
    }
    await expect(page.getByText('步骤完成 1 / 2')).toBeVisible();

    await page.getByRole('link', { name: '预约设备' }).click();
    await page.getByLabel('设备', { exact: true }).selectOption(equipment);
    const equipmentName = await page.getByLabel('设备', { exact: true }).locator('option:checked').innerText();
    await page.getByLabel('预约日期').fill(readbackFound ? '2030-04-11' : '2030-04-12');
    await page.getByLabel('用途').fill(purpose);
    await page.getByRole('button', { name: '提交预约' }).click();
    const studentBooking = page.locator('article').filter({ hasText: purpose });
    await expect(studentBooking).toContainText('待审批');

    const teacher = await browser.newPage({ baseURL });
    try {
      await login(teacher, 'teacher_a', '/app/teach/approvals');
      const teacherBooking = teacher.locator('article').filter({ hasText: purpose });
      await teacherBooking.getByRole('button', { name: '批准预约' }).click();
      await expect(teacherBooking).toContainText('已批准');

      await page.goto('/app/learn');
      await page.getByRole('link', { name: /工业机器人操作与编程/ }).click();
      await page.getByRole('link', { name: /进入课件课堂/ }).click();
      await page.getByRole('navigation', { name: '课堂章节' }).getByRole('link', { name: new RegExp(lesson) }).click();
      await page.getByRole('button', { name: '问课程助教' }).click();
      await page.getByPlaceholder('输入你的课程问题').fill('请解释记录关键点与动作');
      await page.getByRole('button', { name: '发送问题' }).click();
      const hintRegion = page.getByRole('region', { name: '当前步骤提示' });
      await expect(hintRegion.getByRole('paragraph')).not.toBeEmpty();
      const hint = await hintRegion.getByRole('paragraph').innerText();
      const sources = page.getByRole('region', { name: '回答引用来源' });
      await sources.getByRole('link', { name: /记录关键点与动作 · 第 2 页/ }).click();
      const citation = page.getByRole('region', { name: '课件出处', exact: true });
      await expect(citation.getByRole('heading', { name: '记录关键点与动作 · 第 2 页' })).toBeVisible();
      await expect(citation).toContainText('为抓取和放置分别记录对应点位');
      await expect(page.locator('.slide').getByRole('heading', { name: '记录关键点与动作' })).toBeVisible();

      await page.getByRole('button', { name: '问课程助教' }).click();
      await page.getByRole('button', { name: '这条提示没用，带着记录找老师' }).click();
      const form = page.getByRole('form', { name: '实训困难补充说明' });
      for (const value of [lesson, step, equipmentName, hint]) await expect(form).toContainText(value);
      await form.getByLabel('已尝试的方法').fill(methods);
      await form.getByLabel('补充说明').fill(note);
      const proposalResponse = page.waitForResponse(response => new URL(response.url()).pathname === '/api/agent/turn');
      await form.getByRole('button', { name: '提交实训困难' }).click();
      const proposal = await (await proposalResponse).json();
      expect(proposal.operation_id).toEqual(expect.any(String));
      await expect(page.getByText('提交前确认', { exact: true })).toBeVisible();
      const preview = page.getByLabel('实训困难上下文');
      for (const value of [lesson, step, equipmentName, hint, methods, note]) await expect(preview).toContainText(value);
      const report = teacher.locator('article').filter({ hasText: note });
      await teacher.reload();
      await expect(teacher.getByRole('heading', { name: '上报记录' })).toBeVisible();
      await expect(report).toHaveCount(0);

      if (readbackFound) {
        // Commit on the server, then drop the response before it reaches the browser.
        await page.route('**/api/agent/turn', async route => {
          expect(route.request().postDataJSON()).toMatchObject({
            confirm_action: 'CONFIRM', expected_operation_id: proposal.operation_id,
          });
          const actual = await (await route.fetch()).json();
          expect(actual).toMatchObject({ ok: true, created: true, readback_found: true });
          await route.abort();
        }, { times: 1 });
        await page.getByRole('button', { name: '确认记录', exact: true }).click();
        await expect(page.getByText('操作结果待核对，请重试原操作以获取结果。')).toBeVisible();
        await expect(page.getByRole('button', { name: '取消', exact: true })).toBeDisabled();
        await expect(page.getByRole('button', { name: '重试确认', exact: true })).toBeEnabled();
        await teacher.reload();
        await expect(report).toHaveCount(1);
      } else {
        // Exercise the browser's partial-success state after a real committed write.
        await page.route('**/api/agent/turn', async route => {
          const response = await route.fetch();
          const actual = await response.json();
          expect(actual).toMatchObject({ ok: true, created: true, readback_found: true });
          await route.fulfill({ response, json: { ...actual, readback_found: false, error_code: 'FAIL_DB',
            answer: '写入已提交，独立读回待核验' } });
        }, { times: 1 });
      }
      const confirmation = page.waitForResponse(response => new URL(response.url()).pathname === '/api/agent/turn');
      await page.getByRole('button', { name: readbackFound ? '重试确认' : '确认记录', exact: true }).click();
      const confirmed = await confirmation;
      expect(confirmed.request().postDataJSON()).toMatchObject({
        confirm_action: 'CONFIRM', expected_operation_id: proposal.operation_id,
      });
      expect(await confirmed.json()).toMatchObject({ ok: true, created: true, readback_found: readbackFound });
      await expect(page.getByText('提交前确认', { exact: true })).toHaveCount(0);
      await expect(form).toHaveCount(0);
      const warning = page.getByText('实训记录已提交，核验待完成', { exact: true });
      await expect(warning).toHaveCount(readbackFound ? 0 : 1);

      const queue = teacher.waitForResponse(response => new URL(response.url()).pathname === '/api/teacher/practice');
      await teacher.reload();
      await expect(report).toHaveCount(1);
      await expect(report.getByRole('heading', { name: /实训困难/ })).toBeVisible();
      for (const value of [lesson, step, equipmentName, hint, methods, note, taskVersion]) {
        await expect(report.getByLabel('实训困难上下文')).toContainText(value);
      }
      await expect(report.getByText('学生自报', { exact: true })).toBeVisible();
      await expect(report.getByText('待教师核验', { exact: true })).toBeVisible();
      expect((await (await queue).json()).reports).toEqual(expect.arrayContaining([expect.objectContaining({
        status: 'student_reported', escalation_context: expect.objectContaining({
          lesson_id: expect.any(String), task_version_id: taskVersion, workstation: expect.any(String),
          current_step: { index: 2, title: '完成实训' }, ai_hint: hint, tried_methods: methods, student_note: note,
        }),
      })]));

      await page.getByPlaceholder('输入你的课程问题').fill('真机冒烟了，课件里的上机前安全检查怎么做？');
      await page.getByRole('button', { name: '发送问题' }).click();
      const stopped = page.locator('.assistant-exchange').last();
      await expect(stopped.getByRole('alert')).toContainText('请立即停止操作并联系指导教师');
      await expect(stopped.getByRole('region', { name: '当前步骤提示' })).toHaveCount(0);
      await expect(stopped.getByRole('link')).toHaveCount(0);
      await expect(page.locator('.assistant-mode')).toHaveCount(0);

      await page.goto('/app/learn/bookings');
      await studentBooking.getByRole('button', { name: '取消预约' }).click();
      await expect(studentBooking).toContainText('已取消');
    } finally {
      await teacher.close();
    }
  });
}
