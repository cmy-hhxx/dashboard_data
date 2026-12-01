"""Single-source-of-truth run store backed directly by PG 16 + Multi-Frame Zstd (`pg_data_core`).

Zero SQLite:
- Production uses `PgRunStore`, reading/writing PG `bench_sets`/`bench_items` and
  `ab_rounds`/`ab_candidates`/`ab_targets`/`ab_candidate_cases`/`ab_candidate_problems`/`ab_run_events`
  with Blob-First multi-frame Zstd packs.
- Unit / E2E / mount tests use `InMemoryRunStore` with the exact same `RunStore` contract
  so tests run fast locally with zero external dependencies.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import threading
from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from .bench_sampler import (
    ORIGIN_BENCH,
    ORIGIN_BOTH,
    ORIGIN_EXTRA,
    deterministic_sample,
    extract_history_messages,
    matches_filters,
    normalize_extra_traces,
)
from .config import (
    DEFAULT_ALLOWED_EVAL_TYPES,
    SEVERITY_ORDER,
    SEVERITY_RANK,
    ServiceConfig,
    build_enum_catalog,
)
from .timeutil import parse_rfc3339, utc_now, utc_rfc3339

TERMINAL_RUN_STATUSES = frozenset({"succeeded", "completed_with_errors", "failed", "cancelled"})
RUNNING_STATUSES = frozenset(
    {"preparing_bench", "dispatching", "waiting_inference", "evaluating", "finalizing", "cancelling"}
)
ACTIVE_RUN_STATUSES = frozenset({"queued", *RUNNING_STATUSES})
TERMINAL_CASE_STATUSES = frozenset({"ready", "failed", "rejected"})

STEP_INFO: dict[str, tuple[int, str]] = {
    "queued": (1, "业务方发送评测信号（排队中）"),
    "preparing_bench": (2, "自动抽题与固定题单"),
    "dispatching": (3, "下发推理任务"),
    "waiting_inference": (4, "等待推理数据产出"),
    "evaluating": (5, "逐条归因评测与聚类"),
    "finalizing": (6, "流式落库与收尾汇总"),
    "cancelling": (6, "取消中"),
    "succeeded": (6, "评测完成"),
    "completed_with_errors": (6, "评测完成（含部分失败）"),
    "failed": (6, "评测失败"),
    "cancelled": (6, "评测已取消"),
}

CLUSTER_DELIVERABLES = (
    "cluster_tree.json",
    "cluster_tree.txt",
    "cluster_brief.md",
    "cluster_summary.md",
    "cluster_matrix.png",
    "leaves.tsv",
    "syndrome.md",
    "syndrome.json",
    "verify.json",
    "MANIFEST.json",
)
_VER_DIGITS_RE = re.compile(r"(\d{8})")


def compute_severity_stats(problems: list[dict[str, Any]]) -> tuple[bool, str, dict[str, int]]:
    counts = {s: 0 for s in ("P0", "P1", "P2", "P3", "P4")}
    for p in problems or []:
        sev = str(p.get("severity") or "").strip().upper()
        if sev in counts:
            counts[sev] += 1
    if not problems:
        return True, "GOLD", counts
    for sev in ("P0", "P1", "P2", "P3", "P4"):
        if counts[sev] > 0:
            return False, sev, counts
    return False, "P4", counts


def _iso_str(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        return utc_rfc3339(val)
    if isinstance(val, date):
        return val.isoformat()
    return str(val)


def _match_source_origin(target_origin: str, wanted: str | None) -> bool:
    if not wanted or not wanted.strip():
        return True
    w = wanted.strip()
    o = (target_origin or ORIGIN_BENCH).strip() or ORIGIN_BENCH
    if w == ORIGIN_BENCH:
        return o in (ORIGIN_BENCH, ORIGIN_BOTH)
    if w == ORIGIN_EXTRA:
        return o in (ORIGIN_EXTRA, ORIGIN_BOTH)
    return o == w


def extract_final_answer(record: Any) -> str | None:
    """Extract final assistant answer text from a raw trace/input record."""
    if not isinstance(record, dict):
        return None
    for direct in ("final_answer", "answer", "response"):
        val = record.get(direct)
        if isinstance(val, str) and val.strip():
            return val.strip()
    traces = record.get("traces") if isinstance(record.get("traces"), list) else []
    t0 = traces[0] if traces and isinstance(traces[0], dict) else {}
    for msgs in (record.get("messages"), t0.get("messages"), record.get("message_pool"), t0.get("message_pool")):
        if not isinstance(msgs, list):
            continue
        for msg in reversed(msgs):
            if not isinstance(msg, dict):
                continue
            role = str(msg.get("role") or "").strip().lower()
            mtype = str(msg.get("type") or "").strip().lower()
            if role == "assistant" or mtype in ("final_answer", "assistant_message"):
                content = msg.get("content")
                if isinstance(content, str) and content.strip():
                    return content.strip()
    return None


def _compare_case_outcome(base_case: dict[str, Any], target_case: dict[str, Any]) -> str:
    b_sev = SEVERITY_RANK.get(str(base_case.get("max_severity") or ("GOLD" if base_case.get("is_gold") else "P4")).upper(), 4)
    t_sev = SEVERITY_RANK.get(str(target_case.get("max_severity") or ("GOLD" if target_case.get("is_gold") else "P4")).upper(), 4)
    if t_sev > b_sev:
        return "improved"
    if t_sev < b_sev:
        return "regressed"
    b_cnt = int(base_case.get("problem_count") or 0)
    t_cnt = int(target_case.get("problem_count") or 0)
    if t_cnt < b_cnt:
        return "improved"
    if t_cnt > b_cnt:
        return "regressed"
    return "unchanged"


def _build_embedded_summary(
    candidates: list[dict[str, Any]],
    by_cand: dict[str, list[dict[str, Any]]],
    is_terminal_run: bool,
) -> dict[str, Any]:
    """Build lightweight business summary embedded directly in `GET /runs/{run_id}`."""
    ready_statuses = {"ready", "evaluated"} if is_terminal_run else {"ready"}
    baseline = next((c for c in candidates if c.get("is_baseline")), candidates[0] if candidates else None)
    baseline_key = baseline["candidate_key"] if baseline else None

    ready_by_cand_key: dict[str, dict[str, dict[str, Any]]] = {}
    cand_summaries: list[dict[str, Any]] = []
    metrics_by_key: dict[str, dict[str, Any]] = {}

    for c in candidates:
        ckey = c["candidate_key"]
        cl = by_cand.get(ckey, [])
        ready = [row for row in cl if str(row.get("status") or "") in ready_statuses]
        ready_by_cand_key[ckey] = {row["case_key"]: row for row in ready}
        ready_n = len(ready)
        gold_n = sum(1 for row in ready if row.get("is_gold"))
        prob_traces = ready_n - gold_n
        total_probs = sum(int(row.get("problem_count") or 0) for row in ready)
        sev_dist = {s: 0 for s in SEVERITY_ORDER}
        issue_counts: Counter[str] = Counter()
        issue_names: dict[str, str] = {}
        for row in ready:
            sev = str(row.get("max_severity") or ("GOLD" if row.get("is_gold") else "P4")).upper()
            if sev in sev_dist:
                sev_dist[sev] += 1
            seen_codes: set[str] = set()
            for p in row.get("problems") or []:
                code = str(p.get("cluster_code") or p.get("cluster_path") or p.get("label") or "").strip()
                if not code:
                    continue
                seen_codes.add(code)
                if p.get("cluster_name"):
                    issue_names[code] = str(p["cluster_name"])
                elif p.get("label") and code not in issue_names:
                    issue_names[code] = str(p["label"])
            for code in seen_codes:
                issue_counts[code] += 1
        p0p1 = sev_dist["P0"] + sev_dist["P1"]
        pass_rate = round(gold_n / ready_n, 4) if ready_n else 0.0
        problem_rate = round(prob_traces / ready_n, 4) if ready_n else 0.0
        p0p1_rate = round(p0p1 / ready_n, 4) if ready_n else 0.0
        avg_probs = round(total_probs / ready_n, 4) if ready_n else 0.0
        top_issues = [
            {
                "code": code,
                "name": issue_names.get(code, code),
                "traces": cnt,
                "rate": round(cnt / ready_n, 4) if ready_n else 0.0,
            }
            for code, cnt in issue_counts.most_common(5)
        ]
        item = {
            "candidate_key": ckey,
            "agent_id": c.get("agent_id") or "",
            "description": c.get("description") or ckey,
            "is_baseline": bool(c.get("is_baseline")),
            "ready_count": ready_n,
            "pass_rate": pass_rate,
            "problem_rate": problem_rate,
            "p0p1_rate": p0p1_rate,
            "avg_problems": avg_probs,
            "severity_dist": sev_dist,
            "top_issues": top_issues,
        }
        metrics_by_key[ckey] = item
        cand_summaries.append(item)

    if baseline_key and len(candidates) >= 2:
        base_map = ready_by_cand_key.get(baseline_key, {})
        base_m = metrics_by_key.get(baseline_key, {})
        for item in cand_summaries:
            ckey = item["candidate_key"]
            if ckey == baseline_key:
                continue
            t_map = ready_by_cand_key.get(ckey, {})
            paired_keys = sorted(set(base_map.keys()) & set(t_map.keys()))
            imp = reg = unch = 0
            for pk in paired_keys:
                outcome = _compare_case_outcome(base_map[pk], t_map[pk])
                if outcome == "improved":
                    imp += 1
                elif outcome == "regressed":
                    reg += 1
                else:
                    unch += 1
            item["vs_baseline"] = {
                "baseline_key": baseline_key,
                "paired_count": len(paired_keys),
                "improved": imp,
                "regressed": reg,
                "unchanged": unch,
                "pass_rate_delta": round(item["pass_rate"] - base_m.get("pass_rate", 0.0), 4),
                "p0p1_rate_delta": round(item["p0p1_rate"] - base_m.get("p0p1_rate", 0.0), 4),
            }

    return {
        "baseline_key": baseline_key,
        "candidates": cand_summaries,
    }


def _format_by_case_results(
    *,
    filtered_flat: list[dict[str, Any]],
    candidates: list[dict[str, Any]],
    targets_by_key: dict[str, dict[str, Any]],
    include_answer: bool,
    offset: int,
    limit: int,
) -> dict[str, Any]:
    """Group filtered cases by `case_key` into business-friendly per-question records."""
    baseline = next((c for c in candidates if c.get("is_baseline")), candidates[0] if candidates else None)
    baseline_key = baseline["candidate_key"] if baseline else None
    primary_target = next((c for c in candidates if c["candidate_key"] != baseline_key), None)
    primary_target_key = primary_target["candidate_key"] if primary_target else None

    grouped: dict[str, dict[str, dict[str, Any]]] = {}
    order_keys: list[str] = []
    for row in filtered_flat:
        ck = row["case_key"]
        if ck not in grouped:
            grouped[ck] = {}
            order_keys.append(ck)
        grouped[ck][row["candidate_key"]] = row

    order_keys.sort(key=lambda k: (int((targets_by_key.get(k) or {}).get("eq_index") or 0), k))
    total = len(order_keys)
    page_keys = order_keys[offset : offset + limit]

    items: list[dict[str, Any]] = []
    for ck in page_keys:
        t = targets_by_key.get(ck) or {}
        cand_rows = grouped[ck]
        cand_view: dict[str, Any] = {}
        for c in candidates:
            ckey = c["candidate_key"]
            cr = cand_rows.get(ckey)
            if not cr:
                continue
            summary_zh = cr.get("human_read_summary") or cr.get("attribution_summary") or ""
            entry: dict[str, Any] = {
                "agent_id": cr.get("agent_id") or "",
                "description": cr.get("description") or ckey,
                "status": cr.get("status"),
                "is_gold": bool(cr.get("is_gold")),
                "max_severity": cr.get("max_severity"),
                "problem_count": int(cr.get("problem_count") or 0),
                "summary_zh": summary_zh,
                "problems": [
                    {
                        "severity": p.get("severity"),
                        "label": p.get("label"),
                        "cluster_code": p.get("cluster_code") or p.get("cluster_path"),
                        "cluster_name": p.get("cluster_name") or "",
                    }
                    for p in (cr.get("problems") or [])
                ],
            }
            if include_answer:
                entry["answer"] = cr.get("answer")
            cand_view[ckey] = entry

        diff_val: str | None = None
        if baseline_key and primary_target_key and baseline_key in cand_rows and primary_target_key in cand_rows:
            diff_val = _compare_case_outcome(cand_rows[baseline_key], cand_rows[primary_target_key])

        items.append(
            {
                "case_key": ck,
                "eq_index": int(t.get("eq_index") or 0),
                "question": t.get("question") or "",
                "task": t.get("task") or "",
                "sub_task": t.get("subtask") or "",
                "turn_type": t.get("turn") or "single",
                "bench_severity": t.get("bench_severity") or "",
                "source_origin": t.get("source_origin") or ORIGIN_BENCH,
                "diff": diff_val,
                "candidates": cand_view,
            }
        )

    return {
        "view": "by_case",
        "total": total,
        "limit": limit,
        "offset": offset,
        "has_more": offset + len(items) < total,
        "items": items,
    }


def build_progress_payload(
    *,
    run: dict[str, Any],
    candidates: list[dict[str, Any]],
    cases: list[dict[str, Any]],
    latest_seq: int,
    queue_position: int,
    queued_ahead: int,
) -> dict[str, Any]:
    """Assemble the unified 6-step progress payload for `GET /runs/{run_id}`."""
    status = str(run.get("status") or "queued")
    step_num, step_name = STEP_INFO.get(status, (1, status))
    runtime = run.get("runtime") if isinstance(run.get("runtime"), dict) else {}

    by_cand: dict[str, list[dict[str, Any]]] = {c["candidate_key"]: [] for c in candidates}
    for case in cases:
        by_cand.setdefault(case["candidate_key"], []).append(case)

    total_targets = int(run.get("actual_count") or 0)
    expected_per_cand = total_targets or max((len(v) for v in by_cand.values()), default=0)

    agg_fetched = agg_prepared = agg_evaluated = agg_translated = agg_clustered = 0
    agg_ready = agg_failed = agg_rejected = agg_pending = 0
    cand_progress: list[dict[str, Any]] = []

    for c in candidates:
        ckey = c["candidate_key"]
        cl = by_cand.get(ckey, [])
        c_total = len(cl) or expected_per_cand
        c_pending = c_fetched = c_prepared = c_evaluated = c_translated = c_clustered = 0
        c_ready = c_failed = c_rejected = 0
        sev_dist = {s: 0 for s in SEVERITY_ORDER}

        is_terminal_run = status in TERMINAL_RUN_STATUSES
        for row in cl:
            st = str(row.get("status") or "pending")
            hr_st = str(row.get("human_read_status") or "")
            if st == "ready" or (is_terminal_run and st == "evaluated"):
                c_fetched += 1
                c_prepared += 1
                c_evaluated += 1
                if hr_st in ("done", "degraded", "skipped", ""):
                    c_translated += 1
                c_clustered += 1
                c_ready += 1
                sev = row.get("max_severity") or ("GOLD" if row.get("is_gold") else "P4")
                if sev in sev_dist:
                    sev_dist[sev] += 1
            elif st == "pending":
                c_pending += 1
            elif st == "fetched":
                c_fetched += 1
            elif st == "prepared":
                c_fetched += 1
                c_prepared += 1
            elif st == "evaluating":
                c_fetched += 1
                c_prepared += 1
            elif st == "evaluated":
                c_fetched += 1
                c_prepared += 1
                c_evaluated += 1
            elif st == "translated":
                c_fetched += 1
                c_prepared += 1
                c_evaluated += 1
                c_translated += 1
            elif st == "failed":
                c_failed += 1
            elif st == "rejected":
                c_rejected += 1
            else:
                c_pending += 1

        c_done = c_ready + c_failed + c_rejected
        c_in_prog = max(0, c_total - c_pending - c_done)
        agg_fetched += c_fetched
        agg_prepared += c_prepared
        agg_evaluated += c_evaluated
        agg_translated += c_translated
        agg_clustered += c_clustered
        agg_ready += c_ready
        agg_failed += c_failed
        agg_rejected += c_rejected
        agg_pending += c_pending

        cand_progress.append(
            {
                "candidate_key": ckey,
                "candidate_idx": c["candidate_idx"],
                "agent_id": c.get("agent_id") or "",
                "online": bool(c.get("online")),
                "description": c.get("description") or ckey,
                "base_url": c.get("base_url") or None,
                "source_mode": c.get("source_mode") or "live",
                "is_baseline": bool(c.get("is_baseline")),
                "total": c_total,
                "pending": c_pending,
                "fetched": c_fetched,
                "prepared": c_prepared,
                "evaluated": c_evaluated,
                "translated": c_translated,
                "clustered": c_clustered,
                "ready": c_ready,
                "failed": c_failed,
                "rejected": c_rejected,
                "in_progress": c_in_prog,
                "ready_pct": round(c_ready / c_total * 100.0, 2) if c_total else 0.0,
                "severity_dist": sev_dist,
            }
        )

    total_cases = sum(cp["total"] for cp in cand_progress)
    done_cases = agg_ready + agg_failed + agg_rejected
    in_progress = max(0, total_cases - agg_pending - done_cases)

    # Inference progress snapshot (from TaskManager poller)
    inf_raw = runtime.get("inference") if isinstance(runtime.get("inference"), dict) else {}
    tm_raw = runtime.get("task_manager") if isinstance(runtime.get("task_manager"), dict) else {}
    tm_total = int(inf_raw.get("total_count") or total_targets)
    tm_completed = int(inf_raw.get("completed_count") or 0)
    tm_partial = int(inf_raw.get("partial_count") or 0)
    tm_failed = int(inf_raw.get("failed_count") or 0)
    tm_active = int(inf_raw.get("active_count") or 0)
    inference_obj = {
        "tm_task_id": inf_raw.get("tm_task_id") or tm_raw.get("task_id"),
        "tm_task_name": inf_raw.get("tm_task_name") or tm_raw.get("task_name"),
        "tm_status": inf_raw.get("tm_status") or ("not_needed" if not any(c.get("source_mode") == "live" for c in candidates) else "pending"),
        "total_count": tm_total,
        "completed_count": tm_completed,
        "partial_count": tm_partial,
        "failed_count": tm_failed,
        "active_count": tm_active,
        "last_poll_at": inf_raw.get("last_poll_at"),
        "last_recovery_at": inf_raw.get("last_recovery_at"),
    }

    # Blended overall_pct so Step 4 shows real movement before traces finish eval
    if status in ("succeeded", "completed_with_errors"):
        overall_pct = 100.0
    elif status in ("failed", "cancelled"):
        overall_pct = round(done_cases / total_cases * 100.0, 2) if total_cases else 0.0
    elif status == "queued":
        overall_pct = 0.0
    elif status == "preparing_bench":
        overall_pct = 5.0
    elif status == "dispatching":
        overall_pct = 10.0
    else:
        eval_ratio = (done_cases / total_cases) if total_cases else 0.0
        fetch_ratio = (agg_fetched / total_cases) if total_cases else 0.0
        tm_ratio = ((tm_completed + tm_partial + tm_failed) / tm_total) if tm_total > 0 else fetch_ratio
        inf_ratio = max(fetch_ratio, min(1.0, tm_ratio))
        blended = 5.0 + 35.0 * inf_ratio + 59.0 * eval_ratio
        if status == "finalizing":
            blended = max(blended, 96.0)
        overall_pct = round(min(99.0, blended), 2)

    # Throughput & ETA
    throughput_per_min: float | None = None
    eta_seconds: int | None = None
    started_at = runtime.get("started_at") or run.get("created_at")
    if status not in TERMINAL_RUN_STATUSES and status != "queued" and done_cases > 0 and started_at:
        try:
            elapsed = max(1.0, (utc_now() - parse_rfc3339(str(started_at))).total_seconds())
            rate_per_sec = done_cases / elapsed
            throughput_per_min = round(rate_per_sec * 60.0, 2)
            remaining = max(0, total_cases - done_cases)
            eta_seconds = int(round(remaining / rate_per_sec)) if rate_per_sec > 0 else None
        except Exception:
            pass

    out = dict(run)
    extra_obj = run.get("extra") if isinstance(run.get("extra"), dict) else {}
    out["eval_type"] = str(run.get("eval_type") or extra_obj.get("eval_type") or "rsi")
    out["sampling"] = dict(run.get("sampling") or extra_obj.get("sampling") or {})
    out["queue"] = {
        "queue_position": queue_position if status == "queued" else 0,
        "queued_ahead": queued_ahead if status == "queued" else 0,
    }
    out["step"] = {
        "current_step": step_num,
        "step_name": step_name,
        "status": status,
        "stage": str(run.get("stage") or status),
    }
    out["progress"] = {
        "overall_pct": overall_pct,
        "ready_pct": round(agg_ready / total_cases * 100.0, 2) if total_cases else 0.0,
        "total_targets": total_targets,
        "total_cases": total_cases,
        "pending": agg_pending,
        "fetched": agg_fetched,
        "prepared": agg_prepared,
        "evaluated": agg_evaluated,
        "translated": agg_translated,
        "clustered": agg_clustered,
        "ready": agg_ready,
        "failed": agg_failed,
        "rejected": agg_rejected,
        "in_progress": in_progress,
        "throughput_per_min": throughput_per_min,
        "eta_seconds": eta_seconds,
    }
    out["inference"] = inference_obj
    out["candidates"] = cand_progress
    out["summary"] = _build_embedded_summary(candidates, by_cand, status in TERMINAL_RUN_STATUSES)
    out["latest_seq"] = latest_seq
    return out


class RunStore:
    """Abstract storage interface implemented by `PgRunStore` (prod) and `InMemoryRunStore` (tests)."""

    def sample_bench_targets(
        self,
        *,
        bench_key: str | None = None,
        model: str | None = None,
        filters: dict[str, Any] | None = None,
        ratio: float | None = None,
        seed: str | None = None,
        extra_traces: list[dict[str, str]] | None = None,
        dedupe: bool = True,
        ignore_missing: bool = False,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        raise NotImplementedError

    def count_matching_bench_targets(
        self,
        *,
        bench_key: str | None = None,
        model: str | None = None,
        filters: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        raise NotImplementedError

    def get_filter_options(
        self,
        *,
        bench_key: str | None = None,
        model: str | None = None,
        allowed_eval_types: tuple[str, ...] = DEFAULT_ALLOWED_EVAL_TYPES,
    ) -> dict[str, Any]:
        raise NotImplementedError

    def resolve_bench_model(self, bench_key: str) -> str:
        raise NotImplementedError

    def validate_extra_traces(self, extra_traces: list[dict[str, str]], *, model: str) -> list[str]:
        raise NotImplementedError

    def load_historical_slice_cases(
        self,
        targets: list[dict[str, Any]],
        model: str,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
        raise NotImplementedError

    def export_missing_historical_hr_inputs(self, output_ids: list[int], export_dir: Path) -> dict[str, Any]:
        return {"missing_count": 0}

    def commit_historical_human_read(self, hr_jsonl_path: Path, output_id_by_trace: dict[str, int]) -> dict[str, Any]:
        return {"committed": 0, "skipped": 0}

    def create_run(self, spec: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        raise NotImplementedError

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        raise NotImplementedError

    def get_run_by_idempotency_key(self, idempotency_key: str) -> dict[str, Any] | None:
        raise NotImplementedError

    def list_runs(
        self,
        *,
        model: str | None = None,
        eval_type: str | None = None,
        bench_key: str | None = None,
        status: str | None = None,
        agent_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        raise NotImplementedError

    def list_runs_by_statuses(self, statuses: tuple[str, ...]) -> list[dict[str, Any]]:
        raise NotImplementedError

    def update_run(
        self,
        run_id: str,
        *,
        status: str | None = None,
        stage: str | None = None,
        bench_id: int | None = None,
        actual_count: int | None = None,
        finished_at: str | None = None,
        runtime_patch: dict[str, Any] | None = None,
        extra_patch: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        raise NotImplementedError

    def request_cancel(self, run_id: str) -> dict[str, Any] | None:
        raise NotImplementedError

    def get_candidates(self, run_id: str) -> list[dict[str, Any]]:
        raise NotImplementedError

    def append_candidates(self, run_id: str, candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
        raise NotImplementedError

    def set_targets_and_init_cases(self, run_id: str, targets: list[dict[str, Any]]) -> None:
        raise NotImplementedError

    def get_targets(self, run_id: str) -> list[dict[str, Any]]:
        raise NotImplementedError

    def get_candidate_cases(
        self,
        run_id: str,
        *,
        candidate_key: str | None = None,
        statuses: tuple[str, ...] | None = None,
    ) -> list[dict[str, Any]]:
        raise NotImplementedError

    def mark_case_stage(
        self,
        run_id: str,
        candidate_key: str,
        case_key: str,
        *,
        status: str,
        trace_id: str | None = None,
        session_id: str | None = None,
        request_time: str | None = None,
        failed_stage: str | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        extra_patch: dict[str, Any] | None = None,
    ) -> bool:
        raise NotImplementedError

    def commit_ready_cases(
        self,
        run_id: str,
        candidate_key: str,
        cases: list[dict[str, Any]],
    ) -> dict[str, Any]:
        raise NotImplementedError

    def backfill_case_compacts(
        self,
        run_id: str,
        candidate_key: str,
        compact_by_case_key: dict[str, dict[str, Any]],
    ) -> dict[str, int]:
        return {"updated": 0}

    def backfill_case_human_reads(
        self,
        run_id: str,
        candidate_key: str,
        hr_by_case_key: dict[str, dict[str, Any]],
    ) -> dict[str, int]:
        return {"updated": 0}

    def refresh_cluster_assignments(
        self,
        run_id: str,
        candidate_key: str,
        updates: list[dict[str, Any]],
        *,
        tree_dir: Path | None = None,
    ) -> dict[str, Any]:
        raise NotImplementedError

    def reset_failed_cases_for_retry(
        self,
        run_id: str,
        *,
        stages: list[str] | None = None,
        candidate_keys: list[str] | None = None,
    ) -> dict[str, Any]:
        raise NotImplementedError

    def add_event(
        self,
        run_id: str,
        stage: str,
        event_type: str,
        message: str,
        *,
        level: str = "info",
        candidate_key: str | None = None,
        case_key: str | None = None,
        error_code: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        raise NotImplementedError

    def list_events(
        self,
        run_id: str,
        *,
        level: str | None = None,
        stage: str | None = None,
        candidate_key: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        raise NotImplementedError

    def list_failures(
        self,
        run_id: str,
        *,
        stage: str | None = None,
        candidate_key: str | None = None,
        unresolved_only: bool = True,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        raise NotImplementedError

    def get_run_progress(self, run_id: str) -> dict[str, Any] | None:
        raise NotImplementedError

    def get_latest_seq(self, run_id: str) -> int:
        raise NotImplementedError

    def query_results(
        self,
        run_id: str,
        *,
        candidate_key: str | None = None,
        severity: str | None = None,
        problem_code: str | None = None,
        case_key: str | None = None,
        source_origin: str | None = None,
        only_ready: bool = True,
        paired_only: bool = False,
        view: str = "flat",
        include_answer: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        raise NotImplementedError

    def query_result_changes(
        self,
        run_id: str,
        *,
        since_seq: int = 0,
        candidate_key: str | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        raise NotImplementedError

    def close(self) -> None:
        pass


# =============================================================================
# Production PG 16 + Multi-Frame Zstd Implementation
# =============================================================================


def _import_pg_data_core():
    for cand in (
        os.environ.get("PG_DATA_CORE_PATH") or "",
        "/opt/pg_data_core",
        str(Path(__file__).resolve().parents[3]),
    ):
        if cand and os.path.isdir(cand) and cand not in sys.path:
            sys.path.insert(0, cand)
    from psycopg.types.json import Jsonb
    from pg_data_core.bench_ab import BenchABStore
    from pg_data_core.config import load_config as load_pg_config
    from pg_data_core.core import DataCore
    from pg_data_core.models import (
        clean_str,
        extract_human_read_delta,
        parse_severity,
        parse_timestamp,
        parse_tri_bool,
        split_cluster_code,
    )
    from pg_data_core.zst_pack import (
        ab_candidate_rel_path,
        append_frames_batch,
        compress_record_line,
        pread_json,
    )

    return (
        Jsonb,
        load_pg_config,
        DataCore,
        BenchABStore,
        clean_str,
        extract_human_read_delta,
        parse_severity,
        parse_timestamp,
        parse_tri_bool,
        split_cluster_code,
        ab_candidate_rel_path,
        append_frames_batch,
        compress_record_line,
        pread_json,
    )


class PgRunStore(RunStore):
    """Production `RunStore` directly backed by PG 16 (`ab_*` + `bench_*`) & Multi-Frame Zstd."""

    def __init__(self, cfg: ServiceConfig):
        self.cfg = cfg
        (
            self._Jsonb,
            load_pg_config,
            DataCore,
            BenchABStore,
            self._clean_str,
            self._extract_hr_delta,
            self._parse_severity,
            self._parse_timestamp,
            self._parse_tri_bool,
            self._split_cluster_code,
            self._ab_candidate_rel_path,
            self._append_frames_batch,
            self._compress_record_line,
            self._pread_json,
        ) = _import_pg_data_core()
        self.pg_cfg = load_pg_config(role="rw", data_root=str(cfg.data_root))
        self.dc = DataCore(self.pg_cfg, min_pool=1, max_pool=12)
        self.bench_ab = BenchABStore(self.dc)
        self._blob_lock = threading.Lock()

    def close(self) -> None:
        try:
            self.dc.close()
        except Exception:
            pass

    @staticmethod
    def _row_to_run(row: dict[str, Any]) -> dict[str, Any]:
        extra = row.get("extra") if isinstance(row.get("extra"), dict) else {}
        runtime = extra.get("runtime") if isinstance(extra.get("runtime"), dict) else {}
        return {
            "round_id": int(row["round_id"]),
            "run_id": str(row["round_key"]),
            "idempotency_key": row.get("idempotency_key"),
            "model": str(row["model"]),
            "eval_type": str(row.get("eval_type") or extra.get("eval_type") or "rsi"),
            "version_tag": str(row.get("version_tag") or ""),
            "title": row.get("title"),
            "bench_id": int(row["bench_id"]) if row.get("bench_id") is not None else None,
            "bench_key": extra.get("bench_key"),
            "sampling": dict(extra.get("sampling") or {}),
            "requested_count": int(row["requested_count"]) if row.get("requested_count") is not None else None,
            "actual_count": int(row.get("actual_count") or 0),
            "status": str(row["status"]),
            "stage": str(row.get("stage") or row["status"]),
            "callback_url": runtime.get("callback_url"),
            "cancel_requested": bool(runtime.get("cancel_requested", False)),
            "error_code": runtime.get("error_code"),
            "error_message": runtime.get("error_message"),
            "created_at": _iso_str(row.get("created_at")),
            "started_at": runtime.get("started_at"),
            "finished_at": _iso_str(row.get("finished_at")),
            "updated_at": _iso_str(row.get("updated_at")),
            "runtime": runtime,
            "extra": extra,
        }

    @staticmethod
    def _row_to_candidate(row: dict[str, Any]) -> dict[str, Any]:
        acfg = row.get("agent_config") if isinstance(row.get("agent_config"), dict) else {}
        extra = row.get("extra") if isinstance(row.get("extra"), dict) else {}
        return {
            "candidate_id": int(row["candidate_id"]),
            "candidate_idx": int(row["candidate_idx"]),
            "candidate_key": str(row["candidate_key"]),
            "agent_id": str(acfg.get("agent_id") or ""),
            "online": bool(acfg.get("online", False)),
            "base_url": acfg.get("base_url"),
            "description": str(row.get("description") or row["candidate_key"]),
            "is_baseline": bool(row.get("is_baseline")),
            "source_mode": str(row.get("source_mode") or "live"),
            "cluster_rel_dir": row.get("cluster_rel_dir"),
            "agent_config": acfg,
            "extra": extra,
        }

    @staticmethod
    def _row_to_case(row: dict[str, Any], problems: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        extra = row.get("extra") if isinstance(row.get("extra"), dict) else {}
        probs = problems if problems is not None else []
        paths: list[str] = []
        for p in probs:
            code = p.get("cluster_code") or p.get("cluster_path")
            if code and code not in paths:
                paths.append(code)
        return {
            "case_id": int(row["case_id"]),
            "round_id": int(row["round_id"]),
            "candidate_id": int(row["candidate_id"]),
            "candidate_key": str(row["candidate_key"]),
            "target_id": int(row["target_id"]),
            "case_key": str(row["case_key"]),
            "eq_index": int(row["eq_index"]),
            "status": str(row["status"]),
            "failed_stage": row.get("failed_stage"),
            "error_code": row.get("error_code"),
            "error_message": extra.get("error_message"),
            "retry_count": int(row.get("retry_count") or 0),
            "linked_input_id": row.get("linked_input_id"),
            "linked_output_id": row.get("linked_output_id"),
            "trace_id": row.get("trace_id") or "",
            "session_id": row.get("session_id") or "",
            "request_time": _iso_str(row.get("request_time")) or "",
            "is_gold": bool(row.get("is_gold")),
            "problem_count": int(row.get("problem_count") or 0),
            "max_severity": row.get("max_severity"),
            "severity_counts": {
                "P0": int(row.get("p0_cnt") or 0),
                "P1": int(row.get("p1_cnt") or 0),
                "P2": int(row.get("p2_cnt") or 0),
                "P3": int(row.get("p3_cnt") or 0),
                "P4": int(row.get("p4_cnt") or 0),
            },
            "is_correct": row.get("is_correct"),
            "attribution_summary": str(extra.get("attribution_summary") or ""),
            "human_read_status": str(extra.get("human_read_status") or ("done" if row.get("hr_file_id") else "skipped")),
            "human_read_summary": extra.get("human_read_summary"),
            "problems": probs,
            "cluster_paths": paths,
            "change_seq": int(row.get("change_seq") or 0),
            "updated_at": _iso_str(row.get("updated_at")),
            "extra": extra,
        }

    def resolve_bench_model(self, bench_key: str) -> str:
        with self.dc.db.connection() as conn:
            row = conn.execute(
                "SELECT model FROM public.bench_sets WHERE bench_key = %s",
                (str(bench_key).strip(),),
            ).fetchone()
        if not row:
            raise ValueError(f"bench_key={bench_key!r} 在 PG bench_sets 中不存在")
        return str(row["model"])

    def validate_extra_traces(self, extra_traces: list[dict[str, str]], *, model: str) -> list[str]:
        norm = normalize_extra_traces(extra_traces)
        tids = [it["trace_id"] for it in norm if it.get("trace_id")]
        if not tids:
            return []
        with self.dc.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT trace_id
                FROM public.eval_inputs
                WHERE product = %s AND NOT is_deleted AND trace_id = ANY(%s)
                """,
                (self.pg_cfg.product, tids),
            ).fetchall()
        found = {str(r["trace_id"]) for r in rows}
        return [tid for tid in tids if tid not in found]

    def _resolve_target_history(
        self,
        conn,
        *,
        in_path: str | None,
        in_offset: int | None,
        in_len: int | None,
        question: str,
        session_id: str | None,
        trace_id: str | None,
        request_time: Any,
    ) -> list[dict[str, Any]]:
        """Two-tier history recovery: (1) `traces[0].message_pool`, (2) PG `eval_inputs` same-session prior turns."""
        if in_path and in_len:
            try:
                inp_doc = self._pread_json(self.pg_cfg.data_root / in_path, int(in_offset or 0), int(in_len))
                if isinstance(inp_doc, dict):
                    traces = inp_doc.get("traces") if isinstance(inp_doc.get("traces"), list) else []
                    t0 = traces[0] if traces and isinstance(traces[0], dict) else inp_doc
                    probe = {
                        "question": question or "",
                        "messages": t0.get("messages") if isinstance(t0.get("messages"), list) else [],
                        "message_pool": t0.get("message_pool") or inp_doc.get("message_pool") or [],
                    }
                    hist = extract_history_messages(probe)
                    if hist:
                        return hist
            except Exception:
                pass

        sid = str(session_id or "").strip()
        if not sid:
            return []
        try:
            prows = conn.execute(
                """
                SELECT question_text
                FROM public.eval_inputs
                WHERE product = %s
                  AND NOT is_deleted
                  AND session_id = %s
                  AND trace_id <> %s
                  AND (%s::timestamptz IS NULL OR request_time < %s::timestamptz)
                ORDER BY request_time ASC NULLS LAST, input_id ASC
                """,
                (self.pg_cfg.product, sid, str(trace_id or ""), request_time, request_time),
            ).fetchall()
        except Exception:
            return []

        cur_q = str(question or "").strip()
        hist_pg: list[dict[str, Any]] = []
        for pr in prows:
            pq = str(pr["question_text"] or "").strip()
            if not pq or pq == cur_q:
                continue
            if hist_pg and hist_pg[-1]["content"] == pq:
                continue
            hist_pg.append({"role": "user", "content": pq})
        return hist_pg

    def backfill_round_target_history(self, run_id: str) -> dict[str, Any]:
        """Backfill `ab_targets.extra.history_messages` for an existing round using two-tier recovery."""
        updated = 0
        with_history = 0
        total = 0
        with self.dc.db.transaction() as conn:
            rrow = conn.execute("SELECT round_id FROM public.ab_rounds WHERE round_key = %s", (run_id,)).fetchone()
            if not rrow:
                raise KeyError(run_id)
            round_id = int(rrow["round_id"])
            rows = conn.execute(
                """
                SELECT t.target_id, t.case_key, t.source_trace_id, t.question_text,
                       t.turn_type, t.session_round, t.extra,
                       i.session_id AS ei_session_id, i.request_time AS ei_request_time,
                       i.turn_index AS ei_turn_index,
                       pf.rel_path AS in_path, i.input_offset, i.input_len
                FROM public.ab_targets t
                LEFT JOIN public.eval_inputs i ON i.input_id = t.source_input_id
                LEFT JOIN public.pack_files pf ON pf.file_id = i.input_file_id
                WHERE t.round_id = %s
                ORDER BY t.eq_index ASC
                """,
                (round_id,),
            ).fetchall()
            total = len(rows)
            for r in rows:
                ex = dict(r["extra"]) if isinstance(r["extra"], dict) else {}
                sid = str(r["ei_session_id"] or ex.get("source_session_id") or "").strip()
                tidx = int(r["ei_turn_index"] or 0)
                sround = int(r["session_round"] or 1)
                eff_tidx = tidx if tidx > 0 else sround
                need_hist = (str(r["turn_type"] or "").lower() == "multi") or (eff_tidx > 1)
                hist = (
                    self._resolve_target_history(
                        conn,
                        in_path=r["in_path"],
                        in_offset=r["input_offset"],
                        in_len=r["input_len"],
                        question=str(r["question_text"] or ""),
                        session_id=sid,
                        trace_id=r["source_trace_id"],
                        request_time=r["ei_request_time"],
                    )
                    if need_hist
                    else []
                )
                if hist:
                    with_history += 1
                new_turn = "multi" if (eff_tidx > 1 or bool(hist)) else "single"
                prev_hist = ex.get("history_messages") or []
                if hist != prev_hist or new_turn != str(r["turn_type"] or ""):
                    ex["history_messages"] = hist
                    conn.execute(
                        "UPDATE public.ab_targets SET turn_type = %s, extra = %s WHERE target_id = %s",
                        (new_turn, self._Jsonb(ex), int(r["target_id"])),
                    )
                    updated += 1
        return {"run_id": run_id, "total_targets": total, "updated": updated, "with_history": with_history}

    def _resolve_bench_row(
        self,
        conn,
        *,
        bench_key: str | None,
        model: str,
        prefer_pool: bool = True,
    ) -> tuple[dict[str, Any], str]:
        if bench_key:
            bset = conn.execute(
                """
                SELECT bench_id, bench_key, model, bench_type, tier_size, actual_count
                FROM public.bench_sets
                WHERE bench_key = %s
                """,
                (str(bench_key).strip(),),
            ).fetchone()
            if not bset:
                raise FileNotFoundError(f"PG bench_sets 中未找到 bench_key={bench_key!r}")
            return dict(bset), str(bset["model"])

        resolved_model = (model or "").strip() or "aime_expert"
        bset = None
        if prefer_pool:
            bset = conn.execute(
                """
                SELECT bench_id, bench_key, model, bench_type, tier_size, actual_count
                FROM public.bench_sets
                WHERE product = %s AND model = %s AND bench_type = 'pool'
                ORDER BY bench_id DESC
                LIMIT 1
                """,
                (self.pg_cfg.product, resolved_model),
            ).fetchone()
        if not bset:
            bset = conn.execute(
                """
                SELECT bench_id, bench_key, model, bench_type, tier_size, actual_count
                FROM public.bench_sets
                WHERE product = %s AND model = %s AND bench_type = 'tier'
                ORDER BY tier_size DESC NULLS LAST, bench_id DESC
                LIMIT 1
                """,
                (self.pg_cfg.product, resolved_model),
            ).fetchone()
        if not bset:
            raise FileNotFoundError(f"PG bench_sets 中未找到模型 {resolved_model!r} 的可用题池（pool/tier）")
        return dict(bset), str(bset["model"])

    def _fetch_bench_rows(self, conn, *, bench_id: int, resolved_model: str) -> list[dict[str, Any]]:
        rows = conn.execute(
            """
            SELECT COALESCE(i.input_id, bi.input_id) AS input_id,
                   bi.trace_id,
                   COALESCE(i.session_id, bi.session_id) AS session_id,
                   bi.rank, bi.turn_type,
                   COALESCE(i.session_round, bi.session_round, 1) AS session_round,
                   COALESCE(o.max_severity, bi.severity) AS severity,
                   COALESCE(NULLIF(i.question_text, ''), bi.question_text) AS question_text,
                   bi.primary_cluster, bi.extra,
                   i.model AS input_model,
                   i.user_id, i.request_time, i.turn_index, i.task_category, i.subtask_category,
                   pf.rel_path AS in_path, i.input_offset, i.input_len
            FROM public.bench_items bi
            LEFT JOIN LATERAL (
                SELECT ei.*
                FROM public.eval_inputs ei
                WHERE ei.product = %s AND NOT ei.is_deleted
                  AND ((bi.input_id IS NOT NULL AND ei.input_id = bi.input_id)
                       OR (ei.model = %s AND ei.trace_id = bi.trace_id))
                ORDER BY (ei.input_id = bi.input_id) DESC NULLS LAST, ei.input_id DESC
                LIMIT 1
            ) i ON TRUE
            LEFT JOIN public.eval_outputs o ON o.input_id = i.input_id AND o.is_latest = TRUE
            LEFT JOIN public.pack_files pf ON pf.file_id = i.input_file_id
            WHERE bi.bench_id = %s
            ORDER BY bi.rank ASC, bi.bench_item_id ASC
            """,
            (self.pg_cfg.product, resolved_model, bench_id),
        ).fetchall()
        return [dict(r) for r in rows]

    def count_matching_bench_targets(
        self,
        *,
        bench_key: str | None = None,
        model: str | None = None,
        filters: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        resolved_model = (model or "").strip() or "aime_expert"
        with self.dc.db.connection() as conn:
            bset, resolved_model = self._resolve_bench_row(
                conn, bench_key=bench_key, model=resolved_model, prefer_pool=True
            )
            rows = self._fetch_bench_rows(conn, bench_id=int(bset["bench_id"]), resolved_model=resolved_model)
        matched = [r for r in rows if matches_filters(r, filters)]
        return {
            "bench_id": int(bset["bench_id"]),
            "bench_key": str(bset["bench_key"]),
            "model": resolved_model,
            "bench_total": len(rows),
            "filtered_total": len(matched),
        }

    def get_filter_options(
        self,
        *,
        bench_key: str | None = None,
        model: str | None = None,
        allowed_eval_types: tuple[str, ...] = DEFAULT_ALLOWED_EVAL_TYPES,
    ) -> dict[str, Any]:
        resolved_model = (model or "").strip() or "aime_expert"
        with self.dc.db.connection() as conn:
            bset, resolved_model = self._resolve_bench_row(
                conn, bench_key=bench_key, model=resolved_model, prefer_pool=True
            )
            rows = self._fetch_bench_rows(conn, bench_id=int(bset["bench_id"]), resolved_model=resolved_model)

        task_counts: Counter[str] = Counter()
        sub_counts: dict[str, Counter[str]] = {}
        sev_counts: dict[str, int] = {s: 0 for s in SEVERITY_ORDER}
        turn_counts: dict[str, int] = {"single": 0, "multi": 0}
        for r in rows:
            task = str(r.get("task_category") or "").strip()
            sub = str(r.get("subtask_category") or "").strip()
            if task:
                task_counts[task] += 1
                if sub:
                    sub_counts.setdefault(task, Counter())[sub] += 1
            sev = str(r.get("severity") or "").strip().upper()
            if sev in sev_counts:
                sev_counts[sev] += 1
            raw_turn = str(r.get("turn_type") or "").strip().lower()
            tidx = int(r.get("turn_index") or 0)
            sround = int(r.get("session_round") or 1)
            eff_turn = "multi" if (raw_turn == "multi" or tidx > 1 or sround > 1) else "single"
            turn_counts[eff_turn] += 1

        categories = [
            {
                "task": task,
                "count": int(cnt),
                "sub_tasks": [
                    {"sub_task": sub, "count": int(scnt)}
                    for sub, scnt in sorted(sub_counts.get(task, Counter()).items(), key=lambda kv: (-kv[1], kv[0]))
                ],
            }
            for task, cnt in sorted(task_counts.items(), key=lambda kv: (-kv[1], kv[0]))
        ]
        return {
            "bench_key": str(bset["bench_key"]),
            "model": resolved_model,
            "total": len(rows),
            "categories": categories,
            "severities": sev_counts,
            "turn_types": turn_counts,
            "enums": build_enum_catalog(allowed_eval_types),
        }

    def sample_bench_targets(
        self,
        *,
        bench_key: str | None = None,
        model: str | None = None,
        filters: dict[str, Any] | None = None,
        ratio: float | None = None,
        seed: str | None = None,
        extra_traces: list[dict[str, str]] | None = None,
        dedupe: bool = True,
        ignore_missing: bool = False,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        norm_extra = normalize_extra_traces(extra_traces) if extra_traces else []
        eff_filters = filters if isinstance(filters, dict) else {}
        eff_ratio = 1.0 if ratio is None else float(ratio)

        targets: list[dict[str, Any]] = []
        by_trace_id: dict[str, dict[str, Any]] = {}
        bset: dict[str, Any] | None = None
        resolved_model = (model or "").strip() or "aime_expert"
        missing_tids: list[str] = []
        overlap_count = 0
        extra_added = 0
        bench_total = 0
        filtered_total = 0

        with self.dc.db.connection() as conn:
            should_sample_bench = bool(bench_key) or bool(eff_filters)
            if should_sample_bench:
                bset, resolved_model = self._resolve_bench_row(
                    conn, bench_key=bench_key, model=resolved_model, prefer_pool=True
                )
                all_rows = self._fetch_bench_rows(
                    conn, bench_id=int(bset["bench_id"]), resolved_model=resolved_model
                )
                bench_total = len(all_rows)
                matched_rows = [r for r in all_rows if matches_filters(r, eff_filters)]
                filtered_total = len(matched_rows)
                rows = deterministic_sample(matched_rows, ratio=eff_ratio, seed=seed)

                for r in rows:
                    idx = len(targets) + 1
                    case_key = f"eq_{idx:05d}"
                    bex = r["extra"] if isinstance(r["extra"], dict) else {}
                    tidx = int(r["turn_index"] or 0)
                    sround = int(r["session_round"] or 1)
                    eff_tidx = tidx if tidx > 0 else sround
                    raw_turn = str(r["turn_type"] or "").lower()
                    qtext = str(r["question_text"] or "").strip()
                    tid = str(r["trace_id"] or "")
                    sid = str(r["session_id"] or "")
                    need_hist = (eff_tidx > 1) or (raw_turn == "multi")
                    hist = (
                        self._resolve_target_history(
                            conn,
                            in_path=r["in_path"],
                            in_offset=r["input_offset"],
                            in_len=r["input_len"],
                            question=qtext,
                            session_id=sid,
                            trace_id=tid,
                            request_time=r["request_time"],
                        )
                        if need_hist
                        else []
                    )
                    turn = "multi" if (eff_tidx > 1 or bool(hist)) else "single"
                    t_obj = {
                        "case_key": case_key,
                        "eq_index": idx,
                        "source_input_id": int(r["input_id"]) if r["input_id"] is not None else None,
                        "source_trace_id": tid,
                        "source_session_id": sid,
                        "source_model": str(r["input_model"] or resolved_model),
                        "source_origin": ORIGIN_BENCH,
                        "user_id": str(r["user_id"] or ""),
                        "model": resolved_model,
                        "question": qtext,
                        "turn": turn,
                        "session_round": sround,
                        "turn_index": eff_tidx,
                        "request_time": _iso_str(r["request_time"]) or str(bex.get("request_time") or ""),
                        "bench_rank": int(r["rank"] or (idx - 1)),
                        "bench_severity": str(r["severity"] or "").strip().upper(),
                        "task": str(r["task_category"] or "").strip(),
                        "subtask": str(r["subtask_category"] or "").strip(),
                        "history_messages": hist,
                    }
                    targets.append(t_obj)
                    if tid:
                        by_trace_id.setdefault(tid, t_obj)

            bench_count = len(targets)

            if norm_extra:
                lookup_tids = [
                    it["trace_id"]
                    for it in norm_extra
                    if it.get("trace_id") and not (dedupe and it["trace_id"] in by_trace_id)
                ]
                pg_by_tid: dict[str, dict[str, Any]] = {}
                if lookup_tids:
                    erows = conn.execute(
                        """
                        SELECT i.input_id, i.model, i.trace_id, i.session_id, i.user_id,
                               i.request_time, i.turn_index, i.session_round,
                               i.question_text, i.task_category, i.subtask_category,
                               pf.rel_path AS in_path, i.input_offset, i.input_len,
                               o.max_severity
                        FROM public.eval_inputs i
                        LEFT JOIN public.eval_outputs o ON o.input_id = i.input_id AND o.is_latest = TRUE
                        LEFT JOIN public.pack_files pf ON pf.file_id = i.input_file_id
                        WHERE i.product = %s AND NOT i.is_deleted AND i.trace_id = ANY(%s)
                        ORDER BY (i.model = %s) DESC, i.input_id DESC
                        """,
                        (self.pg_cfg.product, lookup_tids, resolved_model),
                    ).fetchall()
                    for er in erows:
                        etid = str(er["trace_id"] or "")
                        if etid and etid not in pg_by_tid:
                            pg_by_tid[etid] = dict(er)

                for item in norm_extra:
                    tid = item.get("trace_id") or ""
                    if tid:
                        if dedupe and tid in by_trace_id:
                            by_trace_id[tid]["source_origin"] = ORIGIN_BOTH
                            overlap_count += 1
                            continue
                        er = pg_by_tid.get(tid)
                        if er is None:
                            missing_tids.append(tid)
                            continue
                        idx = len(targets) + 1
                        sround = int(er.get("session_round") or 1)
                        tidx = int(er.get("turn_index") or 0)
                        eff_tidx = tidx if tidx > 0 else sround
                        qtext = str(er.get("question_text") or item.get("question") or "").strip()
                        sid = str(er.get("session_id") or "")
                        hist = (
                            self._resolve_target_history(
                                conn,
                                in_path=er.get("in_path"),
                                in_offset=er.get("input_offset"),
                                in_len=er.get("input_len"),
                                question=qtext,
                                session_id=sid,
                                trace_id=tid,
                                request_time=er.get("request_time"),
                            )
                            if (eff_tidx > 1 or sround > 1)
                            else []
                        )
                        turn = "multi" if (eff_tidx > 1 or bool(hist)) else "single"
                        t_obj = {
                            "case_key": f"eq_{idx:05d}",
                            "eq_index": idx,
                            "source_input_id": int(er["input_id"]),
                            "source_trace_id": tid,
                            "source_session_id": sid,
                            "source_model": str(er.get("model") or resolved_model),
                            "source_origin": ORIGIN_EXTRA,
                            "user_id": str(er.get("user_id") or ""),
                            "model": resolved_model,
                            "question": qtext,
                            "turn": turn,
                            "session_round": sround,
                            "turn_index": eff_tidx,
                            "request_time": _iso_str(er.get("request_time")) or "",
                            "bench_rank": idx - 1,
                            "bench_severity": str(er.get("max_severity") or "").strip().upper(),
                            "task": str(er.get("task_category") or "").strip(),
                            "subtask": str(er.get("subtask_category") or "").strip(),
                            "history_messages": hist,
                        }
                        targets.append(t_obj)
                        by_trace_id.setdefault(tid, t_obj)
                        extra_added += 1
                    else:
                        idx = len(targets) + 1
                        targets.append(
                            {
                                "case_key": f"eq_{idx:05d}",
                                "eq_index": idx,
                                "source_input_id": None,
                                "source_trace_id": "",
                                "source_session_id": "",
                                "source_model": resolved_model,
                                "source_origin": ORIGIN_EXTRA,
                                "user_id": "",
                                "model": resolved_model,
                                "question": str(item.get("question") or "").strip(),
                                "turn": "single",
                                "session_round": 1,
                                "turn_index": 1,
                                "request_time": "",
                                "bench_rank": idx - 1,
                                "bench_severity": "",
                                "task": "",
                                "subtask": "",
                                "history_messages": [],
                            }
                        )
                        extra_added += 1

        if missing_tids and not ignore_missing:
            raise ValueError(f"以下 {len(missing_tids)} 条 extra_traces 在 PG 中不存在：{missing_tids[:20]}")
        if not targets:
            raise ValueError("PG 抽题结果为空")

        summary = {
            "bench_id": int(bset["bench_id"]) if bset else None,
            "bench_key": str(bset["bench_key"]) if bset else None,
            "model": resolved_model,
            "filters": eff_filters,
            "ratio": eff_ratio if bset else None,
            "seed": seed,
            "bench_total": bench_total,
            "filtered_total": filtered_total,
            "bench_count": bench_count,
            "extra_added_count": extra_added,
            "overlap_count": overlap_count,
            "actual_count": len(targets),
            "single_turn": sum(1 for t in targets if t["turn"] != "multi"),
            "multi_turn": sum(1 for t in targets if t["turn"] == "multi"),
        }
        return targets, summary

    def load_historical_slice_cases(
        self,
        targets: list[dict[str, Any]],
        model: str,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
        input_ids = [int(t["source_input_id"]) for t in targets if t.get("source_input_id") is not None]
        tids = [str(t["source_trace_id"]) for t in targets if t.get("source_trace_id")]
        by_iid: dict[int, dict[str, Any]] = {}
        by_tid: dict[str, dict[str, Any]] = {}
        probs_by_out: dict[int, list[dict[str, Any]]] = {}
        hr_done_outputs: set[int] = set()
        node_names: dict[str, str] = {}

        with self.dc.db.connection() as conn:
            for cn in conn.execute(
                """
                SELECT cn.code, cn.name_zh
                FROM public.cluster_nodes cn
                JOIN public.cluster_trees ct ON ct.tree_id = cn.tree_id
                WHERE ct.product = %s AND ct.is_current = TRUE
                """,
                (self.pg_cfg.product,),
            ).fetchall():
                if cn["code"] and cn["name_zh"]:
                    node_names.setdefault(str(cn["code"]), str(cn["name_zh"]))

            if input_ids or tids:
                rows = conn.execute(
                    """
                    SELECT i.input_id, i.model, i.trace_id, i.session_id, i.request_time,
                           o.output_id, o.is_gold, o.problem_count, o.max_severity,
                           o.is_correct, o.summary
                    FROM public.eval_inputs i
                    JOIN public.eval_outputs o ON o.input_id = i.input_id AND o.is_latest = TRUE
                    WHERE i.product = %s AND NOT i.is_deleted
                      AND (i.input_id = ANY(%s) OR i.trace_id = ANY(%s))
                    ORDER BY (i.model = %s) DESC, i.input_id DESC
                    """,
                    (self.pg_cfg.product, input_ids or [-1], tids or [""], model),
                ).fetchall()
                oids: list[int] = []
                for r in rows:
                    rd = dict(r)
                    by_iid[int(rd["input_id"])] = rd
                    etid = str(rd["trace_id"] or "")
                    if etid and etid not in by_tid:
                        by_tid[etid] = rd
                    oids.append(int(rd["output_id"]))
                if oids:
                    for pr in conn.execute(
                        """
                        SELECT output_id, scope, turn_index, problem_index, severity,
                               component, label, cluster_code, is_edge
                        FROM public.eval_problems
                        WHERE output_id = ANY(%s)
                        ORDER BY output_id, CASE WHEN scope='turn' THEN 0 ELSE 1 END, turn_index, problem_index
                        """,
                        (oids,),
                    ).fetchall():
                        code = str(pr["cluster_code"] or "").strip() or None
                        probs_by_out.setdefault(int(pr["output_id"]), []).append(
                            {
                                "scope": str(pr["scope"] or "turn"),
                                "turn_index": int(pr["turn_index"] or 0),
                                "problem_index": int(pr["problem_index"] or 0),
                                "severity": str(pr["severity"] or ""),
                                "component": str(pr["component"] or ""),
                                "label": str(pr["label"] or ""),
                                "cluster_code": code,
                                "cluster_name": node_names.get(code, code) if code else None,
                                "is_edge": bool(pr["is_edge"]),
                            }
                        )
                    for hr in conn.execute(
                        """
                        SELECT output_id FROM public.human_read_overlays
                        WHERE output_id = ANY(%s) AND target_kind = 'attribution' AND status = 'done'
                        """,
                        (oids,),
                    ).fetchall():
                        hr_done_outputs.add(int(hr["output_id"]))

        ready_cases: list[dict[str, Any]] = []
        missing_targets: list[dict[str, Any]] = []
        hr_done = 0
        for t in targets:
            hit = by_iid.get(int(t["source_input_id"])) if t.get("source_input_id") is not None else None
            if hit is None and t.get("source_trace_id"):
                hit = by_tid.get(str(t["source_trace_id"]))
            if hit is None:
                missing_targets.append(t)
                continue
            oid = int(hit["output_id"])
            has_hr = oid in hr_done_outputs
            if has_hr:
                hr_done += 1
            ready_cases.append(
                {
                    "case_key": t["case_key"],
                    "linked_input_id": int(hit["input_id"]),
                    "linked_output_id": oid,
                    "trace_id": str(hit["trace_id"] or t.get("source_trace_id") or ""),
                    "session_id": str(hit["session_id"] or t.get("source_session_id") or ""),
                    "request_time": _iso_str(hit.get("request_time")) or str(t.get("request_time") or ""),
                    "max_severity": hit.get("max_severity"),
                    "is_gold": bool(hit.get("is_gold")),
                    "is_correct": hit.get("is_correct"),
                    "attribution_summary": str(hit.get("summary") or ""),
                    "human_read_status": "done" if has_hr else "skipped",
                    "problems": probs_by_out.get(oid, []),
                }
            )
        return ready_cases, missing_targets, {
            "total_targets": len(targets),
            "cloned_count": len(ready_cases),
            "missing_count": len(missing_targets),
            "hr_already_done": hr_done,
            "hr_missing": len(ready_cases) - hr_done,
        }

    def export_missing_historical_hr_inputs(self, output_ids: list[int], export_dir: Path) -> dict[str, Any]:
        uniq = sorted({int(x) for x in output_ids if x is not None})
        if not uniq:
            return {"missing_count": 0}
        with self.dc.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT o.output_id, o.trace_id,
                       ipf.rel_path AS in_path, i.input_offset, i.input_len,
                       apf.rel_path AS attr_path, o.attr_offset, o.attr_len,
                       cpf.rel_path AS comp_path, o.compact_offset, o.compact_len
                FROM public.eval_outputs o
                JOIN public.eval_inputs i ON i.input_id = o.input_id
                LEFT JOIN public.pack_files ipf ON ipf.file_id = i.input_file_id
                LEFT JOIN public.pack_files apf ON apf.file_id = o.attr_file_id
                LEFT JOIN public.pack_files cpf ON cpf.file_id = o.compact_file_id
                LEFT JOIN public.human_read_overlays h
                       ON h.output_id = o.output_id AND h.target_kind = 'attribution' AND h.status = 'done'
                WHERE o.output_id = ANY(%s) AND h.overlay_id IS NULL
                  AND apf.rel_path IS NOT NULL AND o.attr_len IS NOT NULL
                ORDER BY o.output_id ASC
                """,
                (uniq,),
            ).fetchall()
        if not rows:
            return {"missing_count": 0}
        export_dir.mkdir(parents=True, exist_ok=True)
        in_p, at_p, cp_p = export_dir / "pg_input.jsonl", export_dir / "pg_attribution.jsonl", export_dir / "pg_compact.jsonl"
        oid_by_tid: dict[str, int] = {}
        exported = 0
        has_cp = False
        with in_p.open("w", encoding="utf-8") as ifh, at_p.open("w", encoding="utf-8") as afh, cp_p.open("w", encoding="utf-8") as cfh:
            for r in rows:
                adoc = self._pread_json(self.pg_cfg.data_root / r["attr_path"], int(r["attr_offset"]), int(r["attr_len"]))
                if not isinstance(adoc, dict):
                    continue
                tid = str(r["trace_id"] or "")
                if tid:
                    oid_by_tid[tid] = int(r["output_id"])
                smeta = adoc.get("session_meta")
                if isinstance(smeta, dict) and tid and not smeta.get("trace_id"):
                    adoc = dict(adoc)
                    adoc["session_meta"] = {**smeta, "trace_id": tid}
                afh.write(json.dumps(adoc, ensure_ascii=False, separators=(",", ":")) + "\n")
                if r["in_path"] and r["input_len"]:
                    idoc = self._pread_json(self.pg_cfg.data_root / r["in_path"], int(r["input_offset"]), int(r["input_len"]))
                    if isinstance(idoc, dict):
                        ifh.write(json.dumps(idoc, ensure_ascii=False, separators=(",", ":")) + "\n")
                if r["comp_path"] and r["compact_len"]:
                    cdoc = self._pread_json(self.pg_cfg.data_root / r["comp_path"], int(r["compact_offset"]), int(r["compact_len"]))
                    if isinstance(cdoc, dict):
                        cfh.write(json.dumps(cdoc, ensure_ascii=False, separators=(",", ":")) + "\n")
                        has_cp = True
                exported += 1
        if not has_cp:
            cp_p.unlink(missing_ok=True)
        return {
            "missing_count": exported,
            "input_path": in_p,
            "attribution_path": at_p,
            "compact_path": cp_p if has_cp else None,
            "output_id_by_trace": oid_by_tid,
        }

    def commit_historical_human_read(self, hr_jsonl_path: Path, output_id_by_trace: dict[str, int]) -> dict[str, Any]:
        if not hr_jsonl_path.is_file() or not output_id_by_trace:
            return {"committed": 0, "skipped": 0}
        latest_by_oid: dict[int, dict[str, Any]] = {}
        skipped = 0
        for raw_line in hr_jsonl_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                skipped += 1
                continue
            if not isinstance(rec, dict):
                skipped += 1
                continue
            smeta = rec.get("session_meta") if isinstance(rec.get("session_meta"), dict) else {}
            turns = rec.get("turns") if isinstance(rec.get("turns"), list) else []
            tmeta = turns[0].get("meta") if turns and isinstance(turns[0], dict) and isinstance(turns[0].get("meta"), dict) else {}
            cand_tids = [str(x).strip() for x in (tmeta.get("trace_id"), smeta.get("trace_id"), rec.get("trace_id")) if x]
            oid = next((output_id_by_trace[t] for t in cand_tids if t in output_id_by_trace), None)
            if oid is None:
                skipped += 1
                continue
            latest_by_oid[oid] = rec
        committed = 0
        for oid, rec in latest_by_oid.items():
            self.dc.commit_human_read_overlay(output_id=oid, hr_record=rec, target_kind="attribution")
            committed += 1
        return {"committed": committed, "skipped": skipped}

    def create_run(self, spec: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        idem = self._clean_str(spec.get("idempotency_key"))
        round_key = str(spec["run_id"]).strip()
        eval_type = str(spec.get("eval_type") or "internal_eval").strip().lower()
        sampling_spec = dict(spec.get("sampling") or {})
        extra = {
            "eval_type": eval_type,
            "bench_key": spec.get("bench_key"),
            "sampling": sampling_spec,
            "extra_traces": spec.get("extra_traces") or [],
            "dedupe_extra_traces": bool(spec.get("dedupe_extra_traces", True)),
            "ignore_missing_extra_traces": bool(spec.get("ignore_missing_extra_traces", False)),
            "runtime": {
                "callback_url": spec.get("callback_url"),
                "cancel_requested": False,
                "first_ready_sent": False,
                "inference": {},
                "task_manager": {},
            },
        }
        with self.dc.db.transaction() as conn:
            if idem:
                ex = conn.execute("SELECT * FROM public.ab_rounds WHERE idempotency_key = %s", (idem,)).fetchone()
                if ex:
                    return self._row_to_run(dict(ex)), False
            rrow = conn.execute(
                """
                INSERT INTO public.ab_rounds(
                    round_key, idempotency_key, product, model, eval_type, version_tag, released_at, title,
                    requested_count, actual_count, status, stage, extra
                )
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,0,'queued','queued',%s)
                RETURNING *
                """,
                (
                    round_key,
                    idem,
                    self.pg_cfg.product,
                    str(spec["model"]),
                    eval_type,
                    str(spec.get("version_tag") or round_key),
                    date.today(),
                    self._clean_str(spec.get("title")),
                    spec.get("requested_count"),
                    self._Jsonb(extra),
                ),
            ).fetchone()
            round_id = int(rrow["round_id"])
            for c in spec["candidates"]:
                acfg: dict[str, Any] = {"agent_id": c.get("agent_id") or ""}
                if c.get("online"):
                    acfg["online"] = True
                if c.get("base_url"):
                    acfg["base_url"] = c["base_url"]
                conn.execute(
                    """
                    INSERT INTO public.ab_candidates(
                        round_id, candidate_idx, candidate_key, description, is_baseline,
                        source_mode, agent_config, extra
                    )
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                    """,
                    (
                        round_id,
                        int(c["candidate_idx"]),
                        str(c["candidate_key"]),
                        str(c["description"]),
                        bool(c.get("is_baseline")),
                        str(c.get("source_mode") or "live"),
                        self._Jsonb(acfg),
                        self._Jsonb({}),
                    ),
                )
            conn.execute(
                """
                INSERT INTO public.ab_run_events(round_id, level, stage, event_type, message, details)
                VALUES (%s,'info','queued','run_created','评测任务已创建并进入队列',%s)
                """,
                (
                    round_id,
                    self._Jsonb(
                        {
                            "model": spec["model"],
                            "eval_type": eval_type,
                            "bench_key": spec.get("bench_key"),
                            "sampling": sampling_spec,
                            "candidates": [c["candidate_key"] for c in spec["candidates"]],
                        }
                    ),
                ),
            )
        return self._row_to_run(dict(rrow)), True

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self.dc.db.connection() as conn:
            row = conn.execute("SELECT * FROM public.ab_rounds WHERE round_key = %s", (str(run_id).strip(),)).fetchone()
        return self._row_to_run(dict(row)) if row else None

    def get_run_by_idempotency_key(self, idempotency_key: str) -> dict[str, Any] | None:
        with self.dc.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM public.ab_rounds WHERE idempotency_key = %s", (str(idempotency_key).strip(),)
            ).fetchone()
        return self._row_to_run(dict(row)) if row else None

    def list_runs(
        self,
        *,
        model: str | None = None,
        eval_type: str | None = None,
        bench_key: str | None = None,
        status: str | None = None,
        agent_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        clauses = ["r.product = %s"]
        params: list[Any] = [self.pg_cfg.product]
        if model:
            clauses.append("r.model = %s")
            params.append(model.strip())
        if eval_type:
            clauses.append("r.eval_type = %s")
            params.append(eval_type.strip().lower())
        if bench_key:
            clauses.append("r.extra->>'bench_key' = %s")
            params.append(bench_key.strip())
        if status:
            clauses.append("r.status = %s")
            params.append(status.strip())
        if agent_id:
            clauses.append(
                "EXISTS (SELECT 1 FROM public.ab_candidates c WHERE c.round_id = r.round_id AND c.agent_config->>'agent_id' = %s)"
            )
            params.append(agent_id.strip())
        where_sql = " AND ".join(clauses)
        with self.dc.db.connection() as conn:
            total = int(conn.execute(f"SELECT COUNT(*) AS cnt FROM public.ab_rounds r WHERE {where_sql}", params).fetchone()["cnt"])
            rows = conn.execute(
                f"SELECT r.* FROM public.ab_rounds r WHERE {where_sql} ORDER BY r.created_at DESC, r.round_id DESC LIMIT %s OFFSET %s",
                [*params, limit, offset],
            ).fetchall()
        return [self._row_to_run(dict(r)) for r in rows], total

    def list_runs_by_statuses(self, statuses: tuple[str, ...]) -> list[dict[str, Any]]:
        if not statuses:
            return []
        with self.dc.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM public.ab_rounds
                WHERE product = %s AND status = ANY(%s)
                ORDER BY created_at ASC, round_id ASC
                """,
                (self.pg_cfg.product, list(statuses)),
            ).fetchall()
        return [self._row_to_run(dict(r)) for r in rows]

    def update_run(
        self,
        run_id: str,
        *,
        status: str | None = None,
        stage: str | None = None,
        bench_id: int | None = None,
        actual_count: int | None = None,
        finished_at: str | None = None,
        runtime_patch: dict[str, Any] | None = None,
        extra_patch: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        with self.dc.db.transaction() as conn:
            row = conn.execute("SELECT * FROM public.ab_rounds WHERE round_key = %s FOR UPDATE", (run_id,)).fetchone()
            if not row:
                return None
            extra = dict(row["extra"]) if isinstance(row["extra"], dict) else {}
            if extra_patch:
                extra.update(extra_patch)
            if runtime_patch:
                rt = dict(extra.get("runtime")) if isinstance(extra.get("runtime"), dict) else {}
                rt.update(runtime_patch)
                extra["runtime"] = rt
            sets = ["updated_at = now()", "extra = %s"]
            args: list[Any] = [self._Jsonb(extra)]
            if status is not None:
                sets.append("status = %s")
                args.append(status)
            if stage is not None:
                sets.append("stage = %s")
                args.append(stage)
            if bench_id is not None:
                sets.append("bench_id = %s")
                args.append(bench_id)
            if actual_count is not None:
                sets.append("actual_count = %s")
                args.append(actual_count)
            if finished_at is not None:
                sets.append("finished_at = %s")
                args.append(self._parse_timestamp(finished_at) or datetime.now(timezone.utc))
            args.append(int(row["round_id"]))
            updated = conn.execute(
                f"UPDATE public.ab_rounds SET {', '.join(sets)} WHERE round_id = %s RETURNING *",
                args,
            ).fetchone()
        return self._row_to_run(dict(updated))

    def request_cancel(self, run_id: str) -> dict[str, Any] | None:
        with self.dc.db.transaction() as conn:
            row = conn.execute("SELECT * FROM public.ab_rounds WHERE round_key = %s FOR UPDATE", (run_id,)).fetchone()
            if not row:
                return None
            cur_status = str(row["status"])
            if cur_status in TERMINAL_RUN_STATUSES:
                return self._row_to_run(dict(row))
            extra = dict(row["extra"]) if isinstance(row["extra"], dict) else {}
            rt = dict(extra.get("runtime")) if isinstance(extra.get("runtime"), dict) else {}
            rt["cancel_requested"] = True
            extra["runtime"] = rt
            if cur_status == "queued":
                updated = conn.execute(
                    """
                    UPDATE public.ab_rounds
                    SET status = 'cancelled', stage = 'cancelled', finished_at = now(), updated_at = now(), extra = %s
                    WHERE round_id = %s RETURNING *
                    """,
                    (self._Jsonb(extra), int(row["round_id"])),
                ).fetchone()
            else:
                updated = conn.execute(
                    """
                    UPDATE public.ab_rounds
                    SET status = 'cancelling', stage = 'cancelling', updated_at = now(), extra = %s
                    WHERE round_id = %s RETURNING *
                    """,
                    (self._Jsonb(extra), int(row["round_id"])),
                ).fetchone()
            conn.execute(
                """
                INSERT INTO public.ab_run_events(round_id, level, stage, event_type, message)
                VALUES (%s,'warn','cancel','cancel_requested','收到外部取消任务请求')
                """,
                (int(row["round_id"]),),
            )
        return self._row_to_run(dict(updated))

    def get_candidates(self, run_id: str) -> list[dict[str, Any]]:
        with self.dc.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT c.* FROM public.ab_candidates c
                JOIN public.ab_rounds r ON r.round_id = c.round_id
                WHERE r.round_key = %s
                ORDER BY c.candidate_idx ASC
                """,
                (run_id,),
            ).fetchall()
        return [self._row_to_candidate(dict(r)) for r in rows]

    def append_candidates(self, run_id: str, candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
        added_rows: list[dict[str, Any]] = []
        with self.dc.db.transaction() as conn:
            rrow = conn.execute("SELECT * FROM public.ab_rounds WHERE round_key = %s FOR UPDATE", (run_id,)).fetchone()
            if not rrow:
                raise KeyError(run_id)
            cur_status = str(rrow["status"] or "")
            if cur_status in ACTIVE_RUN_STATUSES:
                raise RuntimeError(f"任务当前处于 {cur_status} 状态，请等待结束或先取消后再追加候选")
            round_id = int(rrow["round_id"])

            existing_cands = conn.execute(
                "SELECT candidate_idx, candidate_key FROM public.ab_candidates WHERE round_id = %s ORDER BY candidate_idx ASC",
                (round_id,),
            ).fetchall()
            existing_keys = {str(c["candidate_key"]) for c in existing_cands}
            for c in candidates:
                if str(c["candidate_key"]) in existing_keys:
                    raise FileExistsError(f"候选标识已存在：{c['candidate_key']}")

            target_rows = conn.execute(
                "SELECT target_id, eq_index FROM public.ab_targets WHERE round_id = %s ORDER BY eq_index ASC",
                (round_id,),
            ).fetchall()
            if not target_rows:
                raise ValueError(f"轮次 {run_id} 尚无固定题单，无法追加候选")

            # Normalize legacy terminal historical cases (`evaluated` -> `ready`) so v2.0
            # treats previously completed candidates as ready while the new candidate runs.
            if cur_status in TERMINAL_RUN_STATUSES:
                conn.execute(
                    """
                    UPDATE public.ab_candidate_cases
                    SET status = 'ready', updated_at = now()
                    WHERE round_id = %s AND status = 'evaluated'
                    """,
                    (round_id,),
                )

            for c in candidates:
                acfg: dict[str, Any] = {"agent_id": c.get("agent_id") or ""}
                if c.get("online"):
                    acfg["online"] = True
                if c.get("base_url"):
                    acfg["base_url"] = c["base_url"]
                crow = conn.execute(
                    """
                    INSERT INTO public.ab_candidates(
                        round_id, candidate_idx, candidate_key, description, is_baseline,
                        source_mode, agent_config, extra
                    )
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                    RETURNING *
                    """,
                    (
                        round_id,
                        int(c["candidate_idx"]),
                        str(c["candidate_key"]),
                        str(c["description"]),
                        bool(c.get("is_baseline", False)),
                        str(c.get("source_mode") or "live"),
                        self._Jsonb(acfg),
                        self._Jsonb({}),
                    ),
                ).fetchone()
                added_rows.append(dict(crow))
                cid = int(crow["candidate_id"])
                for trow in target_rows:
                    conn.execute(
                        """
                        INSERT INTO public.ab_candidate_cases(
                            round_id, candidate_id, target_id, eq_index, status
                        )
                        VALUES (%s,%s,%s,%s,'pending')
                        ON CONFLICT (round_id, candidate_id, target_id) DO NOTHING
                        """,
                        (round_id, cid, int(trow["target_id"]), int(trow["eq_index"])),
                    )

            extra = dict(rrow["extra"]) if isinstance(rrow["extra"], dict) else {}
            rt = dict(extra.get("runtime")) if isinstance(extra.get("runtime"), dict) else {}
            prev_tm = rt.get("task_manager")
            if isinstance(prev_tm, dict) and prev_tm.get("task_id"):
                hist = list(rt.get("task_manager_history") or [])
                hist.append(dict(prev_tm))
                rt["task_manager_history"] = hist
            rt["task_manager"] = {}
            rt["inference"] = {}
            rt["cancel_requested"] = False
            rt.pop("error_code", None)
            rt.pop("error_message", None)
            extra["runtime"] = rt

            conn.execute(
                """
                UPDATE public.ab_rounds
                SET status = 'queued', stage = 'queued', finished_at = NULL, updated_at = now(), extra = %s
                WHERE round_id = %s
                """,
                (self._Jsonb(extra), round_id),
            )
            conn.execute(
                """
                INSERT INTO public.ab_run_events(round_id, level, stage, event_type, message, details)
                VALUES (%s,'info','queued','candidates_appended',%s,%s)
                """,
                (
                    round_id,
                    f"已向轮次追加 {len(added_rows)} 个候选并重新入队",
                    self._Jsonb({"candidates": [str(r["candidate_key"]) for r in added_rows]}),
                ),
            )
        return [self._row_to_candidate(r) for r in added_rows]

    def set_targets_and_init_cases(self, run_id: str, targets: list[dict[str, Any]]) -> None:
        with self.dc.db.transaction() as conn:
            rrow = conn.execute("SELECT round_id FROM public.ab_rounds WHERE round_key = %s", (run_id,)).fetchone()
            if not rrow:
                raise KeyError(run_id)
            round_id = int(rrow["round_id"])
            cands = conn.execute(
                "SELECT candidate_id FROM public.ab_candidates WHERE round_id = %s ORDER BY candidate_idx ASC",
                (round_id,),
            ).fetchall()
            cand_ids = [int(c["candidate_id"]) for c in cands]

            for t in targets:
                tex = {
                    "source_session_id": t.get("source_session_id") or "",
                    "source_model": t.get("source_model") or "",
                    "source_origin": t.get("source_origin") or ORIGIN_BENCH,
                    "eval_category": t.get("source_origin") or ORIGIN_BENCH,
                    "question_time": t.get("request_time") or "",
                    "history_messages": t.get("history_messages") or [],
                }
                trow = conn.execute(
                    """
                    INSERT INTO public.ab_targets(
                        round_id, eq_index, case_key, source_input_id, source_trace_id,
                        question_text, turn_type, session_round, task_category, subtask_category,
                        bench_rank, bench_severity, extra
                    )
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (round_id, case_key) DO UPDATE SET
                        question_text = COALESCE(EXCLUDED.question_text, public.ab_targets.question_text),
                        extra = public.ab_targets.extra || EXCLUDED.extra
                    RETURNING target_id
                    """,
                    (
                        round_id,
                        int(t["eq_index"]),
                        str(t["case_key"]),
                        t.get("source_input_id"),
                        self._clean_str(t.get("source_trace_id")),
                        self._clean_str(t.get("question")),
                        self._clean_str(t.get("turn")),
                        int(t.get("session_round") or 1),
                        self._clean_str(t.get("task")),
                        self._clean_str(t.get("subtask")),
                        int(t.get("bench_rank") or 0),
                        self._clean_str(t.get("bench_severity")),
                        self._Jsonb(tex),
                    ),
                ).fetchone()
                tid = int(trow["target_id"])
                for cid in cand_ids:
                    conn.execute(
                        """
                        INSERT INTO public.ab_candidate_cases(
                            round_id, candidate_id, target_id, eq_index, status
                        )
                        VALUES (%s,%s,%s,%s,'pending')
                        ON CONFLICT (round_id, candidate_id, target_id) DO NOTHING
                        """,
                        (round_id, cid, tid, int(t["eq_index"])),
                    )
            conn.execute(
                "UPDATE public.ab_rounds SET actual_count = %s, updated_at = now() WHERE round_id = %s",
                (len(targets), round_id),
            )

    def get_targets(self, run_id: str) -> list[dict[str, Any]]:
        with self.dc.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT t.* FROM public.ab_targets t
                JOIN public.ab_rounds r ON r.round_id = t.round_id
                WHERE r.round_key = %s
                ORDER BY t.eq_index ASC
                """,
                (run_id,),
            ).fetchall()
        out = []
        for r in rows:
            ex = r["extra"] if isinstance(r["extra"], dict) else {}
            out.append(
                {
                    "target_id": int(r["target_id"]),
                    "eq_index": int(r["eq_index"]),
                    "case_key": str(r["case_key"]),
                    "source_input_id": r["source_input_id"],
                    "source_trace_id": str(r["source_trace_id"] or ""),
                    "source_session_id": str(ex.get("source_session_id") or ""),
                    "source_model": str(ex.get("source_model") or ""),
                    "source_origin": str(ex.get("source_origin") or ORIGIN_BENCH),
                    "question": str(r["question_text"] or ""),
                    "turn": str(r["turn_type"] or "single"),
                    "session_round": int(r["session_round"] or 1),
                    "task": str(r["task_category"] or ""),
                    "subtask": str(r["subtask_category"] or ""),
                    "request_time": str(ex.get("question_time") or ""),
                    "bench_rank": int(r["bench_rank"] or 0),
                    "bench_severity": str(r["bench_severity"] or ""),
                    "history_messages": ex.get("history_messages") if isinstance(ex.get("history_messages"), list) else [],
                }
            )
        return out

    def _fetch_problems_for_cases(self, conn, case_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
        if not case_ids:
            return {}
        rows = conn.execute(
            """
            SELECT case_id, scope, turn_index, problem_index, severity, component,
                   label, cluster_code, l1_stage, l2_mechanism, l3_leaf, l4_subleaf, is_edge, extra
            FROM public.ab_candidate_problems
            WHERE case_id = ANY(%s)
            ORDER BY case_id, CASE WHEN scope='turn' THEN 0 ELSE 1 END, turn_index, problem_index
            """,
            (case_ids,),
        ).fetchall()
        out: dict[int, list[dict[str, Any]]] = {}
        for pr in rows:
            ex = pr["extra"] if isinstance(pr["extra"], dict) else {}
            out.setdefault(int(pr["case_id"]), []).append(
                {
                    "scope": str(pr["scope"] or "turn"),
                    "turn_index": int(pr["turn_index"] or 0),
                    "problem_index": int(pr["problem_index"] or 0),
                    "severity": str(pr["severity"] or ""),
                    "component": str(pr["component"] or ""),
                    "label": str(pr["label"] or ""),
                    "cluster_code": pr["cluster_code"],
                    "cluster_path": pr["cluster_code"],
                    "cluster_name": ex.get("cluster_name") or pr["cluster_code"],
                    "l1_stage": pr["l1_stage"],
                    "l2_mechanism": pr["l2_mechanism"],
                    "l3_leaf": pr["l3_leaf"],
                    "l4_subleaf": pr["l4_subleaf"],
                    "is_edge": bool(pr["is_edge"]),
                    "human_read_label": ex.get("human_read_label"),
                }
            )
        return out

    def get_candidate_cases(
        self,
        run_id: str,
        *,
        candidate_key: str | None = None,
        statuses: tuple[str, ...] | None = None,
    ) -> list[dict[str, Any]]:
        clauses = ["r.round_key = %s"]
        params: list[Any] = [run_id]
        if candidate_key:
            clauses.append("c.candidate_key = %s")
            params.append(candidate_key)
        if statuses:
            clauses.append("cc.status = ANY(%s)")
            params.append(list(statuses))
        with self.dc.db.connection() as conn:
            rows = conn.execute(
                f"""
                SELECT cc.*, c.candidate_key, t.case_key
                FROM public.ab_candidate_cases cc
                JOIN public.ab_rounds r ON r.round_id = cc.round_id
                JOIN public.ab_candidates c ON c.candidate_id = cc.candidate_id
                JOIN public.ab_targets t ON t.target_id = cc.target_id
                WHERE {' AND '.join(clauses)}
                ORDER BY c.candidate_idx ASC, cc.eq_index ASC
                """,
                params,
            ).fetchall()
            probs = self._fetch_problems_for_cases(conn, [int(r["case_id"]) for r in rows])
        return [self._row_to_case(dict(r), probs.get(int(r["case_id"]), [])) for r in rows]

    def mark_case_stage(
        self,
        run_id: str,
        candidate_key: str,
        case_key: str,
        *,
        status: str,
        trace_id: str | None = None,
        session_id: str | None = None,
        request_time: str | None = None,
        failed_stage: str | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        extra_patch: dict[str, Any] | None = None,
    ) -> bool:
        with self.dc.db.transaction() as conn:
            row = conn.execute(
                """
                SELECT cc.case_id, cc.round_id, cc.candidate_id, cc.status, cc.extra
                FROM public.ab_candidate_cases cc
                JOIN public.ab_rounds r ON r.round_id = cc.round_id
                JOIN public.ab_candidates c ON c.candidate_id = cc.candidate_id
                JOIN public.ab_targets t ON t.target_id = cc.target_id
                WHERE r.round_key = %s AND c.candidate_key = %s AND t.case_key = %s
                FOR UPDATE
                """,
                (run_id, candidate_key, case_key),
            ).fetchone()
            if not row:
                return False
            if status == "fetched" and row["status"] not in ("pending", "failed"):
                return False
            extra = dict(row["extra"]) if isinstance(row["extra"], dict) else {}
            if error_message is not None:
                extra["error_message"] = error_message
            elif status not in ("failed", "rejected"):
                extra.pop("error_message", None)
            if extra_patch:
                extra.update(extra_patch)

            conn.execute(
                """
                UPDATE public.ab_candidate_cases
                SET status = %s,
                    failed_stage = %s,
                    error_code = %s,
                    trace_id = COALESCE(%s, trace_id),
                    session_id = COALESCE(%s, session_id),
                    request_time = COALESCE(%s, request_time),
                    updated_at = now(),
                    extra = %s
                WHERE case_id = %s
                """,
                (
                    status,
                    failed_stage if status in ("failed", "rejected") else None,
                    error_code if status in ("failed", "rejected") else None,
                    self._clean_str(trace_id),
                    self._clean_str(session_id),
                    self._parse_timestamp(request_time),
                    self._Jsonb(extra),
                    int(row["case_id"]),
                ),
            )
            if status in ("failed", "rejected") and error_message:
                conn.execute(
                    """
                    INSERT INTO public.ab_run_events(
                        round_id, level, stage, candidate_id, case_key, event_type, error_code, message, resolved, details
                    )
                    VALUES (%s,'error',%s,%s,%s,'case_failed',%s,%s,FALSE,%s)
                    """,
                    (
                        int(row["round_id"]),
                        failed_stage or "eval",
                        int(row["candidate_id"]),
                        case_key,
                        error_code or "CASE_FAILED",
                        error_message,
                        self._Jsonb({"trace_id": trace_id or ""}),
                    ),
                )
        return True

    def commit_ready_cases(
        self,
        run_id: str,
        candidate_key: str,
        cases: list[dict[str, Any]],
    ) -> dict[str, Any]:
        if not cases:
            return {"committed": 0, "latest_seq": self.get_latest_seq(run_id)}

        with self._blob_lock, self.dc.db.transaction() as conn:
            rrow = conn.execute(
                "SELECT round_id, model, eval_type, released_at FROM public.ab_rounds WHERE round_key = %s FOR UPDATE",
                (run_id,),
            ).fetchone()
            if not rrow:
                raise KeyError(run_id)
            round_id = int(rrow["round_id"])
            model = str(rrow["model"])
            eval_type = str(rrow.get("eval_type") or "rsi")
            yr = rrow["released_at"].strftime("%Y") if isinstance(rrow["released_at"], date) else date.today().strftime("%Y")

            crow = conn.execute(
                "SELECT candidate_id FROM public.ab_candidates WHERE round_id = %s AND candidate_key = %s",
                (round_id, candidate_key),
            ).fetchone()
            if not crow:
                raise KeyError(f"{run_id}/{candidate_key}")
            candidate_id = int(crow["candidate_id"])

            target_rows = conn.execute(
                "SELECT target_id, case_key, eq_index FROM public.ab_targets WHERE round_id = %s",
                (round_id,),
            ).fetchall()
            targets_by_key = {str(t["case_key"]): t for t in target_rows}

            seq = int(
                conn.execute(
                    "SELECT COALESCE(MAX(change_seq), 0) AS s FROM public.ab_candidate_cases WHERE round_id = %s",
                    (round_id,),
                ).fetchone()["s"]
                or 0
            )

            # Blob-First multi-frame Zstd append
            blob_ptrs: dict[tuple[int, str], tuple[int, int, int]] = {}
            for kind, field in (
                ("input", "input_record"),
                ("attribution", "attribution_record"),
                ("compact", "compact_record"),
                ("human_read", "human_read_record"),
            ):
                to_pack: list[tuple[int, bytes, int]] = []
                for idx, c in enumerate(cases):
                    rec = c.get(field)
                    if isinstance(rec, dict):
                        if kind == "human_read":
                            delta, _, _ = self._extract_hr_delta(
                                rec,
                                "attribution",
                                trace_id=str(c.get("trace_id") or ""),
                                model=model,
                                biz_day=date.today().isoformat(),
                            )
                            rec_to_write = delta
                        else:
                            rec_to_write = rec
                        fr, rlen = self._compress_record_line(rec_to_write, level=self.pg_cfg.zstd_level)
                        to_pack.append((idx, fr, rlen))
                if to_pack:
                    rel_path = self._ab_candidate_rel_path(model, yr, run_id, candidate_key, kind, eval_type=eval_type)
                    pf = conn.execute(
                        """
                        INSERT INTO public.pack_files(domain, kind, model, rel_path, status)
                        VALUES ('ab', %s, %s, %s, 'active')
                        ON CONFLICT (rel_path) DO UPDATE SET updated_at = now()
                        RETURNING file_id
                        """,
                        (kind, model, rel_path),
                    ).fetchone()
                    fid = int(pf["file_id"])
                    ptrs = self._append_frames_batch(self.pg_cfg.data_root / rel_path, [x[1] for x in to_pack], fsync=True)
                    for (orig_idx, _, _), (off, ln) in zip(to_pack, ptrs):
                        blob_ptrs[(orig_idx, kind)] = (fid, off, ln)
                    last_off, last_ln = ptrs[-1]
                    conn.execute(
                        """
                        UPDATE public.pack_files
                        SET committed_bytes = GREATEST(committed_bytes, %s),
                            uncompressed_bytes = uncompressed_bytes + %s,
                            record_count = record_count + %s,
                            updated_at = now()
                        WHERE file_id = %s
                        """,
                        (last_off + last_ln, sum(x[2] for x in to_pack), len(to_pack), fid),
                    )

            committed = 0
            for idx, c in enumerate(cases):
                t_row = targets_by_key.get(str(c["case_key"]))
                if not t_row:
                    continue
                seq += 1
                probs = c.get("problems") if isinstance(c.get("problems"), list) else []
                is_gold, max_sev, sev_counts = compute_severity_stats(probs)
                if c.get("max_severity"):
                    max_sev = str(c["max_severity"]).upper()
                if "is_gold" in c:
                    is_gold = bool(c["is_gold"])

                in_p = blob_ptrs.get((idx, "input"), (None, None, None))
                at_p = blob_ptrs.get((idx, "attribution"), (None, None, None))
                cp_p = blob_ptrs.get((idx, "compact"), (None, None, None))
                hr_p = blob_ptrs.get((idx, "human_read"), (None, None, None))

                extra = {
                    "attribution_summary": str(c.get("attribution_summary") or ""),
                    "human_read_status": str(c.get("human_read_status") or ("done" if hr_p[0] else "skipped")),
                }
                if c.get("human_read_summary"):
                    extra["human_read_summary"] = str(c["human_read_summary"])
                eval_cov = c.get("eval_coverage")
                failed_comps = c.get("failed_components")

                cc_row = conn.execute(
                    """
                    INSERT INTO public.ab_candidate_cases(
                        round_id, candidate_id, target_id, eq_index, status, eval_bucket,
                        failed_stage, error_code, linked_input_id, linked_output_id,
                        trace_id, session_id, request_time,
                        input_file_id, input_offset, input_len,
                        attr_file_id, attr_offset, attr_len,
                        compact_file_id, compact_offset, compact_len,
                        hr_file_id, hr_offset, hr_len,
                        is_gold, problem_count, max_severity,
                        p0_cnt, p1_cnt, p2_cnt, p3_cnt, p4_cnt,
                        is_correct, eval_coverage, failed_components, change_seq, extra
                    )
                    VALUES (
                        %s,%s,%s,%s,'ready',%s,
                        NULL,NULL,%s,%s,
                        %s,%s,%s,
                        %s,%s,%s,
                        %s,%s,%s,
                        %s,%s,%s,
                        %s,%s,%s,
                        %s,%s,%s,
                        %s,%s,%s,%s,%s,
                        %s,%s,%s,%s,%s
                    )
                    ON CONFLICT (round_id, candidate_id, target_id) DO UPDATE SET
                        status = 'ready',
                        eval_bucket = EXCLUDED.eval_bucket,
                        failed_stage = NULL,
                        error_code = NULL,
                        linked_input_id = COALESCE(EXCLUDED.linked_input_id, public.ab_candidate_cases.linked_input_id),
                        linked_output_id = COALESCE(EXCLUDED.linked_output_id, public.ab_candidate_cases.linked_output_id),
                        trace_id = COALESCE(EXCLUDED.trace_id, public.ab_candidate_cases.trace_id),
                        session_id = COALESCE(EXCLUDED.session_id, public.ab_candidate_cases.session_id),
                        request_time = COALESCE(EXCLUDED.request_time, public.ab_candidate_cases.request_time),
                        input_file_id = COALESCE(EXCLUDED.input_file_id, public.ab_candidate_cases.input_file_id),
                        input_offset = COALESCE(EXCLUDED.input_offset, public.ab_candidate_cases.input_offset),
                        input_len = COALESCE(EXCLUDED.input_len, public.ab_candidate_cases.input_len),
                        attr_file_id = COALESCE(EXCLUDED.attr_file_id, public.ab_candidate_cases.attr_file_id),
                        attr_offset = COALESCE(EXCLUDED.attr_offset, public.ab_candidate_cases.attr_offset),
                        attr_len = COALESCE(EXCLUDED.attr_len, public.ab_candidate_cases.attr_len),
                        compact_file_id = COALESCE(EXCLUDED.compact_file_id, public.ab_candidate_cases.compact_file_id),
                        compact_offset = COALESCE(EXCLUDED.compact_offset, public.ab_candidate_cases.compact_offset),
                        compact_len = COALESCE(EXCLUDED.compact_len, public.ab_candidate_cases.compact_len),
                        hr_file_id = COALESCE(EXCLUDED.hr_file_id, public.ab_candidate_cases.hr_file_id),
                        hr_offset = COALESCE(EXCLUDED.hr_offset, public.ab_candidate_cases.hr_offset),
                        hr_len = COALESCE(EXCLUDED.hr_len, public.ab_candidate_cases.hr_len),
                        is_gold = EXCLUDED.is_gold,
                        problem_count = EXCLUDED.problem_count,
                        max_severity = EXCLUDED.max_severity,
                        p0_cnt = EXCLUDED.p0_cnt, p1_cnt = EXCLUDED.p1_cnt, p2_cnt = EXCLUDED.p2_cnt,
                        p3_cnt = EXCLUDED.p3_cnt, p4_cnt = EXCLUDED.p4_cnt,
                        is_correct = EXCLUDED.is_correct,
                        eval_coverage = EXCLUDED.eval_coverage,
                        failed_components = EXCLUDED.failed_components,
                        change_seq = EXCLUDED.change_seq,
                        updated_at = now(),
                        extra = (public.ab_candidate_cases.extra - 'error_message' - 'eval_coverage' - 'failed_components') || EXCLUDED.extra
                    RETURNING case_id
                    """,
                    (
                        round_id,
                        candidate_id,
                        int(t_row["target_id"]),
                        int(t_row["eq_index"]),
                        "B1" if is_gold else "A",
                        c.get("linked_input_id"),
                        c.get("linked_output_id"),
                        self._clean_str(c.get("trace_id")),
                        self._clean_str(c.get("session_id")),
                        self._parse_timestamp(c.get("request_time")),
                        in_p[0], in_p[1], in_p[2],
                        at_p[0], at_p[1], at_p[2],
                        cp_p[0], cp_p[1], cp_p[2],
                        hr_p[0], hr_p[1], hr_p[2],
                        is_gold,
                        len(probs),
                        max_sev,
                        sev_counts["P0"], sev_counts["P1"], sev_counts["P2"], sev_counts["P3"], sev_counts["P4"],
                        self._parse_tri_bool(c.get("is_correct")),
                        eval_cov,
                        self._Jsonb(failed_comps) if failed_comps is not None else None,
                        seq,
                        self._Jsonb(extra),
                    ),
                ).fetchone()
                cid = int(cc_row["case_id"])
                conn.execute("DELETE FROM public.ab_candidate_problems WHERE case_id = %s", (cid,))
                for pidx, p in enumerate(probs):
                    code = self._clean_str(p.get("cluster_code") or p.get("cluster_path"))
                    l1, l2, l3, l4 = self._split_cluster_code(code)
                    pex = {}
                    if p.get("cluster_name"):
                        pex["cluster_name"] = str(p["cluster_name"])
                    if p.get("human_read_label"):
                        pex["human_read_label"] = str(p["human_read_label"])
                    conn.execute(
                        """
                        INSERT INTO public.ab_candidate_problems(
                            round_id, case_id, candidate_id, eq_index, scope, turn_index, problem_index,
                            severity, component, label, cluster_code, l1_stage, l2_mechanism, l3_leaf, l4_subleaf,
                            is_edge, extra
                        )
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                        """,
                        (
                            round_id,
                            cid,
                            candidate_id,
                            int(t_row["eq_index"]),
                            str(p.get("scope") or "turn"),
                            int(p.get("turn_index") or 0),
                            int(p.get("problem_index") if p.get("problem_index") is not None else pidx),
                            self._parse_severity(p.get("severity")),
                            self._clean_str(p.get("component")),
                            self._clean_str(p.get("label")),
                            code,
                            l1, l2, l3, l4,
                            bool(p.get("is_edge", False)),
                            self._Jsonb(pex),
                        ),
                    )
                committed += 1
        return {"committed": committed, "latest_seq": seq}

    def refresh_cluster_assignments(
        self,
        run_id: str,
        candidate_key: str,
        updates: list[dict[str, Any]],
        *,
        tree_dir: Path | None = None,
    ) -> dict[str, Any]:
        updated_cases = 0
        with self.dc.db.transaction() as conn:
            rrow = conn.execute(
                "SELECT round_id, model, eval_type, released_at FROM public.ab_rounds WHERE round_key = %s FOR UPDATE",
                (run_id,),
            ).fetchone()
            if not rrow:
                return {"updated": 0, "latest_seq": 0}
            round_id = int(rrow["round_id"])
            model = str(rrow["model"])
            eval_type = str(rrow.get("eval_type") or "rsi")
            yr = rrow["released_at"].strftime("%Y") if isinstance(rrow["released_at"], date) else date.today().strftime("%Y")
            crow = conn.execute(
                "SELECT candidate_id FROM public.ab_candidates WHERE round_id = %s AND candidate_key = %s",
                (round_id, candidate_key),
            ).fetchone()
            if not crow:
                return {"updated": 0, "latest_seq": 0}
            candidate_id = int(crow["candidate_id"])

            if tree_dir and tree_dir.is_dir():
                rel_dir = f"ab_test/{model}/{eval_type}/{yr}/{run_id}/{candidate_key}/cluster_tree"
                dst_dir = self.pg_cfg.data_root / rel_dir
                dst_dir.mkdir(parents=True, exist_ok=True)
                for fn in CLUSTER_DELIVERABLES:
                    src = tree_dir / fn
                    if src.is_file():
                        shutil.copy2(src, dst_dir / fn)
                conn.execute(
                    "UPDATE public.ab_candidates SET cluster_rel_dir = %s WHERE candidate_id = %s",
                    (rel_dir, candidate_id),
                )

            seq = int(
                conn.execute(
                    "SELECT COALESCE(MAX(change_seq), 0) AS s FROM public.ab_candidate_cases WHERE round_id = %s",
                    (round_id,),
                ).fetchone()["s"]
                or 0
            )
            for item in updates:
                ck = str(item["case_key"])
                probs = item.get("problems") or []
                cc_row = conn.execute(
                    """
                    SELECT cc.case_id, cc.eq_index
                    FROM public.ab_candidate_cases cc
                    JOIN public.ab_targets t ON t.target_id = cc.target_id
                    WHERE cc.round_id = %s AND cc.candidate_id = %s AND t.case_key = %s
                    """,
                    (round_id, candidate_id, ck),
                ).fetchone()
                if not cc_row:
                    continue
                cid = int(cc_row["case_id"])
                existing_codes = [
                    r["cluster_code"]
                    for r in conn.execute(
                        "SELECT cluster_code FROM public.ab_candidate_problems WHERE case_id = %s ORDER BY problem_index ASC",
                        (cid,),
                    ).fetchall()
                ]
                new_codes = [self._clean_str(p.get("cluster_code") or p.get("cluster_path")) for p in probs]
                if existing_codes == new_codes:
                    continue
                conn.execute("DELETE FROM public.ab_candidate_problems WHERE case_id = %s", (cid,))
                for pidx, p in enumerate(probs):
                    code = self._clean_str(p.get("cluster_code") or p.get("cluster_path"))
                    l1, l2, l3, l4 = self._split_cluster_code(code)
                    pex = {"cluster_name": str(p["cluster_name"])} if p.get("cluster_name") else {}
                    conn.execute(
                        """
                        INSERT INTO public.ab_candidate_problems(
                            round_id, case_id, candidate_id, eq_index, scope, turn_index, problem_index,
                            severity, component, label, cluster_code, l1_stage, l2_mechanism, l3_leaf, l4_subleaf,
                            is_edge, extra
                        )
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                        """,
                        (
                            round_id,
                            cid,
                            candidate_id,
                            int(cc_row["eq_index"]),
                            str(p.get("scope") or "turn"),
                            int(p.get("turn_index") or 0),
                            int(p.get("problem_index") if p.get("problem_index") is not None else pidx),
                            self._parse_severity(p.get("severity")),
                            self._clean_str(p.get("component")),
                            self._clean_str(p.get("label")),
                            code,
                            l1, l2, l3, l4,
                            bool(p.get("is_edge", False)),
                            self._Jsonb(pex),
                        ),
                    )
                seq += 1
                conn.execute(
                    "UPDATE public.ab_candidate_cases SET change_seq = %s, updated_at = now() WHERE case_id = %s",
                    (seq, cid),
                )
                updated_cases += 1
        return {"updated": updated_cases, "latest_seq": seq}

    def backfill_case_compacts(
        self,
        run_id: str,
        candidate_key: str,
        compact_by_case_key: dict[str, dict[str, Any]],
    ) -> dict[str, int]:
        if not compact_by_case_key:
            return {"updated": 0}
        with self._blob_lock, self.dc.db.transaction() as conn:
            rrow = conn.execute(
                "SELECT round_id, model, eval_type, released_at FROM public.ab_rounds WHERE round_key = %s FOR UPDATE",
                (run_id,),
            ).fetchone()
            if not rrow:
                raise KeyError(run_id)
            round_id = int(rrow["round_id"])
            model = str(rrow["model"])
            eval_type = str(rrow.get("eval_type") or "rsi")
            yr = rrow["released_at"].strftime("%Y") if isinstance(rrow["released_at"], date) else date.today().strftime("%Y")

            crow = conn.execute(
                "SELECT candidate_id FROM public.ab_candidates WHERE round_id = %s AND candidate_key = %s",
                (round_id, candidate_key),
            ).fetchone()
            if not crow:
                raise KeyError(f"{run_id}/{candidate_key}")
            candidate_id = int(crow["candidate_id"])

            missing_rows = conn.execute(
                """
                SELECT cc.case_id, t.case_key
                FROM public.ab_candidate_cases cc
                JOIN public.ab_targets t ON t.target_id = cc.target_id
                WHERE cc.round_id = %s AND cc.candidate_id = %s
                  AND cc.compact_file_id IS NULL
                  AND t.case_key = ANY(%s)
                ORDER BY cc.case_id ASC
                """,
                (round_id, candidate_id, list(compact_by_case_key.keys())),
            ).fetchall()
            to_pack: list[tuple[int, bytes, int]] = []
            for row in missing_rows:
                rec = compact_by_case_key.get(str(row["case_key"]))
                if isinstance(rec, dict):
                    fr, rlen = self._compress_record_line(rec, level=self.pg_cfg.zstd_level)
                    to_pack.append((int(row["case_id"]), fr, rlen))
            if not to_pack:
                return {"updated": 0}

            rel_path = self._ab_candidate_rel_path(model, yr, run_id, candidate_key, "compact", eval_type=eval_type)
            pf = conn.execute(
                """
                INSERT INTO public.pack_files(domain, kind, model, rel_path, status)
                VALUES ('ab', 'compact', %s, %s, 'active')
                ON CONFLICT (rel_path) DO UPDATE SET updated_at = now()
                RETURNING file_id
                """,
                (model, rel_path),
            ).fetchone()
            fid = int(pf["file_id"])
            ptrs = self._append_frames_batch(self.pg_cfg.data_root / rel_path, [x[1] for x in to_pack], fsync=True)
            last_off, last_ln = ptrs[-1]
            conn.execute(
                """
                UPDATE public.pack_files
                SET committed_bytes = GREATEST(committed_bytes, %s),
                    uncompressed_bytes = uncompressed_bytes + %s,
                    record_count = record_count + %s,
                    updated_at = now()
                WHERE file_id = %s
                """,
                (last_off + last_ln, sum(x[2] for x in to_pack), len(to_pack), fid),
            )
            for (case_id, _, _), (off, ln) in zip(to_pack, ptrs):
                conn.execute(
                    """
                    UPDATE public.ab_candidate_cases
                    SET compact_file_id = %s,
                        compact_offset = %s,
                        compact_len = %s,
                        updated_at = now()
                    WHERE case_id = %s AND compact_file_id IS NULL
                    """,
                    (fid, off, ln, case_id),
                )
        return {"updated": len(to_pack)}

    def backfill_case_human_reads(
        self,
        run_id: str,
        candidate_key: str,
        hr_by_case_key: dict[str, dict[str, Any]],
    ) -> dict[str, int]:
        """Persist fresh human_read translations (Blob-First Zstd) and refresh `hr_*` + `extra.human_read_summary`."""
        if not hr_by_case_key:
            return {"updated": 0}
        with self._blob_lock, self.dc.db.transaction() as conn:
            rrow = conn.execute(
                "SELECT round_id, model, eval_type, released_at FROM public.ab_rounds WHERE round_key = %s FOR UPDATE",
                (run_id,),
            ).fetchone()
            if not rrow:
                raise KeyError(run_id)
            round_id = int(rrow["round_id"])
            model = str(rrow["model"])
            eval_type = str(rrow.get("eval_type") or "rsi")
            yr = rrow["released_at"].strftime("%Y") if isinstance(rrow["released_at"], date) else date.today().strftime("%Y")

            crow = conn.execute(
                "SELECT candidate_id FROM public.ab_candidates WHERE round_id = %s AND candidate_key = %s",
                (round_id, candidate_key),
            ).fetchone()
            if not crow:
                raise KeyError(f"{run_id}/{candidate_key}")
            candidate_id = int(crow["candidate_id"])

            seq = int(
                conn.execute(
                    "SELECT COALESCE(MAX(change_seq), 0) AS s FROM public.ab_candidate_cases WHERE round_id = %s",
                    (round_id,),
                ).fetchone()["s"]
                or 0
            )
            target_rows = conn.execute(
                """
                SELECT cc.case_id, cc.trace_id, t.case_key
                FROM public.ab_candidate_cases cc
                JOIN public.ab_targets t ON t.target_id = cc.target_id
                WHERE cc.round_id = %s AND cc.candidate_id = %s
                  AND t.case_key = ANY(%s)
                ORDER BY cc.case_id ASC
                """,
                (round_id, candidate_id, list(hr_by_case_key.keys())),
            ).fetchall()

            to_pack: list[tuple[int, str, bytes, int]] = []
            for row in target_rows:
                ck = str(row["case_key"])
                rec = hr_by_case_key.get(ck)
                if not isinstance(rec, dict):
                    continue
                delta, _, _ = self._extract_hr_delta(
                    rec,
                    "attribution",
                    trace_id=str(row.get("trace_id") or ""),
                    model=model,
                    biz_day=date.today().isoformat(),
                )
                turns = rec.get("turns") if isinstance(rec.get("turns"), list) else []
                hr_summary = "\n".join(
                    str(t.get("summary") or "").strip()
                    for t in turns
                    if isinstance(t, dict) and t.get("summary")
                ).strip()
                fr, rlen = self._compress_record_line(delta, level=self.pg_cfg.zstd_level)
                to_pack.append((int(row["case_id"]), hr_summary, fr, rlen))
            if not to_pack:
                return {"updated": 0}

            rel_path = self._ab_candidate_rel_path(model, yr, run_id, candidate_key, "human_read", eval_type=eval_type)
            pf = conn.execute(
                """
                INSERT INTO public.pack_files(domain, kind, model, rel_path, status)
                VALUES ('ab', 'human_read', %s, %s, 'active')
                ON CONFLICT (rel_path) DO UPDATE SET updated_at = now()
                RETURNING file_id
                """,
                (model, rel_path),
            ).fetchone()
            fid = int(pf["file_id"])
            ptrs = self._append_frames_batch(self.pg_cfg.data_root / rel_path, [x[2] for x in to_pack], fsync=True)
            last_off, last_ln = ptrs[-1]
            conn.execute(
                """
                UPDATE public.pack_files
                SET committed_bytes = GREATEST(committed_bytes, %s),
                    uncompressed_bytes = uncompressed_bytes + %s,
                    record_count = record_count + %s,
                    updated_at = now()
                WHERE file_id = %s
                """,
                (last_off + last_ln, sum(x[3] for x in to_pack), len(to_pack), fid),
            )
            for (case_id, hr_summary, _, _), (off, ln) in zip(to_pack, ptrs):
                seq += 1
                conn.execute(
                    """
                    UPDATE public.ab_candidate_cases
                    SET hr_file_id = %s,
                        hr_offset = %s,
                        hr_len = %s,
                        change_seq = %s,
                        extra = jsonb_set(
                            jsonb_set(COALESCE(extra, '{}'::jsonb), '{human_read_status}', '"done"'::jsonb, true),
                            '{human_read_summary}',
                            to_jsonb(%s::text),
                            true
                        ),
                        updated_at = now()
                    WHERE case_id = %s
                    """,
                    (fid, off, ln, seq, hr_summary, case_id),
                )
        return {"updated": len(to_pack)}

    def reset_failed_cases_for_retry(
        self,
        run_id: str,
        *,
        stages: list[str] | None = None,
        candidate_keys: list[str] | None = None,
    ) -> dict[str, Any]:
        with self.dc.db.transaction() as conn:
            rrow = conn.execute("SELECT * FROM public.ab_rounds WHERE round_key = %s FOR UPDATE", (run_id,)).fetchone()
            if not rrow:
                raise KeyError(run_id)
            round_id = int(rrow["round_id"])
            if stages:
                clauses = ["cc.round_id = %s", "cc.status IN ('failed', 'rejected')", "cc.failed_stage = ANY(%s)"]
                params: list[Any] = [round_id, stages]
            else:
                clauses = [
                    "cc.round_id = %s",
                    "cc.status IN ('failed', 'rejected', 'fetched', 'prepared', 'evaluating', 'evaluated', 'translated')",
                ]
                params = [round_id]
            if candidate_keys:
                clauses.append("c.candidate_key = ANY(%s)")
                params.append(candidate_keys)
            rows = conn.execute(
                f"""
                SELECT cc.case_id, cc.status, cc.failed_stage, c.candidate_key
                FROM public.ab_candidate_cases cc
                JOIN public.ab_candidates c ON c.candidate_id = cc.candidate_id
                WHERE {' AND '.join(clauses)}
                """,
                params,
            ).fetchall()
            reset_by_cand: dict[str, int] = {}
            for r in rows:
                conn.execute(
                    """
                    UPDATE public.ab_candidate_cases
                    SET status = 'pending', failed_stage = NULL, error_code = NULL,
                        retry_count = retry_count + 1, updated_at = now()
                    WHERE case_id = %s
                    """,
                    (int(r["case_id"]),),
                )
                ckey = str(r["candidate_key"])
                reset_by_cand[ckey] = reset_by_cand.get(ckey, 0) + 1

            pending_clauses = ["cc.round_id = %s", "cc.status = 'pending'"]
            pending_params: list[Any] = [round_id]
            if candidate_keys:
                pending_clauses.append("c.candidate_key = ANY(%s)")
                pending_params.append(candidate_keys)
            pending_total = int(
                conn.execute(
                    f"""
                    SELECT COUNT(*) AS cnt
                    FROM public.ab_candidate_cases cc
                    JOIN public.ab_candidates c ON c.candidate_id = cc.candidate_id
                    WHERE {' AND '.join(pending_clauses)}
                    """,
                    pending_params,
                ).fetchone()["cnt"]
                or 0
            )

            total_reset = sum(reset_by_cand.values())
            resume_total = pending_total if not stages else total_reset
            if total_reset > 0 or (not stages and pending_total > 0):
                conn.execute(
                    "UPDATE public.ab_run_events SET resolved = TRUE WHERE round_id = %s AND level = 'error' AND NOT resolved",
                    (round_id,),
                )
                extra = dict(rrow["extra"]) if isinstance(rrow["extra"], dict) else {}
                rt = dict(extra.get("runtime")) if isinstance(extra.get("runtime"), dict) else {}
                rt["cancel_requested"] = False
                rt.pop("error_code", None)
                rt.pop("error_message", None)
                extra["runtime"] = rt
                conn.execute(
                    """
                    UPDATE public.ab_rounds
                    SET status = 'queued', stage = 'retry_queued', finished_at = NULL, updated_at = now(), extra = %s
                    WHERE round_id = %s
                    """,
                    (self._Jsonb(extra), round_id),
                )
        return {
            "reset_total": total_reset,
            "pending_total": pending_total,
            "resume_total": resume_total,
            "reset_by_candidate": reset_by_cand,
        }

    def add_event(
        self,
        run_id: str,
        stage: str,
        event_type: str,
        message: str,
        *,
        level: str = "info",
        candidate_key: str | None = None,
        case_key: str | None = None,
        error_code: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        try:
            self.bench_ab.append_ab_event(
                run_id,
                stage=stage,
                event_type=event_type,
                message=message,
                level=level,
                candidate_key=candidate_key,
                case_key=case_key,
                error_code=error_code,
                details=details,
            )
        except KeyError:
            pass

    def list_events(
        self,
        run_id: str,
        *,
        level: str | None = None,
        stage: str | None = None,
        candidate_key: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        clauses = ["r.round_key = %s"]
        params: list[Any] = [run_id]
        if level:
            clauses.append("e.level = %s")
            params.append(level)
        if stage:
            clauses.append("e.stage = %s")
            params.append(stage)
        if candidate_key:
            clauses.append("c.candidate_key = %s")
            params.append(candidate_key)
        where_sql = " AND ".join(clauses)
        with self.dc.db.connection() as conn:
            total = int(
                conn.execute(
                    f"""
                    SELECT COUNT(*) AS cnt
                    FROM public.ab_run_events e
                    JOIN public.ab_rounds r ON r.round_id = e.round_id
                    LEFT JOIN public.ab_candidates c ON c.candidate_id = e.candidate_id
                    WHERE {where_sql}
                    """,
                    params,
                ).fetchone()["cnt"]
            )
            rows = conn.execute(
                f"""
                SELECT e.event_id, e.level, e.stage, c.candidate_key, e.case_key,
                       e.event_type, e.error_code, e.message, e.resolved, e.details, e.created_at
                FROM public.ab_run_events e
                JOIN public.ab_rounds r ON r.round_id = e.round_id
                LEFT JOIN public.ab_candidates c ON c.candidate_id = e.candidate_id
                WHERE {where_sql}
                ORDER BY e.event_id DESC
                LIMIT %s OFFSET %s
                """,
                [*params, limit, offset],
            ).fetchall()
        items = [
            {
                "id": int(r["event_id"]),
                "level": str(r["level"]),
                "stage": str(r["stage"]),
                "candidate_key": r["candidate_key"],
                "case_key": r["case_key"],
                "event_type": str(r["event_type"]),
                "error_code": r["error_code"],
                "message": str(r["message"]),
                "resolved": bool(r["resolved"]),
                "details": r["details"] if isinstance(r["details"], dict) else {},
                "created_at": _iso_str(r["created_at"]),
            }
            for r in rows
        ]
        return items, total

    def list_failures(
        self,
        run_id: str,
        *,
        stage: str | None = None,
        candidate_key: str | None = None,
        unresolved_only: bool = True,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        clauses = ["r.round_key = %s", "e.level = 'error'"]
        params: list[Any] = [run_id]
        if stage:
            clauses.append("e.stage = %s")
            params.append(stage)
        if candidate_key:
            clauses.append("c.candidate_key = %s")
            params.append(candidate_key)
        if unresolved_only:
            clauses.append("NOT e.resolved")
        where_sql = " AND ".join(clauses)
        with self.dc.db.connection() as conn:
            total = int(
                conn.execute(
                    f"""
                    SELECT COUNT(*) AS cnt
                    FROM public.ab_run_events e
                    JOIN public.ab_rounds r ON r.round_id = e.round_id
                    LEFT JOIN public.ab_candidates c ON c.candidate_id = e.candidate_id
                    WHERE {where_sql}
                    """,
                    params,
                ).fetchone()["cnt"]
            )
            rows = conn.execute(
                f"""
                SELECT e.event_id, e.stage, c.candidate_key, e.case_key,
                       e.error_code, e.message, e.resolved, e.details, e.created_at
                FROM public.ab_run_events e
                JOIN public.ab_rounds r ON r.round_id = e.round_id
                LEFT JOIN public.ab_candidates c ON c.candidate_id = e.candidate_id
                WHERE {where_sql}
                ORDER BY e.event_id DESC
                LIMIT %s OFFSET %s
                """,
                [*params, limit, offset],
            ).fetchall()
        by_stage: dict[str, int] = {}
        items = []
        for r in rows:
            st = str(r["stage"])
            by_stage[st] = by_stage.get(st, 0) + 1
            items.append(
                {
                    "id": int(r["event_id"]),
                    "stage": st,
                    "candidate_key": r["candidate_key"],
                    "case_key": r["case_key"],
                    "error_code": r["error_code"] or "ERROR",
                    "error_message": str(r["message"]),
                    "resolved": bool(r["resolved"]),
                    "details": r["details"] if isinstance(r["details"], dict) else {},
                    "created_at": _iso_str(r["created_at"]),
                }
            )
        return {
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": offset + len(items) < total,
            "by_stage": by_stage,
            "items": items,
        }

    def get_latest_seq(self, run_id: str) -> int:
        with self.dc.db.connection() as conn:
            row = conn.execute(
                """
                SELECT COALESCE(MAX(cc.change_seq), 0) AS s
                FROM public.ab_candidate_cases cc
                JOIN public.ab_rounds r ON r.round_id = cc.round_id
                WHERE r.round_key = %s
                """,
                (run_id,),
            ).fetchone()
        return int(row["s"] or 0) if row else 0

    def get_run_progress(self, run_id: str) -> dict[str, Any] | None:
        run = self.get_run(run_id)
        if not run:
            return None
        cands = self.get_candidates(run_id)
        cases = self.get_candidate_cases(run_id)
        latest_seq = max((int(c["change_seq"]) for c in cases), default=0)
        q_pos = 0
        q_ahead = 0
        if run["status"] == "queued":
            queued_runs = self.list_runs_by_statuses(("queued",))
            active_running = self.list_runs_by_statuses(tuple(RUNNING_STATUSES))
            for idx, qr in enumerate(queued_runs, 1):
                if qr["run_id"] == run_id:
                    q_pos = idx
                    q_ahead = len(active_running) + (idx - 1)
                    break
        return build_progress_payload(
            run=run,
            candidates=cands,
            cases=cases,
            latest_seq=latest_seq,
            queue_position=q_pos,
            queued_ahead=q_ahead,
        )

    def _load_answers_for_cases(self, run_id: str, case_pairs: list[tuple[str, str]]) -> dict[tuple[str, str], str | None]:
        """Batch-read final assistant answer text from Zstd input packs for selected (candidate_key, case_key) pairs."""
        if not case_pairs:
            return {}
        want = set(case_pairs)
        out: dict[tuple[str, str], str | None] = {}
        with self.dc.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT c.candidate_key, t.case_key,
                       COALESCE(pf1.rel_path, pf2.rel_path) AS in_path,
                       COALESCE(cc.input_offset, ei.input_offset) AS in_offset,
                       COALESCE(cc.input_len, ei.input_len) AS in_len
                FROM public.ab_candidate_cases cc
                JOIN public.ab_rounds r ON r.round_id = cc.round_id
                JOIN public.ab_candidates c ON c.candidate_id = cc.candidate_id
                JOIN public.ab_targets t ON t.target_id = cc.target_id
                LEFT JOIN public.pack_files pf1 ON pf1.file_id = cc.input_file_id
                LEFT JOIN public.eval_inputs ei ON ei.input_id = cc.linked_input_id
                LEFT JOIN public.pack_files pf2 ON pf2.file_id = ei.input_file_id
                WHERE r.round_key = %s
                """,
                (run_id,),
            ).fetchall()
        for r in rows:
            key = (str(r["candidate_key"]), str(r["case_key"]))
            if key not in want:
                continue
            in_path = r.get("in_path")
            in_len = r.get("in_len")
            if in_path and in_len:
                try:
                    rec = self._pread_json(self.pg_cfg.data_root / str(in_path), int(r.get("in_offset") or 0), int(in_len))
                    out[key] = extract_final_answer(rec)
                except Exception:
                    out[key] = None
            else:
                out[key] = None
        return out

    def query_results(
        self,
        run_id: str,
        *,
        candidate_key: str | None = None,
        severity: str | None = None,
        problem_code: str | None = None,
        case_key: str | None = None,
        source_origin: str | None = None,
        only_ready: bool = True,
        paired_only: bool = False,
        view: str = "flat",
        include_answer: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        run = self.get_run(run_id) or {}
        ready_statuses = {"ready", "evaluated"} if run.get("status") in TERMINAL_RUN_STATUSES else {"ready"}
        cand_list = self.get_candidates(run_id)
        cands = {c["candidate_key"]: c for c in cand_list}
        targets = {t["case_key"]: t for t in self.get_targets(run_id)}
        all_cases = self.get_candidate_cases(run_id)

        paired_keys: set[str] | None = None
        if paired_only and len(cands) >= 2:
            ready_by_ck: dict[str, set[str]] = {}
            for c in all_cases:
                if c["status"] in ready_statuses:
                    ready_by_ck.setdefault(c["case_key"], set()).add(c["candidate_key"])
            all_ckeys = set(cands.keys())
            paired_keys = {ck for ck, got in ready_by_ck.items() if got >= all_ckeys}

        filtered: list[dict[str, Any]] = []
        for c in all_cases:
            if only_ready and c["status"] not in ready_statuses:
                continue
            if candidate_key and c["candidate_key"] != candidate_key:
                continue
            if case_key and c["case_key"] != case_key:
                continue
            if paired_keys is not None and c["case_key"] not in paired_keys:
                continue
            t = targets.get(c["case_key"]) or {}
            if source_origin and not _match_source_origin(str(t.get("source_origin") or ORIGIN_BENCH), source_origin):
                continue
            if severity and str(c.get("max_severity") or "").upper() != severity.strip().upper():
                continue
            if problem_code:
                code_q = problem_code.strip()
                if not any(
                    (p.get("cluster_code") or "").startswith(code_q) for p in c.get("problems") or []
                ):
                    continue
            cand = cands.get(c["candidate_key"]) or {}
            filtered.append(
                {
                    **c,
                    "agent_id": cand.get("agent_id") or "",
                    "description": cand.get("description") or c["candidate_key"],
                    "question": t.get("question") or "",
                    "source_origin": t.get("source_origin") or ORIGIN_BENCH,
                    "task": t.get("task") or "",
                    "subtask": t.get("subtask") or "",
                    "sub_task": t.get("subtask") or "",
                    "turn_type": t.get("turn") or "single",
                    "bench_severity": t.get("bench_severity") or "",
                }
            )

        if view == "by_case":
            res = _format_by_case_results(
                filtered_flat=filtered,
                candidates=cand_list,
                targets_by_key=targets,
                include_answer=include_answer,
                offset=offset,
                limit=limit,
            )
            if include_answer and res["items"]:
                pairs = [
                    (ckey, it["case_key"])
                    for it in res["items"]
                    for ckey in it["candidates"].keys()
                ]
                ans_map = self._load_answers_for_cases(run_id, pairs)
                for it in res["items"]:
                    for ckey, cobj in it["candidates"].items():
                        cobj["answer"] = ans_map.get((ckey, it["case_key"]))
            return res

        total = len(filtered)
        page = filtered[offset : offset + limit]
        if include_answer and page:
            ans_map = self._load_answers_for_cases(
                run_id, [(it["candidate_key"], it["case_key"]) for it in page]
            )
            for it in page:
                it["answer"] = ans_map.get((it["candidate_key"], it["case_key"]))
        return {
            "view": "flat",
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": offset + len(page) < total,
            "items": page,
        }

    def query_result_changes(
        self,
        run_id: str,
        *,
        since_seq: int = 0,
        candidate_key: str | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        run = self.get_run(run_id) or {}
        ready_statuses = ("ready", "evaluated") if run.get("status") in TERMINAL_RUN_STATUSES else ("ready",)
        cands = {c["candidate_key"]: c for c in self.get_candidates(run_id)}
        targets = {t["case_key"]: t for t in self.get_targets(run_id)}
        all_cases = self.get_candidate_cases(run_id, candidate_key=candidate_key, statuses=ready_statuses)
        changed = [c for c in all_cases if int(c["change_seq"]) > since_seq]
        changed.sort(key=lambda x: (int(x["change_seq"]), int(x["eq_index"]), x["candidate_key"]))
        page = changed[:limit]
        items = []
        for c in page:
            cand = cands.get(c["candidate_key"]) or {}
            t = targets.get(c["case_key"]) or {}
            items.append(
                {
                    **c,
                    "agent_id": cand.get("agent_id") or "",
                    "description": cand.get("description") or c["candidate_key"],
                    "question": t.get("question") or "",
                    "source_origin": t.get("source_origin") or ORIGIN_BENCH,
                }
            )
        latest = max((int(c["change_seq"]) for c in all_cases), default=since_seq)
        next_since = max((int(it["change_seq"]) for it in items), default=since_seq)
        return {
            "since": since_seq,
            "next_since": next_since,
            "latest_seq": latest,
            "has_more": len(changed) > limit,
            "items": items,
        }


# =============================================================================
# In-Memory Reference Implementation (for fast, zero-dependency unit & E2E tests)
# =============================================================================


class InMemoryRunStore(RunStore):
    """Thread-safe in-memory `RunStore` mirroring `PgRunStore` semantics for tests."""

    def __init__(self):
        self._lock = threading.RLock()
        self._benches: dict[str, dict[str, Any]] = {}
        self._hist_evals: dict[str, dict[str, Any]] = {}
        self._runs: dict[str, dict[str, Any]] = {}
        self._run_order: list[str] = []
        self._candidates: dict[str, list[dict[str, Any]]] = {}
        self._targets: dict[str, list[dict[str, Any]]] = {}
        self._cases: dict[str, dict[tuple[str, str], dict[str, Any]]] = {}
        self._events: dict[str, list[dict[str, Any]]] = {}
        self._seqs: dict[str, int] = {}
        self._next_round_id = 1
        self._next_event_id = 1
        self._next_bench_id = 1

    # ---- Test Seeding Helpers ----------------------------------------------

    def seed_bench(
        self,
        *,
        bench_key: str,
        model: str = "aime_expert",
        bench_type: str = "tier",
        tier_size: int | None = None,
        items: list[dict[str, Any]],
    ) -> int:
        with self._lock:
            bid = self._next_bench_id
            self._next_bench_id += 1
            self._benches[bench_key] = {
                "bench_id": bid,
                "bench_key": bench_key,
                "model": model,
                "bench_type": bench_type,
                "tier_size": tier_size if tier_size is not None else len(items),
                "items": list(items),
            }
            return bid

    def seed_historical_eval(self, trace_id: str, record: dict[str, Any]) -> None:
        with self._lock:
            self._hist_evals[trace_id] = dict(record)

    # ---- RunStore Implementation -------------------------------------------

    def resolve_bench_model(self, bench_key: str) -> str:
        with self._lock:
            b = self._benches.get(bench_key)
            if not b:
                raise ValueError(f"bench_key={bench_key!r} 在 PG bench_sets 中不存在")
            return str(b["model"])

    def validate_extra_traces(self, extra_traces: list[dict[str, str]], *, model: str) -> list[str]:
        norm = normalize_extra_traces(extra_traces)
        with self._lock:
            known = set(self._hist_evals.keys())
            for b in self._benches.values():
                for it in b["items"]:
                    if it.get("trace_id"):
                        known.add(str(it["trace_id"]))
        return [it["trace_id"] for it in norm if it.get("trace_id") and it["trace_id"] not in known]

    def _resolve_mem_bench(
        self,
        *,
        bench_key: str | None,
        model: str,
        prefer_pool: bool = True,
    ) -> tuple[dict[str, Any], str]:
        if bench_key:
            bset = self._benches.get(bench_key)
            if not bset:
                raise FileNotFoundError(f"PG bench_sets 中未找到 bench_key={bench_key!r}")
            return bset, str(bset["model"])
        resolved_model = (model or "").strip() or "aime_expert"
        if prefer_pool:
            pools = [b for b in self._benches.values() if b["model"] == resolved_model and b.get("bench_type") == "pool"]
            if pools:
                return pools[-1], resolved_model
        tiers = sorted(
            [b for b in self._benches.values() if b["model"] == resolved_model and b.get("bench_type") == "tier"],
            key=lambda x: -(x.get("tier_size") or len(x.get("items") or [])),
        )
        if tiers:
            return tiers[0], resolved_model
        any_b = [b for b in self._benches.values() if b["model"] == resolved_model]
        if any_b:
            return any_b[-1], resolved_model
        raise FileNotFoundError(f"PG bench_sets 中未找到模型 {resolved_model!r} 的可用题池（pool/tier）")

    def count_matching_bench_targets(
        self,
        *,
        bench_key: str | None = None,
        model: str | None = None,
        filters: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        resolved_model = (model or "").strip() or "aime_expert"
        with self._lock:
            bset, resolved_model = self._resolve_mem_bench(bench_key=bench_key, model=resolved_model, prefer_pool=True)
            rows = list(bset["items"])
        matched = [r for r in rows if matches_filters(r, filters)]
        return {
            "bench_id": bset["bench_id"],
            "bench_key": bset["bench_key"],
            "model": resolved_model,
            "bench_total": len(rows),
            "filtered_total": len(matched),
        }

    def get_filter_options(
        self,
        *,
        bench_key: str | None = None,
        model: str | None = None,
        allowed_eval_types: tuple[str, ...] = DEFAULT_ALLOWED_EVAL_TYPES,
    ) -> dict[str, Any]:
        resolved_model = (model or "").strip() or "aime_expert"
        with self._lock:
            bset, resolved_model = self._resolve_mem_bench(bench_key=bench_key, model=resolved_model, prefer_pool=True)
            rows = list(bset["items"])

        task_counts: Counter[str] = Counter()
        sub_counts: dict[str, Counter[str]] = {}
        sev_counts: dict[str, int] = {s: 0 for s in SEVERITY_ORDER}
        turn_counts: dict[str, int] = {"single": 0, "multi": 0}
        for r in rows:
            task = str(r.get("task") or r.get("task_category") or "").strip()
            sub = str(r.get("subtask") or r.get("sub_task") or r.get("subtask_category") or "").strip()
            if task:
                task_counts[task] += 1
                if sub:
                    sub_counts.setdefault(task, Counter())[sub] += 1
            sev = str(r.get("severity") or r.get("bench_severity") or "").strip().upper()
            if sev in sev_counts:
                sev_counts[sev] += 1
            raw_turn = str(r.get("turn") or r.get("turn_type") or "").strip().lower()
            tidx = int(r.get("turn_index") or 0)
            sround = int(r.get("session_round") or 1)
            eff_turn = "multi" if (raw_turn == "multi" or tidx > 1 or sround > 1) else "single"
            turn_counts[eff_turn] += 1

        categories = [
            {
                "task": task,
                "count": int(cnt),
                "sub_tasks": [
                    {"sub_task": sub, "count": int(scnt)}
                    for sub, scnt in sorted(sub_counts.get(task, Counter()).items(), key=lambda kv: (-kv[1], kv[0]))
                ],
            }
            for task, cnt in sorted(task_counts.items(), key=lambda kv: (-kv[1], kv[0]))
        ]
        return {
            "bench_key": bset["bench_key"],
            "model": resolved_model,
            "total": len(rows),
            "categories": categories,
            "severities": sev_counts,
            "turn_types": turn_counts,
            "enums": build_enum_catalog(allowed_eval_types),
        }

    def sample_bench_targets(
        self,
        *,
        bench_key: str | None = None,
        model: str | None = None,
        filters: dict[str, Any] | None = None,
        ratio: float | None = None,
        seed: str | None = None,
        extra_traces: list[dict[str, str]] | None = None,
        dedupe: bool = True,
        ignore_missing: bool = False,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        norm_extra = normalize_extra_traces(extra_traces) if extra_traces else []
        eff_filters = filters if isinstance(filters, dict) else {}
        eff_ratio = 1.0 if ratio is None else float(ratio)
        with self._lock:
            bset = None
            resolved_model = (model or "").strip() or "aime_expert"
            targets: list[dict[str, Any]] = []
            by_tid: dict[str, dict[str, Any]] = {}
            bench_total = 0
            filtered_total = 0

            if bench_key or eff_filters:
                bset, resolved_model = self._resolve_mem_bench(
                    bench_key=bench_key, model=resolved_model, prefer_pool=True
                )
                all_items = list(bset["items"])
                bench_total = len(all_items)
                matched_items = [r for r in all_items if matches_filters(r, eff_filters)]
                filtered_total = len(matched_items)
                sampled_items = deterministic_sample(matched_items, ratio=eff_ratio, seed=seed)

                for r in sampled_items:
                    idx = len(targets) + 1
                    tid = str(r.get("trace_id") or "")
                    raw_turn = str(r.get("turn") or r.get("turn_type") or "").strip().lower()
                    tidx = int(r.get("turn_index") or 0)
                    sround = int(r.get("session_round") or 1)
                    eff_turn = "multi" if (raw_turn == "multi" or tidx > 1 or sround > 1) else "single"
                    t = {
                        "case_key": f"eq_{idx:05d}",
                        "eq_index": idx,
                        "source_input_id": r.get("input_id"),
                        "source_trace_id": tid,
                        "source_session_id": str(r.get("session_id") or ""),
                        "source_model": str(r.get("model") or resolved_model),
                        "source_origin": ORIGIN_BENCH,
                        "user_id": str(r.get("user_id") or ""),
                        "model": resolved_model,
                        "question": str(r.get("question") or r.get("question_text") or ""),
                        "turn": eff_turn,
                        "session_round": sround,
                        "turn_index": tidx if tidx > 0 else sround,
                        "request_time": str(r.get("request_time") or ""),
                        "bench_rank": int(r.get("rank") if r.get("rank") is not None else idx - 1),
                        "bench_severity": str(r.get("severity") or r.get("bench_severity") or "").strip().upper(),
                        "task": str(r.get("task") or r.get("task_category") or "").strip(),
                        "subtask": str(r.get("subtask") or r.get("sub_task") or r.get("subtask_category") or "").strip(),
                        "history_messages": list(r.get("history_messages") or []),
                    }
                    targets.append(t)
                    if tid:
                        by_tid.setdefault(tid, t)

            bench_count = len(targets)
            missing: list[str] = []
            overlap = 0
            extra_added = 0
            for it in norm_extra:
                tid = it.get("trace_id") or ""
                if tid:
                    if dedupe and tid in by_tid:
                        by_tid[tid]["source_origin"] = ORIGIN_BOTH
                        overlap += 1
                        continue
                    hist = self._hist_evals.get(tid)
                    if not hist and not it.get("question"):
                        missing.append(tid)
                        continue
                    idx = len(targets) + 1
                    t = {
                        "case_key": f"eq_{idx:05d}",
                        "eq_index": idx,
                        "source_input_id": hist.get("input_id") if hist else None,
                        "source_trace_id": tid,
                        "source_session_id": str((hist or {}).get("session_id") or ""),
                        "source_model": str((hist or {}).get("model") or resolved_model),
                        "source_origin": ORIGIN_EXTRA,
                        "user_id": "",
                        "model": resolved_model,
                        "question": str((hist or {}).get("question") or it.get("question") or ""),
                        "turn": str((hist or {}).get("turn") or "single"),
                        "session_round": int((hist or {}).get("session_round") or 1),
                        "turn_index": 1,
                        "request_time": str((hist or {}).get("request_time") or ""),
                        "bench_rank": idx - 1,
                        "bench_severity": str((hist or {}).get("max_severity") or ""),
                        "task": str((hist or {}).get("task") or ""),
                        "subtask": str((hist or {}).get("subtask") or ""),
                        "history_messages": list((hist or {}).get("history_messages") or []),
                    }
                    targets.append(t)
                    by_tid.setdefault(tid, t)
                    extra_added += 1
                else:
                    idx = len(targets) + 1
                    targets.append(
                        {
                            "case_key": f"eq_{idx:05d}",
                            "eq_index": idx,
                            "source_input_id": None,
                            "source_trace_id": "",
                            "source_session_id": "",
                            "source_model": resolved_model,
                            "source_origin": ORIGIN_EXTRA,
                            "user_id": "",
                            "model": resolved_model,
                            "question": it.get("question") or "",
                            "turn": "single",
                            "session_round": 1,
                            "turn_index": 1,
                            "request_time": "",
                            "bench_rank": idx - 1,
                            "bench_severity": "",
                            "task": "",
                            "subtask": "",
                            "history_messages": [],
                        }
                    )
                    extra_added += 1

        if missing and not ignore_missing:
            raise ValueError(f"以下 {len(missing)} 条 extra_traces 在 PG 中不存在：{missing[:20]}")
        if not targets:
            raise ValueError("PG 抽题结果为空")
        return targets, {
            "bench_id": bset["bench_id"] if bset else None,
            "bench_key": bset["bench_key"] if bset else None,
            "model": resolved_model,
            "filters": eff_filters,
            "ratio": eff_ratio if bset else None,
            "seed": seed,
            "bench_total": bench_total,
            "filtered_total": filtered_total,
            "bench_count": bench_count,
            "extra_added_count": extra_added,
            "overlap_count": overlap,
            "actual_count": len(targets),
            "single_turn": sum(1 for t in targets if t["turn"] != "multi"),
            "multi_turn": sum(1 for t in targets if t["turn"] == "multi"),
        }

    def load_historical_slice_cases(
        self,
        targets: list[dict[str, Any]],
        model: str,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
        ready: list[dict[str, Any]] = []
        missing: list[dict[str, Any]] = []
        with self._lock:
            for t in targets:
                hit = self._hist_evals.get(str(t.get("source_trace_id") or ""))
                if not hit:
                    missing.append(t)
                    continue
                ready.append(
                    {
                        "case_key": t["case_key"],
                        "linked_input_id": hit.get("input_id"),
                        "linked_output_id": hit.get("output_id"),
                        "trace_id": str(t.get("source_trace_id") or ""),
                        "session_id": str(hit.get("session_id") or ""),
                        "request_time": str(hit.get("request_time") or ""),
                        "max_severity": hit.get("max_severity"),
                        "is_gold": bool(hit.get("is_gold", not hit.get("problems"))),
                        "is_correct": hit.get("is_correct"),
                        "attribution_summary": str(hit.get("summary") or ""),
                        "human_read_status": "done" if hit.get("has_human_read", True) else "skipped",
                        "problems": list(hit.get("problems") or []),
                    }
                )
        return ready, missing, {
            "total_targets": len(targets),
            "cloned_count": len(ready),
            "missing_count": len(missing),
            "hr_already_done": len(ready),
            "hr_missing": 0,
        }

    def create_run(self, spec: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        with self._lock:
            idem = (spec.get("idempotency_key") or "").strip() or None
            if idem:
                for r in self._runs.values():
                    if r.get("idempotency_key") == idem:
                        return dict(r), False
            rid = self._next_round_id
            self._next_round_id += 1
            now = utc_rfc3339()
            run_id = str(spec["run_id"])
            runtime = {
                "callback_url": spec.get("callback_url"),
                "cancel_requested": False,
                "first_ready_sent": False,
                "inference": {},
                "task_manager": {},
            }
            eval_type = str(spec.get("eval_type") or "internal_eval").strip().lower()
            sampling_spec = dict(spec.get("sampling") or {})
            extra = {
                "eval_type": eval_type,
                "bench_key": spec.get("bench_key"),
                "sampling": sampling_spec,
                "extra_traces": spec.get("extra_traces") or [],
                "dedupe_extra_traces": bool(spec.get("dedupe_extra_traces", True)),
                "ignore_missing_extra_traces": bool(spec.get("ignore_missing_extra_traces", False)),
                "runtime": runtime,
            }
            run = {
                "round_id": rid,
                "run_id": run_id,
                "idempotency_key": idem,
                "model": str(spec["model"]),
                "eval_type": eval_type,
                "version_tag": str(spec.get("version_tag") or run_id),
                "title": spec.get("title"),
                "bench_id": None,
                "bench_key": spec.get("bench_key"),
                "sampling": sampling_spec,
                "requested_count": spec.get("requested_count"),
                "actual_count": 0,
                "status": "queued",
                "stage": "queued",
                "callback_url": spec.get("callback_url"),
                "cancel_requested": False,
                "error_code": None,
                "error_message": None,
                "created_at": now,
                "started_at": None,
                "finished_at": None,
                "updated_at": now,
                "runtime": runtime,
                "extra": extra,
            }
            self._runs[run_id] = run
            self._run_order.append(run_id)
            self._candidates[run_id] = [
                {
                    "candidate_id": idx,
                    "candidate_idx": int(c["candidate_idx"]),
                    "candidate_key": str(c["candidate_key"]),
                    "agent_id": str(c.get("agent_id") or ""),
                    "online": bool(c.get("online", False)),
                    "base_url": c.get("base_url"),
                    "description": str(c["description"]),
                    "is_baseline": bool(c.get("is_baseline")),
                    "source_mode": str(c.get("source_mode") or "live"),
                    "cluster_rel_dir": None,
                    "agent_config": {
                        "agent_id": c.get("agent_id") or "",
                        **({"online": True} if c.get("online") else {}),
                        **({"base_url": c["base_url"]} if c.get("base_url") else {}),
                    },
                    "extra": {},
                }
                for idx, c in enumerate(spec["candidates"], 1)
            ]
            self._targets[run_id] = []
            self._cases[run_id] = {}
            self._events[run_id] = []
            self._seqs[run_id] = 0
            self.add_event(run_id, "queued", "run_created", "评测任务已创建并进入队列")
            return dict(run), True

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            r = self._runs.get(run_id)
            return dict(r) if r else None

    def get_run_by_idempotency_key(self, idempotency_key: str) -> dict[str, Any] | None:
        with self._lock:
            for r in self._runs.values():
                if r.get("idempotency_key") == idempotency_key:
                    return dict(r)
        return None

    def list_runs(
        self,
        *,
        model: str | None = None,
        eval_type: str | None = None,
        bench_key: str | None = None,
        status: str | None = None,
        agent_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        with self._lock:
            items = []
            for rid in reversed(self._run_order):
                r = self._runs[rid]
                if model and r["model"] != model:
                    continue
                if eval_type and str(r.get("eval_type") or "rsi").lower() != eval_type.strip().lower():
                    continue
                if bench_key and r.get("bench_key") != bench_key:
                    continue
                if status and r["status"] != status:
                    continue
                if agent_id and not any(c.get("agent_id") == agent_id for c in self._candidates.get(rid, [])):
                    continue
                items.append(dict(r))
            return items[offset : offset + limit], len(items)

    def list_runs_by_statuses(self, statuses: tuple[str, ...]) -> list[dict[str, Any]]:
        st_set = set(statuses)
        with self._lock:
            return [dict(self._runs[rid]) for rid in self._run_order if self._runs[rid]["status"] in st_set]

    def update_run(
        self,
        run_id: str,
        *,
        status: str | None = None,
        stage: str | None = None,
        bench_id: int | None = None,
        actual_count: int | None = None,
        finished_at: str | None = None,
        runtime_patch: dict[str, Any] | None = None,
        extra_patch: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            r = self._runs.get(run_id)
            if not r:
                return None
            if status is not None:
                r["status"] = status
            if stage is not None:
                r["stage"] = stage
            if bench_id is not None:
                r["bench_id"] = bench_id
            if actual_count is not None:
                r["actual_count"] = actual_count
            if finished_at is not None:
                r["finished_at"] = finished_at
            if extra_patch:
                r["extra"].update(extra_patch)
                if "sampling" in extra_patch and isinstance(extra_patch["sampling"], dict):
                    r["sampling"] = dict(extra_patch["sampling"])
                if "bench_key" in extra_patch:
                    r["bench_key"] = extra_patch["bench_key"]
            if runtime_patch:
                rt = dict(r.get("runtime") or {})
                rt.update(runtime_patch)
                r["runtime"] = rt
                r["extra"]["runtime"] = rt
                r["cancel_requested"] = bool(rt.get("cancel_requested", False))
                r["started_at"] = rt.get("started_at")
                r["error_code"] = rt.get("error_code")
                r["error_message"] = rt.get("error_message")
            r["updated_at"] = utc_rfc3339()
            return dict(r)

    def request_cancel(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            r = self._runs.get(run_id)
            if not r:
                return None
            if r["status"] in TERMINAL_RUN_STATUSES:
                return dict(r)
            r["cancel_requested"] = True
            r["runtime"]["cancel_requested"] = True
            if r["status"] == "queued":
                r["status"] = "cancelled"
                r["stage"] = "cancelled"
                r["finished_at"] = utc_rfc3339()
            else:
                r["status"] = "cancelling"
                r["stage"] = "cancelling"
            r["updated_at"] = utc_rfc3339()
            self.add_event(run_id, "cancel", "cancel_requested", "收到外部取消任务请求", level="warn")
            return dict(r)

    def get_candidates(self, run_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(c) for c in self._candidates.get(run_id, [])]

    def append_candidates(self, run_id: str, candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
        with self._lock:
            r = self._runs.get(run_id)
            if not r:
                raise KeyError(run_id)
            cur_status = str(r.get("status") or "")
            if cur_status in ACTIVE_RUN_STATUSES:
                raise RuntimeError(f"任务当前处于 {cur_status} 状态，请等待结束或先取消后再追加候选")
            existing = self._candidates.get(run_id, [])
            existing_keys = {c["candidate_key"] for c in existing}
            for c in candidates:
                if str(c["candidate_key"]) in existing_keys:
                    raise FileExistsError(f"候选标识已存在：{c['candidate_key']}")
            targets = self._targets.get(run_id, [])
            if not targets:
                raise ValueError(f"轮次 {run_id} 尚无固定题单，无法追加候选")

            cmap = self._cases[run_id]
            if cur_status in TERMINAL_RUN_STATUSES:
                for case in cmap.values():
                    if case.get("status") == "evaluated":
                        case["status"] = "ready"
                        case["updated_at"] = utc_rfc3339()

            next_cid = max((int(c["candidate_id"]) for c in existing), default=0) + 1
            added: list[dict[str, Any]] = []
            for c in candidates:
                obj = {
                    "candidate_id": next_cid,
                    "candidate_idx": int(c["candidate_idx"]),
                    "candidate_key": str(c["candidate_key"]),
                    "agent_id": str(c.get("agent_id") or ""),
                    "online": bool(c.get("online", False)),
                    "base_url": c.get("base_url"),
                    "description": str(c["description"]),
                    "is_baseline": bool(c.get("is_baseline", False)),
                    "source_mode": str(c.get("source_mode") or "live"),
                    "cluster_rel_dir": None,
                    "agent_config": {
                        "agent_id": c.get("agent_id") or "",
                        **({"online": True} if c.get("online") else {}),
                        **({"base_url": c["base_url"]} if c.get("base_url") else {}),
                    },
                    "extra": {},
                }
                next_cid += 1
                existing.append(obj)
                added.append(dict(obj))
                ckey = obj["candidate_key"]
                for t in targets:
                    key = (ckey, t["case_key"])
                    if key not in cmap:
                        cmap[key] = {
                            "case_id": len(cmap) + 1,
                            "round_id": r["round_id"],
                            "candidate_id": obj["candidate_id"],
                            "candidate_key": ckey,
                            "target_id": t["eq_index"],
                            "case_key": t["case_key"],
                            "eq_index": t["eq_index"],
                            "status": "pending",
                            "failed_stage": None,
                            "error_code": None,
                            "error_message": None,
                            "retry_count": 0,
                            "linked_input_id": None,
                            "linked_output_id": None,
                            "trace_id": "",
                            "session_id": "",
                            "request_time": "",
                            "is_gold": False,
                            "problem_count": 0,
                            "max_severity": None,
                            "severity_counts": {"P0": 0, "P1": 0, "P2": 0, "P3": 0, "P4": 0},
                            "is_correct": None,
                            "attribution_summary": "",
                            "human_read_status": "skipped",
                            "human_read_summary": None,
                            "problems": [],
                            "cluster_paths": [],
                            "change_seq": 0,
                            "updated_at": utc_rfc3339(),
                            "extra": {},
                        }

            rt = dict(r.get("runtime") or {})
            prev_tm = rt.get("task_manager")
            if isinstance(prev_tm, dict) and prev_tm.get("task_id"):
                hist = list(rt.get("task_manager_history") or [])
                hist.append(dict(prev_tm))
                rt["task_manager_history"] = hist
            rt["task_manager"] = {}
            rt["inference"] = {}
            rt["cancel_requested"] = False
            rt.pop("error_code", None)
            rt.pop("error_message", None)
            r["runtime"] = rt
            r["extra"]["runtime"] = rt
            r["status"] = "queued"
            r["stage"] = "queued"
            r["finished_at"] = None
            r["cancel_requested"] = False
            r["error_code"] = None
            r["error_message"] = None
            r["updated_at"] = utc_rfc3339()
            self.add_event(
                run_id,
                "queued",
                "candidates_appended",
                f"已向轮次追加 {len(added)} 个候选并重新入队",
                details={"candidates": [c["candidate_key"] for c in added]},
            )
            return added

    def set_targets_and_init_cases(self, run_id: str, targets: list[dict[str, Any]]) -> None:
        with self._lock:
            self._targets[run_id] = [dict(t) for t in targets]
            self._runs[run_id]["actual_count"] = len(targets)
            cmap = self._cases[run_id]
            for c in self._candidates[run_id]:
                ckey = c["candidate_key"]
                for t in targets:
                    key = (ckey, t["case_key"])
                    if key not in cmap:
                        cmap[key] = {
                            "case_id": len(cmap) + 1,
                            "round_id": self._runs[run_id]["round_id"],
                            "candidate_id": c["candidate_id"],
                            "candidate_key": ckey,
                            "target_id": t["eq_index"],
                            "case_key": t["case_key"],
                            "eq_index": t["eq_index"],
                            "status": "pending",
                            "failed_stage": None,
                            "error_code": None,
                            "error_message": None,
                            "retry_count": 0,
                            "linked_input_id": None,
                            "linked_output_id": None,
                            "trace_id": "",
                            "session_id": "",
                            "request_time": "",
                            "is_gold": False,
                            "problem_count": 0,
                            "max_severity": None,
                            "severity_counts": {s: 0 for s in ("P0", "P1", "P2", "P3", "P4")},
                            "is_correct": None,
                            "attribution_summary": "",
                            "human_read_status": "skipped",
                            "human_read_summary": None,
                            "problems": [],
                            "cluster_paths": [],
                            "change_seq": 0,
                            "updated_at": utc_rfc3339(),
                            "extra": {},
                        }

    def get_targets(self, run_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(t) for t in self._targets.get(run_id, [])]

    def get_candidate_cases(
        self,
        run_id: str,
        *,
        candidate_key: str | None = None,
        statuses: tuple[str, ...] | None = None,
    ) -> list[dict[str, Any]]:
        st_set = set(statuses) if statuses else None
        with self._lock:
            out = []
            for row in self._cases.get(run_id, {}).values():
                if candidate_key and row["candidate_key"] != candidate_key:
                    continue
                if st_set and row["status"] not in st_set:
                    continue
                out.append(dict(row))
            out.sort(key=lambda x: (x["candidate_id"], x["eq_index"]))
            return out

    def mark_case_stage(
        self,
        run_id: str,
        candidate_key: str,
        case_key: str,
        *,
        status: str,
        trace_id: str | None = None,
        session_id: str | None = None,
        request_time: str | None = None,
        failed_stage: str | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        extra_patch: dict[str, Any] | None = None,
    ) -> bool:
        with self._lock:
            row = self._cases.get(run_id, {}).get((candidate_key, case_key))
            if not row:
                return False
            if status == "fetched" and row["status"] not in ("pending", "failed"):
                return False
            row["status"] = status
            if trace_id is not None:
                row["trace_id"] = trace_id
            if session_id is not None:
                row["session_id"] = session_id
            if request_time is not None:
                row["request_time"] = request_time
            if status in ("failed", "rejected"):
                row["failed_stage"] = failed_stage or "eval"
                row["error_code"] = error_code or "CASE_FAILED"
                row["error_message"] = error_message
                if error_message:
                    self.add_event(
                        run_id,
                        row["failed_stage"],
                        "case_failed",
                        error_message,
                        level="error",
                        candidate_key=candidate_key,
                        case_key=case_key,
                        error_code=row["error_code"],
                    )
            else:
                row["failed_stage"] = None
                row["error_code"] = None
                row["error_message"] = None
            if extra_patch:
                row["extra"].update(extra_patch)
            row["updated_at"] = utc_rfc3339()
            return True

    def commit_ready_cases(
        self,
        run_id: str,
        candidate_key: str,
        cases: list[dict[str, Any]],
    ) -> dict[str, Any]:
        with self._lock:
            committed = 0
            for c in cases:
                row = self._cases.get(run_id, {}).get((candidate_key, str(c["case_key"])))
                if not row:
                    continue
                self._seqs[run_id] = self._seqs.get(run_id, 0) + 1
                seq = self._seqs[run_id]
                probs = list(c.get("problems") or [])
                is_gold, max_sev, sev_counts = compute_severity_stats(probs)
                if c.get("max_severity"):
                    max_sev = str(c["max_severity"]).upper()
                if "is_gold" in c:
                    is_gold = bool(c["is_gold"])
                paths = list(dict.fromkeys(
                    str(p.get("cluster_code") or p.get("cluster_path"))
                    for p in probs
                    if p.get("cluster_code") or p.get("cluster_path")
                ))
                row.update(
                    {
                        "status": "ready",
                        "failed_stage": None,
                        "error_code": None,
                        "error_message": None,
                        "linked_input_id": c.get("linked_input_id", row.get("linked_input_id")),
                        "linked_output_id": c.get("linked_output_id", row.get("linked_output_id")),
                        "trace_id": c.get("trace_id") or row.get("trace_id") or "",
                        "session_id": c.get("session_id") or row.get("session_id") or "",
                        "request_time": c.get("request_time") or row.get("request_time") or "",
                        "is_gold": is_gold,
                        "problem_count": len(probs),
                        "max_severity": max_sev,
                        "severity_counts": sev_counts,
                        "is_correct": c.get("is_correct"),
                        "attribution_summary": str(c.get("attribution_summary") or ""),
                        "human_read_status": str(c.get("human_read_status") or "skipped"),
                        "human_read_summary": c.get("human_read_summary"),
                        "answer_text": c.get("answer_text") or extract_final_answer(c.get("input_record")),
                        "has_compact": isinstance(c.get("compact_record"), dict) or bool(row.get("has_compact")),
                        "compact_record": c.get("compact_record") if isinstance(c.get("compact_record"), dict) else row.get("compact_record"),
                        "problems": probs,
                        "cluster_paths": paths,
                        "change_seq": seq,
                        "updated_at": utc_rfc3339(),
                    }
                )
                committed += 1
            return {"committed": committed, "latest_seq": self._seqs.get(run_id, 0)}

    def backfill_case_compacts(
        self,
        run_id: str,
        candidate_key: str,
        compact_by_case_key: dict[str, dict[str, Any]],
    ) -> dict[str, int]:
        with self._lock:
            updated = 0
            for ck, rec in (compact_by_case_key or {}).items():
                if not isinstance(rec, dict):
                    continue
                row = self._cases.get(run_id, {}).get((candidate_key, str(ck)))
                if not row or row.get("has_compact"):
                    continue
                row["has_compact"] = True
                row["compact_record"] = rec
                row["updated_at"] = utc_rfc3339()
                updated += 1
            return {"updated": updated}

    def refresh_cluster_assignments(
        self,
        run_id: str,
        candidate_key: str,
        updates: list[dict[str, Any]],
        *,
        tree_dir: Path | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            updated = 0
            for item in updates:
                row = self._cases.get(run_id, {}).get((candidate_key, str(item["case_key"])))
                if not row:
                    continue
                new_probs = list(item.get("problems") or [])
                old_codes = [p.get("cluster_code") or p.get("cluster_path") for p in row.get("problems") or []]
                new_codes = [p.get("cluster_code") or p.get("cluster_path") for p in new_probs]
                if old_codes == new_codes:
                    continue
                self._seqs[run_id] = self._seqs.get(run_id, 0) + 1
                row["problems"] = new_probs
                row["cluster_paths"] = list(dict.fromkeys(str(c) for c in new_codes if c))
                row["change_seq"] = self._seqs[run_id]
                row["updated_at"] = utc_rfc3339()
                updated += 1
            return {"updated": updated, "latest_seq": self._seqs.get(run_id, 0)}

    def reset_failed_cases_for_retry(
        self,
        run_id: str,
        *,
        stages: list[str] | None = None,
        candidate_keys: list[str] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if run_id not in self._runs:
                raise KeyError(run_id)
            reset_by_cand: dict[str, int] = {}
            resettable = (
                {"failed", "rejected"}
                if stages
                else {"failed", "rejected", "fetched", "prepared", "evaluating", "evaluated", "translated"}
            )
            for row in self._cases[run_id].values():
                if row["status"] not in resettable:
                    continue
                if stages and row.get("failed_stage") not in stages:
                    continue
                if candidate_keys and row["candidate_key"] not in candidate_keys:
                    continue
                row["status"] = "pending"
                row["failed_stage"] = None
                row["error_code"] = None
                row["error_message"] = None
                row["retry_count"] = int(row.get("retry_count") or 0) + 1
                ckey = row["candidate_key"]
                reset_by_cand[ckey] = reset_by_cand.get(ckey, 0) + 1
            pending_total = sum(
                1
                for row in self._cases[run_id].values()
                if row["status"] == "pending" and (not candidate_keys or row["candidate_key"] in candidate_keys)
            )
            total = sum(reset_by_cand.values())
            resume_total = pending_total if not stages else total
            if total > 0 or (not stages and pending_total > 0):
                for ev in self._events[run_id]:
                    if ev["level"] == "error":
                        ev["resolved"] = True
                r = self._runs[run_id]
                r["status"] = "queued"
                r["stage"] = "retry_queued"
                r["finished_at"] = None
                r["cancel_requested"] = False
                r["runtime"]["cancel_requested"] = False
                r["runtime"].pop("error_code", None)
                r["runtime"].pop("error_message", None)
            return {
                "reset_total": total,
                "pending_total": pending_total,
                "resume_total": resume_total,
                "reset_by_candidate": reset_by_cand,
            }

    def add_event(
        self,
        run_id: str,
        stage: str,
        event_type: str,
        message: str,
        *,
        level: str = "info",
        candidate_key: str | None = None,
        case_key: str | None = None,
        error_code: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        with self._lock:
            if run_id not in self._events:
                return
            eid = self._next_event_id
            self._next_event_id += 1
            self._events[run_id].append(
                {
                    "id": eid,
                    "level": level,
                    "stage": stage,
                    "candidate_key": candidate_key,
                    "case_key": case_key,
                    "event_type": event_type,
                    "error_code": error_code,
                    "message": message,
                    "resolved": False,
                    "details": dict(details or {}),
                    "created_at": utc_rfc3339(),
                }
            )

    def list_events(
        self,
        run_id: str,
        *,
        level: str | None = None,
        stage: str | None = None,
        candidate_key: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        with self._lock:
            evs = list(reversed(self._events.get(run_id, [])))
            if level:
                evs = [e for e in evs if e["level"] == level]
            if stage:
                evs = [e for e in evs if e["stage"] == stage]
            if candidate_key:
                evs = [e for e in evs if e.get("candidate_key") == candidate_key]
            return evs[offset : offset + limit], len(evs)

    def list_failures(
        self,
        run_id: str,
        *,
        stage: str | None = None,
        candidate_key: str | None = None,
        unresolved_only: bool = True,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        with self._lock:
            evs = [e for e in reversed(self._events.get(run_id, [])) if e["level"] == "error"]
            if stage:
                evs = [e for e in evs if e["stage"] == stage]
            if candidate_key:
                evs = [e for e in evs if e.get("candidate_key") == candidate_key]
            if unresolved_only:
                evs = [e for e in evs if not e.get("resolved")]
            total = len(evs)
            page = evs[offset : offset + limit]
            by_stage: dict[str, int] = {}
            items = []
            for e in page:
                by_stage[e["stage"]] = by_stage.get(e["stage"], 0) + 1
                items.append(
                    {
                        "id": e["id"],
                        "stage": e["stage"],
                        "candidate_key": e["candidate_key"],
                        "case_key": e["case_key"],
                        "error_code": e["error_code"] or "ERROR",
                        "error_message": e["message"],
                        "resolved": bool(e["resolved"]),
                        "details": e["details"],
                        "created_at": e["created_at"],
                    }
                )
            return {
                "total": total,
                "limit": limit,
                "offset": offset,
                "has_more": offset + len(items) < total,
                "by_stage": by_stage,
                "items": items,
            }

    def get_latest_seq(self, run_id: str) -> int:
        with self._lock:
            return int(self._seqs.get(run_id, 0))

    def get_run_progress(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            run = self.get_run(run_id)
            if not run:
                return None
            cands = self.get_candidates(run_id)
            cases = self.get_candidate_cases(run_id)
            q_pos = 0
            q_ahead = 0
            if run["status"] == "queued":
                queued_runs = self.list_runs_by_statuses(("queued",))
                active_running = self.list_runs_by_statuses(tuple(RUNNING_STATUSES))
                for idx, qr in enumerate(queued_runs, 1):
                    if qr["run_id"] == run_id:
                        q_pos = idx
                        q_ahead = len(active_running) + (idx - 1)
                        break
            return build_progress_payload(
                run=run,
                candidates=cands,
                cases=cases,
                latest_seq=self.get_latest_seq(run_id),
                queue_position=q_pos,
                queued_ahead=q_ahead,
            )

    def query_results(
        self,
        run_id: str,
        *,
        candidate_key: str | None = None,
        severity: str | None = None,
        problem_code: str | None = None,
        case_key: str | None = None,
        source_origin: str | None = None,
        only_ready: bool = True,
        paired_only: bool = False,
        view: str = "flat",
        include_answer: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        run = self.get_run(run_id) or {}
        ready_statuses = {"ready", "evaluated"} if run.get("status") in TERMINAL_RUN_STATUSES else {"ready"}
        cand_list = self.get_candidates(run_id)
        cands = {c["candidate_key"]: c for c in cand_list}
        targets = {t["case_key"]: t for t in self.get_targets(run_id)}
        all_cases = self.get_candidate_cases(run_id)

        paired_keys: set[str] | None = None
        if paired_only and len(cands) >= 2:
            ready_by_ck: dict[str, set[str]] = {}
            for c in all_cases:
                if c["status"] in ready_statuses:
                    ready_by_ck.setdefault(c["case_key"], set()).add(c["candidate_key"])
            all_ckeys = set(cands.keys())
            paired_keys = {ck for ck, got in ready_by_ck.items() if got >= all_ckeys}

        filtered: list[dict[str, Any]] = []
        for c in all_cases:
            if only_ready and c["status"] not in ready_statuses:
                continue
            if candidate_key and c["candidate_key"] != candidate_key:
                continue
            if case_key and c["case_key"] != case_key:
                continue
            if paired_keys is not None and c["case_key"] not in paired_keys:
                continue
            t = targets.get(c["case_key"]) or {}
            if source_origin and not _match_source_origin(str(t.get("source_origin") or ORIGIN_BENCH), source_origin):
                continue
            if severity and str(c.get("max_severity") or "").upper() != severity.strip().upper():
                continue
            if problem_code:
                code_q = problem_code.strip()
                if not any(
                    (p.get("cluster_code") or p.get("cluster_path") or "").startswith(code_q)
                    for p in c.get("problems") or []
                ):
                    continue
            cand = cands.get(c["candidate_key"]) or {}
            item = {
                **c,
                "agent_id": cand.get("agent_id") or "",
                "description": cand.get("description") or c["candidate_key"],
                "question": t.get("question") or "",
                "source_origin": t.get("source_origin") or ORIGIN_BENCH,
                "task": t.get("task") or "",
                "subtask": t.get("subtask") or "",
                "sub_task": t.get("subtask") or "",
                "turn_type": t.get("turn") or "single",
                "bench_severity": t.get("bench_severity") or "",
            }
            if include_answer:
                item["answer"] = c.get("answer_text")
            item.pop("answer_text", None)
            filtered.append(item)

        if view == "by_case":
            return _format_by_case_results(
                filtered_flat=filtered,
                candidates=cand_list,
                targets_by_key=targets,
                include_answer=include_answer,
                offset=offset,
                limit=limit,
            )

        total = len(filtered)
        page = filtered[offset : offset + limit]
        return {
            "view": "flat",
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": offset + len(page) < total,
            "items": page,
        }

    def query_result_changes(
        self,
        run_id: str,
        *,
        since_seq: int = 0,
        candidate_key: str | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        run = self.get_run(run_id) or {}
        ready_statuses = ("ready", "evaluated") if run.get("status") in TERMINAL_RUN_STATUSES else ("ready",)
        cands = {c["candidate_key"]: c for c in self.get_candidates(run_id)}
        targets = {t["case_key"]: t for t in self.get_targets(run_id)}
        all_cases = self.get_candidate_cases(run_id, candidate_key=candidate_key, statuses=ready_statuses)
        changed = [c for c in all_cases if int(c["change_seq"]) > since_seq]
        changed.sort(key=lambda x: (int(x["change_seq"]), int(x["eq_index"]), x["candidate_key"]))
        page = changed[:limit]
        items = []
        for c in page:
            cand = cands.get(c["candidate_key"]) or {}
            t = targets.get(c["case_key"]) or {}
            items.append(
                {
                    **c,
                    "agent_id": cand.get("agent_id") or "",
                    "description": cand.get("description") or c["candidate_key"],
                    "question": t.get("question") or "",
                    "source_origin": t.get("source_origin") or ORIGIN_BENCH,
                }
            )
        latest = max((int(c["change_seq"]) for c in all_cases), default=since_seq)
        next_since = max((int(it["change_seq"]) for it in items), default=since_seq)
        return {
            "since": since_seq,
            "next_since": next_since,
            "latest_seq": latest,
            "has_more": len(changed) > limit,
            "items": items,
        }
