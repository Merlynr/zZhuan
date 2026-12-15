const tabs = [...document.querySelectorAll('#mainNav button')];
const names = Object.fromEntries(tabs.map(b=>[b.dataset.tab,b.textContent.trim()]));
const time = (date,zone=STATE.health.timezone)=>new Date(date).toLocaleTimeString('zh-CN',{timeZone:zone,hour12:false});
const labels = {
  'stock-web':['股票行情','stock','#4cafff'],
  helloman:['人生 Online','life','#34d8b3'],
  'nowledge-mem':['知识记忆','brain','#b58aff'],
  ai:['AI 网关','spark','#ad8aff'],
  mcp:['MCP 服务','cpu','#42d8ce'],
  targets:['通知与转发','send','#59adff'],
  inbound:['Webhook 入站','hook','#f7ae58']
};
const styleOf = key=>Object.hasOwn(labels,key)?labels[key]:[key,'hook','#f5ad58'];
const number = n=>n.toLocaleString('zh-CN');
let period=1, chartRequest=0, reading=0;

async function loginFromGate(){
  if($('gateBtn').disabled)return;
  const token=$('gateToken').value.trim();
  if(!token){$('gateErr').textContent='请输入管理员 Token';return;}
  $('gateBtn').disabled=true;
  $('gateBtn').textContent='正在验证…';
  $('token').value=token;
  $('gateErr').textContent='';
  try{
    await readStatus();
    $('gateToken').value='';
    $('authGate').classList.add('hidden');
    $('appShell').classList.remove('hidden');
    loadConfig();
    loadDashboard();
    STATE.autoTimer=setInterval(()=>refreshActiveTab(false),15000);
  }catch(e){
    $('token').value='';
    $('gateErr').textContent=/^40[13]/.test(e.message)?'Token 无效或缺少 admin:manage 权限':'无法读取中台状态，请检查服务连接';
  }finally{
    $('gateBtn').disabled=false;
    $('gateBtn').textContent='验证并进入';
  }
}
function lockApp(){
  $('token').value='';
  $('appShell').classList.add('hidden');
  location.reload();
}
function closeRail(){$('appShell').classList.remove('expanded');}
function switchTab(tab){
  closeRail();
  $('detail').close();
  document.querySelector('.topology').classList.remove('full');
  if(STATE.liveTimer && tab!=='events')toggleLiveTail();
  STATE.activeTab=tab;
  tabs.forEach(b=>b.classList.toggle('active',b.dataset.tab===tab));
  document.querySelectorAll('.tab-panel').forEach(p=>p.classList.toggle('hidden',p.id!=='tab-'+tab));
  $('pageName').textContent=$('heading').textContent=names[tab];
  $('addSource').hidden=!['overview','sources'].includes(tab);
  $('refresh').hidden=tab==='rules';
  $('updated').hidden=!['overview','sources'].includes(tab);
  window.scrollTo(0,0);
  refreshActiveTab(true);
}
tabs.forEach(b=>b.onclick=()=>switchTab(b.dataset.tab));
async function readStatus(){
  const id=++reading;
  try{
    const [health,overview]=await Promise.all([api('/v1/admin/health'),api('/v1/admin/overview')]);
    if(id!==reading)return;
    STATE.health=health;
    STATE.overview=overview;
    $('user').textContent=overview.principal.name;
    $('avatar').textContent=overview.principal.name.slice(0,1).toUpperCase();
    $('workers').textContent=overview.enable_background_workers?'后台任务已启用':'后台任务已关闭';
    $('connDot').className='dot ok';
    $('connText').textContent='中台已连接';
    $('updated').textContent='更新于 '+time(Date.now());
    $('updated').title=health.timezone;
    renderOverview();
    renderGatewayStatic();
    renderCreds();
  }catch(e){
    $('connDot').className='dot warn';
    $('connText').textContent='连接异常';
    $('updated').textContent='刷新失败，显示上次状态';
    throw e;
  }
}
async function connect(){
  try{await readStatus();await loadDashboard();
    if(STATE.activeTab==='delivery')await refreshActiveTab(true);}
  catch(e){toast('状态更新失败',true);}
}
async function refreshActiveTab(manual){
  if(document.hidden || !$('token').value)return;
  const tab=STATE.activeTab;
  if(!manual && !['overview','sources','delivery','gateway'].includes(tab))return;
  try{
    if(tab==='overview'||tab==='sources'){
      await readStatus();
      await loadDashboard();
    }else if(tab==='events')await loadEvents();
    else if(tab==='delivery')await Promise.all([loadJobs(),loadOps(),loadDeliveries()]);
    else if(tab==='gateway'){await readStatus();await Promise.all([loadAiUsage(),loadMcpAudit()]);}
    else if(tab==='ops')await readStatus();
  }catch(e){if(manual)toast('刷新失败，请检查连接和访问权限',true);}
}
async function manualRefresh(){
  $('refresh').disabled=true;
  try{await refreshActiveTab(true);}
  finally{$('refresh').disabled=false;}
}
document.addEventListener('visibilitychange',()=>refreshActiveTab(false));

function sourceCatalog(){
  const o=STATE.overview, result=new Map();
  for(const key of ['stock-web','helloman','nowledge-mem']){
    const config=o.upstreams[key.replaceAll('-','_')];
    result.set(key,{config,enabled:config.enabled??config.sync_enabled});
  }
  for(const hook of o.inbound_webhooks){
    if(!result.has(hook.source))result.set(hook.source,{});
    (result.get(hook.source).hooks??=[]).push(hook);
  }
  for(const cursor of STATE.health.sources){
    if(!result.has(cursor.source))result.set(cursor.source,{});
    result.get(cursor.source).cursor=cursor;
  }
  for(const source of STATE.daySources?.keys()||[])if(!result.has(source))result.set(source,{});
  return result;
}
function renderOverview(){
  const h=STATE.health,o=STATE.overview,n=o.pending_operations_total;
  $('kpiEvents').textContent=number(h.events_total);
  $('kpiDeliveries').textContent=number(h.deliveries.sent??0);
  $('kpiDelSub').textContent='待投递 '+number(h.pending_deliveries)+'　失败 '+number(h.failed_deliveries);
  $('kpiOps').textContent=number(n);
  $('navOpsBadge').textContent=n;
  for(const id of ['navOpsBadge','alarm'])$(id).classList.toggle('hidden',!n);
  renderSources();
  const nodes={
    ...Object.fromEntries([...sourceCatalog()].filter(([,v])=>v.config).map(([key,v])=>[key,v.config.configured])),
    inbound:o.inbound_webhooks.length,targets:o.targets.telegram_bots.length+o.targets.webhook_targets.length,
    ai:o.ai_models.length,mcp:o.external_mcp_servers.length
  };
  const signature=JSON.stringify(nodes);
  if(STATE.topology===signature)return;
  STATE.topology=signature;
  function node(key){
    const [name,image,tone]=labels[key];
    return `<button class="node ${nodes[key]?'':'off'}" onclick="inspectNode('${key}')" title="${name} · ${nodes[key]?'已配置':'未配置'}">${tile(image,tone)}${name}<em></em></button>`;
  }
  $('inNodes').innerHTML=['stock-web','helloman','nowledge-mem',...(nodes.inbound?['inbound']:[])].map(node).join('');
  $('outNodes').innerHTML=['targets','ai','mcp'].map(node).join('');
  drawRoutes();
}
function renderSources(){
  const sources=sourceCatalog();
  const entries=[...sources].filter(([,s])=>s.config?.configured||s.hooks||s.cursor||!s.config);
  $('kpiSources').textContent=number(entries.length);
  $('kpiSync').textContent='启用轮询 '+entries.filter(([,s])=>s.enabled).length+'　入站 '+STATE.overview.inbound_webhooks.length;
  $('domains').replaceChildren();
  const groups = [['stock-web','投资与行情'],['helloman','目标与行动'],['nowledge-mem','知识与复盘']];
  for(const [key,title] of groups){
    const [,img,tone]=styleOf(key);
    const b=document.createElement('button');
    b.className='card domain';
    const count=STATE.daySources?(STATE.daySources.get(key)??0):'—';
    b.innerHTML=tile(img,tone)+'<b>'+title+'</b><strong>'+number(count)+'</strong><span class="muted">近 24 小时可见事件</span>';
    b.onclick=()=>sourceEvents(key);
    $('domains').append(b);
  }
  $('sourceList').replaceChildren();
  for(const [key,s] of sources){
    const [name,img,tone]=styleOf(key);
    const b=document.createElement('button');
    b.className='source';
    const state=({ok:'同步成功',error:'同步异常'})[s.cursor?.status]??s.cursor?.status??(s.hooks?'已配置入站':s.enabled?'已启用轮询':s.config?.configured?'轮询关闭':s.config?'未配置':'有可见事件');
    b.innerHTML=tile(img,tone)+'<span>'+esc(name)+'<small>'+esc(key)+'</small></span><span>'+esc(state)+'<small>上次成功　'+esc(s.cursor?.last_success_at?new Date(s.cursor.last_success_at).toLocaleString('zh-CN',{timeZone:STATE.health.timezone}):'—')+'</small></span><i>'+icon('arrow')+'</i>';
    b.onclick=()=>inspectNode(key,s);
    $('sourceList').append(b);
  }
}
function showDetail(title,data,rows=[]){
  $('detailTitle').textContent=title;
  const pre=document.createElement('pre');
  pre.textContent=JSON.stringify(data,null,2);
  const body=$('detailBody');
  body.replaceChildren();
  for(const [field,value] of rows){
    const row=document.createElement('div');
    row.className='property';
    row.innerHTML='<span class="muted">'+esc(field)+'</span><span>'+esc(value)+'</span>';
    body.append(row);
  }
  const raw=document.createElement('details');
  raw.innerHTML='<summary>查看原始记录</summary>';
  raw.append(pre);
  raw.open=!rows.length;
  body.append(raw);
  $('detail').showModal();
}
function detailAction(label,fn,primary=false){
  const b=document.createElement('button');
  b.textContent=label;
  if(primary)b.className='btn-primary';
  b.onclick=()=>{$('detail').close();fn();};
  $('detailBody').append(b);
}
function inspectNode(key,source){
  const o=STATE.overview;
  const data={core:STATE.health,targets:o.targets,inbound:o.inbound_webhooks,ai:o.ai_models,mcp:o.external_mcp_servers};
  const s=source??(Object.hasOwn(data,key)?null:sourceCatalog().get(key));
  const rows=s?[
    ['来源标识',key],
    ['近 24 小时可见事件',STATE.daySources?number(STATE.daySources.get(key)??0):'—'],
    ['自动轮询',s.enabled?'已启用':s.config?'未启用':'不适用'],
    ['上次同步成功',s.cursor?.last_success_at?new Date(s.cursor.last_success_at).toLocaleString('zh-CN',{timeZone:STATE.health.timezone}):'暂无记录'],
    ['同步状态',s.cursor?.status??'暂无记录']
  ]:{
    core:[['事件总量',number(STATE.health.events_total)],['中台时区',STATE.health.timezone],['后台任务',o.enable_background_workers?'已启用':'已关闭']],
    targets:[['Telegram 机器人',o.targets.telegram_bots.length],['Webhook 目标',o.targets.webhook_targets.length]],
    ai:[['模型别名',o.ai_models.length]],mcp:[['外部服务',o.external_mcp_servers.length]],inbound:[['入站配置',o.inbound_webhooks.length]]
  }[key];
  showDetail(key==='core'&&!s?'zZhuan · 中台状态':styleOf(key)[0],s??data[key],rows);
  if(s){
    detailAction('查看来源事件',()=>sourceEvents(key),true);
    if(s.config?.configured)detailAction('立即同步',()=>runSync(key));
  }else if(key==='ai'||key==='mcp')detailAction('查看网关',()=>switchTab('gateway'),true);
  else if(key==='targets')detailAction('查看投递队列',()=>switchTab('delivery'),true);
  else if(key==='inbound')detailAction('查看数据源',()=>switchTab('sources'),true);
  detailAction('管理配置',()=>switchTab('rules'));
}
function sourceEvents(key){
  $('evQuery').value=$('evLevel').value='';
  $('evSource').value=key;
  switchTab('events');
}
function openSetup(){
  $('detailTitle').textContent='接入数据源';
  $('detailBody').replaceChildren();
  for(const [id,title,desc,img] of [
    ['connEditorBox','连接已有服务','配置股票行情、人生 Online 或 Nowledge Mem','db'],
    ['inboundWhEditorBox','接入 Webhook','配置签名、来源和入站规则','hook'],
    ['extMcpEditorBox','连接 MCP 服务','配置外部工具和读写权限','cpu']
  ]){
    const b=document.createElement('button');
    b.className='source';
    b.innerHTML=tile(img,'#62b4ff')+'<span>'+title+'<small>'+desc+'</small></span>'+icon('arrow');
    b.onclick=()=>{
      if(!STATE.config){toast('配置尚未载入，请在规则与配置中读取当前版本',true);switchTab('rules');return;}
      switchTab('rules');
      if($('cfgVisual').classList.contains('hidden'))toggleConfigMode();
      $(id).previousElementSibling.scrollIntoView({block:'start'});
    };
    $('detailBody').append(b);
  }
  $('detail').showModal();
}
function expandMap(){
  const full=document.querySelector('.topology').classList.toggle('full');
  $('expandMap').title=full?'收起拓扑':'展开拓扑';
  $('expandMap').setAttribute('aria-label',$('expandMap').title);
  drawRoutes();
}
const CMDS=[
  ...tabs.map(b=>[names[b.dataset.tab],()=>switchTab(b.dataset.tab)]),
  ['接入数据源',openSetup],
  ...['stock-web','helloman','nowledge-mem'].map(key=>['立即同步 '+key,()=>runSync(key)]),
  ['立即在线备份 SQLite',runBackup],['切换主题',toggleTheme],['锁定',lockApp]
];
document.addEventListener('keydown',e=>{
  if(!$('token').value||$('detail').open)return;
  if(e.key==='Escape'){
    closeCmd();closeRail();
    if(document.querySelector('.topology.full'))expandMap();
  }
  if((e.metaKey||e.ctrlKey)&&e.key.toLowerCase()==='k'){e.preventDefault();openCmd();return;}
  if(e.ctrlKey||e.altKey||e.metaKey||['INPUT','TEXTAREA','SELECT'].includes(document.activeElement.tagName))return;
  if(/^[1-7]$/.test(e.key))switchTab(['overview','events','rules','delivery','gateway','ops','sources'][Number(e.key)-1]);
});
