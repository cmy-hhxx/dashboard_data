# AIME PostgreSQL 16 + 多帧 Zstd 数据内核

弗吉尼亚实例（`10.217.219.2:2473`）的统一数据存储与接口底座：本地 `/opt/pgdata` 运行单实例 PostgreSQL 16，冷数据以 Append-Only 多帧 Zstd（`.jsonl.zst`，1 record = 1 frame）不可变分包落盘至 `/mnt/aime_eval_ssd/1_aime/`。

## 1. 架构与目录（权威根：`/mnt/aime_eval_ssd/1_aime`）

- **本地 PG 16**：`/opt/pgdata`（`--data-checksums`、`shared_buffers=4GB`、`wal_compression=zstd`、`archive_timeout=60s`），绝不放 CephFS、绝不双写。
- **代码与凭据**：源码 `pg_data_core/`，远端 `/opt/pg_data_core`；`scram-sha-256` 凭据仅存 `/opt/pg_data_core/.pg_secrets.env`（`600` 权限），`.runtime/pg_endpoint.json` 不含密码。
- **统一消费**：5001 看板、5002 详情页、5003 供数/内部评测/Data Core 全量基于 PG 16 + `pread`（同机重聚合复用 `pg_data_core.queries`，写入与跨服务工作流走 HTTP `/api/v1/data-core/*`）。

```text
/mnt/aime_eval_ssd/1_aime/
├── config/           # user_rules.json、releases.json
├── eval_input/       # <model>/<YYYY>/<MMDD>/part_0000.jsonl.zst（≤500 session/包，NY 业务日）
├── eval_output/      # <model>/<YYYY>/<MMDD>/{attribution,compact,human_read}_part_0000.jsonl.zst
├── cluster_tree/     # <model>/{current -> v<ver>_<date>/, v<ver>_<date>/}
├── references/       # Bench 标准答案库（<YYYY>/part_0000.jsonl.zst）
├── ab_test/          # <model>/<eval_type>/<YYYY>/<round_key>/<candidate_key>/*.jsonl.zst
├── eval_eval/        # regression_case/、eval_trial/ 多帧 Zstd 分包
├── forecast/         # <model>/<YYYY>/<MMDD>/part_0000.jsonl.zst（预测层透传明细）
└── .pg_backup/       # 近 3 天压缩 pg_basebackup（base/）+ 60s 压缩 WAL（wal/）
```

## 2. 数据库对象（`public`：26 表 + 3 物化视图；迁移 `0001..0009`）

- **公共底座（3）**：`pack_files`、`users`、`changes`（单调 `seq` + `db_epoch`，驱动 5003 `/changes`）。
- **日常主干（4）**：`eval_inputs`（`pending|claimed|retrying|evaluated|failed|skipped` + 意图回填列）、`eval_outputs`（`is_latest` 保留重评历史 + `eval_coverage`/`failed_components` 局部索引）、`eval_problems`（L1–L4 + `cluster_status` 租约状态机）、`human_read_overlays`。
- **聚类 / Bench / 标答（5）**：`cluster_trees`、`cluster_nodes`、`bench_sets`、`bench_items`、`bench_references`。
- **多权重 AB（6）**：`ab_rounds`（动态模型校验）、`ab_candidates`、`ab_targets`、`ab_candidate_cases`、`ab_candidate_problems`、`ab_run_events`。
- **评测评测（5）**：`evaluator_versions`、`eval_regression_sets`、`eval_regression_cases`、`eval_eval_runs`、`eval_eval_trials`。
- **预测层（3）**：`forecast_records`、`forecast_targets`、`forecast_daily_snapshots`（详见 [forecast-layer.md](../forecast_layer/forecast-layer.md)）。
- **物化视图（3，5 分钟 `CONCURRENTLY` 刷新）**：`stats_daily_overview`、`stats_daily_intent`、`stats_daily_cluster`。

## 3. 统一 HTTP 网关（`/api/v1/data-core/*`）与鉴权分级

- **鉴权**：`DATA_CORE_API_TOKENS` 支持 `ro:<tok>` / `rw:<tok>` / `admin:<tok>`（无前缀兼容为 `rw`；`127.0.0.1` 默认免鉴权）；在线文档 `GET /docs`（`?format=markdown`）与 `GET /health` 公开可读。
- **公共与查询（`ro`）**：`GET /monitor/summary`、`GET /detail/{id}`、`GET /detail/by-trace`、`GET /status/traces`、`POST /status/traces/batch`、`GET /query/{overview,intents,clusters,traces,speed}`、`POST /query/traces`。
- **日常流水线（`rw`）**：`POST /inputs`（批量准入）、`POST /inputs/{claim,heartbeat,release,fail,requeue}`、`POST /outputs`、`GET /human-read/pending`、`POST /human-read[/fail]`、`GET /categories/pending`、`POST /categories`、`POST /clusters/{claim,bind,fail,requeue}`、`GET /clusters/trees`。
- **预测层（`ro` 供数 / `rw` 回写）**：`GET /forecasts/{inputs,items,summary}`、`POST /forecasts/inputs/content`、`POST /forecasts/items`（`admin`：`POST /forecasts/snapshots/refresh`）。
- **Bench / AB / 评测评测（`ro` 读 / `rw` 写）**：`GET /benches[/references|/{key}|/{key}/items]`、`POST /benches/{publish,references}`、`GET /ab/rounds[/{key}|/{key}/cases]`、`POST /ab/rounds[/{key}/cases|/{key}/events]`、`GET /eval-eval/{versions,sets,sets/{k}/cases,runs,runs/{id},compare}`、`POST /eval-eval/{sets,sets/{k}/cases,runs,runs/{id}/trials}`。
- **管理运维（`admin`）**：`POST /inputs/delete`、`POST /clusters/publish`、`POST /eval-eval/versions`、`POST /reconcile`、`POST /views/refresh`。

## 4. 本地 CLI 与容灾闭环

- **CLI**（`PYTHONPATH=/opt/pg_data_core python3 -m pg_data_core.writers <cmd>`）：`migrate`、`ingest-inputs`、`export-pending`、`commit-outputs`、`sync-human-read`、`publish-cluster`、`sync-kyc`、`reconcile`。
- **部署与容灾**：`./pg_data_core/deploy.sh`；基备/演练 `pg_basebackup.sh` / `dr_drill.sh`；重建恢复 `pg_rebuild_restore.sh`。
- **写铁律**：**Blob-First**（先写多帧 Zstd + `fsync`，再提交 PG 事务更新 `committed_bytes`），配合 `reconcile_tails`（回放未提交尾帧 + 回收 Step 2/Step 3 过期租约）保证容器回滚零丢数。
