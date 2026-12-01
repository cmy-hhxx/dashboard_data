"""HTTP & unified DATA_CORE_API_TOKENS auth regression tests (ro/rw/admin + localhost exempt)."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

PKG_ROOT = Path(__file__).resolve().parent.parent
if str(PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(PKG_ROOT))

from internal_eval.api import create_app
from internal_eval.collectors import MockCollectorAdapter
from internal_eval.config import load_config
from internal_eval.store import InMemoryRunStore


def _http_call(base: str, method: str, path: str, *, token: str = "", body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    raw = None
    if body is not None:
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=raw, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read().decode("utf-8"))
        except Exception:
            payload = {}
        finally:
            exc.close()
        return exc.code, payload


class TestUnifiedAuthAndHTTP(unittest.TestCase):
    def _start_server(self, *, allow_localhost: bool) -> tuple[ThreadingHTTPServer, str, Any]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = load_config(
            env={
                "INTERNAL_EVAL_WORK_ROOT": tmp.name,
                "INTERNAL_EVAL_COLLECTOR_MODE": "mock",
                "DATA_CORE_API_TOKENS": "ro:tok_ro,rw:tok_rw,admin:tok_adm",
                "DATA_CORE_ALLOW_LOCALHOST": "true" if allow_localhost else "false",
                "INTERNAL_EVAL_PAGE_BASE_URL": "http://10.217.219.2:2476",
            },
            env_file=Path("/nonexistent_env_file"),
        )
        store = InMemoryRunStore()
        store.seed_bench(
            bench_key="b_http_1",
            model="aime_expert",
            items=[
                {"trace_id": "t1", "question": "Q1", "task": "个股分析", "subtask": "财报解读", "severity": "P0", "turn": "multi"},
                {"trace_id": "t2", "question": "Q2", "task": "宏观策略", "subtask": "政策解读", "severity": "GOLD", "turn": "single"},
            ],
        )
        app = create_app(cfg, store=store, collector=MockCollectorAdapter(cfg), start_worker=False)

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                pass

            def do_GET(self) -> None:
                app.handle_http(self)

            def do_POST(self) -> None:
                app.handle_http(self)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        host, port = srv.server_address
        return srv, f"http://{host}:{port}", app

    def test_remote_role_enforcement(self) -> None:
        _, base, app = self._start_server(allow_localhost=False)

        # Public endpoints require no token
        st, h = _http_call(base, "GET", "/api/v1/internal-eval/healthz")
        self.assertEqual(st, 200)
        self.assertEqual(h["data"]["config"]["auth_scheme"], "DATA_CORE_API_TOKENS")

        st, docs = _http_call(base, "GET", "/api/v1/internal-eval/docs")
        self.assertEqual(st, 200)
        self.assertIn("docs", docs["data"])

        # Missing token -> 401
        st, _ = _http_call(base, "GET", "/api/v1/internal-eval/runs")
        self.assertEqual(st, 401)

        # ro token: GET allowed (200), POST forbidden (403)
        st, runs = _http_call(base, "GET", "/api/v1/internal-eval/runs", token="tok_ro")
        self.assertEqual(st, 200)
        self.assertEqual(runs["data"]["total"], 0)

        # GET /filter-options exposes categories, distributions, and full enum catalog
        st, fopts = _http_call(base, "GET", "/api/v1/internal-eval/filter-options?bench_key=b_http_1", token="tok_ro")
        self.assertEqual(st, 200)
        self.assertEqual(fopts["data"]["total"], 2)
        self.assertEqual([x["value"] for x in fopts["data"]["enums"]["eval_type"]], ["rsi", "internal_eval"])
        self.assertEqual(fopts["data"]["turn_types"], {"single": 1, "multi": 1})

        st, err = _http_call(
            base, "POST", "/api/v1/internal-eval/runs",
            token="tok_ro",
            body={"eval_type": "internal_eval", "bench_key": "b_http_1", "agent_id": "a1", "description": "test"},
        )
        self.assertEqual(st, 403)
        self.assertEqual(err["error"]["code"], "FORBIDDEN")

        # rw token: POST allowed (201), GET progress & cancel allowed (200)
        st, created = _http_call(
            base, "POST", "/api/v1/internal-eval/runs",
            token="tok_rw",
            body={"eval_type": "internal_eval", "bench_key": "b_http_1", "ratio": 0.5, "seed": 7, "agent_id": "a1", "description": "test"},
        )
        self.assertEqual(st, 201)
        run_id = created["data"]["run_id"]
        self.assertEqual(created["data"]["eval_type"], "internal_eval")
        self.assertNotIn("round_key", created["data"])
        self.assertEqual(created["data"]["status"], "queued")
        self.assertEqual(
            created["data"]["compare_page_url"],
            f"http://10.217.219.2:2476/compare/?product=aime&round={run_id}",
        )
        self.assertEqual(created["data"]["queue"]["queue_position"], 1)

        # Filter runs by eval_type
        st, filtered_runs = _http_call(base, "GET", "/api/v1/internal-eval/runs?eval_type=internal_eval", token="tok_ro")
        self.assertEqual(st, 200)
        self.assertEqual(filtered_runs["data"]["total"], 1)
        st, rsi_runs = _http_call(base, "GET", "/api/v1/internal-eval/runs?eval_type=rsi", token="tok_ro")
        self.assertEqual(st, 200)
        self.assertEqual(rsi_runs["data"]["total"], 0)

        st, prog = _http_call(base, "GET", f"/api/v1/internal-eval/runs/{run_id}", token="tok_ro")
        self.assertEqual(st, 200)
        self.assertNotIn("round_key", prog["data"])
        self.assertEqual(prog["data"]["step"]["current_step"], 1)
        self.assertIn("summary", prog["data"])
        self.assertEqual(prog["data"]["sampling"]["seed"], "7")

        st, cmp_resp = _http_call(base, "GET", f"/api/v1/internal-eval/runs/{run_id}/compare", token="tok_ro")
        self.assertEqual(st, 200)
        self.assertEqual(cmp_resp["data"]["run_id"], run_id)
        self.assertNotIn("round_key", cmp_resp["data"])

        # Legacy endpoints completely removed (404)
        for method, legacy_path in (
            ("GET", "/api/v1/internal-eval/versions"),
            ("POST", f"/api/v1/internal-eval/runs/{run_id}/trigger-after"),
            ("POST", f"/api/v1/internal-eval/runs/{run_id}/ingest"),
            ("POST", f"/api/v1/internal-eval/runs/{run_id}/collector-events"),
        ):
            st, _ = _http_call(base, method, legacy_path, token="tok_adm", body={} if method == "POST" else None)
            self.assertEqual(st, 404, f"{method} {legacy_path} should be 404")

        st, cancelled = _http_call(base, "POST", f"/api/v1/internal-eval/runs/{run_id}/cancel", token="tok_rw", body={})
        self.assertEqual(st, 200)
        self.assertEqual(cancelled["data"]["status"], "cancelled")

        # POST /runs/{run_id}/candidates: ro -> 403, missing -> 404, no targets -> 400
        st, _ = _http_call(base, "POST", f"/api/v1/internal-eval/runs/{run_id}/candidates", token="tok_ro", body={"online": True})
        self.assertEqual(st, 403)
        st, _ = _http_call(base, "POST", "/api/v1/internal-eval/runs/nonexistent/candidates", token="tok_rw", body={"online": True})
        self.assertEqual(st, 404)
        st, _ = _http_call(base, "POST", f"/api/v1/internal-eval/runs/{run_id}/candidates", token="tok_rw", body={"online": True})
        self.assertEqual(st, 400)

        # Seed targets on the cancelled run and append an online candidate -> 201
        app.store.set_targets_and_init_cases(run_id, [{"eq_index": 1, "case_key": "eq_00001", "question": "Q1", "source_trace_id": "t1"}])
        st, app_resp = _http_call(
            base,
            "POST",
            f"/api/v1/internal-eval/runs/{run_id}/candidates",
            token="tok_rw",
            body={"candidate_key": "candidate_2", "online": True, "description": "线上新版"},
        )
        self.assertEqual(st, 201)
        self.assertEqual(app_resp["data"]["added_candidates"][0]["candidate_key"], "candidate_2")
        self.assertEqual(app_resp["data"]["run"]["status"], "queued")

        # GET /config (ro ok), POST /config (ro/rw -> 403, admin -> 200 hot-update)
        st, cfg_before = _http_call(base, "GET", "/api/v1/internal-eval/config", token="tok_ro")
        self.assertEqual(st, 200)
        self.assertEqual(cfg_before["data"]["max_concurrent_runs"], 3)

        st, _ = _http_call(base, "POST", "/api/v1/internal-eval/config", token="tok_ro", body={"max_concurrent_runs": 5})
        self.assertEqual(st, 403)
        st, _ = _http_call(base, "POST", "/api/v1/internal-eval/config", token="tok_rw", body={"max_concurrent_runs": 5})
        self.assertEqual(st, 403)
        st, cfg_after = _http_call(
            base, "POST", "/api/v1/internal-eval/config",
            token="tok_adm",
            body={"max_concurrent_runs": 5, "allowed_eval_types": ["rsi", "internal_eval", "ab_shadow"]},
        )
        self.assertEqual(st, 200)
        self.assertEqual(cfg_after["data"]["max_concurrent_runs"], 5)
        self.assertEqual(cfg_after["data"]["allowed_eval_types"], ["rsi", "internal_eval", "ab_shadow"])

        # While queued (active), appending again -> 409
        st, _ = _http_call(
            base,
            "POST",
            f"/api/v1/internal-eval/runs/{run_id}/candidates",
            token="tok_rw",
            body={"candidate_key": "candidate_3", "online": True},
        )
        self.assertEqual(st, 409)

    def test_localhost_exempt_from_token(self) -> None:
        _, base, _ = self._start_server(allow_localhost=True)
        st, created = _http_call(
            base, "POST", "/api/v1/internal-eval/runs",
            body={"eval_type": "internal_eval", "bench_key": "b_http_1", "agent_id": "local-a1", "description": "本机免鉴权"},
        )
        self.assertEqual(st, 201)
        self.assertEqual(created["data"]["status"], "queued")


if __name__ == "__main__":
    unittest.main()
