# internal_eval_service_interface (v2.0)

面向业务方的**内部评测与流式聚类自动化服务**，挂载于弗吉尼亚 `5003` 端口（`/api/v1/internal-eval/*`），零 SQLite 双写，全量直连 `pg_data_core`（PG 16 + 多帧 Zstd）与 `1..N` 候选模型：

1. **Step 1 接收与排队**：极简 `POST /runs`（核心入参 `bench_key` + `candidates[]` 或单候选 `agent_id`、`base_url`、`description`、`count`），屏蔽全部 TaskManager 调度参数；支持服务端有界排队（`1` 并发 + 默认 `20` 排队，同日可多次发起无 `409`）。
2. **Step 2 自动抽题与固定题单**：直读 PG `bench_sets`/`bench_items`（首选传 `bench_key` 自动继承 `model`，支持 `count` 截取；也支持按 `model + count` 自动选 `tier` 及 `extra_traces` 合并），写入 `ab_targets` 并预建 `ab_candidate_cases`；支持显式 `source_mode="slice"` 零拷贝克隆 PG 历史基线。
3. **Step 3–4 服务端路由推理**：按服务端 `model -> default` 路由表创建单个并行 TaskManager 任务（`step.key = candidate_key`），消费 `<drop_root>/<run_id>/<task_id>/<candidate_key>.jsonl` 并每 15 分钟自动巡检恢复（`retry-recall`/`fill_missing`/`reset_failed`）。
4. **Step 5–6 流式评测、翻译、聚类与直写 PG**：单条样本完成 `prepare -> eval -> human_read`（失败软降级不阻塞 `ready`）`-> cluster`（`GOLD` 立即就绪）即 **Blob-First** 写 Zstd 并更新 PG `ab_candidate_cases`（递增 `change_seq`），5001/5002 实时直读。

## 目录结构

```text
internal_eval_service_interface/
├── README.md · deploy.sh · run.py
├── docs/
│   ├── 接入说明.md
│   ├── 拉数同事接口契约.md
│   └── 状态机与可视化字段.md
├── internal_eval/   # config, errors, store(PG+Memory), bench_sampler, task_manager, collectors, engines, compare, pipeline, api, mount
├── vendor/          # eval_harness_pkg & cluster_pkg
└── tests/           # 单元 + TaskManager + 流式 E2E + 统一鉴权回归
```

## 服务端配置（`/opt/internal_eval_service/internal_eval.env`，权限 `600`）

```bash
export AIME_DATA_ROOT=/mnt/aime_eval_ssd/1_aime
export INTERNAL_EVAL_WORK_ROOT=/opt/internal_eval_service/work
export INTERNAL_EVAL_GATEWAY_BASE_URL=http://10.217.220.51/ai-gateway/v1
export INTERNAL_EVAL_GATEWAY_API_KEY=<服务端密钥>
export INTERNAL_EVAL_MODEL=deepseek-v4.1-flash
export INTERNAL_EVAL_CLUSTER_MODEL=deepseek-v4.1-flash
export INTERNAL_EVAL_TASK_MANAGER_BASE_URL=http://10.217.216.85:8888/api/v1/task
export INTERNAL_EVAL_TASK_MANAGER_USER_ID=<白名单用户>
export INTERNAL_EVAL_TASK_MANAGER_TEMPLATE_TASK_ID=2740e85cb7b34909
export INTERNAL_EVAL_TASK_MANAGER_ONLINE_TEMPLATE_TASK_ID=d2f68436629c4ac9
export INTERNAL_EVAL_TM_ROUTES_JSON='{"default":{"template_task_id":"2740e85cb7b34909","concurrency_limit":10},"online":{"template_task_id":"d2f68436629c4ac9"}}'
export INTERNAL_EVAL_MAX_CONCURRENT_RUNS=1
export INTERNAL_EVAL_MAX_QUEUED_RUNS=20
export INTERNAL_EVAL_PAGE_BASE_URL=http://10.217.219.2:2476
export DATA_CORE_API_TOKENS='ro:<ro_tok>,rw:<rw_tok>,admin:<admin_tok>'
export DATA_CORE_ALLOW_LOCALHOST=true
```

## 本地测试

```bash
cd interfaces/internal_eval_service_interface && python3 -m unittest discover -s tests -v
```
