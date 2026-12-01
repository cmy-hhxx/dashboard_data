"""6-step queued & streaming pipeline orchestrator backed directly by PG (`RunStore`).

Lifecycle:
  Step 1: queued            -> accepted into bounded queue, persisted in PG ab_rounds
  Step 2: preparing_bench   -> sample bench_sets/extra_traces, persist ab_targets & slice baselines
  Step 3: dispatching       -> route 1..N live candidates to single parallel TaskManager job
  Step 4: waiting_inference -> tail drop_dir & stream-eval/translate/cluster as traces arrive
  Step 5: evaluating        -> inference finished, draining remaining eval/translate/cluster
  Step 6: finalizing        -> final auto_leaf refresh, deliverables sync, terminal webhook
  -> succeeded | completed_with_errors | failed | cancelled
"""

from __future__ import annotations

import json
import re
import secrets
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .bench_sampler import (
    normalize_extra_traces,
    normalize_filters,
    normalize_seed,
    validate_ratio,
)
from .collectors import TraceCollectorAdapter, create_collector_adapter
from .config import (
    ALLOWED_SOURCE_MODES,
    DEFAULT_MODEL,
    SAFE_KEY_RE,
    ServiceConfig,
    validate_eval_type,
    validate_model_name,
)
from .engines import (
    EngineBackend,
    VendoredEngineBackend,
    compute_attribution_source_hash,
    extract_attribution_result,
    extract_case_key,
    extract_trace_identity,
)
from .store import (
    ACTIVE_RUN_STATUSES,
    RUNNING_STATUSES,
    TERMINAL_CASE_STATUSES,
    TERMINAL_RUN_STATUSES,
    RunStore,
    compute_severity_stats,
)
from .timeutil import utc_rfc3339

DEPRECATED_PAYLOAD_KEYS = frozenset(
    {
        "count",
        "question_count",
        "tier",
        "before_agent",
        "after_agent",
        "sides",
        "before_mode",
        "task_manager",
        "template_task_id",
        "is_pre",
        "step",
        "concurrency_limit",
    }
)
_EVAL_IDENT_BAD_RE = re.compile(r"[^0-9A-Za-z._-]+")


def _safe_ident(raw: str, fallback: str) -> str:
    cleaned = _EVAL_IDENT_BAD_RE.sub("_", (raw or "").strip()).strip("._-")[:80]
    while ".." in cleaned:
        cleaned = cleaned.replace("..", ".")
    return cleaned if cleaned and cleaned[0].isalnum() else fallback


def _today_yyyymmdd_cn() -> str:
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d")


def _build_round_key(model: str, round_tag: str | None) -> str:
    day = _today_yyyymmdd_cn()
    if round_tag:
        clean_tag = re.sub(r"[^0-9A-Za-z._-]+", "_", round_tag.strip()).strip("_")
        if not clean_tag:
            raise ValueError("round_tag 不合法")
        return f"version_{day}_{model}_{clean_tag}"
    return f"version_{day}_{model}_{secrets.token_hex(3)}"


def _normalize_candidates(
    payload: dict[str, Any],
    *,
    existing_keys: set[str] | None = None,
    start_idx: int = 1,
    default_baseline: bool = True,
    default_key_prefix: str = "candidate_",
) -> list[dict[str, Any]]:
    raw_cands = payload.get("candidates")
    if raw_cands is None:
        # Single-candidate top-level shorthand: agent_id (or "online" / online=true) + description + optional base_url
        agent_id = str(payload.get("agent_id") or "").strip()
        source_mode = str(payload.get("source_mode") or "live").strip().lower()
        online = bool(payload.get("online", False))
        if agent_id.lower() == "online":
            online = True
            agent_id = ""
        if source_mode == "live" and not agent_id and not online:
            raise ValueError("缺少必填参数 candidates（或顶层简写 agent_id / online=true）")
        raw_cands = [
            {
                "candidate_key": payload.get("candidate_key"),
                "agent_id": agent_id,
                "online": online,
                "base_url": payload.get("base_url"),
                "description": payload.get("description") or agent_id or ("线上默认模型" if online else "线上历史基线"),
                "source_mode": source_mode,
                "is_baseline": bool(payload.get("is_baseline", default_baseline)),
            }
        ]
    elif not isinstance(raw_cands, list) or not raw_cands:
        raise ValueError("candidates 必须是非空数组")

    normalized: list[dict[str, Any]] = []
    existing = set(existing_keys or ())
    used_keys: set[str] = set()
    has_explicit_baseline = False

    for offset, item in enumerate(raw_cands):
        idx = start_idx + offset
        if not isinstance(item, dict):
            raise ValueError(f"candidates[{offset}] 必须是对象")
        for bad_k in ("template_task_id", "is_pre", "step", "task_manager_step", "concurrency_limit"):
            if bad_k in item:
                raise ValueError(f"candidates[{offset}] 不允许传入底层调度参数 {bad_k!r}（已由服务端默认路由接管）")

        source_mode = str(item.get("source_mode") or "live").strip().lower()
        if source_mode not in ALLOWED_SOURCE_MODES:
            raise ValueError(f"candidates[{offset}].source_mode 仅支持 {list(ALLOWED_SOURCE_MODES)}")

        online = bool(item.get("online", False))
        agent_id = str(item.get("agent_id") or "").strip()
        if agent_id.lower() == "online":
            online = True
            agent_id = ""
        if online and source_mode != "live":
            raise ValueError(f"candidates[{offset}] 仅 source_mode='live' 允许设置 online=true")
        if online and agent_id:
            raise ValueError(f"candidates[{offset}] online=true 线上默认模型候选不可同时指定 agent_id")
        if source_mode == "live" and not agent_id and not online:
            raise ValueError(f"candidates[{offset}] 缺少必填字段 agent_id（或设置 online=true / agent_id='online'）")

        raw_key = str(item.get("candidate_key") or f"{default_key_prefix}{idx}").strip()
        if not SAFE_KEY_RE.match(raw_key):
            raise ValueError(f"candidate_key={raw_key!r} 不合法（需匹配 ^[A-Za-z0-9_.:-]+$）")
        if raw_key in existing:
            raise FileExistsError(f"候选标识已存在：{raw_key}")
        if raw_key in used_keys:
            raise ValueError(f"candidate_key={raw_key!r} 重复")
        used_keys.add(raw_key)

        base_url = str(item.get("base_url") or "").strip() or None
        default_desc = agent_id if agent_id else ("线上默认模型" if online else f"线上历史基线 ({raw_key})")
        desc = str(item.get("description") or "").strip() or default_desc
        is_base = bool(item.get("is_baseline", False))
        if is_base:
            has_explicit_baseline = True

        normalized.append(
            {
                "candidate_idx": idx,
                "candidate_key": raw_key,
                "agent_id": agent_id,
                "online": online,
                "base_url": base_url,
                "description": desc,
                "source_mode": source_mode,
                "is_baseline": is_base,
            }
        )

    live_online_flags = {c["online"] for c in normalized if c["source_mode"] == "live"}
    if len(live_online_flags) > 1:
        raise ValueError("单次请求不可混用 online=true 线上默认模型候选与指定 agent_id 候选")

    if default_baseline and not has_explicit_baseline and normalized:
        normalized[0]["is_baseline"] = True
    return normalized


class RunQueueFullError(RuntimeError):
    """Raised only when active + queued runs reach `max_concurrent_runs + max_queued_runs`."""

    def __init__(
        self,
        *,
        active_run_ids: list[str],
        queued_run_ids: list[str],
        max_concurrent_runs: int,
        max_queued_runs: int,
        retry_after: int = 30,
    ):
        self.active_run_ids = list(active_run_ids)
        self.queued_run_ids = list(queued_run_ids)
        self.max_concurrent_runs = max_concurrent_runs
        self.max_queued_runs = max_queued_runs
        self.retry_after = retry_after
        super().__init__(
            f"评测队列已满（运行中={len(active_run_ids)}/{max_concurrent_runs}，排队中={len(queued_run_ids)}/{max_queued_runs}），请稍后重试"
        )


class PipelineManager:
    """Manages bounded queue, 6-step execution, streaming eval/translate/cluster, and PG recovery."""

    def __init__(
        self,
        cfg: ServiceConfig,
        store: RunStore,
        *,
        engine: EngineBackend | None = None,
        collector: TraceCollectorAdapter | None = None,
        start_worker: bool = True,
    ):
        self.cfg = cfg
        self.store = store
        self.engine = engine or VendoredEngineBackend(cfg)
        self.collector = collector or create_collector_adapter(cfg)

        self._stop = threading.Event()
        self._wake = threading.Event()
        self._submit_lock = threading.Lock()
        self._active_lock = threading.Lock()
        self._active_threads: dict[str, threading.Thread] = {}
        self._taxonomy_locks: dict[str, threading.Lock] = {}
        self._run_wakes: dict[str, threading.Event] = {}
        self._worker_thread: threading.Thread | None = None

        if start_worker:
            self.start()

    def start(self) -> None:
        if self._worker_thread and self._worker_thread.is_alive():
            return
        self._stop.clear()
        if self.cfg.auto_resume_on_startup:
            self._recover_interrupted_runs()
        self._worker_thread = threading.Thread(
            target=self._scheduler_loop,
            daemon=True,
            name="internal-eval-scheduler",
        )
        self._worker_thread.start()
        self._wake.set()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._wake.set()
        for ev in list(self._run_wakes.values()):
            ev.set()
        if self._worker_thread and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=timeout)
        with self._active_lock:
            threads = list(self._active_threads.values())
        for t in threads:
            if t.is_alive():
                t.join(timeout=timeout)

    def _recover_interrupted_runs(self) -> None:
        interrupted = self.store.list_runs_by_statuses(tuple(RUNNING_STATUSES))
        for run in interrupted:
            rid = run["run_id"]
            if run.get("cancel_requested") or run["status"] == "cancelling":
                self.store.update_run(rid, status="cancelled", stage="cancelled", finished_at=utc_rfc3339())
                self.store.add_event(rid, "recovery", "recovered_cancelled", "服务重启后已将取消中任务置为 cancelled", level="warn")
            else:
                self.store.update_run(rid, status="queued", stage="resume_queued")
                self.store.add_event(rid, "recovery", "resume_queued", "检测到服务重启，任务已自动重新入队并基于 PG 断点续跑", level="warn")

    def _get_taxonomy_lock(self, run_id: str) -> threading.Lock:
        with self._active_lock:
            return self._taxonomy_locks.setdefault(run_id, threading.Lock())

    def _get_run_wake(self, run_id: str) -> threading.Event:
        with self._active_lock:
            return self._run_wakes.setdefault(run_id, threading.Event())

    def _work_dir(self, run_id: str) -> Path:
        return self.cfg.work_root / run_id

    # ---- Public API Actions ------------------------------------------------

    def submit_run(self, payload: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """Step 1: Validate minimal contract and enqueue into PG `ab_rounds`."""
        with self._submit_lock:
            for bad_key in sorted(DEPRECATED_PAYLOAD_KEYS & set(payload.keys())):
                if bad_key in ("count", "question_count", "tier"):
                    raise ValueError(f"参数 {bad_key!r} 已移除，请改用 ratio（0~1）+ seed + filters 控制抽题")
                raise ValueError(f"参数 {bad_key!r} 已废弃或已收归服务端默认路由，请使用新版极简契约")

            idem_key = str(payload.get("idempotency_key") or "").strip()
            if idem_key:
                existing = self.store.get_run_by_idempotency_key(idem_key)
                if existing:
                    return existing, False

            eval_type = validate_eval_type(payload.get("eval_type"), self.cfg.allowed_eval_types)
            candidates = _normalize_candidates(payload)

            raw_extra = payload.get("extra_traces", payload.get("extra_trace_ids"))
            extra_traces = normalize_extra_traces(raw_extra) if raw_extra is not None else []
            dedupe_extra = bool(payload.get("dedupe_extra_traces", True))
            ignore_missing_extra = bool(payload.get("ignore_missing_extra_traces", False))

            bench_key = str(payload.get("bench_key") or "").strip() or None
            filters = normalize_filters(payload.get("filters"))
            ratio = validate_ratio(payload.get("ratio"))
            seed = normalize_seed(payload.get("seed"))

            raw_model = str(payload.get("model") or "").strip()
            if bench_key:
                bench_model = self.store.resolve_bench_model(bench_key)
                if raw_model and raw_model != bench_model:
                    raise ValueError(f"传入的 model={raw_model!r} 与 bench_key={bench_key!r} 所属模型 {bench_model!r} 不一致")
                model = validate_model_name(bench_model)
            else:
                model = validate_model_name(raw_model or DEFAULT_MODEL)

            if not bench_key and not filters and not extra_traces:
                raise ValueError("请至少提供 bench_key、filters 或 extra_traces 之一（防止误跑全量题池）")

            should_sample_bench = bool(bench_key) or bool(filters)
            effective_bench_key = bench_key
            eff_ratio: float | None = None
            filtered_total = 0
            bench_total = 0
            if should_sample_bench:
                eff_ratio = 1.0 if ratio is None else ratio
                if eff_ratio < 1.0 and seed is None:
                    seed = str(secrets.randbelow(900000) + 100000)
                match_info = self.store.count_matching_bench_targets(
                    bench_key=bench_key,
                    model=model,
                    filters=filters,
                )
                effective_bench_key = match_info["bench_key"]
                bench_total = int(match_info["bench_total"])
                filtered_total = int(match_info["filtered_total"])
                if filtered_total <= 0 and not extra_traces:
                    raise ValueError(
                        f"当前筛选条件下题池 {effective_bench_key!r} 命中 0 题（题池总量 {bench_total}），请放宽 filters 条件"
                    )

            callback_url = str(payload.get("callback_url") or "").strip() or None
            if callback_url and not (callback_url.startswith("http://") or callback_url.startswith("https://")):
                raise ValueError("callback_url 必须是有效的 http(s) URL")

            round_tag = str(payload.get("round_tag") or "").strip() or None
            title = str(payload.get("title") or "").strip() or None

            if extra_traces and not ignore_missing_extra:
                missing_tids = self.store.validate_extra_traces(extra_traces, model=model)
                if missing_tids:
                    raise ValueError(f"以下 {len(missing_tids)} 条 extra_traces 在 PG 中不存在：{missing_tids[:20]}")

            running_runs = self.store.list_runs_by_statuses(tuple(RUNNING_STATUSES))
            queued_runs = self.store.list_runs_by_statuses(("queued",))
            max_total = self.cfg.max_concurrent_runs + self.cfg.max_queued_runs
            if len(running_runs) + len(queued_runs) >= max_total:
                raise RunQueueFullError(
                    active_run_ids=[r["run_id"] for r in running_runs],
                    queued_run_ids=[r["run_id"] for r in queued_runs],
                    max_concurrent_runs=self.cfg.max_concurrent_runs,
                    max_queued_runs=self.cfg.max_queued_runs,
                )

            round_key = _build_round_key(model, round_tag)
            if self.store.get_run(round_key) is not None:
                raise FileExistsError(f"轮次标识已存在：{round_key}，请更换 round_tag")

            expected_bench = (
                (filtered_total if eff_ratio >= 1.0 else max(1, min(filtered_total, int(round(filtered_total * eff_ratio)))))
                if (should_sample_bench and filtered_total > 0 and eff_ratio is not None)
                else 0
            )
            sampling_spec = {
                "bench_key": effective_bench_key,
                "filters": filters,
                "ratio": eff_ratio,
                "seed": seed,
                "bench_total": bench_total,
                "filtered_total": filtered_total,
                "expected_bench_count": expected_bench,
            }

            run, created = self.store.create_run(
                {
                    "run_id": round_key,
                    "idempotency_key": idem_key or None,
                    "model": model,
                    "eval_type": eval_type,
                    "version_tag": _today_yyyymmdd_cn(),
                    "title": title,
                    "bench_key": effective_bench_key,
                    "sampling": sampling_spec,
                    "requested_count": expected_bench + len(extra_traces),
                    "candidates": candidates,
                    "extra_traces": extra_traces,
                    "dedupe_extra_traces": dedupe_extra,
                    "ignore_missing_extra_traces": ignore_missing_extra,
                    "callback_url": callback_url,
                }
            )
        self._wake.set()
        return run, created

    def cancel_run(self, run_id: str) -> dict[str, Any] | None:
        # Strictly decoupled from external TaskManager: cancelling an internal-eval run
        # only stops local polling & evaluation workers without cancelling TaskManager tasks.
        run = self.store.request_cancel(run_id)
        if run:
            self._get_run_wake(run_id).set()
        return run

    def retry_failed(
        self,
        run_id: str,
        *,
        stages: list[str] | None = None,
        candidate_keys: list[str] | None = None,
    ) -> dict[str, Any]:
        with self._submit_lock:
            run = self.store.get_run(run_id)
            if not run:
                raise KeyError(run_id)
            if run["status"] in ACTIVE_RUN_STATUSES:
                raise RuntimeError(f"任务当前处于 {run['status']} 状态，请等待结束或先取消后再补跑")
            running_runs = self.store.list_runs_by_statuses(tuple(RUNNING_STATUSES))
            queued_runs = self.store.list_runs_by_statuses(("queued",))
            if len(running_runs) + len(queued_runs) >= self.cfg.max_concurrent_runs + self.cfg.max_queued_runs:
                raise RunQueueFullError(
                    active_run_ids=[r["run_id"] for r in running_runs],
                    queued_run_ids=[r["run_id"] for r in queued_runs],
                    max_concurrent_runs=self.cfg.max_concurrent_runs,
                    max_queued_runs=self.cfg.max_queued_runs,
                )
            res = self.store.reset_failed_cases_for_retry(run_id, stages=stages, candidate_keys=candidate_keys)
        if res.get("resume_total", res["reset_total"]) > 0:
            self._wake.set()
        return res

    def append_candidates(self, run_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Append 1..N candidates to an existing finished round and re-enqueue for execution."""
        with self._submit_lock:
            for bad_key in sorted(DEPRECATED_PAYLOAD_KEYS & set(payload.keys())):
                raise ValueError(f"参数 {bad_key!r} 已废弃或已收归服务端默认路由，请使用新版极简契约")

            run = self.store.get_run(run_id)
            if not run:
                raise KeyError(run_id)
            if run["status"] in ACTIVE_RUN_STATUSES:
                raise RuntimeError(f"任务当前处于 {run['status']} 状态，请等待结束或先取消后再追加候选")

            targets = self.store.get_targets(run_id)
            if not targets:
                raise ValueError(f"轮次 {run_id} 尚无固定题单，无法追加候选")

            existing_cands = self.store.get_candidates(run_id)
            existing_keys = {c["candidate_key"] for c in existing_cands}
            start_idx = max((int(c["candidate_idx"]) for c in existing_cands), default=0) + 1
            key_prefix = (
                "candidate_model_"
                if any(str(k).startswith("candidate_model_") for k in existing_keys)
                else "candidate_"
            )
            new_cands = _normalize_candidates(
                payload,
                existing_keys=existing_keys,
                start_idx=start_idx,
                default_baseline=False,
                default_key_prefix=key_prefix,
            )

            running_runs = self.store.list_runs_by_statuses(tuple(RUNNING_STATUSES))
            queued_runs = self.store.list_runs_by_statuses(("queued",))
            if len(running_runs) + len(queued_runs) >= self.cfg.max_concurrent_runs + self.cfg.max_queued_runs:
                raise RunQueueFullError(
                    active_run_ids=[r["run_id"] for r in running_runs],
                    queued_run_ids=[r["run_id"] for r in queued_runs],
                    max_concurrent_runs=self.cfg.max_concurrent_runs,
                    max_queued_runs=self.cfg.max_queued_runs,
                )

            added = self.store.append_candidates(run_id, new_cands)
        self._wake.set()
        return {"run_id": run_id, "added_candidates": added}

    def update_runtime_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        """Hot-update runtime concurrency / queue / eval_type settings without restart."""
        with self._submit_lock:
            updated = self.cfg.update_runtime_config(patch)
        self._wake.set()
        return updated

    # ---- Scheduler Loop ----------------------------------------------------

    def _scheduler_loop(self) -> None:
        while not self._stop.is_set():
            self._wake.clear()
            try:
                with self._active_lock:
                    for rid in [k for k, t in self._active_threads.items() if not t.is_alive()]:
                        self._active_threads.pop(rid, None)
                    slots = self.cfg.max_concurrent_runs - len(self._active_threads)

                if slots > 0:
                    queued = self.store.list_runs_by_statuses(("queued",))
                    for run in queued[:slots]:
                        rid = run["run_id"]
                        with self._active_lock:
                            if rid in self._active_threads:
                                continue
                            # Mark started immediately before spawning thread so queue position updates cleanly
                            self.store.update_run(
                                rid,
                                status="preparing_bench",
                                stage="preparing_bench",
                                runtime_patch={"started_at": run.get("started_at") or utc_rfc3339()},
                            )
                            t = threading.Thread(
                                target=self._execute_run_safe,
                                args=(rid,),
                                daemon=True,
                                name=f"internal-eval-{rid[:20]}",
                            )
                            self._active_threads[rid] = t
                            t.start()
            except Exception as exc:  # noqa: BLE001
                print(f"[internal-eval][scheduler] error: {exc}", flush=True)
            self._wake.wait(timeout=1.0)

    def _execute_run_safe(self, run_id: str) -> None:
        try:
            self._execute_run(run_id)
        except Exception as exc:  # noqa: BLE001
            self.store.update_run(
                run_id,
                status="failed",
                stage="failed",
                finished_at=utc_rfc3339(),
                runtime_patch={"error_code": "PIPELINE_ERROR", "error_message": str(exc)},
            )
            self.store.add_event(
                run_id,
                "system",
                "run_failed",
                f"任务执行异常终止：{exc}",
                level="error",
                error_code="PIPELINE_ERROR",
            )
            self._send_webhook(run_id, "completed")
        finally:
            with self._active_lock:
                self._active_threads.pop(run_id, None)
            self._wake.set()

    def _is_cancelled(self, run_id: str) -> bool:
        if self._stop.is_set():
            return True
        r = self.store.get_run(run_id)
        return bool(not r or r.get("cancel_requested") or r["status"] in ("cancelling", "cancelled"))

    # ---- 6-Step Execution --------------------------------------------------

    def _execute_run(self, run_id: str) -> None:
        run = self.store.get_run(run_id)
        if not run:
            return
        candidates = self.store.get_candidates(run_id)
        work_dir = self._work_dir(run_id)
        work_dir.mkdir(parents=True, exist_ok=True)
        shared_tax_dir = work_dir / "shared_taxonomy"
        if not shared_tax_dir.exists():
            shared_tax_dir.mkdir(parents=True, exist_ok=True)
            if self.cfg.base_taxonomy_dir.is_dir():
                for src in self.cfg.base_taxonomy_dir.iterdir():
                    if src.is_file():
                        shutil.copy2(src, shared_tax_dir / src.name)

        # ---- Step 2: Auto-sampling & fixed target sheet --------------------
        targets = self.store.get_targets(run_id)
        if not targets:
            extra = run.get("extra") if isinstance(run.get("extra"), dict) else {}
            sampling = dict(run.get("sampling") or extra.get("sampling") or {})
            targets, sample_meta = self.store.sample_bench_targets(
                bench_key=sampling.get("bench_key") or run.get("bench_key"),
                model=run["model"],
                filters=sampling.get("filters") or None,
                ratio=sampling.get("ratio"),
                seed=sampling.get("seed"),
                extra_traces=extra.get("extra_traces") or None,
                dedupe=bool(extra.get("dedupe_extra_traces", True)),
                ignore_missing=bool(extra.get("ignore_missing_extra_traces", False)),
            )
            self.store.set_targets_and_init_cases(run_id, targets)
            sampling_updated = {
                **sampling,
                "bench_key": sample_meta.get("bench_key"),
                "filters": sample_meta.get("filters") or {},
                "ratio": sample_meta.get("ratio"),
                "seed": sample_meta.get("seed"),
                "bench_total": sample_meta.get("bench_total", 0),
                "filtered_total": sample_meta.get("filtered_total", 0),
                "bench_count": sample_meta.get("bench_count", 0),
                "extra_added_count": sample_meta.get("extra_added_count", 0),
                "actual_count": len(targets),
            }
            self.store.update_run(
                run_id,
                bench_id=sample_meta.get("bench_id"),
                actual_count=len(targets),
                extra_patch={"bench_key": sample_meta.get("bench_key"), "sampling": sampling_updated},
            )
            self.store.add_event(
                run_id,
                "preparing_bench",
                "bench_sampled",
                f"已完成抽题与固定题单：{len(targets)} 条（bench_key={sample_meta.get('bench_key') or 'extra_only'}）",
                details=sample_meta,
            )

        if self._is_cancelled(run_id):
            self._mark_cancelled(run_id)
            return

        # Populate any `slice` baseline candidates immediately from PG
        for cand in candidates:
            if cand["source_mode"] == "slice":
                self._populate_slice_candidate(run, cand, targets, work_dir)

        live_candidates = [c for c in candidates if c["source_mode"] == "live"]
        # Filter to live candidates that still have unfinished cases
        active_live: list[dict[str, Any]] = []
        already_ingested: dict[str, set[str]] = {}
        for cand in live_candidates:
            ckey = cand["candidate_key"]
            cases = self.store.get_candidate_cases(run_id, candidate_key=ckey)
            done_set = {c["case_key"] for c in cases if c["status"] in TERMINAL_CASE_STATUSES}
            if len(done_set) < len(targets):
                active_live.append(cand)
                already_ingested[ckey] = done_set

        # ---- Step 3 & Step 4 & Step 5 (live candidates) --------------------
        if active_live:
            self.store.update_run(run_id, status="dispatching", stage="dispatching")
            self._run_live_candidates_streaming(run, active_live, targets, already_ingested, work_dir, shared_tax_dir)

        if self._is_cancelled(run_id):
            self._mark_cancelled(run_id)
            return

        # ---- Step 6: Finalize (final auto_leaf + deliverables + terminal) --
        self.store.update_run(run_id, status="finalizing", stage="finalizing")
        self._finalize_run(run_id, active_live, work_dir, shared_tax_dir)

    def _populate_slice_candidate(
        self,
        run: dict[str, Any],
        cand: dict[str, Any],
        targets: list[dict[str, Any]],
        work_dir: Path,
    ) -> None:
        run_id = run["run_id"]
        ckey = cand["candidate_key"]
        existing = self.store.get_candidate_cases(run_id, candidate_key=ckey)
        if existing and all(c["status"] in TERMINAL_CASE_STATUSES for c in existing):
            return
        ready_cases, missing_targets, summary = self.store.load_historical_slice_cases(targets, run["model"])
        if ready_cases and self.cfg.human_read_enabled and summary.get("hr_missing", 0) > 0:
            missing_oids = [
                int(c["linked_output_id"])
                for c in ready_cases
                if c.get("linked_output_id") is not None and c.get("human_read_status") != "done"
            ]
            if missing_oids:
                try:
                    slice_hr_root = work_dir / "slice_hr"
                    slice_hr_root.mkdir(parents=True, exist_ok=True)
                    with tempfile.TemporaryDirectory(prefix=f"{ckey}-", dir=slice_hr_root) as tmp_slice_hr:
                        hr_work = Path(tmp_slice_hr)
                        exp = self.store.export_missing_historical_hr_inputs(missing_oids, hr_work / "export")
                        if exp.get("missing_count", 0) > 0:
                            hr_out = hr_work / "attribution_human_read.jsonl"
                            self.engine.human_read(
                                input_path=exp["input_path"],
                                attribution_path=exp["attribution_path"],
                                output_path=hr_out,
                                work_dir=hr_work / "run",
                                compact_path=exp.get("compact_path"),
                            )
                            self.store.commit_historical_human_read(hr_out, exp["output_id_by_trace"])
                            for c in ready_cases:
                                c["human_read_status"] = "done"
                except Exception as exc:  # noqa: BLE001
                    self.store.add_event(
                        run_id,
                        "human_read",
                        "slice_hr_degraded",
                        f"历史切片人话补译失败（降级跳过，不阻塞就绪）：{exc}",
                        level="warn",
                        candidate_key=ckey,
                    )

        if ready_cases:
            self.store.commit_ready_cases(run_id, ckey, ready_cases)
            self._maybe_send_first_ready_webhook(run_id)
        for mt in missing_targets:
            self.store.mark_case_stage(
                run_id,
                ckey,
                mt["case_key"],
                status="failed",
                failed_stage="fetch",
                error_code="SLICE_NOT_FOUND",
                error_message=f"PG 历史切片中未找到 trace_id={mt.get('source_trace_id') or mt['case_key']}",
            )
        self.store.add_event(
            run_id,
            "preparing_bench",
            "slice_cloned",
            f"历史基线 {ckey} 零拷贝克隆完成：{summary['cloned_count']}/{summary['total_targets']} 条就绪",
            candidate_key=ckey,
            details=summary,
        )

    def _run_live_candidates_streaming(
        self,
        run: dict[str, Any],
        live_candidates: list[dict[str, Any]],
        targets: list[dict[str, Any]],
        already_ingested: dict[str, set[str]],
        work_dir: Path,
        shared_tax_dir: Path,
    ) -> None:
        run_id = run["run_id"]
        live_keys = [c["candidate_key"] for c in live_candidates]
        cand_by_key = {c["candidate_key"]: c for c in live_candidates}
        wake_ev = self._get_run_wake(run_id)

        state_lock = threading.Lock()
        pending_raw: dict[str, list[dict[str, Any]]] = {k: [] for k in live_keys}
        collector_done: dict[str, bool] = {k: False for k in live_keys}
        raw_record_cache: dict[tuple[str, str], dict[str, Any]] = {}

        def _on_traces(ckey: str, traces: list[dict[str, Any]]) -> None:
            if ckey not in pending_raw:
                return
            accepted: list[dict[str, Any]] = []
            for tr in traces:
                ck = extract_case_key(tr)
                if not ck:
                    continue
                tid, sid, rtime = extract_trace_identity(tr)
                if self.store.mark_case_stage(
                    run_id,
                    ckey,
                    ck,
                    status="fetched",
                    trace_id=tid or f"{run_id}_{ckey}_{ck}",
                    session_id=sid,
                    request_time=rtime,
                ):
                    raw_record_cache[(ckey, ck)] = tr
                    accepted.append(tr)
            if accepted:
                with state_lock:
                    pending_raw[ckey].extend(accepted)
                wake_ev.set()

        def _on_candidate_done(ckey: str, _ev_type: str, details: dict[str, Any]) -> None:
            with state_lock:
                collector_done[ckey] = True
                all_done = all(collector_done.values())
            self.store.add_event(
                run_id,
                "waiting_inference",
                "inference_candidate_done",
                f"候选 {ckey} 推理数据产出结束（共拉取 {details.get('total_ingested', 0)} 条）",
                candidate_key=ckey,
                details=details,
            )
            if all_done and not self._is_cancelled(run_id):
                self.store.update_run(run_id, status="evaluating", stage="evaluating")
            wake_ev.set()

        def _on_inference_progress(inf_prog: dict[str, Any]) -> None:
            self.store.update_run(run_id, runtime_patch={"inference": inf_prog})

        def _save_tm_state(tm_state: dict[str, Any]) -> None:
            self.store.update_run(run_id, runtime_patch={"task_manager": tm_state})

        def _log_event(stage: str, event_type: str, message: str, level: str, details: dict[str, Any] | None) -> None:
            self.store.add_event(run_id, stage, event_type, message, level=level, details=details)

        # Step 3: Dispatch single parallel TaskManager job
        self.collector.dispatch(
            run=run,
            live_candidates=live_candidates,
            targets=targets,
            already_ingested=already_ingested,
            on_traces=_on_traces,
            on_candidate_done=_on_candidate_done,
            on_inference_progress=_on_inference_progress,
            save_tm_state=_save_tm_state,
            cancel_check=lambda: self._is_cancelled(run_id),
            log_event=_log_event,
        )
        self.store.update_run(run_id, status="waiting_inference", stage="waiting_inference")

        # Step 4 & 5: Spawn 1 streaming worker thread per live candidate
        worker_errors: list[Exception] = []

        def _candidate_worker(ckey: str) -> None:
            try:
                self._stream_process_candidate(
                    run=run,
                    cand=cand_by_key[ckey],
                    work_dir=work_dir / ckey,
                    shared_tax_dir=shared_tax_dir,
                    state_lock=state_lock,
                    pending_raw=pending_raw,
                    collector_done=collector_done,
                    raw_record_cache=raw_record_cache,
                    wake_ev=wake_ev,
                )
            except Exception as exc:  # noqa: BLE001
                worker_errors.append(exc)
                self.store.add_event(
                    run_id,
                    "evaluating",
                    "candidate_worker_error",
                    f"候选 {ckey} 流式处理异常：{exc}",
                    level="error",
                    candidate_key=ckey,
                    error_code="WORKER_ERROR",
                )

        threads = [
            threading.Thread(target=_candidate_worker, args=(k,), daemon=True, name=f"stream-{run_id[:12]}-{k}")
            for k in live_keys
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        if worker_errors:
            raise worker_errors[0]

    def _stream_process_candidate(
        self,
        *,
        run: dict[str, Any],
        cand: dict[str, Any],
        work_dir: Path,
        shared_tax_dir: Path,
        state_lock: threading.Lock,
        pending_raw: dict[str, list[dict[str, Any]]],
        collector_done: dict[str, bool],
        raw_record_cache: dict[tuple[str, str], dict[str, Any]],
        wake_ev: threading.Event,
    ) -> None:
        run_id = run["run_id"]
        ckey = cand["candidate_key"]
        work_dir.mkdir(parents=True, exist_ok=True)
        eval_dir = work_dir / "eval"
        tree_dir = work_dir / "cluster_tree"
        eval_dir.mkdir(parents=True, exist_ok=True)
        all_attr_path = eval_dir / "attribution_all.jsonl"

        batch_seq = 0
        pending_cluster_cases: list[dict[str, Any]] = []
        first_cluster_done = False
        last_cluster_ts = time.monotonic()

        def _translate_single(
            case_key: str,
            raw_tr: dict[str, Any] | None,
            attr_row: dict[str, Any],
            *,
            compact_rec: dict[str, Any] | None = None,
        ) -> tuple[dict[str, Any] | None, str, str | None]:
            if not self.cfg.human_read_enabled:
                return None, "skipped", None
            hr_root = work_dir / "hr"
            hr_root.mkdir(parents=True, exist_ok=True)
            expected_hash = compute_attribution_source_hash(attr_row)
            try:
                # Always isolate each translation in a fresh temp work_dir so re-evaluations
                # never append behind stale rows or reuse a mismatched `.state/state.sqlite3`.
                with tempfile.TemporaryDirectory(prefix=f"{case_key}-", dir=hr_root) as tmp_hr_dir:
                    hr_dir = Path(tmp_hr_dir)
                    in_p = hr_dir / "in.jsonl"
                    at_p = hr_dir / "attr.jsonl"
                    out_p = hr_dir / "hr.jsonl"
                    cp_p: Path | None = None
                    in_p.write_text(json.dumps(raw_tr or {}, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
                    at_p.write_text(json.dumps(attr_row, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
                    if isinstance(compact_rec, dict):
                        cp_p = hr_dir / "compact.jsonl"
                        cp_p.write_text(json.dumps(compact_rec, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
                    res = self.engine.human_read(
                        input_path=in_p,
                        attribution_path=at_p,
                        output_path=out_p,
                        work_dir=hr_dir / "work",
                        compact_path=cp_p,
                    )
                    if res.get("skipped"):
                        return None, "skipped", None
                    if out_p.is_file() and out_p.stat().st_size > 0:
                        lines = [ln.strip() for ln in out_p.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
                        picked: dict[str, Any] | None = None
                        for raw_ln in reversed(lines):
                            cand_rec = json.loads(raw_ln)
                            if not isinstance(cand_rec, dict):
                                continue
                            hr_meta = cand_rec.get("_human_read") if isinstance(cand_rec.get("_human_read"), dict) else {}
                            got_hash = str(hr_meta.get("source_hash") or "").strip()
                            if got_hash and got_hash != expected_hash:
                                continue
                            picked = cand_rec
                            break
                        if picked is None and lines:
                            raise ValueError(f"human_read source_hash 不匹配（expected={expected_hash}），拒绝复用旧译文")
                        if picked is not None:
                            hr_summary = _extract_hr_summary(picked)
                            return picked, "done", hr_summary
                return None, "degraded", None
            except Exception as exc:  # noqa: BLE001
                self.store.add_event(
                    run_id,
                    "human_read",
                    "human_read_degraded",
                    f"样本 {case_key} 人话翻译失败（已软降级，不阻塞就绪）：{exc}",
                    level="warn",
                    candidate_key=ckey,
                    case_key=case_key,
                )
                return None, "degraded", None

        def _flush_cluster_batch(*, force: bool = False) -> None:
            nonlocal first_cluster_done, last_cluster_ts
            if not pending_cluster_cases:
                return
            elapsed = time.monotonic() - last_cluster_ts
            should_run = (
                force
                or not first_cluster_done
                or len(pending_cluster_cases) >= self.cfg.cluster_microbatch_size
                or elapsed >= self.cfg.cluster_microbatch_interval_sec
            )
            if not should_run:
                return

            batch = list(pending_cluster_cases)
            pending_cluster_cases.clear()
            try:
                with self._get_taxonomy_lock(run_id):
                    cl_res = self.engine.cluster_incremental(
                        attribution_input=all_attr_path,
                        tree_dir=tree_dir,
                        shared_taxonomy_dir=shared_tax_dir,
                        allow_auto_leaf=False,
                    )
                assignments = cl_res.get("assignments") or {}
                for item in batch:
                    t_assign = assignments.get(item["trace_id"]) or {}
                    for pidx, prob in enumerate(item["problems"]):
                        hit = t_assign.get(pidx)
                        if hit:
                            prob["cluster_code"] = hit["path"]
                            prob["cluster_path"] = hit["path"]
                            prob["cluster_name"] = hit.get("name") or hit["path"]
                            prob["is_edge"] = bool(hit.get("edge", False))
                self.store.commit_ready_cases(run_id, ckey, batch)
                first_cluster_done = True
                last_cluster_ts = time.monotonic()
                self._maybe_send_first_ready_webhook(run_id)
            except Exception as exc:  # noqa: BLE001
                for item in batch:
                    self.store.mark_case_stage(
                        run_id,
                        ckey,
                        item["case_key"],
                        status="failed",
                        trace_id=item["trace_id"],
                        failed_stage="cluster",
                        error_code="CLUSTER_ERROR",
                        error_message=str(exc),
                    )

        while not self._is_cancelled(run_id):
            with state_lock:
                chunk = list(pending_raw[ckey])
                pending_raw[ckey].clear()
                is_done = collector_done[ckey]

            if chunk:
                batch_seq += 1
                bdir = eval_dir / f"batch_{batch_seq:04d}"
                bdir.mkdir(parents=True, exist_ok=True)
                raw_p = bdir / "raw.jsonl"
                prep_p = bdir / "prepared.jsonl"
                prep_audit = bdir / "prepare_audit.jsonl"
                attr_p = bdir / "attribution.jsonl"
                comp_p = bdir / "compact.jsonl"
                eval_audit = bdir / "eval_audit.jsonl"

                with raw_p.open("w", encoding="utf-8") as fh:
                    for tr in chunk:
                        fh.write(json.dumps(tr, ensure_ascii=False, separators=(",", ":")) + "\n")

                eval_ver = _safe_ident(cand.get("agent_id") or ckey, ckey)
                prep_report = self.engine.prepare(
                    raw_input_path=raw_p,
                    output_path=prep_p,
                    audit_path=prep_audit,
                    batch_id=_safe_ident(run_id, "run"),
                    version=eval_ver,
                )
                rejected_keys: set[str] = set()
                for issue in prep_report.get("audit_issues") or []:
                    sev = str(issue.get("severity") or issue.get("status") or "").strip().lower()
                    if sev in ("reject", "rejected", "error"):
                        rck = extract_case_key(issue)
                        if rck:
                            rejected_keys.add(rck)
                            self.store.mark_case_stage(
                                run_id,
                                ckey,
                                rck,
                                status="rejected",
                                failed_stage="prepare",
                                error_code=str(issue.get("reason") or "PREPARE_REJECTED")[:64],
                                error_message=str(
                                    issue.get("detail") or issue.get("reason") or issue.get("message") or "清洗校验未通过"
                                ),
                            )

                prepared_keys = [
                    ck for tr in chunk if (ck := extract_case_key(tr)) and ck not in rejected_keys
                ]
                for ck in prepared_keys:
                    self.store.mark_case_stage(run_id, ckey, ck, status="evaluating")

                if prep_p.is_file() and prep_p.stat().st_size > 0:
                    prepared_lines_by_ck: dict[str, str] = {}
                    for raw_ln in prep_p.read_text(encoding="utf-8", errors="replace").splitlines():
                        if not raw_ln.strip():
                            continue
                        try:
                            prec = json.loads(raw_ln)
                        except ValueError:
                            continue
                        if isinstance(prec, dict):
                            pck = extract_case_key(prec)
                            if pck:
                                prepared_lines_by_ck[pck] = raw_ln

                    def _accept_complete_eval_row(
                        row: dict[str, Any],
                        parsed: dict[str, Any],
                        cur_compacts: dict[str, dict[str, Any]],
                        cur_missing_compacts: set[str],
                    ) -> None:
                        ck = parsed.get("case_key")
                        if not ck:
                            return
                        tid = parsed["trace_id"] or f"{run_id}_{ckey}_{ck}"
                        self.store.mark_case_stage(
                            run_id,
                            ckey,
                            ck,
                            status="evaluated",
                            trace_id=tid,
                            session_id=parsed["session_id"],
                            request_time=parsed["request_time"],
                        )
                        with all_attr_path.open("a", encoding="utf-8") as afh:
                            afh.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")

                        raw_tr = raw_record_cache.get((ckey, ck))
                        comp_rec = cur_compacts.get(ck)
                        if comp_rec is None:
                            cur_missing_compacts.add(ck)
                        hr_rec, hr_status, hr_summary = _translate_single(ck, raw_tr, row, compact_rec=comp_rec)
                        self.store.mark_case_stage(run_id, ckey, ck, status="translated")

                        probs = []
                        for pidx, p in enumerate(parsed["problems"]):
                            probs.append(
                                {
                                    "scope": str(p.get("scope") or "turn"),
                                    "turn_index": int(p.get("turn_index") or 0),
                                    "problem_index": pidx,
                                    "severity": str(p.get("severity") or "P4"),
                                    "component": str(p.get("component") or ""),
                                    "label": str(p.get("label") or ""),
                                    "cluster_code": None,
                                    "cluster_path": None,
                                    "cluster_name": None,
                                    "is_edge": False,
                                }
                            )
                        case_payload = {
                            "case_key": ck,
                            "trace_id": tid,
                            "session_id": parsed["session_id"],
                            "request_time": parsed["request_time"],
                            "attribution_summary": parsed["summary"],
                            "is_correct": parsed["is_correct"],
                            "eval_coverage": parsed.get("eval_coverage"),
                            "failed_components": parsed.get("failed_components"),
                            "problems": probs,
                            "human_read_status": hr_status,
                            "human_read_summary": hr_summary,
                            "input_record": raw_tr,
                            "attribution_record": row,
                            "compact_record": comp_rec,
                            "human_read_record": hr_rec,
                        }
                        if not probs:
                            # GOLD: immediately ready & visible in PG!
                            self.store.commit_ready_cases(run_id, ckey, [case_payload])
                            self._maybe_send_first_ready_webhook(run_id)
                        else:
                            pending_cluster_cases.append(case_payload)
                            _flush_cluster_batch(force=False)

                    def _reconcile_compacts(
                        cur_comp_p: Path,
                        cur_compacts: dict[str, dict[str, Any]],
                        cur_missing_compacts: set[str],
                    ) -> None:
                        if cur_missing_compacts and cur_comp_p.is_file() and cur_comp_p.stat().st_size > 0:
                            for raw_line in cur_comp_p.read_text(encoding="utf-8", errors="replace").splitlines():
                                if not raw_line.strip():
                                    continue
                                try:
                                    crow = json.loads(raw_line)
                                except ValueError:
                                    continue
                                if isinstance(crow, dict):
                                    cck = extract_case_key(crow)
                                    if cck and cck not in cur_compacts:
                                        cur_compacts[cck] = crow
                        if cur_missing_compacts and cur_compacts:
                            pending_by_ck = {
                                item["case_key"]: item for item in pending_cluster_cases if isinstance(item, dict)
                            }
                            late_committed: dict[str, dict[str, Any]] = {}
                            for mck in cur_missing_compacts:
                                crec = cur_compacts.get(mck)
                                if not isinstance(crec, dict):
                                    continue
                                if mck in pending_by_ck:
                                    pending_by_ck[mck]["compact_record"] = crec
                                else:
                                    late_committed[mck] = crec
                            if late_committed:
                                self.store.backfill_case_compacts(run_id, ckey, late_committed)

                    def _run_eval_pass(
                        cur_prep_p: Path,
                        cur_attr_p: Path,
                        cur_comp_p: Path,
                        cur_audit_p: Path,
                    ) -> tuple[dict[str, dict[str, Any]], set[str]]:
                        cur_compacts: dict[str, dict[str, Any]] = {}
                        cur_missing_compacts: set[str] = set()
                        pass_incomplete: dict[str, dict[str, Any]] = {}
                        pass_errored: set[str] = set()

                        def _on_compact_row(crow: dict[str, Any]) -> None:
                            cck = extract_case_key(crow)
                            if cck:
                                cur_compacts[cck] = crow

                        def _on_eval_row(row: dict[str, Any]) -> None:
                            parsed = extract_attribution_result(row)
                            ck = parsed.get("case_key")
                            if not ck:
                                return
                            if parsed.get("is_incomplete_coverage"):
                                # Guardrail: NEVER enter human_read / ready when eval coverage is partial
                                pass_incomplete[ck] = parsed
                                return
                            _accept_complete_eval_row(row, parsed, cur_compacts, cur_missing_compacts)

                        def _on_eval_err(case_ref: str, err_msg: str) -> None:
                            ck = extract_case_key({"case_id": case_ref})
                            if ck:
                                pass_errored.add(ck)
                                self.store.mark_case_stage(
                                    run_id,
                                    ckey,
                                    ck,
                                    status="failed",
                                    failed_stage="eval",
                                    error_code="EVAL_ERROR",
                                    error_message=err_msg,
                                )

                        self.engine.evaluate_streaming(
                            input_path=cur_prep_p,
                            output_path=cur_attr_p,
                            audit_path=cur_audit_p,
                            batch_id=_safe_ident(run_id, "run"),
                            version=eval_ver,
                            on_row=_on_eval_row,
                            on_case_error=_on_eval_err,
                            cancel_check=lambda: self._is_cancelled(run_id),
                            compact_output=cur_comp_p,
                            on_compact_row=_on_compact_row,
                        )
                        _reconcile_compacts(cur_comp_p, cur_compacts, cur_missing_compacts)
                        return pass_incomplete, pass_errored

                    incomplete_cases, _ = _run_eval_pass(prep_p, attr_p, comp_p, eval_audit)

                    # Isolated single/micro-batch retry for incomplete-coverage cases
                    max_cov_retries = max(0, int(self.cfg.eval_coverage_retries))
                    attempts_used = 0
                    while incomplete_cases and attempts_used < max_cov_retries and not self._is_cancelled(run_id):
                        retryable = [ck for ck in incomplete_cases if ck in prepared_lines_by_ck]
                        if not retryable:
                            break
                        attempts_used += 1
                        self.store.add_event(
                            run_id,
                            "eval",
                            "eval_coverage_retry",
                            f"检测到 {len(retryable)} 条样本评测覆盖不全，触发第 {attempts_used}/{max_cov_retries} 次隔离重评",
                            level="warn",
                            candidate_key=ckey,
                            details={"attempt": attempts_used, "case_keys": retryable},
                        )
                        rdir = bdir / f"retry_cov_{attempts_used}"
                        rdir.mkdir(parents=True, exist_ok=True)
                        r_prep = rdir / "prepared.jsonl"
                        r_prep.write_text(
                            "\n".join(prepared_lines_by_ck[ck] for ck in retryable) + "\n",
                            encoding="utf-8",
                        )
                        retry_incomplete, retry_errored = _run_eval_pass(
                            r_prep,
                            rdir / "attribution.jsonl",
                            rdir / "compact.jsonl",
                            rdir / "eval_audit.jsonl",
                        )
                        next_incomplete: dict[str, dict[str, Any]] = {}
                        for ck, prev_parsed in incomplete_cases.items():
                            if ck not in prepared_lines_by_ck:
                                next_incomplete[ck] = prev_parsed
                            elif ck in retry_incomplete:
                                next_incomplete[ck] = retry_incomplete[ck]
                            elif ck in retry_errored:
                                continue  # already marked EVAL_ERROR
                        incomplete_cases = next_incomplete

                    # Any cases still incomplete after retries -> mark failed (INCOMPLETE_EVAL_COVERAGE)
                    for ck, parsed in incomplete_cases.items():
                        tid = parsed.get("trace_id") or f"{run_id}_{ckey}_{ck}"
                        reason = parsed.get("incomplete_coverage_reason") or "评测覆盖不完整"
                        err_msg = f"评测覆盖不全（已重试 {attempts_used} 次仍未完整覆盖）：{reason}"
                        fcomps = parsed.get("failed_components") or []
                        self.store.mark_case_stage(
                            run_id,
                            ckey,
                            ck,
                            status="failed",
                            trace_id=tid,
                            session_id=parsed.get("session_id"),
                            request_time=parsed.get("request_time"),
                            failed_stage="eval",
                            error_code="INCOMPLETE_EVAL_COVERAGE",
                            error_message=err_msg,
                            extra_patch={
                                "eval_coverage": "partial",
                                "failed_components": fcomps,
                            },
                        )
                        self.store.add_event(
                            run_id,
                            "eval",
                            "incomplete_eval_coverage",
                            f"样本 {ck} {err_msg}，已拦截禁止进入 ready",
                            level="error",
                            candidate_key=ckey,
                            case_key=ck,
                            error_code="INCOMPLETE_EVAL_COVERAGE",
                            details={
                                "eval_coverage": "partial",
                                "failed_components": fcomps,
                                "retries": attempts_used,
                                "reason": reason,
                            },
                        )

            _flush_cluster_batch(force=is_done)
            if is_done and not pending_raw[ckey]:
                break
            wake_ev.wait(timeout=0.5)
            wake_ev.clear()

        # Mark any remaining non-terminal cases as failed after collector & eval finished
        if not self._is_cancelled(run_id):
            leftover = self.store.get_candidate_cases(
                run_id,
                candidate_key=ckey,
                statuses=("pending", "fetched", "prepared", "evaluating"),
            )
            for lc in leftover:
                st_cur = lc["status"]
                is_eval_gap = st_cur in ("prepared", "evaluating")
                self.store.mark_case_stage(
                    run_id,
                    ckey,
                    lc["case_key"],
                    status="failed",
                    failed_stage="eval" if is_eval_gap else "fetch",
                    error_code="EVAL_NO_OUTPUT" if is_eval_gap else "TRACE_MISSING",
                    error_message="评测执行结束但未产出归因结果" if is_eval_gap else "推理任务结束但未产出该样本 trace",
                )

    def _finalize_run(
        self,
        run_id: str,
        live_candidates: list[dict[str, Any]],
        work_dir: Path,
        shared_tax_dir: Path,
    ) -> None:
        # Final auto_leaf clustering pass & PG refresh
        for cand in live_candidates:
            ckey = cand["candidate_key"]
            all_attr = work_dir / ckey / "eval" / "attribution_all.jsonl"
            tree_dir = work_dir / ckey / "cluster_tree"
            if self.cfg.cluster_final_auto_leaf and all_attr.is_file() and all_attr.stat().st_size > 0:
                try:
                    with self._get_taxonomy_lock(run_id):
                        cl_res = self.engine.cluster_incremental(
                            attribution_input=all_attr,
                            tree_dir=tree_dir,
                            shared_taxonomy_dir=shared_tax_dir,
                            allow_auto_leaf=True,
                        )
                    assignments = cl_res.get("assignments") or {}
                    ready_cases = self.store.get_candidate_cases(run_id, candidate_key=ckey, statuses=("ready",))
                    updates = []
                    for c in ready_cases:
                        probs = c.get("problems") or []
                        if not probs:
                            continue
                        t_assign = assignments.get(c["trace_id"]) or {}
                        new_probs = []
                        for pidx, p in enumerate(probs):
                            np = dict(p)
                            hit = t_assign.get(pidx)
                            if hit:
                                np["cluster_code"] = hit["path"]
                                np["cluster_path"] = hit["path"]
                                np["cluster_name"] = hit.get("name") or hit["path"]
                                np["is_edge"] = bool(hit.get("edge", False))
                            new_probs.append(np)
                        updates.append({"case_key": c["case_key"], "problems": new_probs})
                    ref_res = self.store.refresh_cluster_assignments(run_id, ckey, updates, tree_dir=tree_dir)
                    self.store.add_event(
                        run_id,
                        "finalizing",
                        "final_cluster_synced",
                        f"候选 {ckey} 收尾聚类同步完成（更新 {ref_res['updated']} 条样本归属）",
                        candidate_key=ckey,
                        details=ref_res,
                    )
                except Exception as exc:  # noqa: BLE001
                    self.store.add_event(
                        run_id,
                        "finalizing",
                        "final_cluster_warn",
                        f"候选 {ckey} 收尾重聚异常（保留增量聚类结果）：{exc}",
                        level="warn",
                        candidate_key=ckey,
                    )

        all_cases = self.store.get_candidate_cases(run_id)
        ready_n = sum(1 for c in all_cases if c["status"] == "ready")
        failed_n = sum(1 for c in all_cases if c["status"] in ("failed", "rejected"))
        if ready_n == 0 and all_cases:
            final_status = "failed"
        elif failed_n > 0:
            final_status = "completed_with_errors"
        else:
            final_status = "succeeded"

        self.store.update_run(run_id, status=final_status, stage=final_status, finished_at=utc_rfc3339())
        self.store.add_event(
            run_id,
            "finalizing",
            "run_finished",
            f"评测任务已结束：status={final_status}（ready={ready_n}, failed={failed_n}）",
            details={"ready": ready_n, "failed": failed_n},
        )
        self._send_webhook(run_id, "completed")
        if self.cfg.cleanup_work_on_finish and work_dir.is_dir():
            shutil.rmtree(work_dir, ignore_errors=True)

    def _mark_cancelled(self, run_id: str) -> None:
        self.store.update_run(run_id, status="cancelled", stage="cancelled", finished_at=utc_rfc3339())
        self.store.add_event(run_id, "cancel", "run_cancelled", "任务已取消并停止执行", level="warn")
        self._send_webhook(run_id, "completed")

    # ---- Webhook Notifications ---------------------------------------------

    def _maybe_send_first_ready_webhook(self, run_id: str) -> None:
        run = self.store.get_run(run_id)
        if not run or not run.get("callback_url"):
            return
        rt = run.get("runtime") if isinstance(run.get("runtime"), dict) else {}
        if rt.get("first_ready_sent"):
            return
        self.store.update_run(run_id, runtime_patch={"first_ready_sent": True})
        self._send_webhook(run_id, "first_ready")

    def _send_webhook(self, run_id: str, event_type: str) -> None:
        prog = self.store.get_run_progress(run_id)
        if not prog or not prog.get("callback_url"):
            return
        url = str(prog["callback_url"])
        body = json.dumps(
            {
                "event": event_type,
                "run_id": run_id,
                "status": prog["status"],
                "step": prog["step"],
                "progress": prog["progress"],
                "latest_seq": prog["latest_seq"],
                "timestamp": utc_rfc3339(),
            },
            ensure_ascii=False,
        ).encode("utf-8")

        def _post() -> None:
            for attempt in range(max(1, self.cfg.webhook_retries)):
                req = urllib.request.Request(
                    url,
                    data=body,
                    headers={"Content-Type": "application/json", "User-Agent": "internal-eval-webhook/2.0"},
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(req, timeout=self.cfg.webhook_timeout_sec):
                        return
                except Exception:
                    if attempt + 1 < self.cfg.webhook_retries:
                        time.sleep(min(2.0 * (attempt + 1), 6.0))

        threading.Thread(target=_post, daemon=True, name=f"webhook-{event_type}-{run_id[:12]}").start()


def _extract_hr_summary(hr_rec: dict[str, Any]) -> str | None:
    if not isinstance(hr_rec, dict):
        return None
    turns = hr_rec.get("turns") if isinstance(hr_rec.get("turns"), list) else []
    parts = [str(t.get("summary") or "").strip() for t in turns if isinstance(t, dict) and t.get("summary")]
    text = "\n".join(parts).strip()
    return text or None
