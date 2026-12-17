# zZhuan · 个人信息中台 (Personal Information Hub)

> 统一个人事件枢纽、状态快照中心、规则路由网关、Streamable HTTP MCP 服务与集中式 AI 代理。

[![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115+-009688?logo=fastapi&logoColor=white)](pyproject.toml)
[![SQLite](https://img.shields.io/badge/SQLite-WAL%20%2B%20FTS5-003B57?logo=sqlite&logoColor=white)](src/zzhuan/db.py)

---

## 1. 系统架构与数据流

```mermaid
flowchart LR
    SW["stock-web 行情监控"] -->|"秒级 POST /v1/events + 游标轮询"| Core
    HM["人生 Online (helloman)"] -->|"上下文与任务状态同步"| Core
    NM["Nowledge Mem"] <-->|"知识检索 · 同步 · 复盘写回"| Core
    WH["HMAC 入站 Webhook"] -->|"签名校验与字段映射"| Core

    Core["zZhuan 核心中台<br/>脱敏 · 去重 · 规则引擎 · 快照 · FTS5"]

    Core -->|"ForwardRule 即时 / 摘要"| TG["Telegram Bots / Webhook"]
    Core <-->|"Streamable HTTP /mcp"| MCP["外部 MCP 客户端"]
    Core <-->|"隐私分级与配额网关"| AI["OpenAI 兼容 AI 模型"]
    Core <-->|"pet-state / market / 幂等交易"| Pet["小满桌宠 (desktop_widget)"]
```

---

## 2. 界面预览

### 单 Token 登录页（`/admin`）
输入管理员 Bearer Token 即可解锁控制面（HTTPS 下支持 24 小时可撤销持久化会话，随时可点击左下角锁定退出）。

![zZhuan 登录页](docs/images/admin-login.png)

### 数据总览与实时拓扑
集中展示事件总量、活跃数据源、投递状态与待核查操作；交互式数据流拓扑直观呈现 `stock-web`、`helloman`、`Nowledge Mem` 与下游通知、AI 网关、外部 MCP 及「桌宠客户端」的双向联通状态，点击任意节点即可下钻查看详情。

![zZhuan 数据总览与拓扑](docs/images/admin-overview.png)

---

## 3. 核心能力

- **统一接入与幂等去重**：支持应用主动 `POST /v1/events`、HMAC 签名入站 Webhook，以及可注册的后台轮询适配器（`stock-web`、`helloman`、`nowledge-mem`）。基于 `(source, source_event_id)` 去重，内容冲突返回 `409`。
- **实体快照（Snapshot）**：自动维护可变实体的最新状态（如 `helloman/quest/<id>`、`stock-web/brief/<day>:<kind>`、`stock-web/position/<code>`），支持变更对比与关联查询。
- **隐私与数据治理**：
  - 入库前自动脱敏常见凭据、Bearer Token、手机号、邮箱与身份证号。
  - 5 档隐私分级（`public` / `internal` / `personal` / `sensitive` / `secret`）与字段白名单裁剪，贯穿 REST、MCP、AI 出站与外发通知。
  - 5 档保留期（`ephemeral` 至 `archive`）自动过期清理。
- **可靠投递与人工核查**：基于 SQLite 租约的持久化投递队列，支持退避重试、窗口摘要（Digest）以及超时外部写操作的人工核查闭环（`pending_verification`）。
- **MCP 与集中式 AI 网关**：
  - 提供标准 Streamable HTTP `/mcp` 端点（含事件/快照/关联查询、记忆检索、任务派发及持仓同步等写工具）和外部 MCP 代理审计。
  - 提供 OpenAI 兼容 `/v1/models` 与 `/v1/chat/completions`（含 SSE），支持本地/云端模型分流、并发与配额限制、AI 工具调用循环以及周期复盘草案生成。
  - 场景优先级、数据边界与验收计划见 [AI 使用场景设计](docs/ai-use-cases.md)。
- **可视化控制面（`/admin`）**：零构建、零外部 CDN 的交互式管理台，支持 24 小时可撤销持久化会话、交互式数据流拓扑、只写加密密钥库（`admin_secrets`）、规则预览沙盒、配置版本历史回滚、调度任务管理与在线备份。

---

## 3. 快速部署（Docker Compose）

详细运维步骤请参考 [DEPLOY.md](DEPLOY.md)。

```bash
# 1. 准备配置与环境变量
cp config.example.toml config.local.toml
touch .env
chmod 600 config.local.toml .env

# 2. 一键部署（自动检查端口、健康检查并输出首次引导令牌）
./deploy.sh

# 若使用独立 Cloudflare Tunnel 容器：
docker compose -f docker-compose.yml -f docker-compose.cloudflare.yml up -d --build
```

> 首次启动会在日志中打印一次 `APP_TOKEN` 与 `ADMIN_TOKEN`（之后以哈希形式持久化），请立即妥善保存。

---

## 4. Tag 自动升级与发版规范

生产环境**不随 `master` 日常提交自动升级**，统一通过语义化标签（`v*.*.*`）触发更新：

1. **发版流程**：将代码合并或提交到 `master` 后，打标签并推送：`git tag vX.Y.Z && git push origin vX.Y.Z`。
2. **自动升级（含备份与失败回滚）**：在 VPS 配置 `cron` 定时运行 `./deploy.sh --watch-tag`。脚本会自动拉取远端标签，发现新 `v*.*.*` 版本时先执行 SQLite 在线备份，再重建容器并验证 `/health`；若构建或健康检查失败，自动回滚到上一版本。

```cron
*/5 * * * * /path/to/zZhuan/deploy.sh --watch-tag >> /home/user/zzhuan-upgrade.log 2>&1
```

---

## 5. 常用接口速查

| 路径 | 鉴权 | 说明 |
| --- | --- | --- |
| `GET /health` | 公开 | 存活探针，仅返回 `{"ok":true}` |
| `GET /admin` | 单 Token 登录页 | 交互式管理控制面（24h 可撤销会话） |
| `POST /v1/events` | `events:write` | 上报标准化事件 |
| `GET /v1/events` / `/search` | `events:read` | 分页过滤与 FTS5 trigram 中文摘要检索 |
| `GET /v1/snapshots` | `events:read` | 查询实体最新快照 |
| `GET /v1/integrations/stock-web/pet-state` | `events:read` | 桌宠聚合视图（实时盘中状态、告警、简报、持仓与已平仓记录） |
| `POST /v1/integrations/stock-web/pet-sync` | `pet:sync` | [小满多电脑同步](docs/pet-sync.md)（已读、风险确认、日记与成长） |
| `POST /v1/integrations/stock-web/positions` | `events:write` | 经中台幂等回写 `stock-web` 建仓/买卖/平仓 |
| `POST /mcp` | `events:read` / `mcp:write` | Streamable HTTP MCP 服务端点 |
| `POST /v1/chat/completions` | `ai:use` | 集中式 OpenAI 兼容 AI 代理 |

---

## 6. 开发与测试

```bash
# 运行全部自动化测试
uv run pytest -q

# 在线校验、备份与过期清理工具
python -m zzhuan.backup verify /data/zzhuan.db
python -m zzhuan.backup backup /data/zzhuan.db /data/backups
```

相关文档：[实现规划](IMPLEMENTATION_PLAN.md) · [部署与运维指南](DEPLOY.md) · [Web 功能清单](WEB_BACKLOG.md)
