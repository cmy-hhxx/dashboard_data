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
from internal_eval.pipeline import PipelineManager, RunQueueFullError
from internal_eval.store import InMemoryRunStore


class _FakeEngine(EngineBackend):
    """Deterministic streaming engine supporting GOLD, problem traces, human_read failure, and auto_leaf."""

    def __init__(self, *, fail_hr_case_keys: set[str] | None = None, eval_delay_sec: float = 0.0, change_leaf_on_final: bool = True):
        self.fail_hr_case_keys = set(fail_hr_case_keys or set())
        self.eval_delay_sec = eval_delay_sec
        self.change_leaf_on_final = change_leaf_on_final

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
    ) -> dict[str, Any]:
        rows = [json.loads(line) for line in input_path.read_text(encoding="utf-8").splitlines() if line.strip()]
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
            attr_row = {
                "case_key": ck,
                "session_meta": {"trace_id": tid, "session_id": sid, "request_time": rtime, "case_key": ck},
                "turns": [{"meta": {"trace_id": tid, "case_key": ck}, "summary": f"Eval summary {ck}", "is_correct": not probs, "problem": probs}],
            }
            with output_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(attr_row, ensure_ascii=False) + "\n")
            on_row(attr_row)
        return {"returncode": 0}

    def human_read(self, *, input_path: Path, attribution_path: Path, output_path: Path, work_dir: Path, compact_path: Path | None = None) -> dict[str, Any]:
        row = json.loads(attribution_path.read_text(encoding="utf-8").splitlines()[0])
        ck = extract_case_key(row) or ""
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
                    "bench_key": "aime_bench_v2",
                    "count": 3,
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
            self.assertEqual(prog["progress"]["overall_pct"], 100.0)
            self.assertEqual(prog["progress"]["total_targets"], 4)  # 3 bench + 1 non-overlapping extra
            self.assertEqual(prog["progress"]["ready"], 12)  # 4 targets * 3 candidates
            self.assertEqual(len(prog["candidates"]), 3)

            # Verify human_read soft-degradation did NOT block eq_00001 from becoming ready
            res = self.store.query_results(run["run_id"], candidate_key="candidate_2", case_key="eq_00001")
            self.assertEqual(res["total"], 1)
            self.assertEqual(res["items"][0]["status"], "ready")
            self.assertEqual(res["items"][0]["human_read_status"], "degraded")
            # Final auto_leaf refreshed cluster_code to S1.M1.L_FINAL
            self.assertEqual(res["items"][0]["problems"][0]["cluster_code"], "S1.M1.L_FINAL")

            # Incremental changes stream returns ordered positive seq
            changes = self.store.query_result_changes(run["run_id"], since_seq=0, limit=100)
            self.assertEqual(len(changes["items"]), 12)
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

    def test_queuing_fifo_and_queue_full_limit(self) -> None:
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

        # Submit 3 runs on same day for same model -> all accepted (no 409!)
        r1, _ = pm.submit_run({"bench_key": "aime_bench_v2", "count": 2, "agent_id": "a1", "description": "run1"})
        r2, _ = pm.submit_run({"bench_key": "aime_bench_v2", "count": 2, "agent_id": "a2", "description": "run2"})
        r3, _ = pm.submit_run({"bench_key": "aime_bench_v2", "count": 2, "agent_id": "a3", "description": "run3"})

        p2 = self.store.get_run_progress(r2["run_id"])
        p3 = self.store.get_run_progress(r3["run_id"])
        self.assertEqual(p2["queue"]["queue_position"], 2)
        self.assertEqual(p3["queue"]["queue_position"], 3)

        # 4th run exceeds 1 + 2 -> RunQueueFullError
        with self.assertRaises(RunQueueFullError):
            pm.submit_run({"bench_key": "aime_bench_v2", "count": 2, "agent_id": "a4", "description": "run4"})

        # Start scheduler -> all 3 execute sequentially and succeed
        pm.start()
        try:
            for r in (r1, r2, r3):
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
        run, _ = pm1.submit_run({"bench_key": "aime_bench_v2", "count": 2, "agent_id": "a-rec", "description": "恢复测试"})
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


if __name__ == "__main__":
    unittest.main()
