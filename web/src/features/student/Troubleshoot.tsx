import { useCallback, useEffect, useRef, useState } from 'react';
import { Alert, Button, Input } from 'antd';
import { ReadOutlined, SafetyCertificateOutlined, ToolOutlined, WarningOutlined } from '@ant-design/icons';
import './troubleshoot.css';
import { ApiError, request, type Identity } from '../../api/client';
import { draft, withFeedbackLock, type Outcome, type Feedback } from './feedbackDraft';
import { watchReadiness, type Recovery } from './recovery';

const outcomes = { resolved: '已解决', still_failing: '仍未解决', safety_hazard: '存在危险，转交教师' };
type View = {
  ok: boolean; session_id: string; class_id: string; state: string; steps: Feedback[];
  proposal?: { proposal_id: string; detail?: { hazard_report?: Partial<Feedback> } };
};
type Plan = { found: boolean; session_id: string; steps: {
  instruction: string; manual_ref?: { title: string; locator: string }
}[] };

const owner = (tenant: string, user: string) => JSON.stringify([tenant, user]);

async function authorized(slot: string, item: Feedback) {
  const signal = AbortSignal.timeout(10000);
  const { identity } = await request<{identity: Identity}>('/api/auth/me', undefined, 'GET', signal);
  if (!identity.tenant_id || !identity.user_hash || owner(identity.tenant_id, identity.user_hash) !== slot ||
      !identity.class_scope_ids?.includes(item.class_id)) return false;
  const state = await request<View>('/api/troubleshoot/state?session_id=' +
    encodeURIComponent(item.session_id), undefined, 'GET', signal);
  return state.ok && state.session_id === item.session_id && state.class_id === item.class_id ? state : false;
}

function confirmed(view: View, item: Feedback) {
  if (!view.ok || view.session_id !== item.session_id || view.class_id !== item.class_id) return false;
  const same = (step?: Partial<Feedback>) => step?.operation_id === item.operation_id &&
    step.step_index === item.step_index;
  const recorded = view.steps.some(step => same(step) && step.outcome === item.outcome);
  return item.outcome === 'safety_hazard'
    ? !!view.proposal?.proposal_id && (recorded || same(view.proposal.detail?.hazard_report))
    : recorded;
}

export default function Troubleshoot({ identity }: { identity: Identity }) {
  const { tenant_id, user_hash, class_scope_ids: classes } = identity;
  if (!tenant_id || !user_hash || !classes?.length) return <Alert type="warning" message="当前账号没有可用的实训班级。" />;
  const slot = owner(tenant_id, user_hash);
  return <Panel key={slot} slot={slot} classes={classes} />;
}

function Panel({ slot, classes }: { slot: string; classes: string[] }) {
  const [classId, setClassId] = useState(classes[0]);
  const [alarm, setAlarm] = useState('');
  const [expanded, setExpanded] = useState(true);
  const [symptom, setSymptom] = useState('');
  const [plan, setPlan] = useState<Plan>();
  const [view, setView] = useState<View>();
  const [pending, setPending] = useState<Feedback>();
  const [busy, setBusy] = useState(true);
  const [expiry, setExpiry] = useState<number>();
  const [warning, setWarning] = useState('');
  const [blocked, setBlocked] = useState(false);
  const lock = useRef(false);
  const [recovery, setRecovery] = useState<Recovery>();

  const retry = useCallback(async (proposed?: Feedback, probe?: Recovery) => {
    if (lock.current) return;
    lock.current = true;
    setRecovery(undefined);
    setBusy(true);
    let saved = false;
    let operation: string | undefined;
    try {
      const { active, expired } = await draft(slot, proposed);
      if (!active) {
        setPending(undefined);
        setExpiry(undefined);
        // The old tab-only format has no timestamp. Never renew or replay it automatically.
        if (sessionStorage.getItem('trainingops:feedback:v1:' + slot)) {
          setWarning('旧版标签页有未经确认的反馈，因无法核对时间，未自动重发。请保留本页并联系教师核对。');
          setBlocked(true);
        } else if (expired) setWarning('草稿已过期并清理，未重发。请联系教师核对是否收到上报。');
        return;
      }
      const {item, expires} = active;
      if (probe && probe.operation !== item?.operation_id) {
        setPending(undefined);
        setExpiry(undefined);
        setWarning('草稿已发生变化，未发送。请刷新后核对。');
        return;
      }
      if (!item || !classes.includes(item.class_id) || !item.session_id || !item.operation_id ||
          !Object.hasOwn(outcomes, item.outcome) || !Number.isInteger(item.step_index) ||
          Object.keys(item).length !== 5) {
        setWarning('暂存记录或班级权限异常，未发送。请刷新后联系教师核对。');
        setBlocked(true);
        return;
      }
      if (proposed && proposed.operation_id !== item.operation_id) {
        setWarning('已有其他页面或未完成的反馈占用草稿，本次未发送。请先确认原反馈，危险情况请立即联系教师。');
        return;
      }
      saved = true;
      operation = item.operation_id;
      setClassId(item.class_id);
      setPending(item);
      setExpiry(expires);
      setWarning('');
      await withFeedbackLock(slot, item.operation_id, async () => {
        const state = await authorized(slot, item);
        if (!state) {
          setWarning('当前身份或权限不匹配，已暂停上报。请联系教师核对。');
          return;
        }
        const check = await draft(slot);
        if (check.active?.item.operation_id !== item.operation_id) {
          setPending(undefined);
          setExpiry(undefined);
          if (!check.active && !check.expired && confirmed(state, item)) setView(state);
          else setWarning('草稿已过期或发生变化，未发送。请刷新后核对。');
          return;
        }

        const clear = async (onFailure: string) => {
          setExpiry(undefined);
          setPending(undefined);
          try {
            await draft(slot, undefined, item.operation_id);
          } catch {
            setBlocked(true);
            setWarning(onFailure);
          }
        };

        let reply: View;
        try {
          reply = await request<View>('/api/troubleshoot/step', item, 'POST', AbortSignal.timeout(10000));
        } catch (error) {
          if (!(error instanceof ApiError && error.status === 409 && error.reason === 'STEP_CONFLICT')) throw error;
          setPlan(undefined);
          setView(undefined);
          setWarning('当前步骤已有其他反馈，本次未采纳。请重新查询，危险情况请立即联系教师。');
          await clear('本次反馈冲突，未采纳且草稿清理失败。请联系教师核对。');
          return;
        }
        if (!confirmed(reply, item)) {
          setWarning('回执与当前上报不符，已保留原操作，请联系教师核对。');
          return;
        }
        setView(reply);
        await clear('服务器已确认，本地草稿清理失败。无需重报，请刷新核对。');
      });
    } catch (error) {
      if (!saved) setBlocked(true);
      if (error instanceof ApiError && error.status === 401) {
        setWarning('登录已过期，草稿已保留。请重新登录原账号并返回此页恢复。');
      } else if (error instanceof ApiError && error.status === 403) {
        setWarning('当前身份或权限不匹配，已暂停上报。请联系教师核对。');
      } else if (operation && (error instanceof TypeError ||
        (error instanceof DOMException && error.name === 'TimeoutError') ||
        (error instanceof ApiError && [502,503,504].includes(error.status)))) {
        setWarning('尚未收到确认。服务恢复后将核权并重试，请勿重复上报。');
        setRecovery({operation, attempt: probe?.attempt ?? 0});
      } else {
        setWarning(saved ? '尚未收到确认。联网后或再次打开排障页时将核权并重试。' :
          '无法读取或保存草稿，本次未发送。请直接联系教师。');
      }
    } finally {
      setBusy(false);
      lock.current = false;
    }
  }, [classes, slot]);

  useEffect(() => {
    if (!recovery) return;
    return watchReadiness(recovery, next => void retry(undefined, next), () => {
      setRecovery(undefined);
      setWarning('服务暂不可用，已停自动重试。草稿已保留，请稍后重试或联系教师。');
    });
  }, [recovery, retry]);

  useEffect(() => {
    const recover = () => void retry();
    recover();
    window.addEventListener('online', recover);
    return () => window.removeEventListener('online', recover);
  }, [retry]);

  useEffect(() => {
    if (!expiry) return;
    const timer = setTimeout(() => void retry(), Math.max(0, expiry - Date.now()));
    return () => clearTimeout(timer);
  }, [expiry, retry]);

  async function start() {
    if (lock.current || pending || blocked) return;
    lock.current = true;
    setBusy(true);
    setWarning('');
    setView(undefined);
    setPlan(undefined);
    try {
      const p = await request<Plan>('/api/troubleshoot/start', {
        class_id: classId, alarm_code: alarm.trim(), symptom: symptom.trim() || alarm.trim(),
      }, 'POST', AbortSignal.timeout(10000));
      if (!p.found) { setWarning('手册没有匹配项，请联系教师。'); return; }
      setPlan(p);
      setView(await request<View>('/api/troubleshoot/state?session_id=' + encodeURIComponent(p.session_id)));
      setExpanded(false);
    } catch { setWarning('未能读取排障记录，请重新查询。'); }
    finally { setBusy(false); lock.current = false; }
  }

  function submit(outcome: Outcome) {
    if (!view || pending || blocked || lock.current) return;
    try {
      void retry({ class_id: view.class_id, session_id: view.session_id, outcome,
        operation_id: crypto.randomUUID(), step_index: view.steps.length + 1 });
    } catch { setWarning('无法暂存，本次未发送，请直接联系教师。'); return; }
  }

  const disabled = busy || !!pending || blocked;
  const manual = view && plan?.session_id === view.session_id ? plan : undefined;
  const step = view?.state === 'VERIFY_STEP' && !view.proposal ? manual?.steps[view.steps.length] : undefined;
  const closed = view?.proposal ? '已转交教师，等待确认。' : view?.state === 'RESOLVED' ? '已记录解决结果。' : '';
  return <div className="diagnosis">
    <header className="page-title"><h1>手册排障</h1><span>合成实训</span></header>
    <div className="diagnosis-grid">
    <section className="surface fault-query">
      <h2><ToolOutlined /> 故障信息</h2>
      {manual && !expanded && <button className="fault-summary" onClick={()=>setExpanded(true)}>
        <strong>{alarm}</strong> · {classId}<span>修改</span></button>}
      <form className={manual && !expanded ? 'compact' : ''} onSubmit={e=>{e.preventDefault(); if(!disabled && alarm.trim()) void start();}}>
        <label>班级<select disabled={disabled} value={classId} onChange={e => {setClassId(e.target.value); setView(undefined);}}>
          {classes.map(id => <option key={id}>{id}</option>)}</select></label>
        <label>报警码<Input disabled={disabled} value={alarm} maxLength={60} placeholder="例如 E-1201"
          onChange={e => {setAlarm(e.target.value); setView(undefined);}} /></label>
        <label>故障现象<Input.TextArea disabled={disabled} value={symptom} maxLength={160} rows={2} placeholder="选填，描述设备出现的异常"
          onChange={e => {setSymptom(e.target.value); setView(undefined);}} /></label>
        <Button type="primary" htmlType="submit" disabled={disabled || !alarm.trim()}>查询手册</Button>
      </form>
    </section>
    <section className="surface fault-work">
      <h2><ReadOutlined /> 排障指引{step && manual && view && <span>第 {view.steps.length+1} 步 / 共 {manual.steps.length} 步</span>}</h2>
      {warning && <Alert showIcon type="warning" message={warning} />}
      <div role="status">
        {pending ? <p>第 {pending.step_index} 步反馈待确认 · {outcomes[pending.outcome]}</p> :
          closed ? <h3>{closed}</h3> :
          step && view && manual ? <>
            <div className="fault-progress" aria-hidden>{manual.steps.map((_,i)=><i key={i} className={i<=view.steps.length?'active':''}/>)}</div>
            <h3>{step.instruction}</h3>
            {step.manual_ref && <small>{step.manual_ref.title} · {step.manual_ref.locator}</small>}
          </> : view ? <p>反馈已记录，请重新查询手册查看下一步。</p> :
          busy ? <p>正在读取排障记录…</p> :
          !warning && <div className="fault-intro"><SafetyCertificateOutlined /><h3>从设备报警码开始</h3>
            <p>查询手册后，逐步核对设备状态并反馈结果。</p>
            <Button disabled={disabled} onClick={()=>setAlarm('E-1201')}>填入示例 E-1201</Button></div>}
      </div>
      {pending && !busy && <Button onClick={() => void retry()}>重试原上报</Button>}
      {step && !pending && <div className="fault-buttons">
        {(Object.keys(outcomes) as Outcome[]).map(outcome =>
          <Button key={outcome} type={outcome==='resolved'?'primary':'default'} danger={outcome === 'safety_hazard'} disabled={disabled}
            onClick={() => submit(outcome)}>{outcomes[outcome]}</Button>)}
      </div>}
      <p className="fault-safety"><WarningOutlined /> 遇到危险请立即停止操作，直接联系教师。</p>
      {!!view?.steps.length && <div className="fault-log"><h4>已确认记录</h4>
        {view.steps.map(item=><div key={item.step_index}>第 {item.step_index} 步
          <span>{outcomes[item.outcome]}</span>
          <p>{manual?.steps[item.step_index-1]?.instruction}</p></div>)}
      </div>}
    </section>
    </div>
    <p className="fault-note">未确认反馈在此浏览器暂存 48 小时，请及时返回此页确认。</p>
  </div>;
}
