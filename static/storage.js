'use strict';
let storage,projects=[],busy=false,uploadType,dirInput,dirPath;
const limits={segmentMB:[1,2048],warnGB:[1,100000],reserveMB:[32,1024000],before:[0,2000],after:[0,2000],packDays:[1,3650],keepDays:[1,36500],backupDays:[1,365]};
for(const [key,[min,max]] of Object.entries(limits))Object.assign($(key),{required:true,min,max});
function units(n){
  let i=0;while(n>=1024&&i<4){i++;n/=1024}
  return n.toFixed(i?2:0)+' '+['B','KiB','MiB','GiB','TiB'][i];
}
function message(s,error=false){set('dataStatus',s);$('dataStatus').classList.toggle('danger',error)}
function showPane(key){
  document.querySelectorAll('.dataPane').forEach(el=>el.hidden=el.id!==key);
  for(const b of $('categories').children)b.classList.toggle('active',b.dataset.key===key);
}
for(const b of $('categories').children)b.onclick=()=>showPane(b.dataset.key);
showPane('policyPane');
function capacity(d){
  set('freeDisk',units(d.free)+' / '+units(d.total));
  $('meter').value=100*(1-d.free/d.total);
  set('diskStatus',d.critical?'空间不足，已停止采集':d.low?'空间偏低，请及时备份':'已用 '+Math.round($('meter').value)+'% · 空间正常');
  $('diskStatus').classList.toggle('danger',d.low);
}
async function loadStorage(){
  storage=await api('/storage');
  const s=storage;
  for(const [k,v] of Object.entries(s.settings)){
    if(typeof v==='boolean')$(k).checked=v;else $(k).value=v;
  }
  set('dataRoot',s.root);
  capacity(s.space);set('logSize',units(s.tasks.reduce((a,t)=>a+t.size,0)));
  set('taskCount',s.tasks.length+' 个采集任务');
  set('caseSize',units(s.evidence));set('safeCount',s.tasks.filter(t=>t.protected).length+' 个任务免清理');
  set('backupSize',units(s.packages.reduce((a,t)=>a+t.size,0)));
  set('dbSize','数据库 '+units(s.db));set('actualBackup','实际位置　'+s.backup);
  set('configHint',s.idle?'当前无采集任务':'有任务正在采集，压缩、导入导出、清理和迁移需先结束采集');
  paintLife();paintBundles();paintProjects(s.projects);
}
$('reloadData').onclick=guard(async()=>{await tick();await loadStorage();message('容量已刷新')});
async function execute(body,file=null){
  if(busy)return;
  busy=true;message('正在处理，请稍候…');
  try{
    const res=await fetch(file?'/upload/'+body.op:'/manage',{method:'POST',headers:{'X-IPC':'1','Content-Type':file?'application/zip':'application/json'},body:file||JSON.stringify(body)});
    const json=await res.json();
    if(!res.ok)throw Error(json.error);
    message(json.message);
    if(['restore','move'].includes(body.op)){
      $('movePath').value='';select('');filter=0;
    }
    await tick();await loadStorage();
    return true;
  }catch(e){message(e.message,true);return false}
  finally{busy=false}
}
function settings(keys){
  const values={...storage.settings};
  for(const k of keys){
    const el=$(k);
    values[k]=el.type==='checkbox'?el.checked:el.type==='number'?el.valueAsNumber:el.value.trim();
  }
  return values;
}
$('strategy').onsubmit=e=>{
  e.preventDefault();
  const cfg=settings(['segmentMB','daily','before','after','warnGB','reserveMB','packDays','keepDays','autoPack','autoClean']);
  if(cfg.autoClean&&!confirm('启用后会永久删除超过 '+cfg.keepDays+' 天、无异常且未保护的正常任务。请确认已有独立备份。'))return;
  if(cfg.reserveMB*1048576>=storage.space.free&&!confirm('当前空间会触发停采，仍要保存吗？'))return;
  execute({op:'settings',settings:cfg});
};
$('backupSettings').onsubmit=e=>{e.preventDefault();execute({op:'settings',settings:settings(['backupDays','autoBackup','backupPath'])})};
$('migrate').onclick=()=>{
  const path=$('movePath').value.trim();if(!path)return message('请先选择空目录或填写目标路径',true);
  if(confirm('完整复制到 '+path+' 并切换？原目录保留。请先保存需要的策略。'))execute({op:'move',path});
};
async function pick(path){
  const d=await query('/folders',path?{path}:{});
  dirPath=d.path;set('folderName',d.path);
  $('shortcuts').replaceChildren(button('上一级',()=>pick(d.parent)),...d.roots.map(root=>button(root,()=>pick(root))));
  $('children').replaceChildren(...d.children.map(name=>button('▸  '+name,()=>pick(d.path+'/'+name))));
  if(!d.children.length)set('children','没有可浏览的子目录');
  if(!$('picker').open)$('picker').showModal();
}
for(const [id,key] of [['pickData','movePath'],['pickBackup','backupPath']]){
  $(id).onclick=guard(()=>{dirInput=key;return pick()});
}
$('closePicker').onclick=()=>$('picker').close();
$('pickHere').onclick=()=>{$(dirInput).value=dirPath;$('picker').close()};
function paintLife(){
  const box=$('lifeRows');box.replaceChildren();
  for(const t of storage.tasks){
    const r=runs.find(r=>r.id===t.id);if(!r)continue;
    const row=make('tr',''),title=make('b',r.name);title.append(make('small',r.project||r.port));
    const pin=button(r.pinned?'解除手动保护':'保护',()=>execute({op:'pin',id:r.id,value:!r.pinned}));
    pin.hidden=!!r.alerts||r.state!=='done';
    const pack=button(t.packed?'已压缩':'压缩',()=>execute({op:'pack',id:r.id}));
    pack.disabled=!t.canPack;
    const del=button('删除',()=>confirmDeleteRuns([r.id],loadStorage),'danger');
    del.disabled=active(r);
    const status=r.alerts?'异常保护':r.state!=='done'?label[r.state]:r.pinned?'手动保护':t.eligible?'可清理':'保留中';
    cell(row,title,dt(r.started),String(t.parts),units(t.size),make('span',status,'badge '+(t.eligible?'pending':'running')),
      actions(pin,pack,button('导出任务包',async()=>{if(await execute({op:'export',id:t.id}))showPane('packages')}),del));
    box.append(row);
  }
  if(!box.children.length)emptyTable('lifeRows',6,'暂时没有采集任务');
}
$('cleanSim').onclick=()=>{
  if(!devMode)return;
  if(confirm('永久删除所有已结束的模拟采集任务及其事件、报告和日志？'))execute({op:'clean_sim'});
};
$('preview').onclick=guard(async()=>{
  await loadStorage();
  const rows=storage.tasks.filter(t=>t.eligible);
  set('cleanSummary',rows.length+' 个可清理任务，日志合计 '+units(rows.reduce((a,t)=>a+t.size,0))+'。此操作不可撤销。');
  $('cleanList').replaceChildren(...rows.map(t=>{
    const l=make('label',''),cb=document.createElement('input');cb.type='checkbox';cb.value=t.id;
    const r=runs.find(r=>r.id===t.id);
    l.append(cb,' '+r.name+' · '+dt(r.started)+' · '+units(t.size));return l;
  }));
  $('applyClean').disabled=!rows.length;$('confirmClean').showModal();
});
$('cancelClean').onclick=()=>$('confirmClean').close();
$('applyClean').onclick=()=>{
  const ids=[...document.querySelectorAll('#cleanList :checked')].map(el=>el.value);
  if(!ids.length)return alert('请选择任务');
  if(!confirm('永久清理这 '+ids.length+' 个任务的日志及索引？'))return;
  $('confirmClean').close();execute({op:'clean',ids,confirm:true});
};
function paintBundles(){
  const box=$('bundleRows');box.replaceChildren();
  for(const file of storage.packages){
    const row=make('tr',''),full=file.name.startsWith('ipc-backup-');
    const a=make('a','下载');a.href='/package?name='+encodeURIComponent(file.name);a.download='';
    const btn=button(full?'恢复完整备份':'导入任务包',()=>{
      if(confirm(full?'从此备份恢复到新目录并切换？当前数据会保留。':'导入此任务包？同编号的已有任务不会被覆盖。'))return execute({op:full?'restore':'import',name:file.name});
    });
    cell(row,full?'完整备份':'任务包',file.name,units(file.size),actions(a,btn));box.append(row);
  }
  if(!box.children.length)emptyTable('bundleRows',4,'当前备份目录暂无文件');
}
$('backupNow').onclick=()=>execute({op:'backup'});
for(const [id,op] of [['importFile','import'],['restoreFile','restore']]){
  $(id).onclick=()=>{uploadType=op;$('zipInput').value='';$('zipInput').click()};
}
$('zipInput').onchange=()=>{
  const f=$('zipInput').files[0];
  if(f&&confirm((uploadType==='restore'?'恢复至新目录并切换，旧目录保留':'导入单任务，不覆盖已有记录')+'。请确认文件可信：'+f.name))execute({op:uploadType},f);
};
async function getProjects(){
  projects=await api('/projects');
  $('projectNames').replaceChildren(...projects.map(p=>new Option(p.name,p.name)));
}
$('project').oninput=()=>{
  const p=projects.find(p=>p.name===$('project').value);
  if(p)for(const k of ['model','hardware','firmware'])$(k).value=p[k];
};
function paintProjects(items){
  const box=$('projectRows');box.replaceChildren();
  for(const p of items){
    const tr=make('tr','');
    const edit=button('编辑',()=>{
      $('prName').value=p.name;$('prModel').value=p.model;$('prHW').value=p.hardware;$('prFW').value=p.firmware;$('prNotes').value=p.notes||'';$('prName').focus();
    });
    const drop=button('移除模板',()=>{if(confirm('移除项目模板？历史数据不会改变。'))return execute({...p,op:'project',archive:true})});
    const note=p.notes||'';
    const noteEl=make('span',note.length>50?note.slice(0,50)+'…':(note||'—'));
    if(note)noteEl.title=note;
    cell(tr,p.name,p.model||'—',p.hardware||'—',p.firmware||'—',noteEl,actions(edit,drop));box.append(tr);
  }
  if(!items.length)emptyTable('projectRows',6,'填写上方信息，建立第一个项目模板');
}
$('projectForm').onsubmit=async e=>{
  e.preventDefault();
  const p={name:$('prName').value.trim(),model:$('prModel').value,hardware:$('prHW').value,firmware:$('prFW').value,notes:$('prNotes').value};
  if(storage.projects.some(x=>x.name===p.name)&&!confirm('替换同名项目的默认版本？历史任务不变。'))return;
  if(await execute({...p,op:'project'}))$('projectForm').reset();
};
setInterval(async()=>{if(page==='storage'&&!busy&&!document.hidden){
  try{capacity(await api('/space'))}catch(e){set('diskStatus','无法读取当前磁盘状态')}
}},5000);
