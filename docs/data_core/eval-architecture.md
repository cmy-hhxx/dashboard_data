# 评测体系总览与四层自动化架构

以 PostgreSQL 16 + 多帧 Zstd（`pg_data_core`）为唯一数据底座，统一驱动日常评测、聚类、预测评测、内部 AB 评测与评测评测（Eval-of-Eval）。

## 1. 四层与四仓职责

| 层级 | 对应仓库 | 核心职责 | 与 `pg_data_core` 交互 |
|---|---|---|---|
| **数据层** | `eval_data_server`（`pg_data_core`） | 唯一真源（26 表 + 3 视图）、Zstd 分包、看板/供数/内部评测 | HTTP `/api/v1/data-core/*` + `queries.py` |
| **评测层** | `eval_agent_harness` | 日常归因（`eval-runner data-core`）、人话翻译、评测评测回归 | `POST /inputs/claim`、`outputs`、`eval-eval/*` |
| **聚类层** | `cluster_algorithm` | L3 归类 + L4 下钻 + 整树发版（`pg_cluster.py`）；动态 Bench 由 `dynamic_bench/` 承接 | `POST /clusters/{claim,bind,fail,publish}`、`benches/*` |
| **预测层** | `forecastX` | 独立旁路预测题筛题、目标抽取、到期行情回填与错因归因（见 [forecast-layer.md](../forecast_layer/forecast-layer.md)） | `GET /forecasts/{inputs,items}`、`POST /forecasts/{inputs/content,items}` |

> 边界：本架构覆盖 **AIME（弗吉尼亚）** 全量 PG-Native 链路；**问财（乌兰察布）**继续运行既有文件/SQLite 通道（含 `4_forecast/wencai/`），不强迁。

## 2. 四条核心自动化闭环

### 2.1 评测层 + 聚类层（日常评测 Daily Eval）

```text
数据抓取 / scripts/ingest_litefusion.py
  └─ POST /inputs (1..500 批量准入校验 + 去重 + Blob-First Zstd 落盘)
       ├─> 评测层: POST /inputs/claim -> 归因 -> POST /outputs (保留真实 evaluator_version)
       │     └─> 人话旁路: GET /human-read/pending -> POST /human-read
       ├─> 聚类层: POST /clusters/claim (L3/L4) -> POST /clusters/bind / fail -> /clusters/publish
       ├─> 意图补全: GET /categories/pending -> 埋点接口 -> POST /categories (done/empty)
       └─> 消费层: 5001 看板 (pg_backend.py)、5002 详情、5003 供数 (/api/v1/analysis/*)
```

### 2.2 预测层（Forecast Eval — 纯供数 + 幂等回写）

```text
eval_inputs (意图回填完成或超 120m 自动放行)
  └─> GET /forecasts/inputs (轻量元数据) + POST /forecasts/inputs/content (按需取 final_answer)
       └─> forecastX 内部筛题 / 抽目标 / 到期行情核验与判定
            ├─> POST /forecasts/items (统一幂等 upsert: skipped|no_forecast|unverifiable|pending|unresolved|revealed)
            ├─> GET /forecasts/items?statuses=pending,unresolved&due_before=<今日>&include_detail=true (每日到期回查)
            └─> Data Core 自动刷新日快照 (forecast_daily_snapshots) -> 看板「预测体系」与「预测数据」直出
```

### 2.3 内部评测（Internal Eval / Multi-Candidate AB）

1. 业务方触发 `POST /api/v1/internal-eval/runs`（支持 `1..N` 候选模型与动态模型名）。
2. 从 PG `bench_sets` / `bench_items` 抽题（可选合并 `extra_traces`），经 TaskManager 拉取候选回答。
3. 隔离的 `eval_harness_pkg` / `cluster_pkg` 实时归因、翻译与聚类，结果落 Zstd 并同步 `ab_*` 6 张表（`/ab/rounds*`）。

### 2.4 评测评测（Eval-of-Eval）

每次评测器（`evaluator_version`）迭代前注册版本并跑 `eval_regression_sets`（`badcase` + `goldencase`）与 K 次重复试次，经 `POST /eval-eval/runs/<id>/trials` 自动产出 **评级一致率 / 证据闭环 / 问题准确率 / 重复一致率** 与门禁结论（见 [eval-of-eval.md](../eval_layer/eval-of-eval.md)）。
