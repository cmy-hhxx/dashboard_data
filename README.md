# eval_data_server

问财 / AIME 评测体系的**数据内核、看板、页面接口、供数接口与运维脚本**仓库。仓库只存代码与文档；真实数据与密钥（`datasets/`、`servers.conf`、`*.env`）均不入库。

## 部署分工

| 产品 | 服务器 | 存储模式 / 数据根 | 端口（看板 / 页面 / 供数） |
|---|---|---|---|
| **问财** | 乌兰察布 (`eval_data`) | 文件 + SQLite · `/mnt/fin_bench/code_and_clean_data/datasets` | 5001(`2768`) / 5002(`2833`) / 5003 |
| **AIME** | 弗吉尼亚 (`aime_rsi_data`) | PG 16 + 多帧 Zstd · `/mnt/aime_eval_ssd/1_aime` | 5001(`2475`) / 5002(`2476`) / 5003(`2477`) |

- 两套部署各自只构建本产品（`EVAL_PRODUCTS`），顶部切换自动跳转对方站点（`dashboard/config/sites.json`）。

## 目录结构

| 路径 | 职责 | 文档 |
|---|---|---|
| `pg_data_core/` | AIME 统一数据内核（PG 16 + 多帧 Zstd + `/api/v1/data-core/*` 网关） | [docs/data_core/pg-data-core.md](docs/data_core/pg-data-core.md) |
| `dynamic_bench/` | PG-Native 动态 Bench 抽样与按需流式导出（`/opt/dynamic_bench`） | [dynamic_bench/README.md](dynamic_bench/README.md) |
| `dashboard/` | 评测看板（原生 ES Modules + SVG；AIME 走 `pg_backend.py`，问财走 `build.py`） | [handoff.md](handoff.md) |
| `page_service/` | 5002 只读页面反代（样本详情 `/`、聚类矩阵 `/matrix/`、版本对比 `/compare/`） | [page_service/sample_details/README.md](page_service/sample_details/README.md) |
| `interfaces/eval_data_interface/` | 5003 对话分析供数接口 v2（`/api/v1/analysis/*`） | [interfaces/eval_data_interface/README.md](interfaces/eval_data_interface/README.md) |
| `interfaces/internal_eval_service_interface/` | 挂载于弗吉尼亚 5003 的多候选内部 AB 评测接口（`/api/v1/internal-eval/*`） | [interfaces/internal_eval_service_interface/README.md](interfaces/internal_eval_service_interface/README.md) |
| `scripts/` | 数据入库、打包、守护、容器恢复、KYC 同步与全仓测试 | [docs/dashboard_ops/dashboard-deployment.md](docs/dashboard_ops/dashboard-deployment.md) |

## 看板视图与核心口径

| 视图 | 路由 | 说明 |
|---|---|---|
| 数据看板 | `?view=data` | 数据量、评测量、聚类矩阵（含趋势与 A/B Test）、归因、聚类、预测体系、会话场 |
| 预测数据 | `?view=forecast` | 预测题核验列表与轨迹详情（AIME 直读 PG，问财读 `4_forecast/wencai/`） |
| 评测速度 | `?view=speed` | AIME 实时评测队列、吞吐与网关状态（仅弗吉尼亚可用） |
| 评测体系 | `?view=system` | 输入 → 压缩 → 归因 → 聚类链路与 golden Trace 证据闭环 |
| 具体样本 | `?view=samples` | 两栏工作台：召回列表 \| 轨迹 + 对话 + 归因（含证据连线，详情按需懒加载） |
| 版本对比 | `?view=compare` | A/B 固定题集多候选 / GPT 同题对比与核验 |

- **用户口径**：纯 ASCII 数字且 ≤ 10 位为真实用户，其余归测试账号（`user_rules.json` 可覆盖；5002/5003 仅对真实用户供数）。
- **视觉原则**：见 [docs/dashboard_ops/design-principles.md](docs/dashboard_ops/design-principles.md)。

## 常用命令

```bash
./dashboard/local_dev/start.sh                          # 本地启动看板（5001）
./pg_data_core/deploy.sh                                # 同步 AIME Data Core 到弗吉尼亚
EVAL_DEPLOY_HOST=aime_rsi_data ./interfaces/eval_data_interface/deploy.sh  # 发布弗吉尼亚 5003
EVAL_DEPLOY_HOST=aime_rsi_data ./dashboard/deploy.sh    # 发布弗吉尼亚 5001 看板（问财省去 HOST）
scripts/run_tests.sh                                    # 全仓测试（建议服务器执行）
```

## 文档总目录（[docs/README.md](docs/README.md)）

- **数据底座** `docs/data_core/`：[四层总览](docs/data_core/eval-architecture.md) · [PG 数据内核](docs/data_core/pg-data-core.md) · [5003/5002 指南](docs/data_core/接口使用指南.md) · [弗吉尼亚数据根](docs/data_core/data-server.md) · [用户 KYC 库](docs/data_core/用户KYC库.md)
- **评测层** `docs/eval_layer/`：[评测评测规范](docs/eval_layer/eval-of-eval.md) · [内部评测服务](interfaces/internal_eval_service_interface/README.md) · [TaskManager 推理](docs/eval_layer/数据推理.md)
- **聚类层** `docs/cluster_layer/`：[PG 动态 Bench](dynamic_bench/README.md) · [非 PG 迁移清理](docs/cluster_layer/migration-roadmap.md)
- **预测层** `docs/forecast_layer/`：[AIME 供数与回写契约](docs/forecast_layer/forecast-layer.md) · [看板预测卡片协议](docs/forecast_layer/prediction-data.md)
- **看板与运维** `docs/dashboard_ops/`：[看板内部与交接](handoff.md) · [视觉原则](docs/dashboard_ops/design-principles.md) · [部署与守护](docs/dashboard_ops/dashboard-deployment.md) · [弗吉尼亚重建](docs/dashboard_ops/virginia-restart.md)
