# 看板开发交接与内部架构

## 1. 启动与验证

```bash
./dashboard/local_dev/start.sh      # 重建并监听 http://127.0.0.1:5001/
./dashboard/local_dev/refresh.sh    # 数据更新后重建（EVAL_DATASETS 可覆盖数据源）
./dashboard/local_dev/stop.sh
curl -s http://127.0.0.1:5001/healthz
scripts/run_tests.sh dashboard      # 全套单测（建议在服务器执行）
for f in dashboard/static/js/*.js; do node --input-type=module --check < "$f" || break; done
```

前端无打包器（原生 ES Modules + 手写 CSS + 内置 `vendor/lightweight-charts`），改完 `static/` 直接刷新；验收覆盖 问财/AIME × 亮暗色 × 1440/1024/390。

## 2. 双后端数据流与构建机制

```text
[AIME · 弗吉尼亚 (EVAL_STORAGE_BACKEND=pg)]
  PG 16 + Zstd (/mnt/aime_eval_ssd/1_aime) ─> pg_backend.py (build_from_pg + PGDetailBuilder + PGABDetailBuilder)
    ├─ 常规评测/聚类/人话: eval_inputs + eval_outputs + eval_problems + human_read_overlays
    ├─ 动态 Bench / AB:    bench_sets/bench_items + ab_* 6 表
    └─ 预测体系:            forecast_records + forecast_targets + forecast_daily_snapshots

[问财 · 乌兰察布 (文件 + SQLite 模式)]
  datasets/ (0_wencai + 4_forecast/wencai) ─> stats_worker.py + build.py (cache/build.sqlite3 + build.lock)

统一产出 static/ 静态载荷（双后端共享同一套前端 JSON 契约）：
  ├─ data.json + data-<product>.json             共享壳 / 单产品聚合（含 prediction 卡片与 items）
  ├─ samples.json + samples-<product>.json       产品清单 / 召回索引（不含 lb，按行号配 labels-<product>.json）
  ├─ trends-<product>.json / abtests-<product>.json / bench-<product>.json
  └─ server.py (:5001) 定时刷新 + /samples/<slug>.json & /ab_samples/ 按需懒生成（PG 模式 O(1) Zstd pread）
```

- **时区与用户口径**：AIME 按 `America/New_York`，问财按 `Asia/Shanghai`；真实用户（纯数字 ≤ 10 位）及 `test/real/lost` 覆写由 `user_rules.json` 定义，规则变化触发重建。
- **预测详情双轨**：PG 模式 `pg-slug-map.json` 同时登记常规样本 `[input_id, output_id]`（有预测记录时自动叠加 `detail.forecast`）与纯预测样本 `[input_id, 0]`（`PGDetailBuilder` 直接按 `input_id` 走 `pread` 生成轨迹 + 预测核验框）。
- **增量与内存保护**：PG 模式由 `_pg_watermark`（含 `forecast_records`）判定复用；文件模式由 `build.sqlite3` + `capped_workers`（cgroup 内存防 OOM）驱动；改结构须同步 bump `PG_BACKEND_VERSION` / `PAYLOAD_VERSION` / `DETAIL_VERSION`。

## 3. 核心文件地图

| 模块 | 路径 | 职责 |
|---|---|---|
| PG 后端（AIME） | `pg_backend.py` | PG 聚合（常规/聚类/AB/Bench/预测）、`PGDetailBuilder`、`PGABDetailBuilder`、`PGInputLister` |
| 文件后端（问财） | `build.py`, `build_store.py`, `detail_builder.py`, `filelist.py` | 文件扫描、增量 SQLite 索引、`4_forecast/wencai` 读取、样本懒详情 |
| 通用旁路与服务 | `server.py`, `ab_test.py`, `human_read_overlay.py`, `speed_monitor.py`, `user_rules.py` | 5001 HTTP 服务、定时刷新、A/B 聚合、人话叠层、评测速度、用户规则 |
| 前端核心 | `static/js/app.js`, `core.js`, `render.js`, `pixel_toggle.js` | 路由、站点切换、条件刷新、Markdown/JSON 渲染、主题切换 |
| 看板与图表 | `static/js/data.js`, `sunburst.js`, `galaxy.js`, `kline_data.js`, `kline_chart.js`, `trend_chart.js` | 2+3 Bento、推拉布局、聚类矩阵、K 线/趋势、星图、预测体系卡片 |
| 预测与样本工作台 | `static/js/forecast.js`, `samples.js`, `sample_detail.js`, `system.js`, `evidence_theater.js` | 预测数据页（复用 `samples.js`）、样本召回与详情工厂、体系页与证据剧场 |
| A/B 与独立页 | `static/js/abtest.js`, `compare.js`, `page_service/{sample_details,problem_matrix,compare_details}` | 3D 翻转面板、多候选对比、5002 只读反代（`matrix=1` / `compare=1`） |

## 4. 关键契约与常见坑

1. **召回与标签拆分**：`samples-<product>.json` 的 `rows[]` 不含 `lb`，需按行号与 `labels-<product>.json` 配对；详情选中后再请求 `/samples/<slug>.json`。
2. **聚类矩阵与趋势**：均按 **trace 口径**计数；`cells` 含 `p0..p4`、`h0..h4`、`hAny` 及 `(mask, count)` 稀疏直方图。发版日配置读 `config/releases.json`（兜底 `dashboard/config/releases.json`）。
3. **Compact 证据下标换算**：compact `evidence_id` 为整场扁平全局下标，必须按各 trace 消息数累加换算为 `(trace, local_index)`。
4. **样本页 DOM 与连线**：`.anatomy` 必须保持 `#sout` / `#stl` / `.threads` / `#sattr` 顺序，`drawThreads` 只查 `#sattr .pcard`；轮次只保留头部 `#ttabs` 一套；`copyText` 在 HTTP 下须保留 `execCommand` 兜底。
5. **生成物与发布**：`static/*.json*`、`static/samples/`、`cache/` 不入库；远端非 git 仓库，统一用 `./dashboard/deploy.sh` 发布。
