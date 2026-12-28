'use strict';
const $ = id => document.getElementById(id);
const pinned=new URLSearchParams(location.search).get('monitor');
const label = {starting:'连接中',running:'采集中',done:'已结束',failed:'已中断',stopping:'结束中'};
const active = r => ['starting','running','stopping'].includes(r.state);
const filters = [['全部任务',()=>true],['采集中',r=>r.state==='running'],['有异常行',r=>r.alerts>0],['已中断',r=>r.state==='failed']];
let runs=[], selected='', filter=0, cursor=0, windowRows=[], paused=false, connected=false, devMode=false, setup, generation=0;
function applyDev(on){
  devMode=!!on;
  $('devTag').hidden=!devMode;
  $('quick').hidden=!devMode;
  $('demo').hidden=!devMode;
  $('runType').hidden=!devMode;
  $('homeSource').hidden=!devMode;
  $('eventSource').hidden=!devMode;
  $('cleanSim').hidden=!devMode;
  $('sourceWrap').hidden=!devMode;
  set('blankText',devMode?'接入串口或使用模拟设备体验实时采集与日志回放。':'接入 USB 转 TTL 串口线后，点击下方按钮新建采集任务。');
  const demoOpt=$('provider').querySelector('option[value="demo"]');
  if(demoOpt){demoOpt.hidden=!devMode;demoOpt.disabled=!devMode;}
  const repDemo=$('reportAgent').querySelector('option[value="demo"]');
  if(repDemo)repDemo.hidden=!devMode;
  if(!devMode){
    if($('source').value==='sim')$('source').value='real';
    if($('runType').value==='sim')$('runType').value='';
    if($('homeSource').value==='sim')$('homeSource').value='';
    if($('eventSource').value==='sim')$('eventSource').value='';
    if($('reportAgent').value==='demo')$('reportAgent').value='';
  }
}
function matchHome(r){
  if(!filters[filter][1](r))return false;
  if($('hideDone').checked&&r.state==='done')return false;
  const src=devMode?$('homeSource').value:'';
  if(src&&r.sim!==(src==='sim'))return false;
  const q=$('homeQuery').value.trim().toLowerCase();
  if(q&&![r.name,r.port,r.project,r.model,r.hardware,r.firmware].join(' ').toLowerCase().includes(q))return false;
  const days=Number($('homeDays').value);
  if(days){
    const start=new Date(r.started);
    if(days===1){
      const now=new Date();
      if(start.toDateString()!==now.toDateString())return false;
    }else if(Date.now()-start.getTime()>days*86400000)return false;
  }
  return true;
}
const set=(id,value)=>$(id).textContent=value;
const make=(tag,text,cls='')=>{const e=document.createElement(tag);e.textContent=text;e.className=cls;return e};
const current=()=>runs.find(r=>r.id===selected);
const clock=s=>s?s.slice(11,19):'尚未接收';
const bytes=n=>n<1024?n+' B':n<1048576?(n/1024).toFixed(1)+' KB':(n/1048576).toFixed(2)+' MB';
const badge=r=>make('span',label[r.state],'badge '+r.state);
async function api(url,body){
  const options={signal:AbortSignal.timeout(url.startsWith('/logs')?120000:10000)};
  if(body) Object.assign(options,{method:'POST',headers:{'Content-Type':'application/json','X-IPC':'1'},body:JSON.stringify(body)});
  const res=await fetch(url,options);
  const data=await res.json();
  if(!res.ok) throw Error(data.error||'请求失败');
  return data;
}
function select(id){
  selected=id;generation++;cursor=0;windowRows=[];paused=false;
  $('search').value='';$('only').checked=false;
  $('output').replaceChildren();
  render();read();
}
for(const [i,[title]] of filters.entries()){
  const b=make('button',title);b.append(make('strong','0'));
  b.onclick=()=>{filter=i;select(runs.find(matchHome)?.id||'')};
  $('stats').append(b);
}
function render(){
  const shown=runs.filter(matchHome);
  [...$('stats').children].forEach((b,i)=>{
    b.lastChild.textContent=connected?runs.filter(filters[i][1]).length:'—';
    b.classList.toggle('active',filter===i);b.setAttribute('aria-pressed',filter===i);
  });
  set('listTitle',filter?filters[filter][0]:'设备任务');
  const list=$('devices');
  if(!shown.length) list.replaceChildren(make('div',runs.length?'此分类下暂无任务':'还没有采集任务','empty'));
  else{
    if(!list.firstChild?.dataset?.id)list.replaceChildren();
    shown.forEach((r,i)=>{
      let b=list.children[i];
      if(b?.dataset.id!==r.id){
        b=make('button','','device');b.dataset.id=r.id;b.onclick=()=>select(r.id);
        const row=make('div','','row');row.append(make('b',r.name),make('span','','push'));
        b.append(row,make('small',(r.sim?'模拟':'实机')+' · '+r.port+' · '+r.started.slice(5,16).replace('T',' ')),make('small',''));
        list.insertBefore(b,list.children[i]||null);
      }
      b.classList.toggle('active',selected===r.id);
      b.firstChild.lastChild.replaceChildren(connected?badge(r):make('span','状态未知','badge'));
      b.lastChild.textContent=r.lines+' 行　·　'+r.alerts+' 异常行　·　'+bytes(r.bytes);
    });
    while(list.children.length>shown.length)list.lastChild.remove();
  }
  let r=current();
  $('panel').hidden=!r;$('blank').hidden=!!r;
  $('blank').querySelector('h2').textContent=runs.length?'当前分类暂无任务':'等待第一条串口日志';
  if(!r)return;
  set('name',r.name);
  $('state').replaceChildren(connected?badge(r):make('span','状态未知','badge'));
  set('info',[r.sim?'模拟串口':'实际串口',r.port,r.baud+' / 8N1',r.encoding.toUpperCase(),r.project,r.model,r.hardware,r.firmware,r.ruleVersion?'规则 v'+r.ruleVersion:'','开始 '+r.started.slice(5,19).replace('T',' '),r.ended?'结束 '+clock(r.ended):''].filter(Boolean).join('　·　'));
  $('stop').hidden=!active(r);$('stop').disabled=!connected||r.state==='stopping';
  $('deleteRun').hidden=active(r);$('deleteRun').disabled=!connected;
  $('problem').hidden=!r.error;set('problem','采集中断，请核对端口占用、连接及存储空间后重新建任务。'+r.error);
  $('download').href='/raw?id='+r.id;$('download').hidden=!r.bytes;
  set('counter',bytes(r.bytes)+'　·　'+r.lines+' 行　·　最后接收 '+clock(r.last));
  set('pause',paused?'继续显示':'暂停显示');
  set('mode',!connected?'服务断线 · 状态未知':paused?(active(r)?'显示暂停 · 后台仍采集':'显示暂停'):active(r)?'● 实时接收':'历史回放');
}
function display(){
  const q=$('search').value.toLowerCase(),box=$('output'),frag=document.createDocumentFragment();
  let count=0;
  for(const [n,when,line,alarm] of windowRows){
    if(($('only').checked&&!alarm)||!line.toLowerCase().includes(q))continue;
    const item=make('div','',alarm?'hit':'');
    item.title='第 '+n+' 行 · '+when;
    item.append(make('time',when.slice(11,23)),document.createTextNode(line||' '));frag.append(item);count++;
  }
  if(!count)frag.append(make('div',windowRows.length?'当前窗口没有匹配行':'暂无完整日志行，等待数据…'));
  box.replaceChildren(frag);box.scrollTop=box.scrollHeight;
  set('summary','窗口 '+windowRows.length+' 行 · 匹配 '+count+' 行 · 最多保留最近 500 行，完整数据见原始日志');
}
let reading=-1, tickId=0;
async function read(){
  if(!current()||paused||reading===generation)return;
  const g=generation;reading=g;
  try{
    const result=await api('/lines?id='+selected+'&cursor='+cursor);
    if(g!==generation||paused)return;
    if(result.rows.length||!cursor){
      windowRows=(result.skipped?[]:windowRows).concat(result.rows).slice(-500);
      cursor=result.cursor;display();
    }
  }catch(e){if(g===generation)set('summary','读取日志失败：'+e.message)}
  finally{if(reading===g)reading=-1}
}
async function tick(){
  const seq=++tickId;
  try{
    const s=await api('/runs');if(seq!==tickId)return;runs=s.runs;connected=true;applyDev(s.dev);
    set('health','● 本机服务在线');$('health').className='';
    set('sync','最后同步 '+new Date().toLocaleTimeString('zh-CN',{hour12:false})+'　·　异常按关键词标记');
    set('folder','本地保存位置　'+s.folder);
    $('warning').hidden=!s.warnings.length;set('warning',s.warnings.join(' '));
    if(pinned){
      if(selected!==pinned)select(pinned);
      if(!current())set('warning','未找到指定任务，请返回工作台。');
      $('warning').hidden=!!current()&&!s.warnings.length;
      document.title=(current()?.name||'IPC')+' · 串口监视';
    }else if(!runs.some(r=>r.id===selected&&matchHome(r))){
      const next=runs.find(matchHome)?.id||'';
      if(next!==selected)select(next);
    }
    render();if(!$("home").hidden)await read();
  }catch(e){
    if(seq!==tickId)return;
    connected=false;set('health','● 服务离线');$('health').className='off';
    $('warning').hidden=false;set('warning','采集状态未知，正在重连。请检查后台服务是否运行。');render();
  }
  $('quick').disabled=$('new').disabled=$('demo').disabled=$('blankAction').disabled=!connected;
}
async function loop(){await tick();setTimeout(loop,850)}
$('pause').onclick=()=>{paused=!paused;render();if(!paused)read()};
$('latest').onclick=()=>{paused=false;render();read();$('output').scrollTop=$('output').scrollHeight};
$('only').onchange=$('search').oninput=display;
$('homeQuery').oninput=$('homeSource').onchange=$('homeDays').onchange=$('hideDone').onchange=()=>{
  if(!runs.some(r=>r.id===selected&&matchHome(r)))select(runs.find(matchHome)?.id||'');
  else render();
};
$('stop').onclick=async()=>{
  const r=current();
  if(!confirm('结束 '+r.name+'（'+r.port+'）的采集？已保存的数据将保留。'))return;
  try{await api('/stop',{id:r.id});await tick()}catch(e){alert('结束操作未确认，请检查任务状态。'+e.message)}
};
function refreshPorts(){
  const sim=devMode&&$('source').value==='sim', sel=$('port');sel.replaceChildren();
  const available=sim?setup.sim:Object.keys(setup.ports);
  for(const port of available){
    const used=runs.some(r=>active(r)&&r.port===port);
    const opt=new Option(port+(sim?'':' · '+setup.ports[port])+(used?'（占用中）':''),port);
    opt.disabled=used;sel.add(opt);
  }
  sel.selectedIndex=[...sel.options].findIndex(o=>!o.disabled);
  if(!sim)sel.selectedIndex=-1;
  $('start').disabled=sel.selectedIndex<0;
  set('hint',!available.some((_,i)=>!sel.options[i].disabled)?'没有可用端口，请检查 USB 连接或结束占用任务。':sim?'每秒生成一行模拟日志，定期插入编码超时示例。':'请选择 USB 转 TTL 端口，确认电平及 8N1 参数。只接收，无流控。请关闭其他串口助手。');
}
async function detect(){
  $('start').disabled=true;
  try{
    setup=await api('/ports');$('baud').replaceChildren(...setup.baud.map(n=>new Option(n,n)));
    $('baud').value='115200';refreshPorts();set('formError','');
  }catch(e){set('formError','检测失败，请重试。'+e.message)}
}
$('new').onclick=$('blankAction').onclick=()=>{
  openSetup();
};
$('cancel').onclick=()=>$('setup').close();
$('refresh').onclick=detect;
$('source').onchange=()=>{if(setup)refreshPorts()};
function nextName(){
  let i=1;while(runs.some(r=>r.name==='IPC-'+String(i).padStart(3,'0')))i++;
  return 'IPC-'+String(i).padStart(3,'0');
}
async function start(body){
  const result=await api('/start',body);$('setup').close();filter=0;select(result.id);await tick();
}
$('form').onsubmit=async e=>{
  e.preventDefault();$('start').disabled=true;
  try{
    const body={name:$('device').value,...Object.fromEntries(['port','baud','encoding','model','firmware','project','hardware'].map(k=>[k,$(k).value]))};
    if(profileMode){
      await api('/profile',{...body,editing:profileMode==='edit'});
      $('setup').close();notify('设备档案已保存');await loadFleet();
    }else{
      await start(body);location.hash='home';
    }
  }
  catch(e){set('formError',e.message)}finally{$('start').disabled=false}
};
$('quick').onclick=$('demo').onclick=async()=>{
  if(!devMode)return;
  try{
    const opts=await api('/ports');
    const port=opts.sim.find(p=>!runs.some(r=>active(r)&&p===r.port));
    if(!port)return alert('4 个模拟端口均在采集，请先结束一个任务。');
    await start({name:nextName(),baud:115200,encoding:'utf-8',port});
  }catch(e){alert('启动失败：'+e.message)}
};
