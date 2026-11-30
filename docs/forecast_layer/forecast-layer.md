# AIME 预测层（forecastX）Data Core 对接契约

> 定位：Data Core 只做 **供数 + 幂等回写落盘 + 看板直出**，不关心 `forecastX` 内部筛题、抽取、行情回填、判定与重试逻辑；`forecastX` 作为纯 HTTP Worker 对接（不直连 PG、不读磁盘）。问财继续走原有 `4_forecast/wencai/` 文件通道不变。

## 1. 接入信息与接口清单

- **Base URL**：`http://<virginia-5003>/api/v1/data-core`（鉴权：`Authorization: Bearer <token>` 或 `X-API-Key`；在线文档 `GET /docs?format=markdown`）。

| Method | Path | Role | 用途 |
|---|---|---|---|
| `GET` | `/forecasts/inputs` | `ro` | 增量供数：`since_input_id` / `day_from..day_to` / `models` / `only_unwritten=true` / `category_ready=true`（默认等意图回填，超 120 分钟自动放行）/ `include_answer=false` |
| `POST` | `/forecasts/inputs/content` | `ro` | 按 `input_ids` 或 `items:[{model,trace_id}]`（≤100）批量 `pread` 返回 `question_text` + `answer_text`（可选 `include_raw=true`） |
| `GET` | `/forecasts/items` | `ro` | 回查已写记录：支持 `statuses`、`due_before=YYYY-MM-DD`、`models`、`include_targets=true`、`include_detail=true`、`include_answer=true` |
| `POST` | `/forecasts/items` | `rw` | 统一幂等回写（1..200 条，按 `input_id` 或 `model+trace_id` upsert；`detail` 透传 Blob-First 落多帧 Zstd） |
| `GET` | `/forecasts/summary` | `ro` | 监控摘要：未写输入数、各模型状态分布、到期积压与准确率 |
| `POST` | `/forecasts/snapshots/refresh` | `admin` | 刷新日准确率快照（日常已由 5 分钟视图刷新自动触发，Worker 无需调用） |

## 2. 推荐 Worker 调用闭环

1. **扫新输入（轻量无 Blob I/O）**：循环调 `GET /forecasts/inputs?only_unwritten=true&limit=500&since_input_id=<cursor>`，拿到 `question_text`、`task_category`、`request_time` 等元数据做本地筛题。
2. **回写占位与候选题**：
   - 非预测题批量回写极简占位 `{input_id, status: "skipped"}`（保证 `only_unwritten` 精准与看板题库基数 `bank` 准确，不写 Zstd）；
   - 预测候选题调 `POST /forecasts/inputs/content` 取 `answer_text` 跑抽取，调 `POST /forecasts/items` 写回 `no_forecast` / `unverifiable` / `pending`（带 `answer_at`、`targets[]` 与任意中间态 `detail`）。
3. **每日到期核验**：调 `GET /forecasts/items?statuses=pending,unresolved&due_before=<今日北京时间>&include_detail=true&include_answer=true`，拉回已到期题及上次存入的 `detail` 与原回答，完成行情回填和判定后，再次调 `POST /forecasts/items` 覆盖写回 `revealed`（或 `unresolved`）。
4. **存量冷启动**：直接用 `day_from` 拉历史 `eval_inputs`，配合本地 `seed-cache` 复用旧缓存跑一遍即可，无需迁移旧 `4_forecast` 文件。

## 3. 回写契约（最小必填集 + 其余透传）

- **单条键**：`input_id`（优先）或 `model + trace_id`。
- **`status` 枚举**：`skipped` | `no_forecast` | `unverifiable` | `pending` | `unresolved` | `revealed`。
- **条件必填**：
  - `status="pending"`：必填 `answer_at`（`YYYY-MM-DD`，可省略若 `targets[].due_date` 已填，自动取最大值）；
  - `status="revealed"`：必填 `result`（`correct|wrong|undetermined`，可省略若 `targets[].verdict` 已填，自动按 `(hit+0.5*partial)/judged >= 0.5` 推导）；`result="wrong"` 时建议填 `error_cause`（`missing_data|stale_premise|horizon_mismatch|trend_extrapolation|reversal_misjudged|logic_leap|magnitude_miss|other`）与 `error_cause_note`。
- **看板标签（建议填写，未填自动降级为 `other`）**：`forecast_type`（`price_forecast_single|price_forecast_multi|index_or_sector_forecast|macro_or_commodity_forecast|earnings_or_event_forecast|other`）、`asset_class`（`a_share|hk|us|index|etf|option|bond|commodity|crypto|other`）、`horizon`（`1d|1w|1m|long`）、`premise_failed`、`score`、`quality_scores`、`extractor_version`、`judge_version`。
- **`targets[]`（更新时传即覆盖，不传保留旧值）**：`target_id`、`description`、`source`、`instrument{name,code,type,market}`、`metric`、`window{kind,phrase,start_date,end_date}`、`due_date`、`eligible`、`ineligible_reasons`、`prediction`、`truth{status,source,answer}`、`verdict`、`rule_verdict`、`error_note`。
- **`detail` / `extra`**：任意 JSON 对象，Data Core 不校验，按 Blob-First 存多帧 Zstd 并在 `GET /forecasts/items?include_detail=true` 原样返还。

```json
{
  "items": [
    {"input_id": 1001, "status": "skipped"},
    {
      "input_id": 1002,
      "status": "revealed",
      "forecast_type": "price_forecast_single",
      "asset_class": "us",
      "horizon": "1w",
      "answer_at": "2026-11-28",
      "result": "wrong",
      "score": 0.0,
      "error_cause": "trend_extrapolation",
      "error_cause_note": "高估动量延续",
      "targets": [
        {
          "target_id": "t1",
          "description": "NVDA 未来一周收涨",
          "instrument": {"name": "NVDA", "code": "NVDA.O", "type": "stock", "market": "US"},
          "metric": "direction",
          "start_date": "2026-11-24",
          "end_date": "2026-11-28",
          "due_date": "2026-11-29",
          "prediction": {"stance": "up"},
          "truth": {"status": "resolved", "source": "iFinD", "answer": "收跌 -2.1%"},
          "verdict": "miss"
        }
      ],
      "detail": {"schema": "forecastx.prediction/v1", "raw_extract": {}, "raw_judge": {}}
    }
  ]
}
```

## 4. 存储与看板消费

- PG 新增 3 表（迁移 `0006_forecast_layer.sql`）：`forecast_records`、`forecast_targets`、`forecast_daily_snapshots`；明细 Zstd 落 `/mnt/aime_eval_ssd/1_aime/forecast/<model>/<YYYY>/<MMDD>/part_0000.jsonl.zst`。
- AIME 看板 `dashboard/pg_backend.py` 直读 PG 渲染「预测体系」卡片与「预测数据」页，详情页按 `input_id` 走 `pread` 展示完整轨迹与顶部预测核验面板；日快照由 Data Core 定时视图刷新自动固化。
