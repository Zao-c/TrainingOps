# -*- coding: utf-8 -*-
"""阶段 3：运营看板页面（只读，从现有入口可打开）。

为什么单独一个页面而不是塞进 pages.py：
  TEACHER_HTML 是单行巨型字符串，任何插入都要重排整段 JS；
  运营看板是**新增**视图，独立成页可以完全不动既有页面，
  也就不可能把教师工作台的既有交互改坏。

页面只做三件事：
  1. 显示三张卡（设备使用 / 任务完成 / 异常工单），数字来自 /api/teacher/ops/*；
  2. 每张卡都能点开明细（设备使用 -> usage/bookings 行），
     明细里显示可直接回库核对的 ID；
  3. 身份来自会话 token（页面不发送任何身份字段）。

安全：页面本身不含任何数据，全部经 HTTP 取；密钥/凭据从不进入 HTML。
"""

OPS_HTML = r'''<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>运营看板 · 设备 / 任务 / 工单</title>
<style>
*{box-sizing:border-box}
body{margin:0;font:15px/1.65 -apple-system,"Microsoft YaHei",sans-serif;background:#f4f6fa;color:#1b2430}
header{background:linear-gradient(120deg,#1d3b63,#2f6ea5);color:#fff;padding:18px 30px}
header h1{margin:0;font-size:20px}
header p{margin:4px 0 0;opacity:.85;font-size:13px}
.wrap{max-width:1120px;margin:0 auto;padding:22px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:14px}
.card{background:#fff;border:1px solid #e2e8f0;border-radius:10px;padding:16px 18px;
      box-shadow:0 2px 8px rgba(20,40,80,.04);cursor:pointer;transition:.15s}
.card:hover{border-color:#2f6ea5;box-shadow:0 4px 14px rgba(47,110,165,.16)}
.card h2{margin:0 0 2px;font-size:14px;color:#5a6b80;font-weight:500}
.card .num{font-size:32px;font-weight:600;color:#1d3b63;line-height:1.2}
.card .sub{font-size:12px;color:#5a6b80;margin-top:6px}
.card .drill{font-size:12px;color:#2f6ea5;margin-top:8px}
.note{background:#fff8e6;border-left:3px solid #d9a406;padding:8px 12px;
      font-size:12px;color:#6b5518;margin:14px 0}
h3{font-size:15px;color:#1d3b63;margin:22px 0 8px}
table{width:100%;border-collapse:collapse;background:#fff;font-size:13px;
      border:1px solid #e2e8f0;border-radius:8px;overflow:hidden}
th,td{text-align:left;padding:8px 10px;border-bottom:1px solid #eef2f7}
th{background:#f7f9fc;color:#445;font-weight:600;font-size:12px}
td.mono{font-family:ui-monospace,Consolas,monospace;font-size:12px;color:#334}
pre{background:#0f1b2d;color:#d7e3f4;padding:12px;border-radius:7px;overflow:auto;
    max-height:320px;font-size:12px;white-space:pre-wrap}
button{background:#2f6ea5;color:#fff;border:0;border-radius:6px;padding:6px 12px;
       cursor:pointer;font-size:13px}
button:hover{background:#1d3b63}
select{padding:6px 9px;border:1px solid #cbd5e1;border-radius:6px;font:inherit;font-size:13px}
.muted{color:#8a97a8;font-size:12px}
</style></head><body>
<header><h1>运营看板 · 设备使用 / 任务完成 / 异常工单</h1>
<p>每个数字都能点回业务明细；权限来自服务端会话，只显示授权班级</p></header>
<div class="wrap">
<div class="note"><b>口径：</b>预约 ≠ 使用。设备使用数取 <code>equipment_usage</code> 实际记录，
预约数取 <code>bookings</code>，两者分别计数，绝不合并成一个产能数字。
利用率在缺少可信分母时显示「—」并说明原因，不编造。</div>

<div style="margin-bottom:14px">
<label>会话 <select id="tok" aria-label="会话">
<option value="demo-teacher-1">负责教师</option>
<option value="demo-student-a">学生甲（应被拒）</option>
<option value="demo-admin-1">管理员（租户汇总）</option>
</select></label>
<button id="btn-refresh" type="button">刷新</button>
<span id="scope" class="muted"></span>
</div>

<h3>问一句（受控问数）</h3>
<div class="note">只支持三类问题：设备使用（预约 / 实际使用）、任务完成率、异常工单。
问数复用同一套只读统计服务，答案带授权范围、口径与明细入口；写操作与跨班请求会被拒绝。</div>
<div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:10px">
<input id="askInput" style="flex:1;min-width:280px;padding:7px 10px;border:1px solid #cbd5e1;border-radius:6px;font:inherit;font-size:13px"
       placeholder="例如：这个班预约几笔、实际使用几次">
<button id="askBtn" type="button">提问</button>
</div>
<div id="askOut"></div>
<div id="askDetail"></div>
<div class="cards" id="cards"></div>
<div id="detail"></div>
<details><summary>技术详情（JSON）</summary><pre id="out">（尚未请求）</pre></details>
</div>
<script>
function tok(){return document.getElementById('tok').value;}
async function req(path){
  var r = await fetch(path, {headers:{'X-Session-Token':tok()}});
  var j = await r.json().catch(function(){return {status:r.status};});
  j._http = r.status; return j;
}
function show(j){document.getElementById('out').textContent = JSON.stringify(j,null,2);}
// 工单描述是**用户可控文本**，绝不能直接拼进 innerHTML。
// 这里对 & < > " ' 全转义，与后端 html_escape 同一套规则。
function esc(v){
  return String(v===null||v===undefined?'':v)
    .replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')
    .replace(/"/g,'&quot;').replace(/'/g,'&#39;');
}

async function load(){
  var j = await req('/api/teacher/ops/summary');
  show(j);
  var box = document.getElementById('cards'); box.innerHTML='';
  if(j._http !== 200){
    // 被拒时必须**清空上一会话的明细**：
    // 否则换成一个无权限的身份后，页面上仍留着上一个身份的设备/工单行，
    // 看上去像是新身份也能看到这些数据。
    document.getElementById('detail').innerHTML = '';
    box.innerHTML = '<div class="note">无权访问：' + esc(j.message||j.fail_code||j._http) + '</div>';
    document.getElementById('scope').textContent='';
    return;
  }
  // 成功加载时同样先清明细，避免旧内容残留到新范围。
  document.getElementById('detail').innerHTML = '';
  // 视图标注**只依据服务端返回**：
//   role 来自会话（服务端注入），partial 来自归属判定。
// 绝不按 class_ids 长度猜——同一个班的两个别名就会让长度 > 1，
// 那样教师视图也会被误标成「租户汇总」。
var scopeText = '授权范围：' + (j.scope.class_ids||[]).join(', ');
if (j.scope.role === 'admin') {
  scopeText = '租户汇总（管理员）：' + (j.scope.class_ids||[]).join(', ');
} else if (j.scope.role) {
  scopeText = '授权班级（' + j.scope.role + '）：' + (j.scope.class_ids||[]).join(', ');
}
if (j.scope.partial) {
  var amb = (j.scope.ambiguous_classes||[]).map(function(a){
    return a.class_id;
  }).join('、');
  scopeText += ' ⚠ 部分范围暂不可核实：' + amb + ' 的业务记录已排除';
}
document.getElementById('scope').textContent = scopeText;
  (j.cards||[]).forEach(function(c){
    var d = document.createElement('div');
    d.className='card';
    var sub = '';
    if(c.key==='equipment_usage'){
      sub = '预约 ' + c.secondary.bookings + ' 笔 ｜ 其中预约上机 ' + c.secondary.usage_booking_start
          + ' ｜ 手工开放 ' + c.secondary.usage_manual_open_lab;
    } else if(c.key==='task_completion'){
      sub = '分子 ' + c.primary + ' / 分母 ' + c.secondary.denominator
          + ' ｜ 完成率 ' + (c.secondary.rate===null?'—':c.secondary.rate+'%');
    } else {
      sub = '报修 ' + c.secondary.repair_tickets + ' ｜ 异常上报 ' + c.secondary.anomaly_reports;
    }
    d.innerHTML = '<h2>'+c.label+'</h2><div class="num">'+c.primary+'</div>'
                + '<div class="sub">'+sub+'</div>'
                + '<div class="drill">点击查看明细 →</div>';
    d.onclick = function(){ drill(c.key); };
    box.appendChild(d);
  });
}

async function drill(key){
  var seq = SESSION_SEQ;
  var box = document.getElementById('detail'); box.innerHTML='';
  if(key==='equipment_usage'){
    var u = await req('/api/teacher/ops/equipment/usage');
    if (seq !== SESSION_SEQ) return;
    show(u);
    if(u._http!==200){ box.innerHTML='<div class="note">明细不可读</div>'; return; }
    var h = '<h3>设备使用明细（'+u.count+' 行）</h3><table><tr><th>usage_id</th><th>设备</th>'
          + '<th>班级</th><th>来源</th><th>状态</th><th>开始</th><th>预约</th><th>训练运行</th></tr>';
    (u.items||[]).forEach(function(r){
      h += '<tr><td class="mono">'+r.usage_id+'</td><td class="mono">'+r.equipment_id+'</td>'
         + '<td>'+r.class_id+'</td><td>'+r.source+'</td><td>'+r.status+'</td>'
         + '<td class="mono">'+r.started_at+'</td><td class="mono">'+(r.booking_id||'—')+'</td>'
         + '<td class="mono">'+(r.training_run_id||'—')+'</td></tr>';
    });
    h += '</table><div class="muted">这些 ID 可直接回业务库核对：select * from equipment_usage where usage_id=...</div>';
    var b = await req('/api/teacher/ops/equipment/bookings');
    if (seq !== SESSION_SEQ) return;
    if (b._http === 200) {
      h += '<h3>预约明细（'+esc(b.count)+' 行）</h3>';
      h += (b.items || []).length ? bookingRowsTable(b.items)
                                : '<div class="muted">该范围内没有预约。</div>';
    }
    box.innerHTML = h;
  } else if(key==='task_completion'){
    var t = await req('/api/teacher/ops/tasks');
    if (seq !== SESSION_SEQ) return;
    show(t);
    if(t._http!==200){ box.innerHTML='<div class="note">明细不可读</div>'; return; }
    var h2 = '<h3>任务完成（按班）</h3><table><tr><th>班级</th><th>学生数</th><th>任务数</th>'
           + '<th>已提交</th><th>分母</th><th>完成率</th></tr>';
    (t.classes||[]).forEach(function(c){
      h2 += '<tr><td>'+c.class_id+'</td><td>'+c.student_count+'</td><td>'+c.task_count+'</td>'
          + '<td>'+c.numerator_submitted+'</td><td>'+c.denominator_pairs+'</td>'
          + '<td>'+(c.rate_submitted===null?'—（零分母）':c.rate_submitted+'%')+'</td></tr>';
    });
    h2 += '</table>';
    box.innerHTML = h2;
  } else {
    var k = await req('/api/teacher/ops/tickets');
    if (seq !== SESSION_SEQ) return;
    show(k);
    if(k._http!==200){ box.innerHTML='<div class="note">明细不可读</div>'; return; }
    var h3 = '<h3>报修工单（'+k.repair_tickets.count+' 张）</h3>';
    if(!k.repair_tickets.count){ h3 += '<div class="muted">本授权范围内确实没有报修工单（真实零值）</div>'; }
    else {
      h3 += '<table><tr><th>ticket_id</th><th>设备</th><th>班级</th><th>状态</th><th>描述</th></tr>';
      k.repair_tickets.items.forEach(function(r){
        h3 += '<tr><td class="mono">'+r.ticket_id+'</td><td class="mono">'+r.equipment_id+'</td>'
            + '<td>'+esc(r.class_id)+'</td><td>'+esc(r.status)+'</td><td>'+esc(r.description)+'</td></tr>';
      });
      h3 += '</table>';
    }
    h3 += '<h3>异常上报（'+k.anomaly_reports.count+' 条）</h3>';
    if(!k.anomaly_reports.count){ h3 += '<div class="muted">本授权范围内确实没有异常上报（真实零值）</div>'; }
    box.innerHTML = h3;
  }
}
// CSP：script-src 用每响应 nonce 且不放行 unsafe-inline，
// 所以**不能**用 onclick / window.onload 这类内联处理器——浏览器会拦下。
// 一律 addEventListener 绑定，页面才能在默认策略下真正可用。
// 问数：同样必须用 addEventListener（CSP 不放行内联处理器）。
function esc2(v){ return esc(v); }
var drillNames = {usage:'使用明细', bookings:'预约明细', tasks:'任务明细',
  tickets:'工单明细', repairs:'报修明细', anomalies:'异常明细'};
function renderAsk(j){
  var box = document.getElementById('askOut');
  if (!j || j._http === undefined) { box.innerHTML = ''; return; }
  if (j._http !== 200) {
    box.innerHTML = '<div class="note">问数被拒绝：' + esc2(j.message || j.fail_code || j._http) + '</div>';
    return;
  }
  var h = '<div class="note"><b>问：</b>' + esc2(j.question) + '<br><b>答：</b>' + esc2(j.answer || '') + '</div>';
  if (j.kind !== 'answered') {
    h += '<div class="muted">未执行查询（kind=' + esc2(j.kind) + '）。</div>';
  } else {
    h += '<div class="muted">授权范围：' + esc2((j.scope && j.scope.class_ids || []).join(', ')) + '</div>';
    (j.blocks || []).forEach(function(b){
      if (b.drill) {
        var keys = Object.keys(b.drill).filter(function(k){ return k !== 'note'; });
        if (keys.length) {
          // 明细必须**带会话**读取：接口要 X-Session-Token 请求头，
          // 普通 <a href> 点击不会带这个头，点进去只会得到 403。
          // 因此渲染成按钮，由脚本带 token 去取。
          h += '<div class="muted">明细入口：' + keys.map(function(k){
            return '<button type="button" class="drillBtn" data-url="'
                 + esc2(b.drill[k]) + '" data-label="' + esc2(k) + '">'
                 + esc2(drillNames[k] || k) + '</button>';
          }).join(' ') + '</div>';
        }
      }
    });
  }
  box.innerHTML = h;
}
// 会话序号：每次切换身份或发起新请求都 +1。
// 晚到的旧会话响应带着旧序号，直接丢弃——否则「切成学生后，
// 教师那次慢请求刚好返回」会把教师的数据回填到学生页面上。
var SESSION_SEQ = 0;
function clearAsk(){
  var box = document.getElementById('askOut');
  if (box) { box.innerHTML = ''; }
  var detail = document.getElementById('askDetail');
  if (detail) { detail.innerHTML = ''; }
  var out = document.getElementById('out');
  if (out) { out.textContent = '（尚未请求）'; }
}
async function ask(){
  var q = (document.getElementById('askInput').value || '').trim();
  if (!q) { return; }
  // 新提问必须清掉上一问的明细：否则上一问的表格会留在下面，
  // 与新答案并列，看上去像是这一问的结果。
  var detail = document.getElementById('askDetail');
  if (detail) { detail.innerHTML = ''; }
  var outEl = document.getElementById('askOut');
  if (outEl) { outEl.innerHTML = ''; }
  var seq = ++SESSION_SEQ;
  var r = await fetch('/api/teacher/ops/ask', {
    method: 'POST',
    headers: {'X-Session-Token': tok(), 'Content-Type': 'application/json'},
    body: JSON.stringify({question: q})
  });
  var j = await r.json().catch(function(){ return {_http: r.status}; });
  j._http = r.status;
  if (seq !== SESSION_SEQ) { return; }   // 会话已变，丢弃旧响应
  show(j);
  renderAsk(j);
}

// 带会话读取明细，并把结果渲染到 #askDetail。
// 把一组行渲染成表格。列取第一行的键，全部转义。
function rowsTable(rows){
  if (!rows || !rows.length) { return ''; }
  var cols = Object.keys(rows[0]);
  var h = '<table><tr>' + cols.map(function(c){ return '<th>' + esc2(c) + '</th>'; }).join('') + '</tr>';
  rows.forEach(function(row){
    h += '<tr>' + cols.map(function(c){
      var v = row[c];
      if (v !== null && typeof v === 'object') { v = JSON.stringify(v); }
      return '<td class="mono">' + esc2(v) + '</td>';
    }).join('') + '</tr>';
  });
  return h + '</table>';
}

// 明细渲染：**必须按接口类型分派**。
// 使用/预约接口返回 {items, count}，而任务返回 {classes:[{tasks:[]}]}、
// 工单返回 {repair_tickets:{items}, anomaly_reports:{items}}。
// 只认 items 会让任务和工单永远显示「没有记录」——数据其实在。
function bookingRowsTable(rows){
  var states = {pending:'待审批', approved:'已通过', rejected:'已拒绝',
    in_use:'使用中', completed:'已完成', released:'已释放', cancelled:'已取消'};
  function time(minute){
    if (minute === null || minute === undefined) return '';
    return String(Math.floor(minute/60)).padStart(2,'0') + ':' + String(minute%60).padStart(2,'0');
  }
  return rowsTable(rows.map(function(row){
    var start = time(row.start_min);
    var end = time(row.end_min);
    var interval = row.booking_date && row.end_min > row.start_min && start && end;
    return {'预约编号':row.booking_id, '班级':row.class_id,
      '设备':row.equipment_id || row.resource_id, '日期':row.booking_date || '—',
      '时段':interval ? start + '–' + end : (row.time_slot || '—'),
      '状态':states[row.status] || row.status};
  }));
}

function renderDrill(label, j){
  var h = '<h3>' + esc2(drillNames[label] || label + ' 明细') + '</h3>';
  var any = false;

  if (j.items) {
    any = true;
    h += '<div class="muted">共 ' + esc2(j.count) + ' 行</div>';
    h += j.items.length ? (label === 'bookings' ? bookingRowsTable(j.items) : rowsTable(j.items))
                        : '<div class="muted">该范围内没有记录（真实零值）。</div>';
  }

  if (j.classes) {
    any = true;
    var totalTasks = 0;
    (j.classes || []).forEach(function(c){ totalTasks += (c.tasks || []).length; });
    h += '<div class="muted">班级 ' + esc2((j.classes || []).length)
       + ' 个，任务 ' + esc2(totalTasks) + ' 项</div>';
    (j.classes || []).forEach(function(c){
      h += '<h3>' + esc2(c.class_id) + '：完成 '
         + esc2(c.numerator_submitted) + ' / ' + esc2(c.denominator_pairs)
         + '（学生 ' + esc2(c.student_count) + '，任务 ' + esc2(c.task_count) + '）</h3>';
      h += (c.tasks && c.tasks.length) ? rowsTable(c.tasks)
           : '<div class="muted">该班没有正式任务（真实零值）。</div>';
    });
  }

  if (j.repair_tickets || j.anomaly_reports) {
    any = true;
    var rt = j.repair_tickets || {count: 0, items: []};
    var ar = j.anomaly_reports || {count: 0, items: []};
    h += '<h3>报修工单（' + esc2(rt.count) + ' 张）</h3>';
    h += (rt.items && rt.items.length) ? rowsTable(rt.items)
         : '<div class="muted">本授权范围内确实没有报修工单（真实零值）。</div>';
    h += '<h3>异常上报（' + esc2(ar.count) + ' 条）</h3>';
    h += (ar.items && ar.items.length) ? rowsTable(ar.items)
         : '<div class="muted">本授权范围内确实没有异常上报（真实零值）。</div>';
  }

  if (!any) {
    // 既没有 items 也没有已知结构：如实说结构未识别，不要假装「零条」。
    h += '<div class="note">未识别的明细结构，无法渲染。原始键：'
       + esc2(Object.keys(j).join(', ')) + '</div>';
  }
  return h;
}

async function openDrill(url, label){
  var box = document.getElementById('askDetail');
  if (!box) { return; }
  var seq = SESSION_SEQ;
  box.innerHTML = '<div class="muted">正在读取 ' + esc2(label) + ' ...</div>';
  var r = await fetch(url, {headers: {'X-Session-Token': tok()}});
  var j = await r.json().catch(function(){ return {_http: r.status}; });
  j._http = r.status;
  if (seq !== SESSION_SEQ) { return; }   // 会话已变，丢弃
  if (r.status !== 200) {
    box.innerHTML = '<div class="note">明细不可读：'
      + esc2(j.message || j.fail_code || r.status) + '</div>';
    return;
  }
  box.innerHTML = renderDrill(label, j);
}

document.addEventListener('DOMContentLoaded', function(){
  var sel = document.getElementById('tok');
  if (sel) {
    sel.addEventListener('change', function(){
      // 身份一变，立刻作废进行中的请求并清空上一会话的全部内容。
      SESSION_SEQ++;
      clearAsk();
      load();
    });
  }
  // 明细按钮用事件委托绑定（按钮是动态生成的）。
  var askOut = document.getElementById('askOut');
  if (askOut) {
    askOut.addEventListener('click', function(ev){
      var t = ev.target;
      if (t && t.classList && t.classList.contains('drillBtn')) {
        openDrill(t.getAttribute('data-url'), t.getAttribute('data-label'));
      }
    });
  }
  var btn = document.getElementById('btn-refresh');
  if (btn) { btn.addEventListener('click', function(){ load(); }); }
  var ab = document.getElementById('askBtn');
  if (ab) { ab.addEventListener('click', function(){ ask(); }); }
  var ai = document.getElementById('askInput');
  if (ai) { ai.addEventListener('keydown', function(e){ if (e.key === 'Enter') { ask(); } }); }
  load();
});
</script></body></html>'''


def ops_page_html() -> str:
    """返回运营看板页面 HTML（纯静态外壳，数据全部经 HTTP 取）。"""
    return OPS_HTML
