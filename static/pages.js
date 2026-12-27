'use strict';
let profileMode='', profiles=[], eventOffset=0, logOffset=0, logRun, issue, logPage=[], noticeTimer;
const dt=s=>s.slice(0,19).replace('T',' ');
const query=(url,q)=>api(url+'?'+new URLSearchParams(q));
function notify(msg){
  set('notice',msg);$('notice').hidden=false;clearTimeout(noticeTimer);
  noticeTimer=setTimeout(()=>$('notice').hidden=true,4500);
}
function guard(fn){
  return async (...args)=>{try{await fn(...args)}catch(e){alert('操作未完成：'+e.message)}};
}
function button(text,fn,cls=''){
  const b=make('button',text,cls);b.onclick=guard(fn);return b;
}
function monitor(id){
  const win=window.open('/?monitor='+encodeURIComponent(id),'monitor_'+id,'popup,width=1050,height=720,resizable=yes,scrollbars=yes');
  if(win)win.focus();else alert('请允许本机工作台打开弹出窗口');
}
$('pop').onclick=()=>monitor(selected);
function actions(...buttons){const row=make('div','','row actions');row.append(...buttons);return row}
function cell(row,...values){
  for(const value of values){
    const td=make('td','');td.append(value);row.append(td);
  }
}
function sourceLabel(r){
  const div=make('div',r.name);div.append(make('small',(r.sim?'模拟':'实机')+' · '+r.port));return div;
}
function emptyTable(id,count,msg){
  const row=make('tr','');cell(row,make('p',msg,'empty'));row.firstChild.colSpan=count;$(id).append(row);
}
async function openSetup(profile=null,mode=''){
  profileMode=mode;
  $('form').reset();$('device').value=profile?.name||nextName();
  $('device').readOnly=!!profile;
  set('formTitle',mode==='edit'?'编辑设备档案':mode?'登记设备':'新建采集');
  set('start',mode?'保存档案':'开始采集');
  $('source').value=profile&&!profile.port.startsWith('SIM-')?'real':'sim';
  $('project').value=profile?.project||'';$('hardware').value=profile?.hardware||'';
  getProjects().catch(e=>notify(e.message));
  $('model').value=profile?.model||'';$('firmware').value=profile?.firmware||'';
  setup=null;$('setup').showModal();await detect();
  if(profile&&setup){
    $('baud').value=profile.baud;$('encoding').value=profile.encoding;
    const option=[...$('port').options].find(o=>o.value===profile.port&&!o.disabled);
    if(option){$('port').value=profile.port;$('start').disabled=false;}
    else{
      $('port').selectedIndex=-1;$('start').disabled=true;
      set('hint','原端口 '+profile.port+' 不可用，请核对设备后手动选择端口。');
    }
  }
}
$('port').onchange=()=>{$('start').disabled=!$('port').value};
$('addProfile').onclick=()=>openSetup(null,'new');
async function loadFleet(){
  profiles=await api('/profiles');paintFleet();
}
function paintFleet(){
  const term=$('deviceQuery').value.trim().toLowerCase();
  const list=profiles.filter(p=>!!p.archived===$('archived').checked&&[p.name,p.model,p.port,p.hardware,p.project,p.firmware].join(' ').toLowerCase().includes(term));
  $('tiles').replaceChildren();set('fleetCount',list.length+' 台设备');
  if(!list.length)$('tiles').append(make('section','暂无符合条件的设备'));
  for(const p of list){
    const tile=make('section','','tile'), latest=runs.find(r=>r.name===p.name), busy=latest&&active(latest);
    const title=make('div','','row');title.append(make('h2',p.name),make('span',!connected?'状态未知':busy?label[latest.state]:p.archived?'已归档':'空闲','push badge '+(busy&&connected?'running':'')));
    const dl=make('dl','');
    for(const [key,value] of [['默认端口',p.port+' · '+p.baud+' · '+p.encoding.toUpperCase()],['产品项目',p.project||'未填写'],['硬件版本',p.hardware||'未填写'],['产品型号',p.model||'未填写'],['固件版本',p.firmware||'未填写'],['最近任务',latest?dt(latest.started)+' · '+latest.port:'尚未采集']]){
      dl.append(make('dt',key),make('dd',value));
    }
    const toggle=button(p.archived?'恢复档案':'归档',async()=>{
      if(!p.archived&&!confirm('归档 '+p.name+'？历史日志及复核记录将保留。'))return;
      await api('/profile',{name:p.name,archived:!p.archived});await loadFleet();
    });
    const edit=button('编辑',()=>openSetup(p,'edit'));edit.disabled=toggle.disabled=!!busy;
    const primary=busy?button('独立监视 ↗',()=>monitor(latest.id),'primary'):button('新建采集',()=>openSetup(p),'primary');
    const history=button('日志',()=>{resetRuns();$('runQuery').value=p.name;location.hash='archive'});
    tile.append(title,dl,p.archived?actions(toggle,history):actions(primary,edit,history,toggle));$('tiles').append(tile);
  }
}
$('deviceQuery').oninput=$('archived').onchange=paintFleet;
let eventSeq=0, logSeq=0;
async function loadEvents(){
  const seq=++eventSeq;
  const data=await query('/events',{name:$('eventDevice').value,status:$('reviewFilter').value,level:$('levelFilter').value,offset:eventOffset});
  if(seq!==eventSeq)return;
  if(!data.rows.length&&eventOffset){eventOffset=0;return loadEvents()}
  set('eventCount','第 '+(eventOffset/data.limit+1)+' 页 · 当前 '+data.rows.length+' 起');
  $('eventPrev').disabled=!eventOffset;$('eventNext').disabled=!data.more;
  const rows=$('eventRows');rows.replaceChildren();
  for(const e of data.rows){
    const row=make('tr',''),r=runs.find(r=>r.id===e.run);
    cell(row,actions(make('span',e.level,'severity '+e.level),make('b',e.kind)),r?sourceLabel(r):e.name,dt(e.first),dt(e.last),String(e.hits),
      make('span',e.status,'badge '+(e.status==='待复核'?'pending':e.status==='已确认'?'running':'')),actions(button('查看与复核',()=>inspect(e)),...(e.reports?[button('报告 '+e.reports,()=>location.hash='reports/event/'+e.id)]:[])));
    rows.append(row);
  }
  if(!data.rows.length)emptyTable('eventRows',7,'暂时没有符合条件的异常事件');
}
function eventFilters(){
  const sel=$('eventDevice'),v=sel.value;
  sel.replaceChildren(new Option('全部设备',''),...[...new Set(runs.map(r=>r.name))].map(n=>new Option(n,n)));
  sel.value=[...sel.options].some(o=>o.value===v)?v:'';
}
$('levelFilter').onchange=$('eventDevice').onchange=$('reviewFilter').onchange=guard(()=>{eventOffset=0;return loadEvents()});
$('eventPrev').onclick=guard(()=>{eventOffset-=30;return loadEvents()});
$('eventNext').onclick=guard(()=>{eventOffset+=30;return loadEvents()});
$('refreshEvents').onclick=guard(()=>{eventFilters();return loadEvents()});
function trace(id,rows,target){
  const box=$(id);box.replaceChildren();
  for(const r of rows){
    const line=make('div','',r.n===target?'target':r.alarm?'hit':'');
    line.append(make('time','#'+r.n+'  '+r.ts.slice(11,23)+'  '),document.createTextNode(r.line));box.append(line);
  }
  if(!rows.length)box.append(make('p','没有匹配日志，刚写入的内容可能仍在建立索引。'));
  box.scrollTop=0;
}
async function inspect(e){
  issue=e;
  $('eventReports').hidden=!e.reports;set('eventReports','报告 · '+e.reports);
  $('eventReports').onclick=()=>{$('inspect').close();location.hash='reports/event/'+e.id};
  $('evidence').href='/evidence?run='+e.run+'&n='+e.n;
  const [ctx,hist]=await Promise.all([query('/logs',{run:e.run,around:e.n}),query('/history',{id:e.id})]);
  set('issueTitle',e.name+' · '+e.kind);
  set('issueMeta',e.level+' · '+(e.revision?'规则 v'+e.revision:'历史规则')+' · '+dt(e.first)+' 至 '+dt(e.last)+'　共 '+e.hits+' 次 · 规则命中，需人工判断');
  set('lineLabel','第 '+e.n+' 行');trace('context',ctx.rows,e.n);
  $('verdict').value=e.status;$('memo').value='';$('author').value=localStorage.getItem('reviewer')||'';
  $('history').replaceChildren(...hist.map(h=>make('p',dt(h.at)+' · '+h.author+' · '+h.status+'　'+h.note)));
  $('inspect').showModal();
  const t=$('context').querySelector('.target');
  if(t)$('context').scrollTop=t.getBoundingClientRect().top-$('context').getBoundingClientRect().top-$('context').clientHeight/2;
}
$('reviewForm').onsubmit=guard(async e=>{
  e.preventDefault();
  await api('/review',{id:issue.id,status:$('verdict').value,author:$('author').value,note:$('memo').value});
  localStorage.setItem('reviewer',$('author').value);$('inspect').close();notify('已记录复核结果');await loadEvents();
});
$('closeInspect').onclick=()=>$('inspect').close();
$('popIssue').onclick=()=>monitor(issue.run);
$('allLog').onclick=()=>{$('inspect').close();location.hash='archive/'+issue.run+'/'+issue.n};
function resetRuns(){
  $('runQuery').value=$('runType').value=$('day').value='';
}
function paintLogs(){
  const q=$('runQuery').value.trim().toLowerCase(),type=$('runType').value;
  const list=runs.filter(r=>[r.name,r.port,r.model,r.firmware,r.project,r.hardware].join(' ').toLowerCase().includes(q)&&
    (!type||r.sim===(type==='sim'))&&r.started.startsWith($('day').value));
  const rows=$('runRows');rows.replaceChildren();
  set('totalSize',list.length+' 个任务 · '+bytes(list.reduce((a,r)=>a+r.bytes,0)));
  for(const r of list){
    const row=make('tr',''),download=make('a','下载原文');
    download.href='/raw?id='+r.id;download.download='';download.hidden=!r.bytes;
    cell(row,sourceLabel(r),dt(r.started),connected?badge(r):'状态未知',String(r.lines),String(r.alerts),bytes(r.bytes),
      actions(button('查阅',()=>location.hash='archive/'+r.id),button('监视 ↗',()=>monitor(r.id)),download));
    rows.append(row);
  }
  if(!list.length)emptyTable('runRows',7,'没有符合条件的记录');
}
$('clearRuns').onclick=()=>{resetRuns();paintLogs()};
$('runQuery').oninput=$('runType').onchange=$('day').onchange=paintLogs;
$('backList').onclick=()=>location.hash='archive';
async function loadLogs(target){
  const seq=++logSeq;
  const data=await query('/logs',{run:logRun.id,term:$('term').value,from:$('from').value,to:$('to').value,alarm:$('alarm').checked?'1':'',offset:logOffset});
  if(seq!==logSeq)return;
  logPage=data.rows;trace('logRows',logPage,target);
  set('range','第 '+(logOffset/100+1)+' 页 · 当前 '+logPage.length+' 行');
  $('logPrev').disabled=!logOffset;$('logNext').disabled=!data.more;$('exportPage').disabled=!logPage.length;
  if(target)$('logRows').querySelector('.target')?.scrollIntoView({block:'center'});
}
$('find').onsubmit=guard(e=>{e.preventDefault();logOffset=0;return loadLogs()});
$('resetSearch').onclick=guard(()=>{$('find').reset();logOffset=0;return loadLogs()});
$('logPrev').onclick=guard(()=>{logOffset-=100;return loadLogs()});
$('logNext').onclick=guard(()=>{logOffset+=100;return loadLogs()});
$('exportPage').onclick=()=>{
  const text=logPage.map(r=>r.ts+'  '+r.line).join('\r\n');
  const a=make('a','');a.download=logRun.id+'-page'+(logOffset/100+1)+'.txt';
  a.href=URL.createObjectURL(new Blob(['\uFEFF',text],{type:'text/plain;charset=utf-8'}));a.click();
  setTimeout(()=>URL.revokeObjectURL(a.href),5000);
};
let page='home';
const route=guard(async()=>{
  const [name,id,line]=location.hash.slice(1).split('/');
  const tabs=['home','fleet','events','archive','storage','rules','agents','reports'];
  page=!pinned&&tabs.includes(name)?name:'home';
  for(const tab of tabs)$(tab).hidden=tab!==page;
  document.querySelectorAll('.tabs a').forEach(a=>a.classList.toggle('on',a.hash==='#'+page));
  if(page==='reports')await reportRoute(id,line);
  if(page==='rules')await loadRules();
  if(page==='agents')await loadJobs();
  if(page==='storage')await loadStorage();
  if(page==='fleet')await loadFleet();
  if(page==='events'){eventFilters();await loadEvents()}
  if(page==='archive'){
    logRun=runs.find(r=>r.id===id);
    $('browse').hidden=$('backList').hidden=!logRun;$('logList').hidden=!!logRun;
    if(!logRun)return paintLogs();
    set('runTitle',logRun.name+' · '+dt(logRun.started));
    set('runMeta',[logRun.port,logRun.project,logRun.hardware,logRun.model,logRun.firmware,logRun.encoding,logRun.lines+' 行'].filter(Boolean).join(' · '));
    $('rawFile').href='/raw?id='+id;$('rawFile').hidden=!logRun.bytes;
    $('find').reset();logOffset=Math.floor((Math.max(Number(line)||1,1)-1)/100)*100;await loadLogs(Number(line));
  }
});
if(pinned)document.body.classList.add('monitor');
window.onhashchange=route;
tick().then(route).finally(()=>setTimeout(loop,850));
setInterval(async()=>{
  if(!connected||document.hidden||document.querySelector('dialog[open]')||
    ['SELECT','INPUT','TEXTAREA'].includes(document.activeElement.tagName))return;
  try{
    if(page==='events'){eventFilters();await loadEvents()}
    if(page==='archive'&&!logRun)paintLogs();
    if(page==='fleet')await loadFleet();
  }catch(e){notify('列表更新失败，请刷新页面')}
},5000);
