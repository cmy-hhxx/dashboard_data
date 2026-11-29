#!/usr/bin/env bash
# AIME PG-Native Dynamic Bench daily refresh daemon (tmux `dynamic-bench-aime`).
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(dirname "$HERE")"
export PYTHONPATH="${HERE}:${ROOT}:${PG_DATA_CORE_PATH:-/opt/pg_data_core}:${PYTHONPATH:-}"
[ -f "${AIME_PG_SECRETS_FILE:-/opt/pg_data_core/.pg_secrets.env}" ] && {
  set -a
  . "${AIME_PG_SECRETS_FILE:-/opt/pg_data_core/.pg_secrets.env}"
  set +a
}
export AIME_DATA_ROOT="${AIME_DATA_ROOT:-/mnt/aime_eval_ssd/1_aime}"

SESSION="${BENCH_SESSION:-dynamic-bench-aime}"
INTERVAL="${BENCH_INTERVAL:-86400}"
LOG_DIR="${BENCH_LOG_DIR:-/opt/dynamic_bench/logs}"
LOG="${LOG_DIR}/dynamic_bench.log"
API_URL="${DATA_CORE_API_URL:-http://127.0.0.1:5003}"

refresh_once() {
  mkdir -p "$LOG_DIR"
  echo "=== $(date '+%Y-%m-%dT%H:%M:%S%z') build start ===" >> "$LOG"
  python3 -m dynamic_bench build --api-url "$API_URL" >> "$LOG" 2>&1
  echo "=== $(date '+%Y-%m-%dT%H:%M:%S%z') rc=$? ===" >> "$LOG"
}

case "${1:-once}" in
  once)
    refresh_once
    tail -n 20 "$LOG"
    ;;
  loop)
    while true; do
      refresh_once
      sleep "$INTERVAL"
    done
    ;;
  start)
    if tmux has-session -t "$SESSION" 2>/dev/null; then
      echo "already running: tmux attach -t $SESSION"
      exit 0
    fi
    tmux new-session -d -s "$SESSION" "bash '$HERE/daemon.sh' loop"
    echo "started tmux '$SESSION' (interval=${INTERVAL}s, log=$LOG)"
    ;;
  status)
    if tmux has-session -t "$SESSION" 2>/dev/null; then
      echo "running: $SESSION"
      tail -n 10 "$LOG" 2>/dev/null || true
    else
      echo "not running: $SESSION"
    fi
    ;;
  stop)
    tmux kill-session -t "$SESSION" 2>/dev/null && echo "stopped: $SESSION" || echo "not running: $SESSION"
    ;;
  *)
    echo "Usage: $0 {once|loop|start|status|stop}" >&2
    exit 1
    ;;
esac
