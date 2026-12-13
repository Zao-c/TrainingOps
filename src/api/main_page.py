# -*- coding: utf-8 -*-
"""合成数据的主演示页面。"""
MAIN_HTML = r"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>V2 实训教学平台 · 本地演示</title>
<style>
*{box-sizing:border-box}body{margin:0;font:15px/1.65 -apple-system,"Microsoft YaHei",sans-serif;background:#f4f6fa;color:#1b2430}
header{background:linear-gradient(120deg,#1d3b63,#2f6ea5);color:#fff;padding:18px 30px}
header h1{margin:0;font-size:20px}header p{margin:4px 0 0;opacity:.85;font-size:13px}
.wrap{max-width:1120px;margin:0 auto;padding:22px}
nav{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:16px}
nav button{padding:8px 14px;border:1px solid #2f6ea5;background:#fff;color:#1d3b63;border-radius:20px;cursor:pointer;font-size:13px}
nav button.on{background:#2f6ea5;color:#fff}
section{display:none;background:#fff;border:1px solid #e2e8f0;border-radius:10px;padding:18px 20px;box-shadow:0 2px 8px rgba(20,40,80,.04)}
section.on{display:block}
.receipt{padding:11px 14px;margin:10px 0;background:#edf5fd;border-left:4px solid #2f6ea5;color:#1d3b63}
summary{cursor:pointer;color:#38556f}
h2{margin:0 0 4px;font-size:17px;color:#1d3b63}h3{font-size:14px;margin:18px 0 8px;color:#2f6ea5}
p.desc{color:#5a6b80;font-size:13px;margin:0 0 12px}
label{display:inline-block;font-size:12px;color:#445;margin:6px 8px 6px 0}
select,input,textarea{padding:6px 9px;border:1px solid #cbd5e1;border-radius:6px;font:inherit;font-size:13px;max-width:100%}
textarea{width:100%;height:64px}
button.act{background:#2f6ea5;color:#fff;border:0;border-radius:6px;padding:7px 14px;cursor:pointer;font-size:13px;margin:4px 6px 4px 0}
button.act:hover{background:#1d3b63}button.warn{background:#b45309}
pre{background:#0f1b2d;color:#d7e3f4;padding:12px;border-radius:7px;overflow:auto;max-height:340px;font-size:12px;line-height:1.5;white-space:pre-wrap}
.note{background:#fff8e6;border-left:3px solid #d9a406;padding:8px 12px;font-size:12px;color:#6b5518;margin:10px 0}
code{background:#eef2f7;padding:1px 4px;border-radius:3px;font-size:12px}
</style>
</head><body>
<header><h1>AI 实训教学与竞赛训练协同平台 V2</h1>
<p style="margin:6px 0 0"><a href="/teacher" style="color:#cfe3ff;margin-right:14px">教师端</a><a href="/ops" style="color:#cfe3ff">运营看板</a></p>
<p>本地可运行演示 · 100% 合成数据 · 后端可选 SQLite 或真实 PostgreSQL · 意图路由/视觉观察/知识检索可用真实模型 · 每次写入仍需学生人工确认</p></header>
<div class="wrap">
<div class="note"><b>身份由服务端注入：</b>右上角选演示会话（token），请求体里出现 user_id / role / class_scope_ids / trace_id / request_id 一律被拒（FAIL_SCHEMA，P01-F11）。业务记录必须经「提案 → 人工确认 interrupt → 确定性写入」；教师看到 student_reported 绝不等于核验通过。</div>
<label>演示会话 <select id="token">
<option value="demo-student-a">学生甲（C1-SYN，本班）</option>
<option value="demo-student-b">学生乙（C2-SYN，跨班）</option>
<option value="demo-teacher-1">负责教师（仅 C1-SYN）</option>
</select></label>
<nav>
<button class="" id="tab-1" data-nav="1">① 概览 / 会话</button>
<button class="" id="tab-2" data-nav="2">② 课次任务与进度</button>
<button class="" id="tab-3" data-nav="3">③ 课程 RAG 检索</button>
<button class="" id="tab-4" data-nav="4">④ 任务书/教案/PPT 生成</button>
<button class="" id="tab-5" data-nav="5">⑤ 教学图片资产</button>
<button class="" id="tab-6" data-nav="6">⑥ 多模态异常上报</button>
<button class="" id="tab-7" data-nav="7">⑦ 预约/审批/报修</button>
<button class="" id="tab-8" data-nav="8">⑧ 教师核验 F09</button>
<button class="" id="tab-9" data-nav="9">⑨ Agent 闭环</button>
</nav>
<section id="sec-1"><h2>① 概览 / 会话 / 脱敏 Trace</h2><p class="desc">健康检查、服务端注入的身份（脱敏 user_hash）、最近结构化 Trace。</p>
<button class="act" data-act="health">健康检查</button><button class="act" data-act="session">我的会话身份</button><button class="act" data-act="trace">刷新脱敏 Trace</button>
<h3>真实 JSON 输出</h3><pre id="out-1">（尚未请求）</pre></section>
<section id="sec-2"><h2>② 课次任务与训练进度</h2><p class="desc">三个只读工具：get_lesson_task / get_training_progress / search_lesson_materials。</p>
<button class="act" data-act="lesson">今天做什么</button><button class="act" data-act="progress">当前进度</button>
<div><input id="q2" value="轨迹规划" style="width:260px"><button class="act" data-act="materials">检索已授权课程资料</button></div>
<h3>真实 JSON 输出</h3><pre id="out-2">（尚未请求）</pre></section>
<section id="sec-3"><h2>③ 课程 RAG：授权过滤 + 引用回查 + 不虚构来源</h2><p class="desc">FILTER BEFORE RANK；别班/错版本/未授权草稿绝不进入结果。把 task_version_id 改成 TV-SYN-OTHER-CLASS 用 C1-SYN 身份访问会得 403（不静默过滤）。</p>
<div><input id="q3" value="轨迹规划 碰撞检测" style="width:240px"><input id="tv3" value="TV-SYN-001" style="width:180px"><button class="act" data-act="rag">检索 citations</button></div>
<div><input id="ids3" value="CH-SYN-002,CH-SYN-OTH-001,NO-SUCH-ID" style="width:340px"><button class="act" data-act="verify">核验引用（识别伪造/越权）</button></div>
<div><input id="q3a" value="工件坐标系如何标定" style="width:240px"><input id="tv3a" value="TV-SYN-001" style="width:180px"><button class="act" data-act="answer">带证据的答案</button></div>
<h3>真实 JSON 输出</h3><pre id="out-3">（尚未请求）</pre></section>
<section id="sec-4"><h2>④ 任务书 / 教案 / PPT 大纲生成</h2><p class="desc">确定性规则（LOCAL SUBSTITUTE，非 LLM）；只用已授权且当前版本的资料依据，needs_human_review 恒为真，输出教学草稿需教师复核。</p>
<div><input id="tv4" value="TV-SYN-001" style="width:180px"><button class="act" data-act="genpack">生成教学包</button></div>
<h3>真实 JSON 输出</h3><pre id="out-4">（尚未请求）</pre></section>
<section id="sec-5"><h2>⑤ 真实教学资产库：检索 → 看来源 → 复用</h2><p class="desc">数据来自 assets/real/library.db，全部是真实课件解析结果：图片、同页文字、章节、知识点与原文件位置都能回溯。勾选卡片后由教师导出可放映的 PPTX，来源写进每页备注；原始课件不会被修改。合成示例资产仍保留在 /api/assets（契约测试用），本页不再展示。</p>
<div><input id="q5" value="示教器" style="width:220px" data-enter="libsearch"><select id="c5"><option value="">全部课程</option><option value="ROB-OP">工业机器人操作与编程</option><option value="ROB-OFL">工业机器人离线编程</option><option value="ELEC">电子技术</option><option value="RAG-V1">Rag class（V1 助教语料）</option><option value="PLAN-918">918 制教学计划</option></select><button class="act" data-act="libsearch">检索素材</button><button class="act" data-act="libstats">库规模与授权</button></div>
<div id="lib5" style="display:grid;grid-template-columns:repeat(auto-fill,minmax(180px,1fr));gap:10px;margin:12px 0"></div>
<div id="libdetail5"></div>
<div style="margin-top:8px"><input id="l5t" value="课堂复用课件" style="width:200px"><button class="act" data-act="libreuse">复用选中素材（教师）</button><span id="libsel5" style="font-size:12px;color:#5a6b80;margin-left:8px"></span></div>
<h3>最近一次请求的真实 JSON</h3><pre id="out-5">（尚未请求）</pre></section>
<section id="sec-6"><h2>⑥ 多模态异常上报：图片 → 真实视觉观察 → 提案 → 人工确认 → 事务写入</h2>
<p class="desc">配置了真实视觉模型时，图片由模型真实读取（它只报告「看到什么」）；类别与严重度由服务端可解释规则推导，模型不能直接决定写入。未配置视觉模型时明确降级为 vision_not_configured，绝不把「没看图」说成安全。</p>
<div><input id="d6" value="示教机械臂运行时异响" style="width:260px"><select id="c6"><option>EQUIPMENT</option><option>SAFETY</option><option>PROCESS</option><option>MATERIAL</option><option>OTHER</option></select><button class="act" data-act="apropose">① 文字提案（不写库）</button></div>
<div><label>合成图片 <select id="s6"><option value="alarm_panel">报警灯面板 alarm_panel</option><option value="warning_sign">警示三角牌 warning_sign</option><option value="blank_white">空白图（负例） blank_white</option></select></label><button class="act warn" data-act="avision">② 带图片上报（视觉 → 提案 → 中断）</button></div>
<div><input id="t6" value="thread-vision-1" style="width:180px"><select id="v6"><option>CONFIRM</option><option>CANCEL</option></select><button class="act" data-act="avisionResume">③ 同一 thread_id 恢复并确认</button></div>
<div><input id="op6" value="（粘贴上一步 operation_id）" style="width:260px"><select id="act6"><option>CONFIRM</option><option>CANCEL</option><option>MODIFY</option></select><button class="act" data-act="aconfirm">④ 提交②返回的既有提案</button></div>
<p class="desc">②的提案由 Agent 产生并 interrupt 等待人工确认；④只是把②返回的同一份提案交给 commit 接口，演示「服务端身份 + 事务 + 幂等」。两条路径都不会自动确认，也不会自动判定设备安全。</p>
<h3>真实 JSON 输出</h3><pre id="out-6">（尚未请求）</pre></section>
<section id="sec-7"><h2>⑦ 预约 / 教师审批 / 设备报修</h2><p class="desc">选择设备和开始时间，提交后由负责教师审批。</p>
<p><a href="/teacher#booking-title">去教师工作台审批</a> · <a href="/ops">查看预约明细</a></p>
<div>
<label>设备编号 <input id="eq7" value="EQ-SYN-BUS-001" style="width:160px"></label>
<label>预约日期 <input id="ts7" type="date" value="2027-04-05"></label>
<label>开始 <input id="start7" type="time" value="14:00"></label>
<label>结束 <input id="end7" type="time" value="16:00"></label>
<button class="act" data-act="book" type="button">学生预约</button>
</div>
<div class="receipt" id="receipt7" role="status">提交后会在此显示预约编号和状态。</div>
<details><summary>审批、报修及技术详情</summary>
<label>请求编号 <input id="op7" value="OP-BK-SYN-001" style="width:260px"></label>
<div><input id="bk7" value="（粘贴 booking_id）" style="width:180px"><select id="dec7"><option>approved</option><option>rejected</option></select><button class="act" data-act="approve" type="button">教师审批</button></div>
<div><input id="eq7r" value="EQ-SYN-BUS-002" style="width:160px"><button class="act" data-act="repair" type="button">报修</button><input id="tk7" value="（粘贴 ticket_id）" style="width:180px"><button class="act" data-act="close" type="button">教师关单</button></div>
<div><button class="act" data-act="equipment" type="button">设备状态</button></div>
<h3>技术详情（JSON）</h3><pre id="out-7">（尚未请求）</pre></details></section>
<section id="sec-8"><h2>⑧ 教师核验：student_reported ≠ teacher_verified（F09）</h2><p class="desc">教师显式核验写入独立 VerificationRecordRow；学生自报状态永远不变；claim_status 恒为 student_reported。用学生会话点核验应 403。</p>
<div><input id="rid8" value="DR-SYN-001" style="width:160px"><input id="op8" value="OP-VER-SYN-001" style="width:160px"><button class="act" data-act="verifyT">教师显式核验</button></div>
<div><input id="rid8b" value="DR-SYN-001" style="width:160px"><button class="act" data-act="tstatus">查看 F09 状态</button><button class="act" data-act="tdiff">教师查看困难（核心库）</button></div>
<h3>真实 JSON 输出</h3><pre id="out-8">（尚未请求）</pre></section>
<section id="sec-9"><h2>⑨ Agent 闭环：路由 → 工具 → interrupt → 写入 → 读回</h2><p class="desc">输入「今天要做什么」走只读工具；输入「第二步还不会，帮我记录」生成提案并中断等待确认；用同一 thread_id + CONFIRM 恢复后单事务写入并读回。Checkpoint 持久（进程重启可恢复）。</p>
<div><input id="m9" value="第二步还不会，帮我记录" style="width:320px"><input id="t9" value="thread-demo-1" style="width:160px"><button class="act" data-act="agstart" type="button">发起一轮</button></div>
<div><select id="a9"><option>CONFIRM</option><option>CANCEL</option><option>MODIFY</option></select><button class="act" data-act="agresume" type="button">恢复并确认</button></div>
<details><summary>技术详情（JSON）</summary><pre id="out-9">（尚未请求）</pre></details></section>
</div>

<script>
var TOKEN="demo-student-a";
function tok(){return document.getElementById('token').value;}
function show(id,j){document.getElementById(id).textContent=JSON.stringify(j,null,2);}
function nav(n){
  document.querySelectorAll('nav button').forEach(function(b){b.classList.remove('on');});
  document.querySelectorAll('section').forEach(function(s){s.classList.remove('on');});
  document.getElementById('tab-'+n).classList.add('on');
  document.getElementById('sec-'+n).classList.add('on');
}
async function req(method,path,body){
  var o={method:method,headers:{'X-Session-Token':tok()}};
  var csrf = document.cookie.split('; ').find(function(c){return c.startsWith('v2_csrf=');});
  if (csrf && method !== 'GET') o.headers['X-CSRF-Token'] = csrf.slice('v2_csrf='.length);
  if(body){o.headers['Content-Type']='application/json';o.body=JSON.stringify(body);}
  var r=await fetch(path,o);var j=await r.json().catch(function(){return {status:r.status};});
  j._http_status=r.status;return j;
}
async function call(n,fn){
  var token = tok();
  try{
    var j = await fn();
    if (token !== tok()) return;
    show('out-'+n,j);
    if(n===7) bookingReceipt(j);
  }catch(e){
    if (token !== tok()) return;
    show('out-'+n,{error:String(e)});
    if(n===7) bookingReceipt({error:'连接失败，请重试。'});
  }
}
function bookingReceipt(j){
  var receipt = document.getElementById('receipt7');
  var state = j.result && j.result.status;
  var labels = {pending:'已提交 · 等待教师审批', approved:'预约已通过', rejected:'预约已拒绝'};
  var reason = j.detail && j.detail.reason_code;
  var failures = {resource_conflict:'该时段已被占用，请选择其他时间。',
    resource_in_maintenance:'设备正在检修，请选择其他设备。'};
  if(labels[state]) receipt.textContent = labels[state] + '。预约编号 ' + j.result.record_id;
  else if(j.ok===false || j.error || j._http_status>=400)
    receipt.textContent = failures[reason] || j.message || j.error || '操作失败，请重试。';
  else receipt.textContent = '已返回结果，可查看技术详情。';
}
function health(){return call(1,function(){return req('GET','/api/health');});}
function session(){return call(1,function(){return req('GET','/api/session');});}
function lesson(){return call(2,function(){return req('GET','/api/lesson');});}
function progress(){return call(2,function(){return req('GET','/api/progress');});}
function materials(){return call(2,function(){var q=document.getElementById('q2').value;return req('GET','/api/materials?q='+encodeURIComponent(q));});}
function rag(){return call(3,function(){var q=document.getElementById('q3').value;var tv=document.getElementById('tv3').value;return req('GET','/api/rag/search?q='+encodeURIComponent(q)+'&task_version_id='+encodeURIComponent(tv));});}
function verify(){return call(3,function(){var ids=document.getElementById('ids3').value.split(',').map(function(s){return s.trim();}).filter(Boolean);return req('POST','/api/rag/verify',{citation_ids:ids});});}
function answer(){return call(3,function(){var q=document.getElementById('q3a').value;var tv=document.getElementById('tv3a').value;return req('GET','/api/rag/answer?q='+encodeURIComponent(q)+'&task_version_id='+encodeURIComponent(tv));});}
function genpack(){return call(4,function(){var tv=document.getElementById('tv4').value;return req('GET','/api/generate/pack?task_version_id='+encodeURIComponent(tv));});}



var LIBSEL={};
function libsel(){var n=Object.keys(LIBSEL).length;document.getElementById('libsel5').textContent=n?('已选 '+n+' 张'):'';}
function libtoggle(id,ev){if(ev){ev.stopPropagation();}if(LIBSEL[id]){delete LIBSEL[id];}else{LIBSEL[id]=1;}libsel();var el=document.getElementById('card-'+id);if(el){el.style.outline=LIBSEL[id]?'3px solid #2f6ea5':'none';}}
async function libimg(id){var r=await fetch('/api/library/image?asset_id='+encodeURIComponent(id),{headers:{'X-Session-Token':tok()}});if(!r.ok){return null;}return URL.createObjectURL(await r.blob());}
async function libsearch(){
  var q=document.getElementById('q5').value;var c=document.getElementById('c5').value;
  var j=await req('GET','/api/library/search?q='+encodeURIComponent(q)+(c?'&course='+encodeURIComponent(c):'')+'&limit=18');
  show('out-5',{counts:j.counts,first_contexts:(j.contexts||[]).slice(0,3),note:j.note});
  var box=document.getElementById('lib5');box.innerHTML='';
  if(!j.ok){box.textContent=(j.error||{}).message||'检索失败';return;}
  if(!j.assets.length){box.textContent='没有命中素材。可换关键词：示教器 / 二极管 / 坐标系 / 急停 / 接线。';return;}
  for(var i=0;i<j.assets.length;i++){(function(a){
    var card=document.createElement('div');card.id='card-'+a.asset_id;
    card.style.cssText='border:1px solid #e2e8f0;border-radius:8px;padding:8px;cursor:pointer;background:#fbfcfe;position:relative';
    var cb=document.createElement('input');cb.type='checkbox';cb.title='勾选后可复用';cb.style.cssText='position:absolute;right:8px;top:8px;z-index:2';
    cb.onclick=function(ev){libtoggle(a.asset_id,ev);};
    var img=document.createElement('img');img.style.cssText='width:100%;height:120px;object-fit:contain;background:#fff;border-radius:4px';img.alt=a.label||a.asset_id;
    var cap=document.createElement('div');cap.style.cssText='font-size:12px;margin-top:6px;color:#1b2430;overflow:hidden;text-overflow:ellipsis;white-space:nowrap';
    cap.textContent=(a.label||a.heading||'（无标题）');
    var src=document.createElement('div');src.style.cssText='font-size:11px;color:#5a6b80;margin-top:2px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap';
    src.textContent=(a.rel_path||'').split('/').pop()+' · 第'+(a.unit_index==null?'?':a.unit_index)+'页';
    card.appendChild(cb);card.appendChild(img);card.appendChild(cap);card.appendChild(src);
    card.onclick=function(){libopen(a.asset_id);};
    box.appendChild(card);
    libimg(a.asset_id).then(function(u){if(u){img.src=u;}});
  })(j.assets[i]);}
  libsel();
}
async function libopen(id){
  var j=await req('GET','/api/library/asset?asset_id='+encodeURIComponent(id));
  show('out-5',j);
  var d=j.asset||{};var an=(d.annotations||[])[0]||{};
  var box=document.getElementById('libdetail5');box.innerHTML='';
  var wrap=document.createElement('div');wrap.style.cssText='border:1px solid #e2e8f0;border-radius:8px;padding:12px;margin:6px 0;font-size:13px;line-height:1.7';
  function line(txt,bold){var p=document.createElement('div');p.textContent=txt;if(bold){p.style.fontWeight='bold';}wrap.appendChild(p);return p;}
  line(an.label||d.heading||id,true);
  line('来源：'+(d.source_root||'')+' / '+(d.rel_path||'')+' · 第 '+(d.unit_index==null?'?':d.unit_index)+' 页');
  line('章节：'+(d.section||'未分章')+' ｜ 知识点：'+((d.knowledge_points||[]).join('、')||'（未识别）'));
  line('方法：'+(an.method||'—')+' ｜ 说明：'+(an.description||'无'));
  line('教学用途：'+(an.teaching_use||'—'));
  line('同页文字：'+((d.body_text||'').slice(0,260)||'（无）'));
  box.appendChild(wrap);
}
async function libstats(){
  var j=await req('GET','/api/library/stats');show('out-5',j);
  var box=document.getElementById('libdetail5');box.innerHTML='';
  if(!j.ok){box.textContent=(j.error||{}).message||'库未建立';return;}
  var st=j.stats||{};var p=document.createElement('div');p.style.cssText='font-size:13px;line-height:1.8';
  p.textContent='真实文件 '+st.documents+' 份（成功解析 '+st.documents_indexed+'，格式暂不支持 '+st.documents_unsupported+'，失败 '+st.documents_failed+'）｜图片 '+st.assets+' 张｜上下文 '+st.contexts+' 段｜标注 '+st.annotations+' 条｜敏感拦截 '+st.sensitive_blocked+' 份｜待复核 '+st.sensitive_review+' 份';
  box.appendChild(p);
  var q=document.createElement('div');q.style.cssText='font-size:12px;color:#5a6b80;margin-top:6px';
  q.textContent='按课程：'+(j.by_course||[]).map(function(c){return c.course_code+' '+c.docs+'份/'+c.imgs+'图';}).join('；');
  box.appendChild(q);
  var a=document.createElement('div');a.style.cssText='font-size:12px;color:#5a6b80;margin-top:6px';
  a.textContent='授权：'+(j.sources||[]).map(function(x){return x.root_name+'='+x.authorization_status;}).join('；');
  box.appendChild(a);
}
function libdl(url,name){fetch(url,{headers:{'X-Session-Token':tok()}}).then(function(r){return r.blob();}).then(function(b){var a=document.createElement('a');a.href=URL.createObjectURL(b);a.download=name;document.body.appendChild(a);a.click();setTimeout(function(){URL.revokeObjectURL(a.href);a.remove();},2000);});}
async function libreuse(){
  var ids=Object.keys(LIBSEL);
  if(!ids.length){document.getElementById('libdetail5').textContent='先勾选至少一张素材，再点复用。';return;}
  var t=document.getElementById('l5t').value||'课堂复用课件';
  var j=await req('POST','/api/library/reuse',{asset_ids:ids,title:t});
  show('out-5',j);
  if(!j.ok){document.getElementById('libdetail5').textContent='复用失败：'+((j.error||{}).message||'');return;}
  var box=document.getElementById('libdetail5');box.innerHTML='';
  var p=document.createElement('div');p.style.cssText='font-size:13px;margin:6px 0';
  p.textContent='已生成 '+j.slides+' 页（放图 '+((j.placed||[]).length)+'，跳过 '+((j.skipped||[]).length)+'）：'+j.file;
  box.appendChild(p);
  var b=document.createElement('button');b.className='act';b.textContent='下载这份 PPTX';
  b.onclick=function(){libdl(j.download_url,j.file);};
  box.appendChild(b);
  var n=document.createElement('div');n.style.cssText='font-size:12px;color:#5a6b80;margin-top:6px';n.textContent=j.note||'';
  box.appendChild(n);
}
function apropose(){return call(6,function(){var d=document.getElementById('d6').value;var c=document.getElementById('c6').value;return req('POST','/api/anomaly/propose',{description:d,category:c,severity:2,reporter_run_id:'RUN-SYN-A',extracted_features:{warm:true,many_shapes:true}}).then(function(j){window.LAST_PROP=j.proposal;return j;});});}
function aconfirm(){return call(6,function(){var op=document.getElementById('op6').value;var act=document.getElementById('act6').value;var p=window.LAST_PROP;if(!p){return {error:'请先点①或②拿到提案，再提交；页面不会替你编造 proposal。'};}p=JSON.parse(JSON.stringify(p));p.operation_id=op;return req('POST','/api/anomaly/commit',{operation_id:op,confirm_action:act,proposal:p});});}
function avision(){return call(6,function(){var d=document.getElementById('d6').value;var s=document.getElementById('s6').value;var t=document.getElementById('t6').value;return req('POST','/api/agent/turn',{mode:'start',thread_id:t,message:d,image_scene:s}).then(function(j){window.LAST_TURN=j;if(j.interrupt_value&&j.interrupt_value.operation_id){document.getElementById('op6').value=j.interrupt_value.operation_id;}return j;});});}
function avisionResume(){return call(6,function(){var t=document.getElementById('t6').value;var a=document.getElementById('v6').value;return req('POST','/api/agent/turn',{mode:'resume',thread_id:t,confirm_action:a});});}
function book(){
  return call(7,function(){
    return req('POST','/api/booking/resource_create',{
      operation_id:document.getElementById('op7').value,
      resource_id:document.getElementById('eq7').value.trim(),
      date:document.getElementById('ts7').value,
      start:document.getElementById('start7').value,
      end:document.getElementById('end7').value,
      purpose:'设备预约'
    });
  });
}
function approve(){return call(7,function(){var b=document.getElementById('bk7').value;var d=document.getElementById('dec7').value;return req('POST','/api/booking/approve',{booking_id:b,decision:d});});}
function repair(){return call(7,function(){var eq=document.getElementById('eq7r').value;return req('POST','/api/booking/repair',{equipment_id:eq,description:'合成报修'});});}
function close(){return call(7,function(){var t=document.getElementById('tk7').value;return req('POST','/api/booking/close',{ticket_id:t});});}
function equipment(){return call(7,function(){return req('GET','/api/booking/equipment');});}
function verifyT(){return call(8,function(){var rid=document.getElementById('rid8').value;var op=document.getElementById('op8').value;return req('POST','/api/teacher/verify_difficulty',{operation_id:op,record_id:rid,training_run_id:'RUN-SYN-A',class_id:'C1-SYN',verdict:'teacher_verified',comment:'合成核验'});});}
function tstatus(){return call(8,function(){var rid=document.getElementById('rid8b').value;return req('GET','/api/teacher/difficulty_status?record_id='+encodeURIComponent(rid)+'&class_id=C1-SYN');});}
function tdiff(){return call(8,function(){return req('GET','/api/teacher/difficulties?class_id=C1-SYN');});}
function trace(){return call(1,function(){return req('GET','/api/trace?limit=12');});}
function agstart(){return call(9,function(){var m=document.getElementById('m9').value;var t=document.getElementById('t9').value;return req('POST','/api/agent/turn',{mode:'start',thread_id:t,message:m});});}
function agresume(){return call(9,function(){var t=document.getElementById('t9').value;var a=document.getElementById('a9').value;return req('POST','/api/agent/turn',{mode:'resume',thread_id:t,confirm_action:a});});}
// CSP: script-src 用每响应 nonce 且不放行 unsafe-inline，内联 onclick 会被浏览器拦下——页面能打开但按钮全无反应。预约页签的按钮因此改为 data-act + 事件委托。
function bindActs(){  document.addEventListener("click", function(ev){    var t = ev.target;    while (t && t !== document) {      if (t.dataset && t.dataset.nav) {        nav(parseInt(t.dataset.nav, 10));        return;      }      if (t.dataset && t.dataset.act) {        var fn = window[t.dataset.act];        if (typeof fn === "function") { fn(); }        return;      }      t = t.parentNode;    }  });}document.addEventListener('DOMContentLoaded',function(){
  bindActs();
  nav(new URLSearchParams(window.location.search).get('tab') === '7' ? 7 : 1);
  function newOperation(){
    var bytes = crypto.getRandomValues(new Uint8Array(16));
    document.getElementById('op7').value = 'OP-BK-' + Array.from(bytes,function(byte){
      return byte.toString(16).padStart(2,'0');
    }).join('');
  }
  newOperation();
  ['eq7','ts7','start7','end7'].forEach(function(id){
    document.getElementById(id).addEventListener('change',newOperation);
  });
  document.getElementById('token').addEventListener('change',function(){
    newOperation();
    document.getElementById('receipt7').textContent='提交后会在此显示预约编号和状态。';
    document.getElementById('out-7').textContent='（尚未请求）';
  });
  var input=document.querySelector('[data-enter="libsearch"]');
  if(input) input.addEventListener('keydown',function(event){
    if(event.key==='Enter') libsearch();
  });
});
</script>
</body></html>"""
