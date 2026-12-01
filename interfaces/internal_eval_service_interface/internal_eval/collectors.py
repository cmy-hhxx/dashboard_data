"""Inference trace collectors for 1..N live candidates.

Production uses `TaskManagerCollectorAdapter` (server-side route table -> single
parallel TaskManager job -> `<drop_root>/<round_key>/<task_id>/<candidate_key>.jsonl`
streaming tailer + 15-min auto recovery).
Tests use `MockCollectorAdapter`.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .config import ServiceConfig
from .engines import extract_case_key
from .task_manager import (
    TaskManagerClient,
    TaskManagerError,
    _looks_like_recall_error,
    build_task_spec_for_candidates,
    build_testset_cases,
    format_abtest_task_name,
    judge_record_to_eval_trace,
    normalize_task_manager_base_url,
)
from .timeutil import utc_rfc3339

LogEventFn = Callable[[str, str, str, str, dict[str, Any] | None], None]
IngestFn = Callable[[str, list[dict[str, Any]]], None]
DoneFn = Callable[[str, str, dict[str, Any]], None]
ProgressFn = Callable[[dict[str, Any]], None]


class TraceCollectorAdapter:
    """Base interface for dispatching 1..N live candidates and streaming returned traces."""

    def __init__(self, cfg: ServiceConfig):
        self.cfg = cfg

    def dispatch(
        self,
        *,
        run: dict[str, Any],
        live_candidates: list[dict[str, Any]],
        targets: list[dict[str, Any]],
        already_ingested: dict[str, set[str]],
        on_traces: IngestFn,
        on_candidate_done: DoneFn,
        on_inference_progress: ProgressFn,
        save_tm_state: Callable[[dict[str, Any]], None],
        cancel_check: Callable[[], bool],
        log_event: LogEventFn | None = None,
    ) -> dict[str, Any]:
        raise NotImplementedError

    def cancel(self, run: dict[str, Any]) -> None:
        return None


class TaskManagerCollectorAdapter(TraceCollectorAdapter):
    """Production collector driving TaskManager and tailing `<drop_root>/<round_key>/<task_id>/<candidate_key>.jsonl`."""

    def __init__(self, cfg: ServiceConfig, *, client_factory: Callable[[ServiceConfig], TaskManagerClient] | None = None):
        super().__init__(cfg)
        self._client_factory = client_factory
        self._lock = threading.Lock()
        self._pollers: dict[str, threading.Thread] = {}

    def _make_client(self) -> TaskManagerClient:
        if self._client_factory is not None:
            return self._client_factory(self.cfg)
        base_url = normalize_task_manager_base_url(self.cfg.task_manager_base_url)
        if not base_url:
            raise RuntimeError("未配置 INTERNAL_EVAL_TASK_MANAGER_BASE_URL")
        return TaskManagerClient(base_url, user_id=self.cfg.task_manager_user_id)

    def _resolve_drop_dir(self, run_id: str, task_id: str, existing_state: dict[str, Any] | None = None) -> Path:
        if existing_state and existing_state.get("task_drop_dir"):
            return Path(str(existing_state["task_drop_dir"])).expanduser()
        return self.cfg.task_manager_drop_root / run_id / task_id

    @staticmethod
    def _is_eval_ready_record(rec: dict[str, Any], *, allow_incomplete: bool = False) -> bool:
        if rec.get("lf_ok") is False:
            return False
        if not allow_incomplete:
            meta = rec.get("meta")
            if isinstance(meta, dict):
                if meta.get("has_final_answer") is False or meta.get("litefuse_complete") is False:
                    return False
        msgs = rec.get("messages")
        if isinstance(msgs, list) and len(msgs) > 0:
            return True
        traces = rec.get("traces")
        if isinstance(traces, list) and len(traces) > 0:
            return any(
                isinstance(tr, dict) and isinstance(tr.get("messages"), list) and len(tr["messages"]) > 0
                for tr in traces
            )
        return False

    @staticmethod
    def _normalize_dropped_trace(
        rec: dict[str, Any],
        *,
        run: dict[str, Any],
        candidate: dict[str, Any],
        step_key: str,
        task_id: str,
        fallback_case_key: str,
        fallback_question: str,
        is_multi_turn: bool = False,
    ) -> dict[str, Any]:
        ckey = candidate["candidate_key"]
        if isinstance(rec.get("messages"), list) or isinstance(rec.get("traces"), list):
            out = dict(rec)
            canonical_case_id = f"{run['run_id']}_{ckey}_{fallback_case_key}"
            out["case_key"] = fallback_case_key
            out["case_id"] = canonical_case_id
            meta = dict(out.get("meta")) if isinstance(out.get("meta"), dict) else {}
            meta["case_key"] = fallback_case_key
            meta["case_id"] = canonical_case_id
            meta.setdefault("task_manager_task_id", task_id)
            meta.setdefault("task_manager_step_key", step_key)
            if fallback_question:
                meta.setdefault("question", fallback_question)
                meta.setdefault("question_text", fallback_question)
            # Legacy fallback: older ab_build output only emitted Turn 1 as the sole `user_question`
            # while `final_answer` belonged to Turn N. Only align when there is strictly 1 user_question
            # at index 0; newer ab_build emits all N `user_question`s chronologically and must stay intact.
            fq = (fallback_question or "").strip()
            if is_multi_turn and fq:
                def _align_single_uq(msg_list: Any) -> list[Any] | None:
                    if not isinstance(msg_list, list) or not msg_list:
                        return None
                    uq_indices = [
                        idx
                        for idx, m in enumerate(msg_list)
                        if isinstance(m, dict) and (m.get("type") == "user_question" or m.get("role") == "user")
                    ]
                    if len(uq_indices) != 1 or uq_indices[0] != 0:
                        return None
                    first = msg_list[0]
                    orig = str(first.get("content") or "").strip()
                    if orig and fq not in orig:
                        updated = [dict(first, content=fq), *msg_list[1:]]
                        meta.setdefault("original_dropped_user_question", orig[:300])
                        return updated
                    return None

                if isinstance(out.get("traces"), list) and out["traces"] and isinstance(out["traces"][0], dict):
                    tr0 = dict(out["traces"][0])
                    aligned = _align_single_uq(tr0.get("messages"))
                    if aligned is not None:
                        tr0["messages"] = aligned
                        out["traces"] = [tr0, *out["traces"][1:]]
                elif isinstance(out.get("messages"), list):
                    aligned = _align_single_uq(out.get("messages"))
                    if aligned is not None:
                        out["messages"] = aligned
            out["meta"] = meta
            return out
        return judge_record_to_eval_trace(
            rec,
            run_id=run["run_id"],
            candidate_key=ckey,
            version=run.get("version_tag") or run["run_id"],
            agent_label=candidate.get("description") or ckey,
            step_key=step_key,
            task_id=task_id,
            fallback_case_key=fallback_case_key,
            fallback_question=fallback_question,
        )

    @staticmethod
    def _emit_log(
        log_event: LogEventFn | None,
        stage: str,
        event_type: str,
        message: str,
        level: str = "info",
        details: dict[str, Any] | None = None,
    ) -> None:
        if log_event:
            try:
                log_event(stage, event_type, message, level, details)
            except Exception:
                pass

    def _trigger_recovery(
        self,
        client: TaskManagerClient,
        task_id: str,
        *,
        log_event: LogEventFn | None = None,
    ) -> dict[str, Any]:
        actions: list[str] = []
        info = client.get_task(task_id)
        partial_cnt = int(info.get("partial_count") or 0)
        failed_cnt = int(info.get("failed_count") or 0)
        status = str(info.get("status") or "").lower()

        if partial_cnt > 0 or failed_cnt > 0:
            problem_items: list[dict[str, Any]] = []
            if partial_cnt > 0:
                problem_items.extend(client.iter_all_items(task_id, status="partial"))
            if failed_cnt > 0:
                problem_items.extend(client.iter_all_items(task_id, status="failed"))
            if any(_looks_like_recall_error(str(it.get("error") or "")) for it in problem_items):
                try:
                    rr = client.retry_recall(task_id, max_wait_sec=self.cfg.task_manager_retry_recall_wait_sec)
                    actions.append(f"retry-recall(fixed={rr.get('items_fixed', 0)})")
                    self._emit_log(
                        log_event,
                        "waiting_inference",
                        "task_manager_retry_recall",
                        f"TaskManager {task_id} 日志补抓完成：修复 {rr.get('items_fixed', 0)} 条",
                        details=rr,
                    )
                    info = client.get_task(task_id)
                    partial_cnt = int(info.get("partial_count") or 0)
                    failed_cnt = int(info.get("failed_count") or 0)
                    status = str(info.get("status") or "").lower()
                except TaskManagerError as exc:
                    self._emit_log(
                        log_event,
                        "waiting_inference",
                        "task_manager_retry_recall_warn",
                        f"TaskManager 日志补抓异常：{exc}",
                        level="warn",
                    )

            need_start = False
            if partial_cnt > 0:
                fm = client.fill_missing(task_id)
                actions.append(f"fill_missing(count={fm.get('fill_count', 0)})")
                if int(fm.get("fill_count") or 0) > 0:
                    need_start = True
            if failed_cnt > 0:
                rf = client.reset_failed(task_id)
                actions.append(f"reset_failed(count={rf.get('reset_count', 0)})")
                if int(rf.get("reset_count") or 0) > 0:
                    need_start = True
            if need_start and status != "running":
                try:
                    client.start_task(task_id)
                    actions.append("start")
                except TaskManagerError as exc:
                    if exc.http_status == 400 and "running" in str(exc).lower():
                        actions.append("already_running")
                    else:
                        raise
        elif status in ("created", "paused"):
            try:
                client.start_task(task_id)
                actions.append("start")
            except TaskManagerError as exc:
                if exc.http_status == 400 and "running" in str(exc).lower():
                    actions.append("already_running")
                else:
                    raise
        return {"task_id": task_id, "actions": actions}

    def dispatch(
        self,
        *,
        run: dict[str, Any],
        live_candidates: list[dict[str, Any]],
        targets: list[dict[str, Any]],
        already_ingested: dict[str, set[str]],
        on_traces: IngestFn,
        on_candidate_done: DoneFn,
        on_inference_progress: ProgressFn,
        save_tm_state: Callable[[dict[str, Any]], None],
        cancel_check: Callable[[], bool],
        log_event: LogEventFn | None = None,
    ) -> dict[str, Any]:
        run_id = run["run_id"]
        client = self._make_client()
        runtime = run.get("runtime") if isinstance(run.get("runtime"), dict) else {}
        existing_state = runtime.get("task_manager") if isinstance(runtime.get("task_manager"), dict) else {}

        live_keys = [c["candidate_key"] for c in live_candidates]
        cand_by_key = {c["candidate_key"]: c for c in live_candidates}

        # Reuse existing TaskManager task on restart / retry-failed
        if (
            existing_state.get("task_id")
            and all(k in (existing_state.get("cand_to_step_key") or {}) for k in live_keys)
        ):
            task_id = str(existing_state["task_id"])
            cand_to_step_key = {k: str(existing_state["cand_to_step_key"][k]) for k in live_keys}
            task_drop_dir = self._resolve_drop_dir(run_id, task_id, existing_state)
            task_drop_dir.mkdir(parents=True, exist_ok=True)
            rec = self._trigger_recovery(client, task_id, log_event=log_event)
            self._emit_log(
                log_event,
                "dispatching",
                "task_manager_reused",
                f"断点复用 TaskManager 任务 {task_id}：{rec['actions']}",
                details=rec,
            )
            state = dict(existing_state)
        else:
            is_online_batch = bool(live_candidates) and all(bool(c.get("online")) for c in live_candidates)
            route_cfg = self.cfg.resolve_tm_route(run["model"], online=is_online_batch)
            cases = build_testset_cases(run_id, targets, max_history_turns=self.cfg.task_manager_max_history_turns)
            ts_desc = f"internal_eval run={run_id} model={run['model']} count={len(cases)} cands={','.join(live_keys)}"
            try:
                ts_res = client.create_testset_chunked(
                    name=run_id,
                    cases=cases,
                    description=ts_desc,
                    batch_size=self.cfg.task_manager_batch_size,
                )
            except TaskManagerError as exc:
                if exc.http_status == 400 and ("已存在" in str(exc) or "exist" in str(exc).lower()):
                    stamp = datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d%H%M%S")
                    ts_res = client.create_testset_chunked(
                        name=f"{run_id}_{stamp}",
                        cases=cases,
                        description=ts_desc,
                        batch_size=self.cfg.task_manager_batch_size,
                    )
                else:
                    raise
            testset_id = ts_res["testset_id"]

            pipeline, cand_to_step_key, tpl_defaults = build_task_spec_for_candidates(
                run=run,
                live_candidates=live_candidates,
                route_cfg=route_cfg,
                client=client,
            )
            concurrency = int(
                route_cfg.get("concurrency_limit")
                or tpl_defaults.get("concurrency_limit")
                or self.cfg.task_manager_concurrency
            )
            concurrency_schedule = (
                route_cfg.get("concurrency_schedule")
                if isinstance(route_cfg.get("concurrency_schedule"), dict)
                else tpl_defaults.get("concurrency_schedule")
            )
            task_name = format_abtest_task_name(template_task_name=str(tpl_defaults.get("template_task_name") or ""))
            task_res = client.create_task(
                task_name=task_name,
                testset_selections=[{"testset_id": testset_id, "limit": None}],
                pipeline=pipeline,
                concurrency_limit=concurrency,
                description=ts_desc,
                concurrency_schedule=concurrency_schedule,
            )
            task_id = str(task_res.get("task_id") or "").strip()
            if not task_id:
                raise RuntimeError(f"TaskManager 创建任务未返回 task_id: {task_res}")

            client.start_task(task_id)
            task_drop_dir = self._resolve_drop_dir(run_id, task_id)
            task_drop_dir.mkdir(parents=True, exist_ok=True)
            state = {
                "task_id": task_id,
                "task_name": task_name,
                "testset_id": testset_id,
                "task_drop_dir": str(task_drop_dir),
                "judge_source": self.cfg.task_manager_judge_source,
                "cand_to_step_key": cand_to_step_key,
                "concurrency_limit": concurrency,
                "created_at": utc_rfc3339(),
            }
            save_tm_state(state)
            self._emit_log(
                log_event,
                "dispatching",
                "task_manager_started",
                f"已下发 TaskManager 并行任务 {task_id}（{task_name}），落盘目录 {task_drop_dir}",
                details=state,
            )

        on_inference_progress(
            {
                "tm_task_id": state["task_id"],
                "tm_task_name": state.get("task_name"),
                "tm_status": "running",
                "total_count": len(targets),
                "completed_count": 0,
                "partial_count": 0,
                "failed_count": 0,
                "active_count": 0,
                "last_poll_at": utc_rfc3339(),
            }
        )

        self._start_poller(
            run=run,
            client=client,
            state=state,
            cand_by_key=cand_by_key,
            targets=targets,
            already_ingested={k: set(already_ingested.get(k, set())) for k in live_keys},
            on_traces=on_traces,
            on_candidate_done=on_candidate_done,
            on_inference_progress=on_inference_progress,
            cancel_check=cancel_check,
            log_event=log_event,
        )
        return state

    def cancel(self, run: dict[str, Any]) -> None:
        runtime = run.get("runtime") if isinstance(run.get("runtime"), dict) else {}
        tm = runtime.get("task_manager") if isinstance(runtime.get("task_manager"), dict) else {}
        task_id = str(tm.get("task_id") or "").strip()
        if not task_id:
            return
        try:
            self._make_client().cancel_task(task_id)
        except Exception:
            pass

    def _start_poller(
        self,
        *,
        run: dict[str, Any],
        client: TaskManagerClient,
        state: dict[str, Any],
        cand_by_key: dict[str, dict[str, Any]],
        targets: list[dict[str, Any]],
        already_ingested: dict[str, set[str]],
        on_traces: IngestFn,
        on_candidate_done: DoneFn,
        on_inference_progress: ProgressFn,
        cancel_check: Callable[[], bool],
        log_event: LogEventFn | None,
    ) -> None:
        run_id = run["run_id"]
        with self._lock:
            t = self._pollers.get(run_id)
            if t and t.is_alive():
                return
            t = threading.Thread(
                target=self._poll_loop,
                kwargs={
                    "run": dict(run),
                    "client": client,
                    "state": dict(state),
                    "cand_by_key": dict(cand_by_key),
                    "targets": list(targets),
                    "ingested": already_ingested,
                    "on_traces": on_traces,
                    "on_candidate_done": on_candidate_done,
                    "on_inference_progress": on_inference_progress,
                    "cancel_check": cancel_check,
                    "log_event": log_event,
                },
                daemon=True,
                name=f"tm-poller-{run_id[:24]}",
            )
            self._pollers[run_id] = t
            t.start()

    def _poll_loop(
        self,
        *,
        run: dict[str, Any],
        client: TaskManagerClient,
        state: dict[str, Any],
        cand_by_key: dict[str, dict[str, Any]],
        targets: list[dict[str, Any]],
        ingested: dict[str, set[str]],
        on_traces: IngestFn,
        on_candidate_done: DoneFn,
        on_inference_progress: ProgressFn,
        cancel_check: Callable[[], bool],
        log_event: LogEventFn | None,
    ) -> None:
        task_id = str(state["task_id"])
        task_drop_dir = Path(str(state["task_drop_dir"]))
        cand_to_step = dict(state["cand_to_step_key"])
        judge_source = str(state.get("judge_source") or self.cfg.task_manager_judge_source or "drop_dir")
        expected_total = len(targets)
        question_by_ck = {t["case_key"]: t.get("question") or "" for t in targets}
        is_multi_by_ck = {
            t["case_key"]: (t.get("turn") == "multi" and bool(t.get("history_messages")))
            for t in targets
        }
        tid_to_ck = {t["source_trace_id"]: t["case_key"] for t in targets if t.get("source_trace_id")}

        # Per step_key drop file cursor: (ino, size, offset)
        drop_cursors: dict[str, tuple[int, int, int]] = {}
        last_recovery_at = time.monotonic()
        last_recovery_iso: str | None = None
        recovery_rounds = 0
        stagnant_recoveries = 0
        prev_completed_cnt = -1
        tm_finished_at: float | None = None
        last_drop_activity = time.monotonic()

        def _scan_drop_dir(*, allow_incomplete: bool = False) -> int:
            nonlocal last_drop_activity
            total_new = 0
            for ckey, step_key in cand_to_step.items():
                fpath = task_drop_dir / f"{step_key}.jsonl"
                if not fpath.is_file():
                    continue
                try:
                    st = fpath.stat()
                except OSError:
                    continue
                prev = drop_cursors.get(step_key)
                if allow_incomplete:
                    offset = 0
                else:
                    offset = 0 if (prev is None or prev[0] != st.st_ino or st.st_size < prev[1]) else prev[2]
                if st.st_size <= offset:
                    continue
                with fpath.open("rb") as fh:
                    fh.seek(offset)
                    chunk = fh.read()
                last_nl = chunk.rfind(b"\n")
                if last_nl < 0:
                    continue
                complete = chunk[: last_nl + 1]
                drop_cursors[step_key] = (st.st_ino, st.st_size, offset + len(complete))
                batch: list[dict[str, Any]] = []
                for raw_line in complete.splitlines():
                    text = raw_line.decode("utf-8", "replace").strip()
                    if not text:
                        continue
                    try:
                        rec = json.loads(text)
                    except ValueError:
                        continue
                    if not isinstance(rec, dict) or not self._is_eval_ready_record(rec, allow_incomplete=allow_incomplete):
                        continue
                    ck = extract_case_key(rec)
                    if not ck:
                        rtid = str(rec.get("source_trace_id") or rec.get("trace_id") or "").strip()
                        ck = tid_to_ck.get(rtid)
                    if not ck or ck in ingested[ckey]:
                        continue
                    norm = self._normalize_dropped_trace(
                        rec,
                        run=run,
                        candidate=cand_by_key[ckey],
                        step_key=step_key,
                        task_id=task_id,
                        fallback_case_key=ck,
                        fallback_question=question_by_ck.get(ck, ""),
                        is_multi_turn=bool(is_multi_by_ck.get(ck, False)),
                    )
                    ingested[ckey].add(ck)
                    batch.append(norm)
                if batch:
                    last_drop_activity = time.monotonic()
                    total_new += len(batch)
                    on_traces(ckey, batch)
            return total_new

        def _pull_api_judge() -> int:
            total_new = 0
            for ckey, step_key in cand_to_step.items():
                try:
                    records = client.iter_all_judge_records(task_id, step_key)
                except TaskManagerError:
                    continue
                batch: list[dict[str, Any]] = []
                for rec in records:
                    ck = extract_case_key(rec)
                    if not ck or ck in ingested[ckey]:
                        continue
                    norm = self._normalize_dropped_trace(
                        rec,
                        run=run,
                        candidate=cand_by_key[ckey],
                        step_key=step_key,
                        task_id=task_id,
                        fallback_case_key=ck,
                        fallback_question=question_by_ck.get(ck, ""),
                        is_multi_turn=bool(is_multi_by_ck.get(ck, False)),
                    )
                    ingested[ckey].add(ck)
                    batch.append(norm)
                if batch:
                    total_new += len(batch)
                    on_traces(ckey, batch)
            return total_new

        try:
            while not cancel_check():
                _scan_drop_dir()
                try:
                    info = client.get_task(task_id)
                except TaskManagerError as exc:
                    self._emit_log(
                        log_event,
                        "waiting_inference",
                        "task_manager_poll_warn",
                        f"轮询 TaskManager 状态异常（将重试）：{exc}",
                        level="warn",
                    )
                    time.sleep(self.cfg.task_manager_poll_interval_sec)
                    continue

                tm_status = str(info.get("status") or "").lower()
                completed_cnt = int(info.get("completed_count") or 0)
                partial_cnt = int(info.get("partial_count") or 0)
                failed_cnt = int(info.get("failed_count") or 0)
                active_cnt = int(info.get("active_count") or 0)

                on_inference_progress(
                    {
                        "tm_task_id": task_id,
                        "tm_task_name": state.get("task_name"),
                        "tm_status": tm_status,
                        "total_count": expected_total,
                        "completed_count": completed_cnt,
                        "partial_count": partial_cnt,
                        "failed_count": failed_cnt,
                        "active_count": active_cnt,
                        "last_poll_at": utc_rfc3339(),
                        "last_recovery_at": last_recovery_iso,
                    }
                )

                if judge_source == "api" and (completed_cnt > 0 or tm_status in ("completed", "failed")):
                    _pull_api_judge()

                all_ingested = all(len(ingested[k]) >= expected_total for k in cand_to_step)
                if all_ingested:
                    break

                # Periodic recovery every recovery_interval_sec
                now_mono = time.monotonic()
                is_tm_terminal = tm_status in ("completed", "failed", "cancelled")
                should_recover = (
                    (partial_cnt > 0 or failed_cnt > 0)
                    and recovery_rounds < self.cfg.task_manager_max_recovery_rounds
                    and stagnant_recoveries < 2
                    and (is_tm_terminal or (now_mono - last_recovery_at) >= self.cfg.task_manager_recovery_interval_sec)
                )
                if should_recover and tm_status != "cancelled":
                    if completed_cnt == prev_completed_cnt:
                        stagnant_recoveries += 1
                    else:
                        stagnant_recoveries = 0
                    prev_completed_cnt = completed_cnt
                    if stagnant_recoveries < 2:
                        recovery_rounds += 1
                        last_recovery_at = now_mono
                        last_recovery_iso = utc_rfc3339()
                        try:
                            rec = self._trigger_recovery(client, task_id, log_event=log_event)
                            if rec["actions"]:
                                tm_finished_at = None
                                self._emit_log(
                                    log_event,
                                    "waiting_inference",
                                    "task_manager_recovery",
                                    f"第 {recovery_rounds} 轮巡检恢复：{rec['actions']}",
                                    details=rec,
                                )
                        except TaskManagerError as exc:
                            self._emit_log(
                                log_event,
                                "waiting_inference",
                                "task_manager_recovery_warn",
                                f"巡检恢复异常：{exc}",
                                level="warn",
                            )

                if is_tm_terminal:
                    if judge_source == "auto":
                        _pull_api_judge()
                    if tm_finished_at is None:
                        tm_finished_at = now_mono
                    done_marker = (task_drop_dir / "_DONE").is_file()
                    timed_out = (now_mono - max(tm_finished_at, last_drop_activity)) >= self.cfg.task_manager_drop_wait_timeout_sec
                    if done_marker or timed_out or judge_source == "api" or tm_status == "cancelled":
                        _scan_drop_dir(allow_incomplete=True)
                        break

                time.sleep(self.cfg.task_manager_poll_interval_sec)
        finally:
            for ckey in cand_to_step:
                on_candidate_done(ckey, "completed", {"total_ingested": len(ingested[ckey])})


class MockCollectorAdapter(TraceCollectorAdapter):
    """Deterministic in-process collector for fast unit and streaming E2E tests."""

    def __init__(self, cfg: ServiceConfig, *, trace_delay_sec: float = 0.01):
        super().__init__(cfg)
        self.trace_delay_sec = trace_delay_sec

    def dispatch(
        self,
        *,
        run: dict[str, Any],
        live_candidates: list[dict[str, Any]],
        targets: list[dict[str, Any]],
        already_ingested: dict[str, set[str]],
        on_traces: IngestFn,
        on_candidate_done: DoneFn,
        on_inference_progress: ProgressFn,
        save_tm_state: Callable[[dict[str, Any]], None],
        cancel_check: Callable[[], bool],
        log_event: LogEventFn | None = None,
    ) -> dict[str, Any]:
        run_id = run["run_id"]
        state = {
            "task_id": f"mock_tm_{run_id[-6:]}",
            "task_name": f"MOCK_{run_id}",
            "cand_to_step_key": {c["candidate_key"]: c["candidate_key"] for c in live_candidates},
        }
        save_tm_state(state)

        def _worker() -> None:
            completed = 0
            total = len(targets)
            for idx, t in enumerate(targets, 1):
                if cancel_check():
                    break
                ck = t["case_key"]
                for cand in live_candidates:
                    ckey = cand["candidate_key"]
                    if ck in already_ingested.get(ckey, set()):
                        continue
                    trace_id = f"mock_{run_id[-6:]}_{ckey}_{ck}"
                    trace = {
                        "case_key": ck,
                        "case_id": f"{run_id}_{ckey}_{ck}",
                        "trace_id": trace_id,
                        "session_id": f"sess_{trace_id}",
                        "request_time": utc_rfc3339(),
                        "meta": {
                            "trace_id": trace_id,
                            "session_id": f"sess_{trace_id}",
                            "case_key": ck,
                            "case_id": f"{run_id}_{ckey}_{ck}",
                            "question": t.get("question") or "",
                            "agent_id": cand.get("agent_id") or "",
                        },
                        "messages": [
                            {"role": "user", "type": "user_question", "content": t.get("question") or "q"},
                            {"role": "assistant", "type": "final_answer", "content": f"mock answer from {cand.get('agent_id') or ckey}"},
                        ],
                    }
                    on_traces(ckey, [trace])
                completed = idx
                on_inference_progress(
                    {
                        "tm_task_id": state["task_id"],
                        "tm_task_name": state["task_name"],
                        "tm_status": "running" if completed < total else "completed",
                        "total_count": total,
                        "completed_count": completed,
                        "partial_count": 0,
                        "failed_count": 0,
                        "active_count": 0 if completed >= total else 1,
                        "last_poll_at": utc_rfc3339(),
                    }
                )
                if self.trace_delay_sec > 0:
                    time.sleep(self.trace_delay_sec)
            for cand in live_candidates:
                on_candidate_done(cand["candidate_key"], "completed", {"total_ingested": total})

        threading.Thread(target=_worker, daemon=True, name=f"mock-collector-{run_id[:20]}").start()
        return state


def create_collector_adapter(cfg: ServiceConfig) -> TraceCollectorAdapter:
    if (cfg.collector_mode or "").strip().lower() == "mock":
        return MockCollectorAdapter(cfg)
    return TaskManagerCollectorAdapter(cfg)
