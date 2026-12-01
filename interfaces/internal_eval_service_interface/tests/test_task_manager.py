"""Tests for server-side TaskManager routing and drop_dir collector with 1..N candidates."""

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

from internal_eval.collectors import TaskManagerCollectorAdapter
from internal_eval.config import load_config
from internal_eval.task_manager import TaskManagerClient, build_task_spec_for_candidates


class _MockTMServer:
    def __init__(self) -> None:
        self.created_testsets: list[dict[str, Any]] = []
        self.created_tasks: list[dict[str, Any]] = []
        self.started_tasks: list[str] = []
        self.recovery_calls: list[str] = []
        self.task_status = "running"
        self.partial_count = 1
        self.completed_count = 1
        self.server = self._start()

    def _start(self) -> ThreadingHTTPServer:
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                pass

            def _send(self, data: Any, status: int = 200) -> None:
                body = json.dumps({"status_code": 0, "status_msg": "ok", "data": data}).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _read(self) -> dict[str, Any]:
                n = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(n).decode("utf-8")) if n > 0 else {}

            def do_GET(self) -> None:
                if self.path.endswith("/tasks/tpl_001"):
                    self._send(
                        {
                            "task_id": "tpl_001",
                            "task_name": "AIME_RSI_ABTEST_{DATE_TIME}",
                            "concurrency_limit": 12,
                            "pipeline": {
                                "is_cn": False,
                                "parallel": True,
                                "steps": [{"key": "tpl_step", "fetcher": "new", "is_pre": True, "mode": "expert"}],
                            },
                        }
                    )
                    return
                if self.path.endswith("/tasks/tpl_online"):
                    self._send(
                        {
                            "task_id": "tpl_online",
                            "task_name": "AIME_RSI_ONLINETEST_{DATE_TIME}",
                            "concurrency_limit": 1,
                            "concurrency_schedule": {"0": 5, "9": 1, "18": 5},
                            "pipeline": {
                                "is_cn": False,
                                "is_deep": False,
                                "parallel": True,
                                "steps": [
                                    {
                                        "key": "online-expert",
                                        "fetcher": "new",
                                        "is_pre": False,
                                        "is_deep": False,
                                        "mode": "expert",
                                        "user_id": "1817014354",
                                        "schedule_user_id": "1817014354",
                                        "agent_id": "",
                                    }
                                ],
                            },
                        }
                    )
                    return
                if "/tasks/tm_job_1/items" in self.path:
                    self._send({"total": 1, "items": [{"item_id": "i1", "error": "not_ready"}]})
                    return
                if self.path.endswith("/tasks/tm_job_1"):
                    self._send(
                        {
                            "task_id": "tm_job_1",
                            "status": parent.task_status,
                            "completed_count": parent.completed_count,
                            "partial_count": parent.partial_count,
                            "failed_count": 0,
                            "active_count": 0 if parent.task_status == "completed" else 1,
                        }
                    )
                    return
                self._send({}, 404)

            def do_POST(self) -> None:
                body = self._read()
                if self.path.endswith("/testsets"):
                    parent.created_testsets.append(body)
                    self._send({"testset_id": "ts_001"})
                    return
                if self.path.endswith("/tasks"):
                    parent.created_tasks.append(body)
                    self._send({"task_id": "tm_job_1"})
                    return
                if self.path.endswith("/start"):
                    parent.started_tasks.append("tm_job_1")
                    self._send({"started": True})
                    return
                if "/retry-recall" in self.path:
                    parent.recovery_calls.append("retry-recall")
                    self._send({"items_fixed": 1})
                    return
                if self.path.endswith("/fill_missing"):
                    parent.recovery_calls.append("fill_missing")
                    parent.partial_count = 0
                    parent.completed_count = 2
                    self._send({"fill_count": 1})
                    return
                self._send({"ok": True})

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv

    @property
    def base_url(self) -> str:
        host, port = self.server.server_address
        return f"http://{host}:{port}/api/v1/task"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class TestTaskManagerRoutingAndDropDir(unittest.TestCase):
    def setUp(self) -> None:
        self.tm = _MockTMServer()
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = load_config(
            env={
                "INTERNAL_EVAL_COLLECTOR_MODE": "task_manager",
                "INTERNAL_EVAL_TASK_MANAGER_BASE_URL": self.tm.base_url,
                "INTERNAL_EVAL_TASK_MANAGER_USER_ID": "test_user",
                "INTERNAL_EVAL_TASK_MANAGER_TEMPLATE_TASK_ID": "tpl_001",
                "INTERNAL_EVAL_TASK_MANAGER_DROP_ROOT": self.tmp.name,
                "INTERNAL_EVAL_TASK_MANAGER_POLL_INTERVAL_SEC": "0.05",
                "INTERNAL_EVAL_TASK_MANAGER_RECOVERY_INTERVAL_SEC": "0.5",
                "INTERNAL_EVAL_TASK_MANAGER_DROP_WAIT_TIMEOUT_SEC": "2.0",
            },
            env_file=Path("/nonexistent_env_file"),
        )

    def tearDown(self) -> None:
        self.tm.close()
        self.tmp.cleanup()

    def test_build_task_spec_for_three_candidates(self) -> None:
        client = TaskManagerClient(self.tm.base_url, user_id="test_user")
        route = self.cfg.resolve_tm_route("aime_expert")
        cands = [
            {"candidate_key": "candidate_1", "agent_id": "agent-a", "description": "A"},
            {"candidate_key": "candidate_2", "agent_id": "agent-b", "description": "B"},
            {"candidate_key": "candidate_3", "agent_id": "agent-c", "description": "C"},
        ]
        pipe, step_map, defaults = build_task_spec_for_candidates(
            run={"run_id": "r1", "model": "aime_expert"},
            live_candidates=cands,
            route_cfg=route,
            client=client,
        )
        self.assertTrue(pipe["parallel"])
        self.assertEqual(len(pipe["steps"]), 3)
        self.assertEqual(step_map, {"candidate_1": "candidate_1", "candidate_2": "candidate_2", "candidate_3": "candidate_3"})
        self.assertEqual([s["agent_id"] for s in pipe["steps"]], ["agent-a", "agent-b", "agent-c"])
        self.assertTrue(all(s["is_pre"] is True for s in pipe["steps"]))
        self.assertEqual(defaults["concurrency_limit"], 12)

    def test_drop_dir_streaming_and_recovery(self) -> None:
        adapter = TaskManagerCollectorAdapter(self.cfg)
        run = {"run_id": "version_20261130_aime_expert_abc123", "model": "aime_expert", "version_tag": "20261130", "runtime": {}}
        cands = [
            {"candidate_key": "candidate_1", "agent_id": "agent-a", "description": "A"},
            {"candidate_key": "candidate_2", "agent_id": "agent-b", "description": "B"},
        ]
        targets = [
            {"case_key": "eq_00001", "eq_index": 1, "question": "Q1", "source_trace_id": "st1", "turn": "single"},
            {"case_key": "eq_00002", "eq_index": 2, "question": "Q2", "source_trace_id": "st2", "turn": "single"},
        ]
        received: dict[str, list[dict[str, Any]]] = {"candidate_1": [], "candidate_2": []}
        done_ev = threading.Event()
        done_cands: set[str] = set()
        inf_snapshots: list[dict[str, Any]] = []
        saved_state: dict[str, Any] = {}

        def _on_traces(ckey: str, traces: list[dict[str, Any]]) -> None:
            received[ckey].extend(traces)

        def _on_done(ckey: str, _et: str, _d: dict[str, Any]) -> None:
            done_cands.add(ckey)
            if len(done_cands) == 2:
                done_ev.set()

        state = adapter.dispatch(
            run=run,
            live_candidates=cands,
            targets=targets,
            already_ingested={"candidate_1": set(), "candidate_2": set()},
            on_traces=_on_traces,
            on_candidate_done=_on_done,
            on_inference_progress=lambda p: inf_snapshots.append(p),
            save_tm_state=lambda s: saved_state.update(s),
            cancel_check=lambda: False,
        )
        self.assertEqual(state["task_id"], "tm_job_1")
        drop_dir = Path(state["task_drop_dir"])
        self.assertTrue(drop_dir.is_dir())
        self.assertEqual(len(self.tm.created_tasks), 1)
        self.assertEqual(len(self.tm.created_tasks[0]["pipeline"]["steps"]), 2)

        # Write processed drop_dir files (including an lf_ok=False row that must be skipped)
        for ckey in ("candidate_1", "candidate_2"):
            with (drop_dir / f"{ckey}.jsonl").open("w", encoding="utf-8") as fh:
                fh.write(json.dumps({"case_key": "eq_00001", "lf_ok": False, "messages": [{"role": "user", "content": "x"}]}) + "\n")
                for ck in ("eq_00001", "eq_00002"):
                    fh.write(
                        json.dumps(
                            {
                                "case_key": ck,
                                "trace_id": f"tr_{ckey}_{ck}",
                                "messages": [
                                    {"role": "user", "type": "user_question", "content": "Q"},
                                    {"role": "assistant", "type": "final_answer", "content": "A"},
                                ],
                            }
                        )
                        + "\n"
                    )
        self.tm.task_status = "completed"
        self.assertTrue(done_ev.wait(timeout=5.0))
        self.assertEqual(len(received["candidate_1"]), 2)
        self.assertEqual(len(received["candidate_2"]), 2)
        self.assertTrue(len(inf_snapshots) >= 1)

    def test_online_template_preserves_step_key_and_schedule(self) -> None:
        online_cfg = load_config(
            env={
                "INTERNAL_EVAL_COLLECTOR_MODE": "task_manager",
                "INTERNAL_EVAL_TASK_MANAGER_BASE_URL": self.tm.base_url,
                "INTERNAL_EVAL_TASK_MANAGER_USER_ID": "test_user",
                "INTERNAL_EVAL_TASK_MANAGER_TEMPLATE_TASK_ID": "tpl_001",
                "INTERNAL_EVAL_TASK_MANAGER_ONLINE_TEMPLATE_TASK_ID": "tpl_online",
                "INTERNAL_EVAL_TASK_MANAGER_CONCURRENCY": "10",
                "INTERNAL_EVAL_TASK_MANAGER_DROP_ROOT": self.tmp.name,
                "INTERNAL_EVAL_TASK_MANAGER_POLL_INTERVAL_SEC": "0.05",
                "INTERNAL_EVAL_TASK_MANAGER_RECOVERY_INTERVAL_SEC": "0.5",
                "INTERNAL_EVAL_TASK_MANAGER_DROP_WAIT_TIMEOUT_SEC": "2.0",
            },
            env_file=Path("/nonexistent_env_file"),
        )
        adapter = TaskManagerCollectorAdapter(online_cfg)
        run = {"run_id": "version_20261127_aime_expert", "model": "aime_expert", "version_tag": "20261127", "runtime": {}}
        cands = [
            {
                "candidate_key": "candidate_model_2",
                "agent_id": "",
                "online": True,
                "description": "线上新版(20261127 online-expert)",
            }
        ]
        targets = [{"case_key": "eq_00001", "eq_index": 1, "question": "Q1", "source_trace_id": "t1"}]
        received: list[dict[str, Any]] = []
        done_ev = threading.Event()
        state = adapter.dispatch(
            run=run,
            live_candidates=cands,
            targets=targets,
            already_ingested={"candidate_model_2": set()},
            on_traces=lambda _k, batch: received.extend(batch),
            on_candidate_done=lambda *_a: done_ev.set(),
            on_inference_progress=lambda _p: None,
            save_tm_state=lambda _s: None,
            cancel_check=lambda: False,
        )
        self.assertEqual(state["cand_to_step_key"], {"candidate_model_2": "online-expert"})
        self.assertTrue(state["task_name"].startswith("AIME_RSI_ONLINETEST_"))
        created = self.tm.created_tasks[-1]
        self.assertEqual(created["concurrency_limit"], 1)
        self.assertEqual(created["concurrency_schedule"], {"0": 5, "9": 1, "18": 5})
        self.assertEqual(created["pipeline"]["steps"][0]["key"], "online-expert")
        self.assertEqual(created["pipeline"]["steps"][0]["agent_id"], "")

        drop_dir = Path(state["task_drop_dir"])
        with (drop_dir / "online-expert.jsonl").open("w", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "case_key": "eq_00001",
                        "trace_id": "tr_online_1",
                        "messages": [
                            {"role": "user", "type": "user_question", "content": "Q1"},
                            {"role": "assistant", "type": "final_answer", "content": "A1"},
                        ],
                    }
                )
                + "\n"
            )
        self.tm.task_status = "completed"
        self.assertTrue(done_ev.wait(timeout=5.0))
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0]["case_key"], "eq_00001")

    def test_empty_traces_skipped_until_overwritten_with_messages(self) -> None:
        # 1) Direct unit checks on _is_eval_ready_record
        self.assertFalse(TaskManagerCollectorAdapter._is_eval_ready_record({"traces": []}))
        self.assertFalse(TaskManagerCollectorAdapter._is_eval_ready_record({"traces": [{"messages": []}]}))
        self.assertFalse(TaskManagerCollectorAdapter._is_eval_ready_record({"traces": [{"meta": {}, "messages": []}]}))
        self.assertFalse(TaskManagerCollectorAdapter._is_eval_ready_record({"messages": []}))
        self.assertFalse(
            TaskManagerCollectorAdapter._is_eval_ready_record(
                {"lf_ok": False, "traces": [{"messages": [{"role": "user", "content": "hi"}]}]}
            )
        )
        self.assertTrue(
            TaskManagerCollectorAdapter._is_eval_ready_record(
                {"traces": [{"messages": [{"role": "user", "content": "hi"}]}]}
            )
        )
        self.assertTrue(
            TaskManagerCollectorAdapter._is_eval_ready_record(
                {"messages": [{"role": "user", "content": "hi"}]}
            )
        )
        # Defer incomplete records (has_final_answer=False / litefuse_complete=False) until terminal flush
        incomplete_rec = {
            "meta": {"has_final_answer": False, "litefuse_complete": False},
            "traces": [{"messages": [{"role": "user", "content": "hi"}]}],
        }
        self.assertFalse(TaskManagerCollectorAdapter._is_eval_ready_record(incomplete_rec, allow_incomplete=False))
        self.assertTrue(TaskManagerCollectorAdapter._is_eval_ready_record(incomplete_rec, allow_incomplete=True))

        # 2) End-to-end poller race: empty shell written first, later os.replace'd with full trace
        online_cfg = load_config(
            env={
                "INTERNAL_EVAL_COLLECTOR_MODE": "task_manager",
                "INTERNAL_EVAL_TASK_MANAGER_BASE_URL": self.tm.base_url,
                "INTERNAL_EVAL_TASK_MANAGER_USER_ID": "test_user",
                "INTERNAL_EVAL_TASK_MANAGER_ONLINE_TEMPLATE_TASK_ID": "tpl_online",
                "INTERNAL_EVAL_TASK_MANAGER_DROP_ROOT": self.tmp.name,
                "INTERNAL_EVAL_TASK_MANAGER_POLL_INTERVAL_SEC": "0.05",
                "INTERNAL_EVAL_TASK_MANAGER_RECOVERY_INTERVAL_SEC": "0.5",
                "INTERNAL_EVAL_TASK_MANAGER_DROP_WAIT_TIMEOUT_SEC": "2.0",
            },
            env_file=Path("/nonexistent_env_file"),
        )
        adapter = TaskManagerCollectorAdapter(online_cfg)
        run = {"run_id": "version_20261130_aime_expert_race", "model": "aime_expert", "version_tag": "20261130", "runtime": {}}
        cands = [{"candidate_key": "candidate_model_2", "agent_id": "", "online": True, "description": "线上新版"}]
        targets = [{"case_key": "eq_00001", "eq_index": 1, "question": "Q1", "source_trace_id": "t1"}]
        received: list[dict[str, Any]] = []
        done_ev = threading.Event()
        state = adapter.dispatch(
            run=run,
            live_candidates=cands,
            targets=targets,
            already_ingested={"candidate_model_2": set()},
            on_traces=lambda _k, batch: received.extend(batch),
            on_candidate_done=lambda *_a: done_ev.set(),
            on_inference_progress=lambda _p: None,
            save_tm_state=lambda _s: None,
            cancel_check=lambda: False,
        )
        drop_file = Path(state["task_drop_dir"]) / "online-expert.jsonl"
        # First write empty-messages shell (simulating LiteFuse not yet flushed)
        drop_file.write_text(
            json.dumps({"case_id": f"{run['run_id']}_eq_00001", "traces": [{"meta": {}, "messages": []}]}) + "\n",
            encoding="utf-8",
        )
        time.sleep(0.2)
        self.assertEqual(len(received), 0, "Empty-messages trace shell must NOT be ingested")

        # Simulate ab_build atomic os.replace with populated messages
        tmp_file = drop_file.with_suffix(".jsonl.tmp")
        tmp_file.write_text(
            json.dumps(
                {
                    "case_id": f"{run['run_id']}_eq_00001",
                    "traces": [
                        {
                            "meta": {"trace_id": "tr_repaired_1"},
                            "messages": [
                                {"role": "user", "type": "user_question", "content": "Q1"},
                                {"role": "assistant", "type": "final_answer", "content": "A1"},
                            ],
                        }
                    ],
                }
            )
            + "\n",
            encoding="utf-8",
        )
        tmp_file.replace(drop_file)
        self.tm.task_status = "completed"
        self.assertTrue(done_ev.wait(timeout=5.0))
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0]["case_key"], "eq_00001")

    def test_multiturn_dropped_trace_aligns_user_question_to_target(self) -> None:
        raw_rec = {
            "meta": {"has_final_answer": True, "litefuse_complete": True},
            "traces": [
                {
                    "meta": {"trace_id": "tr_turn3"},
                    "messages": [
                        {"role": "user", "type": "user_question", "content": "[2026-11-30T07:35:20-05:00] Turn 1 daily brief"},
                        {"role": "assistant", "type": "final_answer", "content": "Locked in for Turn 3."},
                    ],
                }
            ],
        }
        norm = TaskManagerCollectorAdapter._normalize_dropped_trace(
            raw_rec,
            run={"run_id": "r1", "version_tag": "20261130"},
            candidate={"candidate_key": "candidate_model_2", "description": "新版"},
            step_key="online-expert",
            task_id="tm1",
            fallback_case_key="eq_00011",
            fallback_question="Don't redo it. Just lock in this correct manner.",
            is_multi_turn=True,
        )
        self.assertEqual(
            norm["traces"][0]["messages"][0]["content"],
            "Don't redo it. Just lock in this correct manner.",
        )
        self.assertIn("Turn 1 daily brief", norm["meta"]["original_dropped_user_question"])

    def test_multiturn_dropped_trace_preserves_full_turn_sequence(self) -> None:
        raw_rec = {
            "meta": {"has_final_answer": True, "litefuse_complete": True, "n_turns": 3},
            "traces": [
                {
                    "meta": {"trace_id": "tr_turn3_full"},
                    "messages": [
                        {"role": "user", "type": "user_question", "content": "[2026-11-30T08:11:10-05:00] Turn 1 daily brief"},
                        {"type": "llm_turn", "name": "llm-call-0"},
                        {"role": "user", "type": "user_question", "content": "[2026-11-30T08:14:27-05:00] Turn 2 why missing"},
                        {"type": "llm_turn", "name": "llm-call-0"},
                        {"role": "user", "type": "user_question", "content": "[2026-11-30T08:14:46-05:00] Don't redo it. Just lock in this correct manner."},
                        {"role": "assistant", "type": "final_answer", "content": "Locked in for Turn 3."},
                    ],
                }
            ],
        }
        norm = TaskManagerCollectorAdapter._normalize_dropped_trace(
            raw_rec,
            run={"run_id": "r1", "version_tag": "20261130"},
            candidate={"candidate_key": "candidate_model_2", "description": "新版"},
            step_key="online-expert",
            task_id="tm1",
            fallback_case_key="eq_00011",
            fallback_question="Don't redo it. Just lock in this correct manner.",
            is_multi_turn=True,
        )
        msgs = norm["traces"][0]["messages"]
        self.assertEqual(msgs[0]["content"], "[2026-11-30T08:11:10-05:00] Turn 1 daily brief")
        self.assertEqual(msgs[4]["content"], "[2026-11-30T08:14:46-05:00] Don't redo it. Just lock in this correct manner.")
        self.assertNotIn("original_dropped_user_question", norm["meta"])

    def test_trigger_recovery_skips_start_when_task_already_running(self) -> None:
        class _FakeRunningClient:
            def __init__(self) -> None:
                self.start_calls = 0

            def get_task(self, _task_id: str) -> dict:
                return {"status": "running", "partial_count": 0, "failed_count": 2}

            def iter_all_items(self, _task_id: str, *, status: str) -> list[dict]:
                return [{"id": "it1", "error": "timeout"}] if status == "failed" else []

            def reset_failed(self, _task_id: str) -> dict:
                return {"reset_count": 2}

            def start_task(self, _task_id: str) -> dict:
                self.start_calls += 1
                raise AssertionError("start_task must not be called while task is already running")

        fake = _FakeRunningClient()
        adapter = TaskManagerCollectorAdapter(self.cfg)
        rec = adapter._trigger_recovery(fake, "tm_running_1")  # type: ignore[arg-type]
        self.assertEqual(fake.start_calls, 0)
        self.assertIn("reset_failed(count=2)", rec["actions"])
        self.assertNotIn("start", rec["actions"])

    def test_cancel_is_decoupled_from_task_manager(self) -> None:
        adapter = TaskManagerCollectorAdapter(self.cfg)
        self.tm.cancel_calls = 0
        # Even when runtime holds an active TM task_id, cancel() must NOT cascade-cancel TaskManager
        run = {"run_id": "r_cancel_decoupled", "runtime": {"task_manager": {"task_id": "tm_keep_alive"}}}
        adapter.cancel(run)
        self.assertEqual(self.tm.cancel_calls, 0)


if __name__ == "__main__":
    unittest.main()
