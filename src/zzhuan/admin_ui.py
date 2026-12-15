"""Geeky Mission Control operator console served by the hub itself."""

ADMIN_HTML = r'''<!doctype html>
<html lang="zh-CN" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>zZhuan // Mission Control</title>
<style>
:root{
  --bg:#090d16;--sidebar:#0d1320;--card:#111827;--card2:#0b111d;--border:#1e293b;
  --fg:#e2e8f0;--muted:#94a3b8;--primary:#38bdf8;--primary-fg:#082f49;
  --success:#34d399;--warning:#fbbf24;--error:#f87171;--accent:#1e293b;
  --mono:ui-monospace,SFMono-Regular,Menlo,Monaco,Consolas,monospace;
  --sans:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;
}
html[data-theme="light"]{
  --bg:#f8fafc;--sidebar:#ffffff;--card:#ffffff;--card2:#f1f5f9;--border:#cbd5e1;
  --fg:#0f172a;--muted:#475569;--primary:#0284c7;--primary-fg:#ffffff;
  --success:#059669;--warning:#d97706;--error:#dc2626;--accent:#e2e8f0;
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:13px/1.5 var(--sans);
  background-image:radial-gradient(color-mix(in srgb,var(--border) 60%,transparent) 1px,transparent 1px);
  background-size:18px 18px;min-height:100vh;display:flex;flex-direction:column}
.mono{font-family:var(--mono);font-variant-numeric:tabular-nums}
.muted{color:var(--muted)}
.hidden{display:none!important}
.hud{position:sticky;top:0;z-index:30;background:color-mix(in srgb,var(--sidebar) 92%,transparent);
  backdrop-filter:blur(8px);border-bottom:1px solid var(--border);padding:.6rem 1rem;
  display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:.6rem}
.brand{display:flex;align-items:center;gap:.65rem;min-width:0}
.logo{width:32px;height:32px;border-radius:8px;border:1px solid color-mix(in srgb,var(--primary) 50%,transparent);
  background:color-mix(in srgb,var(--primary) 14%,transparent);color:var(--primary);
  display:flex;align-items:center;justify-content:center;font:700 12px var(--mono);flex-shrink:0}
.badge{display:inline-flex;align-items:center;gap:.35rem;padding:.15rem .5rem;border-radius:999px;
  font:11px var(--mono);border:1px solid var(--border);background:var(--card2)}
.dot{width:7px;height:7px;border-radius:50%;background:var(--muted)}
.dot.ok{background:var(--success);box-shadow:0 0 8px var(--success)}
.dot.warn{background:var(--warning)}
.nav{background:var(--card);border-bottom:1px solid var(--border);padding:.35rem 1rem;
  display:flex;gap:.35rem;overflow-x:auto;white-space:nowrap}
.tab-btn{border:1px solid transparent;background:transparent;color:var(--muted);padding:.4rem .75rem;
  border-radius:6px;cursor:pointer;font:12px var(--mono);transition:.15s}
.tab-btn:hover{background:var(--accent);color:var(--fg)}
.tab-btn.active{background:var(--primary);color:var(--primary-fg);font-weight:600}
main{flex:1;width:100%;max-width:1360px;margin:0 auto;padding:1rem;display:flex;flex-direction:column;gap:1rem}
.grid{display:grid;gap:.85rem}
.g4{grid-template-columns:repeat(auto-fit,minmax(200px,1fr))}
.g3{grid-template-columns:repeat(auto-fit,minmax(280px,1fr))}
.g2{grid-template-columns:repeat(auto-fit,minmax(340px,1fr))}
.card{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:1rem;min-width:0;
  box-shadow:0 4px 20px color-mix(in srgb,#000 18%,transparent);transition:border-color .15s}
.card:hover{border-color:color-mix(in srgb,var(--border) 60%,var(--primary))}
.card-h{display:flex;align-items:center;justify-content:space-between;gap:.5rem;margin-bottom:.75rem;flex-wrap:wrap}
.card-title{font:600 13px var(--mono);margin:0;letter-spacing:.02em}
.kpi-val{font:700 26px var(--mono);margin:.25rem 0;letter-spacing:-.02em}
.field{display:flex;flex-direction:column;gap:3px;min-width:0}
.field>span{font:10px var(--mono);color:var(--muted);letter-spacing:.03em}
.row{display:flex;gap:.45rem;flex-wrap:wrap;align-items:center}
input,select,textarea{background:var(--card2);color:var(--fg);border:1px solid var(--border);
  border-radius:7px;padding:.42rem .6rem;font:12px var(--sans);min-width:0}
textarea{font-family:var(--mono);width:100%}
input:focus,select:focus,textarea:focus{outline:1px solid var(--primary);border-color:var(--primary)}
button,.btn{background:var(--card2);color:var(--fg);border:1px solid var(--border);border-radius:7px;
  padding:.42rem .75rem;font:12px var(--mono);cursor:pointer;transition:.15s}
button:hover{border-color:var(--primary)}
.btn-primary{background:var(--primary);color:var(--primary-fg);border-color:var(--primary);font-weight:600}
.btn-ok{background:color-mix(in srgb,var(--success) 16%,transparent);color:var(--success);border-color:color-mix(in srgb,var(--success) 40%,transparent)}
.btn-warn{background:color-mix(in srgb,var(--warning) 16%,transparent);color:var(--warning);border-color:color-mix(in srgb,var(--warning) 40%,transparent)}
.btn-err{background:color-mix(in srgb,var(--error) 16%,transparent);color:var(--error);border-color:color-mix(in srgb,var(--error) 40%,transparent)}
.list-item{background:var(--card2);border:1px solid var(--border);border-radius:8px;padding:.6rem .75rem;margin-bottom:.5rem}
.list-item.active{border-color:var(--primary)}
table{width:100%;border-collapse:collapse;font:12px var(--mono)}
th,td{text-align:left;padding:.48rem .5rem;border-bottom:1px solid var(--border);vertical-align:top}
th{color:var(--muted);font-weight:500}
.scroll-x{overflow-x:auto}
.scroll-y{max-height:420px;overflow-y:auto}
pre{margin:0;white-space:pre-wrap;overflow-wrap:anywhere;background:var(--card2);border:1px solid var(--border);
  border-radius:8px;padding:.65rem;font:12px/1.45 var(--mono)}
.pill{display:inline-block;padding:.1rem .45rem;border-radius:5px;font:11px var(--mono);background:var(--accent)}
.pill.ok{color:var(--success);background:color-mix(in srgb,var(--success) 14%,transparent)}
.pill.warn{color:var(--warning);background:color-mix(in srgb,var(--warning) 14%,transparent)}
.pill.err{color:var(--error);background:color-mix(in srgb,var(--error) 14%,transparent)}
@keyframes flowDash{to{stroke-dashoffset:-24}}
.flow-line{stroke-dasharray:6 6;animation:flowDash 1.1s linear infinite}
.modal-bg{position:fixed;inset:0;z-index:50;background:rgba(0,0,0,.55);backdrop-filter:blur(4px);
  display:flex;align-items:flex-start;justify-content:center;padding:5rem 1rem}
.modal{width:100%;max-width:520px;background:var(--card);border:1px solid var(--primary);border-radius:12px;overflow:hidden}
.toast{position:fixed;bottom:1rem;right:1rem;z-index:60;background:var(--card);border:1px solid var(--primary);
  border-radius:8px;padding:.55rem .85rem;font:12px var(--mono);box-shadow:0 10px 30px rgba(0,0,0,.35)}
</style>
</head>
<body>
<!-- Single-Token Auth Gate -->
<div id="authGate" style="min-height:100vh;display:flex;align-items:center;justify-content:center;padding:1rem">
  <div class="card" style="width:100%;max-width:420px;padding:1.5rem">
    <div class="row" style="margin-bottom:1rem">
      <div class="logo">zZ_</div>
      <div>
        <div class="mono" style="font-weight:700;font-size:15px">zZhuan // MISSION CONTROL</div>
        <div class="mono muted" style="font-size:11px">输入管理员 Token 解锁控制面（仅当前会话内存保存）</div>
      </div>
    </div>
    <input id="gateToken" type="password" placeholder="管理员 Bearer Token" style="width:100%;padding:.6rem .75rem;margin-bottom:.75rem" onkeydown="if(event.key==='Enter')loginFromGate()">
    <button id="gateBtn" class="btn-primary" style="width:100%;padding:.6rem" onclick="loginFromGate()">验证并进入</button>
    <div id="gateErr" class="mono" style="color:var(--error);font-size:12px;margin-top:.6rem"></div>
  </div>
</div>

<div id="appShell" class="hidden" style="min-height:100vh;display:flex;flex-direction:column">
<header class="hud">
  <div class="brand">
    <div class="logo">zZ_</div>
    <div>
      <div class="row" style="gap:.5rem">
        <span class="mono" style="font-weight:700;font-size:14px">zZhuan // MISSION CONTROL</span>
        <span class="badge"><span id="connDot" class="dot"></span><span id="connText">DISCONNECTED</span></span>
      </div>
      <div id="metaLine" class="mono muted" style="font-size:11px">管理员令牌仅保存在当前浏览器内存会话中 · 按 Ctrl+K 唤起命令面板</div>
    </div>
  </div>
  <div class="row">
    <input id="token" type="hidden">
    <button class="btn-primary" onclick="connect()">刷新</button>
    <button onclick="openCmd()">⌘K 命令</button>
    <button onclick="toggleTheme()">明/暗</button>
    <button class="btn-err" onclick="lockApp()">锁定</button>
  </div>
</header>

<nav class="nav" id="mainNav">
  <button class="tab-btn active" data-tab="overview">[1] 态势与拓扑</button>
  <button class="tab-btn" data-tab="events">[2] 实时事件与快照</button>
  <button class="tab-btn" data-tab="rules">[3] 可视化规则与版本</button>
  <button class="tab-btn" data-tab="delivery">[4] 投递与调度 <span id="navOpsBadge" class="pill warn hidden">0</span></button>
  <button class="tab-btn" data-tab="gateway">[5] AI &amp; MCP 网关</button>
  <button class="tab-btn" data-tab="ops">[6] 运维与周报</button>
</nav>

<main>
  <!-- TAB 1: OVERVIEW -->
  <section id="tab-overview" class="tab-panel">
    <div class="grid g4">
      <div class="card"><div class="mono muted">EVENTS TOTAL</div><div id="kpiEvents" class="kpi-val">-</div><div id="kpiTz" class="muted mono">tz: -</div></div>
      <div class="card"><div class="mono muted">DELIVERIES</div><div id="kpiDeliveries" class="kpi-val">-</div><div id="kpiDelSub" class="muted mono">pending / failed</div></div>
      <div class="card"><div class="mono muted">PENDING VERIFY</div><div id="kpiOps" class="kpi-val">-</div><div class="muted mono">超时外部写入待核查</div></div>
      <div class="card"><div class="mono muted">SOURCES &amp; WORKERS</div><div id="kpiSources" class="kpi-val">-</div><div id="kpiWorkers" class="muted mono">workers: -</div></div>
    </div>

    <div class="grid g3" style="margin-top:.85rem">
      <div class="card" style="grid-column:span 2">
        <div class="card-h">
          <h2 class="card-title">LIVE DATAFLOW TOPOLOGY // 实时数据流拓扑</h2>
          <div class="row">
            <button onclick="runSync('stock-web')">同步 stock-web</button>
            <button onclick="runSync('helloman')">同步 helloman</button>
            <button onclick="runSync('nowledge-mem')">同步 nowledge-mem</button>
            <button class="btn-primary" onclick="processDeliveries()">处理到期投递</button>
          </div>
        </div>
        <div class="scroll-x" id="topologyBox"><div class="muted mono">请先输入管理员 Token 并连接...</div></div>
      </div>
      <div class="card">
        <div class="card-h"><h2 class="card-title">NODE INSPECTOR // 节点详情</h2><span id="nodeTag" class="pill">core</span></div>
        <div id="nodeInspector" class="mono muted">点击拓扑节点查看实时状态与配置边界</div>
      </div>
    </div>

    <div class="card" style="margin-top:.85rem">
      <div class="card-h">
        <h2 class="card-title">EVENT VOLUME // 24H 吞吐分布</h2>
        <button onclick="loadVolume()">刷新图表</button>
      </div>
      <div id="volumeBox" class="scroll-x mono muted">连接后加载（需 events:read 权限）</div>
    </div>
  </section>

  <!-- TAB 2: EVENTS & SNAPSHOTS -->
  <section id="tab-events" class="tab-panel hidden">
    <div class="card">
      <div class="row">
        <input id="evQuery" placeholder="FTS5 trigram 检索 (>=3 字符) 或留空按列表查询" style="flex:1;min-width:14rem" onkeydown="if(event.key==='Enter')loadEvents()">
        <input id="evSource" placeholder="来源 (如 stock-web)" style="width:9rem">
        <select id="evLevel"><option value="">全部级别</option><option>critical</option><option>error</option><option>warn</option><option>info</option></select>
        <button class="btn-primary" onclick="loadEvents()">查询事件</button>
        <button id="liveTailBtn" onclick="toggleLiveTail()">LIVE TAIL: OFF</button>
        <button onclick="loadSnapshots()">加载快照</button>
      </div>
    </div>
    <div class="grid g2" style="margin-top:.85rem">
      <div class="card">
        <div class="card-h"><h2 class="card-title">EVENT STREAM</h2><span id="evCount" class="mono muted">0</span></div>
        <div id="evList" class="scroll-y"><div class="muted mono">暂无数据</div></div>
      </div>
      <div class="card">
        <div class="card-h"><h2 class="card-title">DETAIL &amp; SNAPSHOTS</h2></div>
        <pre id="evDetail">选择左侧事件或点击“加载快照”查看详情</pre>
      </div>
    </div>
  </section>

  <!-- TAB 3: VISUAL RULES & CONFIG -->
  <section id="tab-rules" class="tab-panel hidden">
    <div class="grid g2">
      <div class="card">
        <div class="card-h">
          <h2 class="card-title">运行策略可视化配置</h2>
          <div class="row">
            <button onclick="toggleConfigMode()" id="cfgModeBtn">切换 JSON 模式</button>
            <button onclick="loadConfig()">读取当前</button>
            <button class="btn-primary" onclick="saveConfig()">保存为新版本</button>
          </div>
        </div>
        <div id="cfgVisual">
          <div class="row" style="margin-bottom:.75rem">
            <label class="mono muted">时区 <input id="cfgTz" style="width:9rem"></label>
            <label class="mono muted">默认保留(天) <input id="cfgRet" type="number" min="0" max="3650" style="width:5.5rem"></label>
            <label class="mono muted">最大跳数 <input id="cfgHops" type="number" min="1" max="8" style="width:4.5rem"></label>
            <label class="mono muted">清理周期(秒) <input id="cfgPrune" type="number" min="60" max="604800" style="width:6.5rem"></label>
          </div>
          <div class="row" style="margin-bottom:.75rem">
            <label class="mono muted">重试次数 <input id="cfgRetryMax" type="number" min="1" max="10" style="width:4.5rem"></label>
            <label class="mono muted">基础退避(s) <input id="cfgRetryBase" type="number" step="0.5" min="0" style="width:5rem"></label>
            <label class="mono muted">最大退避(s) <input id="cfgRetryMaxDelay" type="number" step="1" min="0" style="width:5rem"></label>
            <label class="mono muted">退避倍数 <input id="cfgRetryFactor" type="number" step="0.5" min="1" style="width:4.5rem"></label>
          </div>
          <div class="card-h"><span class="mono" style="font-weight:600">服务连接配置（密钥保留在环境变量中）</span></div>
          <div id="connEditorBox" style="margin-bottom:.85rem"></div>
          <div class="card-h"><span class="mono" style="font-weight:600">出站 Webhook 目标（同机内网需填 trusted_hosts）</span><button onclick="addWebhookTarget()">+ 新增 Webhook</button></div>
          <div id="webhookTargetsBox" style="margin-bottom:.85rem"></div>
          <div class="card-h"><span class="mono" style="font-weight:600">Telegram Bots</span><button onclick="addTelegramBot()">+ 新增 Bot</button></div>
          <div id="botsEditorBox" style="margin-bottom:.85rem"></div>
          <div class="card-h"><span class="mono" style="font-weight:600">AI 模型别名</span><button onclick="addAiModel()">+ 新增模型</button></div>
          <div id="modelsEditorBox" style="margin-bottom:.85rem"></div>
          <div class="card-h"><span class="mono" style="font-weight:600">外部 MCP 服务</span><button onclick="addExtMcp()">+ 新增 MCP</button></div>
          <div id="extMcpEditorBox" style="margin-bottom:.85rem"></div>
          <div class="card-h"><span class="mono" style="font-weight:600">入站 HMAC Webhook</span><button onclick="addInboundWh()">+ 新增入站</button></div>
          <div id="inboundWhEditorBox" style="margin-bottom:.85rem"></div>
          <div class="card-h"><span class="mono" style="font-weight:600">数据治理规则 (DataRules)</span><button onclick="addDataRule()">+ 新增治理规则</button></div>
          <div id="dataRulesBox"></div>
          <div class="card-h" style="margin-top:.85rem"><span class="mono" style="font-weight:600">转发路由规则 (ForwardRules)</span><button onclick="addForwardRule()">+ 新增转发规则</button></div>
          <div id="forwardRulesBox"></div>
        </div>
        <div id="cfgJsonBox" class="hidden">
          <textarea id="runtimeConfig" rows="18"></textarea>
        </div>
      </div>

      <div class="grid" style="align-content:start">
        <div class="card">
          <div class="card-h"><h2 class="card-title">规则预览 (Dry-Run Sandbox)</h2><button class="btn-primary" onclick="preview()">模拟测试</button></div>
          <p class="muted" style="margin-top:0">模拟事件只用于查看脱敏、过滤和路由结果，不会写入数据库。</p>
          <div class="row" style="margin-bottom:.5rem">
            <input id="pvSource" value="stock-web" placeholder="来源">
            <input id="pvType" value="price.alert" placeholder="事件类型">
            <select id="pvLevel"><option>info</option><option selected>warn</option><option>error</option><option>critical</option></select>
          </div>
          <input id="pvSummary" value="触发告警 联系 13800138000 Bearer sk-test123" style="width:100%;margin-bottom:.5rem" placeholder="摘要">
          <pre id="previewOut">等待模拟...</pre>
        </div>

        <div class="card">
          <div class="card-h"><h2 class="card-title">配置版本历史与回滚</h2></div>
          <div class="row" style="margin-bottom:.6rem">
            <select id="configRevision" style="flex:1"></select>
            <button onclick="viewConfigRevision()">载入到编辑器</button>
            <button class="btn-warn" onclick="rollbackConfig()">回滚到此版本</button>
          </div>
          <pre id="configHistory" class="scroll-y" style="max-height:180px">尚未读取</pre>
        </div>
      </div>
    </div>
  </section>

  <!-- TAB 4: DELIVERIES & SCHEDULES -->
  <section id="tab-delivery" class="tab-panel hidden">
    <div class="grid g2">
      <div class="card">
        <div class="card-h"><h2 class="card-title">待核查操作 (Pending Verification)</h2><button onclick="loadOps()">刷新</button></div>
        <div id="opsBox" class="scroll-y"><div class="muted mono">暂无待核查操作</div></div>
      </div>

      <div class="card">
        <div class="card-h">
          <h2 class="card-title">持久化定时任务</h2>
          <button onclick="loadJobs()">刷新</button>
        </div>
        <div class="row" style="margin-bottom:.75rem">
          <input id="jobName" placeholder="任务名称" style="width:8rem">
          <select id="jobAction">
            <option>process_deliveries</option><option>process_digests</option>
            <option>poll_stock</option><option>poll_helloman</option><option>poll_nowledge</option><option>ai_review</option>
          </select>
          <input id="jobSec" type="number" value="3600" min="15" style="width:5.5rem">
          <button class="btn-primary" onclick="saveJob()">保存循环任务</button>
        </div>
        <div id="jobsBox" class="scroll-x"></div>
      </div>
    </div>

    <div class="card" style="margin-top:.85rem">
      <div class="card-h">
        <h2 class="card-title">投递队列 (Deliveries)</h2>
        <div class="row">
          <select id="dlvStatus" onchange="loadDeliveries()"><option value="">全部状态</option><option>pending</option><option>failed</option><option>sent</option></select>
          <button onclick="loadDeliveries()">刷新</button>
          <button class="btn-warn" onclick="retryFailed()">批量重试所有失败</button>
        </div>
      </div>
      <div id="dlvBox" class="scroll-x scroll-y"></div>
    </div>
  </section>

  <!-- TAB 5: AI & MCP GATEWAY -->
  <section id="tab-gateway" class="tab-panel hidden">
    <div class="grid g2">
      <div class="card">
        <div class="card-h"><h2 class="card-title">AI 模型别名与用量统计</h2><button onclick="loadAiUsage()">刷新用量</button></div>
        <div id="aiModelsBox"></div>
        <pre id="aiUsageBox" style="margin-top:.75rem">连接后加载 AI 调用统计（需 ai:use 或 admin 权限）</pre>
      </div>
      <div class="card">
        <div class="card-h"><h2 class="card-title">外部 MCP 调用审计</h2><button onclick="loadMcpAudit()">刷新审计</button></div>
        <div id="mcpServersBox" style="margin-bottom:.75rem"></div>
        <div id="mcpAuditBox" class="scroll-x scroll-y"></div>
      </div>
    </div>
  </section>

  <!-- TAB 6: OPS & REPORTS -->
  <section id="tab-ops" class="tab-panel hidden">
    <div class="grid g2">
      <div class="card">
        <div class="card-h"><h2 class="card-title">SQLite WAL 在线备份与过期清理</h2></div>
        <div class="row" style="margin-bottom:.65rem">
          <input id="backupPath" placeholder="可选备份路径 (留空用默认 backup_dir)" style="flex:1">
          <button class="btn-primary" onclick="runBackup()">立即在线备份</button>
        </div>
        <div class="row" style="margin-bottom:.65rem">
          <input id="pruneDays" type="number" min="0" placeholder="保留天数 (留空用默认)" style="width:12rem">
          <button onclick="runPrune(true)">预览清理 (Dry-Run)</button>
          <button class="btn-err" onclick="runPrune(false)">执行清理</button>
        </div>
        <pre id="opsResult">操作结果将在此显示...</pre>
      </div>

      <div class="card">
        <div class="card-h">
          <h2 class="card-title">凭据权限矩阵 &amp; 周期复盘</h2>
          <div class="row">
            <button onclick="loadWeeklyReport(false)">生成本周复盘</button>
            <button class="btn-primary" onclick="loadWeeklyReport(true)">AI 深度复盘</button>
          </div>
        </div>
        <div id="credsBox" class="scroll-x" style="margin-bottom:.75rem"></div>
        <pre id="weeklyBox" class="scroll-y" style="max-height:240px">点击“生成本周复盘”调用 /v1/reports/weekly</pre>
      </div>
    </div>
  </section>
</main>
</div>

<!-- Command Palette -->
<div id="cmdModal" class="modal-bg hidden" onclick="if(event.target===this)closeCmd()">
  <div class="modal">
    <div class="row" style="padding:.65rem .85rem;border-bottom:1px solid var(--border)">
      <span class="mono" style="color:var(--primary)">&gt;_</span>
      <input id="cmdInput" placeholder="输入命令或页面名称..." style="flex:1;border:0;background:transparent" oninput="filterCmds()">
      <button onclick="closeCmd()">ESC</button>
    </div>
    <div id="cmdList" style="padding:.4rem;max-height:280px;overflow-y:auto"></div>
  </div>
</div>

<div id="toast" class="toast hidden"></div>

<script>
const $ = id => document.getElementById(id);
let STATE = { overview: null, health: null, config: null, aiSecretAliases: [], aiApiKeys: {}, nowledgeHasToken: false, nowledgeToken: '', extMcpSecretNames: [], extMcpTokens: {}, botSecretAliases: [], botTokens: {}, liveTimer: null, autoTimer: null, activeTab: 'overview', refreshBusy: false };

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

function switchTab(tab) {
  STATE.activeTab = tab;
  document.querySelectorAll('.tab-panel').forEach(p => p.classList.add('hidden'));
  $('tab-' + tab).classList.remove('hidden');
  document.querySelectorAll('#mainNav .tab-btn').forEach(b => b.classList.toggle('active', b.dataset.tab === tab));
  refreshActiveTab();
}
document.querySelectorAll('#mainNav .tab-btn').forEach(b => b.addEventListener('click', () => switchTab(b.dataset.tab)));

function authHeaders() {
  return { Authorization: 'Bearer ' + $('token').value.trim(), 'Content-Type': 'application/json' };
}

async function api(path, opts={}) {
  const r = await fetch(path, { ...opts, headers: { ...authHeaders(), ...(opts.headers || {}) } });
  const text = await r.text();
  if (!r.ok) throw new Error(r.status + ' ' + text);
  return text ? JSON.parse(text) : null;
}

async function loginFromGate() {
  const tk = $('gateToken').value.trim();
  if (!tk) { $('gateErr').textContent = '请输入管理员 Token'; return; }
  $('gateErr').textContent = '';
  $('gateBtn').textContent = '验证中...';
  $('token').value = tk;
  const ok = await connect();
  $('gateBtn').textContent = '验证并进入';
  if (ok) {
    $('authGate').classList.add('hidden');
    $('appShell').classList.remove('hidden');
  } else {
    $('token').value = '';
    $('gateErr').textContent = 'Token 无效或缺少 admin:manage 权限';
  }
}

function lockApp() {
  if (STATE.liveTimer) { clearInterval(STATE.liveTimer); STATE.liveTimer = null; }
  if (STATE.autoTimer) { clearInterval(STATE.autoTimer); STATE.autoTimer = null; }
  $('token').value = '';
  $('gateToken').value = '';
  $('gateErr').textContent = '';
  $('appShell').classList.add('hidden');
  $('authGate').classList.remove('hidden');
  $('gateToken').focus();
}

async function connect() {
  if (!$('token').value.trim()) { toast('请先输入管理员 Bearer Token', true); return false; }
  try {
    const [health, overview] = await Promise.all([api('/v1/admin/health'), api('/v1/admin/overview')]);
    STATE.health = health;
    STATE.overview = overview;
    $('connDot').className = 'dot ok';
    $('connText').textContent = 'ONLINE (' + overview.principal.name + ')';
    $('metaLine').textContent = 'scopes: ' + overview.principal.scopes.join(', ') + ' · workers: ' + (overview.enable_background_workers ? 'ON' : 'OFF');
    renderOverview();
    renderGatewayStatic();
    renderCreds();
    await Promise.allSettled([loadConfig(), loadJobs(), loadOps(), loadMcpAudit(), loadVolume(), loadEvents(), loadDeliveries()]);
    if (!STATE.autoTimer) STATE.autoTimer = setInterval(refreshActiveTab, 5000);
    toast('已连接并同步中台状态');
    return true;
  } catch (e) {
    $('connDot').className = 'dot warn';
    $('connText').textContent = 'ERROR';
    toast(e.message, true);
    return false;
  }
}

function renderOverview() {
  const h = STATE.health || {};
  const o = STATE.overview || {};
  $('kpiEvents').textContent = (h.events_total ?? 0).toLocaleString();
  $('kpiTz').textContent = 'tz: ' + (h.timezone || '-');
  $('kpiDeliveries').textContent = (h.pending_deliveries ?? 0) + ' / ' + (h.failed_deliveries ?? 0);
  $('kpiDelSub').textContent = 'pending / failed';
  const opsN = o.pending_operations_total ?? 0;
  $('kpiOps').textContent = opsN;
  $('navOpsBadge').textContent = opsN;
  $('navOpsBadge').classList.toggle('hidden', opsN === 0);
  $('kpiSources').textContent = (h.sources || []).length + ' cursors';
  $('kpiWorkers').textContent = 'workers: ' + (o.enable_background_workers ? 'RUNNING' : 'DISABLED');
  renderTopology();
  inspectNode('core');
}

function renderTopology() {
  const o = STATE.overview;
  if (!o) return;
  const sw = o.upstreams.stock_web, hm = o.upstreams.helloman, nm = o.upstreams.nowledge_mem;
  const bots = (o.targets.telegram_bots || []).length;
  const whs = (o.targets.webhook_targets || []).length;
  const models = (o.ai_models || []).length;
  const mcps = (o.external_mcp_servers || []).length;
  $('topologyBox').innerHTML = `
  <svg viewBox="0 0 720 250" style="width:100%;min-width:580px;height:240px">
    <path d="M 170 46 C 240 46,240 125,300 125" fill="none" stroke="${sw.enabled ? 'var(--success)' : 'var(--muted)'}" stroke-width="2" class="flow-line"/>
    <path d="M 170 125 L 300 125" fill="none" stroke="${hm.enabled ? 'var(--success)' : 'var(--muted)'}" stroke-width="2" class="flow-line"/>
    <path d="M 170 204 C 240 204,240 125,300 125" fill="none" stroke="var(--primary)" stroke-width="2" class="flow-line"/>
    <path d="M 430 125 C 490 125,490 46,550 46" fill="none" stroke="var(--primary)" stroke-width="2" class="flow-line"/>
    <path d="M 430 125 L 550 125" fill="none" stroke="var(--warning)" stroke-width="2" class="flow-line"/>
    <path d="M 430 125 C 490 125,490 204,550 204" fill="none" stroke="var(--success)" stroke-width="2" class="flow-line"/>

    <g style="cursor:pointer" onclick="inspectNode('stock-web')">
      <rect x="15" y="18" width="155" height="54" rx="9" fill="var(--card2)" stroke="var(--border)" stroke-width="1.5"/>
      <text x="28" y="40" font-size="12" font-weight="700" fill="var(--fg)" font-family="monospace">stock-web</text>
      <text x="28" y="58" font-size="11" fill="var(--muted)" font-family="monospace">${sw.enabled ? 'ENABLED · ' + sw.interval_seconds + 's' : 'DISABLED'}</text>
    </g>
    <g style="cursor:pointer" onclick="inspectNode('helloman')">
      <rect x="15" y="98" width="155" height="54" rx="9" fill="var(--card2)" stroke="var(--border)" stroke-width="1.5"/>
      <text x="28" y="120" font-size="12" font-weight="700" fill="var(--fg)" font-family="monospace">helloman</text>
      <text x="28" y="138" font-size="11" fill="var(--muted)" font-family="monospace">${hm.enabled ? 'ENABLED · ' + hm.interval_seconds + 's' : 'DISABLED'}</text>
    </g>
    <g style="cursor:pointer" onclick="inspectNode('inbound')">
      <rect x="15" y="178" width="155" height="54" rx="9" fill="var(--card2)" stroke="var(--border)" stroke-width="1.5"/>
      <text x="28" y="200" font-size="12" font-weight="700" fill="var(--fg)" font-family="monospace">HMAC Webhooks</text>
      <text x="28" y="218" font-size="11" fill="var(--muted)" font-family="monospace">${o.inbound_webhooks.length} 个入站入口</text>
    </g>

    <g style="cursor:pointer" onclick="inspectNode('core')">
      <rect x="300" y="75" width="130" height="100" rx="12" fill="var(--primary)" fill-opacity=".12" stroke="var(--primary)" stroke-width="2"/>
      <text x="365" y="110" text-anchor="middle" font-size="13" font-weight="700" fill="var(--fg)" font-family="monospace">zZhuan Core</text>
      <text x="365" y="130" text-anchor="middle" font-size="11" fill="var(--muted)" font-family="monospace">脱敏 · 规则 · FTS5</text>
      <text x="365" y="150" text-anchor="middle" font-size="11" fill="var(--primary)" font-family="monospace">${(STATE.health?.events_total ?? 0)} events</text>
    </g>

    <g style="cursor:pointer" onclick="inspectNode('targets')">
      <rect x="550" y="18" width="155" height="54" rx="9" fill="var(--card2)" stroke="var(--border)" stroke-width="1.5"/>
      <text x="563" y="40" font-size="12" font-weight="700" fill="var(--fg)" font-family="monospace">通知与转发目标</text>
      <text x="563" y="58" font-size="11" fill="var(--muted)" font-family="monospace">${bots} Bots · ${whs} Webhooks</text>
    </g>
    <g style="cursor:pointer" onclick="inspectNode('ai')">
      <rect x="550" y="98" width="155" height="54" rx="9" fill="var(--card2)" stroke="var(--border)" stroke-width="1.5"/>
      <text x="563" y="120" font-size="12" font-weight="700" fill="var(--fg)" font-family="monospace">AI Gateway</text>
      <text x="563" y="138" font-size="11" fill="var(--muted)" font-family="monospace">${models} 个模型别名</text>
    </g>
    <g style="cursor:pointer" onclick="inspectNode('mcp')">
      <rect x="550" y="178" width="155" height="54" rx="9" fill="var(--card2)" stroke="var(--border)" stroke-width="1.5"/>
      <text x="563" y="200" font-size="12" font-weight="700" fill="var(--fg)" font-family="monospace">MCP &amp; Nowledge</text>
      <text x="563" y="218" font-size="11" fill="var(--muted)" font-family="monospace">${mcps} 外部MCP · ${nm.configured ? 'Mem已配' : 'Mem未配'}</text>
    </g>
  </svg>`;
}

function inspectNode(key) {
  $('nodeTag').textContent = key;
  const o = STATE.overview, h = STATE.health;
  if (!o || !h) return;
  let data = h;
  if (key === 'stock-web') data = { config: o.upstreams.stock_web, cursor: (h.sources || []).find(s => s.source === 'stock-web') || null };
  else if (key === 'helloman') data = { config: o.upstreams.helloman, cursor: (h.sources || []).find(s => s.source === 'helloman') || null };
  else if (key === 'inbound') data = o.inbound_webhooks;
  else if (key === 'targets') data = o.targets;
  else if (key === 'ai') data = o.ai_models;
  else if (key === 'mcp') data = { nowledge_mem: o.upstreams.nowledge_mem, external_mcp_servers: o.external_mcp_servers };
  else data = { events_total: h.events_total, deliveries: h.deliveries, sources: h.sources };
  $('nodeInspector').innerHTML = '<pre class="scroll-y" style="max-height:220px">' + esc(JSON.stringify(data, null, 2)) + '</pre>';
}

async function loadVolume() {
  try {
    const d = await api('/v1/analytics/event-volume?bucket=hour');
    const items = d.buckets || d.items || [];
    if (!items.length) { $('volumeBox').textContent = '暂无统计数据'; return; }
    const max = Math.max(...items.map(i => i.count || 0), 1);
    const w = Math.max(items.length * 44, 420);
    const bars = items.map((b, i) => {
      const h = Math.round(((b.count || 0) / max) * 95);
      const x = i * 44 + 10, y = 110 - h;
      const raw = String(b.bucket || b.label || '');
      const day = raw.length >= 10 ? raw.slice(5, 10) : raw;
      const hm = raw.length >= 16 ? raw.slice(11, 16) : '';
      return `<g><title>${esc(raw)} · ${esc(b.source || 'all')}: ${b.count || 0}</title><rect x="${x}" y="${y}" width="24" height="${h}" rx="4" fill="var(--primary)" opacity=".88"/>
        ${b.count ? `<text x="${x+12}" y="${Math.max(10, y-3)}" text-anchor="middle" font-size="9" fill="var(--fg)" font-family="monospace">${b.count}</text>` : ''}
        <text x="${x+12}" y="125" text-anchor="middle" font-size="10" fill="var(--muted)" font-family="monospace">${esc(day)}</text>
        <text x="${x+12}" y="137" text-anchor="middle" font-size="10" fill="var(--muted)" font-family="monospace">${esc(hm)}</text></g>`;
    }).join('');
    $('volumeBox').innerHTML = `<svg viewBox="0 0 ${w} 145" style="width:100%;min-width:420px;height:145px">${bars}</svg>`;
  } catch (e) {
    $('volumeBox').textContent = '无法加载流量图: ' + e.message;
  }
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
  if (STATE.liveTimer) { clearInterval(STATE.liveTimer); STATE.liveTimer = null; $('liveTailBtn').textContent = 'LIVE TAIL: OFF'; }
  else { loadEvents(); STATE.liveTimer = setInterval(loadEvents, 5000); $('liveTailBtn').textContent = 'LIVE TAIL: ON'; }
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
    await Promise.all([loadConfig(), connect()]); toast('配置已保存并热生效');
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
function renderCreds() {
  const creds = STATE.overview?.credentials || [];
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
const CMDS = [
  ['[1] 态势与拓扑', () => switchTab('overview')],
  ['[2] 实时事件与快照', () => switchTab('events')],
  ['[3] 可视化规则与版本', () => switchTab('rules')],
  ['[4] 投递与调度', () => switchTab('delivery')],
  ['[5] AI & MCP 网关', () => switchTab('gateway')],
  ['[6] 运维与周报', () => switchTab('ops')],
  ['立即同步 stock-web', () => runSync('stock-web')],
  ['立即同步 helloman', () => runSync('helloman')],
  ['立即在线备份 SQLite', () => runBackup()],
  ['切换 明/暗 主题', () => toggleTheme()],
];
async function refreshActiveTab() {
  if (STATE.refreshBusy || document.visibilityState !== 'visible') return;
  if ($('appShell').classList.contains('hidden') || !$('token').value.trim()) return;
  STATE.refreshBusy = true;
  try {
    if (STATE.activeTab === 'overview') {
      const [hRes, oRes] = await Promise.allSettled([api('/v1/admin/health'), api('/v1/admin/overview'), loadVolume()]);
      if (hRes.status === 'fulfilled') STATE.health = hRes.value;
      if (oRes.status === 'fulfilled') STATE.overview = oRes.value;
      if (hRes.status === 'fulfilled' || oRes.status === 'fulfilled') renderOverview();
    } else if (STATE.activeTab === 'events') {
      await loadEvents();
    } else if (STATE.activeTab === 'delivery') {
      await Promise.allSettled([loadJobs(), loadOps(), loadDeliveries()]);
    } else if (STATE.activeTab === 'gateway') {
      await Promise.allSettled([loadAiUsage(), loadMcpAudit()]);
    }
  } finally {
    STATE.refreshBusy = false;
  }
}
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible') refreshActiveTab();
});
function openCmd() { $('cmdModal').classList.remove('hidden'); $('cmdInput').value=''; filterCmds(); $('cmdInput').focus(); }
function closeCmd() { $('cmdModal').classList.add('hidden'); }
function filterCmds() {
  const q = $('cmdInput').value.toLowerCase();
  $('cmdList').innerHTML = CMDS.filter(c => c[0].toLowerCase().includes(q)).map((c, i) =>
    `<button style="width:100%;text-align:left;margin-bottom:4px" onclick="CMDS[${CMDS.indexOf(c)}][1]();closeCmd()">${esc(c[0])}</button>`
  ).join('');
}
document.addEventListener('keydown', e => {
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') { e.preventDefault(); openCmd(); }
  if (e.key === 'Escape') closeCmd();
  if ('123456'.includes(e.key) && !['INPUT','TEXTAREA','SELECT'].includes(document.activeElement.tagName)) {
    switchTab(['overview','events','rules','delivery','gateway','ops'][Number(e.key)-1]);
  }
});

function esc(v) { return String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
</script>
</body>
</html>
'''
