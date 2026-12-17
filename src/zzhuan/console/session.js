// HTTPS uses an HttpOnly session cookie. Plain HTTP retains the previous
// single-page login for local development without persisting credentials.
const sessionPath='/v1/admin/session';
const persistent=location.protocol==='https:'||['localhost','127.0.0.1','[::1]'].includes(location.hostname);
const sessionChannel=persistent && 'BroadcastChannel' in window?new BroadcastChannel('zzhuan-lock'):null;
let sessionTag='', memoryToken='', expiresAt=0, closing=false;
function signedIn(){return !closing && Boolean(sessionTag||memoryToken);}
async function api(path,opts={}){
  const headers={'Content-Type':'application/json'};
  if(sessionTag)headers['X-ZZhuan-Session']=sessionTag;
  if(memoryToken)headers.Authorization='Bearer '+memoryToken;
  const r=await fetch(path,{...opts,cache:'no-store',mode:'same-origin',headers:{...headers,...opts.headers}});
  if(r.status===401 && signedIn() && !$('appShell').classList.contains('hidden'))closePage();
  if(!r.ok)throw new Error(r.status+' '+await r.text());
  return r.status===204?null:r.json();
}
function closePage(){
  if(closing)return;
  closing=true;
  document.body.replaceChildren();
  location.reload();
}
if(sessionChannel)sessionChannel.onmessage=e=>{
  if(sessionTag && e.data===sessionTag)closePage();
};
async function lockApp(){
  if(!sessionTag)return closePage();
  closing=true;
  clearInterval(STATE.autoTimer);
  clearInterval(STATE.liveTimer);
  $('toast').classList.add('hidden');
  $('detail').close();
  $('petSecret').close();
  $('petToken').value='';
  closeCmd();
  $('appShell').classList.add('hidden');
  $('authGate').classList.remove('hidden');
  $('gateToken').disabled=true;
  $('gateBtn').disabled=true;
  $('gateBtn').textContent='正在锁定…';
  try{
    await api(sessionPath,{method:'DELETE'});
  }catch(e){
    if(!e.message.startsWith('401 ')){
      $('gateErr').textContent='页面已遮挡，但服务器未确认退出。请联网后重试。';
      $('gateBtn').disabled=false;
      $('gateBtn').onclick=lockApp;
      $('gateBtn').textContent='重试锁定';
      return;
    }
  }
  sessionChannel?.postMessage(sessionTag);
  document.body.replaceChildren();
  location.reload();
}
async function loginFromGate(restore=false){
  if($('gateBtn').disabled || closing)return;
  const token=restore?'':$('gateToken').value.trim();
  if(!restore&&!token){$('gateErr').textContent='请输入管理员 Token';return;}
  $('gateBtn').disabled=true;
  $('gateBtn').textContent=restore?'检查登录状态…':'正在验证…';
  $('gateErr').textContent='';
  try{
    if(persistent){
      const headers={'X-ZZhuan-Session':'console'};
      if(!restore)headers.Authorization='Bearer '+token;
      const info=await api(sessionPath,{method:restore?'GET':'POST',headers});
      sessionTag=info.tag;
      expiresAt=Date.now()+info.remaining_seconds*1000;
    }else memoryToken=token;
    $('gateToken').value='';
    await readStatus();
    if(expiresAt){
      const end=new Date(expiresAt);
      const display=end.toLocaleString('zh-CN',{
        month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false
      });
      $('sessionExpiry').textContent='登录至 '+display;
      $('sessionExpiry').title='浏览器本地时间 '+end.toLocaleString('zh-CN')+'，锁定会提前结束登录';
      setTimeout(closePage,Math.max(0,expiresAt-Date.now()));
    }else $('sessionExpiry').textContent='仅本页有效';
    $('authGate').classList.add('hidden');
    $('appShell').classList.remove('hidden');
    loadConfig();
    loadDashboard();
    STATE.autoTimer=setInterval(()=>refreshActiveTab(false),15000);
  }catch(e){
    if(restore && e.message.startsWith('401 ') && !sessionTag)return;
    const rejected=/^40[13]/.test(e.message);
    if(sessionTag && rejected && !closing){
      $('gateErr').textContent='浏览器未接受会话，请允许本站 Cookie 后重试';
    }else{
      $('gateErr').textContent=rejected?'Token 无效或缺少管理权限':'无法读取中台状态，请检查服务连接';
    }
    sessionTag=memoryToken='';
  }finally{
    $('gateBtn').disabled=false;
    $('gateBtn').textContent='验证并进入';
  }
}
window.addEventListener('pageshow',e=>{if(e.persisted)closePage();});
document.addEventListener('visibilitychange',()=>{
  if(!document.hidden && expiresAt && Date.now()>=expiresAt)closePage();
});
if(persistent)loginFromGate(true);
else $('sessionHint').textContent='当前为 HTTP 连接，令牌仅保留在本页';
