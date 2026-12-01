# internal_eval_service_interface (v2.1)

面向业务方的**内部评测与流式聚类自动化服务**，挂载于弗吉尼亚 `5003` 端口（`/api/v1/internal-eval/*`），直连 `pg_data_core`（PG 16 + 多帧 Zstd）与 `1..N` 候选模型：

- **显式轨道隔离**：`POST /runs` 强制选择 `eval_type`（当前枚举 `rsi` / `internal_eval`，可配置扩展），后端冷数据按 `ab_test/<model>/<eval_type>/<YYYY>/` 独立落盘，5001 看板「版本对比」上下分轨道独立时间线展示。
- **灵活过滤 + 确定性比例抽样**：支持 `filters`（`categories` `task/sub_task`、`severities` `P0..P4/GOLD`、`turn_type` `single/multi`）+ `ratio`（`(0, 1]`）+ `seed`（确定性复现）；`GET /filter-options` 动态暴露全量枚举与题池分布。
- **极简业务消费**：`GET /runs/{run_id}` 直接内嵌轻量 `summary`（通过率/P0-P1 率/Top5 问题/相对基线增减），`GET /runs/{run_id}/results?view=by_case` 按题聚合对比并支持 `?include_answer=true` 按需取回复原文。

## 文档入口

- **业务方对接（唯一对外手册，含全部枚举与示例）**：[`docs/业务接入指南.md`](docs/业务接入指南.md)（同时由 `GET /api/v1/internal-eval/docs/业务接入指南` 在线提供）
- **研发与运维参考（流水线、目录规范、TM 调度、迁移脚本）**：[`docs/服务架构与调度参考.md`](docs/服务架构与调度参考.md)

## 目录结构与本地测试

```text
internal_eval_service_interface/
├── README.md · deploy.sh · run.py
├── docs/            # 业务接入指南.md · 服务架构与调度参考.md
├── internal_eval/   # config, errors, store(PG+Memory), bench_sampler, task_manager, collectors, engines, compare, pipeline, api, mount
├── vendor/          # eval_harness_pkg & cluster_pkg
└── tests/           # 单元 + TaskManager + 流式 E2E + 统一鉴权回归
```

```bash
cd interfaces/internal_eval_service_interface && python3 -m unittest discover -s tests -v
```
