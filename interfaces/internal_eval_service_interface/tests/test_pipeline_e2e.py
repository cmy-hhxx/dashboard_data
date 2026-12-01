"""End-to-end tests for 6-step streaming pipeline, queuing, human_read soft-degrade, slice & recovery."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

PKG_ROOT = Path(__file__).resolve().parent.parent
if str(PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(PKG_ROOT))

from internal_eval.collectors import MockCollectorAdapter
from internal_eval.config import load_config
from internal_eval.engines import EngineBackend, extract_case_key, extract_trace_identity
from internal_eval.pipeline import PipelineManager
from internal_eval.store import InMemoryRunStore


class _FakeEngine(EngineBackend):
    """Deterministic streaming engine supporting GOLD, problem traces, human_read failure, and auto_leaf."""

    def __init__(
        self,
        *,
        fail_hr_case_keys: set[str] | None = None,
        eval_delay_sec: float = 0.0,
        change_leaf_on_final: bool = True,
        late_compact: bool = False,
    ):
        self.fail_hr_case_keys = set(fail_hr_case_keys or set())
        self.eval_delay_sec = eval_delay_sec
        self.change_leaf_on_final = change_leaf_on_final
        self.late_compact = late_compact
        self.hr_compact_case_keys: set[str] = set()

    def prepare(self, *, raw_input_path: Path, output_path: Path, audit_path: Path, batch_id: str, version: str) -> dict[str, Any]:
        output_path.write_text(raw_input_path.read_text(encoding="utf-8"), encoding="utf-8")
        audit_path.write_text("", encoding="utf-8")
        return {"audit_issues": []}

    def evaluate_streaming(
        self,
        *,
        input_path: Path,
        output_path: Path,
        audit_path: Path,
        batch_id: str,
        version: str,
        on_row,
        on_case_error,
        cancel_check,
        compact_output: Path | None = None,
        on_compact_row=None,
    ) -> dict[str, Any]:
        rows = [json.loads(line) for line in input_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        late_compacts: list[dict[str, Any]] = []
        for rec in rows:
            if cancel_check():
                break
            if self.eval_delay_sec > 0:
                time.sleep(self.eval_delay_sec)
            ck = extract_case_key(rec) or "eq_00001"
            tid, sid, rtime = extract_trace_identity(rec)
            # Even eq indices are GOLD, odd eq indices have 1 P1 problem
            eq_num = int(ck.split("_")[1])
            probs = (
                []
                if eq_num % 2 == 0
                else [{"severity": "P1", "component": "tool", "label": f"Tool failure on {ck}", "turn_index": 0}]
            )
            compact_row = {
                "session_meta": {"trace_id": tid, "session_id": sid, "case_key": ck, "case_id": rec.get("case_id")},
                "trace_meta": {"trace_id": tid},
                "turns": [{"turn_index": 0, "compact_text": f"Compact {ck}"}],
            }
            attr_row = {
                "case_key": ck,
                "session_meta": {"trace_id": tid, "session_id": sid, "request_time": rtime, "case_key": ck},
                "turns": [{"meta": {"trace_id": tid, "case_key": ck}, "summary": f"Eval summary {ck}", "is_correct": not probs, "problem": probs}],
            }
            if not self.late_compact:
                if compact_output is not None:
                    with compact_output.open("a", encoding="utf-8") as cfh:
                        cfh.write(json.dumps(compact_row, ensure_ascii=False) + "\n")
                if on_compact_row is not None:
                    on_compact_row(compact_row)
            else:
                late_compacts.append(compact_row)
            with output_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(attr_row, ensure_ascii=False) + "\n")
            on_row(attr_row)
        for crow in late_compacts:
            if compact_output is not None:
                with compact_output.open("a", encoding="utf-8") as cfh:
                    cfh.write(json.dumps(crow, ensure_ascii=False) + "\n")
            if on_compact_row is not None:
                on_compact_row(crow)
        return {"returncode": 0}

    def human_read(self, *, input_path: Path, attribution_path: Path, output_path: Path, work_dir: Path, compact_path: Path | None = None) -> dict[str, Any]:
        row = json.loads(attribution_path.read_text(encoding="utf-8").splitlines()[0])
        ck = extract_case_key(row) or ""
        if compact_path is not None and compact_path.is_file() and compact_path.stat().st_size > 0:
            self.hr_compact_case_keys.add(ck)
        if ck in self.fail_hr_case_keys:
            raise RuntimeError("simulated human_read timeout")
        hr = dict(row)
        hr["turns"] = [{"summary": f"人话摘要 {ck}"}]
        output_path.write_text(json.dumps(hr, ensure_ascii=False) + "\n", encoding="utf-8")
        return {"copied": True}

    def cluster_incremental(self, *, attribution_input: Path, tree_dir: Path, shared_taxonomy_dir: Path, allow_auto_leaf: bool, log_fn=None) -> dict[str, Any]:
        tree_dir.mkdir(parents=True, exist_ok=True)
        assignments: dict[str, dict[int, dict[str, Any]]] = {}
        leaf_path = "S1.M1.L_FINAL" if (allow_auto_leaf and self.change_leaf_on_final) else "S1.M1.L_INIT"
        for line in attribution_input.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            tid, _, _ = extract_trace_identity(row)
            probs = (row.get("turns") or [{}])[0].get("problem") or []
            if probs:
                assignments[tid] = {0: {"path": leaf_path, "name": "测试叶子", "edge": False}}
        return {"assignments": assignments, "leaf_names": {leaf_path: "测试叶子"}}


class TestPipelineE2E(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = InMemoryRunStore()
        self.store.seed_bench(
            bench_key="aime_bench_v2",
            model="aime_v2",
            bench_type="curated",
            items=[{"trace_id": f"src_{i}", "question": f"Question {i}"} for i in range(1, 5)],
        )
        for i in range(1, 5):
            self.store.seed_historical_eval(
                f"src_{i}",
                {
                    "input_id": 100 + i,
                    "output_id": 200 + i,
                    "session_id": f"hsess_{i}",
                    "question": f"Question {i}",
                    "is_gold": (i % 2 == 0),
                    "max_severity": "GOLD" if (i % 2 == 0) else "P1",
                    "problems": [] if (i % 2 == 0) else [{"severity": "P1", "label": "hist err", "cluster_code": "S1.M1.L_HIST"}],
                },
            )
        self.store.seed_historical_eval(
            "extra_tid_99",
            {"input_id": 999, "output_id": 1999, "session_id": "esess", "question": "Extra Q", "is_gold": True, "max_severity": "GOLD", "problems": []},
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _wait_terminal(self, store: InMemoryRunStore, run_id: str, timeout: float = 8.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            prog = store.get_run_progress(run_id)
            if prog and prog["status"] in ("succeeded", "completed_with_errors", "failed", "cancelled"):
                return prog
            time.sleep(0.05)
        raise AssertionError(f"Run {run_id} did not finish in {timeout}s: {store.get_run_progress(run_id)}")

    def test_streaming_slice_plus_two_live_hr_degrade_and_webhook(self) -> None:
        webhook_events: list[dict[str, Any]] = []

        class WHHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                pass

            def do_POST(self) -> None:
                n = int(self.headers.get("Content-Length") or 0)
                webhook_events.append(json.loads(self.rfile.read(n).decode("utf-8")))
                self.send_response(200)
                self.end_headers()

        wh_srv = ThreadingHTTPServer(("127.0.0.1", 0), WHHandler)
        threading.Thread(target=wh_srv.serve_forever, daemon=True).start()
        wh_url = f"http://127.0.0.1:{wh_srv.server_address[1]}/hook"

        cfg = load_config(
            env={
                "INTERNAL_EVAL_WORK_ROOT": self.tmp.name,
                "INTERNAL_EVAL_COLLECTOR_MODE": "mock",
                "INTERNAL_EVAL_CLUSTER_BATCH_SIZE": "2",
                "INTERNAL_EVAL_CLUSTER_INTERVAL_SEC": "0.1",
            },
            env_file=Path("/nonexistent_env_file"),
        )
        engine = _FakeEngine(fail_hr_case_keys={"eq_00001"}, change_leaf_on_final=True)
        collector = MockCollectorAdapter(cfg, trace_delay_sec=0.01)
        pm = PipelineManager(cfg, self.store, engine=engine, collector=collector, start_worker=True)
        try:
            run, created = pm.submit_run(
                {
                    "eval_type": "internal_eval",
                    "bench_key": "aime_bench_v2",
                    "ratio": 0.75,
                    "seed": 100,
                    "extra_traces": ["src_1", "extra_tid_99"],
                    "callback_url": wh_url,
                    "candidates": [
                        {"source_mode": "slice", "description": "线上基线", "is_baseline": True},
                        {"agent_id": "agent-v2a", "base_url": "http://ignored/a", "description": "候选A"},
                        {"agent_id": "agent-v2b", "description": "候选B"},
                    ],
                }
            )
            self.assertTrue(created)
            prog = self._wait_terminal(self.store, run["run_id"])
            self.assertEqual(prog["status"], "succeeded")
            self.assertEqual(prog["eval_type"], "internal_eval")
            self.assertEqual(prog["progress"]["overall_pct"], 100.0)
            self.assertIn(prog["progress"]["total_targets"], (4, 5))  # 3 sampled bench + 1..2 non-overlapping extra
            self.assertEqual(prog["progress"]["ready"], prog["progress"]["total_targets"] * 3)
            self.assertEqual(len(prog["candidates"]), 3)
            self.assertEqual(len(prog["summary"]["candidates"]), 3)
            self.assertIn("vs_baseline", prog["summary"]["candidates"][1])

            # Verify business-friendly by_case results view with include_answer
            by_case = self.store.query_results(run["run_id"], view="by_case", include_answer=True, limit=20)
            self.assertEqual(by_case["view"], "by_case")
            self.assertEqual(by_case["total"], prog["progress"]["total_targets"])
            first_case = by_case["items"][0]
            self.assertIn(first_case["diff"], ("improved", "regressed", "unchanged"))
            self.assertIn("answer", first_case["candidates"]["candidate_2"])

            # Verify human_read soft-degradation did NOT block eq_00001 from becoming ready
            res = self.store.query_results(run["run_id"], candidate_key="candidate_2", case_key="eq_00001")
            self.assertEqual(res["total"], 1)
            self.assertEqual(res["items"][0]["status"], "ready")
            self.assertEqual(res["items"][0]["human_read_status"], "degraded")
            # Final auto_leaf refreshed cluster_code to S1.M1.L_FINAL
            self.assertEqual(res["items"][0]["problems"][0]["cluster_code"], "S1.M1.L_FINAL")

            # Incremental changes stream returns ordered positive seq
            changes = self.store.query_result_changes(run["run_id"], since_seq=0, limit=100)
            self.assertEqual(len(changes["items"]), prog["progress"]["ready"])
            self.assertGreater(changes["next_since"], 0)

            # Wait briefly for async webhook thread
            time.sleep(0.2)
            ev_types = [e["event"] for e in webhook_events]
            self.assertIn("first_ready", ev_types)
            self.assertIn("completed", ev_types)
        finally:
            pm.stop()
            wh_srv.shutdown()
            wh_srv.server_close()

    def test_queuing_fifo_unbounded(self) -> None:
        cfg = load_config(
            env={
                "INTERNAL_EVAL_WORK_ROOT": self.tmp.name,
                "INTERNAL_EVAL_COLLECTOR_MODE": "mock",
                "INTERNAL_EVAL_MAX_CONCURRENT_RUNS": "1",
                "INTERNAL_EVAL_MAX_QUEUED_RUNS": "2",
            },
            env_file=Path("/nonexistent_env_file"),
        )
        engine = _FakeEngine(eval_delay_sec=0.05)
        collector = MockCollectorAdapter(cfg, trace_delay_sec=0.02)
        pm = PipelineManager(cfg, self.store, engine=engine, collector=collector, start_worker=False)

        # Submit 4 runs on same day for same model -> all accepted (no 409 and no queue-full limit)
        r1, _ = pm.submit_run({"eval_type": "internal_eval", "bench_key": "aime_bench_v2", "ratio": 0.5, "seed": 1, "agent_id": "a1", "description": "run1"})
        r2, _ = pm.submit_run({"eval_type": "internal_eval", "bench_key": "aime_bench_v2", "ratio": 0.5, "seed": 2, "agent_id": "a2", "description": "run2"})
        r3, _ = pm.submit_run({"eval_type": "internal_eval", "bench_key": "aime_bench_v2", "ratio": 0.5, "seed": 3, "agent_id": "a3", "description": "run3"})
        r4, _ = pm.submit_run({"eval_type": "internal_eval", "bench_key": "aime_bench_v2", "ratio": 0.5, "seed": 4, "agent_id": "a4", "description": "run4"})

        p2 = self.store.get_run_progress(r2["run_id"])
        p3 = self.store.get_run_progress(r3["run_id"])
        p4 = self.store.get_run_progress(r4["run_id"])
        self.assertEqual(p2["queue"]["queue_position"], 2)
        self.assertEqual(p3["queue"]["queue_position"], 3)
        self.assertEqual(p4["queue"]["queue_position"], 4)

        # Start scheduler -> all 4 execute sequentially and succeed
        pm.start()
        try:
            for r in (r1, r2, r3, r4):
                done = self._wait_terminal(self.store, r["run_id"], timeout=10.0)
                self.assertEqual(done["status"], "succeeded")
        finally:
            pm.stop()

    def test_startup_recovery_resumes_interrupted_run(self) -> None:
        cfg = load_config(
            env={"INTERNAL_EVAL_WORK_ROOT": self.tmp.name, "INTERNAL_EVAL_COLLECTOR_MODE": "mock"},
            env_file=Path("/nonexistent_env_file"),
        )
        pm1 = PipelineManager(cfg, self.store, engine=_FakeEngine(), collector=MockCollectorAdapter(cfg, trace_delay_sec=0.01), start_worker=False)
        run, _ = pm1.submit_run({"eval_type": "internal_eval", "bench_key": "aime_bench_v2", "ratio": 0.5, "seed": 11, "agent_id": "a-rec", "description": "恢复测试"})
        # Simulate crash mid-run in waiting_inference
        self.store.update_run(run["run_id"], status="waiting_inference", stage="waiting_inference")

        # Restart a new PipelineManager against same store -> auto-resumes to succeeded
        pm2 = PipelineManager(cfg, self.store, engine=_FakeEngine(), collector=MockCollectorAdapter(cfg, trace_delay_sec=0.01), start_worker=True)
        try:
            done = self._wait_terminal(self.store, run["run_id"], timeout=8.0)
            self.assertEqual(done["status"], "succeeded")
            self.assertEqual(done["progress"]["ready"], 2)
        finally:
            pm2.stop()

    def test_append_online_candidate_to_finished_historical_round(self) -> None:
        cfg = load_config(
            env={"INTERNAL_EVAL_WORK_ROOT": self.tmp.name, "INTERNAL_EVAL_COLLECTOR_MODE": "mock"},
            env_file=Path("/nonexistent_env_file"),
        )
        pm = PipelineManager(
            cfg,
            self.store,
            engine=_FakeEngine(eval_delay_sec=0.01),
            collector=MockCollectorAdapter(cfg, trace_delay_sec=0.01),
            start_worker=True,
        )
        try:
            # 1) Create a slice-only historical round (like version_20261127_aime_expert)
            run, _ = pm.submit_run(
                {
                    "eval_type": "rsi",
                    "bench_key": "aime_bench_v2",
                    "ratio": 0.75,
                    "seed": 22,
                    "candidates": [
                        {
                            "candidate_key": "candidate_model_1",
                            "source_mode": "slice",
                            "description": "线上旧版",
                            "is_baseline": True,
                        }
                    ],
                }
            )
            done1 = self._wait_terminal(self.store, run["run_id"], timeout=8.0)
            self.assertEqual(done1["status"], "succeeded")
            self.assertEqual(done1["progress"]["ready"], 3)

            # Simulate legacy PG v1 status='evaluated' on candidate_model_1
            for case in self.store._cases[run["run_id"]].values():
                case["status"] = "evaluated"

            # 2) Append an online live candidate (auto-keyed candidate_model_2)
            appended = pm.append_candidates(
                run["run_id"],
                {"online": True, "description": "线上新版(20261127 online-expert)"},
            )
            self.assertEqual(len(appended["added_candidates"]), 1)
            self.assertEqual(appended["added_candidates"][0]["candidate_key"], "candidate_model_2")
            self.assertTrue(appended["added_candidates"][0]["online"])

            done2 = self._wait_terminal(self.store, run["run_id"], timeout=10.0)
            self.assertEqual(done2["status"], "succeeded")
            self.assertEqual(done2["progress"]["total_cases"], 6)
            self.assertEqual(done2["progress"]["ready"], 6)
            by_cand = {c["candidate_key"]: c for c in done2["candidates"]}
            self.assertEqual(by_cand["candidate_model_1"]["ready"], 3)
            self.assertEqual(by_cand["candidate_model_2"]["ready"], 3)
            self.assertTrue(by_cand["candidate_model_2"]["online"])
        finally:
            pm.stop()

    def test_prepare_severity_reject_marks_case_rejected(self) -> None:
        class _RejectingEngine(_FakeEngine):
            def prepare(self, *, raw_input_path, output_path, audit_path, batch_id, version):
                kept = []
                issues = []
                for line in raw_input_path.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    rec = json.loads(line)
                    if rec.get("case_key") == "eq_00001":
                        issues.append(
                            {
                                "severity": "reject",
                                "reason": "no_final_answer",
                                "detail": "trace 0 没有完整最终回答",
                                "case_id": rec.get("case_id"),
                            }
                        )
                    else:
                        kept.append(line)
                output_path.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8")
                audit_path.write_text(
                    "\n".join(json.dumps(x, ensure_ascii=False) for x in issues) + "\n",
                    encoding="utf-8",
                )
                return {"written": len(kept), "audit_issues": issues}

        cfg = load_config(
            env={"INTERNAL_EVAL_WORK_ROOT": self.tmp.name, "INTERNAL_EVAL_COLLECTOR_MODE": "mock"},
            env_file=Path("/nonexistent_env_file"),
        )
        pm = PipelineManager(
            cfg,
            self.store,
            engine=_RejectingEngine(eval_delay_sec=0.01),
            collector=MockCollectorAdapter(cfg, trace_delay_sec=0.01),
            start_worker=True,
        )
        try:
            run, _ = pm.submit_run({"eval_type": "internal_eval", "bench_key": "aime_bench_v2", "ratio": 0.5, "seed": 33, "online": True, "description": "拒收测试"})
            done = self._wait_terminal(self.store, run["run_id"], timeout=8.0)
            self.assertEqual(done["status"], "completed_with_errors")
            self.assertEqual(done["progress"]["ready"], 1)
            self.assertEqual(done["progress"]["rejected"], 1)
            self.assertEqual(done["progress"]["in_progress"], 0)
        finally:
            pm.stop()

    def test_compact_streamed_and_late_backfilled(self) -> None:
        cfg = load_config(
            env={"INTERNAL_EVAL_WORK_ROOT": self.tmp.name, "INTERNAL_EVAL_COLLECTOR_MODE": "mock"},
            env_file=Path("/nonexistent_env_file"),
        )
        # 1) Normal ordering: compact emitted before attribution -> persisted AND passed to human_read
        eng_normal = _FakeEngine(eval_delay_sec=0.0, late_compact=False)
        pm1 = PipelineManager(cfg, self.store, engine=eng_normal, collector=MockCollectorAdapter(cfg, trace_delay_sec=0.0), start_worker=True)
        try:
            r1, _ = pm1.submit_run({"eval_type": "internal_eval", "bench_key": "aime_bench_v2", "ratio": 0.5, "seed": 7, "online": True})
            done1 = self._wait_terminal(self.store, r1["run_id"], timeout=8.0)
            self.assertEqual(done1["status"], "succeeded")
            live_cases = self.store.get_candidate_cases(r1["run_id"])
            self.assertEqual(len(live_cases), 2)
            for c in live_cases:
                self.assertTrue(c.get("has_compact"), f"missing compact on {c['case_key']}")
                self.assertIn(c["case_key"], eng_normal.hr_compact_case_keys)
        finally:
            pm1.stop()

        # 2) Late ordering: compact flushed after attribution -> reconciled via backfill_case_compacts
        eng_late = _FakeEngine(eval_delay_sec=0.0, late_compact=True)
        pm2 = PipelineManager(cfg, self.store, engine=eng_late, collector=MockCollectorAdapter(cfg, trace_delay_sec=0.0), start_worker=True)
        try:
            r2, _ = pm2.submit_run({"eval_type": "internal_eval", "bench_key": "aime_bench_v2", "ratio": 1.0, "online": True})
            done2 = self._wait_terminal(self.store, r2["run_id"], timeout=8.0)
            self.assertEqual(done2["status"], "succeeded")
            for c in self.store.get_candidate_cases(r2["run_id"]):
                self.assertTrue(c.get("has_compact"), f"late compact not reconciled on {c['case_key']}")
        finally:
            pm2.stop()

    def test_retry_failed_resumes_cancelled_run_with_pending_and_interrupted(self) -> None:
        cfg = load_config(
            env={"INTERNAL_EVAL_WORK_ROOT": self.tmp.name, "INTERNAL_EVAL_COLLECTOR_MODE": "mock"},
            env_file=Path("/nonexistent_env_file"),
        )
        pm = PipelineManager(
            cfg,
            self.store,
            engine=_FakeEngine(eval_delay_sec=0.0),
            collector=MockCollectorAdapter(cfg, trace_delay_sec=0.0),
            start_worker=False,
        )
        run, _ = pm.submit_run({"eval_type": "rsi", "bench_key": "aime_bench_v2", "ratio": 1.0, "online": True})
        targets, _ = self.store.sample_bench_targets(bench_key="aime_bench_v2", model="aime_v2", ratio=1.0)
        self.store.set_targets_and_init_cases(run["run_id"], targets)
        ckey = self.store.get_candidates(run["run_id"])[0]["candidate_key"]

        # Simulate a cancelled mid-flight run: 1 ready, 1 failed, 1 evaluating, 1 pending
        self.store.commit_ready_cases(
            run["run_id"],
            ckey,
            [{"case_key": "eq_00001", "trace_id": "t1", "is_gold": True, "problems": [], "compact_record": {"k": 1}}],
        )
        self.store.mark_case_stage(run["run_id"], ckey, "eq_00002", status="failed", failed_stage="eval", error_code="EVAL_ERROR")
        self.store.mark_case_stage(run["run_id"], ckey, "eq_00003", status="evaluating")
        # eq_00004 remains pending
        pm.cancel_run(run["run_id"])
        self.store.update_run(run["run_id"], status="cancelled", stage="cancelled")

        # Start worker and resume via standard retry_failed()
        pm2 = PipelineManager(
            cfg,
            self.store,
            engine=_FakeEngine(eval_delay_sec=0.0),
            collector=MockCollectorAdapter(cfg, trace_delay_sec=0.0),
            start_worker=True,
        )
        try:
            res = pm2.retry_failed(run["run_id"])
            self.assertEqual(res["reset_total"], 2)  # failed + evaluating
            self.assertEqual(res["pending_total"], 3)  # 2 reset + 1 already pending
            self.assertEqual(res["resume_total"], 3)
            done = self._wait_terminal(self.store, run["run_id"], timeout=8.0)
            self.assertEqual(done["status"], "succeeded")
            self.assertEqual(done["progress"]["ready"], 4)
        finally:
            pm2.stop()

    def test_human_read_uses_isolated_work_dir_and_rejects_stale_source_hash(self) -> None:
        from internal_eval.engines import compute_attribution_source_hash

        seen_work_dirs: list[Path] = []

        class _StaleHashEngine(_FakeEngine):
            def human_read(self, *, input_path, attribution_path, output_path, work_dir, compact_path=None):
                seen_work_dirs.append(work_dir)
                row = json.loads(attribution_path.read_text(encoding="utf-8").splitlines()[0])
                ck = extract_case_key(row) or ""
                hr = dict(row)
                if ck == "eq_00001":
                    # Simulate a stale cached translation whose source_hash does NOT match attr_row
                    hr["_human_read"] = {"source_hash": "0000000000000000", "prompt_version": "v1.3"}
                    hr["turns"] = [{"summary": "旧译文不应入库"}]
                    output_path.write_text(json.dumps(hr, ensure_ascii=False) + "\n", encoding="utf-8")
                else:
                    # Emit a stale line first + fresh matching hash line second -> must pick matching line
                    stale = dict(row)
                    stale["_human_read"] = {"source_hash": "1111111111111111", "prompt_version": "v1.3"}
                    stale["turns"] = [{"summary": "旧译文行0"}]
                    fresh = dict(row)
                    fresh["_human_read"] = {
                        "source_hash": compute_attribution_source_hash(row),
                        "prompt_version": "v1.3",
                    }
                    fresh["turns"] = [{"summary": f"新译文 {ck}"}]
                    output_path.write_text(
                        json.dumps(stale, ensure_ascii=False) + "\n" + json.dumps(fresh, ensure_ascii=False) + "\n",
                        encoding="utf-8",
                    )
                return {"copied": True}

        cfg = load_config(
            env={"INTERNAL_EVAL_WORK_ROOT": self.tmp.name, "INTERNAL_EVAL_COLLECTOR_MODE": "mock"},
            env_file=Path("/nonexistent_env_file"),
        )
        pm = PipelineManager(
            cfg,
            self.store,
            engine=_StaleHashEngine(eval_delay_sec=0.0),
            collector=MockCollectorAdapter(cfg, trace_delay_sec=0.0),
            start_worker=True,
        )
        try:
            run, _ = pm.submit_run({"eval_type": "internal_eval", "bench_key": "aime_bench_v2", "ratio": 0.5, "seed": 11, "online": True})
            done = self._wait_terminal(self.store, run["run_id"], timeout=8.0)
            self.assertEqual(done["status"], "succeeded")
            # Each translation must have received a unique isolated temp work_dir
            self.assertEqual(len(seen_work_dirs), len(set(seen_work_dirs)))
            cases = {c["case_key"]: c for c in self.store.get_candidate_cases(run["run_id"])}
            for ck, c in cases.items():
                if ck == "eq_00001":
                    self.assertEqual(c["human_read_status"], "degraded")
                    self.assertIsNone(c.get("human_read_summary"))
                else:
                    self.assertEqual(c["human_read_status"], "done")
                    self.assertEqual(c.get("human_read_summary"), f"新译文 {ck}")
        finally:
            pm.stop()


    def test_incomplete_coverage_auto_retry_and_block_from_ready(self) -> None:
        eval_calls: dict[str, int] = {}
        hr_calls: list[str] = []

        class _PartialCoverageEngine(_FakeEngine):
            def evaluate_streaming(
                self,
                *,
                input_path,
                output_path,
                audit_path,
                batch_id,
                version,
                on_row,
                on_case_error,
                cancel_check,
                compact_output=None,
                on_compact_row=None,
            ):
                rows = [json.loads(line) for line in input_path.read_text(encoding="utf-8").splitlines() if line.strip()]
                for rec in rows:
                    ck = extract_case_key(rec) or "eq_00001"
                    tid, sid, rtime = extract_trace_identity(rec)
                    eval_calls[ck] = eval_calls.get(ck, 0) + 1
                    attempt = eval_calls[ck]
                    # eq_00001: structured r534 partial on attempt 1 -> complete on retry attempt 2
                    # eq_00002: legacy summary marker on attempts 1 & 2 -> blocked into failed; recovers on attempt 3
                    if ck == "eq_00001" and attempt == 1:
                        turn = {
                            "meta": {"trace_id": tid, "case_key": ck},
                            "summary": "初评覆盖缺口",
                            "eval_coverage": "partial",
                            "failed_components": ["finquery.py"],
                            "is_correct": True,
                            "problem": [],
                        }
                    elif ck == "eq_00002" and attempt <= 2:
                        turn = {
                            "meta": {"trace_id": tid, "case_key": ck},
                            "summary": "评测覆盖不完整：部分组件调查未完成；主回答无明显错误",
                            "is_correct": True,
                            "problem": [],
                        }
                    else:
                        turn = {
                            "meta": {"trace_id": tid, "case_key": ck},
                            "summary": f"完整评测结论 {ck} attempt={attempt}",
                            "eval_coverage": "complete",
                            "failed_components": [],
                            "is_correct": True,
                            "problem": [],
                        }
                    attr_row = {
                        "case_key": ck,
                        "session_meta": {"trace_id": tid, "session_id": sid, "request_time": rtime, "case_key": ck},
                        "turns": [turn],
                    }
                    with output_path.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps(attr_row, ensure_ascii=False) + "\n")
                    on_row(attr_row)
                return {"returncode": 0}

            def human_read(self, *, input_path, attribution_path, output_path, work_dir, compact_path=None):
                row = json.loads(attribution_path.read_text(encoding="utf-8").splitlines()[0])
                hr_calls.append(extract_case_key(row) or "")
                return super().human_read(
                    input_path=input_path,
                    attribution_path=attribution_path,
                    output_path=output_path,
                    work_dir=work_dir,
                    compact_path=compact_path,
                )

        cfg = load_config(
            env={
                "INTERNAL_EVAL_WORK_ROOT": self.tmp.name,
                "INTERNAL_EVAL_COLLECTOR_MODE": "mock",
                "INTERNAL_EVAL_COVERAGE_RETRIES": "1",
            },
            env_file=Path("/nonexistent_env_file"),
        )
        pm = PipelineManager(
            cfg,
            self.store,
            engine=_PartialCoverageEngine(eval_delay_sec=0.0),
            collector=MockCollectorAdapter(cfg, trace_delay_sec=0.0),
            start_worker=True,
        )
        try:
            run, _ = pm.submit_run(
                {"eval_type": "internal_eval", "bench_key": "aime_bench_v2", "ratio": 0.5, "seed": 7, "online": True}
            )
            done = self._wait_terminal(self.store, run["run_id"], timeout=8.0)
            self.assertEqual(done["status"], "completed_with_errors")
            self.assertEqual(done["progress"]["ready"], 1)
            self.assertEqual(done["progress"]["failed"], 1)

            cases = {c["case_key"]: c for c in self.store.get_candidate_cases(run["run_id"])}
            # eq_00001 auto-retried once and entered ready; human_read only ran after complete pass
            self.assertEqual(cases["eq_00001"]["status"], "ready")
            self.assertEqual(eval_calls["eq_00001"], 2)
            self.assertEqual(hr_calls, ["eq_00001"])

            # eq_00002 stayed partial across pass 1 + retry -> NEVER entered human_read or ready
            self.assertEqual(cases["eq_00002"]["status"], "failed")
            self.assertEqual(cases["eq_00002"]["failed_stage"], "eval")
            self.assertEqual(cases["eq_00002"]["error_code"], "INCOMPLETE_EVAL_COVERAGE")
            self.assertEqual(eval_calls["eq_00002"], 2)
            self.assertNotIn("eq_00002", hr_calls)

            # Visible in /failures
            fails = self.store.list_failures(run["run_id"], stage="eval")
            self.assertTrue(any(it.get("error_code") == "INCOMPLETE_EVAL_COVERAGE" for it in fails["items"]))

            # Trigger /retry-failed -> attempt 3 succeeds and enters ready!
            pm.retry_failed(run["run_id"])
            done2 = self._wait_terminal(self.store, run["run_id"], timeout=8.0)
            self.assertEqual(done2["status"], "succeeded")
            self.assertEqual(done2["progress"]["ready"], 2)
            self.assertIn("eq_00002", hr_calls)
        finally:
            pm.stop()


if __name__ == "__main__":
    unittest.main()
