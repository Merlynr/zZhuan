#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

fail() {
  printf '部署失败：%s\n' "$*" >&2
  exit 1
}

command -v docker >/dev/null 2>&1 || fail "未找到 Docker，请先安装并启动 Docker Engine。"
docker compose version >/dev/null 2>&1 || fail "需要 Docker Compose v2（docker compose）。"
docker info >/dev/null 2>&1 || fail "无法连接 Docker Engine；请启动 Docker 服务后重试。"

if [[ ! -f config.local.toml ]]; then
  [[ -f config.example.toml ]] || fail "找不到 config.example.toml。"
  cp config.example.toml config.local.toml
  chmod 600 config.local.toml
  printf '已创建 config.local.toml（从示例配置复制，原有文件不会覆盖）。\n'
else
  chmod 600 config.local.toml
fi

if [[ ! -f .env ]]; then
  : > .env
  chmod 600 .env
  printf '已创建空 .env；可选渠道密钥请之后自行添加。\n'
else
  chmod 600 .env
fi

read_env_value() {
  local key="$1"
  awk -v key="$key" '
    /^[[:space:]]*#/ { next }
    {
      line=$0
      sub(/^[[:space:]]*export[[:space:]]+/, "", line)
      split(line, parts, "=")
      if (parts[1] == key) {
        sub(/^[^=]*=/, "", line)
        gsub(/^[[:space:]\047\"]+|[[:space:]\047\"]+$/, "", line)
        print line
        exit
      }
    }
  ' .env
}

port_is_busy() {
  local port="$1"
  command -v ss >/dev/null 2>&1 || return 1
  local listeners
  listeners="$(ss -H -ltn "sport = :$port" 2>/dev/null || true)"
  [[ -n "$listeners" ]]
}

host_port="${ZZHUAN_HOST_PORT:-$(read_env_value ZZHUAN_HOST_PORT)}"
if [[ -z "$host_port" ]]; then
  host_port=8000
  if port_is_busy "$host_port"; then
    host_port=""
    for candidate in {18000..18099}; do
      if ! port_is_busy "$candidate"; then
        host_port="$candidate"
        break
      fi
    done
    [[ -n "$host_port" ]] || fail "8000 被占用且找不到 18000–18099 的空闲端口。请在 .env 设置 ZZHUAN_HOST_PORT。"
    printf '\nZZHUAN_HOST_PORT=%s\n' "$host_port" >> .env
    printf '主机端口 8000 已占用，已选择并保存端口 %s。\n' "$host_port"
  fi
fi

[[ "$host_port" =~ ^[0-9]{1,5}$ ]] || fail "ZZHUAN_HOST_PORT 必须是 1–65535 之间的端口号。"
host_port_num=$((10#$host_port))
(( host_port_num >= 1 && host_port_num <= 65535 )) || fail "ZZHUAN_HOST_PORT 必须是 1–65535 之间的端口号。"
host_port="$host_port_num"

if port_is_busy "$host_port"; then
  # A listener from this Compose service is fine on repeat runs.
  running_id="$(docker compose ps -q zzhuan 2>/dev/null || true)"
  if [[ -z "$running_id" ]]; then
    fail "主机端口 $host_port 已被其他进程占用。请修改 .env 中的 ZZHUAN_HOST_PORT 后重试。"
  fi
fi

docker compose config -q || fail "Compose 配置校验失败；请检查 config.local.toml、.env 和 docker-compose.yml。"

printf '正在构建并启动 zZhuan……\n'
docker compose up -d --build

container_id="$(docker compose ps -q zzhuan)"
[[ -n "$container_id" ]] || fail "容器未创建；请运行 docker compose logs --tail=100 zzhuan 查看原因。"

healthy=false
for _ in {1..60}; do
  state="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$container_id" 2>/dev/null || true)"
  if [[ "$state" == "healthy" ]]; then
    healthy=true
    break
  fi
  if [[ "$state" == "exited" || "$state" == "dead" ]]; then
    docker compose logs --tail=100 zzhuan >&2
    fail "容器状态为 $state。"
  fi
  sleep 2
done

if [[ "$healthy" != true ]]; then
  docker compose logs --tail=100 zzhuan >&2
  fail "等待健康检查超时。"
fi

printf '服务已就绪：http://127.0.0.1:%s/health\n' "$host_port"

TOKEN_MARKER="$ROOT_DIR/.bootstrap-tokens-shown"
if [[ ! -f "$TOKEN_MARKER" ]]; then
  token_lines="$(docker compose logs --no-color --tail=1000 zzhuan 2>&1 \
    | grep -E 'APP_TOKEN(_[A-Z0-9_]+)?=|ADMIN_TOKEN=' || true)"
  if [[ -n "$token_lines" ]]; then
    printf '\n首次生成的令牌（请现在保存；脚本不会再次显示）：\n'
    printf '%s\n' "$token_lines" \
      | sed -E 's/^.*(APP_TOKEN(_[A-Z0-9_]+)?=|ADMIN_TOKEN=)/\1/'
    : > "$TOKEN_MARKER"
    chmod 600 "$TOKEN_MARKER"
  else
    printf '没有新生成的令牌；可能已有令牌配置。\n'
  fi
else
  printf '首次生成的令牌已显示过；本次不会重复显示。\n'
fi

bind_address="${ZZHUAN_BIND_ADDRESS:-$(read_env_value ZZHUAN_BIND_ADDRESS)}"
bind_address="${bind_address:-127.0.0.1}"
if [[ "$bind_address" == "127.0.0.1" ]]; then
  printf '服务仅绑定本机。外网访问请配置 Cloudflare Tunnel 指向 http://127.0.0.1:%s。\n' "$host_port"
else
  printf '服务绑定地址：%s:%s。请确认防火墙规则与 TLS 保护。\n' "$bind_address" "$host_port"
fi
