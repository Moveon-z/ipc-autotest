'use strict';
const reportKinds={structured:'结构化',invalid:'待核对',legacy:'历史回执',text:'文本回执'};
let reportDoc,reportOffset=0,reportEvent='',reportSeq=0;
const reportCode=uid=>'IPC-'+uid.slice(0,12).toUpperCase();
const reportDate=t=>new Date(t*1000).toLocaleString('zh-CN',{hour12:false});
const reportColor=s=>s==='需修正'?'failed':s==='已采纳'?'running':'pending';
async function removeReport(uid,back=false){
  if(!confirm('永久删除这份分析报告及其离线 HTML 文件？对应的异常事件和原始日志会保留。'))return;
  const res=await api('/manage',{op:'delete_report',uid});
  notify(res.message);
  if(back)location.hash=reportEvent?'reports/event/'+reportEvent:'reports';
  else await fetchReports();
}
async function reportRoute(id,line){
  const list=!id||id==='event';
  $('reportView').hidden=true;$('reportList').hidden=!list;
  if(list){
    const event=id==='event'?line:'';
    if(reportEvent!==event){
      $('reportFilters').reset();reportOffset=0;reportEvent=event;
    }
    await fetchReports();
  }else{
    const seq=++reportSeq;
    try{
      const doc=await query('/reports',{uid:id});
      if(seq!==reportSeq)return;
      reportDoc=doc;$('reportView').hidden=false;showReport(doc);window.scrollTo(0,0);
    }catch(e){location.hash='reports';throw e}
  }
}
async function fetchReports(){
  const seq=++reportSeq;
  const data=await query('/reports',{offset:reportOffset,event:reportEvent,term:$('reportTerm').value.trim(),
    level:$('reportLevel').value,status:$('reportStatus').value,backend:$('reportAgent').value,
    from:$('reportFrom').value,to:$('reportTo').value});
  if(seq!==reportSeq)return;
  if(!data.rows.length&&reportOffset){reportOffset=0;return fetchReports()}
  set('reportScope',reportEvent?'仅显示事件 #'+reportEvent+' 的报告 · 点击重置查看全部':'报告库 · 最新优先');
  set('reportTotal','共 '+data.total+' 份 · 第 '+(reportOffset/25+1)+' 页');
  $('reportPrev').disabled=reportOffset===0;$('reportNext').disabled=reportOffset+25>=data.total;
  $('reportStats').replaceChildren();
  for(const name of ['全部报告','待复核','已采纳','需修正']){
    const card=make('section','','row');
    card.append(make('span',name),make('b',String(name==='全部报告'?data.total:(data.counts[name]||0)),'push'));
    $('reportStats').append(card);
  }
  const box=$('reportRows');box.replaceChildren();
  for(const r of data.rows){
    const tr=make('tr',''),title=make('div',''),device=make('div',r.device),source=make('div',agentNames[r.backend]||r.backend);
    title.append(make('b',r.kind),make('small',r.summary.slice(0,100)));
    device.append(make('span',r.level,'severity '+r.level));
    source.append(make('small',reportKinds[r.format]));
    const status=make('span',r.status,'badge '+reportColor(r.status));
    const dl=make('a','下载');dl.href='/reports?uid='+r.uid+'&download=html';dl.download='';
    cell(tr,title,device,reportDate(r.created),source,status,actions(button('查看报告',()=>location.hash='reports/'+r.uid),dl,button('删除',()=>removeReport(r.uid),'danger')));
    box.append(tr);
  }
  if(!data.rows.length){
    emptyTable('reportRows',6,'暂无符合条件的报告。异常事件的 Agent 任务完成后会自动归档。');
    box.querySelector('td').append(button('查看异常事件',()=>location.hash='events'),button('前往 Agent 调度',()=>location.hash='agents'));
  }
}
function showReport(d){
  set('reportNumber',reportCode(d.uid));set('reportTitle',d.device+' · '+d.kind);
  set('reportPriority',d.level);$('reportPriority').className='severity '+d.level;
  set('reportBadge',d.status);$('reportBadge').className='badge '+reportColor(d.status);
  set('reportBy',[agentNames[d.backend]||d.backend,sources[d.source],reportDate(d.created),
    d.job?'调度任务 #'+d.job:'导入报告',d.pending?'HTML 归档中':'已归档'].join('　·　'));
  if(d.pending){
    const seq=reportSeq;
    const refresh=async()=>{
      if(seq!==reportSeq||page!=='reports')return;
      try{
        const latest=await query('/reports',{uid:d.uid});
        if(seq!==reportSeq)return;
        if(latest.pending)setTimeout(refresh,3000);
        else set('reportBy',$('reportBy').textContent.replace('HTML 归档中','已归档'));
      }catch(e){set('reportBy','无法确认归档状态，请刷新')}
    };
    setTimeout(refresh,1200);
  }
  const meta=$('reportMeta');meta.replaceChildren();
  for(const [name,val] of [['产品项目',d.info.project],['型号',d.info.model],['硬件',d.info.hardware],['固件',d.info.firmware],
    ['首次命中',dt(d.first)],['命中次数',d.hits],['规则',d.revision?'v'+d.revision:'历史规则'],['来源',d.info.port]]){
    const el=make('div','');el.append(make('dt',name),make('dd',String(val||'—')));meta.append(el);
  }
  set('reportFolder',$('folder').textContent+($('folder').textContent.includes('\\')?'\\reports\\':'/reports/')+d.uid+'.html');
  set('reportAlert',[d.backend==='demo'?'本地模拟报告，未调用模型。':'',d.info.sim?'数据来自模拟串口。':'',d.warning].filter(Boolean).join(' '));
  for(const ext of ['html','json'])$('get'+ext.toUpperCase()).href='/reports?uid='+d.uid+'&download='+ext;
  $('openLog').onclick=()=>location.hash='archive/'+d.run+'/'+d.line;
  const traceBox=$('evidenceRows');traceBox.replaceChildren();
  for(const row of d.rows){
    if(row.omitted)traceBox.append(make('div','… 已折叠 '+row.omitted+' 条内容相同的重复行 …','omitted'));
    const el=make('div','',row.n===d.line?'target':'');el.id='proof-'+row.n;
    el.append(make('time','#'+row.n+'  '+row.ts.slice(11,23)+'  '),document.createTextNode(row.line));
    traceBox.append(el);
  }
  if(!d.rows.length)set('evidenceRows','旧回执无输入快照，可查看任务原文。');
  function highlight(n){
    const el=$('proof-'+n);if(!el)return;
    traceBox.querySelector('.target')?.classList.remove('target');el.classList.add('target');
    traceBox.scrollTop=el.offsetTop-traceBox.clientHeight/2+el.offsetHeight/2;
  }
  highlight(d.line);
  const a=d.analysis,body=$('analysisBody');body.replaceChildren();
  if(d.format==='structured'){
    body.append(make('h2','现象与影响'),make('p',a.summary),make('p',a.impact,'impact'),
      make('h2','事实与证据'),make('small','已校验引用行号，判断是否成立仍需复核。'));
    for(const fact of a.facts){
      const el=make('p',fact.text+' ');
      for(const n of fact.lines)el.append(button('#'+n,()=>{highlight(n);traceBox.scrollIntoView({block:'nearest'})},'ref'));
      body.append(el);
    }
    for(const [key,title] of [['hypotheses','原因假设'],['missing','缺失信息'],['actions','建议排查']]){
      body.append(make('h2',title));
      const list=make('ol','');
      for(const item of a[key]){
        const li=make('li','');
        if(key==='hypotheses')li.append(make('b',item.text),make('p',item.basis,'sub'));
        else li.textContent=item;
        list.append(li);
      }
      body.append(list.children.length?list:make('p','未提供','sub'));
    }
  }
  const details=make('details','');details.open=d.format!=='structured';
  details.append(make('summary','查看脱敏回执'),make('pre',d.raw));body.append(details);
  $('reportVerdict').value=d.status;$('reportNote').value='';$('reportAuthor').value=localStorage.getItem('reviewer')||'';
  $('reportHistory').replaceChildren(...[...d.notes].reverse().map(n=>make('p',[dt(n.at),n.author,n.status,n.note].join(' · '))));
}
$('reportReview').onsubmit=guard(async e=>{
  e.preventDefault();
  const d=reportDoc;
  await api('/report-review',{uid:d.uid,status:$('reportVerdict').value,author:$('reportAuthor').value,
                              note:$('reportNote').value,revision:d.notes.length});
  localStorage.setItem('reviewer',$('reportAuthor').value);
  await reportRoute(d.uid);notify('复核已保存，原始分析保持不变');
});
$('reportFilters').onsubmit=guard(e=>{e.preventDefault();reportOffset=0;return fetchReports()});
$('reportClear').onclick=guard(()=>{$('reportFilters').reset();reportOffset=0;if(reportEvent){history.replaceState(null,'','#reports');reportEvent=''}return fetchReports()});
$('reportPrev').onclick=guard(()=>{reportOffset-=25;return fetchReports()});
$('reportNext').onclick=guard(()=>{reportOffset+=25;return fetchReports()});
$('reportReload').onclick=guard(fetchReports);
$('deleteReport').onclick=guard(()=>reportDoc&&removeReport(reportDoc.uid,true));
$('reportBack').onclick=()=>location.hash=reportEvent?'reports/event/'+reportEvent:'reports';
setInterval(()=>{
  if(page==='reports'&&!$('reportList').hidden&&!document.hidden&&!$('reports').contains(document.activeElement))
    fetchReports().catch(()=>set('reportTotal','同步失败，请刷新'));
},6000);
