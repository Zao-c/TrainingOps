import { useCallback, useRef, useState, type ReactNode } from 'react';
import { Alert, Button, Calendar, Empty, Input, Statistic, Tag } from 'antd';
import { Link, useParams } from 'react-router-dom';
import { ApiError } from '../../api/client';
import { teacher, type Assets, type BacklogStatus, type Course, type Lesson, type Deck,
  type DeckMaterial, type DeckPage, type Plan } from '../../api/teacher';
import { practice } from '../../api/practice';
import { useResource } from '../../app/useResource';
import { Loading } from '../learning/components';
import { IncidentKpis, readStationDirectory, reportStatus } from '../incidents/IncidentKpis';
import { TeacherApprovals, TeacherReportQueue } from '../student/PracticePages';
import './workspace.css';

import { teacherNav } from './nav';

type Props = { recheckSession: () => Promise<void> };
const rows = (children: ReactNode) => <div className="practice-list">{children}</div>;
const panel = (children: ReactNode) => <section className="surface practice-panel">{children}</section>;
const selectLesson = (lessons: Lesson[], value: string, change: (id: string) => void) =>
  <label>课次<select aria-label="课次" value={value} onChange={e => change(e.target.value)}>
    <option value="">选择课次</option>
    {lessons.map(l => <option key={l.lesson_id} value={l.lesson_id}>{l.title}</option>)}
  </select></label>;

function useAction() {
  const lock = useRef(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  async function run(action: () => Promise<string | void>) {
    if (lock.current) return;
    lock.current = true;
    setBusy(true); setError(''); setNotice('');
    try { setNotice((await action()) || ''); }
    catch (err) { setError(err instanceof ApiError ? err.detail || '请求失败' : err instanceof Error ? err.message : '请求失败'); }
    finally { lock.current = false; setBusy(false); }
  }
  return { busy, run, feedback: <>{error && <Alert type="error" showIcon message={error} />}
    {notice && <Alert type="success" showIcon message={notice} />}</> };
}

function ReadFailure({ error, retry }: { error: unknown; retry: () => void }) {
  return <Alert type="warning" showIcon message={error instanceof ApiError && error.status === 403
    ? '此班级不在任课范围' : '暂时无法读取数据'} action={<Button onClick={retry}>重试</Button>} />;
}

export default function Workspace(props: Props) {
  const { section = '', classId } = useParams();
  const { result, retry } = useResource('teacher-classes', teacher.classes);
  const [selected, setSelected] = useState('');
  if (!result) return <Loading />;
  if ('error' in result) return <ReadFailure error={result.error} retry={retry} />;
  const classes = result.data.classes;
  if (!classes.length) return <Empty description="当前没有任课班级" />;
  if (classId && !classes.includes(classId)) return <Alert type="warning" showIcon message="此班级不在任课范围" />;
  const cid = classId || (classes.includes(selected) ? selected : classes[0]);
  const name = teacherNav[section];
  if (name === undefined) return <Alert type="warning" message="此教师页面不存在" />;
  return <>
    <header className={section === 'incidents' ? 'page-title teacher-incident-heading' : 'page-title'}>
      <h1>{name}</h1>
      {section !== 'bookings' && <div className="teacher-class-filter">
        {classId ? <Link to="/teach/classes">返回班级与学生</Link> :
          <label>任课班级<select aria-label="任课班级" value={cid} onChange={e => setSelected(e.target.value)}>
            {classes.map(id => <option key={id}>{id}</option>)}</select></label>}
      </div>}
    </header>
    {section === 'bookings' ? <TeacherApprovals {...props} compact mode="bookings" /> :
      <ClassView key={section + cid} section={section} cid={cid} detail={Boolean(classId)} {...props} />}
  </>;
}

function ClassView({ section, cid, detail, recheckSession }: Props & { section: string; cid: string; detail: boolean }) {
  if (section === 'classes') return <Roster cid={cid} detail={detail} />;
  if (section === 'library') return <Library cid={cid} />;
  if (section === 'incidents') return <TeacherIncidents cid={cid} />;
  if (['courses', 'tasks', 'plans', 'assistant'].includes(section)) return <CourseViews cid={cid} section={section} />;
  return <FactsView cid={cid} section={section} recheckSession={recheckSession} />;
}
function Roster({ cid, detail }: { cid: string; detail: boolean }) {
  const load = useCallback(() => teacher.roster(cid), [cid]);
  const { result, retry } = useResource(cid, load);
  const action = useAction();
  const [username, setUsername] = useState('');
  if (!result) return <Loading />;
  if ('error' in result) return <ReadFailure error={result.error} retry={retry} />;
  const students = result.data.students;
  return <>
    {!detail ? panel(<><h2>{cid}</h2><p>在册学生 {students.length} 人</p>
      <Link to={'/teach/classes/' + cid}>查看班级名册</Link></>) : <>
      {panel(<><h2>{cid} 班级名册</h2>
        <label>已有学生账号<Input value={username} onChange={e => setUsername(e.target.value)} maxLength={128} /></label>
        <Button type="primary" disabled={action.busy || !username.trim()} onClick={() => void action.run(async () => {
          const outcome = await teacher.enroll(cid, username.trim());
          setUsername(''); retry();
          return outcome.created ? '学生已加入本班' : '学生已在本班';
        })}>加入班级</Button>{action.feedback}</>)}
      {rows(students.map(s => <article className="surface practice-row" key={s.student_id}>
        <h3>{s.name}</h3><span>{s.student_id}</span><Tag>{s.status === 'active' ? '正常' : s.status}</Tag>
      </article>))}
    </>}
  </>;
}

function CourseViews({ cid, section }: { cid: string; section: string }) {
  const [edit, setEdit] = useState("");
  const load = useCallback(() => teacher.courses(cid), [cid]);
  const { result, retry } = useResource(cid, load);
  if (!result) return <Loading />;
  if ('error' in result) return <ReadFailure error={result.error} retry={retry} />;
  const courses = result.data.courses;
  if (section === 'courses') return <Courses cid={cid} courses={courses} retry={retry} edit={edit} setEdit={setEdit} />;
  if (section === 'tasks') return <Tasks cid={cid} courses={courses} />;
  return <Plans cid={cid} courses={courses} plans={result.data.plans} retry={retry} />;
}

function Courses({ cid, courses, retry, edit, setEdit }: { cid: string; courses: Course[]; retry: () => void; edit: string; setEdit: (id: string) => void }) {
  const [courseId, setCourseId] = useState('');
  const [title, setTitle] = useState('');
  const [code, setCode] = useState('');
  const [lessonTitle, setLessonTitle] = useState('');
  const action = useAction();
  const course = courses.find(row => row.project_id === courseId);
  return <>
    {panel(<><h2>添加课次</h2><div className="practice-form">
      <label>课程<select aria-label="课程" value={courseId} onChange={e => setCourseId(e.target.value)}>
        <option value="">创建课程</option>{courses.map(c => <option key={c.project_id} value={c.project_id}>{c.title}</option>)}
      </select></label>
      {!course && <><label>课程名称<Input maxLength={200} value={title} onChange={e => setTitle(e.target.value)} /></label>
        <label>课程编号<Input maxLength={64} value={code} onChange={e => setCode(e.target.value)} /></label></>}
      <label>课次标题<Input maxLength={200} value={lessonTitle} onChange={e => setLessonTitle(e.target.value)} /></label></div>
      <Button type="primary" disabled={action.busy || !lessonTitle.trim() || (!course && !title.trim())}
        onClick={() => void action.run(async () => {
          const row = await teacher.createLesson({ class_id: cid, project_title: course?.title || title.trim(),
            course_code: course?.course_code || code.trim(), lesson_title: lessonTitle.trim(),
            sequence_no: Math.max(0, ...(course?.lessons || []).map(l => l.sequence_no)) + 1 });
          setEdit(row.lesson_id); setLessonTitle(''); retry(); return '课次已创建';
        })}>创建课次</Button>{action.feedback}</>)}
    {rows(courses.map(c => panel(<CourseCard key={c.project_id} course={c} open={setEdit} />)))}
    {edit && <DeckEditor key={edit} lessonId={edit} />}
  </>;
}
function CourseCard({ course, open }: { course: Course; open: (id: string) => void }) {
  return <><h2>{course.title}</h2>
    {course.lessons.map(l => <div className="teacher-inline" key={l.lesson_id}>
      <span>{l.sequence_no}. {l.title}</span><Button onClick={() => open(l.lesson_id)}>编辑课件</Button>
    </div>)}</>;
}
function DeckEditor({ lessonId }: { lessonId: string }) {
  const load = useCallback(() => teacher.deck(lessonId), [lessonId]);
  const { result, retry } = useResource(lessonId, load);
  if (!result) return <Loading />;
  if ('error' in result) return <ReadFailure error={result.error} retry={retry} />;
  return <DeckForm key={result.data.revision + '/' + result.data.published_revision} lessonId={lessonId} deck={result.data} retry={retry} />;
}
/** 审核队列页大小。显式传给后端是为了让「下一页」的偏移与后端实际返回的
 *  limit 对得上（后端默认 50、上限 200）。 */
const PAGE_SIZE = 50;
type DeckDraft = { source: string; pages: DeckPage[]; materials: DeckMaterial[] };
const deckDraft = (deck: Deck): DeckDraft => ({ source: deck.source,
  pages: deck.pages.length ? deck.pages : [{ title: '', lead: '', points: [] as string[] }],
  materials: deck.materials });
// ARC-03：脏状态靠「当前草稿」与「已保存快照」的逐字节比对得出，
// 而不是靠一个容易漏置位的 dirty 布尔。JSON 序列化把嵌套的 pages/materials 也纳入比较。
const draftKey = (draft: DeckDraft) => JSON.stringify([draft.source, draft.pages, draft.materials]);

function DeckForm({ lessonId, deck, retry }: { lessonId: string; deck: Deck; retry: () => void }) {
  const [source, setSource] = useState(deck.source);
  const [pages, setPages] = useState<DeckPage[]>(() => deckDraft(deck).pages);
  const [material, setMaterial] = useState<DeckMaterial[]>(deck.materials);
  // savedSnapshot 只记录「服务端已确认落库」的那一版；保存失败或 409 时它原地不动，
  // 于是教师正在编辑的文本 B 既不会被覆盖，也不会被误当成可发布的稿子。
  const [savedSnapshot, setSavedSnapshot] = useState(() => draftKey(deckDraft(deck)));
  const action = useAction();
  const locked = action.busy;
  const current: DeckDraft = { source, pages, materials: material };
  const isDirty = draftKey(current) !== savedSnapshot;
  const updatePage = (index: number, field: 'title' | 'lead' | 'points', value: string | string[]) =>
    setPages(prev => prev.map((page, i) => i === index ? { ...page, [field]: value } : page));
  const valid = source.trim() && pages.every(p => p.title.trim() && p.lead.trim())
    && material.every(m => m.title.trim() && m.body.trim());
  return panel(<><h2>课件编辑</h2>
    <p className="muted">{deck.has_draft ? '草稿修订 ' + deck.revision + ' · 已发布修订 ' + deck.published_revision : '新草稿'}</p>
    <label>课件来源<Input value={source} maxLength={160} disabled={locked} onChange={e => setSource(e.target.value)} /></label>
    {pages.map((p, index) => <div className="practice-step teacher-fields" key={index}>
      <h3>第 {index + 1} 页</h3>
      <label>页标题<Input value={p.title} maxLength={200} disabled={locked} onChange={e => updatePage(index, 'title', e.target.value)} /></label>
      <label>页面正文<Input.TextArea value={p.lead} maxLength={1000} disabled={locked} onChange={e => updatePage(index, 'lead', e.target.value)} /></label>
      <label>要点（每行一条）<Input.TextArea value={p.points.join('\n')} disabled={locked} onChange={e => updatePage(index, 'points', e.target.value.split('\n'))} /></label>
    </div>)}
    {material.map((m, index) => <div className="practice-step teacher-fields" key={index}>
      <label>资料标题<Input value={m.title} maxLength={200} disabled={locked} onChange={e => setMaterial(items =>
        items.map((item, i) => index === i ? { ...item, title: e.target.value } : item))} /></label>
      <label>资料正文<Input.TextArea value={m.body} maxLength={2000} disabled={locked} onChange={e => setMaterial(items =>
        items.map((item, i) => index === i ? { ...item, body: e.target.value } : item))} /></label>
    </div>)}
    <div className="practice-actions">
      <Button disabled={locked || pages.length >= 48} onClick={() => setPages(prev => [...prev, { title: '', lead: '', points: [] }])}>增加课件页</Button>
      <Button disabled={locked || material.length >= 24} onClick={() => setMaterial(prev => [...prev, { title: '', body: '' }])}>增加资料</Button>
      <Button disabled={!valid || locked} onClick={() => void action.run(async () => {
        await teacher.saveDeck(lessonId, { revision: deck.revision, ...current });
        // 只有后端确认保存成功才推进快照；抛错（含 409 版本冲突）时这里根本不执行。
        setSavedSnapshot(draftKey(current));
        retry();
        return '课件草稿已保存';
      })}>保存课件草稿</Button>
      <Button type="primary" disabled={locked || isDirty || !deck.has_draft || deck.published_revision === deck.revision}
        onClick={() => void action.run(async () => { await teacher.publishDeck(lessonId, deck.revision); retry(); })}>发布课件</Button>
    </div>
    {isDirty && <Alert type="warning" showIcon message="存在未保存修改，请先保存后再发布" />}
    {action.feedback}</>);
}

function Tasks({ cid, courses }: { cid: string; courses: Course[] }) {
  const load = useCallback(() => teacher.tasks(cid), [cid]);
  const { result, retry } = useResource(cid, load);
  const [lessonId, setLessonId] = useState('');
  const [title, setTitle] = useState('');
  const [goal, setGoal] = useState('');
  const [steps, setSteps] = useState('');
  const operation = useRef<Record<string, string>>({});
  const action = useAction();
  const lessons = courses.flatMap(c => c.lessons);
  if (!result) return <Loading />;
  if ('error' in result) return <ReadFailure error={result.error} retry={retry} />;
  return <>
    {panel(<><h2>新建任务草稿</h2>
      {selectLesson(lessons, lessonId, setLessonId)}
      <label>任务名称<Input value={title} maxLength={200} onChange={e => setTitle(e.target.value)} /></label>
      <label>学习目标<Input.TextArea value={goal} maxLength={2000} onChange={e => setGoal(e.target.value)} /></label>
      <label>实训步骤（每行一条）<Input.TextArea value={steps} onChange={e => setSteps(e.target.value)} /></label>
      <Button type="primary" disabled={action.busy || !lessonId || !title.trim() || !goal.trim()} onClick={() => void action.run(async () => {
        await teacher.createTask({ class_id: cid, title: title.trim(), goal: goal.trim(),
          course_code: courses.find(c => c.lessons.some(l => l.lesson_id === lessonId))?.course_code || '',
          steps: steps.split('\n').map(s => s.trim()).filter(Boolean).map(title => ({ title })) });
        setTitle(''); setGoal(''); setSteps(''); retry(); return '任务草稿已保存';
      })}>保存任务草稿</Button>{action.feedback}</>)}
    {rows(result.data.tasks.map(task => <article className="surface practice-row" key={task.task_id}>
      <div><h3>{task.title}</h3><p>{task.goal}</p><small>{task.task_version_id}</small></div>
      {task.status === 'draft' ? <Button disabled={!lessonId || action.busy} onClick={() => void action.run(async () => {
        const key = lessonId + '/' + task.task_id;
        const reply = await teacher.publishTask(lessonId, task.task_id, operation.current[key] ??= crypto.randomUUID());
        retry(); return '已发布任务版本 ' + reply.task_version_id;
      })}>发布到所选课次</Button> : <Tag>{task.status === 'published' ? '已发布' : task.status}</Tag>}
    </article>))}
  </>;
}

function FactsView({ cid, section, recheckSession }: Props & { cid: string; section: string }) {
  // PRD-02：审核区按后端分页取数。默认 status=all 与旧行为一致（旧实现就是列全部
  // 提交），教师可用「审核范围」切到 pending 只看待办；待审数字始终直读 pending_total。
  // 概览区不传分页参数：它只用 pending_total / total 这类聚合数字，与页大小无关。
  const [page, setPage] = useState<{ status: BacklogStatus; offset: number; limit: number }>(
    { status: 'all', offset: 0, limit: PAGE_SIZE });
  const reviewing = section === 'reviews';
  const load = useCallback(() => reviewing ? teacher.workbench(cid, page) : teacher.workbench(cid), [cid, page, reviewing]);
  const { result, retry } = useResource(cid + '|' + page.status + '|' + page.offset, load);
  if (!result) return <Loading />;
  if ('error' in result) return <ReadFailure error={result.error} retry={retry} />;
  const data = result.data;
  if (reviewing) return <Reviews page={page} setPage={setPage} data={data} retry={retry} />;
  if (section === 'resources') return <Resources cid={cid} data={data} retry={retry} />;
  return <>
    <div className="teacher-operations">
      <TeacherApprovals compact mode="overview" classId={cid} recheckSession={recheckSession} />
      <section className="surface andon-board" aria-labelledby="workstations-heading">
        <header><h2 id="workstations-heading">设备与工位</h2><Link to="/teach/resources">查看排期</Link></header>
        {data.equipment.length ? <ul className="workstation-list">{data.equipment.map(device => <li key={device.id}>
          <span>{device.name}</span><Tag className={'status-tag status-' + (device.status === 'available' ? 'confirmed' : 'pending')}>
            {device.status === 'available' ? '可用' : '检修'}
          </Tag>
        </li>)}</ul> : <Empty description="此班暂无设备" />}
      </section>
    </div>
    <div className="teacher-summary">
      {/* PRD-02：这两个数字直读后端 COUNT(*)，与当前页大小、偏移无关；
          旧实现在这里数 data.submissions.length，超过 200 条窗口就会把待审算成 0。 */}
      {panel(<><Statistic title="近期已提交实训" value={data.total} /><Link to="/teach/reviews">查看成果</Link></>)}
      {panel(<><Statistic title="待审核" value={data.pending_total} /><Link to="/teach/reviews">进入审核</Link></>)}
      {panel(<><Statistic title="待处理报修" value={data.tickets.filter(row => row.status === 'open').length} /><Link to="/teach/incidents">查看工单</Link></>)}
      {panel(<><Statistic title="设备实际使用记录" value={data.usage.length} /><Link to="/teach/resources">查看使用明细</Link></>)}
    </div>
  </>;
}
const STATUS_LABEL: Record<BacklogStatus, string> = { pending: '待审', reviewed: '已审', all: '全部' };

function SubmissionPanel({ claimId, busy, verdict }: {
  claimId: string; busy: boolean;
  verdict: (verdict: string, comment: string) => Promise<string | void>;
}) {
  const load = useCallback(() => teacher.submission(claimId), [claimId]);
  const { result, retry } = useResource(claimId, load);
  const [comment, setComment] = useState('');
  const [error, setError] = useState('');
  const [saving, setSaving] = useState(false);
  if (!result) return <Loading />;
  if ('error' in result) return <ReadFailure error={result.error} retry={retry} />;
  const detail = result.data;
  async function decide(choice: string) {
    if (saving) return;
    setSaving(true); setError('');
    try { await verdict(choice, comment); }
    catch (err) { setError(err instanceof ApiError ? err.detail || '请求失败' : err instanceof Error ? err.message : '请求失败'); }
    finally { setSaving(false); }
  }
  return <div className="practice-step teacher-fields">
    <h3>提交详情 · {detail.title || detail.task_id}</h3>
    <p className="muted">锁定任务版本 v{detail.version_no} · {detail.task_version_id}</p>
    <p className="muted">学生 {detail.student.name || detail.student.user_hash} · 提交于 {detail.submitted_at || '未提交'}</p>
    {detail.goal && <p>学习目标：{detail.goal}</p>}
    {detail.requirements && <p>任务要求：{detail.requirements}</p>}
    {detail.missing_steps.length > 0
      ? <Alert type="warning" showIcon message={'缺项步骤：第 ' + detail.missing_steps.join('、') + ' 步尚未填写'} />
      : detail.complete ? <Alert type="success" showIcon message="各步骤均已填写" /> : null}
    {detail.steps.length ? detail.steps.map(step => <div className="practice-step" key={step.step_no}>
      <h4>第 {step.step_no} 步 · {step.title}</h4>
      {step.detail && <p className="muted">{step.detail}</p>}
      {step.records.length ? step.records.map((record, index) => <p key={index}>
        {record.note || '（无文字记录）'} · <span className="muted">{record.event} · {record.created_at}</span></p>)
        : <p className="muted">该步骤尚无实训记录</p>}
    </div>) : <Empty description="该任务版本没有步骤定义" />}
    {detail.review
      ? <div><Tag>{detail.review.verdict === 'verified' ? '审核通过' : '已退回'}</Tag><p>{detail.review.comment}</p></div>
      : <div className="teacher-fields">
        <label>审核反馈<Input maxLength={500} value={comment} disabled={saving || busy}
          onChange={event => setComment(event.target.value)} /></label>
        <div className="practice-actions">
          <Button type="primary" disabled={saving || busy} onClick={() => void decide('verified')}>审核通过</Button>
          <Button danger disabled={saving || busy} onClick={() => void decide('rejected')}>退回</Button>
        </div>
      </div>}
    {error && <Alert type="error" showIcon message={error} />}
  </div>;
}

function Reviews({ page, setPage, data, retry }: {
  data: Assets; retry: () => void;
  page: { status: BacklogStatus; offset: number; limit: number };
  setPage: (next: { status: BacklogStatus; offset: number; limit: number }) => void;
}) {
  const action = useAction();
  const [comments, setComments] = useState<Record<string, string>>({});
  const [open, setOpen] = useState('');
  const operations = useRef<Record<string, string>>({});
  const rowsData = data.submissions;
  const from = data.total ? data.offset + 1 : 0;
  const to = data.offset + rowsData.length;
  return <>{action.feedback}
    {panel(<><h2>成果审核</h2>
      {/* PRD-02：待审总数直读后端 pending_total（独立 COUNT(*)），不再数列表长度。 */}
      <div className="teacher-inline">
        <p>待审核 <strong>{data.pending_total}</strong> 条 · 已审核 {data.reviewed_total} 条</p>
        <label>审核范围<select aria-label="审核范围" value={page.status}
          onChange={event => setPage({ ...page, status: event.target.value as BacklogStatus, offset: 0 })}>
          {(['pending', 'reviewed', 'all'] as BacklogStatus[]).map(value =>
            <option key={value} value={value}>{STATUS_LABEL[value]}</option>)}
        </select></label>
      </div>
      <div className="teacher-inline">
        <p className="muted">{STATUS_LABEL[data.status]}结果共 {data.total} 条，当前显示 {from}–{to}</p>
        <div className="practice-actions">
          <Button disabled={action.busy || data.offset === 0}
            onClick={() => setPage({ ...page, offset: Math.max(0, data.offset - data.limit) })}>上一页</Button>
          <Button disabled={action.busy || !data.has_more}
            onClick={() => setPage({ ...page, offset: data.offset + data.limit })}>下一页</Button>
        </div>
      </div>
      <Button onClick={retry} disabled={action.busy}>刷新队列</Button></>)}
    {rows(!rowsData.length ? <Empty description="当前范围内暂无提交" /> :
    rowsData.map(row => <article className="surface practice-row" key={row.claim_id}>
      <div><h3>{row.title} · {row.student}</h3><p>{row.claim_id}</p><p className="muted">{row.submitted_at}</p></div>
      <Button onClick={() => setOpen(open === row.claim_id ? '' : row.claim_id)}>
        {open === row.claim_id ? '收起提交详情' : '查看提交详情'}</Button>
      {row.review ? <div><Tag>{row.review.verdict === 'verified' ? '审核通过' : '已退回'}</Tag><p>{row.review.comment}</p></div> :
        <div className="teacher-fields">
          <label>审核反馈<Input maxLength={500} value={comments[row.claim_id] || ''}
            onChange={event => setComments(prev => ({ ...prev, [row.claim_id]: event.target.value }))} /></label>
          <div className="practice-actions">{[['verified', '审核通过'], ['rejected', '退回']].map(([verdict, label]) =>
            <Button key={verdict} disabled={action.busy} onClick={() => void action.run(async () => {
              const key = row.claim_id + '/' + verdict;
              const result = await teacher.review(row.claim_id, verdict, comments[row.claim_id] || '', operations.current[key] ??= crypto.randomUUID());
              if (!['success', 'already_processed'].includes(result.items[0]?.result)) throw new Error(result.items[0]?.message || '审核未完成');
              retry(); return '已保存审核结果';
            })}>{label}</Button>)}</div>
        </div>}
      {open === row.claim_id && <SubmissionPanel claimId={row.claim_id} busy={action.busy}
        verdict={async (verdict, comment) => action.run(async () => {
          const key = row.claim_id + '/' + verdict;
          const result = await teacher.review(row.claim_id, verdict, comment, operations.current[key] ??= crypto.randomUUID());
          if (!['success', 'already_processed'].includes(result.items[0]?.result)) throw new Error(result.items[0]?.message || '审核未完成');
          setOpen(''); retry(); return '已保存审核结果';
        })} />}
    </article>))}</>;
}

function Resources({ cid, data, retry }: { cid: string; data: Assets; retry: () => void }) {
  const { result, retry: refresh } = useResource('resource-bookings', practice.queue);
  const [showCalendar, setShowCalendar] = useState(false);
  const [equipment, setEquipment] = useState('');
  const [date, setDate] = useState('');
  const [description, setDescription] = useState('');
  const action = useAction();
  const matches = result && 'data' in result ? result.data.bookings.filter(b =>
    b.class_key === cid && (!equipment || b.equipment_id === equipment) && (!date || b.time_slot.startsWith(date))) : [];
  return <>
    {panel(<><div className="teacher-inline"><h2>设备与预约排期</h2>
      <Button onClick={() => setShowCalendar(v => !v)}>{showCalendar ? '收起月历' : '展开月历'}</Button></div>
      {showCalendar && <Calendar fullscreen={false} onSelect={day => setDate(day.format('YYYY-MM-DD'))}
        cellRender={(day, cell) => {
          if (cell.type !== 'date' || !result || !('data' in result)) return cell.originNode;
          const count = result.data.bookings.filter(b => b.class_key === cid && (!equipment || b.equipment_id === equipment)
            && b.time_slot.startsWith(day.format('YYYY-MM-DD'))).length;
          return <>{cell.originNode}{count > 0 && <small className="calendar-booking">{count} 笔</small>}</>;
        }} />}
      <div className="practice-form">
      <label>设备<select aria-label="筛选设备" value={equipment} onChange={e => setEquipment(e.target.value)}>
        <option value="">全部设备</option>{data.equipment.map(e => <option key={e.id} value={e.id}>{e.name} · {e.status === 'available' ? '可用' : '检修'}</option>)}</select></label>
      <label>预约日期<Input type="date" value={date} onChange={e => setDate(e.target.value)} /></label></div>
      {!result ? <Loading /> : 'error' in result ? <ReadFailure error={result.error} retry={refresh} /> :
        !matches.length ? <Empty description="当前筛选范围没有预约" /> :
          matches.map(b => <div className="schedule-line" key={b.booking_id}>
            <p>{b.time_slot.replace('T', ' ')} · {b.equipment_id} · {b.booking_id}</p>
            <Tag className={'status-tag status-' + (b.status === 'pending' ? 'pending' : b.status === 'approved' ? 'confirmed' : 'neutral')}>
              {b.status === 'pending' ? '待审批' : b.status === 'approved' ? '已批准' : b.status}
            </Tag>
          </div>)}
      <label>报修说明<Input maxLength={500} value={description} onChange={e => setDescription(e.target.value)} /></label>
      <Button disabled={action.busy || !equipment || !description.trim()} onClick={() => void action.run(async () => {
        await teacher.repair(equipment, description.trim()); setDescription(''); retry(); return '报修工单已创建';
      })}>提交设备报修</Button>{action.feedback}</>)}
    {panel(<><h2>实际使用</h2>{data.usage.filter(u => !equipment || u.resource === equipment).map(u =>
      <p key={u.id}>{u.started_at} · {u.resource} · {u.id} · {u.booking || '开放上机'} · {u.status}</p>)}</>)}
  </>;
}
function TeacherIncidents({ cid }: { cid: string }) {
  const load = useCallback(async () => {
    const [workbench, queue] = await Promise.all([teacher.workbench(cid), practice.queue()]);
    const reports = queue.reports.filter(report => report.class_id === cid);
    const stations = await readStationDirectory(workbench.tickets.length || reports.some(report => report.escalation_context?.workstation) ? [cid] : []);
    return { tickets: workbench.tickets, reports, stations };
  }, [cid]);
  const { result, retry } = useResource(cid, load);
  const action = useAction();
  if (!result) return <Loading />;
  if ('error' in result) return <ReadFailure error={result.error} retry={retry} />;
  const { tickets, reports, stations } = result.data;
  const facts = [
    ...tickets.map(ticket => ({ status: ticket.status, classId: cid, resource: ticket.equipment })),
    ...reports.map(report => ({ status: reportStatus(report), classId: cid, resource: report.escalation_context?.workstation })),
  ];
  return <div className="teacher-incidents">
    <IncidentKpis facts={facts} stations={stations} />
    {action.feedback}
    <TeacherReportQueue reports={reports} busy={action.busy} verify={id => void action.run(async () => {
      await practice.verify(id, 'teacher_verified');
      retry();
    })} />
    <section className="practice-list incident-list"><h2>设备报修</h2>
      {!tickets.length && <p className="incident-empty">暂无设备报修</p>}
      {tickets.map(ticket => <article className="surface practice-row" key={ticket.id}
        data-priority={ticket.status === 'open' ? 'pending' : undefined}>
        <div><h3>{ticket.equipment} · {ticket.id}</h3><p>{ticket.description}</p></div>
        {ticket.status === 'open' ? <Button disabled={action.busy} onClick={() => void action.run(async () => {
          await teacher.close(ticket.id);
          retry();
          return '工单已关闭';
        })}>关闭工单</Button> : <Tag className="status-tag status-confirmed">已关闭</Tag>}
      </article>)}
    </section>
  </div>;
}

function Library({ cid }: { cid: string }) {
  const load = useCallback(() => teacher.courses(cid), [cid]);
  const { result, retry } = useResource(cid, load);
  const [code, setCode] = useState('');
  const [query, setQuery] = useState('');
  const [search, setSearch] = useState('');
  const find = useCallback(() => search ? teacher.searchLibrary(code, search) : Promise.resolve({ assets: [] }), [code, search]);
  const hits = useResource(code + '/' + search, find);
  const documents = useCallback(() => teacher.documents(code), [code]);
  const library = useResource(code, documents);
  if (!result) return <Loading />;
  if ('error' in result) return <ReadFailure error={result.error} retry={retry} />;
  return panel(<><Input.Search aria-label="图片与课件关键词" placeholder="搜索已授权教学图片" value={query}
    onChange={e => setQuery(e.target.value)} enterButton="搜索" onSearch={value => setSearch(value.trim())} />
    <label>资料所属课程<select aria-label="筛选教学资料" value={code} onChange={e => setCode(e.target.value)}>
    <option value="">全部授权资料</option>{result.data.courses.map(c =>
      <option key={c.project_id} value={c.course_code}>{c.title}</option>)}</select></label>
    {search ? (!hits.result ? <Loading /> : 'error' in hits.result
      ? <ReadFailure error={hits.result.error} retry={hits.retry} />
      : !hits.result.data.assets.length ? <Empty description="没有匹配的授权图片" />
      : hits.result.data.assets.map(asset => <p key={asset.asset_id}><a href={'/api/library/image?asset_id=' + encodeURIComponent(asset.asset_id)}
        target="_blank" rel="noreferrer">{asset.rel_path} · 第 {asset.unit_index} 页</a></p>)) :
      !library.result ? <Loading /> : 'error' in library.result
      ? <Alert type="info" message="资料库暂不可用" action={<Button onClick={library.retry}>重试</Button>} />
      : !library.result.data.documents.length ? <Empty description="当前范围没有可读取的资料" /> :
        library.result.data.documents.map(doc => <p key={doc.doc_id}>{doc.rel_path} · {doc.page_count || doc.slide_count || 0} 页</p>)}</>);
}
function Plans({ cid, courses, plans, retry }: { cid: string; courses: Course[]; plans: Plan[]; retry: () => void }) {
  const [lessonId, setLessonId] = useState('');
  const [date, setDate] = useState(() => new Date().toLocaleDateString('sv-SE'));
  const [start, setStart] = useState('09:00');
  const [end, setEnd] = useState('10:00');
  const [purpose, setPurpose] = useState('');
  const [proposal, setProposal] = useState<Awaited<ReturnType<typeof teacher.propose>>['proposal']>(null);
  const [saved, setSaved] = useState<{ id: string; revision: number }>();
  const operation = useRef('');
  const action = useAction();
  const reset = () => { setProposal(null); setSaved(undefined); operation.current = ''; };
  return panel(<><h2>按教学目标拟定排期</h2>
    <div className="practice-form">
      {selectLesson(courses.flatMap(c => c.lessons), lessonId, value => { reset(); setLessonId(value); })}
      <label>日期<Input type="date" value={date} onChange={e => { reset(); setDate(e.target.value); }} /></label>
      <label>开始时间<Input type="time" value={start} onChange={e => { reset(); setStart(e.target.value); }} /></label>
      <label>结束时间<Input type="time" value={end} onChange={e => { reset(); setEnd(e.target.value); }} /></label>
      <label>教学目标<Input value={purpose} maxLength={200} onChange={e => { reset(); setPurpose(e.target.value); }} /></label>
    </div>
    <Button disabled={action.busy || !lessonId || !date || !purpose.trim() || start >= end}
      onClick={() => void action.run(async () => {
        reset();
        const result = await teacher.propose({ class_id: cid, lesson_id: lessonId, date, start, end, purpose });
        if (!result.proposal) throw new Error(result.message || '当前没有可用排期');
        setProposal(result.proposal); return '已生成待审阅方案';
      })}>生成排期建议</Button>
    {proposal && <><h3>{proposal.summary}</h3>{proposal.holds.map(hold =>
      <p key={hold.resource_id + hold.date}>{hold.resource_id} · {hold.date} {hold.start}–{hold.end} {hold.why}</p>)}
      {!saved ? <Button disabled={action.busy} onClick={() => void action.run(async () => {
        const plan = await teacher.createPlan(lessonId, proposal.summary);
        const revision = await teacher.revision(plan.plan_id, { lesson_id: lessonId, summary: proposal.summary,
          resource_holds: proposal.holds.map(({ resource_id, date, start, end }) => ({ resource_id, date, start, end })),
          evidence_refs: proposal.evidence_refs });
        setSaved({ id: plan.plan_id, revision: revision.revision_no }); return '方案已保存，等待批准';
      })}>保存为待批方案</Button> : <Button type="primary" disabled={action.busy} onClick={() => void action.run(async () => {
        operation.current ||= crypto.randomUUID();
        const status = await teacher.approvePlan(saved.id, saved.revision, operation.current);
        if (!status.committed) throw new Error('方案待对账，状态 ' + (status.receipt?.status || status.outcome));
        reset(); retry(); return '已批准排期 ' + saved.id;
      })}>批准并发布排期</Button>}</>}
    {action.feedback}<h3>本班方案记录</h3>
    {plans.length ? plans.map(p => <div key={p.id} className="teacher-inline">
      <p>{p.title} · {p.id} · 修订 {p.revision} · <Tag>{
        ({ draft: '草稿', approved: '已批准', published: '已发布', rejected: '已驳回' } as Record<string, string>)[p.status] || p.status}</Tag></p>
      {p.revision > 0 && ['draft', 'approved'].includes(p.status) && <Button disabled={action.busy}
        onClick={() => void action.run(async () => {
          const data = await teacher.planRevisions(p.id);
          const revision = data.revisions.find(row => row.revision_no === p.revision);
          if (!revision) throw new Error('未找到方案修订');
          setProposal({ summary: revision.summary, holds: revision.resource_holds, evidence_refs: revision.evidence_refs });
          setSaved({ id: p.id, revision: p.revision }); operation.current = '';
          return '已读取待处理方案';
        })}>读取该修订</Button>}
    </div>) :
      <Empty description="暂无排期方案" />}</>);
}
