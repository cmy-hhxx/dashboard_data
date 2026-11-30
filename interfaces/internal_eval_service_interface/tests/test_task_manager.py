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


if __name__ == "__main__":
    unittest.main()
