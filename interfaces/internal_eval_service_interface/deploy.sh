#!/usr/bin/env bash
# 部署 internal_eval_service_interface (v2.0 PG-native) 到弗吉尼亚 /opt/internal_eval_service，
# 同步更新 5003 挂载代码、执行 PG 迁移并重启 5003，最后完成健康检查与接口冒烟验证。
set -euo pipefail

cd "$(dirname "$0")"

HOST_ALIAS="${EVAL_DEPLOY_HOST:-aime_rsi_data}"
REMOTE="${INTERNAL_EVAL_REMOTE:-/opt/internal_eval_service}"
ANALYSIS_REMOTE="${EVAL_DEPLOY_REMOTE:-/opt/eval_analysis}"
PG_CORE_REMOTE="${PG_DATA_CORE_REMOTE:-/opt/pg_data_core}"
PORT="${PORT:-5003}"

SSH_OPTS=(-o ConnectTimeout=20)
if [ -n "${EVAL_DEPLOY_PORT:-}" ]; then SSH_OPTS+=(-p "$EVAL_DEPLOY_PORT"); fi
if [ -n "${EVAL_DEPLOY_KEY:-}" ]; then SSH_OPTS+=(-i "$EVAL_DEPLOY_KEY"); fi
ssh() { command ssh "${SSH_OPTS[@]}" "$@"; }

echo "==> 1) rsync internal_eval_service_interface -> ${HOST_ALIAS}:${REMOTE}"
ssh "$HOST_ALIAS" "mkdir -p '${REMOTE}'"
rsync -az --delete -e "ssh ${SSH_OPTS[*]}" \
  --exclude '.git' \
  --exclude 'internal_eval.env' \
  --exclude '*.env' \
  --exclude 'tm_routes.json' \
  --exclude 'logs' \
  --exclude 'work' \
  --exclude '__pycache__' \
  --exclude '*.pyc' \
  --exclude '.DS_Store' \
  ./ "${HOST_ALIAS}:${REMOTE}/"

echo "==> 2) 同步 5003 eval_data_interface 挂载代码 -> ${HOST_ALIAS}:${ANALYSIS_REMOTE}"
rsync -az -e "ssh ${SSH_OPTS[*]}" \
  --exclude '.git' \
  --exclude 'state' \
  --exclude 'logs' \
  --exclude 'server.pid' \
  --exclude 'deploy.env' \
  --exclude '__pycache__' \
  --exclude '*.pyc' \
  --exclude '.DS_Store' \
  ../eval_data_interface/ "${HOST_ALIAS}:${ANALYSIS_REMOTE}/"

echo "==> 3) 执行 PG 迁移 (含 0007_ab_runtime_indexes) 并重启 5003 服务"
ssh "$HOST_ALIAS" "PYTHONPATH='${PG_CORE_REMOTE}' python3 -m pg_data_core.writers migrate || true"
ssh "$HOST_ALIAS" "cd '${ANALYSIS_REMOTE}' && { [ ! -f deploy.env ] || . ./deploy.env; } && export INTERNAL_EVAL_SERVICE_DIR='${REMOTE}' && chmod +x start.sh stop.sh && ./stop.sh && PORT=${PORT} WAIT_SECONDS=${WAIT_SECONDS:-1800} ./start.sh"

echo "==> 4) 冒烟验收：/api/v1/analysis + /api/v1/internal-eval (v2.0)"
ssh "$HOST_ALIAS" "PORT='${PORT}' python3 - <<'PY'
import json, os, urllib.request

base = 'http://127.0.0.1:' + os.environ['PORT']
def fetch(path):
    with urllib.request.urlopen(base + path, timeout=10) as resp:
        return resp.status, json.loads(resp.read().decode('utf-8'))

st, h = fetch('/healthz')
assert st == 200 and h.get('ok'), (st, h)
print('analysis healthz ok:', h['ok'])

st, ih = fetch('/api/v1/internal-eval/healthz')
assert st == 200 and ih['data']['ok'], (st, ih)
icfg = ih['data']['config']
print('internal-eval healthz ok:', ih['data']['ok'], 'backend:', icfg.get('storage_backend'), 'auth:', icfg.get('auth_scheme'))

st_d, docs = fetch('/api/v1/internal-eval/docs')
assert st_d == 200, (st_d, docs)
print('internal-eval docs:', [x['name'] for x in docs['data']['docs']])

st_r, runs = fetch('/api/v1/internal-eval/runs?limit=5')
assert st_r == 200, (st_r, runs)
print('internal-eval runs total:', runs['data']['total'])
PY"

echo "==> done: http://${HOST_ALIAS}:${PORT}/api/v1/internal-eval"
