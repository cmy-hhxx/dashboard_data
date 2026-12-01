# 文档总目录

按架构层级与职责分 5 个子目录组织（所有文档单篇严格 ≤ 100 行）：

## 1. 数据底座（[`data_core/`](data_core/)）

- [四层自动化架构总览](data_core/eval-architecture.md) — 数据层 · 评测层 · 聚类层 · 预测层分工与闭环
- [AIME PG 16 + 多帧 Zstd 内核](data_core/pg-data-core.md) — 26 表 + 3 视图、Zstd 分包与 `/api/v1/data-core/*` 网关
- [5003 供数与 5002 页面指南](data_core/接口使用指南.md) — `/api/v1/analysis/*` 供数口径与 5002 跳转
- [弗吉尼亚数据根与字段](data_core/data-server.md) — `/mnt/aime_eval_ssd` 目录布局与环境变量
- [AIME 输入输出打包规范](data_core/aime-input-packaging.md) — `pack_aime_io.sh` 常规打包约定
- [用户 KYC 画像库](data_core/用户KYC库.md) — SQLite KYC 画像同步与 PG `users` 摘要

## 2. 评测层（[`eval_layer/`](eval_layer/)）

- [评测评测（Eval-of-Eval）规范](eval_layer/eval-of-eval.md) — 4 项核心指标、回归集与发布门禁
- [TaskManager 推理接口](eval_layer/数据推理.md) — 内部 AB 推理任务调度与落盘协议
- 内部评测服务：[`业务接入指南`](../interfaces/internal_eval_service_interface/docs/业务接入指南.md) · [`服务架构与调度参考`](../interfaces/internal_eval_service_interface/docs/服务架构与调度参考.md) · [`模块总览`](../interfaces/internal_eval_service_interface/README.md)

## 3. 聚类层与动态 Bench（[`cluster_layer/`](cluster_layer/)）

- [PG 动态 Bench 与非 PG 迁移清理](cluster_layer/migration-roadmap.md) — 跨仓 PG 化收敛与旧通道清理清单
- 动态 Bench 模块说明：[`../dynamic_bench/README.md`](../dynamic_bench/README.md)

## 4. 预测层（[`forecast_layer/`](forecast_layer/)）

- [AIME 预测层 Data Core 契约](forecast_layer/forecast-layer.md) — 给 `forecastX` 的供数、回查与幂等回写接口（HTTP Worker）
- [看板预测体系卡片协议](forecast_layer/prediction-data.md) — 看板卡片与 `?view=forecast` 页面数据格式（AIME PG / 问财文件）

## 5. 看板内部与部署运维（[`dashboard_ops/`](dashboard_ops/)）

- 看板开发交接与内部架构：[`../handoff.md`](../handoff.md)
- [看板视觉设计原则](dashboard_ops/design-principles.md) — 色彩、排版、图表与动效约束
- [双机部署与守护](dashboard_ops/dashboard-deployment.md) — 乌兰/弗吉尼亚端口、SSH 复用与守护脚本
- [弗吉尼亚容器重建恢复](dashboard_ops/virginia-restart.md) — 容器回滚后的快速恢复流程
