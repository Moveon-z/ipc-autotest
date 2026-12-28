'use strict';
let ruleState,editingRule,dispatchSettings,jobSeq=0;
function ruleDraft(){
  return {id:editingRule?.id||('rule'+Date.now()),name:$('ruleName').value.trim(),
    level:$('severity').value,mode:$('ruleType').value,project:$('ruleProject').value.trim(),
    pattern:$('rulePattern').value,exclude:$('exclude').value,enabled:$('ruleOn').checked,
    ignoreCase:$('caseFold').checked,wake:$('canWake').checked,window:$('mergeSec').valueAsNumber,
    threshold:$('hits').valueAsNumber};
}
function editRule(rule){
  editingRule=rule;
  const all=rule==='all';
  $('ruleInputs').hidden=$('commitRule').hidden=all;
  $('testProjectLabel').hidden=!all;
  set('editTitle',all?'按当前顺序试匹配':rule?'编辑规则':'新建规则');
  const r=rule&&!all?rule:{name:'',project:'',level:'P1',mode:'keyword',window:60,threshold:1,enabled:true,ignoreCase:true,wake:true,pattern:'',exclude:''};
  for(const [id,v] of Object.entries({ruleName:r.name,ruleType:r.mode,rulePattern:r.pattern,ruleProject:r.project,
    severity:r.level,mergeSec:r.window,hits:r.threshold,exclude:r.exclude}))$(id).value=v;
  $('ruleOn').checked=r.enabled;$('caseFold').checked=r.ignoreCase;$('canWake').checked=r.wake;
  $('regexHelp').hidden=r.mode!=='regex';
  $('sample').value='ERROR VENC timeout frame=7';set('matches','');
  $('editor').showModal();getProjects().catch(()=>{});
}
function paintRules(){
  const list=ruleState.items,rows=$('ruleRows');rows.replaceChildren();
  set('ruleCount','规则 v'+ruleState.version+'　·　已启用 '+list.filter(r=>r.enabled).length+' / '+list.length+' 条');
  for(const [i,r] of list.entries()){
    const row=make('tr',''),name=make('b',r.name),match=make('div',r.pattern);
    name.append(make('small',r.project||'所有项目'));
    match.append(make('small',(r.mode==='keyword'?'关键词':'正则')+(r.ignoreCase?' · 忽略大小写':' · 区分大小写')));
    const cb=make('input','');cb.type='checkbox';cb.checked=r.enabled;cb.setAttribute('aria-label','启用 '+r.name);
    cb.onchange=guard(async()=>{try{await saveRules(list.map(x=>x===r?{...r,enabled:cb.checked}:x))}finally{paintRules()}});
    const move=delta=>{const next=[...list];next.splice(i,1);next.splice(i+delta,0,r);return saveRules(next)};
    const up=button('↑',()=>move(-1)),down=button('↓',()=>move(1));
    up.title='提高优先级';down.title='降低优先级';up.disabled=i===0;down.disabled=i===list.length-1;
    const remove=button('删除',()=>{if(confirm('删除规则“'+r.name+'”？已有任务不受影响。'))return saveRules(list.filter(x=>x!==r))});
    cell(row,String(i+1),name,match,make('span',r.level,'severity '+r.level),r.window+' 秒',r.wake?'第 '+r.threshold+' 次':'仅记录',cb,
         actions(up,down,button('编辑',()=>editRule(r)),remove));
    rows.append(row);
  }
  if(!list.length)emptyTable('ruleRows',8,'当前没有规则，请添加或恢复内置规则');
}
async function loadRules(){ruleState=await api('/rules');paintRules()}
async function saveRules(items){
  ruleState=await api('/rules',{op:'save',items,version:ruleState.version});paintRules();notify('规则 v'+ruleState.version+' 已保存，下次采集生效');
}
$('createRule').onclick=()=>editRule(null);
$('closeRule').onclick=()=>$('editor').close();
$('tryAll').onclick=()=>editRule('all');
$('reloadRules').onclick=guard(loadRules);
$('restoreDefaults').onclick=guard(()=>{if(confirm('恢复 7 条内置规则并替换当前列表？'))return saveRules(ruleState.defaults)});
$('ruleType').onchange=()=>$('regexHelp').hidden=$('ruleType').value!=='regex';
$('ruleForm').onsubmit=guard(async e=>{
  e.preventDefault();if(editingRule==='all')return;
  const draft=ruleDraft(),items=ruleState.items;
  await saveRules(editingRule?items.map(r=>r===editingRule?draft:r):[draft,...items]);
  $('editor').close();
});
$('checkRule').onclick=guard(async()=>{
  const all=editingRule==='all';
  const rows=await api('/rules',{op:'preview',items:all?ruleState.items:[ruleDraft()],
    project:all?$('testProject').value.trim():$('ruleProject').value.trim(),text:$('sample').value});
  set('matches',rows.map((r,i)=>'第 '+(i+1)+' 行　'+(r?r.level+' · '+r.name:'未命中')).join('\n')||'请输入测试日志');
});
const agentNames={demo:'本地模拟',codex:'Codex',claude:'Claude Code',dsh:'DeepSeek Harness'};
const jobLabels={queued:'排队中',running:'执行中',retry:'等待重试',failed:'失败',cancelled:'已取消',done:'完成',skipped:'已跳过'};
const sources={auto:'自动',manual:'手动',test:'测试'};
const agentNumbers=['concurrency','cooldown','limit','timeout','wait','retries'];
function agentDraft(){
  const obj={enabled:$('agentOn').checked,backend:$('provider').value,path:$('binary').value.trim(),
    template:$('template').value.trim(),levels:[...document.querySelectorAll('#chooseLevels :checked')].map(el=>el.value)};
  for(const key of agentNumbers)obj[key]=$(key).valueAsNumber;
  return obj;
}
function describeAgent(){
  const demo=devMode&&$('provider').value==='demo';$('binaryWrap').hidden=demo;
  set('probeResult','');
  set('agentHint',(demo?'模拟程序仅验证本地唤醒流程，不产生模型费用。':'实机日志片段会交给外部 CLI，可能发送至其服务商并产生费用。'+(devMode?'模拟设备不会自动触发真实 CLI。':''))+
   ' 修改配置会取消旧的排队任务，关闭开关还会停止正在运行的任务。');
}
$('agentOptions').onclick=()=>{
  const c=dispatchSettings;if(!c)return;
  $('agentOn').checked=c.enabled;$('provider').value=(!devMode&&c.backend==='demo')?'codex':c.backend;$('binary').value=c.path;$('template').value=c.template;
  document.querySelectorAll('#chooseLevels input').forEach(el=>el.checked=c.levels.includes(el.value));
  for(const key of agentNumbers)$(key).value=c[key];
  describeAgent();$('agentEditor').showModal();
};
$('closeAgent').onclick=()=>$('agentEditor').close();
$('provider').onchange=()=>{$('binary').value='';describeAgent()};
$('probe').onclick=guard(async()=>{
  set('probeResult','正在检查本机程序…');
  try{set('probeResult',(await api('/agent',{op:'detect',settings:agentDraft()})).message)}
  catch(e){set('probeResult',e.message)}
});
$('agentForm').onsubmit=guard(async e=>{
  e.preventDefault();const c=agentDraft();
  if(c.enabled&&c.backend!=='demo'&&!confirm('启用后，新的实机异常会自动提交给 '+agentNames[c.backend]+'。请确认已获准外发且已核对该 CLI 的权限。'))return;
  await api('/agent',{op:'save',settings:c});$('agentEditor').close();await loadJobs();notify('调度设置已保存');
});
$('testCall').onclick=guard(async()=>{
  const real=dispatchSettings.backend!=='demo';
  if(real&&!confirm('将使用固定示例日志调用一次 '+agentNames[dispatchSettings.backend]+'，可能产生费用。继续吗？'))return;
  await api('/agent',{op:'test',confirmed:real});await loadJobs();
});
function showJob(title,hint,text,submit){
  set('jobTitle',title);set('jobHint',hint);set('jobOutput',text);
  $('sendJob').hidden=!submit;
  $('sendJob').onclick=guard(async()=>{await submit();$('jobDialog').close();if($('inspect').open)$('inspect').close();location.hash='agents';await loadJobs()});
  $('jobDialog').showModal();
}
$('closeJob').onclick=()=>$('jobDialog').close();
async function submitEvent(eid){
  const preview=await api('/agent',{op:'preview',event:eid});
  showJob('提交给 '+agentNames[preview.backend], '下方是完整提交内容，预览 2 分钟有效。自动遮盖常见敏感字段，仍请人工确认。手动提交不受级别和冷却限制。',
    preview.text,()=>api('/agent',{op:'manual',event:eid,token:preview.token,confirmed:true}));
}
$('requestAgent').onclick=guard(()=>submitEvent(issue.id));
async function showResult(id){
  const r=await api('/agent',{op:'result',id});
  showJob('#'+id+' · '+r.category,agentNames[r.backend]+' · '+jobLabels[r.state]+' · '+r.device,
    r.output||r.reason||'等待程序返回');
}
async function loadJobs(){
  const seq=++jobSeq;
  const {settings:c,counts:n,rows,error,dev}=await api('/agent');
  if(seq!==jobSeq)return;
  if(typeof dev==='boolean')applyDev(dev);
  dispatchSettings=c;
  const backendLabel=(!devMode&&c.backend==='demo')?'未选择外部 CLI':agentNames[c.backend];
  set('dispatchState',(c.enabled&&backendLabel!=='未选择外部 CLI'?'已启用':'已关闭')+' · '+backendLabel);
  $('dispatchState').className='push badge '+(c.enabled&&backendLabel!=='未选择外部 CLI'?'running':'');
  set('dispatchInfo',error||('自动触发 '+c.levels.join(' / ')+'　·　冷却 '+c.cooldown+' 分钟　·　并发 '+c.concurrency+'　·　超时 '+c.timeout+' 秒　·　每小时最多 '+c.limit+' 个自动任务'));
  $('jobStats').replaceChildren();
  for(const [name,count] of [['等待处理',(n.queued||0)+(n.retry||0)],['执行中',n.running],['已完成',n.done],['失败',n.failed]]){
    const card=make('section','','row');card.append(make('span',name),make('b',String(count||0),'push'));$('jobStats').append(card);
  }
  const box=$('jobRows');box.replaceChildren();
  const stateFilter=$('jobStateFilter').value;
  const shown=stateFilter?rows.filter(r=>r.state===stateFilter):rows;
  for(const r of shown){
    const tr=make('tr',''),device=make('div',r.device);
    device.append(make('small',r.category+' · '+r.level));
    const buttons=actions(button('详情',()=>showResult(r.id)));
    if(r.report)buttons.prepend(button('查看报告',()=>location.hash='reports/'+r.report));
    if(['queued','running','retry'].includes(r.state))buttons.append(button('取消',async()=>{
      await api('/agent',{op:'cancel',id:r.id});await loadJobs();
    }));
    if(['skipped','failed','cancelled'].includes(r.state))buttons.append(button('重试',()=>r.event?submitEvent(r.event):$('testCall').click()));
    if(['done','skipped','failed','cancelled'].includes(r.state))buttons.append(button('删除',async()=>{
      if(!confirm('删除这条调度记录？已生成的分析报告不会被删除。'))return;
      await api('/agent',{op:'delete',id:r.id});await loadJobs();notify('调度记录已删除');
    },'danger'));
    cell(tr,new Date(r.created*1000).toLocaleString('zh-CN',{hour12:false}),device,agentNames[r.backend],sources[r.source],
      make('span',jobLabels[r.state],'badge '+(r.state==='done'?'running':r.state==='failed'?'failed':'')),String(r.attempt),r.reason||'—',buttons);
    box.append(tr);
  }
  if(!shown.length)emptyTable('jobRows',8,rows.length?'当前筛选状态下没有调度记录':'暂无任务。点击“测试调用”可用示例日志检查完整调度流程。');
}
$('loadJobs').onclick=guard(loadJobs);
$('jobStateFilter').onchange=guard(loadJobs);
$('pruneJobs').onclick=guard(async()=>{
  if(!confirm('清理所有失败、已跳过、已取消以及连接测试记录？排队中、执行中和已完成的正常事件任务会保留。'))return;
  const res=await api('/agent',{op:'prune'});
  await loadJobs();notify('已清理 '+(res.deleted||0)+' 条调度记录');
});
setInterval(()=>{if(page==='agents'&&!document.hidden&&!document.querySelector('dialog[open]'))loadJobs().catch(()=>set('dispatchInfo','暂时无法获取任务状态'))},2000);
