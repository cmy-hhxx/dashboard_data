# eval_data_server 工作区说明

## 部署拓扑

- **乌兰察布（问财）**：5001 看板（对外 `2768`）、5002 页面接口（`2833`）、5003 供数（`dataset=wencai_eval`），数据根 `/mnt/fin_bench/code_and_clean_data/datasets`。
- **弗吉尼亚（AIME）**：5001 看板（对外 `2475`）、5002 页面接口（`2476`）、5003 供数/内部评测/Data Core（`2477`，`dataset=aime_eval` + `/api/v1/internal-eval/*` + `/api/v1/data-core/*`），数据根 `/mnt/aime_eval_ssd`。

## 文档规范（硬约束）

- **单篇文档严格 ≤ 100 行**（新增或修改任何 `.md` 文档前必须核对行数，超限即精简或拆分）。
- **言简意赅、逻辑严谨**：只写当前生效的架构、接口、口径与操作；**禁止**保留巡检流水账、一次性故障实录或过期数据快照。

## 文档入口（按层级与模块）

- **数据底座（Data Core）**
  - 四层架构总览：`docs/eval-architecture.md`
  - AIME PG 16 + 多帧 Zstd 内核：`docs/pg-data-core.md`（源码 `pg_data_core/`）
  - 5003 供数与 5002 页面速查：`docs/接口使用指南.md`
  - 弗吉尼亚数据根与字段：`docs/data-server.md`、用户 KYC 库：`docs/用户KYC库.md`
- **评测层**：评测评测规范 `docs/eval-of-eval.md`、内部评测 `interfaces/internal_eval_service_interface/README.md`、推理接口 `docs/数据推理.md`
- **聚类层与动态 Bench**：PG-Native 动态 Bench `dynamic_bench/README.md`、非 PG 迁移清理 `docs/migration-roadmap.md`
- **预测层**：AIME 供数与回写契约 `docs/forecast-layer.md`、看板预测卡片协议 `docs/prediction-data.md`
- **看板内部与部署**：看板开发与内部架构 `handoff.md`、视觉规范 `docs/design-principles.md`、部署守护 `docs/dashboard-deployment.md`、弗吉尼亚重建 `docs/virginia-restart.md`
- **测试与发布**：`scripts/run_tests.sh`（服务器上跑）；各服务发布用对应目录 `deploy.sh`。
