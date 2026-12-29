"""Student demo client. The server still authenticates every operation."""
PANEL = r"""
<section class="flow" id="diagnosis" hidden aria-label="手册排障">
  <h3>手册排障 · 合成演练</h3>
  <label>报警码 <input id="alarmCode" value="E-1201" maxlength="60"></label>
  <label>现象 <input id="alarmSymptom" maxlength="160" placeholder="描述本次故障"></label>
  <button id="beginCheck">查询手册</button>
  <div id="checkStatus" role="status">提交后请等待确认。断线时请保留此标签页，恢复连接后将自动重试。</div>
  <div id="checkActions" hidden>
    <button data-feedback="resolved">已解决</button>
    <button data-feedback="still_failing">仍未解决</button>
    <button data-feedback="safety_hazard" class="warn">存在危险，转交教师</button>
  </div>
  <button id="retryCheck" hidden>重试原上报</button>
</section>
"""

CLIENT = r"""
(() => {
  const el = id => document.getElementById(id);
  const actor = demoSession.selectedOptions[0].dataset.student;
  const classId = demoSession.selectedOptions[0].dataset.classroom;
  if (!actor || !classId) return;
  const token = tok();
  const slot = 'troubleshoot:v1:' + actor + ':' + classId;
  const start = el('beginCheck'), retry = el('retryCheck'), actions = el('checkActions');
  const status = el('checkStatus');
  let session, busy = false, pending;
  el('diagnosis').hidden = false;

  function render() {
    start.disabled = busy || !!pending;
    actions.hidden = busy || !!pending || session?.state !== 'VERIFY_STEP';
    retry.hidden = busy || !pending;
  }
  async function request(path, body) {
    const response = await fetch('/api/troubleshoot/' + path, {
      method: body ? 'POST' : 'GET',
      headers: {'Content-Type': 'application/json', 'X-Session-Token': token},
      body: JSON.stringify(body), signal: AbortSignal.timeout(10000)
    });
    if (!response.ok) throw Error('No acknowledgement');
    const data = await response.json();
    if (!data.ok) throw Error('Invalid response');
    return data;
  }
  function show(view) {
    session = view;
    status.textContent = view.proposal ? '已转交教师，等待确认。' :
      view.state === 'RESOLVED' ? '已记录解决结果。' :
      '手册排障 · 第 ' + (view.steps.length + 1) + ' 步';
  }
  start.onclick = async () => {
    if (busy || pending) return;
    busy = true;
    session = null;
    render();
    try {
      const alarm_code = el('alarmCode').value.trim();
      const symptom = el('alarmSymptom').value.trim() || alarm_code;
      const plan = await request('start', {class_id: classId, symptom, alarm_code});
      if (!plan.found) {status.textContent = '手册无对应条目，请联系教师。'; return;}
      const view = await request('state?session_id=' + encodeURIComponent(plan.session_id));
      show(view);
      const item = plan.steps[view.steps.length];
      if (view.state === 'VERIFY_STEP' && item) status.textContent += ' · ' + item.instruction;
    } catch {
      status.textContent = '无法读取排障记录，请重新查询。';
    } finally { busy = false; render(); }
  };

  async function send() {
    if (busy || !pending || token !== tok()) return;
    busy = true;
    render();
    status.textContent = '等待服务器确认，请保留本标签页。';
    try {
      const view = await request('step', pending);
      const match = step => step?.operation_id === pending.operation_id &&
        step.step_index === pending.step_index && step.outcome === pending.outcome;
      const hazard = view.proposal?.detail?.hazard_report;
      const saved = view.steps.some(match) || (pending.outcome === 'safety_hazard' &&
        hazard?.operation_id === pending.operation_id && hazard.step_index === pending.step_index);
      if (view.session_id !== pending.session_id || view.class_id !== classId ||
          !saved || (pending.outcome === 'safety_hazard' && !view.proposal)) {
        status.textContent = '服务器记录与上报不符，已保留原操作，请联系教师核对。';
        return;
      }
      sessionStorage.removeItem(slot);
      pending = null;
      show(view);
    } catch {
      status.textContent = '上报尚未确认，请保留本标签页。联网后自动重试，也可手动重试。';
    } finally { busy = false; render(); }
  }
  actions.onclick = event => {
    const outcome = event.target.dataset.feedback;
    if (!outcome || busy || pending || !session) return;
    try {
      const body = {class_id: classId, session_id: session.session_id,
        step_index: session.steps.length + 1, operation_id: crypto.randomUUID(), outcome};
      sessionStorage.setItem(slot, JSON.stringify(body));
      pending = body;
    } catch {
      status.textContent = '浏览器无法暂存，本次未发送，请直接联系教师。';
      return;
    }
    void send();
  };
  try {
    pending = JSON.parse(sessionStorage.getItem(slot));
    if (pending && (pending.class_id !== classId || !pending.operation_id || !pending.session_id ||
        !Number.isInteger(pending.step_index) || !['resolved','still_failing','safety_hazard'].includes(pending.outcome))) {
      throw Error('Invalid stored request');
    }
  } catch {
    start.disabled = true;
    status.textContent = '无法核对暂存记录，已暂停自动发送，请联系教师。';
    return;
  }
  retry.onclick = send;
  window.addEventListener('online', send);
  render();
  void send();
})();
"""
