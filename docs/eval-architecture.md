# 评测体系总览与三层自动化架构

以 PostgreSQL 16 + 多帧 Zstd（`pg_data_core`）为唯一数据底座，统一驱动日常评测、内部 AB 评测与评测评测（Eval-of-Eval）。

## 1. 三层与三仓职责

| 层级 | 对应仓库 | 核心职责 | 与 `pg_data_core` 交互 |
|---|---|---|---|
| **数据层** | `eval_data_server`（`pg_data_core`） | 唯一真源（23 表 + 3 视图）、Zstd 分包、看板/供数/内部评测 | HTTP `/api/v1/data-core/*` + `queries.py` |
| **评测层** | `eval_agent_harness` | 日常归因 (`eval-runner data-core`)、人话翻译、评测评测回归 | `POST /inputs/claim`、`outputs`、`eval-eval/*` |
| **聚类层** | `cluster_algorithm` | L3 归类 + L4 下钻 + 整树发版（`pg_cluster.py`） | `POST /clusters/{claim,bind,fail,publish}` |

> 边界：本架构覆盖 **AIME（弗吉尼亚）** 全量 PG-Native 链路；**问财（乌兰察布）**继续运行既有文件/SQLite 通道，不强迁。

## 2. 三条核心自动化闭环

### 2.1 日常评测（Daily Eval）

```text
数据抓取 / scripts/ingest_litefusion.py
  └─ POST /inputs (1..500 批量准入校验 + 去重 + Blob-First Zstd 落盘)
       ├─> 评测层: POST /inputs/claim -> 归因 -> POST /outputs (保留真实 evaluator_version)
       │     └─> 人话旁路: GET /human-read/pending -> POST /human-read
       ├─> 聚类层: POST /clusters/claim (L3/L4) -> POST /clusters/bind / fail -> /clusters/publish
       ├─> 意图补全: GET /categories/pending -> 埋点接口 -> POST /categories (done/empty)
       └─> 消费层: GET /status/traces*, /query/{overview,intents,clusters,traces,speed}, /detail/*
```

### 2.2 内部评测（Internal Eval / Multi-Candidate AB）

1. 业务方触发 `POST /api/v1/internal-eval/runs`（支持 `1..N` 候选模型与动态模型名）。
2. 从 PG `bench_sets` / `bench_items` 抽题（可选合并 `extra_traces`）。
3. 通过 TaskManager 拉取候选回答，由隔离的 `eval_harness_pkg` / `cluster_pkg` 实时归因、翻译与聚类。
4. 结果落盘 Zstd 并同步 `ab_*` 6 张表（`/ab/rounds*`），接口流式返回增量结果、对比矩阵与详情跳转。

### 2.3 评测评测（Eval-of-Eval）

每次评测器（`evaluator_version`）迭代前，注册版本并跑 `eval_regression_sets`（`badcase` + `goldencase`）与 K 次重复试次，通过 `POST /eval-eval/runs/<id>/trials` 自动产出 **评级一致率 / 证据闭环 / 问题准确率 / 重复一致率** 与门禁结论（详情见 [eval-of-eval.md](eval-of-eval.md)）。

## 3. 本轮已收口的关键缺口

- **入库与校验前置**：`POST /inputs` 升级单事务批量 `append_frames_batch`，前置拦截缺 `trace_id` / 超长消息毒丸；新增 `scripts/ingest_litefusion.py`。
- **状态机闭环**：`eval_inputs.eval_status` 显式拆分 `retrying`；`eval_problems` 新增 `cluster_status` 租约与 `unregistered` 隔离；修复 `/outputs` 默认 `"v1"` 覆盖 `evaluator_version` 的 Bug。
- **全链路查询与解耦**：新增 `queries.py`、`/status/traces*`、`/categories/pending`、`/clusters/{claim,fail,requeue,publish,trees}`、`/benches/*`、`/ab/*` 与 `/eval-eval/*`，解除 `ab_rounds` 与 `writers` 的模型硬编码。
