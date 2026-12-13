import { useCallback, useEffect, useRef, useState } from 'react';
import { Alert, Button, Drawer, Empty, Input, Modal, Tabs } from 'antd';
import { ArrowLeftOutlined, FullscreenOutlined, LeftOutlined, CommentOutlined, RightOutlined } from '@ant-design/icons';
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom';
import { api, ApiError, type ClassroomData, type Lesson } from '../../api/client';
import { practice } from '../../api/practice';
import { useResource } from '../../app/useResource';
import { ChapterChat } from '../assistant/ChapterChat';
import { CitationPanel } from '../assistant/CitationPanel';
import { classroomPath, coursePath, Loading, ReadError } from './components';

type Update = { page: number; revision: number; note?: string };

// 与 main.tsx 中 BrowserRouter 的 basename 保持一致，用于把锚点 href 还原成路由路径。
const APP_BASE = '/app';

export default function Classroom({ recheckSession }: { recheckSession: () => Promise<void> }) {
  const { projectId = '', lessonId = '' } = useParams();
  const [query] = useSearchParams();
  const citation = query.get('citation');
  const [assistant, setAssistant] = useState(false);
  const [sourceSlide, setSourceSlide] = useState<{ citationId: string; page: number }>();
  const load = useCallback(async () => {
    const [classroom, course] = await Promise.all([api.classroom(lessonId), api.course(projectId)]);
    if (classroom.project.project_id !== projectId) throw new ApiError(404);
    return { classroom, chapters: course.course.lessons };
  }, [projectId, lessonId]);
  const { result, retry } = useResource(projectId + '/' + lessonId, load);
  const navigate = useNavigate();
  const [noteDirty, setNoteDirty] = useState(false);
  const [leaveTo, setLeaveTo] = useState<string>();
  // 用户确认放弃时递增，通知 Reader 就地丢弃草稿（Reader 才是脏状态的唯一权威）。
  const [discardToken, setDiscardToken] = useState(0);

  // 换章、换课或换账号时清空旧的脏状态，避免残留误拦。
  useEffect(() => { setNoteDirty(false); setLeaveTo(undefined); }, [projectId, lessonId]);

  // 浏览器刷新 / 关闭标签页时阻止静默丢稿。
  useEffect(() => {
    if (!noteDirty) return;
    const warn = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = '';
    };
    window.addEventListener('beforeunload', warn);
    return () => window.removeEventListener('beforeunload', warn);
  }, [noteDirty]);

  // 切章、切换课程、返回课程或跳去任务页等站内跳转，一律在脏笔记时先确认。
  useEffect(() => {
    if (!noteDirty) return;
    const intercept = (event: Event) => {
      const click = event as globalThis.MouseEvent;
      if (click.defaultPrevented || click.button !== 0) return;
      if (click.metaKey || click.ctrlKey || click.shiftKey || click.altKey) return;
      const target = click.target instanceof Element ? click.target.closest('a[href]') : null;
      if (!target) return;
      if (target.getAttribute('target') === '_blank' || target.hasAttribute('download')) return;
      const href = target.getAttribute('href') || '';
      if (!href.startsWith('/')) return;
      const to = href === APP_BASE ? '/' : href.startsWith(APP_BASE + '/') ? href.slice(APP_BASE.length) : href;
      event.preventDefault();
      event.stopPropagation();
      setLeaveTo(to);
    };
    document.addEventListener('click', intercept, true);
    return () => document.removeEventListener('click', intercept, true);
  }, [noteDirty]);

  if (!result) return <Loading />;
  if ('error' in result) return <ReadError error={result.error} retry={retry} recheckSession={recheckSession} />;
  const { classroom, chapters } = result.data;

  return <>
    <Link className="return-link" to={coursePath(projectId)}><ArrowLeftOutlined /> {classroom.project.title}</Link>
    <header className="classroom-title">
      <div><p>第 {classroom.lesson.sequence_no} 章 · 课件课堂</p>
      <h1>{classroom.lesson.title}</h1></div>
      <Button type="primary" icon={<CommentOutlined />} onClick={() => setAssistant(true)}>问课程助教</Button>
    </header>
    <TaskSteps task={classroom.lesson.task} />
    {citation && <CitationPanel projectId={projectId} lessonId={lessonId} citationId={citation} onSlide={setSourceSlide} />}
    <Drawer open={assistant} size="large" rootClassName="classroom-assistant" title={'课程助教 · ' + classroom.lesson.title} onClose={() => setAssistant(false)}>
      <ChapterChat key={lessonId} projectId={projectId} lessonId={lessonId} lessonTitle={classroom.lesson.title}
        suggestedQuestion={classroom.pages[1] ? '请解释' + classroom.pages[1].title : undefined}
        onCitation={() => setAssistant(false)} />
    </Drawer>
    <div className="lesson-grid classroom-grid">
      <nav className="surface lesson-list chapter-list" aria-label="课堂章节">
        <h2>课程章节</h2>
        {chapters.map(chapter => <Link key={chapter.lesson_id}
          to={classroomPath(projectId, chapter.lesson_id)}
          aria-current={chapter.lesson_id === lessonId ? 'true' : undefined}>
          <span className="lesson-no">{String(chapter.sequence_no).padStart(2, '0')}</span>
          <span>{chapter.title}</span>
        </Link>)}
      </nav>
      {classroom.pages.length
        ? <Reader key={lessonId} data={classroom} recheckSession={recheckSession}
          onDirtyChange={setNoteDirty} discardToken={discardToken}
          sourcePage={sourceSlide?.citationId === citation ? sourceSlide.page : undefined} />
        : <div className="surface empty-card"><Empty description="本章暂无课件" />
          <Link to={coursePath(projectId) + '?lesson=' + encodeURIComponent(lessonId)}>查看本章实训任务</Link>
        </div>}
    </div>
    <Modal open={leaveTo !== undefined} title="当前笔记尚未保存" okText="放弃修改并离开"
      okButtonProps={{ danger: true }} cancelText="留在本页"
      onCancel={() => setLeaveTo(undefined)}
      onOk={() => {
        const target = leaveTo;
        setLeaveTo(undefined);
        setDiscardToken(token => token + 1);
        if (target) navigate(target);
      }}>
      <p>当前笔记尚未保存，是否放弃修改离开？</p>
    </Modal>
  </>;
}

function TaskSteps({ task }: { task: Lesson['task'] }) {
  const load = useCallback(() => task.state === 'claimed' && task.version_id
    ? practice.progress(task.version_id) : Promise.resolve(null), [task.state, task.version_id]);
  const { result, retry } = useResource(task.version_id, load);
  if (!task.steps?.length) return null;
  const progress = result && 'data' in result ? result.data : null;
  const complete = task.state === 'submitted' || progress?.completed_steps === task.steps.length;
  const done = new Set(progress?.events.filter(event => event.event === 'step_done').map(event => event.step_no));
  return <section className="surface task-steps" aria-labelledby="classroom-step-heading">
    <header>
      <h2 id="classroom-step-heading">当前实训任务</h2>
      <Link to={'/learn/tasks/' + encodeURIComponent(task.version_id)}>查看任务 <RightOutlined /></Link>
    </header>
    <ol>{task.steps.map((step, index) => {
      const stepNo = step.step_no ?? index + 1;
      const status = complete || done.has(stepNo) ? '已完成' : progress?.current_step === stepNo ? '当前步骤' : '';
      return <li key={stepNo} aria-current={status === '当前步骤' ? 'step' : undefined}
        className={status === '已完成' ? 'task-step-done' : undefined}>
        <span className="task-step-no">{String(stepNo).padStart(2, '0')}</span>
        <span><strong>{step.title}</strong>{status && <small>{status}</small>}</span>
      </li>;
    })}</ol>
    {result && 'error' in result && <p className="task-step-message">进度暂不可用 <Button type="link" size="small" onClick={retry}>重试</Button></p>}
  </section>;
}

function Reader({ data, recheckSession, onDirtyChange, discardToken, sourcePage }:
  { data: ClassroomData; recheckSession: () => Promise<void>; onDirtyChange: (dirty: boolean) => void;
    discardToken: number; sourcePage?: number }) {
  const [reading, setReading] = useState(data.reading);
  const [draft, setDraft] = useState(data.reading.notes[String(data.reading.page)] || '');
  const [saving, setSaving] = useState(false);
  const [failed, setFailed] = useState<Update>();
  const [pendingNote, setPendingNote] = useState<Update>();
  const [conflict, setConflict] = useState(false);
  const [saved, setSaved] = useState(false);
  // 最近一次成功保存（或服务端确认）的笔记正文，作为脏状态比较基准。
  const [savedNote, setSavedNote] = useState(data.reading.notes[String(data.reading.page)] || '');
  const projector = useRef<HTMLDivElement>(null);
  const source = sourcePage === undefined ? undefined : data.pages[sourcePage - 1];
  const slide = source || data.pages[reading.page - 1];
  const isNoteDirty = draft !== savedNote;
  // 冲突后暂存在 pendingNote 里的原稿同样是未落盘内容，离开时也必须受保护。
  const hasUnsavedDraft = isNoteDirty || pendingNote !== undefined;

  useEffect(() => { onDirtyChange(hasUnsavedDraft); }, [hasUnsavedDraft, onDirtyChange]);

  // 用户已确认放弃：就地回到最近一次确认的正文，旧草稿不恢复。
  // 用 ref 记录已处理过的 token，避免后续保存更新 savedNote 时误重置用户正在编辑的正文。
  const handledDiscard = useRef(discardToken);
  const latestNote = useRef(savedNote);
  latestNote.current = savedNote;
  useEffect(() => {
    if (discardToken === handledDiscard.current) return;
    handledDiscard.current = discardToken;
    setDraft(latestNote.current);
    setSaved(false);
    setFailed(undefined);
    setPendingNote(undefined);
  }, [discardToken]);

  const save = useCallback(async (change: Update) => {
    setSaving(true);
    setFailed(undefined);
    setConflict(false);
    setSaved(false);
    try {
      const next = (await api.saveReading(data.lesson.lesson_id, change)).reading;
      setReading(next);
      if (change.note !== undefined) setPendingNote(undefined);
      const confirmed = next.notes[String(next.page)] || '';
      setDraft(confirmed);
      // 只有服务端确认落盘后，才把当前正文登记为新的“已保存”基准。
      setSavedNote(confirmed);
      setSaved(true);
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) {
        try {
          const current = (await api.classroom(data.lesson.lesson_id)).reading;
          setReading(current);
          const serverNote = current.notes[String(current.page)] ?? '';
          setDraft(serverNote);
          // 冲突时以服务器正文为新基准，用户原稿保留在 pendingNote 里等待显式处置。
          setSavedNote(serverNote);
          if (change.note !== undefined) setPendingNote(change);
          setConflict(true);
        } catch { setFailed(change); }
      } else {
        setFailed(change);
        if (error instanceof ApiError && [401, 403].includes(error.status)) void recheckSession();
      }
    } finally {
      setSaving(false);
    }
  }, [data.lesson.lesson_id, recheckSession]);

  useEffect(() => {
    if (data.reading.revision === 0) void save({page: 1, revision: 0});
  }, [data.reading.revision, save]);

  function turn(page: number) {
    // Keep notes on the page where they were written until they have been saved.
    if (source || isNoteDirty || saving || page < 1 || page > data.pages.length) return;
    void save({ page, revision: reading.revision });
  }

  return <div className="classroom-reader">
    <div ref={projector} className="surface projector">
      <div className="projector-bar">
        <span>教学课件</span>
        <Button type="text" disabled={!document.fullscreenEnabled} icon={<FullscreenOutlined />} onClick={() => {
          if (document.fullscreenElement) void document.exitFullscreen();
          else void projector.current?.requestFullscreen().catch(() => {});
        }}>切换全屏</Button>
      </div>
      <div className="slide" aria-live="polite" tabIndex={0} onKeyDown={event => {
        if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') {
          event.preventDefault();
          turn(reading.page + (event.key === 'ArrowLeft' ? -1 : 1));
        }
      }}>
        <span className="slide-caption">{data.lesson.title}</span>
        <h2>{slide.title}</h2>
        <p>{slide.lead}</p>
        <ol>{slide.points.map(point => <li key={point}>{point}</li>)}</ol>
      </div>
      {source ? <div className="reading-status" role="status">出处预览 · 第 {sourcePage} / {data.pages.length} 页</div> : <><div className="projector-controls">
        <Button icon={<LeftOutlined />} disabled={saving || reading.page <= 1 || isNoteDirty}
          onClick={() => turn(reading.page - 1)}>上一页</Button>
        <span aria-label="课件页码">第 {reading.page} / {data.pages.length} 页</span>
        <Button disabled={saving || reading.page >= data.pages.length || isNoteDirty}
          onClick={() => turn(reading.page + 1)}>下一页 <RightOutlined /></Button>
      </div></>}
      <div className="reading-status" role="status">
        {reading.completed ? '本章已读完' : '已阅读 ' + reading.visited.length + ' / ' + data.pages.length + ' 页'}
        {saved && !hasUnsavedDraft && ' · 已保存'}
        {saving && ' · 保存中'}
        {!saving && hasUnsavedDraft && ' · 有未保存修改'}
      </div>
      {(failed || conflict) && <div className="reader-notice">
        {failed && <Alert type="error" showIcon message="保存失败，当前位置保留。"
          action={<Button size="small" onClick={() => void save(failed)}>重试保存</Button>} />}
        {conflict && <Alert type="warning" showIcon
          message="另一处会话已更新，已加载服务器位置。"
          description={pendingNote && '刚才的笔记草稿仍在，可选择存到原页。'} />}
      </div>}
    </div>
    {!source && <div className="surface reader-tabs">
      {pendingNote && <Alert className="note-conflict" type="warning" showIcon
        message={'第 ' + pendingNote.page + ' 页的笔记草稿'} description={pendingNote.note}
        action={<div className="note-actions">
          <Button disabled={saving} onClick={() => void save({ ...pendingNote, revision: reading.revision })}>保存到原页</Button>
          <Button disabled={saving} onClick={() => setPendingNote(undefined)}>放弃草稿</Button>
        </div>} />}
      <Tabs items={[
        { key: 'materials', label: '教材与资料', children: <>
          {data.materials.length ? data.materials.map(material => <article key={material.title}>
            <h3>{material.title}</h3><p>{material.body}</p>
          </article>) : <Empty description="本章暂无配套教材" />}
          <p className="muted">{data.source}</p>
        </> },
        { key: 'notes', label: '我的笔记', children: <>
          <label className="note-label" htmlFor="page-note">第 {reading.page} 页的私人笔记</label>
          <Input.TextArea id="page-note" value={draft} maxLength={2000} showCount rows={4}
            disabled={saving} onChange={event => {
              setDraft(event.target.value);
              setFailed(undefined);
              setSaved(false);
            }} />
          <div className="note-actions">
            <Button type="primary" loading={saving} disabled={!isNoteDirty}
              onClick={() => void save({ page: reading.page, revision: reading.revision, note: draft })}>保存笔记</Button>
            {isNoteDirty && <Button disabled={saving} onClick={() => setDraft(savedNote)}>放弃编辑</Button>}
          </div>
        </> },
      ]} />
    </div>}
  </div>;
}
