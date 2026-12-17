const $ = id => document.getElementById(id);
let STATE = { overview: null, health: null, config: null, aiSecretAliases: [], aiApiKeys: {}, nowledgeHasToken: false, nowledgeToken: '', extMcpSecretNames: [], extMcpTokens: {}, botSecretAliases: [], botTokens: {}, liveTimer: null, autoTimer: null, activeTab: 'overview' };

function toast(msg, isErr=false) {
  const el = $('toast');
  el.textContent = (isErr ? '! ' : '> ') + msg;
  el.style.borderColor = isErr ? 'var(--error)' : 'var(--primary)';
  el.classList.remove('hidden');
  clearTimeout(el._t);
  el._t = setTimeout(() => el.classList.add('hidden'), 3200);
}

function toggleTheme() {
  const html = document.documentElement;
  html.dataset.theme = html.dataset.theme === 'dark' ? 'light' : 'dark';
}

async function runSync(src) {
  try { const d = await api('/v1/sync/' + src + '/run', { method: 'POST' }); toast(src + ' 同步完成'); $('opsResult').textContent = JSON.stringify(d, null, 2); connect(); }
  catch (e) { toast(e.message, true); }
}

async function processDeliveries() {
  try { const d = await api('/v1/deliveries/process', { method: 'POST' }); toast('投递处理: sent=' + d.sent + ' failed=' + d.failed); connect(); }
  catch (e) { toast(e.message, true); }
}

async function loadEvents() {
  try {
    const q = $('evQuery').value.trim(), src = $('evSource').value.trim(), lvl = $('evLevel').value;
    if (q && q.length < 3) throw new Error("检索词至少需要 3 个字符");
    let url = q.length >= 3 ? '/v1/events/search?q=' + encodeURIComponent(q) : '/v1/events?limit=30';
    if (src) url += '&source=' + encodeURIComponent(src);
    if (lvl) url += '&level=' + encodeURIComponent(lvl);
    const d = await api(url);
    const items = d.items || [];
    $('evCount').textContent = items.length + ' 条';
    $('evList').innerHTML = items.map((ev, idx) => `
      <div class="list-item" style="cursor:pointer" onclick='showEventDetail(${idx})'>
        <div class="row" style="justify-content:space-between">
          <span class="mono"><b>${esc(ev.source)}</b> · ${esc(ev.event_type)}</span>
          <span class="pill ${ev.level==='critical'||ev.level==='error'?'err':ev.level==='warn'?'warn':'ok'}">${esc(ev.level)}</span>
        </div>
        <div style="margin-top:.3rem">${esc(ev.summary)}</div>
        <div class="mono muted" style="font-size:11px;margin-top:.25rem">#${ev.id} · ${esc(ev.occurred_at)}</div>
      </div>`).join('') || '<div class="muted mono">无匹配事件</div>';
    STATE._events = items;
  } catch (e) {
    $('evList').innerHTML = '<div class="muted mono">查询失败: ' + esc(e.message) + '</div>';
  }
}

function showEventDetail(idx) {
  $('evDetail').textContent = JSON.stringify(STATE._events[idx], null, 2);
}

async function loadSnapshots() {
  try { const d = await api('/v1/snapshots?limit=30'); $('evDetail').textContent = JSON.stringify(d, null, 2); toast('已加载快照列表'); }
  catch (e) { toast(e.message, true); }
}

function toggleLiveTail() {
  if (STATE.liveTimer) { clearInterval(STATE.liveTimer); STATE.liveTimer = null; $('liveTailBtn').textContent = '开启实时跟踪'; }
  else { loadEvents(); STATE.liveTimer = setInterval(loadEvents, 5000); $('liveTailBtn').textContent = '停止实时跟踪'; }
}

/* Visual Config Builder */
function renderVisualConfig() {
  const s = STATE.config;
  if (!s) return;
  $('cfgTz').value = s.timezone || 'Asia/Shanghai';
  $('cfgRet').value = s.retention_days ?? 90;
  $('cfgHops').value = s.max_event_hops ?? 4;
  $('cfgPrune').value = s.prune_interval_seconds ?? 3600;
  s.retry_policy = s.retry_policy || { max_attempts: 3, base_delay_seconds: 1.0, max_delay_seconds: 60.0, backoff_factor: 2.0 };
  $('cfgRetryMax').value = s.retry_policy.max_attempts ?? 3;
  $('cfgRetryBase').value = s.retry_policy.base_delay_seconds ?? 1.0;
  $('cfgRetryMaxDelay').value = s.retry_policy.max_delay_seconds ?? 60.0;
  $('cfgRetryFactor').value = s.retry_policy.backoff_factor ?? 2.0;
  s.stock_web = s.stock_web || { enabled: false, base_url: '', interval_seconds: 60 };
  s.helloman = s.helloman || { enabled: false, base_url: '', interval_seconds: 60, quest_path: '/api/quests' };
  s.nowledge_mem = s.nowledge_mem || { base_url: '', default_space: 'default', timeout_seconds: 10 };
  s.webhook_targets = s.webhook_targets || [];
  s.telegram_bots = s.telegram_bots || [];
  s.ai_models = s.ai_models || [];
  s.external_mcp_servers = s.external_mcp_servers || [];
  s.inbound_webhooks = s.inbound_webhooks || [];

  $('connEditorBox').innerHTML = `
    <div class="list-item">
      <div class="row" style="justify-content:space-between;margin-bottom:.35rem">
        <b class="mono">stock-web</b>
        <label class="mono"><input type="checkbox" ${s.stock_web.enabled?'checked':''} onchange="STATE.config.stock_web.enabled=this.checked;syncJsonFromVisual()"> 启用轮询</label>
      </div>
      <div class="row" style="margin-bottom:.35rem">
        <input value="${esc(s.stock_web.base_url||'')}" onchange="STATE.config.stock_web.base_url=this.value;syncJsonFromVisual()" placeholder="http://127.0.0.1:端口 或 https://域名" style="flex:1">
        <label class="mono muted">周期(s) <input type="number" min="1" step="1" value="${s.stock_web.interval_seconds??60}" onchange="STATE.config.stock_web.interval_seconds=Number(this.value);syncJsonFromVisual()" style="width:5.5rem"></label>
      </div>
      <div class="row">
        <input value="${esc(s.stock_web.token_env||'')}" onchange="STATE.config.stock_web.token_env=this.value||null;syncJsonFromVisual()" placeholder="token_env (如 STOCK_WEB_TOKEN)" style="flex:1">
        <input value="${esc(s.stock_web.access_client_id_env||'')}" onchange="STATE.config.stock_web.access_client_id_env=this.value||null;syncJsonFromVisual()" placeholder="CF Access ID env" style="flex:1">
        <input value="${esc(s.stock_web.access_client_secret_env||'')}" onchange="STATE.config.stock_web.access_client_secret_env=this.value||null;syncJsonFromVisual()" placeholder="CF Access Secret env" style="flex:1">
      </div>
    </div>
    <div class="list-item">
      <div class="row" style="justify-content:space-between;margin-bottom:.35rem">
        <b class="mono">helloman (人生 Online)</b>
        <label class="mono"><input type="checkbox" ${s.helloman.enabled?'checked':''} onchange="STATE.config.helloman.enabled=this.checked;syncJsonFromVisual()"> 启用轮询</label>
      </div>
      <div class="row" style="margin-bottom:.35rem">
        <input value="${esc(s.helloman.base_url||'')}" onchange="STATE.config.helloman.base_url=this.value;syncJsonFromVisual()" placeholder="http://host.docker.internal:端口 或 https://域名" style="flex:1">
        <input value="${esc(s.helloman.quest_path||'/api/quests')}" onchange="STATE.config.helloman.quest_path=this.value;syncJsonFromVisual()" placeholder="/api/quests" style="width:7.5rem">
        <label class="mono muted">周期(s) <input type="number" min="1" step="1" value="${s.helloman.interval_seconds??60}" onchange="STATE.config.helloman.interval_seconds=Number(this.value);syncJsonFromVisual()" style="width:5.5rem"></label>
      </div>
      <div class="row">
        <input value="${esc(s.helloman.token_env||'')}" onchange="STATE.config.helloman.token_env=this.value||null;syncJsonFromVisual()" placeholder="token_env (如 HELLOMAN_TOKEN)" style="flex:1">
      </div>
    </div>
    <div class="list-item">
      <div class="row" style="justify-content:space-between;margin-bottom:.35rem">
        <div class="row">
          <b class="mono">Nowledge Mem</b>
          <span class="pill ${(Boolean(STATE.nowledgeHasToken)||Boolean(STATE.nowledgeToken))?'ok':'warn'}">${(Boolean(STATE.nowledgeHasToken)||Boolean(STATE.nowledgeToken))?'已配置':'未配置'}</span>
        </div>
        <label class="row mono" style="font-size:.76rem"><input type="checkbox" ${s.nowledge_mem.sync_enabled!==false?'checked':''} onchange="STATE.config.nowledge_mem.sync_enabled=this.checked;syncJsonFromVisual()"> 定时同步</label>
      </div>
      <div class="row" style="margin-bottom:.35rem">
        <input value="${esc(s.nowledge_mem.base_url||'')}" onchange="STATE.config.nowledge_mem.base_url=this.value;syncJsonFromVisual()" placeholder="http://nowledge-mem:端口 或 https://域名" style="flex:1">
        <input value="${esc(s.nowledge_mem.default_space||'')}" onchange="STATE.config.nowledge_mem.default_space=this.value||null;syncJsonFromVisual()" placeholder="default_space" style="width:7.5rem">
        <label class="mono muted">周期(s) <input type="number" min="10" step="10" value="${s.nowledge_mem.sync_interval_seconds??300}" onchange="STATE.config.nowledge_mem.sync_interval_seconds=Number(this.value);syncJsonFromVisual()" style="width:5.5rem"></label>
        <label class="mono muted">超时(s) <input type="number" min="1" step="1" value="${s.nowledge_mem.timeout_seconds??10}" onchange="STATE.config.nowledge_mem.timeout_seconds=Number(this.value);syncJsonFromVisual()" style="width:4.5rem"></label>
      </div>
      <div class="row" style="margin-bottom:.35rem">
        <input type="password" value="${esc(STATE.nowledgeToken||'')}" onchange="STATE.nowledgeToken=this.value.trim();renderVisualConfig()" placeholder="token (留空保持不变，直接填密钥无需改 .env)" style="flex:1;min-width:12rem">
        <input value="${esc(s.nowledge_mem.token_env||'')}" onchange="STATE.config.nowledge_mem.token_env=this.value||null;syncJsonFromVisual()" placeholder="token_env (如 NOWLEDGE_MEM_TOKEN)" style="flex:1;min-width:10rem">
        <label class="mono muted">最低重要度 <input type="number" min="0" max="1" step="0.1" value="${s.nowledge_mem.min_importance??0}" onchange="STATE.config.nowledge_mem.min_importance=Number(this.value);syncJsonFromVisual()" style="width:4.5rem"></label>
        <label class="mono muted">推送阈值 <input type="number" min="0" max="1" step="0.1" value="${s.nowledge_mem.push_min_importance??0.7}" onchange="STATE.config.nowledge_mem.push_min_importance=Number(this.value);syncJsonFromVisual()" style="width:4.5rem"></label>
      </div>
      <div class="row" style="margin-bottom:.35rem">
        <input value="${esc((s.nowledge_mem.sync_unit_types||[]).join(','))}" onchange="STATE.config.nowledge_mem.sync_unit_types=csv(this.value);syncJsonFromVisual()" placeholder="sync_unit_types (逗号, 留空全部, 如 learning,decision,plan)" style="flex:1">
      </div>
      <div class="row mono" style="font-size:.75rem;gap:.75rem">
        <label class="row"><input type="checkbox" ${s.nowledge_mem.sync_memories!==false?'checked':''} onchange="STATE.config.nowledge_mem.sync_memories=this.checked;syncJsonFromVisual()"> 同步 Memories</label>
        <label class="row"><input type="checkbox" ${s.nowledge_mem.sync_threads!==false?'checked':''} onchange="STATE.config.nowledge_mem.sync_threads=this.checked;syncJsonFromVisual()"> 同步 Threads</label>
        <label class="row"><input type="checkbox" ${s.nowledge_mem.sync_working_memory!==false?'checked':''} onchange="STATE.config.nowledge_mem.sync_working_memory=this.checked;syncJsonFromVisual()"> 同步 Working Memory</label>
        <label class="row"><input type="checkbox" ${s.nowledge_mem.auto_distill_reviews!==false?'checked':''} onchange="STATE.config.nowledge_mem.auto_distill_reviews=this.checked;syncJsonFromVisual()"> 复盘自动沉淀</label>
      </div>
    </div>`;

  $('webhookTargetsBox').innerHTML = (s.webhook_targets || []).map((t, i) => `
    <div class="list-item">
      <div class="row" style="justify-content:space-between;margin-bottom:.35rem">
        <input value="${esc(t.name)}" onchange="STATE.config.webhook_targets[${i}].name=this.value;syncJsonFromVisual()" placeholder="目标名称" style="width:9rem">
        <input value="${esc(t.url)}" onchange="STATE.config.webhook_targets[${i}].url=this.value;syncJsonFromVisual()" placeholder="https://... 或 http://host.docker.internal:..." style="flex:1">
        <button class="btn-err" onclick="STATE.config.webhook_targets.splice(${i},1);renderVisualConfig();syncJsonFromVisual()">删除</button>
      </div>
      <div class="row">
        <input value="${esc((t.trusted_hosts||[]).join(','))}" onchange="STATE.config.webhook_targets[${i}].trusted_hosts=csv(this.value);syncJsonFromVisual()" placeholder="trusted_hosts (逗号分隔，如 host.docker.internal)" style="flex:1">
        <select onchange="STATE.config.webhook_targets[${i}].max_privacy_level=this.value;syncJsonFromVisual()">
          ${['public','internal','personal','sensitive','secret'].map(p=>`<option ${t.max_privacy_level===p?'selected':''}>${p}</option>`).join('')}
        </select>
      </div>
    </div>`).join('') || '<div class="muted mono">暂无 Webhook 目标</div>';

  $('botsEditorBox').innerHTML = (s.telegram_bots || []).map((b, i) => {
    const hasTok = (STATE.botSecretAliases || []).includes(b.alias) || Boolean(STATE.botTokens[b.alias]);
    return `
    <div class="list-item">
      <div class="row" style="margin-bottom:.35rem">
        <span class="pill ${hasTok?'ok':'warn'}">${hasTok?'已配置':'未配置'}</span>
        <input value="${esc(b.alias)}" onchange="STATE.config.telegram_bots[${i}].alias=this.value;renderVisualConfig();syncJsonFromVisual()" placeholder="alias" style="width:8rem">
        <input value="${esc(b.chat_id)}" onchange="STATE.config.telegram_bots[${i}].chat_id=this.value;syncJsonFromVisual()" placeholder="chat_id" style="flex:1">
        <input type="number" value="${b.topic_id??''}" onchange="STATE.config.telegram_bots[${i}].topic_id=this.value?Number(this.value):null;syncJsonFromVisual()" placeholder="topic_id" style="width:6rem">
        <select onchange="STATE.config.telegram_bots[${i}].max_privacy_level=this.value;syncJsonFromVisual()">
          ${['public','internal','personal','sensitive','secret'].map(p=>`<option ${b.max_privacy_level===p?'selected':''}>${p}</option>`).join('')}
        </select>
        <button class="btn-err" onclick="STATE.config.telegram_bots.splice(${i},1);renderVisualConfig();syncJsonFromVisual()">删除</button>
      </div>
      <div class="row">
        <input type="password" value="${esc(STATE.botTokens[b.alias]||'')}" onchange="STATE.botTokens[STATE.config.telegram_bots[${i}].alias]=this.value.trim();renderVisualConfig()" placeholder="token (留空保持不变，直接填密钥无需改 .env)" style="flex:1;min-width:12rem">
        <input value="${esc(b.token_env||'')}" onchange="STATE.config.telegram_bots[${i}].token_env=this.value||null;syncJsonFromVisual()" placeholder="token_env (如 TELEGRAM_BOT_TOKEN_OPS)" style="flex:1;min-width:10rem">
      </div>
    </div>`;
  }).join('') || '<div class="muted mono">暂无 Telegram Bot</div>';

  $('modelsEditorBox').innerHTML = (s.ai_models || []).map((m, i) => {
    const hasKey = (STATE.aiSecretAliases || []).includes(m.alias) || Boolean(STATE.aiApiKeys[m.alias]);
    const privs = m.allowed_privacy_levels || (m.locality === 'local' ? ['public','internal','personal','sensitive'] : ['public','internal']);
    return `
    <div class="list-item">
      <div class="row" style="justify-content:space-between;margin-bottom:.45rem">
        <div class="row">
          <b class="mono">${esc(m.alias || 'new-model')}</b>
          <span class="pill ${hasKey?'ok':'warn'}">${hasKey?'Key 已配置':'未配置 Key'}</span>
        </div>
        <button class="btn-err" onclick="STATE.config.ai_models.splice(${i},1);renderVisualConfig();syncJsonFromVisual()">删除</button>
      </div>
      <div class="row" style="margin-bottom:.45rem">
        <label class="field" style="width:8rem"><span>别名 (alias)</span><input value="${esc(m.alias)}" onchange="STATE.config.ai_models[${i}].alias=this.value;renderVisualConfig();syncJsonFromVisual()"></label>
        <label class="field" style="width:9rem"><span>模型 ID (model)</span><input value="${esc(m.model)}" onchange="STATE.config.ai_models[${i}].model=this.value;syncJsonFromVisual()"></label>
        <label class="field" style="width:5.5rem"><span>位置</span><select onchange="STATE.config.ai_models[${i}].locality=this.value;syncJsonFromVisual()">
          <option ${m.locality==='local'?'selected':''}>local</option><option ${m.locality==='cloud'?'selected':''}>cloud</option>
        </select></label>
        <label class="field" style="width:4.5rem"><span>并发</span><input type="number" min="1" value="${m.max_concurrency??4}" onchange="STATE.config.ai_models[${i}].max_concurrency=Number(this.value);syncJsonFromVisual()"></label>
        <label class="field" style="flex:1;min-width:10rem"><span>允许来源 (逗号, * 为全部)</span><input value="${esc((m.allowed_sources||['*']).join(','))}" onchange="STATE.config.ai_models[${i}].allowed_sources=csv(this.value);syncJsonFromVisual()"></label>
      </div>
      <div class="row" style="margin-bottom:.45rem">
        <label class="field" style="flex:2;min-width:14rem"><span>OpenAI 兼容 Base URL</span><input value="${esc(m.base_url)}" onchange="STATE.config.ai_models[${i}].base_url=this.value;syncJsonFromVisual()"></label>
        <label class="field" style="flex:1;min-width:11rem"><span>API Key (直接填写, 留空保持不变)</span><input type="password" value="${esc(STATE.aiApiKeys[m.alias]||'')}" onchange="STATE.aiApiKeys[STATE.config.ai_models[${i}].alias]=this.value.trim();renderVisualConfig()" placeholder="${hasKey?'已保存，留空不修改':'sk-...'}"></label>
        <label class="field" style="width:9.5rem"><span>或环境变量名</span><input value="${esc(m.api_key_env||'')}" onchange="STATE.config.ai_models[${i}].api_key_env=this.value||null;syncJsonFromVisual()" placeholder="OPENAI_API_KEY"></label>
      </div>
      <div class="row mono" style="font-size:.75rem;gap:.75rem">
        <span class="muted">允许隐私等级:</span>
        ${['public','internal','personal','sensitive'].map(lv => `<label class="row"><input type="checkbox" ${privs.includes(lv)?'checked':''} onchange="const cur=new Set(STATE.config.ai_models[${i}].allowed_privacy_levels||${JSON.stringify(privs)});this.checked?cur.add('${lv}'):cur.delete('${lv}');STATE.config.ai_models[${i}].allowed_privacy_levels=[...cur];syncJsonFromVisual()"> ${lv}</label>`).join('')}
      </div>
    </div>`;
  }).join('') || '<div class="muted mono">暂无 AI 模型别名</div>';

  $('extMcpEditorBox').innerHTML = (s.external_mcp_servers || []).map((x, i) => {
    const hasTok = (STATE.extMcpSecretNames || []).includes(x.name) || Boolean(STATE.extMcpTokens[x.name]);
    return `
    <div class="list-item">
      <div class="row" style="margin-bottom:.35rem">
        <span class="pill ${hasTok?'ok':'warn'}">${hasTok?'已配置':'未配置'}</span>
        <input value="${esc(x.name)}" onchange="STATE.config.external_mcp_servers[${i}].name=this.value;renderVisualConfig();syncJsonFromVisual()" placeholder="name" style="width:8rem">
        <input value="${esc(x.url)}" onchange="STATE.config.external_mcp_servers[${i}].url=this.value;syncJsonFromVisual()" placeholder="https://.../mcp" style="flex:1">
        <button class="btn-err" onclick="STATE.config.external_mcp_servers.splice(${i},1);renderVisualConfig();syncJsonFromVisual()">删除</button>
      </div>
      <div class="row" style="margin-bottom:.35rem">
        <input value="${esc((x.allowed_tools||[]).join(','))}" onchange="const tools=csv(this.value);STATE.config.external_mcp_servers[${i}].allowed_tools=tools;if(Array.isArray(STATE.config.external_mcp_servers[${i}].read_tools)){const kept=STATE.config.external_mcp_servers[${i}].read_tools.filter(t=>tools.includes(t));STATE.config.external_mcp_servers[${i}].read_tools=kept.length?kept:null;}syncJsonFromVisual()" placeholder="allowed_tools (逗号)" style="flex:1">
        <input value="${esc((x.read_tools||[]).join(','))}" onchange="const r=csv(this.value);STATE.config.external_mcp_servers[${i}].read_tools=r.length?r:null;syncJsonFromVisual()" placeholder="read_tools (逗号, 留空自动)" style="flex:1">
        <input value="${esc((x.write_tools||[]).join(','))}" onchange="STATE.config.external_mcp_servers[${i}].write_tools=csv(this.value);syncJsonFromVisual()" placeholder="write_tools (逗号)" style="flex:1">
      </div>
      <div class="row">
        <input type="password" value="${esc(STATE.extMcpTokens[x.name]||'')}" onchange="STATE.extMcpTokens[STATE.config.external_mcp_servers[${i}].name]=this.value.trim();renderVisualConfig()" placeholder="token (留空保持不变，直接填密钥无需改 .env)" style="flex:1;min-width:12rem">
        <input value="${esc(x.token_env||'')}" onchange="STATE.config.external_mcp_servers[${i}].token_env=this.value||null;syncJsonFromVisual()" placeholder="token_env (如 EXTERNAL_MCP_TOKEN)" style="flex:1;min-width:10rem">
      </div>
    </div>`;
  }).join('') || '<div class="muted mono">暂无外部 MCP 服务</div>';

  $('inboundWhEditorBox').innerHTML = (s.inbound_webhooks || []).map((w, i) => `
    <div class="list-item">
      <div class="row" style="margin-bottom:.35rem">
        <input value="${esc(w.name)}" onchange="STATE.config.inbound_webhooks[${i}].name=this.value;syncJsonFromVisual()" placeholder="name" style="width:8rem">
        <input value="${esc(w.source)}" onchange="STATE.config.inbound_webhooks[${i}].source=this.value;syncJsonFromVisual()" placeholder="source" style="flex:1">
        <input type="number" min="1" value="${w.max_skew_seconds??300}" onchange="STATE.config.inbound_webhooks[${i}].max_skew_seconds=Number(this.value);syncJsonFromVisual()" placeholder="skew(s)" style="width:5.5rem">
        <button class="btn-err" onclick="STATE.config.inbound_webhooks.splice(${i},1);renderVisualConfig();syncJsonFromVisual()">删除</button>
      </div>
      <div class="row">
        <input value="${esc(w.secret_env||'')}" onchange="STATE.config.inbound_webhooks[${i}].secret_env=this.value;syncJsonFromVisual()" placeholder="secret_env (如 UPTIME_WEBHOOK_SECRET)" style="flex:1">
      </div>
    </div>`).join('') || '<div class="muted mono">暂无入站 Webhook</div>';

  $('dataRulesBox').innerHTML = (s.data_rules || []).map((r, i) => `
    <div class="list-item">
      <div class="row" style="justify-content:space-between;margin-bottom:.35rem">
        <input value="${esc(r.name)}" onchange="STATE.config.data_rules[${i}].name=this.value;syncJsonFromVisual()" placeholder="规则名" style="width:10rem">
        <select onchange="STATE.config.data_rules[${i}].action=this.value;syncJsonFromVisual()">
          <option ${r.action==='retain'?'selected':''}>retain</option>
          <option ${r.action==='drop'?'selected':''}>drop</option>
          <option ${r.action==='tag'?'selected':''}>tag</option>
        </select>
        <button class="btn-err" onclick="STATE.config.data_rules.splice(${i},1);renderVisualConfig();syncJsonFromVisual()">删除</button>
      </div>
      <div class="row">
        <input value="${esc((r.sources||['*']).join(','))}" onchange="STATE.config.data_rules[${i}].sources=csv(this.value);syncJsonFromVisual()" placeholder="sources (逗号)" style="flex:1">
        <input value="${esc((r.event_types||['*']).join(','))}" onchange="STATE.config.data_rules[${i}].event_types=csv(this.value);syncJsonFromVisual()" placeholder="event_types" style="flex:1">
        <input value="${esc((r.levels||['*']).join(','))}" onchange="STATE.config.data_rules[${i}].levels=csv(this.value);syncJsonFromVisual()" placeholder="levels" style="width:7rem">
      </div>
    </div>`).join('') || '<div class="muted mono">暂无 DataRule</div>';

  $('forwardRulesBox').innerHTML = (s.forward_rules || []).map((r, i) => `
    <div class="list-item">
      <div class="row" style="justify-content:space-between;margin-bottom:.35rem">
        <input value="${esc(r.name)}" onchange="STATE.config.forward_rules[${i}].name=this.value;syncJsonFromVisual()" placeholder="规则名" style="width:9rem">
        <select onchange="STATE.config.forward_rules[${i}].target_type=this.value;syncJsonFromVisual()">
          <option ${r.target_type==='telegram'?'selected':''}>telegram</option>
          <option ${r.target_type==='webhook'?'selected':''}>webhook</option>
        </select>
        <input value="${esc(r.target_name)}" onchange="STATE.config.forward_rules[${i}].target_name=this.value;syncJsonFromVisual()" placeholder="目标名" style="flex:1">
        <button class="btn-err" onclick="STATE.config.forward_rules.splice(${i},1);renderVisualConfig();syncJsonFromVisual()">删除</button>
      </div>
      <div class="row">
        <input value="${esc((r.sources||['*']).join(','))}" onchange="STATE.config.forward_rules[${i}].sources=csv(this.value);syncJsonFromVisual()" placeholder="sources" style="flex:1">
        <input value="${esc((r.levels||['*']).join(','))}" onchange="STATE.config.forward_rules[${i}].levels=csv(this.value);syncJsonFromVisual()" placeholder="levels" style="width:8rem">
        <select onchange="STATE.config.forward_rules[${i}].mode=this.value;syncJsonFromVisual()">
          <option ${r.mode==='instant'?'selected':''}>instant</option>
          <option ${r.mode==='digest'?'selected':''}>digest</option>
        </select>
      </div>
    </div>`).join('') || '<div class="muted mono">暂无 ForwardRule</div>';
}

function csv(v) { return v.split(',').map(s => s.trim()).filter(Boolean); }
function syncJsonFromVisual() {
  if (!STATE.config) return;
  STATE.config.timezone = $('cfgTz').value.trim() || 'Asia/Shanghai';
  STATE.config.retention_days = Number($('cfgRet').value);
  STATE.config.max_event_hops = Number($('cfgHops').value);
  STATE.config.prune_interval_seconds = Number($('cfgPrune').value);
  STATE.config.retry_policy = {
    max_attempts: Number($('cfgRetryMax').value),
    base_delay_seconds: Number($('cfgRetryBase').value),
    max_delay_seconds: Number($('cfgRetryMaxDelay').value),
    backoff_factor: Number($('cfgRetryFactor').value),
  };
  $('runtimeConfig').value = JSON.stringify(STATE.config, null, 2);
}
['cfgTz','cfgRet','cfgHops','cfgPrune','cfgRetryMax','cfgRetryBase','cfgRetryMaxDelay','cfgRetryFactor'].forEach(id => $(id).addEventListener('change', syncJsonFromVisual));

function addWebhookTarget() {
  STATE.config.webhook_targets.push({ name: 'hook-' + (STATE.config.webhook_targets.length+1), url: 'https://example.invalid/webhook', trusted_hosts: [], max_privacy_level: 'personal' });
  renderVisualConfig(); syncJsonFromVisual();
}
function addTelegramBot() {
  STATE.config.telegram_bots.push({ alias: 'bot-' + (STATE.config.telegram_bots.length+1), token_env: 'TELEGRAM_BOT_TOKEN_OPS', chat_id: '', topic_id: null, max_privacy_level: 'personal' });
  renderVisualConfig(); syncJsonFromVisual();
}
function addAiModel() {
  STATE.config.ai_models.push({ alias: 'model-' + (STATE.config.ai_models.length+1), base_url: 'https://api.openai.com/v1', model: 'gpt-4o-mini', api_key_env: null, locality: 'cloud', allowed_privacy_levels: ['public','internal','personal'], allowed_apps: ['*'], allowed_sources: ['*'], max_concurrency: 4 });
  renderVisualConfig(); syncJsonFromVisual();
}
function addExtMcp() {
  STATE.config.external_mcp_servers.push({ name: 'nowledge-mem', url: 'https://nowmem.taiche.eu.org/mcp', token_env: 'NOWLEDGE_MEM_TOKEN', allowed_tools: ['memory_search','memory_neighbors','thread_fetch_messages','read_working_memory','explore_graph'], write_tools: [] });
  renderVisualConfig(); syncJsonFromVisual();
}
function addInboundWh() {
  STATE.config.inbound_webhooks.push({ name: 'in-' + (STATE.config.inbound_webhooks.length+1), source: 'custom-webhook', secret_env: 'INBOUND_WEBHOOK_SECRET', field_paths: {}, defaults: {}, max_skew_seconds: 300 });
  renderVisualConfig(); syncJsonFromVisual();
}
function addDataRule() {
  STATE.config.data_rules.push({ name: 'rule-' + (STATE.config.data_rules.length+1), sources: ['*'], event_types: ['*'], levels: ['*'], action: 'tag', tags: ['review'], cooldown_seconds: 0 });
  renderVisualConfig(); syncJsonFromVisual();
}
function addForwardRule() {
  STATE.config.forward_rules.push({ name: 'fwd-' + (STATE.config.forward_rules.length+1), sources: ['*'], event_types: ['*'], levels: ['warn','error','critical'], target_type: 'telegram', target_name: 'ops-bot', mode: 'instant', digest_window_seconds: 3600 });
  renderVisualConfig(); syncJsonFromVisual();
}
function toggleConfigMode() {
  const isJson = $('cfgJsonBox').classList.toggle('hidden');
  $('cfgVisual').classList.toggle('hidden', !isJson);
  $('cfgModeBtn').textContent = isJson ? '切换 JSON 模式' : '切换可视化模式';
  if (!isJson) syncJsonFromVisual();
  else { try { STATE.config = JSON.parse($('runtimeConfig').value); renderVisualConfig(); } catch(e) { toast('JSON 解析失败', true); } }
}

async function loadConfig() {
  try {
    const d = await api('/v1/admin/config');
    STATE.config = d.settings;
    STATE.aiSecretAliases = d.ai_model_secret_aliases || [];
    STATE.nowledgeHasToken = Boolean(d.nowledge_mem_has_token);
    STATE.extMcpSecretNames = d.external_mcp_secret_names || [];
    STATE.botSecretAliases = d.telegram_bot_secret_aliases || [];
    $('runtimeConfig').value = JSON.stringify(d.settings, null, 2);
    renderVisualConfig();
    $('configHistory').textContent = JSON.stringify(d.history, null, 2);
    const sel = $('configRevision'); sel.replaceChildren();
    for (const x of d.history || []) {
      const o = document.createElement('option');
      o.value = x.revision_id;
      o.textContent = '#' + x.revision_id + ' ' + x.action + ' (' + x.actor + ') ' + x.created_at;
      sel.append(o);
    }
  } catch (e) { $('configHistory').textContent = e.message; }
}

async function saveConfig() {
  try {
    if ($('cfgJsonBox').classList.contains('hidden')) syncJsonFromVisual();
    const val = JSON.parse($('runtimeConfig').value);
    for (const m of val.ai_models || []) {
      const k = STATE.aiApiKeys[m.alias];
      if (k) m.api_key = k;
    }
    if (STATE.nowledgeToken && val.nowledge_mem) {
      val.nowledge_mem.token = STATE.nowledgeToken;
    }
    for (const x of val.external_mcp_servers || []) {
      const t = STATE.extMcpTokens[x.name];
      if (t) x.token = t;
    }
    for (const b of val.telegram_bots || []) {
      const t = STATE.botTokens[b.alias];
      if (t) b.token = t;
    }
    await api('/v1/admin/config', { method: 'PUT', body: JSON.stringify(val) });
    STATE.aiApiKeys = {};
    STATE.nowledgeToken = '';
    STATE.extMcpTokens = {};
    STATE.botTokens = {};
    await Promise.all([loadConfig(),connect()]); toast('配置已保存并热生效');
  } catch (e) { toast(e.message, true); }
}

async function viewConfigRevision() {
  const id = $('configRevision').value; if (!id) return;
  try {
    const d = await api('/v1/admin/config/revisions/' + encodeURIComponent(id));
    STATE.config = d.settings;
    $('runtimeConfig').value = JSON.stringify(d.settings, null, 2);
    renderVisualConfig();
    toast('已载入版本 #' + id + ' 到编辑器（未保存）');
  } catch (e) { toast(e.message, true); }
}

async function rollbackConfig() {
  const id = $('configRevision').value; if (!id) return;
  try { await api('/v1/admin/config/rollback/' + encodeURIComponent(id), { method: 'POST' }); await loadConfig(); toast('已回滚至版本 #' + id); }
  catch (e) { toast(e.message, true); }
}

async function preview() {
  try {
    const p = { source: $('pvSource').value, source_event_id: 'admin-preview', event_type: $('pvType').value, occurred_at: new Date().toISOString(), summary: $('pvSummary').value, level: $('pvLevel').value };
    $('previewOut').textContent = JSON.stringify(await api('/v1/admin/rules/preview', { method: 'POST', body: JSON.stringify(p) }), null, 2);
  } catch (e) { $('previewOut').textContent = e.message; }
}

/* Schedules & Deliveries & Ops */
async function loadJobs() {
  try {
    const d = await api('/v1/admin/schedules');
    $('jobsBox').innerHTML = `<table><thead><tr><th>名称</th><th>动作</th><th>周期</th><th>状态</th><th>操作</th></tr></thead><tbody>` +
      (d.items || []).map(j => `<tr>
        <td><b>${esc(j.name)}</b></td><td>${esc(j.action)}</td><td>${j.interval_seconds || j.run_at}</td>
        <td><span class="pill ${j.enabled?'ok':'warn'}">${j.enabled?'启用':'暂停'}</span></td>
        <td class="row">
          <button onclick="patchJob('${esc(j.name)}', ${!j.enabled})">${j.enabled?'暂停':'启用'}</button>
          <button class="btn-primary" onclick="runJobNow('${esc(j.name)}')">立即执行</button>
          <button class="btn-err" onclick="delJob('${esc(j.name)}')">删除</button>
        </td></tr>`).join('') + `</tbody></table>`;
  } catch (e) { $('jobsBox').textContent = e.message; }
}

async function saveJob() {
  try {
    const name = $('jobName').value.trim(), seconds = Number($('jobSec').value), action = $('jobAction').value;
    await api('/v1/admin/schedules/' + encodeURIComponent(name), { method: 'PUT', body: JSON.stringify({ name, kind: 'interval', action, interval_seconds: seconds, enabled: true }) });
    await loadJobs(); toast('定时任务已保存');
  } catch (e) { toast(e.message, true); }
}
async function patchJob(name, enabled) {
  try { await api('/v1/admin/schedules/' + encodeURIComponent(name), { method: 'PATCH', body: JSON.stringify({ enabled }) }); await loadJobs(); toast('已更新任务状态'); }
  catch (e) { toast(e.message, true); }
}
async function runJobNow(name) {
  try { const r = await api('/v1/admin/schedules/' + encodeURIComponent(name) + '/run', { method: 'POST' }); toast(name + ' 执行完成'); $('opsResult').textContent = JSON.stringify(r, null, 2); }
  catch (e) { toast(e.message, true); }
}
async function delJob(name) {
  try { await api('/v1/admin/schedules/' + encodeURIComponent(name), { method: 'DELETE' }); await loadJobs(); toast('已删除任务 ' + name); }
  catch (e) { toast(e.message, true); }
}

async function loadOps() {
  try {
    const d = await api('/v1/operations?status=pending_verification');
    const items = d.items || [];
    $('opsBox').innerHTML = items.map(op => `
      <div class="list-item">
        <pre>${esc(JSON.stringify(op, null, 2))}</pre>
        <div class="row" style="margin-top:.45rem">
          <button class="btn-ok" onclick="resolveOp('${esc(op.operation_id)}','confirmed_succeeded')">确认已成功</button>
          <button class="btn-warn" onclick="resolveOp('${esc(op.operation_id)}','confirmed_not_executed')">确认未执行并生成重试 ID</button>
        </div>
      </div>`).join('') || '<div class="muted mono">暂无待核查操作</div>';
  } catch (e) { $('opsBox').textContent = e.message; }
}
async function resolveOp(id, decision) {
  const evidence = prompt('填写核查依据'); if (!evidence) return;
  try { await api('/v1/admin/operations/' + encodeURIComponent(id) + '/resolve', { method: 'POST', body: JSON.stringify({ decision, evidence }) }); await loadOps(); toast('操作已核查关闭'); }
  catch (e) { toast(e.message, true); }
}

async function loadDeliveries() {
  try {
    const st = $('dlvStatus').value;
    const d = await api('/v1/deliveries?limit=50' + (st ? '&status=' + encodeURIComponent(st) : ''));
    $('dlvBox').innerHTML = `<table><thead><tr><th>ID</th><th>目标</th><th>状态</th><th>尝试</th><th>错误</th><th>操作</th></tr></thead><tbody>` +
      (d.items || []).map(x => `<tr>
        <td>#${x.id}</td><td>${esc(x.target_type)}/${esc(x.target_name)}</td>
        <td><span class="pill ${x.status==='sent'?'ok':x.status==='failed'?'err':'warn'}">${esc(x.status)}</span></td>
        <td>${x.attempts}</td><td class="muted">${esc(x.last_error||'')}</td>
        <td>${x.status==='failed'?`<button onclick="retryOne(${x.id})">重试</button>`:''}</td>
      </tr>`).join('') + `</tbody></table>`;
  } catch (e) { $('dlvBox').textContent = e.message; }
}
async function retryOne(id) {
  try { await api('/v1/deliveries/' + id + '/retry', { method: 'POST' }); await loadDeliveries(); toast('已重入队 #' + id); }
  catch (e) { toast(e.message, true); }
}
async function retryFailed() {
  try { const r = await api('/v1/admin/deliveries/retry-failed', { method: 'POST', body: '{}' }); await loadDeliveries(); toast('批量重试 ' + r.count + ' 条'); }
  catch (e) { toast(e.message, true); }
}

/* AI & MCP */
function renderGatewayStatic() {
  const o = STATE.overview; if (!o) return;
  $('aiModelsBox').innerHTML = (o.ai_models || []).map(m => `
    <div class="list-item">
      <div class="row" style="justify-content:space-between"><b>${esc(m.alias)} (${esc(m.model)})</b><span class="pill ${m.locality==='local'?'ok':'warn'}">${esc(m.locality)}</span></div>
      <div class="mono muted" style="font-size:11px;margin-top:.25rem">sources: ${esc(m.allowed_sources.join(','))} · privacy: ${esc(m.allowed_privacy_levels.join(','))} · concurrency: ${m.max_concurrency}</div>
    </div>`).join('') || '<div class="muted mono">未配置 AI 模型别名</div>';

  $('mcpServersBox').innerHTML = (o.external_mcp_servers || []).map(s => `
    <div class="list-item">
      <div class="row" style="justify-content:space-between">
        <div><b class="mono">${esc(s.name)}</b> <span class="muted mono">read:[${esc(s.read_tools.join(','))}] write:[${esc(s.write_tools.join(','))}]</span></div>
        <button onclick="discoverMcpTools('${esc(s.name)}', true)">刷新工具列表</button>
      </div>
      <div id="mcpTools_${esc(s.name)}" class="mono muted" style="font-size:11px;margin-top:.3rem"></div>
    </div>
  `).join('') || '<div class="muted mono">未配置外部 MCP 服务</div>';
}
async function discoverMcpTools(name, refresh) {
  const box = $('mcpTools_' + name);
  if (box) box.textContent = '加载中...';
  try {
    const d = await api('/v1/admin/external-mcp/' + encodeURIComponent(name) + '/tools?refresh=' + (refresh ? 'true' : 'false'));
    const items = d.items || [];
    if (box) box.innerHTML = items.length
      ? items.map(t => `<span class="pill ${t.mode==='read'?'ok':(t.mode==='write'?'warn':'')}" title="${esc(t.description)}">${esc(t.name)} (${esc(t.mode)})</span>`).join(' ')
      : '未发现工具';
  } catch (e) {
    if (box) box.textContent = e.message;
  }
}
async function loadAiUsage() {
  try { $('aiUsageBox').textContent = JSON.stringify(await api('/v1/ai/usage'), null, 2); }
  catch (e) { $('aiUsageBox').textContent = e.message; }
}
async function loadMcpAudit() {
  try {
    const d = await api('/v1/admin/audit/external-mcp');
    $('mcpAuditBox').innerHTML = `<table><thead><tr><th>时间</th><th>调用方</th><th>服务/工具</th><th>状态</th></tr></thead><tbody>` +
      (d.items || []).map(x => `<tr><td>${esc(x.created_at||'')}</td><td>${esc(x.actor)}</td><td>${esc(x.server_name)}/${esc(x.tool_name)}</td><td>${esc(x.status)}</td></tr>`).join('') + `</tbody></table>`;
  } catch (e) { $('mcpAuditBox').textContent = e.message; }
}

/* Ops & Backup & Reports */
async function runBackup() {
  try {
    const p = $('backupPath').value.trim();
    const d = await api('/v1/admin/backup', { method: 'POST', body: JSON.stringify(p ? { target_path: p } : {}) });
    $('opsResult').textContent = JSON.stringify(d, null, 2); toast('在线备份成功');
  } catch (e) { toast(e.message, true); }
}
async function runPrune(dry) {
  try {
    const days = $('pruneDays').value ? Number($('pruneDays').value) : null;
    const d = await api('/v1/admin/retention/prune', { method: 'POST', body: JSON.stringify({ retention_days: days, dry_run: dry }) });
    $('opsResult').textContent = JSON.stringify(d, null, 2); toast(dry ? '清理预览完成' : '过期清理完成');
  } catch (e) { toast(e.message, true); }
}
const petActions = {
  enable: ['开启同步', '允许使用这份凭据的设备读取和合并已读、日记与计划名称？'],
  disable: ['关闭同步', '停止该账号的同步？已合并的数据和原有行情权限会保留。'],
  issue: ['生成专用 Token', '生成独立的小满 Token？持有者能查看持仓、交易记录和行情，并同步日记和已读。'],
  rotate: ['重置 Token', '旧 Token 将立即失效。所有电脑需换用新 Token，原账号数据保留。继续吗？'],
  revoke: ['停用 Token', '所有使用此 Token 的小满将断开连接。已有记录保留，重新生成后可继续使用。确认停用？']
};
let petBusy=false;
async function changePetAccess(account,action){
  if(petBusy||!confirm(account.name+'\n'+petActions[action][1]))return;
  petBusy=true;
  $('petAccounts').querySelectorAll('button').forEach(b=>b.disabled=true);
  try{
    const result=await api('/v1/admin/pet-access',{method:'POST',
      body:JSON.stringify({name:account.name,revision:account.revision,action})});
    if(!signedIn())return;
    if(result.token){
      $('petToken').value=result.token;
      $('petCopy').textContent='复制 Token';
      $('petSecret').showModal();
    }else toast('小满权限已更新');
  }catch(e){
    toast(e.message.startsWith('409 ')?'凭据状态已变化，请核对后重试':'操作未确认，请刷新查看最新授权状态',true);
  }finally{
    petBusy=false;
    if(signedIn())try{await readStatus();}catch{toast('状态刷新失败，请稍后刷新',true);}
    $('petAccounts')?.querySelectorAll('button').forEach(b=>b.disabled=false);
  }
}
$('petSecret').onclose=()=>{$('petToken').value='';};
$('petCopy').onclick=async()=>{
  try{
    await navigator.clipboard.writeText($('petToken').value);
    $('petCopy').textContent='已复制';
  }catch{
    $('petToken').select();
    $('petCopy').textContent='请手动复制';
  }
};
function renderPetAccess(access){
  $('petHost').textContent=location.protocol==='https:'?location.origin:'中台的 HTTPS 域名';
  const box=$('petAccounts');
  box.replaceChildren();
  if(!access)return;
  function row(account,managed){
    const line=document.createElement('div');
    line.className='pet-account';
    const info=document.createElement('div');
    const origin={upgrade:'升级时自动授权',admin:'中台设置',config:'配置文件'}[account.origin];
    const note=managed?'独立账号，可读取行情、持仓与成交并同步数据，不能交易。':origin+(account.enabled?' · 沿用此凭据的原 Token':' · 仅调整多电脑同步权限');
    const status=account.enabled?'已启用':managed?'未启用':'未授权';
    info.innerHTML='<b>'+esc(managed?'小满专用 Token':account.name)+'</b><span class="pill '+(account.enabled?'ok':'warn')+'">'+status+'</span><small class="muted">'+note+'</small>';
    const actions=document.createElement('div');
    actions.className='row';
    for(const key of managed?(account.enabled?['rotate','revoke']:['issue']):[account.enabled?'disable':'enable']){
      const b=document.createElement('button');
      b.className=key==='revoke'?'btn-err':key==='enable'||key==='issue'?'btn-primary':'';
      b.textContent=petActions[key][0];
      b.disabled=petBusy;
      b.onclick=()=>changePetAccess(account,key);
      actions.append(b);
    }
    line.append(info,actions);
    box.append(line);
  }
  access.existing.forEach(c=>row(c,false));
  if(access.managed)row(access.managed,true);
  else box.append('配置文件已占用 xiaoman-console 名称，无法生成专用 Token。');
}
function renderCreds() {
  const access=STATE.overview?.pet_access;
  renderPetAccess(access);
  const creds = (STATE.overview?.credentials || []).map(c=>{
    const grant=access?.existing.find(g=>g.name===c.name);
    if(!grant)return c;
    const scopes=c.scopes.filter(s=>s!=='pet:sync');
    if(grant.enabled)scopes.push('pet:sync');
    return {...c,scopes};
  });
  $('credsBox').innerHTML = `<table><thead><tr><th>凭据名</th><th>Scopes</th><th>写来源</th><th>读来源</th></tr></thead><tbody>` +
    creds.map(c => `<tr><td><b>${esc(c.name)}</b></td><td>${esc(c.scopes.join(', '))}</td><td>${esc(c.allowed_write_sources.join(','))}</td><td>${esc(c.allowed_read_sources.join(','))}</td></tr>`).join('') + `</tbody></table>`;
}
async function loadWeeklyReport(useAi = false) {
  try {
    let url = '/v1/reports/weekly';
    if (useAi) {
      const alias = (STATE.config?.ai_models && STATE.config.ai_models[0]?.alias) || 'brief-default';
      url += '?use_ai=true&model_alias=' + encodeURIComponent(alias);
      $('weeklyBox').textContent = `正在调用 AI 深度复盘 (${alias})，请稍候...`;
    }
    const d = await api(url);
    const meta = {
      date_from: d.date_from, date_to: d.date_to, data_as_of: d.data_as_of,
      sources: d.sources, summary: d.summary, memories_status: d.memories_status
    };
    if (d.mcp_tool_calls !== undefined) {
      meta.mcp_tool_calls = Array.isArray(d.mcp_tool_calls) ? d.mcp_tool_calls.length : d.mcp_tool_calls;
    }
    if (d.ai_model_alias) meta.ai_model_alias = d.ai_model_alias;
    const mcpHeader = d.mcp_tool_calls !== undefined
      ? `[MCP 工具调用次数: ${meta.mcp_tool_calls}]\n`
      : '';
    $('weeklyBox').textContent = (d.draft ? d.draft + '\n\n--- 元数据 ---\n' : '') + mcpHeader + JSON.stringify(meta, null, 2);
  } catch (e) { $('weeklyBox').textContent = e.message; }
}

/* Command Palette */
function openCmd() { $('cmdModal').classList.remove('hidden'); $('cmdInput').value=''; filterCmds(); $('cmdInput').focus(); }
function closeCmd() { $('cmdModal').classList.add('hidden'); }
function filterCmds() {
  const q = $('cmdInput').value.toLowerCase();
  $('cmdList').innerHTML = CMDS.filter(c => c[0].toLowerCase().includes(q)).map((c, i) =>
    `<button style="width:100%;text-align:left;margin-bottom:4px" onclick="CMDS[${CMDS.indexOf(c)}][1]();closeCmd()">${esc(c[0])}</button>`
  ).join('');
}
function esc(v) { return String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
