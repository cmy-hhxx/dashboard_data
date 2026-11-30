# `dynamic_bench` 迁移与非 PG 旧代码清理路线

## 1. PG-Native `dynamic_bench` 架构（已迁移并上线弗吉尼亚）

独立模块位于 `dynamic_bench/`（部署 `/opt/dynamic_bench`，守护 `tmux dynamic-bench-aime`），已替代 `cluster_algorithm/bench_module/` 与静态 `3_dynamic_bench/*.jsonl` 副本：

1. **主池与抽档（PG-Native）**：
   - 直连 PG 查询 `eval_inputs`（`eval_status='evaluated'` & `has_input_blob`）关联 `users(is_real=TRUE)` / `eval_outputs(is_latest)` / `eval_problems`（仅纳管 `GOLD` 与全部问题具备合法 `S*.M*.*` L3/L4 叶子的样本）及 `cluster_trees/cluster_nodes`。
   - 保持既有抽样不变式：`tier_500 ⊆ tier_1000 ⊆ tier_5000 ⊆ tier_10000`、`min_tier` 单调 `rank`、长上下文 `>= 65536` 分流 `long`、确定性哈希 `md5(seed\x1ftrace_id)`、配额（golden 20% + P0 cap 25% + P1:P2:P3:P4 = 4:3:2:1）与维度覆盖度校验。
   - 结果通过 `POST /api/v1/data-core/benches/publish`（gzip）写入 PG `bench_sets` / `bench_items`。
2. **按需流式导出**：外部推理需要文件时，通过 `dynamic_bench export`（`GET /benches/<key>/items?include_payload=true` + Zstd `pread`）实时拼接完整 `messages`，不再预存静态 JSONL。
3. **看板与内部评测消费**：5001 看板直读 PG `bench_sets`/`bench_items`；`internal_eval`（`sample_bench_targets_pg`）从 PG 抽题并收敛至 Data Core HTTP。

## 2. 跨仓非 PG 过期代码整合与清理清单

> **原则**：**问财（乌兰察布）**文件模式通道保留不动；**AIME（弗吉尼亚）**全面收敛至 PG 16 + `pg_data_core` HTTP（Phase 1 迁移 `0004`/`0005` 已在弗吉尼亚生效）。

| 仓库 | 模块 / 文件 | 现状与处理方案 |
|---|---|---|
| `eval_data_server` | `dynamic_bench/` | **已上线**；彻底取代扫描 JSONL 的 `bench_module` |
| `eval_data_server` | `human_read_module/` | 弗吉尼亚已停用；当前由 `dashboard/tests/test_human_read_overlay.py` 引用，待单测解耦后删除 |
| `eval_data_server` | `dashboard/bench_dynamic.py` | 仅问财文件模式与回退兼容使用，暂时保留 |
| `eval_data_server` | `scripts/aime_backfill_category*.py` | `--pg` 主循环已切换为 Data Core HTTP；字节级旧文件改写逻辑待确认无补录后清理 |
| `eval_data_server` | `pg_data_core/etl/migrate_*.py` | 一次性历史迁移已完成；保留作容灾参照，不再作为日常入口 |
| `eval_data_server` | `interfaces/internal_eval_service_interface/internal_eval/pg_ab_sync.py` | 下一步收口改调 `POST /ab/rounds*` 与 `GET /benches/*`，消除直写 SQL |
| `eval_data_server` | `dashboard/build.py`、`analysis_api/store.py` | **保留**（服务问财 `wencai_eval` 文件/SQLite 通道） |
| `eval_agent_harness` | `scripts/va-orchestrator/` | 已切 `data-core` 模式（旧 chunk/merger 已删）；新增对接 `/eval-eval/*` 回归跑批 |
| `cluster_algorithm` | `bin/pg_cluster.py` | 下一步将 SQL 直连与 `writers` 子进程调用切换为 HTTP `/clusters/{claim,bind,fail,publish,trees}` |
| `cluster_algorithm` | `bench_module/` | 已迁入 `eval_data_server/dynamic_bench/`；确认无引用后从聚类仓删除 |
| `cluster_algorithm` | `bin/run_trees.sh`、`bin/cluster.py` 等文件流水线 | 仅保留给问财通道（`channel_daemon.sh wencai`），不再用于 AIME |
