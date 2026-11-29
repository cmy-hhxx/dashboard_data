#!/usr/bin/env bash
# 分类字段补数循环（PG 16 + 5003 Data Core HTTP 模式，只用埋点接口）
#   每 24 小时（每 3 轮的第 1 轮）：补全 2026-09-01 以来全部未标注 trace
#   每 8 小时（另两轮）：只补最近 7 天未标注 trace
set -uo pipefail
BASE=/mnt/aime_eval_ssd
DIR=$BASE/code/3_scripts
CACHE=$DIR/cache/aime_backfill_category
mkdir -p "$CACHE"
exec 9>"$CACHE/loop.lock"
flock -n 9 || { echo "$(date '+%F %T') 另一个 loop 在跑，退出" >&2; exit 0; }
ROUND=1
while true; do
  TS=$(date '+%F %T')
  if [ $((ROUND % 3)) -eq 1 ]; then
    echo "[$TS] ==== 第 $ROUND 轮（PG HTTP）：全量补未标注 trace ===="
    python3 "$DIR/aime_backfill_category_api.py" --local --pg --since 2026-09-01 2>&1 | tail -5
  else
    echo "[$TS] ==== 第 $ROUND 轮（PG HTTP）：增量补近 7 天未标注 trace ===="
    python3 "$DIR/aime_backfill_category_api.py" --local --pg --days 7 2>&1 | tail -5
  fi
  ROUND=$((ROUND+1))
  sleep 28800 9>&-
done
