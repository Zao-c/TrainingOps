"""页面模板（V2-D01）。

从 src/api/app.py 抽出，使页面改动与 HTTP 层改动互不打架：
Agent C 在本文件接线领取按钮与真实进度，不需要动 app.py。
页面内容仍然由 app.py 的 handler 提供的 API 驱动。
"""
# 注意：必须用**原始字符串** r"""。
# 页面里的 JavaScript 含有 join('\n') 这类转义序列；若用普通字符串，
# Python 会把 \n 解释成真实换行，服务出的 HTML 就变成 join('
# ') —— 浏览器直接抛 SyntaxError，整段脚本失效（所有按钮无响应）。
# 这是一个真实发生过的缺陷（V2-D02 截图验证时发现），不是理论风险。
from .troubleshoot_panel import CLIENT, PANEL

STUDENT_HTML = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>V2 学生端 · 本地演示</title>
<style>
body{font-family:system-ui,"Microsoft YaHei",sans-serif;max-width:980px;margin:24px auto;padding:0 16px;color:#1f2937}
h1{font-size:22px} h3{font-size:15px;margin-top:22px}
.note{background:#fff7ed;border-left:4px solid #f59e0b;padding:10px 14px;font-size:13px;line-height:1.7}
label{display:inline-block;margin:8px 12px 8px 0;font-size:13px}
select,input{padding:5px 8px;font-size:13px;border:1px solid #cbd5e1;border-radius:5px}
button{margin:4px 6px 4px 0;padding:7px 12px;font-size:13px;border:1px solid #2563eb;background:#eff6ff;color:#1d4ed8;border-radius:6px;cursor:pointer}
button.warn{border-color:#dc2626;background:#fef2f2;color:#b91c1c}
button.ok{border-color:#16a34a;background:#f0fdf4;color:#15803d}
pre{background:#0f172a;color:#e2e8f0;padding:12px;border-radius:8px;overflow:auto;max-height:340px;font-size:12px;line-height:1.5}
.steps{font-size:13px;color:#475569;line-height:1.9}
.flow{background:#f8fafc;border:1px solid #e2e8f0;border-left:4px solid #2563eb;padding:10px 16px;font-size:13px;line-height:1.9;color:#334155;margin:10px 0}
.flow ol{margin:6px 0 0 18px;padding:0}
.flow li{margin:3px 0}
.feedback{background:#f0fdf4;border-left:4px solid #16a34a;padding:10px 14px;font-size:13px;line-height:1.8;white-space:pre-wrap;margin:10px 0}
code{background:#e2e8f0;padding:1px 5px;border-radius:4px}
.badge{margin:10px 0;padding:9px 13px;border-radius:7px;font-size:13px;line-height:1.7;border:1px solid #cbd5e1;background:#f8fafc}
.badge.real{border-color:#16a34a;background:#f0fdf4;color:#15803d}
.badge.local{border-color:#f59e0b;background:#fffbeb;color:#b45309}
.badge.degraded{border-color:#dc2626;background:#fef2f2;color:#b91c1c}
.answer{background:#f1f5f9;border-left:4px solid #2563eb;padding:10px 14px;font-size:13px;line-height:1.8;white-space:pre-wrap;margin:10px 0}
.source{background:#f0f9ff;border-left:4px solid #0284c7;padding:10px 14px;font-size:13px;line-height:1.8;white-space:pre-wrap;margin:10px 0}
summary{cursor:pointer;color:#38556f}
.safety{background:#fef2f2;border-left:4px solid #dc2626;padding:10px 14px;font-size:13px;line-height:1.8;white-space:pre-wrap;margin:10px 0;font-weight:600}
</style></head><body>
<h1>学生实训工作台</h1>
<nav aria-label="主要入口"><a href="/main?tab=7">预约设备</a> · <a href="/teacher">教师工作台</a></nav>
<div id="badge" class="badge">正在检测当前使用的大脑…</div>
<details><summary>演示环境说明</summary><p class="note"><b>本地演示，不是生产系统。</b> 会话由服务端预置的演示表注入，页面只能提交 token，
不能提交 user_id / role 等身份字段（提交会被拒绝，P01-F11）。业务库是 SQLite、Checkpoint 是
SqliteSaver —— 均为<b>本地替代</b>。此页面使用演示会话；
<b>知识检索默认接入真实教学资产库</b>（只返回 SAFE 内容，原始来源路径、实际检索副本、页码与
图片 ID 均可回查；Office 转换副本显式标注，不冒充原始 PPT/Word）。页面与响应不含任何学生信息、
凭据或未经审核的原始图片。真实模型密钥只在后端读取，绝不出现在本页源码或响应里。</p></details>
<div>
<label>演示会话 <select id="token">
<option value="demo-student-a" data-student="a" data-classroom="C1-SYN">学生甲（C1-SYN，本班）</option>
<option value="demo-student-b" data-student="b" data-classroom="C2-SYN">学生乙（C2-SYN，跨班）</option>
<option value="demo-teacher-1">负责教师（仅 C1-SYN）</option>
</select></label>
<label>线程 ID <input id="thread" value="TH-DEMO-001" size="22"></label>
</div>
""" + PANEL + r"""
<details class="flow">
<summary>课堂操作指引</summary>
<ol>
<li><b>看课堂任务</b>：点「1 今天要做什么」，拿到当前已发布课次的版本、目标与步骤（只读工具 get_lesson_task）。</li>
<li><b>问 AI 求助</b>：点「2 查当前课次资料」或底部「6 继续追问」，回答正文只来自本课次<b>已授权</b>资料；
下方会标注本轮数据来源（检索命中 / 未命中改任务书 / 无授权资料）。</li>
<li><b>记录困难</b>：点「预览困难记录」→ 页面会先展示要保存的内容并<b>停下等你确认</b>（此时业务库没有任何新增）；
只有你点「确认保存」才会写入一条 student_reported 记录 + 一条审计行。</li>
<li><b>上报设备异常</b>：点「7 设备异常上报」。涉及冒烟/焦味/异常运动等风险时，系统会先把安全提醒置顶，
并要求你确认后才写入。系统只做文字提醒，<b>不会</b>自动停机、断电或通知任何人。</li>
<li><b>看教师反馈</b>：点「8 查看我的困难与教师反馈」，看教师是否已在你这条记录上写入核验
（你的自报状态永远是 student_reported，不会被自动改成已核验）。</li>
</ol>
换一个线程 ID 可重来；把会话换成「学生乙」再点 1，可看到跨班 FAIL_AUTHZ。</details>
<div>
<button data-action="startMsg" data-value="今天要做什么">1 今天要做什么</button>
<button data-action="startMsg" data-value="第二步如何理解">2 查当前课次资料</button>
<button data-action="startMsg" data-value="我的进度">3 看进度</button>
</div>
<section aria-labelledby="difficulty-title">
<h3 id="difficulty-title">记录实训困难</h3>
<label>困难描述 <input id="difficultyText" size="36" value="第二步的参数设置还不会"></label>
<button data-action="previewDifficulty">预览困难记录</button>
<div id="difficultyStatus" class="answer" role="status">提交前会先显示预览。</div>
<div id="confirmActions" hidden>
<button class="ok" data-action="resumeAct" data-value="CONFIRM">确认保存</button>
<button class="warn" data-action="resumeAct" data-value="CANCEL">取消</button>
<button data-action="resumeAct" data-value="MODIFY">修改</button>
</div>
</section>
<div>
<label>追问（同一 thread，第七轮新增）<input id="followup" value="那第二步怎么理解" size="34"></label>
<button data-action="turnMsg">6 继续追问（mode=turn）</button>
<button class="warn" data-action="startMsg" data-value="现在还有焦味，帮我上报">7 设备异常上报（安全升格）</button>
</div>
<div>
<button class="ok" data-action="loadFeedback">8 查看我的困难与教师反馈</button>
</div>
<div id="feedback" class="feedback" style="display:none"></div>

<h3>教学任务与真实进度（V2-D01）</h3>
<p class="note" style="margin-top:6px">下面的数字全部来自真实数据库行（任务表 / 领取表 / 进度事件表），
不是写死的文案。领取是幂等的：重复领取会返回同一条 training_run_id（created=false），不会产生第二个训练。
身份仍然只由服务端按会话注入，页面只能提交业务参数。</p>
<div>
<button data-action="loadTasks">9 我的任务列表</button>
<button class="ok" data-action="doClaim">10 领取当前任务</button>
</div>
<div>
<label>记录第几步 <select id="stepNo"><option value="1">1</option><option value="2">2</option><option value="3">3</option></select></label>
<button data-action="doProgress">11 记录一步进度</button>
<button class="ok" data-action="doSubmit">12 提交训练结果</button>
<button data-action="loadRealProgress">13 看真实进度</button>
</div>
<div id="taskBox" style="font-size:13px;color:#475569;line-height:1.8">（尚未加载；点「9 我的任务列表」。）</div>
<div id="progressBox" style="font-size:13px;color:#475569;line-height:1.8">（尚未加载；领取后点「13 看真实进度」。）</div>
<h3>Agent 回答</h3>
<div id="answer" class="answer">（尚未请求）</div>
<div id="source" class="source" style="display:none"></div>
<div id="safety" class="safety" style="display:none"></div>
<details><summary>技术详情（JSON）</summary><pre id="out">（尚未请求）</pre></details>
<div>
<button data-action="showTrace">刷新脱敏 Trace（最近 10 条）</button>
<a href="/teacher"><button>打开教师端</button></a>
</div>
<h3>脱敏 Trace</h3><pre id="trace">（尚未刷新）</pre>
<script>
var demoSession = document.getElementById('token');
var demoRole = history.state && history.state.demoRole;
if (Array.from(demoSession.options).some(function(option){ return option.value === demoRole; })) {
  demoSession.value = demoRole;
}
demoSession.addEventListener('change', function(){
  history.replaceState({demoRole:demoSession.value}, '');
  window.location.reload();
});
function tok(){ return demoSession.value; }
function tid(){ return document.getElementById('thread').value; }
function show(j){ document.getElementById('out').textContent = JSON.stringify(j, null, 2); }

/* Round-8: 明确显示「真实模型 / 本地模拟」，并且真实接口降级时必须说实话。
   徽章来自服务端 /api/health 与每次 /api/agent/turn 的 router_mode 字段，
   不是前端写死的文案。 */
/* Round-9 req.4: 说清楚模型到底参与了多少。
   模型只做「意图判断 / 工具选择」，回答正文来自已授权课次任务书与课程资料，
   所有写入都必须经过学生明确确认 + 数据库事务。不能让人误以为整页内容是 AI 生成的。
   另外：未登录的 /api/health 不再返回密钥指纹，页面也不显示。 */
function paintBadge(mode, degraded, detail, reason){
  var el = document.getElementById('badge');
  var cls = 'badge', txt = '';
  if (mode === 'real_model'){
    var mid = (detail && detail.model_id) ? detail.model_id : 'deepseek-flash';
    if (degraded){
      cls += ' degraded';
      txt = '真实模型接口本轮失败 → 已降级为本地规则，未伪造成功。' +
            (reason ? ('原因：' + reason) : '');
    } else {
      cls += ' real';
      txt = '真实模型已接入（' + mid + '）：模型只负责判断你的意图、选择只读工具；' +
            '回答正文来自已授权的课次任务书与课程资料；任何写入都必须你本人确认后由后端事务完成。' +
            '健康检查接口不返回密钥指纹。';
    }
  } else {
    cls += ' local';
    txt = '本地模拟：确定性关键词规则（未配置真实模型，所有回答都不是 AI 生成）';
  }
  el.className = cls;
  el.textContent = txt;
}

async function loadHealth(){
  try{
    var r = await fetch('/api/health');
    var h = await r.json();
    paintBadge(h.router_mode, false, h.router_detail, null);
  }catch(e){ /* 页面仍可用 */ }
}

/* Round-9 req.5: 「检索没命中」和「模型/路由失败」必须分开显示，
   并且要说清这轮回答的数据来源到底是什么（已授权资料 / 当前任务书 / 无）。 */
function paintSource(j){
  var el = document.getElementById('source');
  if (!el) { return; }
  if (!j || (!j.retrieval_status && !j.failure_kind)){
    el.style.display = 'none'; el.textContent = ''; return;
  }
  var statusMap = {
    'HIT': '资料检索命中（引用来自当前课次已授权资料）',
    'MISS_NO_MATCH': '资料检索未命中（没有匹配的已授权片段，未虚构来源）',
    'MISS_TASKBOOK_FALLBACK': '资料检索未命中，改用当前课次任务书作答（已标注来源）',
    'NO_AUTHORIZED_MATERIAL': '当前课次没有可用授权资料',
    'REAL_LIBRARY_UNAVAILABLE': '真实教学资产库不可用：已明确报错，绝不退回合成资料'
  };
  var lines = [];
  if (j.retrieval_status){
    lines.push('数据来源：' + (statusMap[j.retrieval_status] || j.retrieval_status));
  }
  if (j.failure_kind === 'ROUTER_DEGRADED'){
    lines.push('这一轮是「路由失败」：真实模型调用没有成功，系统降级为本地规则，没有猜测你的意图。'
      + (j.failure_reason ? ('原因：' + j.failure_reason) : ''));
  } else if (j.failure_kind === 'RETRIEVAL_MISS'){
    lines.push('这一轮不是路由失败：模型/路由正常，只是当前课次没有匹配的已授权资料片段。');
  }
  el.style.display = 'block';
  el.textContent = lines.join('\n');
}

function render(j){
  if (j && j.answer !== undefined){
    document.getElementById('answer').textContent = j.answer || '（无文本回答）';
  }
  paintSource(j);
  var s = document.getElementById('safety');
  if (j && j.safety_advisory){
    s.style.display = 'block';
    s.textContent = j.safety_advisory;
  } else {
    s.style.display = 'none';
    s.textContent = '';
  }
  if (j && j.router_mode){
    paintBadge(j.router_mode, j.router_degraded, null, j.router_reason);
  }
}

async function call(pathname, opts){
  var context = studentContext;
  var r = await fetch(pathname, opts);
  var j = await r.json();
  if (context !== studentContext) return null;
  show(j);
  render(j);
  return j;
}
async function agent(extra){
  var body = {thread_id: tid()};
  for (var k in extra){ body[k] = extra[k]; }
  return call('/api/agent/turn', {method:'POST',
    headers:{'Content-Type':'application/json','X-Session-Token':tok()},
    body: JSON.stringify(body)});
}
function startMsg(m){ return agent({mode:'start', message:m}); }
function resumeAct(a){ return agent({mode:'resume', confirm_action:a}); }
function turnMsg(){ return agent({mode:'turn', message: document.getElementById('followup').value}); }
/* Round-9 req.3: 学生自己的闭环视图 —— 我提的困难，教师有没有反馈。
   学生自报状态永远是 student_reported；teacher_feedback 是独立核验事实。
   服务端按会话映射 training_run_id，页面不能指定别人的 run。 */
async function loadFeedback(){
  var context = studentContext;
  var el = document.getElementById('feedback');
  var r = await fetch('/api/my/records', {headers:{'X-Session-Token':tok()}});
  var j = await r.json();
  if (context !== studentContext) return;
  show(j);
  if (!j || j.ok === false){
    el.style.display = 'block';
    el.textContent = '读取失败：' + ((j && j.fail_code) || 'unknown') + ' — ' + ((j && j.message) || '');
    return;
  }
  var recs = j.records || [];
  if (!recs.length){
    el.style.display = 'block';
    el.textContent = '当前没有你提交的困难记录（点「预览困难记录」并确认保存后会出现在这里）。';
    return;
  }
  var lines = ['我的困难记录（共 ' + recs.length + ' 条，教师已核验 ' + (j.verified_count || 0) + ' 条）'];
  for (var i = 0; i < recs.length; i++){
    var x = recs[i], fb = x.teacher_feedback;
    lines.push('');
    lines.push((i + 1) + '. ' + x.record_id + ' · ' + (x.status === 'student_reported' ? '已由学生提交' : x.status));
    lines.push('   ' + x.summary);
    if (fb){
      lines.push('   教师反馈：' + fb.verdict + (fb.comment ? ('（' + fb.comment + '）') : ''));
    } else {
      lines.push('   教师反馈：暂无（你的自报状态不会因此变成已核验）');
    }
  }
  if (j.feedback_readable === false){
    lines.push('');
    lines.push('注意：本轮教师反馈读取失败，上面的「暂无」只代表没读到，不代表教师没反馈。');
  }
  el.style.display = 'block';
  el.textContent = lines.join('\n');
}

/* ================= V2-D01：教学任务生命周期 =================
   全部走真实接口，页面不伪造任何数字：
     GET  /api/student/tasks                      本班已发布任务
     POST /api/student/tasks/{tv}/claim           领取（幂等）
     POST /api/student/tasks/{tv}/progress        记录一步
     POST /api/student/tasks/{tv}/submit          提交结果
     GET  /api/student/tasks/{tv}/progress        真实进度
   当前任务版本由服务端/接口返回，页面不硬编码 TV-xxx。 */
var curTask = { task_version_id: '', task_id: '', title: '' };

function esc2(s){
  return String(s == null ? '' : s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
}

async function sjson(pathname, opts){
  var r = await fetch(pathname, opts || {});
  var j = await r.json();
  show(j);
  return { status: r.status, body: j };
}

function authHeaders(extra){
  var h = {'X-Session-Token': tok()};
  for (var k in (extra || {})) { h[k] = extra[k]; }
  return h;
}

async function loadTasks(){
  var el = document.getElementById('taskBox');
  var res = await sjson('/api/student/tasks', {headers: authHeaders()});
  var j = res.body;
  if (!j || j.ok === false){
    el.textContent = '读取任务列表失败：' + ((j && j.fail_code) || 'unknown') + ' — ' + ((j && j.message) || '');
    return;
  }
  var ts = j.tasks || [];
  if (!ts.length){
    el.textContent = '本班当前没有已发布的任务（教师发布后会出现在这里）。';
    return;
  }
  var lines = ['本班已发布任务（共 ' + ts.length + ' 个）'];
  for (var i = 0; i < ts.length; i++){
    var t = ts[i];
    lines.push('');
    lines.push((i + 1) + '. ' + (t.title || '(无标题)') + ' · 状态 ' + t.status);
    lines.push('   版本 ' + t.task_version_id + ' · ' + (t.steps || []).length + ' 步 · 班级 ' + t.class_id);
    if (t.goal){ lines.push('   目标：' + t.goal); }
  }
  el.textContent = lines.join('\n');
  // 默认选中第一个，供「领取 / 记录 / 提交 / 看进度」使用
  if (!curTask.task_version_id){
    curTask.task_version_id = ts[0].task_version_id;
    curTask.task_id = ts[0].task_id || '';
    curTask.title = ts[0].title || '';
  }
  var sel = document.getElementById('stepNo');
  var n = (ts[0].steps || []).length || 3;
  if (sel){
    var opts = '';
    for (var k = 1; k <= n; k++){ opts += '<option value="' + k + '">' + k + '</option>'; }
    sel.innerHTML = opts;
  }
}

async function ensureTask(){
  if (curTask.task_version_id){ return curTask.task_version_id; }
  await loadTasks();
  return curTask.task_version_id;
}

async function doClaim(){
  var el = document.getElementById('taskBox');
  var tv = await ensureTask();
  if (!tv){ el.textContent = '没有可领取的任务：请先确认本班任务已发布。'; return; }
  var res = await sjson('/api/student/tasks/' + encodeURIComponent(tv) + '/claim',
    {method: 'POST', headers: authHeaders({'Content-Type': 'application/json'}), body: '{}'});
  var j = res.body;
  if (!j || j.ok === false){
    el.textContent = '领取失败：HTTP ' + res.status + ' ' + ((j && j.fail_code) || '') + ' — ' + ((j && j.message) || '');
    return;
  }
  var lines = [];
  lines.push(j.created ? '领取成功（首次领取）' : '你已经领取过这个任务（幂等重放，没有重复建训练）');
  lines.push('claim_id：' + j.claim_id);
  lines.push('training_run_id：' + j.training_run_id);
  lines.push('状态：' + j.status + ' · 领取时间：' + (j.claimed_at || ''));
  lines.push('');
  lines.push('提示：再点一次「10 领取当前任务」会返回同一条记录（created=false）。');
  el.textContent = lines.join('\n');
}

async function doProgress(){
  var el = document.getElementById('progressBox');
  var tv = await ensureTask();
  if (!tv){ el.textContent = '请先领取任务。'; return; }
  var stepNo = parseInt(document.getElementById('stepNo').value || '1', 10);
  var res = await sjson('/api/student/tasks/' + encodeURIComponent(tv) + '/progress',
    {method: 'POST', headers: authHeaders({'Content-Type': 'application/json'}),
     body: JSON.stringify({step_no: stepNo, event: 'step_done'})});
  var j = res.body;
  if (!j || j.ok === false){
    el.textContent = '记录进度失败：HTTP ' + res.status + ' ' + ((j && j.fail_code) || '') + ' — ' + ((j && j.message) || '');
    return;
  }
  el.textContent = '已记录第 ' + j.step_no + ' 步（事件 ' + j.event + '）\n' +
    (j.created ? '本次是新增事件' : '本次是幂等重放，没有重复记一步') + '\n' +
    'training_run_id：' + j.training_run_id + '\n\n点「13 看真实进度」查看累计结果。';
}

async function doSubmit(){
  var el = document.getElementById('progressBox');
  var tv = await ensureTask();
  if (!tv){ el.textContent = '请先领取任务。'; return; }
  var res = await sjson('/api/student/tasks/' + encodeURIComponent(tv) + '/submit',
    {method: 'POST', headers: authHeaders({'Content-Type': 'application/json'}), body: '{}'});
  var j = res.body;
  if (!j || j.ok === false){
    el.textContent = '提交失败：HTTP ' + res.status + ' ' + ((j && j.fail_code) || '') + ' — ' + ((j && j.message) || '');
    return;
  }
  el.textContent = '提交完成\n状态：' + j.status + '\n提交时间：' + (j.submitted_at || '') +
    '\n' + (j.created ? '本次为首次提交' : '本次为幂等重放（已提交过）');
}

async function loadRealProgress(){
  var el = document.getElementById('progressBox');
  var tv = await ensureTask();
  if (!tv){ el.textContent = '请先领取任务。'; return; }
  var res = await sjson('/api/student/tasks/' + encodeURIComponent(tv) + '/progress', {headers: authHeaders()});
  var j = res.body;
  if (!j || j.ok === false){
    el.textContent = '读取真实进度失败：HTTP ' + res.status + ' ' + ((j && j.fail_code) || '') + ' — ' + ((j && j.message) || '');
    return;
  }
  var lines = [];
  lines.push('真实进度（由领取状态 + 进度事件行计算，非写死文案）');
  lines.push('任务：' + j.task_version_id + ' · training_run_id：' + j.training_run_id);
  lines.push('完成 ' + j.completed_steps + '/' + j.total_steps + ' 步（' + j.percent + '%），当前第 ' + j.current_step + ' 步');
  lines.push('领取状态：' + j.claim_status + ' · 已提交：' + (j.submitted ? '是' : '否') +
             ' · 困难记录：' + j.difficulty_count + ' 条');
  if (j.progress_text){ lines.push('说明：' + j.progress_text); }
  if ((j.events || []).length){
    lines.push('');
    lines.push('进度事件明细：');
    for (var i = 0; i < j.events.length; i++){
      var e = j.events[i];
      lines.push('  · 第 ' + e.step_no + ' 步 ' + e.event + (e.note ? ('（' + e.note + '）') : '') + ' @ ' + (e.created_at || ''));
    }
  }
  el.textContent = lines.join('\n');
}

async function showTrace(){
  var r = await fetch('/api/trace?limit=10', {headers:{'X-Session-Token':tok()}});
  document.getElementById('trace').textContent = JSON.stringify(await r.json(), null, 2);
}
var studentContext = 0;
var agentBusy = false;
var difficultyStatus = document.getElementById('difficultyStatus');
var confirmActions = document.getElementById('confirmActions');

async function runStudentAction(button){
  var name = button.dataset.action;
  var value = button.dataset.value;
  var actions = {loadFeedback, loadTasks, doClaim, doProgress,
                 doSubmit, loadRealProgress, showTrace};
  if (Object.prototype.hasOwnProperty.call(actions, name)) {
    await actions[name]();
    return;
  }
  if (agentBusy || (name === 'resumeAct' && confirmActions.hidden)) return;
  agentBusy = true;
  var context = studentContext;
  var j;
  try {
    if (name === 'previewDifficulty') {
      var message = document.getElementById('difficultyText').value.trim();
      if (!message) {
        difficultyStatus.textContent = '请填写遇到的困难。';
        return;
      }
      confirmActions.hidden = true;
      difficultyStatus.textContent = '正在准备预览…';
      j = await startMsg('请帮我记录困难：' + message);
    } else if (name === 'startMsg') {
      j = await startMsg(value);
    } else if (name === 'resumeAct') {
      j = await resumeAct(value);
    } else if (name === 'turnMsg') {
      j = await turnMsg();
    }
    if (!j || context !== studentContext) return;
    if (j.ok === false) {
      difficultyStatus.textContent = '操作失败。' + (j.message || j.error_code || '请重试。');
    } else if (j.interrupt_value) {
      var proposal = j.interrupt_value;
      var description = proposal.summary || proposal.preview || '';
      difficultyStatus.textContent = '等待确认 · 尚未保存\n' + description;
      confirmActions.hidden = false;
    } else if (name === 'resumeAct') {
      confirmActions.hidden = true;
      if (value === 'CONFIRM' && j.readback_found === true) {
        difficultyStatus.textContent = '已保存。你可以查看已提交的记录。';
        if (j.write_kind === 'difficulty') await loadFeedback();
      } else if (value === 'CONFIRM') {
        difficultyStatus.textContent = '暂未读到保存结果，请检查记录。';
      } else {
        difficultyStatus.textContent = value === 'CANCEL' ? '已取消。' : '请修改描述，再预览一次。';
      }
    }
  } finally {
    agentBusy = false;
  }
}

document.addEventListener('click', function(event){
  var button = event.target.closest('button[data-action]');
  if (!button) return;
  runStudentAction(button).catch(function(){
    difficultyStatus.textContent = '连接失败，请重试。';
  });
});
document.getElementById('thread').addEventListener('change', function(){
    studentContext++;
    confirmActions.hidden = true;
    difficultyStatus.textContent = '提交前会先显示预览。';
    var feedback = document.getElementById('feedback');
    feedback.style.display = 'none';
    feedback.textContent = '';
    document.getElementById('answer').textContent = '（尚未请求）';
    document.getElementById('out').textContent = '（尚未请求）';
    paintSource(null);
    document.getElementById('safety').style.display = 'none';
    document.getElementById('safety').textContent = '';
});
loadHealth();
""" + CLIENT + r"""
</script></body></html>
""";


# 同上：必须用原始字符串，否则 JS 里的 \n 会被 Python 吃掉。
TEACHER_HTML = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>V2 教师端 · 本地演示</title>
<style>
body{font-family:system-ui,"Microsoft YaHei",sans-serif;max-width:980px;margin:24px auto;padding:0 16px;color:#1f2937}
h1{font-size:22px} h3{font-size:15px;margin-top:22px}
.note{background:#eff6ff;border-left:4px solid #2563eb;padding:10px 14px;font-size:13px;line-height:1.7}
label{display:inline-block;margin:8px 12px 8px 0;font-size:13px}
select{padding:5px 8px;font-size:13px;border:1px solid #cbd5e1;border-radius:5px}
button{margin:4px 6px 4px 0;padding:7px 12px;font-size:13px;border:1px solid #2563eb;background:#eff6ff;color:#1d4ed8;border-radius:6px;cursor:pointer}
button.warn{border-color:#dc2626;background:#fef2f2;color:#b91c1c}
pre{background:#0f172a;color:#e2e8f0;padding:12px;border-radius:8px;overflow:auto;max-height:360px;font-size:12px;line-height:1.5}
.badge{margin:10px 0;padding:9px 13px;border-radius:7px;font-size:13px;line-height:1.7;border:1px solid #cbd5e1;background:#f8fafc}
.badge.real{border-color:#16a34a;background:#f0fdf4;color:#15803d}
.badge.local{border-color:#f59e0b;background:#fffbeb;color:#b45309}
.note.warnbox{background:#fef2f2;border-left-color:#dc2626;color:#7f1d1d}
table{width:100%;border-collapse:collapse;font-size:13px;margin:10px 0}
th,td{border:1px solid #cbd5e1;padding:6px 8px;text-align:left;vertical-align:top}
th{background:#f1f5f9}
tr.safety td{background:#fef2f2}
tr.verified td{background:#f0fdf4}
.table-scroll{overflow-x:auto}
summary{cursor:pointer;color:#38556f}
.flow{background:#f8fafc;border:1px solid #e2e8f0;border-left:4px solid #2563eb;padding:10px 16px;font-size:13px;line-height:1.9;color:#334155;margin:10px 0}
.flow ol{margin:6px 0 0 18px;padding:0}
.flow li{margin:3px 0}
</style></head><body>
<h1>教师实训工作台</h1>
<nav aria-label="主要入口"><a href="/">学生工作台</a> · <a href="/ops">运营看板</a></nav>
<details><summary>班级核验与安全说明</summary>
<p class="note"><b>关键业务规则：</b>学生自报的困难状态是 <code>student_reported</code>，
教师看到它<b>不等于</b>核验通过。<code>teacher_verified</code> 只能由教师在自己权限范围内
显式写入。<b>Round-8 起教师端可以真的做核验</b>（写独立的核验表 + 审计行），
但学生自报的原始状态<b>永远不会</b>被自动改写成已核验（F09）。
越权查看别的班级必须返回 FAIL_AUTHZ，而不是悄悄返回空列表或伪造 404。</p>
<div id="badge" class="badge">正在检测当前使用的大脑…</div>
<div id="persist" class="note" style="background:#f0f9ff;border-left:4px solid #0284c7">（正在检测数据库后端…）</div>
<p class="note warnbox"><b>安全说明：</b>本系统对冒烟、焦味、异常运动等描述只做<b>文字提醒</b>
（提醒学生停止操作并联系现场教师）。系统<b>不会</b>自动通知教师、<b>不会</b>停机断电、
<b>不会</b>完成任何安全处置；队列需要教师主动刷新才能看到新记录。</p>
<div class="flow">
<b>教师操作流程（按顺序）：</b>
<ol>
<li><b>看本班困难</b>：点「查看 C1-SYN 困难」，表格里会显示每条困难的学生自报状态，
以及「是否有教师核验」这一独立事实。</li>
<li><b>看安全队列</b>：点「安全优先队列」，SAFETY 类别永远排在最前；冒烟/焦味等记录会在这里出现。</li>
<li><b>显式核验</b>：在队列里点「核验通过 / 需修改」，只写独立核验表 + 审计行；
队列里的学生自报状态依旧是 student_reported，系统不会因此认为设备已排除风险。</li>
<li><b>学生看到反馈</b>：学生端「8 查看我的困难与教师反馈」会显示你的处理结果，
但学生的自报状态仍然不会被自动改成已核验（F09）。</li>
</ol>
越权查看别班必须返回 FAIL_AUTHZ，不是空列表、也不是伪造 404。</div></details>
<label>演示会话 <select id="token">
<option value="demo-teacher-1">负责教师（仅 C1-SYN）</option>
<option value="demo-student-a">学生甲（C1-SYN）</option>
<option value="demo-student-b">学生乙（C2-SYN）</option>
</select></label>
<section aria-labelledby="booking-title">
<h3 id="booking-title">待审批设备预约</h3>
<button type="button" data-action="loadBookings">刷新预约</button>
<div id="bookingStatus" class="badge" role="status">正在读取本班预约…</div>
<div id="bookingQueue" class="table-scroll"></div>
</section>
<div>
<button data-action="loadDiff" data-value="C1-SYN">查看 C1-SYN 困难（有权）</button>
<button class="warn" data-action="loadDiff" data-value="C2-SYN">尝试查看 C2-SYN（应 403）</button>
<button data-action="loadQueue" data-value="C1-SYN">安全优先队列 C1-SYN（SAFETY 在前）</button>
<button class="warn" data-action="loadQueue" data-value="C2-SYN">安全队列 C2-SYN（应 403）</button>
<button data-action="showTrace">刷新脱敏 Trace</button>
<a href="/"><button>返回学生端</button></a>
</div>
<div>
<button data-action="loadMyTasks">查看本班教学任务</button>
<button class="ok" data-action="loadCompletions">查看本班完成情况</button>
</div>
<div>
<!-- 阶段 3：运营看板入口。用普通链接而不是脚本跳转：
     CSP 的 script-src 不放行 inline 处理器，链接不受此限制。
     运营页只显示授权班级，越权由服务端 403 拦下。 -->
<a href="/ops" id="opsEntry"><button class="ok">打开运营看板（设备 / 任务 / 工单）</button></a>
</div>
<h3>教师工作台 · 活动看板（V2-D03）</h3>
<p class="note">本区所有数字都来自真实业务行，且每个指标都自带<strong>分子 / 分母 / 状态定义 /
计算规则 / 数据来源 / 权限范围</strong>六项声明（点「查看口径」展开）。
完成率与领取率分开统计：<b>完成 = 学生已提交</b>，教师核验是质量环节、不是完成条件。</p>
<label>班级 <select id="dashClass" data-change="refreshDashboard">
<option value="">（我的全部授权班级）</option>
</select></label>
<div>
<button class="ok" data-action="refreshDashboard">刷新看板</button>
<button data-action="loadPending">看待核验记录</button>
<button data-action="toggleMetricHelp">查看口径说明</button>
</div>
<div id="dashSummary" class="badge" style="font-size:13px">（尚未加载；点「刷新看板」。）</div>
<div id="dashTasks" style="font-size:13px;color:#475569;line-height:1.8">（任务进度统计将显示在这里。）</div>
<div id="metricHelp" style="display:none;font-size:12px;color:#475569;line-height:1.7;background:#f8fafc;border:1px solid #e2e8f0;border-left:4px solid #2563eb;padding:10px 14px;margin:8px 0">
<b>看板指标口径（与 D-03-DASHBOARD-CONTRACT.md §3 一致）</b>
<ul>
<li><b>应参与学生数（分母）</b>：enrollments 中该班 role='student' 的行数。所有"率"的分母都是它。</li>
<li><b>领取率</b> = 已领取 / 应参与学生数。已领取 = task_claims 中该任务的去重行数。</li>
<li><b>提交率</b> = 已提交 / 应参与学生数。</li>
<li><b>完成率</b> = (已提交 ∪ 已核验) / 应参与学生数。<b>完成 = 学生已提交</b>。</li>
<li><b>核验率</b> = 已核验 / 已提交（分母是<b>已提交</b>，不是全班人数）。</li>
<li><b>进行中</b> = claim.status='claimed'；<b>已提交</b> = claim.status='submitted'。</li>
<li><b>已核验</b> = task_review_records 中存在 verdict='verified' 的行（独立事实，不改写学生自报状态）。</li>
<li><b>逾期</b> = deadline 非空、且已过当前 UTC 时间、且任务仍为 published。deadline 为空不算逾期。</li>
</ul>
</div>

<h3>待核验训练记录（可单条或批量核验）</h3>
<div>
<button class="ok" data-action="loadPending">刷新待核验列表</button>
<button data-action="bulkReview" data-value="verified">批量核验通过</button>
<button class="warn" data-action="bulkReview" data-value="rejected">批量退回</button>
<label style="margin-left:8px"><input type="checkbox" id="pendingAll" data-change="toggleAllPending"> 全选</label>
</div>
<div id="pendingBox" style="font-size:13px;color:#475569;line-height:1.8">（尚未加载；点「刷新待核验列表」。）</div>
<div id="reviewResult" style="font-size:13px;line-height:1.8"></div>

<h3>本班教学任务与完成情况（V2-D01）</h3>
<div id="taskAdminBox" style="font-size:13px;color:#475569;line-height:1.8">（尚未加载；点上面的「查看本班教学任务」或「查看本班完成情况」。）</div>
<h3>本班困难视图（含「是否已有教师核验」）</h3>
<div id="diffBox" style="font-size:13px;color:#475569;line-height:1.8">（尚未加载；点上面的「查看 C1-SYN 困难」。）</div>
<h3>安全优先队列（可直接核验）</h3>
<div id="queueBox" style="font-size:13px;color:#475569;line-height:1.8">（尚未加载；SAFETY 先、严重度降序、最新在后。
核验只会写独立核验表 + 审计行，<b>不会</b>把学生自报改成已核验。）</div>
<details><summary>技术详情（JSON）</summary><pre id="out">（尚未请求）</pre></details>
<h3>脱敏 Trace</h3><pre id="trace">（尚未刷新）</pre>
<script>
var demoSession = document.getElementById('token');
var demoRole = history.state && history.state.demoRole;
if (Array.from(demoSession.options).some(function(option){ return option.value === demoRole; })) {
  demoSession.value = demoRole;
}
demoSession.addEventListener('change', function(){
  history.replaceState({demoRole:demoSession.value}, '');
  window.location.reload();
});
function tok(){ return demoSession.value; }
function show(j){ document.getElementById('out').textContent = JSON.stringify(j, null, 2); }
/* Round-9 req.3: 教师在困难视图里必须能直接看到「是否已有教师核验」，
   同时明确学生自报状态不会被改写（F09）。越权必须红字说清是正确行为。 */
function renderDiff(j, cls){
  var box = document.getElementById('diffBox');
  if (!box) { return; }
  if (!j || j.ok === false){
    box.innerHTML = '<b>请求失败：</b>' + esc((j && j.fail_code) || 'unknown') + ' — ' +
      esc((j && j.message) || '') +
      '<br><span style="color:#b91c1c">越权必须被拒绝（FAIL_AUTHZ），这是正确行为，不是 bug。</span>';
    return;
  }
  var recs = j.records || [];
  if (!recs.length){
    box.innerHTML = '该班级当前没有困难记录。';
    return;
  }
  var h = '<table><tr><th>记录</th><th>学生自报状态</th><th>困难描述</th><th>教师核验（独立事实）</th><th>操作</th></tr>';
  for (var i = 0; i < recs.length; i++){
    var r = recs[i], v = r.teacher_verification;
    h += '<tr class="' + (v ? 'verified' : '') + '">';
    h += '<td>' + esc(r.record_id) + '<br><span style="color:#64748b">' + esc(r.operation_id) + '</span></td>';
    h += '<td>' + esc(r.status) + '<span style="color:#64748b">（恒为学生自报）</span></td>';
    h += '<td>' + esc(r.summary) + '</td>';
    if (v){
      h += '<td>' + esc(v.verdict) + (v.comment ? ('<br><span style="color:#64748b">' + esc(v.comment) + '</span>') : '') + '</td>';
    } else {
      h += '<td style="color:#64748b">暂无</td>';
    }
    var data = ' data-record="' + esc(r.record_id) + '" data-run="' + esc(r.training_run_id)
      + '" data-class-id="' + esc(cls) + '"';
    h += '<td><button data-action="verifyDiff" data-value="teacher_verified"' + data + '>核验通过</button>'
      + '<button class="warn" data-action="verifyDiff" data-value="needs_revision"' + data + '>需修改</button></td>';
    h += '</tr>';
  }
  h += '</table>';
  h += '<div style="color:#b45309">共 ' + recs.length + ' 条；已有教师核验行 ' +
       (j.verified_count || 0) + ' 条。' +
       (j.verification_readable === false
         ? '本轮核验读取失败，「暂无」只代表没读到。'
         : '看「教师核验」列不会改变「学生自报状态」列。') + '</div>';
  box.innerHTML = h;
}

/* Round-9 req.3: 学生端「查看我的困难与教师反馈」读的就是这张核验表，
   所以教师必须在困难视图里就能核验，而不是只能去异常队列里核验另一种记录。
   写入的仍然只有核验行 + 审计行；学生自报状态不会被改写（F09）。 */
async function verifyDiff(recordId, runId, cls, verdict){
  var op = 'OP-' + Math.random().toString(16).slice(2, 14);
  var r = await fetch('/api/teacher/verify_difficulty', {method:'POST',
    headers:{'Content-Type':'application/json','X-Session-Token':tok()},
    body: JSON.stringify({operation_id: op, record_id: recordId,
                          training_run_id: runId, class_id: cls,
                          verdict: verdict, comment: ''})});
  var j = await r.json();
  show(j);
  await loadDiff(cls);
}
async function loadDiff(c){
  var r = await fetch('/api/teacher/difficulties?class_id=' + encodeURIComponent(c),
    {headers:{'X-Session-Token':tok()}});
  var j = await r.json();
  show(j);
  renderDiff(j, c);
}
async function loadQueue(c){
  // Round-7: SAFETY 先、severity 降序；越权必须是 FAIL_AUTHZ，不是空列表。
  var r = await fetch('/api/anomaly/queue?class_id=' + encodeURIComponent(c),
    {headers:{'X-Session-Token':tok()}});
  var j = await r.json();
  show(j);
  renderQueue(j, c);
}

function esc(s){
  /* V2-D05 / R-2：innerHTML 前的输出编码。补上 " 与 ' 的转义，
     防止属性值注入（如 <img onerror=...> 之外的属性逃逸）。 */
  return String(s === null || s === undefined ? '' : s)
    .replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')
    .replace(/"/g,'&quot;').replace(/'/g,'&#39;');
}

/* Round-8: 教师真正能做什么 —— 看队列 + 显式核验。
   核验按钮调用 POST /api/anomaly/verify，落独立核验表；报告状态仍是
   student_reported（F09），页面上必须同时显示这两件事，避免让人误以为
   「核验 = 系统认定安全」或「系统已处置」。 */
function renderQueue(j, cls){
  var box = document.getElementById('queueBox');
  if (!j || j.ok === false){
    box.innerHTML = '<b>请求失败：</b>' + esc((j && j.fail_code) || 'unknown') +
      ' — ' + esc((j && j.message) || '') +
      '<br><span style="color:#b91c1c">越权必须被拒绝（FAIL_AUTHZ），这是正确行为，不是 bug。</span>';
    return;
  }
  var q = j.queue || [];
  if (!q.length){
    box.innerHTML = '该班级当前没有异常记录。';
    return;
  }
  var h = '<table><tr><th>记录</th><th>类别/严重度</th><th>学生自报状态</th><th>描述</th><th>教师核验</th></tr>';
  for (var i = 0; i < q.length; i++){
    var r = q[i];
    var safe = r.category === 'SAFETY';
    h += '<tr class="' + (safe ? 'safety' : '') + '">';
    h += '<td>' + esc(r.record_id) + '<br><span style="color:#64748b">' + esc(r.created_at) + '</span></td>';
    h += '<td>' + esc(r.category) + ' / ' + esc(r.severity_label) + ' (' + esc(r.severity) + ')</td>';
    h += '<td>' + esc(r.claim_status || r.status) + '<br><span style="color:#64748b">核验行已存在=' + (r.verified ? '是' : '否') + '</span></td>';
    h += '<td>' + esc(r.description) + '</td>';
    var data = ' data-record="' + esc(r.record_id) + '" data-class-id="' + esc(cls) + '"';
    h += '<td><button data-action="verify" data-value="teacher_verified"' + data + '>核验通过</button>'
      + '<button class="warn" data-action="verify" data-value="needs_revision"' + data + '>需修改</button></td>';
    h += '</tr>';
  }
  h += '</table>';
  h += '<div style="color:#b45309">核验只写核验表与审计行；队列里的 status 依旧是 student_reported。' +
       '本系统不会因此认为设备已排除风险，也不会通知任何人。</div>';
  box.innerHTML = h;
}

async function verify(reportId, cls, verdict){
  var op = 'OP-' + Math.random().toString(16).slice(2, 14);
  var r = await fetch('/api/anomaly/verify', {method:'POST',
    headers:{'Content-Type':'application/json','X-Session-Token':tok()},
    body: JSON.stringify({operation_id: op, report_id: reportId,
                          class_id: cls, verdict: verdict})});
  var j = await r.json();
  show(j);
  await loadQueue(cls);
}
async function showTrace(){
  var r = await fetch('/api/trace?limit=10', {headers:{'X-Session-Token':tok()}});
  document.getElementById('trace').textContent = JSON.stringify(await r.json(), null, 2);
}
/* Round-9 req.4: 教师端同样说明「模型只做意图判断」，且不再显示密钥指纹。 */
async function loadHealth(){
  try{
    var r = await fetch('/api/health'); var h = await r.json();
    var el = document.getElementById('badge');
    if (h.router_mode === 'real_model'){
      var d = h.router_detail || {};
      el.className = 'badge real';
      el.textContent = '真实模型已接入（' + (d.model_id || 'deepseek-flash') + '）：' +
        '模型只负责学生端的意图判断与只读工具选择；本页的困难记录与异常队列全部来自数据库，' +
        '不是模型生成的。健康检查不返回密钥指纹。';
    } else {
      el.className = 'badge local';
      el.textContent = '本地模拟：确定性关键词规则（未配置真实模型；本页显示的全部内容都不是 AI 生成）';
    }
    var pb = document.getElementById('persist');
    if (pb){
      pb.textContent = '当前数据库：核心域 ' + (h.db || '?') + '；Checkpoint：' +
        (h.checkpointer || '?') + '。' +
        (h.persistence && h.persistence.postgres_configured
          ? '（已配置真实 PostgreSQL）'
          : '（SQLite 本地替代，不等于真实 PostgreSQL 验收）');
    }
  }catch(e){}
}
/* ================= V2-D01：教师端任务与完成情况 =================
   GET /api/teacher/tasks?class_id=          本班任务（含草稿）
   GET /api/teacher/tasks/{task_id}/completions  领取/提交/完成率
   脱敏：完成情况只显示 user_hash，页面与响应都不出现明文学号。 */
var curTeacherTask = { task_id: '', title: '' };

function esc3(s){
  return String(s == null ? '' : s).replace(/&/g,'&amp;').replace(/</g,'&lt;')
    .replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;');
}

async function tjson(pathname, opts){
  var r = await fetch(pathname, opts || {});
  var j = await r.json();
  show(j);
  return { status: r.status, body: j };
}

async function loadMyTasks(){
  var el = document.getElementById('taskAdminBox');
  var res = await tjson('/api/teacher/tasks?class_id=C1-SYN', {headers:{'X-Session-Token':tok()}});
  var j = res.body;
  if (!j || j.ok === false){
    el.textContent = '读取本班任务失败：HTTP ' + res.status + ' ' + ((j && j.fail_code) || '') + ' — ' + ((j && j.message) || '');
    return;
  }
  var ts = j.tasks || [];
  if (!ts.length){ el.textContent = '本班还没有教学任务。'; return; }
  var h = '<table style="border-collapse:collapse;font-size:13px">';
  h += '<tr style="background:#f1f5f9"><th style="border:1px solid #cbd5e1;padding:5px 8px">任务</th>' +
       '<th style="border:1px solid #cbd5e1;padding:5px 8px">状态</th>' +
       '<th style="border:1px solid #cbd5e1;padding:5px 8px">版本</th>' +
       '<th style="border:1px solid #cbd5e1;padding:5px 8px">步数</th></tr>';
  for (var i = 0; i < ts.length; i++){
    var t = ts[i];
    h += '<tr><td style="border:1px solid #cbd5e1;padding:5px 8px">' + esc3(t.title || '(无标题)') + '</td>' +
         '<td style="border:1px solid #cbd5e1;padding:5px 8px">' + esc3(t.status) + '</td>' +
         '<td style="border:1px solid #cbd5e1;padding:5px 8px">' + esc3(t.task_version_id) + '</td>' +
         '<td style="border:1px solid #cbd5e1;padding:5px 8px">' + ((t.steps || []).length) + '</td></tr>';
  }
  h += '</table>';
  h += '<p style="color:#64748b">点「查看本班完成情况」可看每个学生的领取/提交与完成率（学生身份以 user_hash 脱敏显示）。</p>';
  el.innerHTML = h;
  // 优先选已发布的任务作为「完成情况」的对象
  var pub = null;
  for (var k = 0; k < ts.length; k++){ if (ts[k].status === 'published'){ pub = ts[k]; break; } }
  var pick = pub || ts[0];
  if (pick){ curTeacherTask.task_id = pick.task_id || pick.task_version_id; curTeacherTask.title = pick.title || ''; }
}

async function loadCompletions(){
  var el = document.getElementById('taskAdminBox');
  if (!curTeacherTask.task_id){ await loadMyTasks(); }
  if (!curTeacherTask.task_id){ el.textContent = '没有可查询的任务。'; return; }
  var res = await tjson('/api/teacher/tasks/' + encodeURIComponent(curTeacherTask.task_id) + '/completions',
    {headers:{'X-Session-Token':tok()}});
  var j = res.body;
  if (!j || j.ok === false){
    el.textContent = '读取完成情况失败：HTTP ' + res.status + ' ' + ((j && j.fail_code) || '') + ' — ' + ((j && j.message) || '');
    return;
  }
  var lines = [];
  lines.push('任务：' + (curTeacherTask.title || j.task_version_id));
  lines.push('版本 ' + j.task_version_id + ' · 班级 ' + j.class_id);
  lines.push('在册学生 ' + j.total_students + ' 人 · 已领取 ' + j.claimed_count + ' 人 · 已提交 ' +
             j.submitted_count + ' 人 · 完成率 ' + j.completion_rate + '%');
  lines.push('（完成率分母是本班在册学生数，不是领取人数；所有数字来自真实行。）');
  var rows = j.rows || [];
  if (!rows.length){
    lines.push('');
    lines.push('目前还没有学生领取这个任务。');
  } else {
    lines.push('');
    lines.push('明细（学生以 user_hash 脱敏显示）：');
    for (var i = 0; i < rows.length; i++){
      var r = rows[i];
      lines.push('  ' + (i + 1) + '. ' + r.user_hash + ' · 状态 ' + r.status +
                 ' · 完成 ' + r.completed_steps + '/' + r.total_steps + ' 步（' + r.percent + '%）' +
                 (r.submitted_at ? (' · 提交于 ' + r.submitted_at) : ''));
    }
  }
  el.textContent = lines.join('\n');
}

/* ===================== V2-D03 教师工作台 =====================
   设计约束（与本轮契约一致）：
   1. 页面只渲染服务器返回的数字，绝不在这里"补算"任何指标 —— 一旦前端重算，
      页面与 API 就会出现两个口径，验收无从对账。
   2. 每个任务卡片都直接展示服务器给的 metrics[] 声明（分子/分母/规则/来源），
      让教师能当场看到"这个 60% 是怎么来的"。
   3. 跨班/越权必须红字显示 FAIL_AUTHZ，并说明这是正确行为，不是 bug。
   4. 批量核验必须逐条回显 result（success / already_processed / permission_denied
      / status_conflict / failed），不能只给一个"成功"。
   ============================================================ */
var dashState = { classes: [], tasks: [], pending: [] };

function dashEsc(s){
  return String(s === null || s === undefined ? '' : s)
    .replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')
    .replace(/"/g,'&quot;').replace(/'/g,'&#39;');
}

function toggleMetricHelp(){
  var el = document.getElementById('metricHelp');
  el.style.display = (el.style.display === 'none' ? 'block' : 'none');
}

/* 统一把失败渲染成"可理解 + 明确说明越权是正确行为"的提示。 */
function dashFail(box, prefix, j, status){
  box.innerHTML = '<b style="color:#b91c1c">' + dashEsc(prefix) + '失败：HTTP ' + status +
    ' ' + dashEsc((j && j.fail_code) || '') + '</b><br>' + dashEsc((j && j.message) || '') +
    '<br><span style="color:#b91c1c">越权被拒绝（FAIL_AUTHZ）是<b>正确行为</b>，不是页面 bug。</span>';
}

async function refreshDashboard(){
  var cls = document.getElementById('dashClass').value;
  await loadDashboardClasses(cls);
  await loadDashboardTasks(cls);
}

/* M1：授权班级列表。下拉框只允许在授权范围内切换（越权由服务端 403 兜底）。 */
async function loadDashboardClasses(keep){
  var sel = document.getElementById('dashClass');
  var r = await fetch('/api/teacher/dashboard/classes', {headers:{'X-Session-Token':tok()}});
  var j = await r.json();
  var summary = document.getElementById('dashSummary');
  if (j.ok === false){
    dashFail(summary, '读取授权班级', j, r.status);
    return;
  }
  var cs = j.classes || [];
  dashState.classes = cs;
  var opts = '<option value="">（我的全部授权班级）</option>';
  for (var i = 0; i < cs.length; i++){
    var c = cs[i];
    opts += '<option value="' + dashEsc(c.class_id) + '"' +
            (c.class_id === keep ? ' selected' : '') + '>' +
            dashEsc(c.class_id) + '（' + (c.student_count || 0) + ' 名学生 · ' +
            (c.task_count || 0) + ' 个任务）</option>';
  }
  sel.innerHTML = opts;

  var lines = [];
  lines.push('授权班级 ' + cs.length + ' 个（范围来自服务端注入的 class_scope_ids，不来自页面参数）。');
  var tStudents = 0, tTasks = 0, tPending = 0;
  for (var k = 0; k < cs.length; k++){
    tStudents += (cs[k].student_count || 0);
    tTasks += (cs[k].task_count || 0);
    tPending += (cs[k].pending_review_count || 0);
  }
  lines.push('合计：在册学生 ' + tStudents + ' 人 · 任务 ' + tTasks + ' 个 · 待核验 ' + tPending + ' 条。');
  summary.innerHTML = lines.join('<br>');
}

/* M2..M9：任务进度统计。每个数字都带服务器给的声明。 */
async function loadDashboardTasks(cls){
  var box = document.getElementById('dashTasks');
  var url = '/api/teacher/dashboard/tasks' + (cls ? ('?class_id=' + encodeURIComponent(cls)) : '');
  var r = await fetch(url, {headers:{'X-Session-Token':tok()}});
  var j = await r.json();
  if (j.ok === false){ dashFail(box, '读取任务统计', j, r.status); return; }
  var ts = j.tasks || [];
  dashState.tasks = ts;
  if (!ts.length){ box.innerHTML = '当前范围内还没有教学任务。'; return; }

  var h = '<table><tr><th>任务</th><th>状态</th><th>应参与</th><th>已领取(领取率)</th>' +
          '<th>进行中</th><th>已提交(提交率)</th><th>已核验(核验率)</th><th>完成率</th><th>逾期</th><th>口径</th></tr>';
  for (var i = 0; i < ts.length; i++){
    var t = ts[i];
    var vSrc = (t.verified_source === 'not_available')
      ? '<br><span style="color:#b45309">（核验表不可用，核验数暂记 0）</span>' : '';
    h += '<tr>';
    h += '<td>' + dashEsc(t.title || t.task_id) + '<br><span style="color:#64748b">' +
         dashEsc(t.task_version_id) + ' · ' + dashEsc(t.class_id) + '</span></td>';
    h += '<td>' + dashEsc(t.status) + '</td>';
    h += '<td>' + (t.total_students || 0) + '</td>';
    h += '<td>' + (t.claimed_count || 0) + '（' + (t.claim_rate || 0) + '%）</td>';
    h += '<td>' + (t.in_progress_count || 0) + '</td>';
    h += '<td>' + (t.submitted_count || 0) + '（' + (t.submit_rate || 0) + '%）</td>';
    h += '<td>' + (t.verified_count || 0) + '（' + (t.verify_rate || 0) + '%）' + vSrc + '</td>';
    h += '<td><b>' + (t.completion_rate || 0) + '%</b></td>';
    h += '<td>' + (t.is_overdue ? ('<span style="color:#b91c1c">逾期 ' + (t.days_overdue || 0) + ' 天</span>') : '否') + '</td>';
    h += '<td><button data-action="showTaskMetrics" data-value="' + esc(t.task_id || t.task_version_id) + '">查看</button></td>';
    h += '</tr>';
  }
  h += '</table>';
  h += '<div style="color:#64748b">完成率分母 = 本班在册学生数（不是领取人数）；核验率分母 = 已提交数。' +
       '完成 = 学生已提交，与教师是否核验无关。</div>';
  box.innerHTML = h;
}

/* 展示某一任务的全部 metrics[] 声明：这就是"可执行的自描述"。 */
function showTaskMetrics(taskId){
  var out = document.getElementById('out');
  var t = null;
  for (var i = 0; i < dashState.tasks.length; i++){
    if (dashState.tasks[i].task_id === taskId || dashState.tasks[i].task_version_id === taskId){
      t = dashState.tasks[i]; break;
    }
  }
  if (!t){ out.textContent = '未找到该任务。'; return; }
  var lines = ['任务：' + (t.title || '') + '（' + t.task_version_id + '）', ''];
  var ms = t.metrics || [];
  for (var k = 0; k < ms.length; k++){
    var m = ms[k];
    lines.push('【' + m.name + '】');
    lines.push('  分子: ' + (m.numerator === null || m.numerator === undefined ? '—' : m.numerator) +
               '   分母: ' + (m.denominator === null || m.denominator === undefined ? '—' : m.denominator) +
               '   率: ' + (m.rate === null || m.rate === undefined ? '—' : m.rate));
    lines.push('  状态定义: ' + (m.status_definition || ''));
    lines.push('  计算规则: ' + (m.rule || ''));
    lines.push('  数据来源: ' + (m.source_table || ''));
    lines.push('  权限范围: ' + (m.scope || ''));
    lines.push('');
  }
  out.textContent = lines.join('\n');
}

/* M10：待核验训练记录。 */
async function loadPending(){
  var box = document.getElementById('pendingBox');
  var cls = document.getElementById('dashClass').value;
  var url = '/api/teacher/dashboard/pending' + (cls ? ('?class_id=' + encodeURIComponent(cls)) : '');
  var r = await fetch(url, {headers:{'X-Session-Token':tok()}});
  var j = await r.json();
  if (j.ok === false){ dashFail(box, '读取待核验列表', j, r.status); return; }
  var rows = j.pending || j.records || [];
  dashState.pending = rows;
  if (!rows.length){
    box.innerHTML = '当前没有待核验记录（所有已提交记录都已处理）。';
    return;
  }
  var h = '<table><tr><th><input type="checkbox" data-change="toggleAllPending"></th>' +
          '<th>学生(脱敏)</th><th>任务</th><th>班级</th><th>提交时间</th><th>进度</th><th>操作</th></tr>';
  for (var i = 0; i < rows.length; i++){
    var p = rows[i];
    h += '<tr>';
    h += '<td><input type="checkbox" class="pendck" value="' + dashEsc(p.claim_id) + '"></td>';
    h += '<td>' + dashEsc(p.user_hash || '') + '</td>';
    h += '<td>' + dashEsc(p.task_title || p.task_version_id || '') + '</td>';
    h += '<td>' + dashEsc(p.class_id || '') + '</td>';
    h += '<td>' + dashEsc(p.submitted_at || '') + '</td>';
    h += '<td>' + (p.percent !== undefined ? (p.percent + '%') : '—') + '</td>';
    h += '<td><button data-action="singleReview" data-value="verified" data-record="' + esc(p.claim_id) + '">通过</button>' +
         '<button class="warn" data-action="singleReview" data-value="rejected" data-record="' + esc(p.claim_id) + '">退回</button>' +
         '<button data-action="showReview" data-value="' + esc(p.claim_id) + '">审核结果</button></td>';
    h += '</tr>';
  }
  h += '</table>';
  box.innerHTML = h;
}

function toggleAllPending(on){
  var cks = document.getElementsByClassName('pendck');
  for (var i = 0; i < cks.length; i++){ cks[i].checked = !!on; }
  var all = document.getElementById('pendingAll');
  if (all){ all.checked = !!on; }
}

function selectedClaims(){
  var cks = document.getElementsByClassName('pendck');
  var out = [];
  for (var i = 0; i < cks.length; i++){ if (cks[i].checked){ out.push(cks[i].value); } }
  return out;
}

function reviewOpId(){
  return 'OP-REV-' + Date.now().toString(16) + '-' + Math.random().toString(16).slice(2, 8);
}

/* 批量核验：结果必须逐条回显五类状态，不能只报"成功"。 */
async function bulkReview(verdict){
  var ids = selectedClaims();
  var box = document.getElementById('reviewResult');
  if (!ids.length){ box.innerHTML = '<span style="color:#b45309">请先勾选要核验的记录。</span>'; return; }
  var comment = prompt((verdict === 'verified' ? '核验通过' : '退回') + '意见（可留空）：', '');
  if (comment === null){ return; }
  var items = [];
  for (var i = 0; i < ids.length; i++){
    items.push({claim_id: ids[i], verdict: verdict, comment: comment || ''});
  }
  await postBatch(items);
}

async function singleReview(claimId, verdict){
  var comment = prompt((verdict === 'verified' ? '核验通过' : '退回') + '意见（可留空）：', '');
  if (comment === null){ return; }
  await postBatch([{claim_id: claimId, verdict: verdict, comment: comment || ''}]);
}

async function postBatch(items){
  var box = document.getElementById('reviewResult');
  box.innerHTML = '正在提交 ' + items.length + ' 条核验…';
  var r = await fetch('/api/teacher/reviews/batch', {method:'POST',
    headers:{'Content-Type':'application/json','X-Session-Token':tok()},
    body: JSON.stringify({operation_id: reviewOpId(), items: items})});
  var j = await r.json();
  if (j.ok === false){
    dashFail(box, '批量核验', j, r.status);
    return;
  }
  var lines = [];
  lines.push('<b>批次 ' + dashEsc(j.batch_id) + '</b>' +
    (j.replayed ? ' <span style="color:#b45309">（本次是重放，未重复写入）</span>' : ''));
  lines.push('合计 ' + j.total + ' 条：成功 ' + j.success + ' · 已处理 ' + j.already_processed +
             ' · 无权 ' + j.permission_denied + ' · 状态冲突 ' + j.status_conflict +
             ' · 失败 ' + j.failed);
  var its = j.items || [];
  lines.push('<table><tr><th>记录</th><th>结果</th><th>判定</th><th>说明</th></tr>');
  for (var i = 0; i < its.length; i++){
    var it = its[i];
    var color = it.result === 'success' ? '#15803d'
              : (it.result === 'already_processed' ? '#b45309' : '#b91c1c');
    lines.push('<tr><td>' + dashEsc(it.claim_id) + '</td><td style="color:' + color + '">' +
      dashEsc(it.result) + '</td><td>' + dashEsc(it.verdict || '') + '</td><td>' +
      dashEsc(it.message || '') + '</td></tr>');
  }
  lines.push('</table>');
  var denied = (j.permission_denied || 0);
  if (denied){
    lines.push('<span style="color:#b91c1c">本次有 ' + denied +
      ' 条因跨班/无权被拒绝 —— 这是正确行为，批量操作不会扩大教师授权范围。</span>');
  }
  box.innerHTML = lines.join('');
  await loadPending();
  await loadDashboardTasks(document.getElementById('dashClass').value);
}

/* 单条审核结果回看（任务详情页的"查看审核结果"）。 */
async function showReview(claimId){
  var box = document.getElementById('reviewResult');
  var r = await fetch('/api/teacher/reviews/' + encodeURIComponent(claimId),
    {headers:{'X-Session-Token':tok()}});
  var j = await r.json();
  if (j.ok === false || j.fail_code === 'FAIL_NOT_FOUND'){
    box.innerHTML = '该记录<b>尚无核验结果</b>（未核验 ≠ 核验未通过）。';
    return;
  }
  box.innerHTML = '审核结果：<b>' + dashEsc(j.verdict) + '</b> · 审核人 ' +
    dashEsc(j.reviewer_hash) + ' · ' + dashEsc(j.created_at) +
    (j.comment ? ('<br>意见：' + dashEsc(j.comment)) : '<br>意见：（无）') +
    '<br><span style="color:#64748b">批次 ' + dashEsc(j.batch_id) + ' · 学生自报状态不会被核验改写。</span>';
}

loadHealth();
var bookingStatus = document.getElementById('bookingStatus');
var bookingQueue = document.getElementById('bookingQueue');
var bookingContext = 0;
var bookingBusy = false;

function bookingTime(minute){
  if (minute === null || minute === undefined) return '';
  return String(Math.floor(minute/60)).padStart(2,'0') + ':' + String(minute%60).padStart(2,'0');
}

async function loadBookings(keepStatus){
  var context = ++bookingContext;
  bookingQueue.replaceChildren();
  if (!keepStatus) bookingStatus.textContent = '正在读取本班预约…';
  var r = await fetch('/api/teacher/ops/equipment/bookings?status=pending', {headers:{'X-Session-Token':tok()}});
  var j = await r.json();
  if (context !== bookingContext) return;
  if (!r.ok || j.ok === false) {
    bookingStatus.textContent = r.status === 403 ? '当前会话没有预约审批权限。' : '读取预约失败，请刷新。';
    return;
  }
  var pending = (j.items || []).filter(function(item){ return item.status === 'pending'; });
  if (!keepStatus) bookingStatus.textContent = pending.length ? '显示 ' + pending.length + ' 笔待审批预约。' : '当前没有待审批预约。';
  if (!pending.length) return;
  var table = document.createElement('table');
  var head = table.createTHead().insertRow();
  ['预约编号','班级','设备','日期和时段','审批'].forEach(function(title){
    var cell = document.createElement('th');
    cell.scope = 'col';
    cell.textContent = title;
    head.appendChild(cell);
  });
  var body = table.createTBody();
  pending.forEach(function(item){
    var row = body.insertRow();
    var start = bookingTime(item.start_min);
    var end = bookingTime(item.end_min);
    var slot = item.booking_date && item.end_min > item.start_min
      ? item.booking_date + ' ' + start + '–' + end : item.time_slot;
    [item.booking_id,item.class_id,item.equipment_id || item.resource_id,slot].forEach(function(value){
      row.insertCell().textContent = value || '—';
    });
    var controls = row.insertCell();
    [['approved','通过'],['rejected','拒绝']].forEach(function(pair){
      var button = document.createElement('button');
      button.type = 'button';
      button.dataset.action = 'decideBooking';
      button.dataset.record = item.booking_id;
      button.dataset.value = pair[0];
      button.textContent = pair[1];
      button.setAttribute('aria-label', pair[1] + '预约 ' + item.booking_id);
      controls.appendChild(button);
    });
  });
  bookingQueue.appendChild(table);
}

async function decideBooking(button){
  if (bookingBusy) return;
  var context = bookingContext;
  bookingBusy = true;
  button.disabled = true;
  var bookingId = button.dataset.record;
  var decision = button.dataset.value;
  try {
    var r = await fetch('/api/booking/approve', {
      method:'POST', headers:{'X-Session-Token':tok(),'Content-Type':'application/json'},
      body:JSON.stringify({booking_id:bookingId,decision:decision})
    });
    var j = await r.json();
    if (context !== bookingContext) return;
    show(j);
    if (!r.ok || !j.result || j.result.status !== decision) {
      bookingStatus.textContent = '审批失败。' + (j.message || '请刷新后重试。');
      return;
    }
    bookingStatus.textContent = (decision === 'approved' ? '已通过预约 ' : '已拒绝预约 ') + bookingId + '。';
    await loadBookings(true);
  } finally {
    bookingBusy = false;
    button.disabled = false;
  }
}

document.addEventListener('click', function(event){
  var button = event.target.closest('button[data-action]');
  if (!button) return;
  var data = button.dataset;
  var actions = {loadDiff, loadQueue, showTrace, loadMyTasks, loadCompletions,
    refreshDashboard, loadPending, toggleMetricHelp, bulkReview, showTaskMetrics, showReview};
  var work;
  if (data.action === 'verifyDiff') work = verifyDiff(data.record, data.run, data.classId, data.value);
  else if (data.action === 'verify') work = verify(data.record, data.classId, data.value);
  else if (data.action === 'singleReview') work = singleReview(data.record, data.value);
  else if (data.action === 'loadBookings') work = loadBookings(false);
  else if (data.action === 'decideBooking') work = decideBooking(button);
  else if (Object.prototype.hasOwnProperty.call(actions, data.action)) work = actions[data.action](data.value);
  Promise.resolve(work).catch(function(){
    if (data.action === 'loadBookings' || data.action === 'decideBooking')
      bookingStatus.textContent = '连接失败，请重试。';
    else show({message:'连接失败，请重试。'});
  });
});
document.addEventListener('change', function(event){
  var target = event.target;
  if (target.dataset.change === 'toggleAllPending') toggleAllPending(target.checked);
  if (target.dataset.change === 'refreshDashboard') refreshDashboard();
});
loadBookings(false).catch(function(){ bookingStatus.textContent = '连接失败，请刷新。'; });
</script></body></html>
""";
