// Lines describe supported business data directions, not HTTP request directions.
// A moving marker represents a visible inbound event in the selected 24 hour
// window. Source attribution alone cannot prove which transport was used.
const flowDescriptions = {
  'stock-web':'行情与简报进入中台',
  helloman:'同步任务状态，可经授权向人生 Online 派发任务',
  'nowledge-mem':'同步知识记录，可经授权写回记忆和复盘',
  inbound:'外部应用向中台上报事件',
  targets:'中台向 Telegram 或 Webhook 目标发送通知',
  ai:'中台提交模型请求，接收生成结果',
  mcp:'中台调用外部工具，接收执行结果',
  'desktop-pet':'桌宠从中台读取行情与告警，并幂等回写持仓交易'
};
function renderTopology(sources){
  const o=STATE.overview;
  const counts=STATE.daySources;
  const nodes=[];
  function add(key,name,iconKey,color,subtitle,configured,direction,activity=0){
    nodes.push({key,name,iconKey,color,subtitle,configured,direction,activity});
  }
  const other=[],hooks=[];
  for(const [key,s] of sources){
    if(!s.config){
      (s.hooks?hooks:other).push(key);
      continue;
    }
    const count=counts?.get(key)||0;
    const status=!s.config.configured?'未配置':!s.enabled?'轮询关闭':
      !o.enable_background_workers?'后台暂停':s.cursor?.status==='error'?'同步异常':'轮询开启';
    add(key,...labels[key],count?number(count)+' 条 · '+status:status,
        s.config.configured||count>0,key==='stock-web'?'in':'both',count);
  }
  // Keep each source in one group. Multiple Webhooks can share a source.
  if(o.inbound_webhooks.length){
    const total=hooks.reduce((n,k)=>n+(counts?.get(k)||0),0);
    add('inbound',...labels.inbound,o.inbound_webhooks.length+' 个入口',true,'in',total);
  }
  if(other.length){
    const total=other.reduce((n,k)=>n+(counts?.get(k)||0),0);
    add('other',other.length===1?other[0]:'其他来源','layers','#69bfff',
        total?number(total)+' 条可见事件':other.length+' 个来源',true,'in',total);
  }
  const split=nodes.length;
  const targets=o.targets.telegram_bots.length+o.targets.webhook_targets.length;
  add('targets',...labels.targets,targets?targets+' 个目标':'未配置',targets>0,'out');
  add('ai',...labels.ai,o.ai_models.length?o.ai_models.length+' 个模型':'未配置',o.ai_models.length>0,'both');
  add('mcp','外部 MCP',...labels.mcp.slice(1),o.external_mcp_servers.length?o.external_mcp_servers.length+' 个服务':'未配置',o.external_mcp_servers.length>0,'both');
  const petActs=Object.values(o.client_activity||{});
  const petTotal=petActs.reduce((n,a)=>n+(a.reads||0)+(a.trades||0),0);
  const petConfigured=petActs.length>0||o.pet_access?.managed?.enabled||o.pet_access?.existing?.some(c=>c.enabled)||o.credentials.some(c=>c.name==='desktop-pet');
  add('desktop-pet',...labels['desktop-pet'],petTotal?number(petTotal)+' 次交互':petConfigured?'已授权待连接':'未配置',petConfigured,'both',petTotal);
  const signature=JSON.stringify(nodes);
  if(signature===STATE.topology)return;
  STATE.topology=signature;
  function node({key,name,iconKey,color,subtitle,configured,direction,activity}){
    const b=document.createElement('button');
    b.className='node'+(configured?'':' off')+(activity?' active-flow':'');
    b.dataset.direction=direction;
    const meaning=key==='other'?'其他来源事件进入中台':flowDescriptions[key];
    b.title=name+' · '+meaning+' · '+subtitle;
    b.innerHTML=tile(iconKey,color)+'<span>'+esc(name)+'<small>'+esc(subtitle)+'</small></span><em></em>';
    b.onclick=()=>{
      if(key!=='other')inspectNode(key);
      else if(other.length===1)inspectNode(other[0],sources.get(other[0]));
      else switchTab('sources');
    };
    return b;
  }
  $('inNodes').replaceChildren(...nodes.slice(0,split).map(node));
  $('outNodes').replaceChildren(...nodes.slice(split).map(node));
  drawRoutes();
}
