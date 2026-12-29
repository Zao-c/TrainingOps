import { useCallback, useEffect, useRef, useState } from 'react';
import { Alert, Button, Empty, Input, Progress as ProgressBar, Tag } from 'antd';
import { Link, useParams, useSearchParams } from 'react-router-dom';
import { ApiError, request } from '../../api/client';
import { teacher } from '../../api/teacher';
import { practice, type Booking, type BookingForm, type Preview, type Progress as TaskProgress, type Report, type Task } from '../../api/practice';
import { useResource } from '../../app/useResource';
import { DifficultyContext } from '../assistant/DifficultyContext';
import { Loading, ReadError } from '../learning/components';

type Props = { recheckSession: () => Promise<void> };
const bookingStatus: Record<string, string> = {
  pending: '待审批', approved: '已批准', rejected: '已驳回', in_use: '使用中',
  completed: '待释放', released: '已释放', cancelled: '已取消',
};
const taskStatus: Record<string, string> = { not_started: '未领取', claimed: '进行中', submitted: '已提交' };
const bookingReason: Record<string, string> = {
  resource_conflict: '与现有预约冲突', resource_in_maintenance: '设备检修或该时段已关闭',
};

function title(name: string, sub: string) {
  return <header className="page-title"><h1>{name}</h1><p>{sub}</p></header>;
}
function useAction() {
  const [working, setWorking] = useState(false);
  const [error, setError] = useState('');
  const lock = useRef(false);
  async function run(action: () => Promise<unknown>) {
    if (lock.current) return;
    lock.current = true;
    setWorking(true);
    setError('');
    try { await action(); }
    catch (err) { setError(describe(err)); }
    finally { lock.current = false; setWorking(false); }
  }
  return { working, error, run };
}
function Failure({ text }: { text: string }) {
  return text ? <Alert type="error" showIcon message={text}
    className={text === bookingReason.resource_conflict ? 'booking-conflict-notice' : undefined} /> : null;
}

type Feedback = { tone: 'info' | 'error' | 'success'; text: string };
const describe = (err: unknown) => err instanceof ApiError
  ? bookingReason[err.reason || ''] || err.detail || '操作失败，请刷新后重试。'
  : '连接失败，请重试。';
function FeedbackNotice({ feedback }: { feedback: Feedback | null }) {
  if (!feedback) return null;
  if (feedback.tone === 'error') return <Failure text={feedback.text} />;
  return <Alert type={feedback.tone === 'success' ? 'success' : 'info'} showIcon message={feedback.text} />;
}

// 步骤草稿键：userId + claimId + stepNo。共享设备上换账号登录必须互相看不见。
const DRAFT_NAMESPACE = 'trainingops.practice.stepDraft';
function draftStore(): Storage | null {
  // 隐私模式/禁用存储时读 sessionStorage 会抛错。这里是能力探测，不是吞业务异常：
  // 探测失败即返回 null，草稿降级为「仅当前页面内存」，界面也不再声称「已保存」。
  try { return window.sessionStorage; } catch { return null; }
}
function draftKey(userId: string, claimId: string, stepNo: number) {
  return DRAFT_NAMESPACE + ':' + userId + ':' + claimId + ':' + stepNo;
}
function readDraft(userId: string, claimId: string, stepNo: number) {
  const store = draftStore();
  return (store && store.getItem(draftKey(userId, claimId, stepNo))) || '';
}
function writeDraft(userId: string, claimId: string, stepNo: number, value: string) {
  const store = draftStore();
  if (!store) return false;
  if (value) store.setItem(draftKey(userId, claimId, stepNo), value);
  else store.removeItem(draftKey(userId, claimId, stepNo));
  return true;
}
function clearDrafts(userId: string, claimId: string, stepNos: number[]) {
  const store = draftStore();
  if (!store) return;
  stepNos.forEach(stepNo => store.removeItem(draftKey(userId, claimId, stepNo)));
}
// 账号标识：/api/auth/me 只给 user_hash（服务端脱敏后的本人标识）。
// 拿不到时返回空串，调用方据此关闭草稿持久化，避免共享设备串号。
function useAccountHash() {
  const [hash, setHash] = useState('');
  useEffect(() => {
    let active = true;
    request<{ identity: { user_hash?: string } }>('/api/auth/me').then(
      payload => { if (active) setHash(payload.identity?.user_hash || ''); },
      () => { if (active) setHash(''); },
    );
    return () => { active = false; };
  }, []);
  return hash;
}

export function TaskList(props: Props) {
  const [filter, setFilter] = useState('all');
  const { result, retry } = useResource('tasks', practice.tasks);
  if (!result) return <Loading />;
  if ('error' in result) return <ReadError error={result.error} retry={retry} {...props} />;
  const tasks = result.data.tasks;
  const visible = tasks.filter(t => filter === 'all' || t.claim_status === filter)
    .sort((a,b) => Number(b.claim_status === 'claimed') - Number(a.claim_status === 'claimed'));
  return <>{title('我的实训任务', '领取、记录步骤和提交实训结果。')}
    <div className="task-tabs" role="group" aria-label="按任务状态筛选">
      {['all','claimed','not_started','submitted'].map(state=><button key={state} type="button"
        aria-pressed={filter===state} onClick={()=>setFilter(state)}>
        {state==='all'?'全部':taskStatus[state]} {tasks.filter(t=>state==='all'||t.claim_status===state).length}
      </button>)}
    </div>
    <div className="practice-list">
      {!visible.length && <Empty description={tasks.length?'当前状态下暂无任务':'暂无已发布任务'} />}
      {visible.map(task => <article className="surface practice-row task-entry" data-stage={task.claim_status} key={task.task_version_id}>
        <div><h2><Link to={'/learn/tasks/' + task.task_version_id}>{task.title}</Link></h2>
          <p className="muted">{task.course_code || '实训'} · {task.steps.length} 步</p></div>
        <Tag>{taskStatus[task.claim_status]}</Tag>
      </article>)}
    </div>
  </>;
}

export function TaskDetail(props: Props) {
  const { taskVersionId = '' } = useParams();
  const action = useAction();
  const operations = useRef<Record<string, string>>({});
  const operation = (name: string) => operations.current[taskVersionId + '/' + name] ??= crypto.randomUUID();
  const [notes, setNotes] = useState<Record<number, string>>({});
  const [drafts, setDrafts] = useState<Record<number, boolean>>({});
  const [confirming, setConfirming] = useState(false);
  const userId = useAccountHash();
  const load = useCallback(async () => {
    const { tasks } = await practice.tasks();
    const selected = tasks.find(entry => entry.task_version_id === taskVersionId);
    if (!selected) throw new ApiError(404);
    const progress = selected.claim_status === 'not_started' ? null : await practice.progress(taskVersionId);
    const { review } = progress?.claim_status === 'submitted' ? await teacher.studentReview(taskVersionId) : { review: null };
    return { selected, progress, review };
  }, [taskVersionId]);
  const { result, retry } = useResource(taskVersionId, load);
  // 草稿作用域 = userId（当前账号）+ claimId（本次领取的 training_run_id）。
  // 这些 hook 必须留在提前 return 之前：否则加载态/登录态切换会让 hooks 数量在渲染之间变化。
  const loaded = result && !('error' in result) ? result.data : null;
  // GET .../progress 实际返回 training_run_id（服务端 progress.py），但 api/practice.ts 的
  // Progress 类型没声明它。此处就地收窄，不动 api 层：拿不到就退化为不落草稿。
  const progressWithRun = (loaded?.progress ?? null) as (TaskProgress & { training_run_id?: string }) | null;
  const claimId = progressWithRun?.training_run_id || '';
  const draftScope = Boolean(userId && claimId);
  const draftSteps = loaded ? loaded.selected.steps.map(step => step.step_no) : [];
  const draftDone = new Set((loaded?.progress?.events || [])
    .filter(event => event.event === 'step_done').map(event => event.step_no));
  useEffect(() => {
    if (!draftScope) return;
    // 作用域（账号或本次领取）变了就整体重置，避免上一份草稿串到新作用域。
    setNotes(() => {
      const restored: Record<number, string> = {};
      draftSteps.forEach(stepNo => {
        if (draftDone.has(stepNo)) return;
        restored[stepNo] = readDraft(userId, claimId, stepNo);
      });
      return restored;
    });
    // 只在草稿作用域变化时回读一次；用户后续输入以本地状态为准。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [draftScope, userId, claimId]);
  if (!result) return <Loading />;
  if ('error' in result) return <ReadError error={result.error} retry={retry} {...props} />;
  const { selected, progress, review } = result.data;
  const claimed = progress?.claim_status === 'claimed';
  const done = new Set(progress?.events.filter(event => event.event === 'step_done').map(event => event.step_no));
  const steps = selected.steps;
  const pendingStepNos = steps
    .filter(step => !done.has(step.step_no) && (notes[step.step_no] || '').trim())
    .map(step => step.step_no);
  const pendingNotes = pendingStepNos.length;
  const change = (name: string, payload: object) => void action.run(async () => {
    await practice.taskAction(taskVersionId, name, payload);
    if (name === 'submit' && draftScope) {
      // 提交成功：服务端已锁定本次记录，本地草稿立刻清空，避免下次领取时串出旧内容。
      clearDrafts(userId, claimId, steps.map(step => step.step_no));
      setNotes({});
      setDrafts({});
    }
    if (name === 'progress' && draftScope) {
      // 单步已落库：该步草稿作废，不再以「未保存」示人。
      const stepNo = Number((payload as { step_no?: number }).step_no);
      if (Number.isFinite(stepNo)) {
        clearDrafts(userId, claimId, [stepNo]);
        setDrafts(current => ({ ...current, [stepNo]: false }));
      }
    }
    setConfirming(false);
    retry();
  });
  const recordNote = (stepNo: number, value: string) => {
    setNotes(current => ({ ...current, [stepNo]: value }));
    // 只写草稿，绝不因为「有输入」就自动触发 step_done。
    const stored = writeDraft(userId, claimId, stepNo, value);
    setDrafts(current => ({ ...current, [stepNo]: stored && Boolean(value) }));
  };
  return <>
    <Link className="return-link" to="/learn/tasks">返回实训任务</Link>
    {title(selected.title, selected.goal)}
    <section className="surface practice-panel">
      <Failure text={action.error} />
      <Tag>{taskStatus[selected.claim_status]}</Tag>
      {review && <Alert type={review.verdict === 'verified' ? 'success' : 'warning'} showIcon
        message={review.verdict === 'verified' ? '教师审核通过' : '教师退回了本次提交'} description={review.comment} />}
      {progress && <div><p>步骤完成 {progress.completed_steps} / {selected.steps.length}</p><ProgressBar percent={progress.percent} /></div>}
      {!progress && <Button type="primary" loading={action.working} onClick={() => change('claim', {
        operation_id: operation('claim'),
      })}>领取任务</Button>}
      {claimed && <div className="practice-actions">
        <Link to={'/learn/bookings?task=' + taskVersionId}>预约设备</Link>
        <Link to={'/learn/reports?task=' + taskVersionId}>上报实训异常</Link>
      </div>}
      {selected.steps.map(step => <article key={step.step_no} className="practice-step" aria-current={claimed && progress?.current_step===step.step_no?'step':undefined}>
        <h3>{step.step_no}. {step.title} {done.has(step.step_no) && <Tag color="success">已完成</Tag>}</h3>
        <p>{step.detail}</p>
        {claimed && !done.has(step.step_no) && <div className="practice-actions">
          <Input aria-label={'步骤 ' + step.step_no + ' 记录'} placeholder="记录执行结果（可选）"
            maxLength={500} value={notes[step.step_no] || ''}
            onChange={event => recordNote(step.step_no, event.target.value)} />
          <Button disabled={action.working} onClick={() => change('progress', {
            step_no: step.step_no, event: 'step_done', note: notes[step.step_no] || '',
            operation_id: operation('step' + step.step_no),
          })}>标记完成</Button>
          {drafts[step.step_no] && <Tag color="warning">草稿已保存</Tag>}
        </div>}
        {progress?.events.filter(event => event.step_no === step.step_no && event.note)
          .map((event, index) => <p key={index} className="muted">{event.note}</p>)}
      </article>)}
      {claimed && !confirming && pendingNotes > 0 &&
        <Alert type="warning" showIcon message={'第 ' + pendingStepNos.join('、') + ' 步有未写入进度的草稿'}
          description="草稿仅保存在本地浏览器，直接「提交实训」不会上传这些文字。请先对各步点击「标记完成」写入服务端，或清空不需要的草稿后再提交。" />}
      {claimed && (confirming
        ? <Alert
          type={pendingNotes > 0 ? 'warning' : 'info'}
          showIcon
          message={pendingNotes > 0
            ? '尚有 ' + pendingNotes + ' 条步骤草稿未点击「标记完成」（第 ' + pendingStepNos.join('、') + ' 步），无法直接提交。'
            : '提交后本次实训的步骤记录将锁定。'}
          description={pendingNotes > 0
            ? '为防止未入库的实训文字被丢弃，请先返回逐条点击「标记完成」，或手动清空不需要的草稿后再提交。'
            : undefined}
          action={<div className="practice-actions">
            {pendingNotes === 0 && <Button type="primary" loading={action.working} onClick={() => change('submit', {
              operation_id: operation('submit'),
            })}>确认提交</Button>}
            <Button onClick={() => setConfirming(false)}>继续记录</Button>
          </div>} />
        : <Button type="primary" onClick={() => setConfirming(true)}>提交实训</Button>)}
    </section>
  </>;
}

const readBooking = async () => {
  const [bookings, equipment, tasks] = await Promise.all([practice.bookings(), practice.equipment(), practice.tasks()]);
  return { bookings: bookings.bookings, equipment: equipment.equipment, tasks: tasks.tasks.filter(task => task.claim_status === 'claimed') };
};
const localDate = () => new Date().toLocaleDateString('sv-SE');
const clock = (minutes: number) => String(Math.floor(minutes / 60)).padStart(2, '0') + ':' + String(minutes % 60).padStart(2, '0');
export function Bookings(props: Props) {
  const [params] = useSearchParams();
  const { result, retry } = useResource('booking-workspace', readBooking);
  const action = useAction();
  const [form, setForm] = useState<BookingForm>({
    resource_id: '', date: localDate(), start: '09:00', end: '10:00', task_version_id: params.get('task') || '', purpose: '',
  });
  // 查询 / 提交 / 冲突反馈收口为**单一**状态：同一时刻页面上只可能有一条结论。
  const [feedback, setFeedback] = useState<Feedback | null>(null);
  const key = useRef<string | null>(null);
  // 递增请求序号 + 表单快照键：过期慢回包直接丢弃，绝不覆盖当前表单的结论。
  const querySeqRef = useRef(0);
  const snapshotKey = (value: BookingForm) =>
    [value.resource_id, value.date, value.start, value.end].join('|');
  const formRef = useRef(form);
  formRef.current = form;
  const update = (field: keyof BookingForm, value: string) => {
    key.current = null;
    // 表单变了，旧查询结论立刻失效：作废在途请求并清空旧反馈。
    querySeqRef.current += 1;
    setFeedback(null);
    setForm(prev => ({ ...prev, [field]: value }));
  };
  if (!result) return <Loading />;
  if ('error' in result) return <ReadError error={result.error} retry={retry} {...props} />;
  const { bookings, equipment, tasks } = result.data;
  const chosen = tasks.find(t => t.task_version_id === form.task_version_id);
  const ready = Boolean(chosen && form.resource_id && form.date && form.start && form.end && form.start < form.end);
  return <>{title('设备预约', '查询时段，预约后由教师审批。获批后可登记仿真用机的开始、结束与释放。')}
    <section className="surface practice-panel">
      <FeedbackNotice feedback={action.error ? { tone: 'error', text: action.error } : feedback} />
      {!tasks.length && <p>领取实训任务后可预约设备。 <Link to="/learn/tasks">去领取任务</Link></p>}
      <div className="practice-form">
        <TaskSelect tasks={tasks} value={form.task_version_id} onChange={id => {
          update('task_version_id', id); update('resource_id', '');
        }} />
        <label>设备<select aria-label="设备" value={form.resource_id} onChange={e => update('resource_id', e.target.value)}>
          <option value="">选择设备</option>
          {equipment.filter(device => !chosen || device.class_key === chosen.class_key).map(device =>
            <option key={device.id} value={device.id}>{device.name}{device.status !== 'available' ? '（检修）' : ''}</option>)}
        </select></label>
        <label>预约日期<Input type="date" value={form.date} onChange={e => update('date', e.target.value)} /></label>
        <label>开始时间<Input type="time" value={form.start} onChange={e => update('start', e.target.value)} /></label>
        <label>结束时间<Input type="time" value={form.end} onChange={e => update('end', e.target.value)} /></label>
        <label>用途<Input placeholder="填写实训内容或用机目的" value={form.purpose} maxLength={500} onChange={e => update('purpose', e.target.value)} /></label>
        {form.start && form.end && form.start>=form.end && <p role="alert" className="time-warning">结束时间要晚于开始时间，请重新选择。</p>}
      </div>
      <div className="practice-actions">
        <Button disabled={!form.resource_id || !form.date || !(form.start < form.end) || action.working}
          onClick={() => void action.run(async () => {
            // 每次查询开新序号；回包时若序号已变或表单已改，说明这是过期响应，直接丢弃。
            const seq = ++querySeqRef.current;
            const snapshot = snapshotKey(formRef.current);
            const requested = formRef.current;
            setFeedback(null);
            const found = await practice.availability(requested);
            if (seq !== querySeqRef.current || snapshot !== snapshotKey(formRef.current)) return;
            setFeedback(found.available
              ? { tone: 'info', text: '当前时段可预约' }
              : { tone: 'error', text: bookingReason[found.reason] || '当前时段不可用' });
          })}>查询可用性</Button>
        <Button type="primary" disabled={!ready || action.working} onClick={() => void action.run(async () => {
          // 提交前先作废在途查询并清空旧结论：避免「可预约」与冲突提示并存。
          querySeqRef.current += 1;
          setFeedback(null);
          key.current ??= crypto.randomUUID();
          const booked = await practice.book(form, key.current);
          key.current = null;
          setFeedback({ tone: 'success',
            text: '预约编号 ' + booked.result.record_id + ' · ' + bookingStatus[booked.result.status] });
          retry();
        })}>提交预约</Button>
      </div>
    </section>
    <section className="practice-list"><h2>我的预约</h2>
      {!bookings.length && <Empty description="暂无预约" />}
      {bookings.map(booking => <BookingRow key={booking.booking_id} booking={booking}>
        {(['pending', 'approved'].includes(booking.status)) &&
          <BookingAction booking={booking} name="cancel" action={action} retry={retry}>取消预约</BookingAction>}
        {booking.status === 'approved' && <BookingAction booking={booking} name="start" action={action} retry={retry}>登记开始</BookingAction>}
        {booking.status === 'in_use' && <BookingAction booking={booking} name="finish" action={action} retry={retry}>登记结束</BookingAction>}
        {booking.status === 'completed' && <BookingAction booking={booking} name="release" action={action} retry={retry}>释放设备</BookingAction>}
      </BookingRow>)}
    </section>
  </>;
}

function TaskSelect({ tasks, value, onChange }: { tasks: Task[]; value: string; onChange: (id: string) => void }) {
  return <label>关联任务<select aria-label="关联任务" value={value} onChange={e => onChange(e.target.value)}>
    <option value="">选择实训任务</option>
    {tasks.map(task => <option key={task.task_version_id} value={task.task_version_id}>{task.title}</option>)}
  </select></label>;
}
function BookingRow({ booking, conflict, children }: { booking: Booking; conflict?: boolean; children?: React.ReactNode }) {
  const tone = booking.status === 'pending' ? 'pending'
    : ['approved', 'in_use', 'released'].includes(booking.status) ? 'confirmed' : 'neutral';
  return <article className="surface practice-row" data-priority={conflict ? 'conflict' : booking.status === 'pending' ? 'pending' : undefined}>
    <div><h3>{booking.booking_id}</h3><p>{booking.equipment_id} · {booking.time_slot}
      {booking.end_min > booking.start_min && ' 至 ' + clock(booking.end_min)}</p><p className="muted">{booking.purpose}</p></div>
    <div className="practice-actions">
      {conflict && <Tag className="status-tag status-conflict">同设备时段重叠</Tag>}
      <Tag className={'status-tag status-' + tone}>{bookingStatus[booking.status] || booking.status}</Tag>{children}
    </div>
  </article>;
}
function BookingAction({ booking, name, action, retry, children }: {
  booking: Booking; name: string; action: ReturnType<typeof useAction>; retry: () => void; children: string;
}) {
  return <Button disabled={action.working} onClick={() => void action.run(async () => {
    await practice.bookingAction(booking.booking_id, name);
    retry();
  })}>{children}</Button>;
}

const readReports = async () => {
  const [{ reports }, { tasks }] = await Promise.all([practice.reports(), practice.tasks()]);
  return { reports, tasks: tasks.filter(task => task.claim_status !== 'not_started') };
};
export function Reports(props: Props) {
  const [params] = useSearchParams();
  const { result, retry } = useResource('student-reports', readReports);
  const action = useAction();
  const [task, setTask] = useState(params.get('task') || '');
  const [category, setCategory] = useState('EQUIPMENT');
  const [severity, setSeverity] = useState(1);
  const [description, setDescription] = useState('');
  const [preview, setPreview] = useState<Preview>();
  if (!result) return <Loading />;
  if ('error' in result) return <ReadError error={result.error} retry={retry} {...props} />;
  return <>{title('实训上报', '登记设备或实训异常，查看教师反馈。')}
    <section className="surface practice-panel">
      <Failure text={action.error} />
      {preview ? <><Alert type="warning" showIcon message="上报预览，请确认现场描述"
        description={<p className="preview-text">{preview.proposal.preview_text}</p>} />
        <div className="practice-actions">
          <Button type="primary" loading={action.working} onClick={() => void action.run(async () => {
            await practice.confirm(preview); setPreview(undefined); setDescription(''); retry();
          })}>确认上报</Button>
          <Button disabled={action.working} onClick={() => setPreview(undefined)}>返回修改</Button>
        </div></> : <>
        <div className="practice-form">
          <TaskSelect tasks={result.data.tasks} value={task} onChange={setTask} />
          <label>类别<select aria-label="类别" value={category} onChange={e => setCategory(e.target.value)}>
            <option value="EQUIPMENT">设备</option><option value="SAFETY">安全</option>
            <option value="PROCESS">工序</option><option value="MATERIAL">材料</option><option value="OTHER">其他</option>
          </select></label>
          <label>严重程度<select aria-label="严重程度" value={severity} onChange={e => setSeverity(Number(e.target.value))}>
            <option value={1}>一般</option><option value={2}>需关注</option><option value={3}>紧急</option>
          </select></label>
        </div>
        <label>现场描述<Input.TextArea value={description} maxLength={500} rows={3}
          placeholder="说明设备、所在工位及异常现象" showCount onChange={e => setDescription(e.target.value)} /></label>
        <Button type="primary" loading={action.working} disabled={!task || !description.trim()} onClick={() =>
          void action.run(async () => setPreview(await practice.preview({
            task_version_id: task, category, severity, description: description.trim(),
          })))}>预览上报</Button>
      </>}
    </section>
    <p className="muted">学习困难可从 <Link to="/learn/assistant">课程助教</Link> 发起。</p>
    <ReportRows reports={result.data.reports} />
  </>;
}
function ReportRows({ reports, compact, children }: {
  reports: Report[]; compact?: boolean; children?: (report: Report) => React.ReactNode;
}) {
  return <section className={compact ? 'practice-list incident-list' : 'practice-list'}><h2>上报记录</h2>
    {!reports.length && (compact ? <p className="incident-empty">暂无上报记录</p> : <Empty description="暂无上报记录" />)}
    {reports.map(report => <article className="surface practice-row report-row" key={report.id} data-priority={!report.feedback ? 'pending' : undefined}>
      <div><h3>{report.kind === 'difficulty' ? '实训困难' : '异常上报'} · {report.id}</h3>
        <p>{report.summary}</p>
        {report.escalation_context && <DifficultyContext context={report.escalation_context} />}
        <p className="muted">{report.feedback?.comment}</p></div>
      <div className="practice-actions">
        <Tag className="status-tag">学生自报</Tag>
        <Tag className={'status-tag status-' + (report.feedback?.verdict === 'teacher_verified' ? 'confirmed' : 'pending')}>
          {report.feedback?.verdict === 'teacher_verified' ? '教师已核验'
            : report.feedback ? '教师反馈需修改' : '待教师核验'}
        </Tag>{children?.(report)}
      </div>
    </article>)}
  </section>;
}
export function TeacherReportQueue({ reports, busy, verify }: { reports: Report[]; busy: boolean; verify: (id: string) => void }) {
  const prioritized = [...reports].sort((a, b) => Number(Boolean(a.feedback)) - Number(Boolean(b.feedback)));
  return <ReportRows compact reports={prioritized}>{report => !report.feedback &&
    <Button type="primary" disabled={busy} onClick={() => verify(report.id)}>核验通过</Button>
  }</ReportRows>;
}

function overlappingBookings(bookings: Booking[]) {
  const occupied = bookings.filter(booking => ['approved', 'in_use', 'completed'].includes(booking.status));
  return new Set(bookings.filter(booking => booking.status === 'pending' && occupied.some(other =>
    booking.equipment_id && booking.equipment_id === other.equipment_id &&
    booking.time_slot.slice(0, 10) === other.time_slot.slice(0, 10) &&
    booking.start_min < booking.end_min && other.start_min < other.end_min &&
    booking.start_min < other.end_min && other.start_min < booking.end_min
  )).map(booking => booking.booking_id));
}

export function TeacherApprovals({ compact = false, mode = 'both', classId, ...props }: Props & {
  compact?: boolean; mode?: 'both' | 'bookings' | 'overview'; classId?: string;
}) {
  const { result, retry } = useResource('teacher-approvals', practice.queue);
  const action = useAction();
  if (!result) return <Loading />;
  if ('error' in result) return <ReadError error={result.error} retry={retry} {...props} />;
  const change = (write: () => Promise<unknown>) => void action.run(async () => { await write(); retry(); });
  const conflicts = overlappingBookings(result.data.bookings);
  const priority = (booking: Booking) => conflicts.has(booking.booking_id) ? 0 : booking.status === 'pending' ? 1 : 2;
  const bookings = result.data.bookings.filter(item => !classId || classId === item.class_key)
    .sort((a, b) => priority(a) - priority(b));
  const reports = result.data.reports.filter(item => !classId || classId === item.class_id);
  if (mode === 'overview') {
    const items = [
      { tone: 'conflict', count: bookings.filter(item => conflicts.has(item.booking_id)).length,
        label: '同设备时段重叠', url: '/teach/bookings' },
      { tone: 'pending', count: reports.filter(item => item.kind === 'difficulty' && item.status === 'student_reported').length,
        label: '待教师核验的实训困难', url: '/teach/incidents' },
      { tone: 'pending', count: bookings.filter(item => item.status === 'pending').length,
        label: '待审批预约', url: '/teach/bookings' },
    ];
    return <section className="surface andon-board" aria-labelledby="andon-heading">
      <h2 id="andon-heading">安灯优先级队列</h2>
      <ul>{items.map(({ tone, count, label, url }) => <li key={label}>
        <Link to={url}><span className={'andon-light ' + (count ? 'andon-' + tone : '')} aria-hidden />
          <span>{label}</span><strong>{count}</strong></Link>
      </li>)}</ul>
    </section>;
  }
  return <>{!compact && title('实训审批与核验', '查看授权班级的预约和实训上报。')}
    <Failure text={action.error} />
    <section className="practice-list"><h2>班级预约</h2>
      {!bookings.length && <Empty description="暂无班级预约" />}
      {bookings.map(booking => <BookingRow key={booking.booking_id} booking={booking} conflict={conflicts.has(booking.booking_id)}>
        {booking.status === 'pending' && <>
          <Button type="primary" disabled={action.working} onClick={() => change(() => practice.approve(booking.booking_id, 'approved'))}>批准预约</Button>
          <Button disabled={action.working} onClick={() => change(() => practice.approve(booking.booking_id, 'rejected'))}>驳回</Button>
        </>}
      </BookingRow>)}
    </section>
    {mode !== 'bookings' && <TeacherReportQueue reports={reports} busy={action.working}
      verify={id => change(() => practice.verify(id, 'teacher_verified'))} />}
  </>;
}
