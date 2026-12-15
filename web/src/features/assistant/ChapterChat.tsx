import { useEffect, useRef, useState } from 'react';
import { Alert, Button, Empty, Input } from 'antd';
import { Bubble, Sender } from '@ant-design/x';
import { ArrowUpOutlined } from '@ant-design/icons';
import { Link } from 'react-router-dom';
import { api, ApiError, type AssistantTurn, type ChapterContext, type EscalationInput } from '../../api/client';
import { classroomPath } from '../learning/components';
import { DifficultyContext } from './DifficultyContext';

type Exchange = { question?: string; turn: AssistantTurn };
type EscalationDraft = { exchange: number; triedMethods: string; studentNote: string };
type Submission = { message: string } | { confirm_action: 'CONFIRM' | 'CANCEL' }
  | { escalation_context: EscalationInput };

function writeCommitted(turn: AssistantTurn) {
  return typeof turn.created === 'boolean';
}

function requiresTeacher(turn?: AssistantTurn) {
  return turn?.safety_tier === 'A' || turn?.safety_level === 'STOP';
}

function SafetyCard({ lessonTitle, context }: { lessonTitle: string; context?: ChapterContext | null }) {
  const station = [context?.workstation, context?.equipment_name].filter(Boolean).join(' · ');
  return <section className="assistant-safety-card" aria-labelledby="assistant-safety-heading">
    <h3 id="assistant-safety-heading">现场安全应急处置卡</h3>
    <dl className="assistant-context">
      <dt>当前课次</dt><dd>{context?.lesson_title || lessonTitle}</dd>
      <dt>工位</dt><dd>{station || '暂无关联工位，请在安全位置向现场教师说明所在位置。'}</dd>
    </dl>
    <ol>
      <li><strong>急停确认</strong><p>在安全位置确认急停状态。无法安全确认时，交由现场教师处理。</p></li>
      <li><strong>保持安全距离</strong><p>撤离设备危险区，提醒周围人员远离。</p></li>
      <li><strong>联系现场教师</strong><p>立即报告位置和异常现象，等待现场教师处置。</p></li>
    </ol>
  </section>;
}

export function ChapterChat({ projectId, lessonId, lessonTitle, onCitation, suggestedQuestion }:
  { projectId: string; lessonId: string; lessonTitle: string; onCitation?: () => void; suggestedQuestion?: string }) {
  const [exchanges, setExchanges] = useState<Exchange[]>([]);
  const [draft, setDraft] = useState<EscalationDraft>();
  const [question, setQuestion] = useState('');
  const [working, setWorking] = useState(false);
  const [sendingQuestion, setSendingQuestion] = useState('');
  const [error, setError] = useState('');
  const [retryAction, setRetryAction] = useState<'CONFIRM' | 'CANCEL'>();
  const log = useRef<HTMLDivElement>(null);
  const lock = useRef(false);
  const threadId = useRef<string | null>(null);
  const last = exchanges.at(-1)?.turn;
  const pending = last?.interrupt_value;
  const stopped = requiresTeacher(last);
  const visibleExchanges = stopped ? exchanges.slice(-1) : exchanges;
  const composer = useRef<HTMLDivElement>(null);
  const stepTitle = last?.chapter_context?.current_step_title;
  const quickQuestions = [
    { label: '核对步骤要点', text: stepTitle ? `「${stepTitle}」这一步要核对哪些要点？` : '这节课的实训步骤有哪些要点？' },
    { label: '查找课件依据', text: stepTitle ? `请给出「${stepTitle}」这一步的课件依据。`
      : suggestedQuestion || '本章哪一页讲到了这项实训任务？' },
  ];
  useEffect(() => {
    if (log.current) log.current.scrollTop = stopped ? 0 : log.current.scrollHeight;
  }, [exchanges, working, stopped]);
  const modeLabel = last?.model_status === 'DEGRADED' || last?.router_degraded ? 'DEGRADED · 模型服务暂不可用'
    : last?.answer_mode === 'courseware_model_extract' ? '真实模型答疑 · 从课件取证'
    : last?.router_is_local_substitute ? '本地演示 · 从课件取证'
    : last ? '真实模型路由 · 从课件取证' : '';

  async function submit(input: Submission) {
    const action = 'confirm_action' in input ? input.confirm_action : undefined;
    const message = 'message' in input ? input.message.trim() : undefined;
    if (lock.current || stopped || (!action && (message === '' || pending))) return;
    if (action && (!pending || !last?.operation_id || (retryAction && action !== retryAction))) return;
    if (message && message.length > 800) { setError('每条问题最多 800 字。'); return; }
    lock.current = true;
    setWorking(true);
    setSendingQuestion(message || '');
    setError('');
    try {
      threadId.current ??= crypto.randomUUID();
      const turn = await api.assistantTurn({
        thread_id: threadId.current, lesson_id: lessonId,
        mode: action ? 'resume' : exchanges.length ? 'turn' : 'start',
        ...(message === undefined ? input : { message }),
        ...(action && last?.operation_id ? { expected_operation_id: last.operation_id } : {}),
      });
      setRetryAction(undefined);
      setExchanges(history => [...history, { question: message, turn }]);
      if (message) setQuestion('');
      if (action === 'CONFIRM' && !turn.interrupt_value && (!turn.error_code || writeCommitted(turn))) {
        setDraft(undefined);
      }
    } catch (failure) {
      if (failure instanceof ApiError && failure.status === 401) setError('会话已失效，请重新登录。');
      else if (failure instanceof ApiError && ['confirmation_target_changed', 'confirmation_not_pending'].includes(failure.reason || '')) {
        setError('确认目标已变化，请联系指导教师核对当前记录后再操作。');
      }
      else if (failure instanceof ApiError && failure.status === 409) setError('已有待确认操作。请保留当前窗口并查询操作结果。');
      else if ('escalation_context' in input && failure instanceof ApiError && failure.status === 400 && failure.detail) {
        setError(failure.detail);
      }
      else if (action && (!(failure instanceof ApiError) || failure.status >= 500)) {
        setRetryAction(action);
        setError('操作结果待核对，请重试原操作以获取结果。');
      }
      else setError('助教请求失败，请重试。');
    } finally { setSendingQuestion(''); setWorking(false); lock.current = false; }
  }

  return <section className="assistant-chat" aria-label="课程助教对话">
    {modeLabel && !stopped && <p className="assistant-mode" role="status">{modeLabel}</p>}
    <div ref={log} className={stopped ? 'assistant-log assistant-log-stopped' : 'assistant-log'} role="log" aria-live="polite">
      {!exchanges.length && !working && <div className="assistant-empty">
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="向本章课件提问" />
        <div className="assistant-suggestions">
          <Button onClick={() => setQuestion('这节课的任务是什么？')}>这节课的任务是什么？</Button>
          {suggestedQuestion && <Button onClick={() => setQuestion(suggestedQuestion)}>{suggestedQuestion}</Button>}
        </div>
      </div>}
      {visibleExchanges.map(({ question: text, turn }, index) => {
        const context = turn.chapter_context;
        const hint = turn.hint?.text || '';
        const proposal = turn.interrupt_value?.escalation_context;
        const stop = requiresTeacher(turn);
        return <div className="assistant-exchange" key={index}>
          {stop && <Alert className="assistant-stop" type="error" showIcon
            message={<><strong>STOP</strong> 请立即停止操作并联系指导教师。</>} />}
          {stop && <SafetyCard lessonTitle={lessonTitle} context={context} />}
          {text && <Bubble placement="end" header={<span className="assistant-role">我</span>} content={text} className="assistant-user" />}
          {!stop && <Bubble header={<span className="assistant-role">实训助教</span>} content={<div className="assistant-answer">
              {hint && <section className="assistant-hint" aria-label="当前步骤提示">
                <h3>当前步骤提示</h3>
                {context?.current_step_title && <span className="assistant-hint-step">
                  第 {context.current_step_index} 步 · {context.current_step_title}
                </span>}
                <p>{hint}</p>
              </section>}
              {writeCommitted(turn) && turn.readback_found === false
                ? <Alert type="warning" showIcon message="实训记录已提交，核验待完成"
                    description={turn.operation_id
                      ? `请保留操作编号 ${turn.operation_id}，联系指导教师核对记录。本次提交已完成。`
                      : '请联系指导教师核对记录。本次提交已完成。'} />
                : (!hint || (turn.answer && turn.answer.trim() !== hint.trim())) && <p>{turn.interrupt_value
                  ? turn.interrupt_value.summary || turn.interrupt_value.preview || '操作等待确认。'
                  : turn.answer || '本轮没有返回可用回答。'}</p>}
              {proposal && index === exchanges.length - 1 && <DifficultyContext context={proposal} />}
              {turn.safety_advisory && <Alert type="warning" showIcon message={turn.safety_advisory} />}
              {!!turn.rag_citations?.length && <section className="assistant-sources" aria-label="回答引用来源">
                <h3>可点击回查的课件出处</h3>
                <div className="assistant-source-list">{turn.rag_citations.map(citation => <Link key={citation.chunk_id} onClick={onCitation}
                  to={classroomPath(projectId, lessonId) + '?citation=' + encodeURIComponent(citation.chunk_id)}>
                  <span>{citation.title}</span>{' · '}<strong>{citation.locator}</strong><ArrowUpOutlined aria-hidden />
                </Link>)}</div>
              </section>}
              {text && turn.answer && !turn.interrupt_value && context && (draft?.exchange === index && !pending
                ? <form className="assistant-escalation" aria-label="实训困难补充说明" onSubmit={event => {
                  event.preventDefault();
                  void submit({ escalation_context: {
                    ai_hint: hint, tried_methods: draft.triedMethods.trim(), student_note: draft.studentNote.trim(),
                  } });
                }}>
                  <DifficultyContext context={{ ...context, ai_hint: hint }} />
                  <label>已尝试的方法<Input.TextArea rows={2} maxLength={500} disabled={working}
                    value={draft.triedMethods} onChange={event => setDraft({ ...draft, triedMethods: event.target.value })} /></label>
                  <label>补充说明<Input.TextArea rows={2} maxLength={500} disabled={working}
                    value={draft.studentNote} onChange={event => setDraft({ ...draft, studentNote: event.target.value })} /></label>
                  <div className="assistant-actions">
                    <Button type="primary" htmlType="submit" disabled={working}>提交实训困难</Button>
                    <Button disabled={working} onClick={() => setDraft(undefined)}>收起</Button>
                  </div>
                </form> : <Button className="assistant-escalation-trigger" disabled={working || Boolean(pending)}
                  onClick={() => setDraft({ exchange: index, triedMethods: '', studentNote: '' })}>
                  这条提示没用，带着记录找老师
                </Button>)}
            </div>} />}
        </div>;
      })}
      {working && <div className="assistant-exchange">
        {sendingQuestion && <Bubble placement="end" header={<span className="assistant-role">我</span>}
          content={sendingQuestion} className="assistant-user" />}
        <Bubble header={<span className="assistant-role">实训助教</span>}
          content={<span className="assistant-thinking" role="status">{sendingQuestion ? '正在检索当前步骤课件…' : '正在处理…'}</span>} />
      </div>}
    </div>
    {pending && !stopped && <Alert type="warning" showIcon message="提交前确认"
      description={last?.operation_id ? '请核对上方内容，确认后才会写入实训记录。' : '操作编号待核对，请联系指导教师。'}
      action={<div className="assistant-actions">
        <Button type="primary" disabled={working || !last?.operation_id || retryAction === 'CANCEL'}
          onClick={() => void submit({ confirm_action: 'CONFIRM' })}>{retryAction === 'CONFIRM' ? '重试确认' : '确认记录'}</Button>
        <Button disabled={working || !last?.operation_id || retryAction === 'CONFIRM'}
          onClick={() => void submit({ confirm_action: 'CANCEL' })}>{retryAction === 'CANCEL' ? '重试取消' : '取消'}</Button>
      </div>} />}
    {error && <Alert type="error" showIcon message={error} />}
    {!stopped && <div className="assistant-composer">
      <div className="assistant-quick-questions" role="group" aria-label="快捷追问">
        {quickQuestions.map(({ label, text }) => <Button key={label} size="small" title={text}
          disabled={working || Boolean(pending)} onClick={() => {
            setQuestion(text);
            composer.current?.querySelector('textarea')?.focus();
          }}>{label}</Button>)}
      </div>
      <div className="assistant-input" ref={composer}>
        <Sender placeholder="输入你的课程问题" value={question} disabled={working || Boolean(pending)}
          onChange={setQuestion} onSubmit={message => void submit({ message })} suffix={false} autoSize={{ minRows: 1, maxRows: 4 }} />
        <Button type="primary" disabled={working || Boolean(pending) || !question.trim()}
          onClick={() => void submit({ message: question })}>发送问题</Button>
      </div>
    </div>}
  </section>;
}
