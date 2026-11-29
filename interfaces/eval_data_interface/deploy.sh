#!/usr/bin/env bash
# 部署到远端：同步代码 → 重启服务 → 等索引就绪 → 冒烟验收。
set -euo pipefail

cd "$(dirname "$0")"

HOST_ALIAS="${EVAL_DEPLOY_HOST:-eval_data}"
REMOTE="${EVAL_DEPLOY_REMOTE:-/opt/eval_analysis}"
PORT="${PORT:-5003}"

# 这份部署的设置（数据根、刷新间隔等）写进远端 deploy.env，start.sh 与手动重启都读它。
ENV_VARS=(
  PORT REFRESH_SECONDS EVAL_DATASETS ANALYSIS_STATE ANALYSIS_DATASET
  ANALYSIS_BACKEND AIME_DATA_ROOT AIME_PG_SECRETS_FILE PG_DATA_CORE_PATH
  INTERNAL_EVAL_BACKEND DATA_CORE_API_TOKENS DATA_CORE_ALLOW_LOCALHOST
)
RUN_ENV=""
for var in "${ENV_VARS[@]}"; do
  if [ -n "${!var:-}" ]; then RUN_ENV+="export $var=$(printf '%q' "${!var}")"$'\n'; fi
done

# 与 dashboard/deploy.sh 一致：端口与密钥可用环境变量覆盖，否则交给 ~/.ssh/config
SSH_OPTS=(-o ConnectTimeout=20)
if [ -n "${EVAL_DEPLOY_PORT:-}" ]; then SSH_OPTS+=(-p "$EVAL_DEPLOY_PORT"); fi
if [ -n "${EVAL_DEPLOY_KEY:-}" ]; then SSH_OPTS+=(-i "$EVAL_DEPLOY_KEY"); fi
ssh() { command ssh "${SSH_OPTS[@]}" "$@"; }

echo "==> rsync -> ${HOST_ALIAS}:${REMOTE}"
ssh "$HOST_ALIAS" "mkdir -p '${REMOTE}'"
rsync -az --delete -e "ssh ${SSH_OPTS[*]}" \
  --exclude '.git' \
  --exclude 'state' \
  --exclude 'logs' \
  --exclude 'server.pid' \
  --exclude 'deploy.env' \
  --exclude '__pycache__' \
  --exclude '*.pyc' \
  --exclude 'tests/__pycache__' \
  ./ "${HOST_ALIAS}:${REMOTE}/"

if [ -n "$RUN_ENV" ]; then
  # 没显式传入的变量沿用远端已有取值：漏传不能把数据根 / 刷新间隔 / 鉴权密钥改回默认
  EXISTING="$(ssh "$HOST_ALIAS" "cat '${REMOTE}/deploy.env' 2>/dev/null" || true)"
  for var in "${ENV_VARS[@]}"; do
    case "$RUN_ENV" in *"export $var="*) continue ;; esac
    line="$(printf '%s\n' "$EXISTING" | grep -E "^export ${var}=" | tail -n 1 || true)"
    if [ -n "$line" ]; then RUN_ENV+="$line"$'\n'; fi
  done
  printf '%s' "$RUN_ENV" | ssh "$HOST_ALIAS" "umask 077 && cat > '${REMOTE}/deploy.env' && chmod 600 '${REMOTE}/deploy.env'"
else
  ssh "$HOST_ALIAS" "[ ! -f '${REMOTE}/deploy.env' ] || chmod 600 '${REMOTE}/deploy.env'"
fi

echo "==> 重启服务"
ssh "$HOST_ALIAS" "set -e
  if [ -f /opt/eval_supervisor.sh ]; then
    touch /opt/eval_supervisor.pause
    trap 'rm -f /opt/eval_supervisor.pause' EXIT
  fi
  cd '${REMOTE}' && { [ ! -f deploy.env ] || . ./deploy.env; } && chmod +x start.sh stop.sh && ./stop.sh && PORT=${PORT} WAIT_SECONDS=${WAIT_SECONDS:-1800} ./start.sh
"

echo "==> 冒烟：健康检查 + 接口（含 Data Core）"
ssh "$HOST_ALIAS" "set -e
  cd '${REMOTE}' && { [ ! -f deploy.env ] || . ./deploy.env; }
  DS=\${ANALYSIS_DATASET:-aime_eval}
  curl -fsS 'http://127.0.0.1:${PORT}/healthz'
  echo
  curl -fsS 'http://127.0.0.1:${PORT}/api/v1/analysis/taxonomy?kind=intent' | python3 -c 'import json,sys; d=json.load(sys.stdin); print(\"intent nodes\", len(d[\"data\"][\"nodes\"]))'
  curl -fsS \"http://127.0.0.1:${PORT}/api/v1/analysis/summary?dataset=\$DS&group_by=intent\" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(\"summary total\", d[\"data\"][\"total\"])'
  curl -fsS \"http://127.0.0.1:${PORT}/api/v1/analysis/traces?dataset=\$DS&page_size=1\" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(\"traces total\", d[\"data\"][\"total\"])'
  curl -fsS \"http://127.0.0.1:${PORT}/api/v1/analysis/severity?dataset=\$DS\" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(\"severity total\", d[\"data\"][\"total\"])'
  curl -fsS \"http://127.0.0.1:${PORT}/api/v1/analysis/changes?dataset=\$DS&page_size=1\" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(\"changes latest_seq\", d[\"data\"][\"latest_seq\"], \"items\", len(d[\"data\"][\"items\"]))'
  curl -fsS 'http://127.0.0.1:${PORT}/api/v1/analysis/docs' | python3 -c 'import json,sys; d=json.load(sys.stdin); print(\"docs\", [x[\"name\"] for x in d[\"data\"][\"docs\"]])'
  curl -fsS 'http://127.0.0.1:${PORT}/api/v1/analysis/taxonomy?kind=severity' | python3 -c 'import json,sys; d=json.load(sys.stdin); print(\"severity nodes\", [n[\"code\"] for n in d[\"data\"][\"nodes\"]])'
  if [ \"\${ANALYSIS_BACKEND:-}\" = 'pg' ]; then
    curl -fsS 'http://127.0.0.1:${PORT}/api/v1/data-core/health' | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d.get(\"ok\") is True; print(\"data-core health ok\", d.get(\"counts\"))'
    curl -fsS 'http://127.0.0.1:${PORT}/api/v1/data-core/docs?format=markdown' | python3 -c 'import sys; txt=sys.stdin.read(); assert \"/api/v1/data-core\" in txt; print(\"data-core docs md len\", len(txt))'
  fi
"

echo "==> done: http://${HOST_ALIAS}:${PORT}/api/v1/analysis"
