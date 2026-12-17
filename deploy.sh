#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

ORIG_ARGS=("$@")
DO_PULL=true
DO_BACKUP=true
WATCH_TAG=false
TARGET_TAG=""

while (($# > 0)); do
  case "$1" in
    --no-pull) DO_PULL=false ;;
    --no-backup) DO_BACKUP=false ;;
    --watch-tag) WATCH_TAG=true; DO_PULL=false ;;
    --tag)
      shift
      [[ $# -gt 0 ]] || { printf '缺少 --tag 参数值\n' >&2; exit 1; }
      TARGET_TAG="$1"
      DO_PULL=false
      ;;
    -h|--help)
      cat <<'EOF'
用法: ./deploy.sh [--no-pull] [--no-backup] [--watch-tag] [--tag vX.Y.Z]
  --no-pull    跳过 git pull --ff-only（使用当前本地代码部署）
  --no-backup  跳过升级前的 SQLite 在线备份
  --watch-tag  定时检测远端最新 v*.*.* 标签，有新版本时自动升级并在失败时回滚
  --tag TAG    部署指定 Git 标签（如 v1.2.0），失败时自动回滚到上一版本
EOF
      exit 0
      ;;
    *)
      printf '未知参数：%s（使用 --help 查看说明）\n' "$1" >&2
      exit 1
      ;;
  esac
  shift
done

fail() {
  printf '部署失败：%s\n' "$*" >&2
  exit 1
}

command -v docker >/dev/null 2>&1 || fail "未找到 Docker，请先安装并启动 Docker Engine。"
docker compose version >/dev/null 2>&1 || fail "需要 Docker Compose v2（docker compose）。"
docker info >/dev/null 2>&1 || fail "无法连接 Docker Engine；请启动 Docker 服务后重试。"

PREV_REF=""
STASHED=false
TAG_FILE="$ROOT_DIR/.deployed_tag"

restore_stash() {
  if [[ "$STASHED" == true ]]; then
    git stash pop -q || true
    STASHED=false
  fi
}

if [[ "$WATCH_TAG" == true || -n "$TARGET_TAG" ]]; then
  command -v git >/dev/null 2>&1 || fail "未找到 git。"
  if command -v flock >/dev/null 2>&1; then
    exec 9>"$ROOT_DIR/.deploy.lock"
    flock -n 9 || { printf '已有部署任务在运行，跳过本次检查。\n'; exit 0; }
  fi
  git fetch --tags --force origin || fail "git fetch --tags 失败。"
  if [[ "$WATCH_TAG" == true ]]; then
    TARGET_TAG="$(git tag -l 'v[0-9]*.[0-9]*.[0-9]*' --sort=-v:refname | head -n 1)"
    [[ -n "$TARGET_TAG" ]] || { printf '远端暂无 v*.*.* 发布标签，跳过。\n'; exit 0; }
    current_tag=""
    [[ -f "$TAG_FILE" ]] && current_tag="$(tr -d '[:space:]' < "$TAG_FILE")"
    [[ -n "$current_tag" ]] || current_tag="$(git describe --tags --exact-match HEAD 2>/dev/null || true)"
    if [[ "$TARGET_TAG" == "$current_tag" ]]; then
      exit 0
    fi
    printf '发现新版本标签：%s（当前：%s），准备升级……\n' "$TARGET_TAG" "${current_tag:-none}"
  else
    git rev-parse -q --verify "refs/tags/$TARGET_TAG" >/dev/null || fail "找不到标签：$TARGET_TAG"
  fi
  PREV_REF="$(git rev-parse HEAD)"
  if ! git diff --quiet || ! git diff --cached --quiet; then
    git stash push -q -m "deploy-autostash" && STASHED=true
  fi
  git checkout --detach "$TARGET_TAG" || { restore_stash; fail "切换到标签 $TARGET_TAG 失败。"; }
  restore_stash
elif [[ "$DO_PULL" == true && -d .git ]] && command -v git >/dev/null 2>&1; then
  if git rev-parse --abbrev-ref --symbolic-full-name '@{u}' >/dev/null 2>&1; then
    if ! git diff --quiet || ! git diff --cached --quiet; then
      fail "检测到未提交的本地代码改动，请先提交/暂存后再升级，或使用 ./deploy.sh --no-pull。"
    fi
    old_rev="$(git rev-parse HEAD)"
    printf '正在拉取最新代码……\n'
    git pull --ff-only || fail "git pull --ff-only 失败；请检查分支或网络状态。"
    new_rev="$(git rev-parse HEAD)"
    if [[ "$old_rev" != "$new_rev" ]] && git diff --name-only "$old_rev" "$new_rev" | grep -qx 'deploy.sh'; then
      printf '检测到 deploy.sh 已更新，重新加载新脚本执行……\n'
      exec bash "$0" --no-pull ${ORIG_ARGS[@]+"${ORIG_ARGS[@]}"}
    fi
  else
    printf '当前分支未配置上游跟踪分支，跳过自动拉取。\n'
  fi
fi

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

COMPOSE_ARGS=(-f docker-compose.yml)
cf_token="${CLOUDFLARE_TUNNEL_TOKEN:-$(read_env_value CLOUDFLARE_TUNNEL_TOKEN)}"
if [[ -n "$cf_token" && -f docker-compose.cloudflare.yml ]]; then
  COMPOSE_ARGS+=(-f docker-compose.cloudflare.yml)
fi

dc() {
  docker compose "${COMPOSE_ARGS[@]}" "$@"
}

port_is_busy() {
  local port="$1"
  command -v ss >/dev/null 2>&1 || return 1
  local listeners
  listeners="$(ss -H -ltn "sport = :$port" 2>/dev/null || true)"
  [[ -n "$listeners" ]]
}

host_port="${ZZHUAN_HOST_PORT:-$(read_env_value ZZHUAN_HOST_PORT)}"
running_id="$(dc ps -q zzhuan 2>/dev/null || true)"
if [[ -z "$host_port" ]]; then
  host_port=8000
  if port_is_busy "$host_port" && [[ -z "$running_id" ]]; then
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
  if [[ -z "$running_id" ]]; then
    fail "主机端口 $host_port 已被其他进程占用。请修改 .env 中的 ZZHUAN_HOST_PORT 后重试。"
  fi
fi

dc config -q || fail "Compose 配置校验失败；请检查 config.local.toml、.env 和 docker-compose.yml。"

if [[ "$DO_BACKUP" == true && -n "$running_id" ]]; then
  if [[ "$(docker inspect --format '{{.State.Running}}' "$running_id" 2>/dev/null || true)" == "true" ]]; then
    printf '检测到运行中的实例，正在执行升级前 SQLite 在线备份……\n'
    dc exec -T zzhuan sh -c 'PY=/app/.venv/bin/python; [ -x "$PY" ] || PY=python; mkdir -p /data/backups && if [ -f /data/zzhuan.db ]; then "$PY" -m zzhuan.backup backup /data/zzhuan.db /data/backups; fi' \
      || fail "升级前数据库备份失败（如确认跳过可加 --no-backup）。"
  fi
fi

rollback_on_failure() {
  local reason="$1"
  if [[ -n "$PREV_REF" ]]; then
    printf '升级失败（%s），正在回滚到上一版本 %s……\n' "$reason" "$PREV_REF" >&2
    if ! git diff --quiet || ! git diff --cached --quiet; then
      git stash push -q -m "deploy-autostash" && STASHED=true
    fi
    git checkout --detach "$PREV_REF" || true
    restore_stash
    dc up -d --build || true
  fi
  fail "$reason"
}

printf '正在构建并启动 zZhuan……\n'
dc up -d --build || rollback_on_failure "Docker 构建或启动失败。"

container_id="$(dc ps -q zzhuan)"
[[ -n "$container_id" ]] || rollback_on_failure "容器未创建；请运行 docker compose logs --tail=100 zzhuan 查看原因。"

healthy=false
for _ in {1..60}; do
  state="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$container_id" 2>/dev/null || true)"
  if [[ "$state" == "healthy" ]]; then
    healthy=true
    break
  fi
  if [[ "$state" == "exited" || "$state" == "dead" ]]; then
    dc logs --tail=100 zzhuan >&2
    rollback_on_failure "容器状态为 $state。"
  fi
  sleep 2
done

if [[ "$healthy" != true ]]; then
  dc logs --tail=100 zzhuan >&2
  rollback_on_failure "等待健康检查超时。"
fi

if [[ -n "$TARGET_TAG" ]]; then
  printf '%s\n' "$TARGET_TAG" > "$TAG_FILE"
fi

printf '服务已就绪：http://127.0.0.1:%s/health\n' "$host_port"
printf '小满多电脑同步：启动时自动迁移符合条件的旧桌宠凭据。请在中台「运维与周报 → 小满」查看授权或生成专用 Token。\n'

TOKEN_MARKER="$ROOT_DIR/.bootstrap-tokens-shown"
if [[ ! -f "$TOKEN_MARKER" ]]; then
  token_lines="$(dc logs --no-color --tail=1000 zzhuan 2>&1 \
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
