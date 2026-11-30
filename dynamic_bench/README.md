# AIME PG-Native Dynamic Bench (`dynamic_bench`)

独立 PG-Native 动态题池与分层抽样模块，替代原 `cluster_algorithm/bench_module/` 与静态 `3_dynamic_bench/*.jsonl` 副本。

## 核心口径

- **唯一真源**：直连 PG 16 读取 `eval_inputs`（`eval_status='evaluated'` & `has_input_blob`）关联 `users`（默认仅 `is_real=TRUE` 真实用户，可用 `--include-non-real` 排查对比）、`eval_outputs(is_latest)`、`eval_problems` 与 `cluster_trees/cluster_nodes`。
- **准入与去重**：保留 `GOLD` 与所有问题均有合法 `L3/L4` 叶子节点（`S*.M*.*`）的样本；全量拦截纯确认/选项/投票/碎片黑名单（保留真实金融短问句如 `给我K线`/`pe>100`/4–6 位标的代码）；多轮严格按 `turn_index > 1` 判定且须在 PG `eval_inputs` 按 `session_id` 可回溯前序轮次；按 `(model, norm_q, turn)` 去重，优先早期/多问题/重严重度代表。
- **分层配额与嵌套**：`total_tokens >= 65536` 分流 `long` 池；每档严格保持 `GOLD≈20%`、`P0<=25%`、`P1:P2:P3:P4=4:3:2:1`、每个 `L2` 机制至少 1 条、单多轮 `75:25`、确定性哈希 `md5(seed\x1ftrace_id)`，且 `tier_500 ⊂ tier_1000 ⊂ tier_5000 ⊂ tier_10000` 并按 `min_tier` 单调排序 `rank`。
- **发布与消费**：经 `POST /api/v1/data-core/benches/publish`（支持 gzip）落库 `<model>:pool`、`<model>:tier_<N>`、`<model>:tier_<M>_long`；看板与 `internal_eval` 直读 PG；需要文件时按需流式导出 Zstd 原文。

## 常用命令

```bash
PYTHONPATH=.:/opt/pg_data_core python3 -m dynamic_bench build --dry-run
PYTHONPATH=.:/opt/pg_data_core python3 -m dynamic_bench build
python3 -m dynamic_bench export --bench-key aime_expert:tier_500 --out /tmp/tier_500.jsonl --via http
bash /opt/dynamic_bench/daemon.sh {once|start|status|stop}
```
