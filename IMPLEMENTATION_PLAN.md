# 个人信息中台实现规划

首批接入人生 Online（helloman）、stock-web、Nowledge Mem 和现有的多个 Telegram bot。中台提供统一的服务间事件接口、跨应用查询和汇总、按规则转发、MCP 工具及集中 AI 配置。后续应用可以通过 HTTP 接入，也可以增加读取其现有接口的适配器。

## 1. 架构与数据归属

```mermaid
flowchart LR
    H["人生 Online"] -->|"同步允许共享的计划和任务状态"| I["事件接收与来源适配"]
    S["stock-web"] -->|"按游标拉取告警和简报"| I
    F["后续应用"] -->|"HTTP 上报或定时读取"| I
    I --> D["SQLite：事件、同步进度和投递记录"]
    D --> R["查询、汇总与转发"]
    N["Nowledge Mem"] <-->|"读取规则、保存确认过的结论"| R
    R -->|"按规则选择 bot 和聊天"| T["Telegram"]
    R -->|"HTTPS Webhook"| F
    C["应用与 MCP 客户端"] -->|"REST / MCP"| R
    R -->|"显式请求并选用模型配置"| A["OpenAI 兼容模型接口"]
```

- **人生 Online** 管理阶段目标、任务和完成状态。**stock-web** 管理自选、持仓、交易、告警和行情简报。**Nowledge Mem** 管理长期目标、原则和经确认的经验。中台保存跨应用需要的字段、来源标识、摘要、同步游标和投递状态。
- **Telegram** 是通知出口。中台根据来源、类型和级别选择 bot、聊天或话题。各应用通过自己的服务凭据上报事件。
- **部署起点**是独立的 FastAPI 服务、SQLite 持久卷和后台任务。事件、同步游标与投递状态由同一套存储管理。等多个独立消费者需要自行重放，或服务需要拆到多台机器时，再评估 NATS JetStream。

## 2. 通用接入与投递

| 能力 | 实现方式 |
| --- | --- |
| 应用主动上报 | `POST /v1/events` 接收事件。应用凭据限定可写来源。首批字段包括来源、来源事件 ID、事件类型、发生时间、摘要、级别、可见范围、详情及结构版本。 |
| 中台定时读取 | 配置上游地址、凭据引用、同步周期和可共享字段。按来源保存游标、最后成功时间和错误状态。同一事务保存一批数据并更新游标。上游无数据、暂时不可用和历史缺口分别标记。 |
| 查询与汇总 | 按日期、来源和类型分页读取，计算分类计数并关联上下文。日报和周报按配置时区切分，默认使用北京时间。结果附来源、数据时间和缺失状态。 |
| 服务间转发 | 按来源、类型和级别匹配配置好的 HTTPS Webhook。每次投递附带稳定 ID，接收方可据此去重。目标地址由管理员配置。 |
| 多 bot 通知 | 每个目的地配置 bot 别名、令牌引用、chat ID 和可选话题 ID。普通事件可合并为定时简报，重要事件按规则即时发送。 |
| 持久化与去重 | 按来源和事件 ID 去重。同一 ID 内容冲突时返回错误。事件入库和创建投递任务使用同一事务，重启后继续处理待发任务。 |
| 重试与核查 | 对限流和可重试故障退避，超过次数进入失败状态，可查询原因并手动重发。支持幂等键的目标可安全重试；超时后无法确认结果且无法去重的外部写入进入待核查状态。 |
| 扩展来源 | 能主动推送的应用使用统一事件 API，并配置来源凭据和路由。已有查询接口的应用增加适配器。先用样例验证字段和可见范围，再开启转发。 |

## 3. 首批接入

### 人生 Online

- 复用 `GET /api/context` 读取已同步的阶段计划摘要和服务器端 Quest，记录最后同步时间。 [上下文接口](https://github.com/Merlynr/helloman/blob/master/server/main.py#L221) · [返回结构](https://github.com/Merlynr/helloman/blob/master/server/memory_store.py#L373)
- 增加 Android 任务状态同步。从 Room 读取允许共享的任务，提交稳定任务标识、完成状态和更新时间，支持完成、撤销完成和取消。手机离线时暂存，联网后按原事件 ID 补传，并给旧任务补齐稳定标识。完整手机待办依赖这项改动；现有 `/api/context` 返回的是服务器端 Quest 和手机上报的状态摘要。 [Android 任务模型](https://github.com/Merlynr/helloman/blob/master/app/src/main/java/com/lifeonline/app/data/model/TaskItem.kt) · [移动端状态同步](https://github.com/Merlynr/helloman/blob/master/server/memory_store.py#L322)
- 复用 `dispatch_quest` 下发确认过的任务。写请求附操作 ID；如果上游暂未支持幂等，超时后将结果登记为待核查。 [MCP 工具和双向同步](https://github.com/Merlynr/helloman/blob/master/server/MCP_SETUP.md)

### stock-web

- 复用小满的 `GET /api/monitor/state?pet=1&cursor=...`。按告警 `uid` 去重，根据 `more` 逐页读取，并用 `gap` 标记历史缺口。首轮只回填存储，后续按配置转发新告警。 [读取接口](https://github.com/Merlynr/stock-web/blob/master/backend.py#L1958) · [游标与历史窗口](https://github.com/Merlynr/stock-web/blob/master/market_assistant.py#L161)
- 按交易日和简报类型留存选定字段。源接口只返回最近两份简报，周报通过中台留存的每日摘要计算。源简报更正时更新对应摘要。默认共享告警类型、时间、级别和必要摘要，股票代码及金额单独配置可见范围。 [简报和同步说明](https://github.com/Merlynr/stock-web/blob/master/desktop_widget/README.md#L22)

### Nowledge Mem

- 接入现有 Docker 实例，保留已有 MCP 连接。中台按配置通过 MCP 或 REST 搜索长期目标、原则和相关记忆，汇总附可追溯的记忆标识。 [Docker 部署](https://mem.nowledge.co/docs/docker) · [远程 MCP](https://mem.nowledge.co/docs/remote-access) · [搜索 API](https://mem.nowledge.co/docs/api/memories/search/post)
- 用户确认的复盘结论才写回长期记忆。中台记录操作 ID 与记忆 ID，以便复查和去重。日常告警留在事件数据里。开工时核对实际 Docker 版本、已有连接方向和可调用工具。 [创建记忆 API](https://mem.nowledge.co/docs/api/memories/post)

### Telegram

- 为现有 bot 配置独立别名和凭据，按来源与优先级选择目标。迁移时先核对单条测试消息的接收目标，再逐应用切换旧发送链路，检查重复推送。
- Telegram 默认带摘要和必要的详情入口。日记全文、持仓金额等字段按各自的访问范围管理，API Key 和 bot token 保存在部署环境中。

## 4. MCP 和 AI 配置

### MCP

- 中台提供标准 Streamable HTTP `/mcp`。首批读工具覆盖事件查询、跨应用复盘上下文、人生 Online 任务和 Nowledge Mem 记忆检索。读工具与 REST 查询复用同一套权限和数据筛选逻辑。
- 创建 Quest、保存记忆等写工具使用独立授权和操作 ID，并由用户或授权流程确认。自动汇总可以产生建议草案。
- 接入外部 MCP 服务时登记地址、凭据引用和允许调用的工具，为每个工具配置读写权限。MCP 会话使用 HTTP；工具产生的任务状态、告警和结果摘要可以作为业务事件入库，供其他应用订阅。 [MCP 传输规范](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)

### 集中管理 AI

- 用模型别名管理用途，例如 `brief-default` 和 `local-private`。每项配置包含 OpenAI 兼容 Base URL、模型名、密钥环境变量、超时、输出上限及允许使用的应用。定时摘要和临时分析可以分别选模型。
- 提供 OpenAI 兼容的模型列表和聊天补全接口，支持普通响应和 SSE。现有应用填入中台地址、该应用的凭据和模型别名。上游密钥由中台保管。按应用限制并发和用量，记录实际模型、耗时、错误和上游返回的用量。
- 默认用结构化数据生成汇总。启用 AI 时，配置允许发送给模型的数据来源和字段；返回带引用的摘要草案。敏感数据可配置使用本地模型。模型调用失败时仍提供原始统计与同步状态。
- 起步通过部署文件和环境变量管理配置。管理员负责配置模型服务地址、凭据和访问范围，调用方读取自己有权使用的模型别名。

## 5. 部署与权限

- 复用现有 VPS 和 Cloudflare Tunnel。同机服务走本机或 Docker 网络，跨主机走受保护的 HTTPS 入口，SQLite 使用持久卷。经实际 Tunnel 验证外部 MCP 客户端的鉴权、流式响应和重连。
- 为各来源和调用方分配独立凭据，分别授权事件写入、来源读取、模型调用、MCP 写入和投递管理。汇总按调用者的来源权限过滤。凭据保存在版本库外。
- 部署配置包含数据保留期、数据库备份和恢复方法。健康状态展示各来源最后同步时间、历史缺口、待投递数量和失败状态；日志记录必要的请求标识、状态和耗时。
- 单台 VPS 离线期间，主动上报依靠来源端暂存，轮询来源依靠上游保留期与游标追补。若以后要求 VPS 离线时继续接收外部请求，增加独立于 VPS 的入口与队列。

## 6. 开发顺序与验收

| 阶段 | 交付与验收 |
| --- | --- |
| 1．基础服务 | 配置加载、来源凭据、SQLite、事件接收和查询。用模拟应用验证来源授权、重复上报、分页、重启恢复和按来源汇总。 |
| 2．真实来源与通知 | 接 stock-web 告警和简报、人生 Online 上下文与手机任务同步、多 bot 及 HTTPS Webhook。验证游标恢复、离线补传、两个 bot 路由、限流退避和手动重发。 |
| 3．MCP 与记忆 | 接 Nowledge Mem，提供中台的 HTTP MCP 查询工具和独立授权的写工具。验证权限边界、经 Tunnel 接入，以及重复操作只产生一次 Quest 或记忆。 |
| 4．AI 和复盘 | 接入至少两个模型别名，验证应用授权、普通与流式请求、失败降级、出站字段限制和用量统计。把告警、任务状态和长期规则组合成有来源的周报。 |
| 5．扩接验证 | 用第四个示例应用接入事件和转发，验证可以复用现有事件协议、权限与投递流程。验证备份恢复。 |

端到端用例：从 stock-web 取到一条告警，从人生 Online 读到已同步的任务状态，再关联 Nowledge Mem 的一条个人规则。用 REST 和 MCP 查询应得到同样的事实及数据时间；启用 AI 后能生成有来源的复盘草案；用户确认后派发一次 Quest，再通过指定的 Telegram bot 收到简报。接入其他信息源时沿用同一链路和权限。
