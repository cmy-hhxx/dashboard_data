#!/usr/bin/env bash
# Step 4 意图标签补全守护循环（PG 16 + 5003 Data Core HTTP 模式，只用埋点接口）
#   每 24 小时（每 3 轮的第 1 轮）：补全 2026-08-01 以来全部未标注 trace
#   每 8 小时（另两轮）：只补最近 7 天未标注 trace
# 用法: aime_backfill_category_loop.sh [loop|once|start|status|stop]
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BASE=/mnt/aime_eval_ssd
DIR="$HERE"
[ -f "$DIR/aime_backfill_category_api.py" ] || DIR="$BASE/code/3_scripts"
CACHE="$BASE/code/3_scripts/cache/aime_backfill_category"
LOG="$CACHE/loop.log"
SESSION="${CAT_SESSION:-cat-backfill-aime}"
INTERVAL="${CAT_INTERVAL:-28800}"
DATA_CORE_URL="${DATA_CORE_URL:-http://127.0.0.1:5003}"
export DATA_CORE_URL
mkdir -p "$CACHE"

run_once() {
  local mode="${1:-inc}"
  local ts
  ts=$(date '+%F %T')
  if [ "$mode" = "full" ]; then
    echo "[$ts] ==== 全量补未标注 trace（PG HTTP, since=2026-08-01）===="
    python3 "$DIR/aime_backfill_category_api.py" --local --pg --since 2026-08-01 --data-core-url "$DATA_CORE_URL" 2>&1
  else
    echo "[$ts] ==== 增量补近 7 天未标注 trace（PG HTTP）===="
    python3 "$DIR/aime_backfill_category_api.py" --local --pg --days 7 --data-core-url "$DATA_CORE_URL" 2>&1
  fi
}

case "${1:-loop}" in
  once)
    exec 9>"$CACHE/loop.lock"
    flock -n 9 || { echo "$(date '+%F %T') 另一个 loop 在跑，退出" >&2; exit 0; }
    run_once "${2:-full}" | tee -a "$LOG"
    ;;
  loop)
    exec 9>"$CACHE/loop.lock"
    flock -n 9 || { echo "$(date '+%F %T') 另一个 loop 在跑，退出" >&2; exit 0; }
    ROUND=1
    while true; do
      if [ $((ROUND % 3)) -eq 1 ]; then
        run_once full
      else
        run_once inc
      fi
      ROUND=$((ROUND + 1))
      sleep "$INTERVAL" 9>&-
    done
    ;;
  start)
    if tmux has-session -t "$SESSION" 2>/dev/null; then
      echo "already running: $SESSION"
      exit 0
    fi
    tmux new-session -d -s "$SESSION" "bash '$HERE/$(basename "${BASH_SOURCE[0]}")' loop >> '$LOG' 2>&1"
    echo "started tmux '$SESSION' (interval=${INTERVAL}s, log=$LOG)"
    ;;
  status)
    if tmux has-session -t "$SESSION" 2>/dev/null; then
      echo "running: $SESSION"
      tail -n 15 "$LOG" 2>/dev/null || true
    else
      echo "not running: $SESSION"
    fi
    ;;
  stop)
    tmux kill-session -t "$SESSION" 2>/dev/null && echo "stopped: $SESSION" || echo "not running: $SESSION"
    ;;
  *)
    echo "Usage: $0 {loop|once|start|status|stop}" >&2
    exit 1
    ;;
esac
