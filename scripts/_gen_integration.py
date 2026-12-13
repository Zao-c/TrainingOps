# -*- coding: utf-8 -*-
"""Generate main extended page + integration tests (safe, no escapes issues)."""
import os

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PAGE = os.path.join(ROOT, "src", "api", "main_page.py")

# ---- page html parts (pure literals, no dynamic escapes needed) ----
STYLE = """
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
"""

JS = """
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
  if(body){o.headers['Content-Type']='application/json';o.body=JSON.stringify(body);}
  var r=await fetch(path,o);var j=await r.json().catch(function(){return {status:r.status};});
  j._http_status=r.status;return j;
}
async function call(n,fn){try{show('out-'+n,await fn());}catch(e){show('out-'+n,{error:String(e)});}}
function health(){return call(1,function(){return req('GET','/api/health');});}
function session(){return call(1,function(){return req('GET','/api/session');});}
function lesson(){return call(2,function(){return req('GET','/api/lesson');});}
function progress(){return call(2,function(){return req('GET','/api/progress');});}
function materials(){return call(2,function(){var q=document.getElementById('q2').value;return req('GET','/api/materials?q='+encodeURIComponent(q));});}
function rag(){return call(3,function(){var q=document.getElementById('q3').value;var tv=document.getElementById('tv3').value;return req('GET','/api/rag/search?q='+encodeURIComponent(q)+'&task_version_id='+encodeURIComponent(tv));});}
function verify(){return call(3,function(){var ids=document.getElementById('ids3').value.split(',').map(function(s){return s.trim();}).filter(Boolean);return req('POST','/api/rag/verify',{citation_ids:ids});});}
function answer(){return call(3,function(){var q=document.getElementById('q3a').value;var tv=document.getElementById('tv3a').value;return req('GET','/api/rag/answer?q='+encodeURIComponent(q)+'&task_version_id='+encodeURIComponent(tv));});}
function genpack(){return call(4,function(){var tv=document.getElementById('tv4').value;return req('GET','/api/generate/pack?task_version_id='+encodeURIComponent(tv));});}
function assets(){return call(5,function(){var q=document.getElementById('q5').value;return req('GET','/api/assets?q='+encodeURIComponent(q));});}
function manifest(){return call(5,function(){return req('GET','/api/assets/manifest');});}
function reuse(){return call(5,function(){var a=document.getElementById('a5').value;var t=document.getElementById('t5').value;return req('POST','/api/assets/reuse',{asset_id:a,target:t});});}
function apropose(){return call(6,function(){var d=document.getElementById('d6').value;var c=document.getElementById('c6').value;return req('POST','/api/anomaly/propose',{description:d,category:c,severity:2,reporter_run_id:'RUN-SYN-A',extracted_features:{warm:true,many_shapes:true}}).then(function(j){window.LAST_PROP=j.proposal;return j;});});}
function aconfirm(){return call(6,function(){var op=document.getElementById('op6').value;var act=document.getElementById('act6').value;var p=window.LAST_PROP;if(!p){return {error:'请先点①或②拿到提案，再提交；页面不会替你编造 proposal。'};}p=JSON.parse(JSON.stringify(p));p.operation_id=op;return req('POST','/api/anomaly/commit',{operation_id:op,confirm_action:act,proposal:p});});}
function avision(){return call(6,function(){var d=document.getElementById('d6').value;var s=document.getElementById('s6').value;var t=document.getElementById('t6').value;return req('POST','/api/agent/turn',{mode:'start',thread_id:t,message:d,image_scene:s}).then(function(j){window.LAST_TURN=j;if(j.interrupt_value&&j.interrupt_value.operation_id){document.getElementById('op6').value=j.interrupt_value.operation_id;}return j;});});}
function avisionResume(){return call(6,function(){var t=document.getElementById('t6').value;var a=document.getElementById('v6').value;return req('POST','/api/agent/turn',{mode:'resume',thread_id:t,confirm_action:a});});}
function book(){return call(7,function(){var op=document.getElementById('op7').value;var eq=document.getElementById('eq7').value;var ts=document.getElementById('ts7').value;return req('POST','/api/booking/create',{operation_id:op,equipment_id:eq,time_slot:ts,purpose:'合成预约'});});}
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
window.onload=function(){nav(1);};
</script>
"""

BODY = """
<header><h1>AI 实训教学与竞赛训练协同平台 V2</h1>
<p>本地可运行演示 · 100% 合成数据 · 后端可选 SQLite 或真实 PostgreSQL · 意图路由/视觉观察/知识检索可用真实模型 · 每次写入仍需学生人工确认</p></header>
<div class="wrap">
<div class="note"><b>身份由服务端注入：</b>右上角选演示会话（token），请求体里出现 user_id / role / class_scope_ids / trace_id / request_id 一律被拒（FAIL_SCHEMA，P01-F11）。业务记录必须经「提案 → 人工确认 interrupt → 确定性写入」；教师看到 student_reported 绝不等于核验通过。</div>
<label>演示会话 <select id="token">
<option value="demo-student-a">学生甲（C1-SYN，本班）</option>
<option value="demo-student-b">学生乙（C2-SYN，跨班）</option>
<option value="demo-teacher-1">负责教师（仅 C1-SYN）</option>
</select></label>
<nav>
<button id="tab-1" onclick="nav(1)">① 概览 / 会话</button>
<button id="tab-2" onclick="nav(2)">② 课次任务与进度</button>
<button id="tab-3" onclick="nav(3)">③ 课程 RAG 检索</button>
<button id="tab-4" onclick="nav(4)">④ 任务书/教案/PPT 生成</button>
<button id="tab-5" onclick="nav(5)">⑤ 教学图片资产</button>
<button id="tab-6" onclick="nav(6)">⑥ 多模态异常上报</button>
<button id="tab-7" onclick="nav(7)">⑦ 预约/审批/报修</button>
<button id="tab-8" onclick="nav(8)">⑧ 教师核验 F09</button>
<button id="tab-9" onclick="nav(9)">⑨ Agent 闭环</button>
</nav>
<section id="sec-1"><h2>① 概览 / 会话 / 脱敏 Trace</h2><p class="desc">健康检查、服务端注入的身份（脱敏 user_hash）、最近结构化 Trace。</p>
<button class="act" onclick="health()">健康检查</button><button class="act" onclick="session()">我的会话身份</button><button class="act" onclick="trace()">刷新脱敏 Trace</button>
<h3>真实 JSON 输出</h3><pre id="out-1">（尚未请求）</pre></section>
<section id="sec-2"><h2>② 课次任务与训练进度</h2><p class="desc">三个只读工具：get_lesson_task / get_training_progress / search_lesson_materials。</p>
<button class="act" onclick="lesson()">今天做什么</button><button class="act" onclick="progress()">当前进度</button>
<div><input id="q2" value="轨迹规划" style="width:260px"><button class="act" onclick="materials()">检索已授权课程资料</button></div>
<h3>真实 JSON 输出</h3><pre id="out-2">（尚未请求）</pre></section>
<section id="sec-3"><h2>③ 课程 RAG：授权过滤 + 引用回查 + 不虚构来源</h2><p class="desc">FILTER BEFORE RANK；别班/错版本/未授权草稿绝不进入结果。把 task_version_id 改成 TV-SYN-OTHER-CLASS 用 C1-SYN 身份访问会得 403（不静默过滤）。</p>
<div><input id="q3" value="轨迹规划 碰撞检测" style="width:240px"><input id="tv3" value="TV-SYN-001" style="width:180px"><button class="act" onclick="rag()">检索 citations</button></div>
<div><input id="ids3" value="CH-SYN-002,CH-SYN-OTH-001,NO-SUCH-ID" style="width:340px"><button class="act" onclick="verify()">核验引用（识别伪造/越权）</button></div>
<div><input id="q3a" value="工件坐标系如何标定" style="width:240px"><input id="tv3a" value="TV-SYN-001" style="width:180px"><button class="act" onclick="answer()">带证据的答案</button></div>
<h3>真实 JSON 输出</h3><pre id="out-3">（尚未请求）</pre></section>
<section id="sec-4"><h2>④ 任务书 / 教案 / PPT 大纲生成</h2><p class="desc">确定性规则（LOCAL SUBSTITUTE，非 LLM）；只用已授权且当前版本的资料依据，needs_human_review 恒为真，输出教学草稿需教师复核。</p>
<div><input id="tv4" value="TV-SYN-001" style="width:180px"><button class="act" onclick="genpack()">生成教学包</button></div>
<h3>真实 JSON 输出</h3><pre id="out-4">（尚未请求）</pre></section>
<section id="sec-5"><h2>⑤ 教学图片资产：合规硬门禁 + 复用溯源</h2><p class="desc">6 个 100% 合成 SVG；AST-001~005 待人工确认/未检查 → 复用一律 FAIL_AUTHZ；仅 AST-006 已授权/已复核，且仅教师可复用。默认列表只显示已授权。</p>
<div><input id="q5" value="" style="width:200px"><button class="act" onclick="assets()">检索资产</button><button class="act" onclick="manifest()">安全清单（无敏感字段）</button></div>
<div><input id="a5" value="AST-006" style="width:120px"><input id="t5" value="课次 TV-SYN-001" style="width:180px"><button class="act" onclick="reuse()">复用（教师授权）</button></div>
<h3>真实 JSON 输出</h3><pre id="out-5">（尚未请求）</pre></section>
<section id="sec-6"><h2>⑥ 多模态异常上报：图片 → 真实视觉观察 → 提案 → 人工确认 → 事务写入</h2>
<p class="desc">配置了真实视觉模型时，图片由模型真实读取（它只报告「看到什么」）；类别与严重度由服务端可解释规则推导，模型不能直接决定写入。未配置视觉模型时明确降级为 vision_not_configured，绝不把「没看图」说成安全。</p>
<div><input id="d6" value="示教机械臂运行时异响" style="width:260px"><select id="c6"><option>EQUIPMENT</option><option>SAFETY</option><option>PROCESS</option><option>MATERIAL</option><option>OTHER</option></select><button class="act" onclick="apropose()">① 文字提案（不写库）</button></div>
<div><label>合成图片 <select id="s6"><option value="alarm_panel">报警灯面板 alarm_panel</option><option value="warning_sign">警示三角牌 warning_sign</option><option value="blank_white">空白图（负例） blank_white</option></select></label><button class="act warn" onclick="avision()">② 带图片上报（视觉 → 提案 → 中断）</button></div>
<div><input id="t6" value="thread-vision-1" style="width:180px"><select id="v6"><option>CONFIRM</option><option>CANCEL</option></select><button class="act" onclick="avisionResume()">③ 同一 thread_id 恢复并确认</button></div>
<div><input id="op6" value="（粘贴上一步 operation_id）" style="width:260px"><select id="act6"><option>CONFIRM</option><option>CANCEL</option><option>MODIFY</option></select><button class="act" onclick="aconfirm()">④ 提交②返回的既有提案</button></div>
<p class="desc">②的提案由 Agent 产生并 interrupt 等待人工确认；④只是把②返回的同一份提案交给 commit 接口，演示「服务端身份 + 事务 + 幂等」。两条路径都不会自动确认，也不会自动判定设备安全。</p>
<h3>真实 JSON 输出</h3><pre id="out-6">（尚未请求）</pre></section>
<section id="sec-7"><h2>⑦ 预约 / 教师审批 / 设备报修</h2><p class="desc">设备冲突检测、非法状态迁移拒绝、单事务写主表+审计、operation_id 幂等；教师审批仅 pending 可操作；报修与关单原子改设备状态。</p>
<div><input id="op7" value="OP-BK-SYN-001" style="width:160px"><input id="eq7" value="EQ-SYN-BUS-001" style="width:160px"><input id="ts7" value="2026-11-10 08:00" style="width:160px"><button class="act" onclick="book()">学生预约</button></div>
<div><input id="bk7" value="（粘贴 booking_id）" style="width:180px"><select id="dec7"><option>approved</option><option>rejected</option></select><button class="act" onclick="approve()">教师审批</button></div>
<div><input id="eq7r" value="EQ-SYN-BUS-002" style="width:160px"><button class="act" onclick="repair()">报修</button><input id="tk7" value="（粘贴 ticket_id）" style="width:180px"><button class="act" onclick="close()">教师关单</button></div>
<div><button class="act" onclick="equipment()">设备状态</button></div>
<h3>真实 JSON 输出</h3><pre id="out-7">（尚未请求）</pre></section>
<section id="sec-8"><h2>⑧ 教师核验：student_reported ≠ teacher_verified（F09）</h2><p class="desc">教师显式核验写入独立 VerificationRecordRow；学生自报状态永远不变；claim_status 恒为 student_reported。用学生会话点核验应 403。</p>
<div><input id="rid8" value="DR-SYN-001" style="width:160px"><input id="op8" value="OP-VER-SYN-001" style="width:160px"><button class="act" onclick="verifyT()">教师显式核验</button></div>
<div><input id="rid8b" value="DR-SYN-001" style="width:160px"><button class="act" onclick="tstatus()">查看 F09 状态</button><button class="act" onclick="tdiff()">教师查看困难（核心库）</button></div>
<h3>真实 JSON 输出</h3><pre id="out-8">（尚未请求）</pre></section>
<section id="sec-9"><h2>⑨ Agent 闭环：路由 → 工具 → interrupt → 写入 → 读回</h2><p class="desc">输入「今天要做什么」走只读工具；输入「第二步还不会，帮我记录」生成提案并中断等待确认；用同一 thread_id + CONFIRM 恢复后单事务写入并读回。Checkpoint 持久（进程重启可恢复）。</p>
<div><input id="m9" value="第二步还不会，帮我记录" style="width:320px"><input id="t9" value="thread-demo-1" style="width:160px"><button class="act" onclick="agstart()">发起一轮</button></div>
<div><select id="a9"><option>CONFIRM</option><option>CANCEL</option><option>MODIFY</option></select><button class="act" onclick="agresume()">恢复并确认</button></div>
<h3>真实 JSON 输出</h3><pre id="out-9">（尚未请求）</pre></section>
</div>
"""

HTML = ("<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<title>V2 实训教学平台 · 本地演示</title>" + STYLE + "</head><body>" + BODY + JS + "</body></html>")

PAGE_PY = ("# -*- coding: utf-8 -*-\n"
           "\"\"\"主演示页面（静态 HTML，合成数据，本地替代）。由 scripts 生成，避免手写转义。\"\"\"\n"
           "MAIN_HTML = " + repr(HTML) + "\n")

with open(PAGE, "w", encoding="utf-8", newline="\n") as fh:
    fh.write(PAGE_PY)
print("WROTE", PAGE, os.path.getsize(PAGE), "bytes")
