#!/usr/bin/env bash
# Deploy PG-Native dynamic_bench to /opt/dynamic_bench on aime_rsi_data.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HOST="${EVAL_DEPLOY_HOST:-${AIME_SSH_HOST:-aime_rsi_data}}"
PORT="${EVAL_DEPLOY_PORT:-${AIME_SSH_PORT:-}}"
KEY="${EVAL_DEPLOY_KEY:-${AIME_SSH_KEY:-}}"
REMOTE_DIR="/opt/dynamic_bench"

SSH_OPTS=(-o ConnectTimeout=10 -o StrictHostKeyChecking=no)
[ -n "${PORT}" ] && SSH_OPTS+=(-p "${PORT}")
[ -n "${KEY}" ] && SSH_OPTS+=(-i "${KEY}")

ssh "${SSH_OPTS[@]}" "${HOST}" "mkdir -p '${REMOTE_DIR}/dynamic_bench' '${REMOTE_DIR}/logs'"

rsync -az --delete \
  --exclude '__pycache__/' \
  --exclude '*.pyc' \
  -e "ssh ${SSH_OPTS[*]}" \
  "${HERE}/" "${HOST}:${REMOTE_DIR}/dynamic_bench/"

ssh "${SSH_OPTS[@]}" "${HOST}" "
ln -sfn '${REMOTE_DIR}/dynamic_bench/daemon.sh' '${REMOTE_DIR}/daemon.sh'
chmod +x '${REMOTE_DIR}/dynamic_bench/daemon.sh'
echo '[deploy] synced dynamic_bench to ${REMOTE_DIR}'
"
