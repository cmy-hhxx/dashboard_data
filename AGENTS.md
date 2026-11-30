# eval_data_server 工作区说明

## 部署拓扑

- **乌兰察布（问财）**：5001 看板（对外 `2768`）、5002 页面接口（`2833`）、5003 供数（`dataset=wencai_eval`），数据根 `/mnt/fin_bench/code_and_clean_data/datasets`。
- **弗吉尼亚（AIME）**：5001 看板（对外 `2475`）、5002 页面接口（`2476`）、5003 供数/内部评测/Data Core（`2477`，`dataset=aime_eval` + `/api/v1/internal-eval/*` + `/api/v1/data-core/*`），数据根 `/mnt/aime_eval_ssd`。

## 文档规范（硬约束）

- **单篇文档严格 ≤ 100 行**（新增或修改任何 `.md` 文档前必须核对行数，超限即精简或拆分）。
- **言简意赅、逻辑严谨**：只写当前生效的架构、接口、口径与操作；**禁止**保留巡检流水账、一次性故障实录或过期数据快照。
- **目录分类**：新增文档按职责放入 `docs/{data_core,eval_layer,cluster_layer,forecast_layer,dashboard_ops}/`，并同步更新 `docs/README.md`。

## 文档入口（总目录 `docs/README.md`）

- **数据底座（`docs/data_core/`）**：`eval-architecture.md`、`pg-data-core.md`、`接口使用指南.md`、`data-server.md`、`aime-input-packaging.md`、`用户KYC库.md`
- **评测层（`docs/eval_layer/`）**：`eval-of-eval.md`、`数据推理.md`、内部评测 `interfaces/internal_eval_service_interface/README.md`
- **聚类层（`docs/cluster_layer/`）**：`migration-roadmap.md`、动态 Bench `dynamic_bench/README.md`
- **预测层（`docs/forecast_layer/`）**：`forecast-layer.md`（供数/回写契约）、`prediction-data.md`（看板卡片协议）
- **看板与运维（`docs/dashboard_ops/`）**：看板内部 `handoff.md`、`design-principles.md`、`dashboard-deployment.md`、`virginia-restart.md`
- **测试与发布**：`scripts/run_tests.sh`（服务器上跑）；各服务发布用对应目录 `deploy.sh`。
