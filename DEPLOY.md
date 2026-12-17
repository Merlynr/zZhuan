# zZhuan Deployment & Operations Guide

Concise operator guide for running the `zzhuan` Personal Information Hub on a single VPS using Docker Compose, Cloudflare Tunnel, and SQLite backup/restore tools.

---

## 1. VPS Prerequisites

- Linux VPS (Ubuntu/Debian recommended) with:
  - Docker Engine & Docker Compose v2 (`docker compose version`)
  - `cloudflared` installed on the host (or via Docker) for Cloudflare Tunnel HTTPS ingress
  - `curl` for health and endpoint checks
- Outbound HTTPS connectivity from the container to configured upstreams (`stock-web`, `helloman`, `Nowledge Mem`, Telegram Bot API, OpenAI-compatible LLM APIs).
- Keep port `8000` bound to loopback (`127.0.0.1:8000:8000` in `docker-compose.yml`); expose externally only through Cloudflare Tunnel or a TLS reverse proxy.

---

## 2. One-command Deployment

On first deployment, `deploy.sh` creates `config.local.toml` from the example and an empty `.env` if missing, then validates Compose, builds the image, starts the service, and waits for its health check. It preserves existing files and never overwrites user configuration.

On subsequent upgrades, running `./deploy.sh` again automatically runs `git pull --ff-only` (if an upstream branch is configured), backs up `/data/zzhuan.db` to `/data/backups` when the container is running, rebuilds and recreates the service, and includes `docker-compose.cloudflare.yml` whenever `CLOUDFLARE_TUNNEL_TOKEN` is set in `.env`. Use `--no-pull` or `--no-backup` to skip those steps.

```bash
./deploy.sh
```

The script selects an available local host port if the default port is occupied and records it as `ZZHUAN_HOST_PORT` in `.env`. The default bind address remains `127.0.0.1`; use Cloudflare Tunnel for remote access. If the script creates the files, inspect and customize them before enabling any live source or delivery target.

### 2.1 Tag-Based Auto-Upgrade & Release Policy (For Operators & Future AI Releases)

Production upgrades are **gated by Git tags (`v*.*.*`)**, not raw `master` commits:

- **Publishing a release**: Commit and push code to `master` first, then create and push a semantic version tag (`git tag vX.Y.Z && git push origin vX.Y.Z`).
- **Auto-upgrade with backup & rollback**: Run `./deploy.sh --watch-tag` via cron (e.g. every 5 minutes). It fetches `origin` tags, compares the latest `v*.*.*` tag with `.deployed_tag`, backs up SQLite, rebuilds the container, verifies `/health`, and **automatically rolls back** to the previous commit if the build or health check fails.
- **Manual specific-tag deploy**: `./deploy.sh --tag vX.Y.Z`

```cron
*/5 * * * * /path/to/zZhuan/deploy.sh --watch-tag >> /var/log/zzhuan-upgrade.log 2>&1
```

Both `.env` and `config.local.toml` are listed in `.gitignore` and must stay outside version control. You can prepare them manually instead:

1. **Create `config.local.toml`** from `config.example.toml`:

   ```bash
   cp config.example.toml config.local.toml
   chmod 600 config.local.toml
   ```

   Review and customize `config.local.toml`:
   - `timezone = "Asia/Shanghai"`
   - `enable_background_workers = true` (enable if the container should run periodic upstream sync and delivery retry workers)
   - `[[credentials]]`: define separate credentials per app/client with least-privilege `allowed_write_sources`, `allowed_read_sources`, and scopes. If a credential has no usable token, first startup generates one and prints it once. If there is no app writer or administrator credential, the service creates a restricted `APP_TOKEN` and an `ADMIN_TOKEN` automatically.
   - `[stock_web]`, `[helloman]`, `[nowledge_mem]`, `[[telegram_bots]]`, `[[webhook_targets]]`, `[[forward_rules]]`, `[[ai_models]]`
   - Note: `docker-compose.yml` mounts `./config.local.toml` to `/app/config.toml:ro` and sets `ZZHUAN_CONFIG_PATH=/app/config.toml` and `ZZHUAN_DB_PATH=/data/zzhuan.db` (overriding `db_path` in the TOML file).

2. **Create `.env`** with the environment variables referenced by upstream `token_env`, webhook `secret_env`, and model `api_key_env` values. App/admin tokens may be omitted to use first-start generation. Do not leave placeholder values such as `replace-with-strong-random-token`, because a non-empty configured value is treated as an existing secret.

   ```bash
   cat <<'EOF' > .env
   # Upstream integrations
   STOCK_WEB_TOKEN=replace-if-enabled
   STOCK_WEB_CF_ACCESS_CLIENT_ID=replace-if-stock-web-is-access-protected
   STOCK_WEB_CF_ACCESS_CLIENT_SECRET=replace-if-stock-web-is-access-protected
   HELLOMAN_TOKEN=replace-if-enabled
   NOWLEDGE_MEM_TOKEN=replace-if-enabled

   # Telegram & LLM keys
   TELEGRAM_BOT_TOKEN_OPS=replace-with-bot-token
   OPENAI_API_KEY=replace-with-llm-key
   LOCAL_LLM_API_KEY=not-needed-or-local-key

   # Optional retention default for python -m zzhuan.backup prune
   ZZHUAN_RETENTION_DAYS=30
   EOF
   chmod 600 .env
   ```

   Keep `.env` outside Git and use a distinct token for each explicitly configured credential. Compose requires the `.env` file to exist even if it is empty, so create it with `touch .env` when no external secrets are configured.

---

## 3. Manual Build and Start

```bash
docker compose up -d --build
```

Verify container health and runtime status:

```bash
docker compose ps
docker compose logs -f --tail=50 zzhuan
curl -fsS http://127.0.0.1:8000/health
```

On the first start, generated `APP_TOKEN` / `ADMIN_TOKEN` values appear in the `zzhuan` container startup logs. Copy and store them immediately; they are persisted as hashes and will not be printed again on restart. Read them with:

```bash
docker compose logs --no-color zzhuan
```

When using `deploy.sh`, it prints these generated values once and creates `.bootstrap-tokens-shown`; later script runs will not reprint them. If credentials already have non-empty configured tokens, the script leaves those tokens in place and does not display them.

The public `/health` endpoint only returns `{"ok":true}`. Use an admin-scoped token for detailed status:

```bash
curl -fsS -H "Authorization: Bearer $ADMIN_TOKEN" http://127.0.0.1:8000/v1/admin/health
```

### Admin browser sessions

Open `/admin` over HTTPS. The console exchanges a valid admin Bearer token for a random, host-only Secure, HttpOnly, SameSite=Strict cookie. Its 24-hour lifetime starts at sign-in and does not slide. Locking the console revokes the session and signs out other tabs sharing it. Plain HTTP outside loopback retains page-only login. API clients still use Bearer authentication.

Keep the original public Host and Origin when forwarding browser requests through a tunnel. Allow the X-ZZhuan-Session header and bypass edge caching for /admin and /v1/*. The SQLite migration adds admin_sessions. Retain the database across restarts and protect backups. Restoring a backup may restore previously revoked sessions until their original expiry. Clear admin_sessions after restoring an older backup.

To update after pulling code or editing `config.local.toml` / `.env`:

```bash
docker compose up -d --build
```

> **Secrets & Key Hygiene:** AI and upstream integration secrets (LLM API keys, Nowledge Mem, external MCP, and Telegram bot tokens) can also be managed through the `/admin` UI write-only secret store (`admin_secrets` in `/data/zzhuan.db`) instead of `.env`. Immediately rotate any API keys or tokens that were ever pasted into web forms, chat/terminal logs, or screenshots.

---

## 4. Cloudflare Tunnel Setup & `/mcp` Verification

### 4.1 Dedicated Docker Tunnel (Recommended for This Deployment)

To keep zZhuan separate from other services' Cloudflare connectors, create a new **remotely managed** tunnel in Cloudflare Zero Trust. Choose the Docker connector instructions to obtain its tunnel token. Do not stop or modify existing `cloudflared` containers.

On the VPS, store the token in the ignored `.env` file without putting it in shell history:

```bash
sed -i '/^CLOUDFLARE_TUNNEL_TOKEN=/d' .env
read -rsp 'Paste the new Cloudflare Tunnel token: ' CF_TUNNEL_TOKEN; printf '\n'
printf '\nCLOUDFLARE_TUNNEL_TOKEN=%s\n' "$CF_TUNNEL_TOKEN" >> .env
unset CF_TUNNEL_TOKEN
chmod 600 .env
```

Start the dedicated connector using the additional Compose file:

```bash
docker compose -f docker-compose.yml -f docker-compose.cloudflare.yml up -d cloudflared
```

In the new tunnel's **Public Hostnames** settings, add the hostname you want (for example `hub.example.com`) and set the service to **HTTP** `http://zzhuan:8000`. Both services are attached to the same Compose network, so this route does not depend on the host port and does not require opening port 8000 to the internet. The tunnel starts only after the zZhuan health check passes.

Check the connector and app:

```bash
docker compose -f docker-compose.yml -f docker-compose.cloudflare.yml ps
docker logs --tail=50 zzhuan-cloudflared
curl -i https://hub.example.com/health
```

Replace `hub.example.com` with your hostname. The existing host-based configuration below remains an alternative if you choose not to run a dedicated connector container.

### 4.2 Host-based Tunnel Ingress

In `/etc/cloudflared/config.yml` (or Cloudflare Zero Trust Dashboard), route your public hostname to the local loopback port:

```yaml
tunnel: <YOUR-TUNNEL-ID>
credentials-file: /etc/cloudflared/<YOUR-TUNNEL-ID>.json

ingress:
  - hostname: hub.example.com
    service: http://127.0.0.1:8000
  - service: http_status:404
```

Restart `cloudflared` and ensure DNS routes `hub.example.com` to the tunnel. Do not add Cloudflare Access login pages in front of `/mcp` or `/v1/*` if headless MCP/API clients authenticate via `Authorization: Bearer <token>` (or configure Service Tokens if using Access).

### 4.3 Verify Auth, Streamable HTTP, SSE, and Reconnect over Tunnel

Set your public URL and an MCP-enabled Bearer token (`events:read`, and `mcp:write` if testing write tools):

```bash
export HUB_URL="https://hub.example.com"
export MCP_TOKEN="your-bearer-token"
```

1. **Auth rejection check (expect HTTP `401`)**:

   ```bash
   curl -i -s -X POST "$HUB_URL/mcp" \
     -H "Content-Type: application/json" \
     -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
   ```

2. **Initialize MCP session (expect HTTP `200` + `Mcp-Session-Id` header)**:

   ```bash
   curl -i -s -X POST "$HUB_URL/mcp" \
     -H "Authorization: Bearer $MCP_TOKEN" \
     -H "Content-Type: application/json" \
     -H "Accept: application/json, text/event-stream" \
     -d '{
       "jsonrpc": "2.0",
       "id": 1,
       "method": "initialize",
       "params": {
         "protocolVersion": "2025-11-25",
         "capabilities": {},
         "clientInfo": {"name": "smoke-check", "version": "1.0"}
       }
     }'
   ```

   Save the returned `mcp-session-id` response header as `MCP_SESSION_ID`.

3. **Send `notifications/initialized` (expect HTTP `202`)**:

   ```bash
   export MCP_SESSION_ID="<session-id-from-step-2>"
   curl -i -s -X POST "$HUB_URL/mcp" \
     -H "Authorization: Bearer $MCP_TOKEN" \
     -H "Content-Type: application/json" \
     -H "Mcp-Session-Id: $MCP_SESSION_ID" \
     -d '{"jsonrpc":"2.0","method":"notifications/initialized"}'
   ```

4. **Verify SSE (`text/event-stream`) response through Tunnel**:

   ```bash
   curl -N -i -s -X POST "$HUB_URL/mcp" \
     -H "Authorization: Bearer $MCP_TOKEN" \
     -H "Content-Type: application/json" \
     -H "Accept: text/event-stream" \
     -H "Mcp-Session-Id: $MCP_SESSION_ID" \
     -d '{"jsonrpc":"2.0","id":2,"method":"tools/list"}'
   ```

   Expect `Content-Type: text/event-stream` and an `event: message` payload containing tools such as `query_events`, `search_events`, `query_snapshots`, `query_related_events`, `event_volume`, `get_review_context`, `list_helloman_tasks`, and `search_memories`.

5. **Verify session reconnect behavior**:

   MCP sessions are held in-memory; after a container restart (`docker compose restart zzhuan`) or `DELETE /mcp`, reusing the old `Mcp-Session-Id` returns HTTP `404` with JSON-RPC `-32001` (`Invalid or expired Mcp-Session-Id`). Clients should treat `404` on `/mcp` as a signal to re-run `initialize` and obtain a new `Mcp-Session-Id`. All hub events, sync cursors, deliveries, and `idempotent_operations` persist in `/data/zzhuan.db`.

---

## 5. Connect stock-web

The built-in adapter polls stock-web's `GET /api/monitor/state?pet=1&cursor=...`, reads its paginated records from the nested `feed.items` response, normalizes alerts into `stock-web` events, and deduplicates them by `uid`. The first poll backfills existing alerts without forwarding them. Later alerts are eligible for configured forward rules.

For the optional Xiaoman multi-device feature, see [deployment, permissions and merge rules](docs/pet-sync.md). Migration 17 runs once at startup and enables synchronization for a single unambiguous legacy desktop credential on v0.2.0 upgrades. Manage access in **运维与周报 → 小满 · 多电脑同步** without editing TOML or restarting. Grant `pet:sync` only to a personal desktop credential.

If stock-web is protected by Cloudflare Access, create a dedicated Service Token for zZhuan and add it to the existing stock-web Access application's Service Auth policy. Keep the token secret on the zZhuan host; do not reuse another application's token. The adapter sends Access credentials using `CF-Access-Client-Id` and `CF-Access-Client-Secret` headers. The stock-web monitor endpoint itself does not validate the optional `Authorization: Bearer` header in its application code, so `STOCK_WEB_TOKEN` alone does not replace Cloudflare Access.

Set the following values in `config.local.toml` (use the stock-web hostname configured in your Cloudflare account):

```toml
enable_background_workers = true

[stock_web]
enabled = true
base_url = "https://stock-web.example.com"
access_client_id_env = "STOCK_WEB_CF_ACCESS_CLIENT_ID"
access_client_secret_env = "STOCK_WEB_CF_ACCESS_CLIENT_SECRET"
interval_seconds = 60.0
```

Store the Service Token credentials in `.env` using the variable names above. To verify Access from the VPS without printing stock data, run:

```bash
curl -fsS 'https://stock-web.example.com/api/monitor/state?pet=1' \
  -H "CF-Access-Client-Id: $STOCK_WEB_CF_ACCESS_CLIENT_ID" \
  -H "CF-Access-Client-Secret: $STOCK_WEB_CF_ACCESS_CLIENT_SECRET" \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); print("keys:", ",".join(sorted(d)), "alerts:", len(d.get("alerts", [])))'
```

After saving the configuration, restart zZhuan so it starts the poller with the new settings:

```bash
docker compose -f docker-compose.yml -f docker-compose.cloudflare.yml up -d --force-recreate zzhuan
```

Check `docker compose logs --tail=100 zzhuan` for `stock-web-sync` errors and `/v1/admin/health` for sync status. Add forward rules only after confirming the initial backfill and deciding which stock fields may be shared.

## 6. SQLite Backup, Pruning, and Restore (`python -m zzhuan.backup`)

The container persists SQLite at `/data/zzhuan.db` (WAL mode), including `/admin` write-only secrets (`admin_secrets`). Always use `zzhuan.backup` rather than copying `.db` files directly while the service is running, store backup files with restricted permissions, and rotate any keys or tokens ever exposed in web forms or screenshots.

### 6.1 Integrity Check

```bash
docker compose exec zzhuan python -m zzhuan.backup verify /data/zzhuan.db
```

### 6.2 Online Atomic Backup

Creates a WAL-safe backup via `sqlite3.Connection.backup()`, verifies integrity, and writes a timestamped file (`zzhuan-YYYYMMDDTHHMMSSZ.db`) when given a directory:

```bash
mkdir -p ./backups
docker compose exec zzhuan mkdir -p /data/backups
docker compose exec zzhuan python -m zzhuan.backup backup /data/zzhuan.db /data/backups
docker compose cp zzhuan:/data/backups/. ./backups/
```

Example host cron entry (daily at 03:15):

```cron
15 3 * * * cd /path/to/zZhuan && docker compose exec -T zzhuan python -m zzhuan.backup backup /data/zzhuan.db /data/backups >> /var/log/zzhuan-backup.log 2>&1
```

### 6.3 Retention Pruning

Deletes expired `events` (cascading to `deliveries`), `ai_usage_logs`, and terminal `idempotent_operations` (`succeeded`/`failed`, preserving `pending_verification`) older than `--retention-days` (defaults to `ZZHUAN_RETENTION_DAYS` or `30`).

Preview first with `--dry-run`:

```bash
docker compose exec zzhuan python -m zzhuan.backup prune /data/zzhuan.db --retention-days 30 --dry-run
docker compose exec zzhuan python -m zzhuan.backup prune /data/zzhuan.db --retention-days 30
```

### 6.4 Restore from Backup

Stop the running `zzhuan` container before restoring so no active writer holds `/data/zzhuan.db`:

```bash
docker compose stop zzhuan

docker compose run --rm --no-deps \
  -v "$(pwd)/backups:/backups:ro" \
  zzhuan python -m zzhuan.backup restore /backups/<backup-file>.db /data/zzhuan.db

docker compose up -d zzhuan
curl -fsS http://127.0.0.1:8000/health
```

`restore` verifies the backup file first, replaces the target cleanly (clearing stale `-wal`/`-shm`/`-journal` sidecars), and re-verifies the restored database before exiting.
