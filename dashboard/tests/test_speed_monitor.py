"""Speed monitor & live gateway telemetry tests."""
import http.client
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DASHBOARD = Path(__file__).resolve().parents[1]
if str(DASHBOARD) not in sys.path:
    sys.path.insert(0, str(DASHBOARD))

import speed_monitor  # noqa: E402
import server  # noqa: E402


class InputCountTests(unittest.TestCase):
    """Counting must stop at the last complete line and keep sessions distinct."""

    def test_counts_only_complete_lines(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "2026-11-18.jsonl"
            rows = [
                {"meta": {"session_id": "s1"}, "traces": [{"a": 1}, {"b": 2}]},
                {"meta": {"session_id": "s1"}, "traces": [{"c": 3}]},
                {"meta": {"session_id": "s2"}, "traces": [{"d": 4}]},
            ]
            complete = "".join(json.dumps(r) + "\n" for r in rows).encode()
            path.write_bytes(complete + b'{"meta": {"session_id": "s3"')
            counts = speed_monitor._count_local_input_files([(str(path), 0)])[str(path)]
            self.assertEqual(counts["lines"], 3)
            self.assertEqual(counts["traces"], 2)
            self.assertEqual(counts["sessions"], ["s1", "s2"])
            self.assertEqual(counts["keys"], ["S:s1", "S:s2"])
            self.assertEqual(counts["used"], len(complete))
            # Appending the rest counts only the new part.
            path.write_bytes(complete + b'{"meta": {"session_id": "s3"}, "traces": []}\n')
            more = speed_monitor._count_local_input_files([(str(path), counts["used"])])[str(path)]
            self.assertEqual(more["lines"], 1)
            self.assertEqual(more["sessions"], ["s3"])
            self.assertEqual(more["keys"], ["S:s3"])
            self.assertEqual(more["used"], len(b'{"meta": {"session_id": "s3"}, "traces": []}\n'))


class InputRewriteTests(unittest.TestCase):
    """A rewritten input file must replace old counts; pending must be a set difference."""

    def tearDown(self):
        speed_monitor.reset_for_test()

    def _setup(self, folder: Path):
        in_root = folder / "eval_input/0_daily_eval_input/aime_fast"
        out_root = folder / "eval_output/0_daily_eval"
        in_root.mkdir(parents=True)
        (out_root / ".keys/aime_fast").mkdir(parents=True)
        speed_monitor.reset_for_test(folder / "cache", {
            "output_root": str(out_root),
            "input_root": str(folder / "eval_input/0_daily_eval_input"),
            "lost_input_root": str(folder / "eval_input/1_lost_user_eval"),
            "lost_output_root": str(folder / "eval_output/1_lost_user_eval"),
            "cluster_root": str(folder / "eval_output/cluster"),
        })
        return in_root, out_root

    @staticmethod
    def _row(sid: str, tid: str) -> str:
        return json.dumps({"meta": {"session_id": sid}, "traces": [{"meta": {"trace_id": tid}}]}) + "\n"

    def test_rewrite_larger_replaces_counts(self):
        with tempfile.TemporaryDirectory() as folder:
            in_root, _ = self._setup(Path(folder))
            path = in_root / "2026-11-18.jsonl"
            path.write_text(self._row("s1", "t1") + self._row("s2", "t2"), encoding="utf-8")
            speed_monitor.refresh_inputs()
            self.assertEqual(speed_monitor._STATE["input"]["aime_fast"]["traces"], 2)

            # Upstream cleaning rewrites the whole file (larger, different content).
            path.write_text(
                self._row("s3", "t3") + self._row("s4", "t4") + self._row("s5", "t5"),
                encoding="utf-8",
            )
            speed_monitor.refresh_inputs()
            row = speed_monitor._STATE["input_files"][str(path)]
            self.assertEqual(row["lines"], 3)
            self.assertEqual(row["traces"], 3)
            self.assertEqual(speed_monitor._STATE["input"]["aime_fast"]["traces"], 3)

    def test_same_size_rewrite_with_preserved_mtime_is_detected(self):
        with tempfile.TemporaryDirectory() as folder:
            in_root, _ = self._setup(Path(folder))
            path = in_root / "2026-11-18.jsonl"
            path.write_text(self._row("s1", "t1") + self._row("s2", "t2"), encoding="utf-8")
            speed_monitor.refresh_inputs()
            st = path.stat()

            # Same byte size, same mtime (upstream cleaning preserves it), new trace ids.
            path.write_text(self._row("s1", "t9") + self._row("s2", "t8"), encoding="utf-8")
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
            self.assertEqual(path.stat().st_size, st.st_size)
            self.assertEqual(path.stat().st_mtime_ns, st.st_mtime_ns)

            speed_monitor.refresh_inputs()
            keys = speed_monitor._STATE["input_ids"][str(path)]
            self.assertEqual(keys, ["T:t8", "T:t9"])

    def test_pending_is_input_minus_evaluated(self):
        with tempfile.TemporaryDirectory() as folder:
            in_root, out_root = self._setup(Path(folder))
            (in_root / "2026-11-18.jsonl").write_text(
                self._row("s1", "t1") + self._row("s2", "t2") + self._row("s3", "t3"),
                encoding="utf-8",
            )
            # t1 evaluated; t9 was evaluated but is no longer in the input (must not inflate).
            (out_root / ".keys/aime_fast/aime_fast_attribution-2026-11-18.keys").write_text(
                json.dumps(["s1", ["t1"]]) + "\n" + json.dumps(["s9", ["t9"]]) + "\n",
                encoding="utf-8",
            )
            speed_monitor.refresh_inputs()
            data = speed_monitor.payload()
            self.assertEqual(data["input_traces"], 3)
            self.assertEqual(data["attr_traces"], 1)
            self.assertEqual(data["remaining_traces"], 2)

    def test_outputs_count_when_keys_sidecar_missing(self):
        """2026-11-06 起的 fast 只有 .meta、没有 .keys；输出文件必须照常算已评测。"""
        with tempfile.TemporaryDirectory() as folder:
            in_root, out_root = self._setup(Path(folder))
            (in_root / "2026-11-18.jsonl").write_text(
                self._row("s1", "t1") + self._row("s2", "t2") + self._row("s3", "t3"),
                encoding="utf-8",
            )
            (out_root / "aime_fast").mkdir(parents=True)
            att = out_root / "aime_fast/aime_fast_attribution-2026-11-18.jsonl"
            att.write_text(
                json.dumps({"session_meta": {"session_id": "s1"},
                            "turns": [{"meta": {"session_id": "s1", "trace_id": "t1"}, "problem": [{}]}]}) + "\n"
                + json.dumps({"session_meta": {"session_id": "s2"},
                              "turns": [{"meta": {"session_id": "s2", "trace_id": "t2"}, "problem": []}]}) + "\n",
                encoding="utf-8",
            )
            speed_monitor.collect_outputs()
            speed_monitor.refresh_inputs()
            data = speed_monitor.payload()
            self.assertEqual(data["input_traces"], 3)
            self.assertEqual(data["attr_traces"], 2)
            self.assertEqual(data["remaining_traces"], 1)
            model = next(m for m in data["models"] if m["name"] == "aime_fast")
            self.assertEqual(model["attr"], 2)
            day = next(d for d in model["dates"] if d["date"] == "2026-11-18")
            self.assertEqual(day["attr"], 2)
            self.assertEqual(day["remaining_traces"], 1)


class _MockGateway(BaseHTTPRequestHandler):
    def do_GET(self):
        auth = self.headers.get("Authorization")
        if auth != "Bearer secret-test-key":
            self.send_response(401)
            self.end_headers()
            return
        if self.path == "/ai-gateway/v1/models":
            body = json.dumps({"data": [{"id": "deepseek-v4.1-flash"}]}).encode()
        elif self.path == "/ai-gateway/key/info":
            body = json.dumps({
                "info": {
                    "last_active": "2026-11-18T04:20:00+00:00",
                    "soft_budget_cooldown": False,
                    "blocked": False,
                    "models": ["deepseek-v4.1-flash"],
                    "metadata": {
                        "maas_qos": {
                            "workload": "online",
                            "models": {
                                "deepseek-v4.1-flash": {
                                    "rules": [{
                                        "windows": [{"start": "00:00", "end": "24:00", "rpm": 500}],
                                    }],
                                },
                            },
                        },
                    },
                },
            }).encode()
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass


class SpeedMonitorTests(unittest.TestCase):
    def tearDown(self):
        speed_monitor.reset_for_test()

    def test_local_collection_live_gateway_rpm_parts_and_locks(self):
        gw = ThreadingHTTPServer(("127.0.0.1", 0), _MockGateway)
        gw_thread = threading.Thread(target=gw.serve_forever, daemon=True)
        gw_thread.start()
        try:
            port = gw.server_address[1]
            gw_base = f"http://127.0.0.1:{port}/ai-gateway/v1"
            with tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                in_root = root / "eval_input/0_daily_eval_input/aime_fast"
                out_root = root / "eval_output/0_daily_eval"
                chunk_root = root / "eval_input/0_daily_eval_chunks/aime_fast/2026-11-18"
                runtime_root = root / "runtime"
                cache_dir = root / "cache"
                in_root.mkdir(parents=True)
                (out_root / "aime_fast/compact").mkdir(parents=True)
                (out_root / ".keys/aime_fast").mkdir(parents=True)
                (out_root / ".orchestrator/queue").mkdir(parents=True)
                (out_root / ".orchestrator/locks/aime_fast__2026-11-18.c000001").mkdir(parents=True)
                (out_root / ".parts/aime_fast/aime_fast_attribution-2026-11-18.jsonl").mkdir(parents=True)
                (out_root / ".parts/aime_fast/compact/aime_fast_compact-2026-11-18.jsonl").mkdir(parents=True)
                chunk_root.mkdir(parents=True)
                (runtime_root / "orchestrator-state").mkdir(parents=True)
                (runtime_root / "config").mkdir(parents=True)

                # Input + output + keys
                (in_root / "2026-11-18.jsonl").write_text(
                    json.dumps({"meta": {"session_id": "s1"}, "traces": [{"meta": {"trace_id": "t1"}}]}) + "\n"
                    + json.dumps({"meta": {"session_id": "s1"}, "traces": [{"meta": {"trace_id": "t2"}}]}) + "\n",
                    encoding="utf-8",
                )
                (out_root / "aime_fast/aime_fast_attribution-2026-11-18.jsonl").write_text(
                    json.dumps({
                        "session_meta": {"session_id": "s1"},
                        "turns": [{"meta": {"trace_id": "t1"}, "problem": [{"p": 1}]}],
                    }) + "\n",
                    encoding="utf-8",
                )
                (out_root / "aime_fast/compact/aime_fast_compact-2026-11-18.jsonl").write_text(
                    json.dumps({"session_meta": {"session_id": "s1"}, "turns": [{"components": ["a"]}]}) + "\n",
                    encoding="utf-8",
                )
                (out_root / ".keys/aime_fast/aime_fast_attribution-2026-11-18.keys").write_text(
                    json.dumps(["s1", ["t1"]]) + "\n", encoding="utf-8",
                )
                (chunk_root / "000001.jsonl").write_text("{}\n", encoding="utf-8")
                (chunk_root / "000002.jsonl").write_text("{}\n", encoding="utf-8")
                (out_root / ".orchestrator/queue/aime_fast__2026-11-18.c000001.state").write_text(
                    "1:1\nrunning\n0\n", encoding="utf-8",
                )
                (out_root / ".orchestrator/queue/aime_fast__2026-11-18.c000002.state").write_text(
                    "1:1\n0\n0\n", encoding="utf-8",
                )
                lock_dir = out_root / ".orchestrator/locks/aime_fast__2026-11-18.c000001"
                (lock_dir / "owner").write_text("2", encoding="utf-8")
                (lock_dir / "created").write_text(str(int(time.time() - 90)), encoding="utf-8")
                (lock_dir / "heartbeat").write_text("", encoding="utf-8")

                # Gateway & control files
                (runtime_root / "orchestrator-state/gateway-health.json").write_text(json.dumps({
                    "healthy": [gw_base],
                    "assignments": {"channel.evaluation-gateway": gw_base},
                }), encoding="utf-8")
                (runtime_root / "control.json").write_text(json.dumps({
                    "concurrency": 34, "modelRequests": 17, "heavyModelRequests": 4,
                    "compactBacklog": 3, "paused": False, "channels": {"evaluation-gateway": 17},
                }), encoding="utf-8")
                (runtime_root / "rpm-limit.json").write_text(json.dumps({
                    "rpm": 500, "permits": 17, "updated_at": "2026-11-18T04:22:28Z",
                }), encoding="utf-8")
                (runtime_root / "config/config.ini").write_text(
                    f"[channel.evaluation-gateway]\nbase_url = {gw_base}\napi_key = secret-test-key\nmodels = deepseek-v4.1-flash\n",
                    encoding="utf-8",
                )

                # Seed v5 stats cache to verify __total normalization
                cache_dir.mkdir(parents=True)
                (cache_dir / "speed_stats.json").write_text(json.dumps({
                    "version": 5,
                    "history": [
                        {"t": time.time() - 320, "a": 100, "c": 100, "k": 200},
                        {"t": time.time() - 20, "a": 110, "c": 110, "k": 220},
                    ],
                }), encoding="utf-8")

                speed_monitor.reset_for_test(cache_dir, {
                    "output_root": str(out_root),
                    "input_root": str(root / "eval_input/0_daily_eval_input"),
                    "chunk_root": str(root / "eval_input/0_daily_eval_chunks"),
                    "lost_input_root": str(root / "eval_input/1_lost_user_eval"),
                    "lost_output_root": str(root / "eval_output/1_lost_user_eval"),
                    "cluster_root": str(root / "eval_output/cluster"),
                    "runtime_root": str(runtime_root),
                    "gateway_state": str(runtime_root / "orchestrator-state/gateway-health.json"),
                    "conf_ini": str(runtime_root / "config/config.ini"),
                })
                speed_monitor._load_stats()
                speed_monitor.refresh_inputs()
                speed_monitor.collect_outputs()

                # Append live .parts rows and simulate 30s elapsed since seed
                with speed_monitor._LOCK:
                    speed_monitor._STATE["parts_seeded_at"] = time.time() - 30.0
                attr_part = out_root / ".parts/aime_fast/aime_fast_attribution-2026-11-18.jsonl/w0.jsonl"
                comp_part = out_root / ".parts/aime_fast/compact/aime_fast_compact-2026-11-18.jsonl/w0.jsonl"
                attr_part.write_text(json.dumps({"turns": [{"problem": [1, 2]}]}) + "\n", encoding="utf-8")
                comp_part.write_text(json.dumps({"turns": [{"components": ["a", "b", "c"]}]}) + "\n", encoding="utf-8")

                speed_monitor.collect_outputs()
                data = speed_monitor.payload()

                self.assertTrue(data["available"])
                self.assertTrue(data["ok"])
                self.assertEqual((data["input_sessions"], data["input_traces"]), (1, 2))
                self.assertEqual((data["attr_sessions"], data["attr_traces"]), (1, 1))
                self.assertEqual((data["queue"]["done"], data["queue"]["running"]), (1, 1))
                self.assertEqual(len(data["queue"]["locks"]), 1)
                self.assertEqual(data["queue"]["locks"][0]["owner"], "2")

                gw_block = data["gateways"]
                self.assertEqual((gw_block["count"], gw_block["healthy"], gw_block["rpm_limit"]), (1, 1, 500))
                # 限额必须标成来自 key 的实时值，而不是 harness 的 rpm-limit.json 缓存。
                self.assertEqual(gw_block["rpm_source"], "key")
                self.assertEqual(gw_block["items"][0]["rpm_source"], "key")
                self.assertGreater(gw_block["realtime_rpm"], 0)
                self.assertGreater(gw_block["parts_attr_rate"], 0)
                self.assertGreater(gw_block["parts_compact_rate"], 0)
                self.assertEqual(gw_block["active_writers"], 2)
                self.assertEqual(gw_block["control"]["model_requests"], 17)
                item = gw_block["items"][0]
                self.assertEqual(item["code"], 200)
                self.assertTrue(item["healthy"])
                self.assertEqual(item["models"], ["deepseek-v4.1-flash"])
                self.assertIsNotNone(item["latency_ms"])
                self.assertIsNotNone(item["active_ago_s"])
                self.assertTrue(len(data["rpm_history"]) >= 1)
        finally:
            gw.shutdown()
            gw.server_close()

    def test_server_serves_speed_json_no_store_with_cors(self):
        speed_monitor.reset_for_test()
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=5)
            conn.request("GET", "/speed.json")
            res = conn.getresponse()
            body = json.loads(res.read())
            self.assertEqual(res.status, 200)
            self.assertEqual(res.getheader("Cache-Control"), "no-store")
            self.assertEqual(res.getheader("Access-Control-Allow-Origin"), "*")
            self.assertIn("available", body)
            conn.close()
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_48h_history_persistence_and_downtime_part_reseed(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            cache_dir = root / "cache"
            persist_file = root / "datasets" / "speed_stats.json"
            cache_dir.mkdir(parents=True)
            persist_file.parent.mkdir(parents=True)
            now = time.time()
            # Keep 47h points, drop 49h points; simulate a 10-minute downtime gap in saved_at
            sample = {
                "version": 6,
                "history": [
                    {"t": now - 49 * 3600, "a": 100, "c": 100, "k": 100},
                    {"t": now - 47 * 3600, "a": 200, "c": 200, "k": 200},
                    {"t": now - 600, "a": 300, "c": 300, "k": 300},
                ],
                "rpm_history": [
                    {"t": now - 49 * 3600, "rpm": 10.0, "pa": 1.0, "pc": 1.0},
                    {"t": now - 47 * 3600, "rpm": 240.0, "pa": 6.0, "pc": 8.0},
                ],
                "queue_history": [
                    {"t": now - 49 * 3600, "done": 1},
                    {"t": now - 30 * 3600, "done": 12},
                ],
                "part_files": {"stale.jsonl": {"size": 100}},
                "parts_seeded": True,
                "parts_seeded_at": now - 900,
                "part_events": [{"t": now - 600, "a": 5, "c": 5, "r": 50}],
                "saved_at": now - 600,
            }
            persist_file.write_text(json.dumps(sample), encoding="utf-8")
            # Corrupt the primary cache file to verify fallback to persistent mirror
            (cache_dir / "speed_stats.json").write_text("{corrupt", encoding="utf-8")

            speed_monitor.reset_for_test(cache_dir=cache_dir)
            self.assertFalse(speed_monitor._load_stats(cache_dir / "speed_stats.json"))
            self.assertTrue(speed_monitor._load_stats(persist_file))
            self.assertEqual(len(speed_monitor._STATE["history"]), 2)
            self.assertEqual(len(speed_monitor._STATE["rpm_history"]), 1)
            self.assertEqual(len(speed_monitor._STATE["queue_history"]), 1)
            # Downtime > 90s must reset parts baseline to prevent post-restart RPM spike
            self.assertFalse(speed_monitor._STATE["parts_seeded"])
            self.assertEqual(speed_monitor._STATE["part_files"], {})

    def test_rpm_window_anchoring_no_clamping_and_gateway_allocation(self):
        now = time.time()
        scan_t = now - 28.0  # Simulate 28s elapsed since last Ceph scan (still within rpm_window)
        # 1. No artificial clamping when burst exceeds rpm_limit
        events = [
            {"t": scan_t - 150.0, "a": 20, "c": 0, "r": 300},
            {"t": scan_t - 90.0, "a": 20, "c": 0, "r": 300},
            {"t": scan_t - 30.0, "a": 20, "c": 0, "r": 450},
        ]
        pa, pc, rpm, span = speed_monitor._parts_rates(events, scan_t - 300.0, scan_t, 180, rpm_limit=300)
        # 1050 requests / 180s * 60 = 350.0 RPM (must NOT be silently clipped to 300)
        self.assertEqual(rpm, 350.0)
        self.assertEqual(span, 180)
        self.assertEqual((pa, pc), (20.0, 0.0))

        # 2. payload() anchors to updated_at so inter-poll wall-clock drift doesn't drop the oldest event
        speed_monitor.reset_for_test()
        with speed_monitor._LOCK:
            speed_monitor._STATE["available"] = True
            speed_monitor._STATE["mode"] = "local"
            speed_monitor._STATE["ok"] = True
            speed_monitor._STATE["updated_at"] = scan_t
            speed_monitor._STATE["parts_seeded"] = True
            speed_monitor._STATE["parts_seeded_at"] = scan_t - 300.0
            speed_monitor._STATE["part_events"] = speed_monitor.collections.deque(events)
            speed_monitor._STATE["gateways"] = {
                "gw-a": {"name": "gw-a", "ok": True, "healthy": True, "code": 200, "rpm_limit": 300, "rpm_source": "key"},
                "gw-b": {"name": "gw-b", "ok": True, "healthy": True, "code": 200, "rpm_limit": 100, "rpm_source": "key"},
                "gw-dead": {"name": "gw-dead", "ok": False, "healthy": False, "code": 502, "rpm_limit": 200, "rpm_source": "key"},
            }
        data = speed_monitor.payload()
        gw = data["gateways"]
        # Exact 350.0 preserved despite 28s wall-clock drift; offline gateway excluded from limit & RPM
        self.assertEqual(gw["realtime_rpm"], 350.0)
        self.assertEqual(gw["parts_attr_rate"], 20.0)
        self.assertEqual(gw["rpm_limit"], 400)
        self.assertEqual(gw["rpm_method"], "parts_estimate")
        by_name = {it["name"]: it for it in gw["items"]}
        self.assertEqual(by_name["gw-a"]["rpm"], 262.5)
        self.assertEqual(by_name["gw-b"]["rpm"], 87.5)
        self.assertEqual(by_name["gw-dead"]["rpm"], 0.0)
        self.assertAlmostEqual(sum(it["rpm"] for it in gw["items"]), gw["realtime_rpm"], places=1)

        # 3. Equal split across healthy gateways when rpm_limit is absent (must not over-allocate 100% + 50%)
        with speed_monitor._LOCK:
            speed_monitor._STATE["gateways"] = {
                "gw-1": {"name": "gw-1", "ok": True, "healthy": True, "code": 200, "rpm_limit": None, "rpm_source": "none"},
                "gw-2": {"name": "gw-2", "ok": True, "healthy": True, "code": 200, "rpm_limit": None, "rpm_source": "none"},
            }
        data2 = speed_monitor.payload()
        by_name2 = {it["name"]: it for it in data2["gateways"]["items"]}
        self.assertEqual(by_name2["gw-1"]["rpm"], 175.0)
        self.assertEqual(by_name2["gw-2"]["rpm"], 175.0)

    def test_pg_payload_exposes_live_gateway_rpm_and_utilization(self):
        from unittest import mock

        gw = ThreadingHTTPServer(("127.0.0.1", 0), _MockGateway)
        gw_thread = threading.Thread(target=gw.serve_forever, daemon=True)
        gw_thread.start()
        try:
            port = gw.server_address[1]
            gw_base = f"http://127.0.0.1:{port}/ai-gateway/v1"
            now = time.time()
            cur_min = (int(now) // 60) * 60
            with tempfile.TemporaryDirectory() as folder:
                rt = Path(folder) / "runtime"
                (rt / "config").mkdir(parents=True)
                (rt / "config/config.ini").write_text(
                    f"[channel.evaluation-gateway]\nbase_url = {gw_base}\napi_key = secret-test-key\nmodels = deepseek-v4.1-flash\n",
                    encoding="utf-8",
                )
                (rt / "control.json").write_text(
                    json.dumps({"modelRequests": 200, "concurrency": 150, "paused": False, "channels": {"evaluation-gateway": 200}}),
                    encoding="utf-8",
                )
                (rt / "rpm-limit.json").write_text(
                    json.dumps({"rpm": 500, "replicas": 3, "target_rpm": 475.0}),
                    encoding="utf-8",
                )

                class _FakeCursor:
                    def __init__(self):
                        self._rows = []

                    def __enter__(self):
                        return self

                    def __exit__(self, *a):
                        return False

                    def execute(self, sql, params=None):
                        s = " ".join(sql.split())
                        if "GROUP BY i.model, i.biz_day" in s:
                            self._rows = [{
                                "model": "aime_fast", "biz_day": "2026-11-27",
                                "input_traces": 100, "input_sessions": 50,
                                "attr_traces": 80, "attr_sessions": 40,
                                "compact_cnt": 80, "items_cnt": 160,
                                "pending_cnt": 15, "claimed_cnt": 5, "retrying_cnt": 0,
                                "pending_new_cnt": 20, "pending_reeval_cnt": 0,
                                "failed_cnt": 0, "skipped_cnt": 0,
                            }]
                        elif "GROUP BY i.model" in s:
                            self._rows = [{"model": "aime_fast", "input_sessions": 50, "attr_sessions": 40}]
                        elif "COALESCE(u.is_lost" in s:
                            self._rows = [{"input_sessions": 0, "input_traces": 0, "attr_sessions": 0, "attr_traces": 0, "attr_items": 0}]
                        elif "WHERE p.cluster_code IS NULL" in s:
                            self._rows = [{"model": "aime_fast", "biz_day": "2026-11-27", "pending_traces": 10, "pending_problems": 20}]
                        elif "probs_g1" in s:
                            # 10 traces/min over 4 recent minutes: each trace has 2 probs -> (1 + 2*3 + 13) = 20 reqs/trace -> 200 reqs/min
                            self._rows = [
                                {"b_s": cur_min - 180, "attr_cnt": 10, "comp_cnt": 10, "probs_g1": 20},
                                {"b_s": cur_min - 120, "attr_cnt": 10, "comp_cnt": 10, "probs_g1": 20},
                                {"b_s": cur_min - 60, "attr_cnt": 10, "comp_cnt": 10, "probs_g1": 20},
                                {"b_s": cur_min, "attr_cnt": 10, "comp_cnt": 10, "probs_g1": 20},
                            ]
                        elif "MAX(evaluated_at)" in s:
                            self._rows = [{"max_eval": None}]
                        elif "clustered_at" in s and "GROUP BY 1" in s:
                            self._rows = []
                        elif "MAX(clustered_at)" in s:
                            self._rows = [{"max_cl": None}]
                        elif "human_read_overlays" in s:
                            self._rows = [{"b_s": cur_min - 60, "hr_attr": 10, "hr_comp": 5}]
                        elif "eval_status = 'claimed'" in s:
                            self._rows = [{"model": "aime_fast", "worker": "va-0", "claimed_cnt": 5, "expired_cnt": 0, "last_upd": None}]
                        else:
                            self._rows = []

                    def fetchall(self):
                        return list(self._rows)

                    def fetchone(self):
                        return self._rows[0] if self._rows else None

                class _FakeConn:
                    def __enter__(self):
                        return self

                    def __exit__(self, *a):
                        return False

                    def cursor(self):
                        return _FakeCursor()

                fake_pg = mock.MagicMock()
                fake_pg._ensure_pg.return_value = (None, lambda cfg, app_name="": _FakeConn(), None, None)
                fake_pg._load_pg_config.return_value = {}

                speed_monitor.reset_for_test(overrides={"runtime_root": str(rt), "conf_ini": str(rt / "config/config.ini")})
                with speed_monitor._PG_CACHE_LOCK:
                    speed_monitor._PG_CACHE["ts"] = 0.0
                    speed_monitor._PG_CACHE["payload"] = None
                with mock.patch.dict(sys.modules, {"pg_backend": fake_pg}):
                    data = speed_monitor._pg_payload()

                self.assertEqual(data["mode"], "pg")
                self.assertTrue(data["ok"])
                gw_block = data["gateways"]
                self.assertEqual((gw_block["count"], gw_block["healthy"], gw_block["rpm_limit"]), (1, 1, 500))
                self.assertEqual(gw_block["rpm_source"], "key")
                self.assertGreater(gw_block["realtime_rpm"], 100.0)
                self.assertIsNotNone(gw_block["rpm_utilization"])
                self.assertAlmostEqual(gw_block["rpm_utilization"], gw_block["realtime_rpm"] / 500.0, places=3)
                self.assertEqual(len(gw_block["items"]), 1)
                self.assertAlmostEqual(gw_block["items"][0]["rpm_utilization"], gw_block["rpm_utilization"], places=3)
                self.assertGreaterEqual(len(data["rpm_history"]), 4)
        finally:
            gw.shutdown()
            gw.server_close()

    def test_pg_payload_reeval_and_edge_statuses_consistency(self):
        from unittest import mock

        now = time.time()
        cur_min = (int(now) // 60) * 60
        seen_sql: list[str] = []

        class _FakeCursor:
            def __init__(self):
                self._rows = []

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=None):
                s = " ".join(sql.split())
                seen_sql.append(s)
                if "GROUP BY i.model, i.biz_day" in s:
                    # 100 input = 80 evaluated + 15 pending_reeval (10 pending + 3 claimed + 2 retrying) + 2 failed + 1 skipped (Wait: 80+15+2+3=100)
                    self._rows = [{
                        "model": "aime_expert", "biz_day": "2026-11-27",
                        "input_traces": 100, "input_sessions": 40,
                        "attr_traces": 80, "attr_sessions": 32,
                        "compact_cnt": 80, "items_cnt": 120,
                        "pending_cnt": 10, "claimed_cnt": 3, "retrying_cnt": 2,
                        "pending_new_cnt": 0, "pending_reeval_cnt": 15,
                        "failed_cnt": 2, "skipped_cnt": 3,
                    }]
                elif "GROUP BY i.model" in s:
                    self._rows = [{"model": "aime_expert", "input_sessions": 40, "attr_sessions": 32}]
                elif "COALESCE(u.is_lost" in s:
                    self._rows = [{"input_sessions": 0, "input_traces": 0, "attr_sessions": 0, "attr_traces": 0, "attr_items": 0}]
                elif "WHERE p.cluster_code IS NULL" in s:
                    self._rows = [{"model": "aime_expert", "biz_day": "2026-11-27", "pending_traces": 10, "pending_problems": 18}]
                elif "probs_g1" in s:
                    self._rows = [
                        {"b_s": cur_min - 120, "attr_cnt": 5, "comp_cnt": 5, "probs_g1": 10},
                        {"b_s": cur_min - 60, "attr_cnt": 5, "comp_cnt": 5, "probs_g1": 10},
                    ]
                elif "MAX(evaluated_at)" in s:
                    self._rows = [{"max_eval": None}]
                elif "clustered_at" in s and "GROUP BY 1" in s:
                    self._rows = []
                elif "MAX(clustered_at)" in s:
                    self._rows = [{"max_cl": None}]
                elif "human_read_overlays" in s:
                    self._rows = []
                elif "eval_status = 'claimed'" in s:
                    self._rows = [{"model": "aime_expert", "worker": "va-1", "claimed_cnt": 3, "expired_cnt": 0, "last_upd": None}]
                else:
                    self._rows = []

            def fetchall(self):
                return list(self._rows)

            def fetchone(self):
                return self._rows[0] if self._rows else None

        class _FakeConn:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def cursor(self):
                return _FakeCursor()

        fake_pg = mock.MagicMock()
        fake_pg._ensure_pg.return_value = (None, lambda cfg, app_name="": _FakeConn(), None, None)
        fake_pg._load_pg_config.return_value = {}

        speed_monitor.reset_for_test(overrides={"runtime_root": "", "conf_ini": ""})
        with speed_monitor._PG_CACHE_LOCK:
            speed_monitor._PG_CACHE["ts"] = 0.0
            speed_monitor._PG_CACHE["payload"] = None
        with mock.patch.dict(sys.modules, {"pg_backend": fake_pg}):
            data = speed_monitor._pg_payload()

        self.assertEqual(data["input_traces"], 100)
        self.assertEqual(data["attr_traces"], 80)
        self.assertEqual(data["remaining_traces"], 15)
        self.assertEqual(data["new_remaining_traces"], 0)
        self.assertEqual(data["reeval_remaining_traces"], 15)
        self.assertEqual(data["retrying_traces"], 2)
        self.assertEqual(data["failed_traces"], 2)
        self.assertEqual(data["skipped_traces"], 3)
        self.assertGreater(data["eta_minutes"], 0)
        self.assertEqual(data["cluster"]["traces"], 70)
        self.assertEqual(data["cluster"]["pending"], 10)
        self.assertEqual(data["cluster"]["traces"] + data["cluster"]["pending"], data["attr_traces"])
        self.assertEqual(data["queue"]["running"], 3)
        self.assertEqual(data["queue"]["retrying"], 2)
        self.assertEqual(data["queue"]["reeval_pending"], 15)
        self.assertEqual(len(data["pg_pipeline"]["active_workers"]), 1)
        self.assertEqual(data["pg_pipeline"]["active_workers"][0]["worker"], "va-1")
        day = data["models"][0]["dates"][0]
        self.assertEqual(day["remaining_traces"], 15)
        self.assertEqual(day["reeval_remaining"], 15)
        self.assertEqual(day["new_remaining"], 0)

        day_sql = next(s for s in seen_sql if "GROUP BY i.model, i.biz_day" in s)
        self.assertIn("i.eval_status = 'evaluated' AND o.output_id IS NOT NULL", day_sql)
        self.assertIn("'retrying'", day_sql)
        self.assertIn("pending_reeval_cnt", day_sql)
        uncl_sql = next(s for s in seen_sql if "WHERE p.cluster_code IS NULL" in s)
        self.assertIn("i.eval_status = 'evaluated'", uncl_sql)
        worker_sql = next(s for s in seen_sql if "eval_status = 'claimed'" in s and "GROUP BY 1, 2" in s)
        self.assertIn("claimed_by IS NOT NULL", worker_sql)

    def test_pg_internal_payload_active_queued_history_and_stage_timings(self):
        from datetime import datetime, timedelta, timezone
        from unittest import mock

        now_dt = datetime.now(timezone.utc)
        now = now_dt.timestamp()
        cur_min = (int(now) // 60) * 60

        class _FakeCursor:
            def __init__(self):
                self._rows = []

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=None):
                s = " ".join(sql.split())
                if "information_schema.columns" in s:
                    self._rows = [{"?column?": 1}]
                elif "WITH active_r AS" in s:
                    self._rows = [
                        {
                            "round_id": 101,
                            "round_key": "run_live_001",
                            "model": "aime_expert",
                            "eval_type": "internal_eval",
                            "version_tag": "ckpt_step_800",
                            "title": "训练中 ckpt_800",
                            "status": "evaluating",
                            "stage": "evaluating",
                            "requested_count": 100,
                            "actual_count": 100,
                            "created_at": now_dt - timedelta(minutes=15),
                            "finished_at": None,
                            "updated_at": now_dt - timedelta(seconds=5),
                            "extra": {
                                "runtime": {
                                    "started_at": (now_dt - timedelta(minutes=14)).isoformat(),
                                    "inference": {
                                        "tm_task_id": "tm-99",
                                        "tm_status": "running",
                                        "total_count": 100,
                                        "completed_count": 80,
                                        "partial_count": 5,
                                        "failed_count": 0,
                                        "active_count": 15,
                                        "last_poll_at": now_dt.isoformat(),
                                    },
                                }
                            },
                        },
                        {
                            "round_id": 102,
                            "round_key": "run_queue_002",
                            "model": "aime_fast",
                            "eval_type": "rsi",
                            "version_tag": "v1201",
                            "title": "RSI v1201",
                            "status": "queued",
                            "stage": "queued",
                            "requested_count": 50,
                            "actual_count": 50,
                            "created_at": now_dt - timedelta(minutes=3),
                            "finished_at": None,
                            "updated_at": now_dt - timedelta(minutes=3),
                            "extra": {},
                        },
                        {
                            "round_id": 100,
                            "round_key": "run_done_000",
                            "model": "aime_expert",
                            "eval_type": "rsi",
                            "version_tag": "v1130",
                            "title": "RSI v1130",
                            "status": "succeeded",
                            "stage": "succeeded",
                            "requested_count": 100,
                            "actual_count": 100,
                            "created_at": now_dt - timedelta(hours=4),
                            "finished_at": now_dt - timedelta(hours=3, minutes=30),
                            "updated_at": now_dt - timedelta(hours=3, minutes=30),
                            "extra": {"runtime": {"started_at": (now_dt - timedelta(hours=3, minutes=59)).isoformat()}},
                        },
                    ]
                elif "FROM public.ab_candidates c" in s:
                    self._rows = [
                        {
                            "round_id": 101, "candidate_id": 1, "candidate_idx": 1,
                            "candidate_key": "base", "description": "基线权重", "is_baseline": True, "source_mode": "slice",
                            "total_cases": 100, "pending_cnt": 0, "fetched_cnt": 0, "prepared_cnt": 0,
                            "evaluating_cnt": 0, "evaluated_cnt": 0, "translated_cnt": 0,
                            "ready_cnt": 100, "failed_cnt": 0, "rejected_cnt": 0,
                            "ready_5m": 100, "ready_1h": 100, "last_case_at": now_dt - timedelta(minutes=14),
                        },
                        {
                            "round_id": 101, "candidate_id": 2, "candidate_idx": 2,
                            "candidate_key": "cand_a", "description": "ckpt_800", "is_baseline": False, "source_mode": "live",
                            "total_cases": 100, "pending_cnt": 15, "fetched_cnt": 10, "prepared_cnt": 5,
                            "evaluating_cnt": 8, "evaluated_cnt": 2, "translated_cnt": 0,
                            "ready_cnt": 58, "failed_cnt": 2, "rejected_cnt": 0,
                            "ready_5m": 25, "ready_1h": 58, "last_case_at": now_dt - timedelta(seconds=4),
                        },
                        {
                            "round_id": 102, "candidate_id": 3, "candidate_idx": 1,
                            "candidate_key": "cand_q", "description": "v1201", "is_baseline": False, "source_mode": "live",
                            "total_cases": 50, "pending_cnt": 50, "fetched_cnt": 0, "prepared_cnt": 0,
                            "evaluating_cnt": 0, "evaluated_cnt": 0, "translated_cnt": 0,
                            "ready_cnt": 0, "failed_cnt": 0, "rejected_cnt": 0,
                            "ready_5m": 0, "ready_1h": 0, "last_case_at": None,
                        },
                        {
                            "round_id": 100, "candidate_id": 4, "candidate_idx": 1,
                            "candidate_key": "cand_done", "description": "v1130", "is_baseline": False, "source_mode": "live",
                            "total_cases": 100, "pending_cnt": 0, "fetched_cnt": 0, "prepared_cnt": 0,
                            "evaluating_cnt": 0, "evaluated_cnt": 0, "translated_cnt": 0,
                            "ready_cnt": 100, "failed_cnt": 0, "rejected_cnt": 0,
                            "ready_5m": 0, "ready_1h": 0, "last_case_at": now_dt - timedelta(hours=3, minutes=30),
                        },
                    ]
                elif "MIN(created_at) AS first_at" in s:
                    self._rows = [
                        {"round_id": 101, "stage": "preparing_bench", "first_at": now_dt - timedelta(minutes=14)},
                        {"round_id": 101, "stage": "dispatching", "first_at": now_dt - timedelta(minutes=13)},
                        {"round_id": 101, "stage": "waiting_inference", "first_at": now_dt - timedelta(minutes=12)},
                        {"round_id": 101, "stage": "evaluating", "first_at": now_dt - timedelta(minutes=4)},
                    ]
                elif "ROW_NUMBER() OVER (PARTITION BY round_id" in s:
                    self._rows = [
                        {
                            "round_id": 101, "event_id": 9, "level": "warn",
                            "stage": "waiting_inference", "event_type": "tm_partial",
                            "error_code": "TM_PARTIAL", "message": "5 条推理部分失败已触发巡检重试",
                            "created_at": now_dt - timedelta(minutes=2),
                        },
                    ]
                elif "date_trunc('minute', cc.updated_at)" in s:
                    self._rows = [
                        {"b_s": cur_min - 120, "eval_type": "internal_eval", "round_key": "run_live_001", "run_title": "ckpt_800", "run_status": "evaluating", "ready_cnt": 12, "err_cnt": 1},
                        {"b_s": cur_min - 60, "eval_type": "internal_eval", "round_key": "run_live_001", "run_title": "ckpt_800", "run_status": "evaluating", "ready_cnt": 13, "err_cnt": 1},
                        {"b_s": cur_min - 120, "eval_type": "rsi", "round_key": "run_done_000", "run_title": "v1130", "run_status": "succeeded", "ready_cnt": 8, "err_cnt": 0},
                    ]
                elif "finished_runs" in s:
                    self._rows = [
                        {
                            "eval_type": "rsi", "finished_runs": 4, "succeeded_runs": 3,
                            "partial_runs": 1, "failed_runs": 0, "cancelled_runs": 0,
                        }
                    ]
                elif "ready_7d" in s:
                    self._rows = [{"eval_type": "rsi", "ready_7d": 400, "err_7d": 3}]
                else:
                    self._rows = []

            def fetchall(self):
                return list(self._rows)

            def fetchone(self):
                return self._rows[0] if self._rows else None

        class _FakeConn:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def cursor(self):
                return _FakeCursor()

        fake_pg = mock.MagicMock()
        fake_pg._ensure_pg.return_value = (None, lambda cfg, app_name="": _FakeConn(), None, None)
        fake_pg._load_pg_config.return_value = {}

        speed_monitor.reset_for_test(overrides={"runtime_root": "", "conf_ini": ""})
        with mock.patch.dict(os.environ, {"INTERNAL_EVAL_CONFIG_URL": "off", "INTERNAL_EVAL_RUNTIME_CONFIG_FILE": "/nonexistent"}):
            with mock.patch.dict(sys.modules, {"pg_backend": fake_pg}):
                data = speed_monitor._pg_internal_payload()

        self.assertTrue(data["ok"])
        self.assertEqual(data["slots"]["running"], 1)
        self.assertEqual(data["slots"]["queued"], 1)
        self.assertEqual(data["slots"]["max_concurrent"], 3)
        self.assertEqual(data["slots"]["max_queued"], 20)
        self.assertEqual(len(data["active_runs"]), 1)
        self.assertEqual(len(data["queued_runs"]), 1)
        self.assertEqual(len(data["history_runs"]), 1)

        live_run = data["active_runs"][0]
        self.assertEqual(live_run["round_key"], "run_live_001")
        self.assertEqual(live_run["eval_type"], "internal_eval")
        self.assertEqual(live_run["live_cases"], 100)  # slice baseline excluded from live_cases
        self.assertEqual(live_run["eval_rate_per_min"], 5.0)  # 25 ready_5m / 5 min (slice excluded)
        self.assertGreater(live_run["eta_seconds"], 0)
        self.assertEqual(live_run["inf_pct"], 85.0)
        self.assertEqual(live_run["eval_pct"], 60.0)  # (58 ready + 2 failed) / 100 live
        self.assertEqual(live_run["warn_error_events"], 1)
        st_map = {s["stage"]: s["seconds"] for s in live_run["stage_timings"]}
        self.assertAlmostEqual(st_map["queued"], 60, delta=2)
        self.assertAlmostEqual(st_map["preparing_bench"], 60, delta=2)
        self.assertAlmostEqual(st_map["dispatching"], 60, delta=2)
        self.assertAlmostEqual(st_map["waiting_inference"], 480, delta=2)
        self.assertAlmostEqual(st_map["evaluating"], 240, delta=2)

        q_run = data["queued_runs"][0]
        self.assertEqual(q_run["queue_position"], 1)
        self.assertIn("internal_eval", data["series_by_type"])
        self.assertEqual(len(data["series_by_run"]), 2)
        self.assertEqual(data["series_by_run"][0]["round_key"], "run_live_001")
        self.assertTrue(data["series_by_run"][0]["is_active"])
        self.assertEqual(len(data["series_by_run"][0]["points"]), 2)
        self.assertEqual(data["series_by_run"][1]["round_key"], "run_done_000")
        self.assertEqual(data["summary"]["finished_runs_7d"], 4)
        self.assertEqual(data["summary"]["ready_cases_7d"], 400)
        self.assertEqual(data["summary"]["success_rate_7d"], 1.0)

    def test_closed_loop_display_state_and_dispatch_timing_fallback(self):
        # 1. TM 10/10 completed, 9/10 evaluated, 1 pending drop -> must NOT say waiting_inference!
        disp, steps, inf_done = speed_monitor._derive_display_state(
            status="waiting_inference", has_live=True, tm_status="completed",
            tm_done_cnt=10, tm_total=10, live_total=10, live_pending=1, live_done=9, live_in_progress=0,
        )
        self.assertEqual(disp, "waiting_drop")
        self.assertEqual(steps, [5])
        self.assertTrue(inf_done)

        # 2. TM still running (621/662), 530/662 already evaluated -> streaming ([4, 5])
        disp2, steps2, inf_done2 = speed_monitor._derive_display_state(
            status="waiting_inference", has_live=True, tm_status="running",
            tm_done_cnt=621, tm_total=662, live_total=662, live_pending=61, live_done=530, live_in_progress=71,
        )
        self.assertEqual(disp2, "streaming")
        self.assertEqual(steps2, [4, 5])
        self.assertFalse(inf_done2)

        # 3. TM running, 0 evaluated, 0 in_progress -> waiting_inference ([4])
        disp3, steps3, inf_done3 = speed_monitor._derive_display_state(
            status="waiting_inference", has_live=True, tm_status="running",
            tm_done_cnt=5, tm_total=100, live_total=100, live_pending=100, live_done=0, live_in_progress=0,
        )
        self.assertEqual(disp3, "waiting_inference")
        self.assertEqual(steps3, [4])
        self.assertFalse(inf_done3)

        # 4. Stage timing when pipeline only logged dispatching (task_manager_started) and no waiting_inference event
        t0 = 10000.0
        timings = speed_monitor._compute_stage_timings(
            created_ts=t0,
            started_ts=t0,
            finished_ts=None,
            status="waiting_inference",
            stage_starts={"queued": t0, "preparing_bench": t0, "dispatching": t0},
            now=t0 + 3600,
            first_eval_ts=t0 + 600,
            last_case_ts=t0 + 1800,
            inf_complete=True,
        )
        st_map = {x["stage"]: x["seconds"] for x in timings}
        self.assertEqual(st_map["dispatching"], 0)
        self.assertEqual(st_map["waiting_inference"], 600)
        self.assertEqual(st_map["evaluating"], 3000)


if __name__ == "__main__":
    unittest.main()
