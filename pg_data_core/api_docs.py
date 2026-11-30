"""Self-contained route metadata and embedded documentation for `/api/v1/data-core/*`.

Single source of truth powering:
- `GET /api/v1/data-core` & `GET /api/v1/data-core/docs` (JSON or `?format=markdown`)
- `GET /api/v1/data-core/docs/<slug>` & `GET /api/v1/data-core/docs?path=<tail>`
- Actionable 404 / 405 / 422 `hint` generation in `http_api.py`
"""

from __future__ import annotations

import difflib
import json
from typing import Any

PREFIX = "/api/v1/data-core"

STATE_MACHINE = (
    "eval_inputs: pending -> claimed (claimed_by IS NOT NULL) -> retrying | evaluated | skipped | failed; "
    "eval_problems: pending -> claimed -> clustered | unregistered | failed; "
    "requeue resets eval_inputs/eval_problems to pending while keeping eval_outputs(is_latest=TRUE) untouched; "
    "delete sets is_deleted=TRUE + deleted_at and emits changes(op='delete')."
)

AUTH_SUMMARY: dict[str, Any] = {
    "headers": [
        "Authorization: Bearer <token>",
        "X-Api-Token: <token>",
        "X-API-Key: <token>",
    ],
    "roles": {
        "public": "GET /docs*, GET /health*",
        "ro": "Read/query/status/pending endpoints (DATA_CORE_API_TOKENS='ro:<tok>')",
        "rw": "Pipeline read+write endpoints; bare tokens without prefix default to rw",
        "admin": "Destructive/ops endpoints (inputs/delete, clusters/publish, reconcile, views/refresh, eval-eval/versions)",
    },
    "localhost_bypass": "127.0.0.1 / ::1 allowed as admin when DATA_CORE_ALLOW_LOCALHOST=true",
    "public_endpoints": ["GET /", "GET /docs", "GET /docs/<slug>", "GET /health", "GET /healthz"],
}

API_ENDPOINTS: tuple[dict[str, Any], ...] = (
    # ---- meta / public
    {
        "slug": "docs",
        "group": "meta",
        "method": "GET",
        "path": "/docs",
        "aliases": ["/", "/docs/<slug>"],
        "auth": False,
        "role": "public",
        "summary": "查看全部接口简洁文档（默认 JSON，传 ?format=markdown 返回 Markdown，或 /docs/<slug> / ?path=... 查单接口）",
        "params": {"format": "json (default) | markdown | md", "path": "可选，按路径过滤单个接口"},
        "example": "GET /api/v1/data-core/docs?format=markdown",
        "returns": "service, prefix, auth, state_machine, endpoints[]",
    },
    {
        "slug": "health",
        "group": "meta",
        "method": "GET",
        "path": "/health",
        "aliases": ["/healthz"],
        "auth": False,
        "role": "public",
        "summary": "健康检查与 PG 实时表行数、db_epoch、最新变更位点",
        "params": {},
        "example": "GET /api/v1/data-core/health",
        "returns": "ok, db_epoch, data_root, pg, counts",
    },
    {
        "slug": "monitor-summary",
        "group": "meta",
        "method": "GET",
        "path": "/monitor/summary",
        "auth": True,
        "role": "ro",
        "summary": "实时扫描基表返回评测总量、6 桶队列状态、人话与聚类进度",
        "params": {"models": "可选，逗号分隔模型名"},
        "example": "GET /api/v1/data-core/monitor/summary?models=aime_fast,aime_expert",
        "returns": "generated_at, db_epoch, totals, queue, models[], lost_user, cluster",
    },
    # ---- read & status
    {
        "slug": "detail",
        "group": "read",
        "method": "GET",
        "path": "/detail/<input_id>",
        "auth": True,
        "role": "ro",
        "summary": "按 input_id 返回生命周期状态、问题聚类明细及 Zstd pread 原文/归因/compact（支持 human 叠加）",
        "params": {
            "input_id": "路径参数，正整数 (required)",
            "text_mode": "raw (default) | human",
            "include_blobs": "bool，默认 true；false 时仅返回 status 与 problems",
        },
        "example": "GET /api/v1/data-core/detail/101?text_mode=human",
        "returns": "input_id, output_id, model, trace_id, biz_day, text_mode, status, problems[], input, attribution, compact",
    },
    {
        "slug": "detail-by-trace",
        "group": "read",
        "method": "GET",
        "path": "/detail/by-trace",
        "auth": True,
        "role": "ro",
        "summary": "按 (model, trace_id) 查询完整详情（同 /detail/<input_id>）",
        "params": {"model": "模型名 (required)", "trace_id": "trace_id (required)", "text_mode": "raw | human", "include_blobs": "bool"},
        "example": "GET /api/v1/data-core/detail/by-trace?model=aime_fast&trace_id=t_001&text_mode=human",
        "returns": "input_id, output_id, status, problems[], input, attribution, compact",
    },
    {
        "slug": "status-traces",
        "group": "status",
        "method": "GET",
        "path": "/status/traces",
        "auth": True,
        "role": "ro",
        "summary": "按模型/日期/评测/聚类/人话/意图状态筛选查询全链路状态",
        "params": {
            "models": "逗号分隔模型",
            "biz_day_from / biz_day_to": "YYYY-MM-DD",
            "eval_status": "pending|claimed|retrying|evaluated|failed|skipped",
            "is_attributed / is_clustered / has_human_read": "bool",
            "category_status": "pending|done|empty|skipped|failed",
            "limit / offset": "分页参数 (limit<=500)",
        },
        "example": "GET /api/v1/data-core/status/traces?models=aime_fast&is_attributed=true&is_clustered=false&limit=50",
        "returns": "total, limit, offset, items[]",
    },
    {
        "slug": "status-traces-batch",
        "group": "status",
        "method": "POST",
        "path": "/status/traces/batch",
        "auth": True,
        "role": "ro",
        "summary": "按 input_ids 或 [{model, trace_id}] 批量反查全链路评测/聚类/人话/意图状态",
        "params": {"input_ids / items": "二选一，上限 2000", "include_deleted": "bool，默认 false"},
        "example": {"items": [{"model": "aime_fast", "trace_id": "t_001"}]},
        "returns": "items[], missing_count",
    },
    # ---- dashboard & analysis queries
    {
        "slug": "query-overview",
        "group": "query",
        "method": "GET",
        "path": "/query/overview",
        "auth": True,
        "role": "ro",
        "summary": "看板总览聚合查询（默认读物化视图，realtime=true 实时扫基表）",
        "params": {"models": "csv", "biz_day_from / biz_day_to": "YYYY-MM-DD", "source": "来源", "is_real / is_lost": "bool", "group_by": "day,model|day|model|source|none", "realtime": "bool"},
        "example": "GET /api/v1/data-core/query/overview?models=aime_fast&group_by=day",
        "returns": "realtime, group_by, totals, rows[]",
    },
    {
        "slug": "query-intents",
        "group": "query",
        "method": "GET",
        "path": "/query/intents",
        "auth": True,
        "role": "ro",
        "summary": "按金融意图分类与版本聚合质量分布",
        "params": {"models": "csv", "biz_day_from / biz_day_to": "YYYY-MM-DD", "taxonomy_version": "v1|v1.9", "task_category": "一级分类"},
        "example": "GET /api/v1/data-core/query/intents?taxonomy_version=v1.9",
        "returns": "rows[]",
    },
    {
        "slug": "query-clusters",
        "group": "query",
        "method": "GET",
        "path": "/query/clusters",
        "auth": True,
        "role": "ro",
        "summary": "按 L1..L4 / component / day 聚合聚类问题分布并附带中文节点名",
        "params": {"models": "csv", "biz_day_from / biz_day_to": "YYYY-MM-DD", "l1_stage / l2_mechanism / l3_leaf / component / severity": "过滤", "group_by": "l1|l2|l3|l4|component|day"},
        "example": "GET /api/v1/data-core/query/clusters?models=aime_fast&group_by=l3",
        "returns": "group_by, rows[]",
    },
    {
        "slug": "query-traces",
        "group": "query",
        "method": "GET",
        "methods": ["GET", "POST"],
        "path": "/query/traces",
        "auth": True,
        "role": "ro",
        "summary": "多维条件分页检索 trace（支持严重度、聚类码、意图、状态、问句 pg_trgm 模糊搜索）",
        "params": {"models": "csv/list", "severities": "P0,P1...", "cluster_code": "前缀/叶子码", "q": "问句关键字", "sort": "newest|oldest|severity", "limit / offset": "limit<=200"},
        "example": "GET /api/v1/data-core/query/traces?models=aime_fast&severities=P0&limit=20",
        "returns": "total, limit, offset, items[]",
    },
    {
        "slug": "query-speed",
        "group": "query",
        "method": "GET",
        "path": "/query/speed",
        "auth": True,
        "role": "ro",
        "summary": "近 N 小时分钟级评测与聚类吞吐趋势",
        "params": {"hours": "1..720，默认 48", "bucket_minutes": "1..1440，默认 15", "models": "csv"},
        "example": "GET /api/v1/data-core/query/speed?hours=24&bucket_minutes=15",
        "returns": "hours, bucket_minutes, since, eval_buckets[], cluster_buckets[]",
    },
    # ---- Step 1 & Step 2 inputs/outputs
    {
        "slug": "inputs-ingest",
        "group": "inputs",
        "method": "POST",
        "path": "/inputs",
        "auth": True,
        "role": "rw",
        "summary": "Step 1 批量 Blob-First 入库（1..500 条单事务 + 单次 fsync + 准入校验 + 幂等去重）",
        "params": {
            "model": "模型名 (required)",
            "records / record": "原始记录数组 (1..500) 或单对象 (required)",
            "source": "来源标记，默认 prelaunch",
            "fallback_day": "可选 YYYY-MM-DD",
            "validate": "bool，默认 true",
            "require_messages": "bool，默认 false",
            "max_message_bytes": "单消息上限字节，默认 2097152",
        },
        "example": {"model": "aime_fast", "records": [{"trace_id": "t_001", "meta": {"trace_id": "t_001"}}]},
        "returns": "count, inserted, deduplicated, rejected, items[]",
    },
    {
        "slug": "inputs-claim",
        "group": "inputs",
        "method": "POST",
        "path": "/inputs/claim",
        "auth": True,
        "role": "rw",
        "summary": "Step 2 原子领题（FOR UPDATE SKIP LOCKED），返回租约信息及可选原始 payload",
        "params": {
            "model / models": "至少传其一 (required)",
            "worker_id": "worker 标识",
            "limit": "1..200，默认 10",
            "lease_seconds": "30..86400，默认 600",
            "strategy": "newest_first | date_even",
            "priority_days": "1..60，默认 7",
            "biz_day": "可选 YYYY-MM-DD",
            "include_payload": "bool，默认 false",
        },
        "example": {"models": ["aime_fast", "aime_expert"], "worker_id": "va-0", "limit": 10, "strategy": "date_even"},
        "returns": "claimed[]",
    },
    {
        "slug": "inputs-heartbeat",
        "group": "inputs",
        "method": "POST",
        "path": "/inputs/heartbeat",
        "auth": True,
        "role": "rw",
        "summary": "续期指定 worker 当前持有的在飞租约",
        "params": {"worker_id": "required", "input_ids": "上限 500 (required)", "lease_seconds": "30..86400"},
        "example": {"worker_id": "va-0", "input_ids": [101, 102], "lease_seconds": 900},
        "returns": "requested, renewed, renewed_ids, lease_expires_at",
    },
    {
        "slug": "inputs-release",
        "group": "inputs",
        "method": "POST",
        "path": "/inputs/release",
        "auth": True,
        "role": "rw",
        "summary": "主动释放指定 worker 持有的租约立即回到 pending",
        "params": {"worker_id": "required", "input_ids": "上限 500 (required)", "decrement_attempts": "bool"},
        "example": {"worker_id": "va-0", "input_ids": [101], "decrement_attempts": True},
        "returns": "requested, released, released_ids",
    },
    {
        "slug": "inputs-fail",
        "group": "inputs",
        "method": "POST",
        "path": "/inputs/fail",
        "auth": True,
        "role": "rw",
        "summary": "上报不可评（skipped）或失败（按 max_attempts 转 retrying 退避或终态 failed）",
        "params": {"worker_id": "required", "items": "[{input_id, status: 'skipped'|'failed', error?, retry_after_seconds?, max_attempts?}]", "max_attempts": "默认 3"},
        "example": {"worker_id": "va-0", "items": [{"input_id": 101, "status": "skipped", "error": "message_too_large"}]},
        "returns": "results[]",
    },
    {
        "slug": "inputs-requeue",
        "group": "inputs",
        "method": "POST",
        "path": "/inputs/requeue",
        "auth": True,
        "role": "rw",
        "summary": "批量重评入队：将 eval_inputs 置回 pending，保留旧 eval_outputs(is_latest=TRUE)",
        "params": {"items / input_ids": "二选一，上限 5000", "only_statuses": "支持 retrying，禁止 claimed", "require_blob": "bool", "reset_attempts": "bool", "reason": "str", "dry_run": "bool"},
        "example": {"items": [{"model": "aime_expert", "trace_id": "t_001"}], "reason": "reeval_r533"},
        "returns": "requested, requeued, requeued_ids, skipped_missing, skipped_deleted, skipped_no_blob, skipped_status, dry_run",
    },
    {
        "slug": "inputs-delete",
        "group": "inputs",
        "method": "POST",
        "path": "/inputs/delete",
        "auth": True,
        "role": "admin",
        "summary": "[Admin] 批量软删不可评/毒丸样本并写 changes(delete)",
        "params": {"status / input_ids / items": "三选一", "models": "list", "error_prefix": "str", "allow_with_outputs": "bool", "reason": "str", "refresh_views": "bool", "dry_run": "bool"},
        "example": {"status": "skipped", "error_prefix": "message_too_large", "dry_run": True},
        "returns": "deleted, deleted_ids, skipped_with_outputs, skipped_missing, skipped_deleted, views_refreshed, dry_run",
    },
    {
        "slug": "outputs-commit",
        "group": "outputs",
        "method": "POST",
        "path": "/outputs",
        "auth": True,
        "role": "rw",
        "summary": "Step 2 Blob-First 提交归因结果（+可选 compact），保留 JSON 内真实 evaluator_version",
        "params": {"model": "required", "attribution": "required", "compact": "optional", "evaluator_version": "optional", "judge_model": "optional", "input_id": "optional"},
        "example": {"model": "aime_fast", "attribution": {"turns": []}, "evaluator_version": "r533", "input_id": 101},
        "returns": "output_ids[]",
    },
    # ---- Step 2.5 human_read
    {
        "slug": "human-read-pending",
        "group": "human_read",
        "method": "GET",
        "path": "/human-read/pending",
        "auth": True,
        "role": "ro",
        "summary": "拉取待人话翻译的最新输出列表",
        "params": {"models": "csv", "dates": "csv", "kinds": "attribution,compact", "prompt_version": "str", "include_failed": "bool", "limit": "1..500"},
        "example": "GET /api/v1/data-core/human-read/pending?models=aime_expert&kinds=attribution&limit=50",
        "returns": "items[]",
    },
    {
        "slug": "human-read-commit",
        "group": "human_read",
        "method": "POST",
        "path": "/human-read",
        "auth": True,
        "role": "rw",
        "summary": "Step 2.5 Blob-First 提交人话增量译文",
        "params": {"record": "required", "output_id / (model, trace_id)": "required", "target_kind": "attribution | compact"},
        "example": {"output_id": 99, "target_kind": "attribution", "record": {"_human_read": {"prompt_version": "v1.3"}}},
        "returns": "overlay_id, hr_hash",
    },
    {
        "slug": "human-read-fail",
        "group": "human_read",
        "method": "POST",
        "path": "/human-read/fail",
        "auth": True,
        "role": "rw",
        "summary": "记录人话翻译失败状态",
        "params": {"output_id": "required", "target_kind": "attribution | compact (required)", "prompt_version / translator_model / source_hash / error": "optional"},
        "example": {"output_id": 99, "target_kind": "attribution", "prompt_version": "v1.3", "error": "schema_mismatch"},
        "returns": "output_id, target_kind, status",
    },
    # ---- Step 4 intent categories
    {
        "slug": "categories-pending",
        "group": "enrichment",
        "method": "GET",
        "path": "/categories/pending",
        "auth": True,
        "role": "ro",
        "summary": "Step 4 查询待补意图分类的 trace（支持自动过滤老 hex32 trace_id）",
        "params": {"models": "csv", "biz_day_from / biz_day_to / dates": "YYYY-MM-DD", "skip_hex32": "bool，默认 true", "include_empty": "bool", "limit": "1..5000"},
        "example": "GET /api/v1/data-core/categories/pending?models=aime_fast&limit=500",
        "returns": "count, items[]",
    },
    {
        "slug": "categories",
        "group": "enrichment",
        "method": "POST",
        "path": "/categories",
        "auth": True,
        "role": "rw",
        "summary": "Step 4 单事务批量回填意图分类及状态（done|empty|skipped|failed）",
        "params": {"items": "[{model, trace_id, task_category?, subtask_category?, taxonomy_version?, status?}] (<=1000)", "overwrite": "bool"},
        "example": {"items": [{"model": "aime_fast", "trace_id": "t_001", "task_category": "个股分析"}], "overwrite": False},
        "returns": "requested, updated, skipped, not_found",
    },
    # ---- Step 3 clustering
    {
        "slug": "clusters-trees",
        "group": "clustering",
        "method": "GET",
        "path": "/clusters/trees",
        "auth": True,
        "role": "ro",
        "summary": "查询当前及历史聚类树与可选节点定义",
        "params": {"model": "可选模型名", "current_only": "bool，默认 true", "include_nodes": "bool，默认 false"},
        "example": "GET /api/v1/data-core/clusters/trees?model=aime_fast&include_nodes=true",
        "returns": "trees[]",
    },
    {
        "slug": "clusters-claim",
        "group": "clustering",
        "method": "POST",
        "path": "/clusters/claim",
        "auth": True,
        "role": "rw",
        "summary": "Step 3 原子领取待 L3 聚类或待 L4 下钻的问题条目（支持内联 Zstd 归因原文）",
        "params": {"model / models": "required", "worker_id": "str", "mode": "l3 | l4", "l3_leaves": "mode=l4 时必填", "force_l4": "bool", "limit": "1..2000", "lease_seconds": "30..86400", "include_payload": "bool"},
        "example": {"model": "aime_fast", "worker_id": "cl-0", "mode": "l3", "limit": 200, "include_payload": True},
        "returns": "claimed[]",
    },
    {
        "slug": "clusters-bind",
        "group": "clustering",
        "method": "POST",
        "path": "/clusters/bind",
        "auth": True,
        "role": "rw",
        "summary": "Step 3 增量绑定 eval_problems 四层聚类编码，自动触发 changes 并推进 data_cutoff",
        "params": {"bindings": "[{problem_id, cluster_code, is_edge?, tags?}] (required)", "tree_id / cluster_version / data_cutoff": "optional"},
        "example": {"tree_id": 5, "cluster_version": "4.7.0", "bindings": [{"problem_id": 10, "cluster_code": "S1.M1.1"}]},
        "returns": "updated, changes_emitted",
    },
    {
        "slug": "clusters-fail",
        "group": "clustering",
        "method": "POST",
        "path": "/clusters/fail",
        "auth": True,
        "role": "rw",
        "summary": "上报未登记组件（unregistered 隔离毒丸）、失败或释放聚类租约",
        "params": {"worker_id": "required", "items": "[{problem_id, status: 'unregistered'|'failed'|'pending', error?, max_attempts?}]", "max_attempts": "默认 3"},
        "example": {"worker_id": "cl-0", "items": [{"problem_id": 10, "status": "unregistered", "error": "unknown_tool"}]},
        "returns": "results[]",
    },
    {
        "slug": "clusters-requeue",
        "group": "clustering",
        "method": "POST",
        "path": "/clusters/requeue",
        "auth": True,
        "role": "rw",
        "summary": "将 unregistered / failed 聚类问题重置回 pending",
        "params": {"model / models": "optional", "statuses": "默认 ['unregistered','failed']", "problem_ids": "optional", "limit": "1..20000", "dry_run": "bool"},
        "example": {"model": "aime_fast", "statuses": ["unregistered"], "dry_run": True},
        "returns": "requeued, problem_ids[], dry_run",
    },
    {
        "slug": "clusters-publish",
        "group": "clustering",
        "method": "POST",
        "path": "/clusters/publish",
        "auth": True,
        "role": "admin",
        "summary": "[Admin] HTTP 原子发布聚类树（cluster_trees + cluster_nodes）",
        "params": {"model": "required", "tree_doc": "cluster_tree.json 对象 (required)", "release_tag / verify_doc / manifest_doc / artifact_rel_dir / set_current": "optional"},
        "example": {"model": "aime_fast", "release_tag": "v4.7.0_20261129", "tree_doc": {"meta": {}, "stages": {}}},
        "returns": "tree_id, model, version, release_tag, is_current, nodes",
    },
    # ---- Dynamic Bench & References
    {
        "slug": "benches-list",
        "group": "bench",
        "method": "GET",
        "path": "/benches",
        "auth": True,
        "role": "ro",
        "summary": "列出动态 Bench 题集（pool/tier/long/frozen/curated）",
        "params": {"model": "optional", "bench_type": "optional", "include_frozen": "bool"},
        "example": "GET /api/v1/data-core/benches?model=aime_expert",
        "returns": "benches[]",
    },
    {
        "slug": "benches-references-list",
        "group": "bench",
        "method": "GET",
        "path": "/benches/references",
        "auth": True,
        "role": "ro",
        "summary": "查询标准答案库（bench_references）",
        "params": {"input_id / trace_id / question_hash / ref_type": "optional", "active_only": "bool", "limit": "1..1000"},
        "example": "GET /api/v1/data-core/benches/references?trace_id=t_001",
        "returns": "references[]",
    },
    {
        "slug": "benches-references-upsert",
        "group": "bench",
        "method": "POST",
        "path": "/benches/references",
        "auth": True,
        "role": "rw",
        "summary": "批量写入标准答案库（支持 Blob-First Zstd payload）",
        "params": {"items": "[{ref_type, input_id|trace_id|question_hash, answer_text?, answer_payload?, version?, source?}]"},
        "example": {"items": [{"ref_type": "expert_answer", "trace_id": "t_001", "answer_text": "标准答案"}]},
        "returns": "count, ref_ids[]",
    },
    {
        "slug": "benches-publish",
        "group": "bench",
        "method": "POST",
        "path": "/benches/publish",
        "auth": True,
        "role": "rw",
        "summary": "原子发布/刷新动态 Bench 题集与明细（供 dynamic_bench 模块写入）",
        "params": {"bench_key": "required", "model": "required", "bench_type": "pool|tier|long|frozen|curated|ab_snapshot (required)", "items": "[] (required)", "tier_size / version / is_frozen / params / stats": "optional"},
        "example": {"bench_key": "aime_expert_tier_500", "model": "aime_expert", "bench_type": "tier", "tier_size": 500, "items": [{"trace_id": "t_001", "severity": "P0"}]},
        "returns": "bench_id, bench_key, model, bench_type, actual_count, linked_inputs",
    },
    {
        "slug": "benches-get",
        "group": "bench",
        "method": "GET",
        "path": "/benches/<bench_key>",
        "auth": True,
        "role": "ro",
        "summary": "查看单个动态 Bench 元信息与统计",
        "params": {"bench_key": "路径参数 (required)"},
        "example": "GET /api/v1/data-core/benches/aime_expert_tier_500",
        "returns": "bench_id, bench_key, model, bench_type, actual_count, params, stats",
    },
    {
        "slug": "benches-items",
        "group": "bench",
        "method": "GET",
        "path": "/benches/<bench_key>/items",
        "auth": True,
        "role": "ro",
        "summary": "分页读取 Bench 抽样明细，可选 include_payload=true 按需 Zstd pread 拼接完整上下文",
        "params": {"min_tier / severity / stratum / turn_type": "optional", "limit": "1..1000", "offset": "int", "include_payload": "bool"},
        "example": "GET /api/v1/data-core/benches/aime_expert_tier_500/items?limit=50&include_payload=true",
        "returns": "bench, total, limit, offset, items[]",
    },
    # ---- Multi-Candidate AB / Internal Eval
    {
        "slug": "ab-rounds-list",
        "group": "ab",
        "method": "GET",
        "path": "/ab/rounds",
        "auth": True,
        "role": "ro",
        "summary": "列出多候选内部评测（AB Test）轮次",
        "params": {"model / status": "optional", "limit": "1..200"},
        "example": "GET /api/v1/data-core/ab/rounds?model=aime_expert",
        "returns": "rounds[]",
    },
    {
        "slug": "ab-rounds-upsert",
        "group": "ab",
        "method": "POST",
        "path": "/ab/rounds",
        "auth": True,
        "role": "rw",
        "summary": "创建或更新 AB 评测轮次、1..N 候选权重及题单 ab_targets",
        "params": {"round_key": "required", "model": "required", "version_tag": "required", "candidates": "[{candidate_key, description, source_mode, is_baseline?}] (required)", "targets": "optional[]"},
        "example": {"round_key": "version_20261129_aime_expert", "model": "aime_expert", "version_tag": "1129", "candidates": [{"candidate_key": "baseline", "description": "online", "source_mode": "slice", "is_baseline": True}]},
        "returns": "round_id, round_key, model, candidates{}, targets_count",
    },
    {
        "slug": "ab-round-get",
        "group": "ab",
        "method": "GET",
        "path": "/ab/rounds/<round_key>",
        "auth": True,
        "role": "ro",
        "summary": "查看 AB 轮次全景汇总、各候选指标及任意两候选 6x6 迁移矩阵",
        "params": {"baseline_key / target_key": "可选对比候选 key"},
        "example": "GET /api/v1/data-core/ab/rounds/version_20261129_aime_expert",
        "returns": "round, candidates[], comparison",
    },
    {
        "slug": "ab-round-cases-get",
        "group": "ab",
        "method": "GET",
        "path": "/ab/rounds/<round_key>/cases",
        "auth": True,
        "role": "ro",
        "summary": "按页或 since_seq 增量拉取 AB 轮次明细（含问题与可选 Zstd payload / human_read）",
        "params": {"candidate_key / status / severity / since_seq": "optional", "limit": "1..500", "include_payload": "bool", "text_mode": "raw|human"},
        "example": "GET /api/v1/data-core/ab/rounds/version_20261129_aime_expert/cases?since_seq=0&limit=100",
        "returns": "round_key, total, next_since, items[]",
    },
    {
        "slug": "ab-round-cases-commit",
        "group": "ab",
        "method": "POST",
        "path": "/ab/rounds/<round_key>/cases",
        "auth": True,
        "role": "rw",
        "summary": "批量提交 AB 候选评测与聚类结果（Blob-First 落盘 + PG 汇总）",
        "params": {"candidate_key": "required", "cases": "[{case_key|eq_index, status?, problems?, attribution_record?, input_record?, human_read_record?}] (<=500)", "store_blobs": "bool"},
        "example": {"candidate_key": "cand_1", "cases": [{"case_key": "eq_00001", "status": "evaluated", "max_severity": "GOLD"}]},
        "returns": "round_key, candidate_key, committed, case_ids[], latest_seq",
    },
    {
        "slug": "ab-round-events",
        "group": "ab",
        "method": "POST",
        "path": "/ab/rounds/<round_key>/events",
        "auth": True,
        "role": "rw",
        "summary": "写入 AB 流水线阶段事件与异常日志",
        "params": {"stage / event_type / message": "required", "level / candidate_key / case_key / error_code / details": "optional"},
        "example": {"stage": "eval", "event_type": "completed", "message": "batch finished"},
        "returns": "event_id, created_at",
    },
    # ---- Eval-of-Eval (评测评测)
    {
        "slug": "eval-eval-versions-list",
        "group": "eval_eval",
        "method": "GET",
        "path": "/eval-eval/versions",
        "auth": True,
        "role": "ro",
        "summary": "列出已注册评测器版本与最新门禁状态",
        "params": {"status": "draft|testing|active|deprecated", "limit": "1..500"},
        "example": "GET /api/v1/data-core/eval-eval/versions",
        "returns": "versions[]",
    },
    {
        "slug": "eval-eval-versions-upsert",
        "group": "eval_eval",
        "method": "POST",
        "path": "/eval-eval/versions",
        "auth": True,
        "role": "admin",
        "summary": "[Admin] 注册或更新评测器版本元数据（git_commit/judge_model/prompt_hash/status）",
        "params": {"evaluator_version": "required", "git_commit / judge_model / thinking / prompt_hash / status / is_current": "optional"},
        "example": {"evaluator_version": "r534", "judge_model": "deepseek-v4.1-flash", "thinking": "low", "status": "testing"},
        "returns": "evaluator_version record",
    },
    {
        "slug": "eval-eval-sets-list",
        "group": "eval_eval",
        "method": "GET",
        "path": "/eval-eval/sets",
        "auth": True,
        "role": "ro",
        "summary": "列出评测评测回归测试集（含 gate_config 阈值）",
        "params": {"active_only": "bool"},
        "example": "GET /api/v1/data-core/eval-eval/sets",
        "returns": "sets[]",
    },
    {
        "slug": "eval-eval-sets-upsert",
        "group": "eval_eval",
        "method": "POST",
        "path": "/eval-eval/sets",
        "auth": True,
        "role": "rw",
        "summary": "创建或更新回归测试集及可配置门禁阈值（gate_config）",
        "params": {"set_key / name": "required", "description / version / is_active / gate_config": "optional"},
        "example": {"set_key": "aime_core_reg_v1", "name": "AIME 核心回归集", "gate_config": {"min_sev_exact_match": 0.8, "max_golden_fpr": 0.05}},
        "returns": "set record",
    },
    {
        "slug": "eval-eval-cases-list",
        "group": "eval_eval",
        "method": "GET",
        "path": "/eval-eval/sets/<set_key>/cases",
        "auth": True,
        "role": "ro",
        "summary": "拉取回归集用例（badcase / goldencase / edge_case）与人工金标",
        "params": {"case_type": "badcase|goldencase|edge_case", "review_status": "draft|verified|disputed|retired", "include_payload": "bool", "limit / offset": "分页"},
        "example": "GET /api/v1/data-core/eval-eval/sets/aime_core_reg_v1/cases?include_payload=true",
        "returns": "set, limit, offset, items[]",
    },
    {
        "slug": "eval-eval-cases-upsert",
        "group": "eval_eval",
        "method": "POST",
        "path": "/eval-eval/sets/<set_key>/cases",
        "auth": True,
        "role": "rw",
        "summary": "批量录入或更新回归集 badcase / goldencase 与人工金标",
        "params": {"cases": "[{case_key, case_type, expected_max_severity, expected_problems?, source_input_id?, payload?, reviewer?}] (<=500)"},
        "example": {"cases": [{"case_key": "bc_001", "case_type": "badcase", "expected_max_severity": "P0", "expected_problems": [{"component_family": "finquery", "severity": "P0"}]}]},
        "returns": "set_key, set_id, upserted, case_ids[]",
    },
    {
        "slug": "eval-eval-runs-list",
        "group": "eval_eval",
        "method": "GET",
        "path": "/eval-eval/runs",
        "auth": True,
        "role": "ro",
        "summary": "列出评测评测跑批历史与 4 项量化指标",
        "params": {"evaluator_version / set_key / run_kind": "optional", "limit": "1..200"},
        "example": "GET /api/v1/data-core/eval-eval/runs?evaluator_version=r534",
        "returns": "runs[]",
    },
    {
        "slug": "eval-eval-runs-create",
        "group": "eval_eval",
        "method": "POST",
        "path": "/eval-eval/runs",
        "auth": True,
        "role": "rw",
        "summary": "发起一次评测评测跑批（regression / repeatability / audit）",
        "params": {"run_key / evaluator_version": "required", "set_key / run_kind / judge_model / thinking / repeat_k": "optional"},
        "example": {"run_key": "reg_r534_20261129", "evaluator_version": "r534", "set_key": "aime_core_reg_v1", "run_kind": "regression", "repeat_k": 3},
        "returns": "run record",
    },
    {
        "slug": "eval-eval-run-get",
        "group": "eval_eval",
        "method": "GET",
        "path": "/eval-eval/runs/<run_id>",
        "auth": True,
        "role": "ro",
        "summary": "查看单个评测评测批次详情、4 项量化指标、门禁报告与逐题试次结果",
        "params": {"run_id": "路径参数 (required)", "include_trials": "bool，默认 true"},
        "example": "GET /api/v1/data-core/eval-eval/runs/1?include_trials=true",
        "returns": "run record + metrics + gate_report + trials[]",
    },
    {
        "slug": "eval-eval-trials-commit",
        "group": "eval_eval",
        "method": "POST",
        "path": "/eval-eval/runs/<run_id>/trials",
        "auth": True,
        "role": "rw",
        "summary": "回传试次归因输出，自动计算 4 项量化指标（Kappa/闭环/F1/重复性）并判定门禁",
        "params": {"trials": "[{case_key, trial_idx?, status?, actual_max_severity?, actual_problems?, attribution_record?, logic_score?}] (<=500)", "finalize": "bool", "gate_config": "optional override"},
        "example": {"finalize": True, "trials": [{"case_key": "bc_001", "trial_idx": 1, "actual_max_severity": "P0", "actual_problems": []}]},
        "returns": "run_id, committed, trial_ids[], finalized, gate_passed, metrics",
    },
    {
        "slug": "eval-eval-compare",
        "group": "eval_eval",
        "method": "GET",
        "path": "/eval-eval/compare",
        "auth": True,
        "role": "ro",
        "summary": "按 evaluator_version 对比多版本 4 项评测评测指标与增减幅",
        "params": {"versions": "逗号分隔版本号，如 r533,r534 (required)", "set_key / run_kind": "optional"},
        "example": "GET /api/v1/data-core/eval-eval/compare?versions=r533,r534&set_key=aime_core_reg_v1",
        "returns": "baseline_version, missing_versions[], versions[]",
    },
    # ---- forecast layer (供数 + 幂等回写)
    {
        "slug": "forecasts-inputs",
        "group": "forecast",
        "method": "GET",
        "path": "/forecasts/inputs",
        "auth": True,
        "role": "ro",
        "summary": "预测层增量供数：按 since_input_id / 日期 / only_unwritten 分页拉取 eval_inputs（可选带 final_answer）",
        "params": {
            "models": "逗号分隔模型，如 aime_fast,aime_expert",
            "since_input_id": "游标起点（返回 input_id > since_input_id），默认 0",
            "day_from / day_to": "biz_day 区间 YYYY-MM-DD",
            "only_unwritten": "仅返回尚未回写 forecast_records 的输入，默认 true",
            "category_ready": "默认 true（等待意图回填完成，超 category_wait_minutes 分钟自动放行）",
            "category_wait_minutes": "意图等待兜底分钟数，默认 120",
            "only_real_users": "仅真实用户，默认 false",
            "include_answer": "是否走 Zstd pread 附带 answer_text，默认 false",
            "include_raw": "是否附带原始 raw_input JSON，默认 false",
            "limit": "单页条数（元数据上限 500，带正文上限 100）",
        },
        "example": f"GET {PREFIX}/forecasts/inputs?only_unwritten=true&limit=200",
        "returns": "count, next_since_input_id, has_more, items[]",
    },
    {
        "slug": "forecasts-inputs-content",
        "group": "forecast",
        "method": "POST",
        "path": "/forecasts/inputs/content",
        "auth": True,
        "role": "ro",
        "summary": "预测层按 input_ids 或 {model,trace_id} 批量读取 question_text + final_answer（O(1) Zstd pread）",
        "params": {
            "input_ids": "input_id 列表（最多 100 条），与 items 二选一",
            "items": "[{model, trace_id}] 列表（最多 100 条）",
            "include_raw": "是否附带完整 raw_input JSON，默认 false",
        },
        "example": {"input_ids": [101, 102], "include_raw": False},
        "returns": "count, items[{input_id, model, trace_id, question_text, answer_text, ...}], missing[]",
    },
    {
        "slug": "forecasts-items-list",
        "group": "forecast",
        "method": "GET",
        "path": "/forecasts/items",
        "auth": True,
        "role": "ro",
        "summary": "预测层回查已写记录（支持按 status / due_before / model 过滤，供到期核验与统计）",
        "params": {
            "models": "逗号分隔模型",
            "statuses": "逗号分隔状态：skipped,no_forecast,unverifiable,pending,unresolved,revealed",
            "due_before": "筛选 answer_at <= YYYY-MM-DD 的已到期记录",
            "day_from / day_to": "biz_day 区间 YYYY-MM-DD",
            "result": "correct | wrong | undetermined",
            "error_cause": "错误主因代码",
            "only_real_users": "仅真实用户，默认 false",
            "since_input_id": "分页游标，默认 0",
            "include_targets": "是否返回 forecast_targets 明细，默认 false",
            "include_detail": "是否 pread 返还回写时存入的透传 detail JSON，默认 false",
            "include_answer": "是否附带原始 answer_text，默认 false",
            "limit": "单页条数（轻量上限 500，带 detail/answer 上限 100）",
        },
        "example": f"GET {PREFIX}/forecasts/items?statuses=pending,unresolved&due_before=2026-11-30&include_detail=true&include_answer=true",
        "returns": "count, next_since_input_id, has_more, items[]",
    },
    {
        "slug": "forecasts-items-upsert",
        "group": "forecast",
        "method": "POST",
        "path": "/forecasts/items",
        "auth": True,
        "role": "rw",
        "summary": "预测层统一幂等回写（1..200 条，按 input_id 或 model+trace_id upsert，detail 透传落 Zstd）",
        "params": {
            "items": "1..200 条记录，每条必填 input_id（或 model+trace_id）与 status；pending 需 answer_at，revealed 需 result；可选 targets[]、detail{}、extra{}",
            "store_detail": "是否将 detail/targets 落多帧 Zstd，默认 true",
        },
        "example": {
            "items": [
                {
                    "input_id": 101,
                    "status": "revealed",
                    "forecast_type": "price_forecast_single",
                    "asset_class": "us",
                    "horizon": "1w",
                    "answer_at": "2026-11-28",
                    "result": "correct",
                    "score": 1.0,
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
                            "truth": {"status": "resolved", "source": "iFinD", "answer": "收涨 +3.2%"},
                            "verdict": "hit",
                        }
                    ],
                    "detail": {"raw_extract": {}, "raw_judge": {}},
                }
            ]
        },
        "returns": "accepted, inserted, updated, rejected, items[], errors[]",
    },
    {
        "slug": "forecasts-summary",
        "group": "forecast",
        "method": "GET",
        "path": "/forecasts/summary",
        "auth": True,
        "role": "ro",
        "summary": "预测层聚合监控摘要（各模型状态分布、到期积压、准确率与错因分布）",
        "params": {
            "models": "逗号分隔模型",
            "day_from / day_to": "biz_day 区间 YYYY-MM-DD",
            "only_real_users": "仅真实用户，默认 false",
            "as_of": "核验基准日 YYYY-MM-DD（默认当前北京时间日期）",
        },
        "example": f"GET {PREFIX}/forecasts/summary",
        "returns": "as_of, only_real_users, unwritten_inputs, totals, by_model[], error_causes{}",
    },
    {
        "slug": "forecasts-snapshots-refresh",
        "group": "forecast",
        "method": "POST",
        "path": "/forecasts/snapshots/refresh",
        "auth": True,
        "role": "admin",
        "summary": "[Admin] 手动刷新当日预测准确率日快照（forecast_daily_snapshots）",
        "params": {"as_of": "快照日期 YYYY-MM-DD（默认今日北京时间）"},
        "example": {"as_of": "2026-11-30"},
        "returns": "as_of, snapshots[]",
    },
    # ---- ops / admin
    {
        "slug": "reconcile",
        "group": "ops",
        "method": "POST",
        "path": "/reconcile",
        "auth": True,
        "role": "admin",
        "summary": "[Admin] 尾部自愈：回放 Zstd 未提交尾帧并回收过期 Step 2/Step 3 租约",
        "params": {"lookback_minutes": "回溯分钟数 1..10080，默认 60"},
        "example": {"lookback_minutes": 60},
        "returns": "files_scanned, files_healed, records_recovered, bytes_recovered, leases_reclaimed, cluster_leases_reclaimed, details[]",
    },
    {
        "slug": "views-refresh",
        "group": "ops",
        "method": "POST",
        "path": "/views/refresh",
        "auth": True,
        "role": "admin",
        "summary": "[Admin] 刷新 3 张统计物化视图（stats_daily_overview / intent / cluster）",
        "params": {"concurrently": "bool，默认 true"},
        "example": {"concurrently": True},
        "returns": "timings{stats_daily_overview, stats_daily_intent, stats_daily_cluster}",
    },
)


def _norm_path(raw: str) -> str:
    p = (raw or "").strip()
    if p.startswith(PREFIX):
        p = p[len(PREFIX) :]
    p = "/" + p.strip("/") if p.strip("/") else "/"
    return p


def _match_route_pattern(tail: str, pattern: str, *, exact_only: bool = False) -> bool:
    if pattern == tail:
        return True
    if exact_only or "<" not in pattern:
        return False
    t_parts = [p for p in tail.strip("/").split("/") if p]
    p_parts = [p for p in pattern.strip("/").split("/") if p]
    if len(t_parts) != len(p_parts):
        return False
    return all((pp.startswith("<") and pp.endswith(">")) or pp == tp for tp, pp in zip(t_parts, p_parts))


def _ep_methods(ep: dict[str, Any]) -> list[str]:
    ms = ep.get("methods")
    if isinstance(ms, (list, tuple)) and ms:
        return [str(m) for m in ms]
    return [str(ep["method"])]


def allowed_methods_for_path(tail: str) -> list[str]:
    """Return sorted HTTP methods supported by `tail` (empty list if path is unknown)."""
    methods: set[str] = set()
    for exact_only in (True, False):
        for ep in API_ENDPOINTS:
            candidates = [ep["path"], *ep.get("aliases", ())]
            if any(_match_route_pattern(tail, c, exact_only=exact_only) for c in candidates):
                methods.update(_ep_methods(ep))
        if methods:
            break
    return sorted(methods)


def find_endpoint_doc(selector: str) -> dict[str, Any] | None:
    """Lookup one endpoint doc by `slug` (e.g. `inputs-requeue`) or path (`/inputs/requeue`)."""
    raw = (selector or "").strip()
    if not raw:
        return None
    low = raw.lower().strip("/")
    norm_p = _norm_path(raw)
    for ep in API_ENDPOINTS:
        if ep["slug"].lower() == low:
            return ep
    for exact_only in (True, False):
        for ep in API_ENDPOINTS:
            candidates = [ep["path"], *ep.get("aliases", ())]
            if any(_match_route_pattern(norm_p, c, exact_only=exact_only) for c in candidates):
                return ep
    return None


def suggest_route_hint(tail: str) -> str:
    """Produce a helpful hint with closest matching routes for 404 errors."""
    known_paths = [ep["path"] for ep in API_ENDPOINTS]
    matches = difflib.get_close_matches(tail, known_paths, n=2, cutoff=0.45)
    if matches:
        labeled = []
        for m in matches:
            ep = find_endpoint_doc(m)
            labeled.append(f"{ep['method']} {PREFIX}{m}" if ep else f"{PREFIX}{m}")
        return f"Did you mean {' or '.join(labeled)}? Full docs: GET {PREFIX}/docs"
    return f"See GET {PREFIX}/docs (or ?format=markdown) for all supported endpoints."


def build_docs_index() -> dict[str, Any]:
    """Return structured JSON documentation for the entire Data Core HTTP gateway."""
    return {
        "service": "pg_data_core",
        "prefix": PREFIX,
        "auth": AUTH_SUMMARY,
        "state_machine": STATE_MACHINE,
        "conventions": {
            "success": '{"request_id":"dc_...","data":{...}}',
            "error": '{"request_id":"dc_...","error":{"code":"...","message":"...","hint":"..."}}',
            "markdown_view": f"GET {PREFIX}/docs?format=markdown",
            "single_endpoint": f"GET {PREFIX}/docs/<slug> or GET {PREFIX}/docs?path=/inputs/requeue",
        },
        "endpoints": [
            {
                "slug": ep["slug"],
                "group": ep["group"],
                "method": ep["method"],
                "methods": _ep_methods(ep),
                "path": f"{PREFIX}{ep['path']}",
                "auth": ep["auth"],
                "role": ep.get("role", "rw" if ep["auth"] else "public"),
                "summary": ep["summary"],
                "params": ep["params"],
                "example": ep["example"],
                "returns": ep["returns"],
                "doc_url": f"{PREFIX}/docs/{ep['slug']}",
            }
            for ep in API_ENDPOINTS
        ],
    }


def render_endpoint_markdown(ep: dict[str, Any]) -> str:
    role = ep.get("role", "rw" if ep["auth"] else "public")
    lines = [
        f"# `{' / '.join(_ep_methods(ep))} {PREFIX}{ep['path']}` (`{ep['slug']}`)",
        "",
        f"{ep['summary']}",
        "",
        f"- **鉴权**：{'需要 Token（role=' + role + '；本机默认豁免）' if ep['auth'] else '免鉴权'}",
        f"- **返回字段**：`{ep['returns']}`",
    ]
    if ep.get("aliases"):
        aliases = ", ".join(f"`{PREFIX}{a}`" for a in ep["aliases"])
        lines.append(f"- **别名**：{aliases}")
    if ep["params"]:
        lines.extend(["", "## 参数", "", "| 参数 | 说明 |", "|---|---|"])
        for k, v in ep["params"].items():
            lines.append(f"| `{k}` | {v} |")
    lines.extend(["", "## 示例", ""])
    ex = ep["example"]
    if isinstance(ex, str):
        lines.extend(["```http", ex, "```"])
    else:
        lines.extend(["```json", json.dumps(ex, ensure_ascii=False, indent=2), "```"])
    return "\n".join(lines) + "\n"


def render_docs_markdown() -> str:
    """Render a concise single-page Markdown quick-reference for `/api/v1/data-core/*`."""
    lines = [
        f"# `pg_data_core` HTTP 接口速查（`{PREFIX}/*`）",
        "",
        f"- **鉴权**：{' / '.join(f'`{h}`' for h in AUTH_SUMMARY['headers'])}；支持 `ro:<tok>` / `rw:<tok>` / `admin:<tok>`（无前缀兼容为 `rw`；本机 `127.0.0.1` 默认免鉴权；`/docs` 与 `/health` 公开可读）",
        f"- **状态机**：{STATE_MACHINE}",
        f"- **单接口详情**：`GET {PREFIX}/docs/<slug>` 或 `GET {PREFIX}/docs?path=/inputs/requeue`（加 `?format=markdown` 看 Markdown）",
        "",
        "## 端点总览",
        "",
        "| Method | Path | Slug | Role | 说明 |",
        "|---|---|---|---|---|",
    ]
    for ep in API_ENDPOINTS:
        role_txt = ep.get("role", "rw" if ep["auth"] else "public")
        m_txt = ",".join(_ep_methods(ep))
        lines.append(f"| `{m_txt}` | `{ep['path']}` | `{ep['slug']}` | `{role_txt}` | {ep['summary']} |")

    lines.extend(["", "## 常用写操作示例", ""])
    for slug in ("inputs-ingest", "inputs-claim", "outputs-commit", "clusters-claim", "forecasts-items-upsert", "eval-eval-trials-commit"):
        ep = find_endpoint_doc(slug)
        if not ep:
            continue
        lines.append(f"### `{ep['method']} {PREFIX}{ep['path']}`")
        lines.append("")
        lines.append("```json")
        lines.append(json.dumps(ep["example"], ensure_ascii=False, indent=2))
        lines.append("```")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"
