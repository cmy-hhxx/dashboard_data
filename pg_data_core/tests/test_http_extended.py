"""Extended HTTP routing, role-based auth, embedded docs, and cluster reconcile tests."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

from pg_data_core.api_docs import API_ENDPOINTS, allowed_methods_for_path, build_docs_index, find_endpoint_doc, render_docs_markdown
from pg_data_core.http_api import DataCoreHTTPApp, _parse_tokens
from pg_data_core.reconcile import reconcile_tails


class _FakeHTTPHandler:
    def __init__(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        *,
        raw_body: bytes | None = None,
        headers: dict[str, str] | None = None,
        client_ip: str = "127.0.0.1",
    ):
        self.command = method
        self.path = path
        self.client_address = (client_ip, 12345)
        raw = raw_body if raw_body is not None else (json.dumps(body).encode("utf-8") if body is not None else b"")
        self.headers = dict(headers or {})
        if raw and "Content-Length" not in self.headers:
            self.headers["Content-Length"] = str(len(raw))
        self.rfile = io.BytesIO(raw)
        self.wfile = io.BytesIO()
        self.status: int | None = None
        self.resp_headers: dict[str, str] = {}

    def send_response(self, status: int) -> None:
        self.status = status

    def send_header(self, k: str, v: str) -> None:
        self.resp_headers[k] = v

    def end_headers(self) -> None:
        pass

    def text(self) -> str:
        return self.wfile.getvalue().decode("utf-8")

    def json(self) -> dict:
        return json.loads(self.text())


class TestExtendedHTTPRoutingAndAuth(unittest.TestCase):
    def _make_app(self):
        app = object.__new__(DataCoreHTTPApp)
        app.log = lambda *_a, **_kw: None
        app.tokens = set()
        app.token_roles = {}
        app.allow_localhost = True
        app.dc = mock.MagicMock()
        app.queries = mock.MagicMock()
        app.bench_ab = mock.MagicMock()
        app.eval_eval = mock.MagicMock()
        return app

    def test_role_based_auth(self) -> None:
        toks, roles = _parse_tokens("ro:tok_ro,rw:tok_rw,admin:tok_adm,legacy_bare")
        self.assertEqual(roles["tok_ro"], "ro")
        self.assertEqual(roles["tok_rw"], "rw")
        self.assertEqual(roles["tok_adm"], "admin")
        self.assertEqual(roles["legacy_bare"], "rw")

        app = self._make_app()
        app.tokens = toks
        app.token_roles = roles
        app.allow_localhost = False

        # Unauthenticated fails with 401
        h401 = _FakeHTTPHandler("GET", "/api/v1/data-core/query/overview", client_ip="10.0.0.2")
        app.handle_http(h401)
        self.assertEqual(h401.status, 401)

        # ro can read /query/overview (200), cannot write /inputs (403)
        app.queries.query_overview.return_value = {"totals": {}, "rows": []}
        h_ro_ok = _FakeHTTPHandler("GET", "/api/v1/data-core/query/overview", headers={"X-API-Key": "tok_ro"}, client_ip="10.0.0.2")
        app.handle_http(h_ro_ok)
        self.assertEqual(h_ro_ok.status, 200)

        h_ro_403 = _FakeHTTPHandler(
            "POST",
            "/api/v1/data-core/inputs",
            {"model": "aime_fast", "records": [{"trace_id": "t1"}]},
            headers={"X-API-Key": "tok_ro"},
            client_ip="10.0.0.2",
        )
        app.handle_http(h_ro_403)
        self.assertEqual(h_ro_403.status, 403)
        self.assertEqual(h_ro_403.json()["error"]["code"], "FORBIDDEN")

        # rw can write /inputs (200), cannot call admin /inputs/delete (403)
        app.dc.ingest_daily_inputs_batch.return_value = {"count": 1, "inserted": 1, "deduplicated": 0, "rejected": 0, "items": []}
        h_rw_ok = _FakeHTTPHandler(
            "POST",
            "/api/v1/data-core/inputs",
            {"model": "aime_fast", "records": [{"trace_id": "t1"}]},
            headers={"Authorization": "Bearer tok_rw"},
            client_ip="10.0.0.2",
        )
        app.handle_http(h_rw_ok)
        self.assertEqual(h_rw_ok.status, 200)

        h_rw_403 = _FakeHTTPHandler(
            "POST",
            "/api/v1/data-core/inputs/delete",
            {"status": "skipped", "dry_run": True},
            headers={"X-Api-Token": "tok_rw"},
            client_ip="10.0.0.2",
        )
        app.handle_http(h_rw_403)
        self.assertEqual(h_rw_403.status, 403)

        # admin can call /eval-eval/versions & /clusters/publish
        app.eval_eval.register_version.return_value = {"evaluator_version": "r534"}
        h_adm_ok = _FakeHTTPHandler(
            "POST",
            "/api/v1/data-core/eval-eval/versions",
            {"evaluator_version": "r534"},
            headers={"X-API-Key": "tok_adm"},
            client_ip="10.0.0.2",
        )
        app.handle_http(h_adm_ok)
        self.assertEqual(h_adm_ok.status, 200)

    def test_categories_clusters_status_queries_routes(self) -> None:
        app = self._make_app()

        app.dc.list_pending_categories.return_value = [{"input_id": 1, "trace_id": "123"}]
        h_cp = _FakeHTTPHandler("GET", "/api/v1/data-core/categories/pending?models=aime_fast&skip_hex32=1&limit=20")
        app.handle_http(h_cp)
        self.assertEqual(h_cp.status, 200)
        self.assertEqual(h_cp.json()["data"]["count"], 1)

        app.dc.update_categories_batch.return_value = {"requested": 1, "updated": 1, "skipped": 0, "not_found": 0}
        h_cat = _FakeHTTPHandler("POST", "/api/v1/data-core/categories", {"items": [{"model": "aime_fast", "trace_id": "123", "status": "empty"}], "overwrite": False})
        app.handle_http(h_cat)
        self.assertEqual(h_cat.status, 200)
        app.dc.update_categories_batch.assert_called_once()

        app.dc.claim_pending_clusters.return_value = [{"problem_id": 10}]
        h_cc = _FakeHTTPHandler("POST", "/api/v1/data-core/clusters/claim", {"model": "aime_fast", "mode": "l3", "limit": 50, "include_payload": True})
        app.handle_http(h_cc)
        self.assertEqual(h_cc.status, 200)
        self.assertEqual(h_cc.json()["data"]["claimed"], [{"problem_id": 10}])

        app.dc.fail_problem_clusters.return_value = [{"problem_id": 10, "applied": True, "cluster_status": "unregistered"}]
        h_cf = _FakeHTTPHandler("POST", "/api/v1/data-core/clusters/fail", {"worker_id": "cl-0", "items": [{"problem_id": 10, "status": "unregistered"}]})
        app.handle_http(h_cf)
        self.assertEqual(h_cf.status, 200)

        app.dc.requeue_problem_clusters.return_value = {"requeued": 1, "problem_ids": [10], "dry_run": False}
        h_cr = _FakeHTTPHandler("POST", "/api/v1/data-core/clusters/requeue", {"model": "aime_fast", "statuses": ["unregistered"]})
        app.handle_http(h_cr)
        self.assertEqual(h_cr.status, 200)

        app.dc.publish_cluster_tree.return_value = {"tree_id": 2, "nodes": 5}
        h_pub = _FakeHTTPHandler("POST", "/api/v1/data-core/clusters/publish", {"model": "aime_fast", "tree_doc": {"meta": {}, "stages": {}}})
        app.handle_http(h_pub)
        self.assertEqual(h_pub.status, 200)

        app.queries.list_cluster_trees.return_value = [{"tree_id": 2}]
        h_tr = _FakeHTTPHandler("GET", "/api/v1/data-core/clusters/trees?model=aime_fast&include_nodes=1")
        app.handle_http(h_tr)
        self.assertEqual(h_tr.status, 200)

        app.dc.get_trace_statuses.return_value = {"total": 1, "items": [{"input_id": 1}]}
        h_st = _FakeHTTPHandler("GET", "/api/v1/data-core/status/traces?models=aime_fast&is_clustered=false")
        app.handle_http(h_st)
        self.assertEqual(h_st.status, 200)

        app.dc.batch_trace_statuses.return_value = {"items": [{"input_id": 1}], "missing_count": 0}
        h_stb = _FakeHTTPHandler("POST", "/api/v1/data-core/status/traces/batch", {"input_ids": [1]})
        app.handle_http(h_stb)
        self.assertEqual(h_stb.status, 200)

        app.queries.read_enriched_detail.return_value = {"input_id": 1, "status": {}, "problems": []}
        h_det = _FakeHTTPHandler("GET", "/api/v1/data-core/detail/by-trace?model=aime_fast&trace_id=t1&include_blobs=0")
        app.handle_http(h_det)
        self.assertEqual(h_det.status, 200)
        app.queries.read_enriched_detail.assert_called_with(model="aime_fast", trace_id="t1", text_mode="raw", include_blobs=False)

        app.queries.query_intents.return_value = {"rows": []}
        h_qi = _FakeHTTPHandler("GET", "/api/v1/data-core/query/intents?taxonomy_version=v1.9")
        app.handle_http(h_qi)
        self.assertEqual(h_qi.status, 200)

        app.queries.query_clusters.return_value = {"group_by": "l3", "rows": []}
        h_qc = _FakeHTTPHandler("GET", "/api/v1/data-core/query/clusters?group_by=l3")
        app.handle_http(h_qc)
        self.assertEqual(h_qc.status, 200)

        app.queries.query_traces.return_value = {"total": 0, "items": []}
        h_qt = _FakeHTTPHandler("POST", "/api/v1/data-core/query/traces", {"models": ["aime_fast"], "severities": ["P0"], "q": "AAPL"})
        app.handle_http(h_qt)
        self.assertEqual(h_qt.status, 200)

        app.queries.query_speed.return_value = {"eval_buckets": [], "cluster_buckets": []}
        h_qs = _FakeHTTPHandler("GET", "/api/v1/data-core/query/speed?hours=12&bucket_minutes=5")
        app.handle_http(h_qs)
        self.assertEqual(h_qs.status, 200)

    def test_bench_ab_and_eval_eval_routes(self) -> None:
        app = self._make_app()

        app.bench_ab.list_benches.return_value = [{"bench_key": "aime_expert:tier_500"}]
        self.assertEqual(self._call(app, "GET", "/api/v1/data-core/benches"), 200)
        app.bench_ab.publish_bench.return_value = {"bench_id": 1}
        self.assertEqual(self._call(app, "POST", "/api/v1/data-core/benches/publish", {"bench_key": "aime_expert:tier_500", "model": "aime_fast", "bench_type": "tier", "items": []}), 200)
        # Verify gzip-compressed request bodies are transparently decoded
        gz_payload = __import__("gzip").compress(__import__("json").dumps({"bench_key": "aime_expert:tier_500", "model": "aime_expert", "bench_type": "tier", "items": []}).encode("utf-8"))
        h_gz = _FakeHTTPHandler("POST", "/api/v1/data-core/benches/publish", raw_body=gz_payload, headers={"Content-Encoding": "gzip"})
        app.handle_http(h_gz)
        self.assertEqual(h_gz.status, 200)
        app.bench_ab.list_bench_items.return_value = {"items": []}
        self.assertEqual(self._call(app, "GET", "/api/v1/data-core/benches/aime_expert:tier_500/items?include_payload=1"), 200)
        app.bench_ab.list_references.return_value = []
        self.assertEqual(self._call(app, "GET", "/api/v1/data-core/benches/references"), 200)
        app.bench_ab.upsert_references.return_value = {"count": 1, "ref_ids": [1]}
        self.assertEqual(self._call(app, "POST", "/api/v1/data-core/benches/references", {"items": [{"ref_type": "expert_answer", "trace_id": "t1"}]}), 200)

        app.bench_ab.create_or_update_ab_round.return_value = {"round_id": 1}
        self.assertEqual(self._call(app, "POST", "/api/v1/data-core/ab/rounds", {"round_key": "r1", "model": "custom_m1", "version_tag": "1129", "candidates": [{"candidate_key": "c1", "description": "d", "source_mode": "live"}]}), 200)
        app.bench_ab.get_ab_round.return_value = {"round": {"round_key": "r1"}, "candidates": []}
        self.assertEqual(self._call(app, "GET", "/api/v1/data-core/ab/rounds/r1"), 200)
        app.bench_ab.commit_ab_cases.return_value = {"committed": 1}
        self.assertEqual(self._call(app, "POST", "/api/v1/data-core/ab/rounds/r1/cases", {"candidate_key": "c1", "cases": [{"case_key": "eq_00001"}]}), 200)
        app.bench_ab.list_ab_cases.return_value = {"items": []}
        self.assertEqual(self._call(app, "GET", "/api/v1/data-core/ab/rounds/r1/cases?since_seq=0"), 200)
        app.bench_ab.append_ab_event.return_value = {"event_id": 1}
        self.assertEqual(self._call(app, "POST", "/api/v1/data-core/ab/rounds/r1/events", {"stage": "eval", "event_type": "done", "message": "ok"}), 200)

        app.eval_eval.list_versions.return_value = []
        self.assertEqual(self._call(app, "GET", "/api/v1/data-core/eval-eval/versions"), 200)
        app.eval_eval.upsert_regression_set.return_value = {"set_id": 1}
        self.assertEqual(self._call(app, "POST", "/api/v1/data-core/eval-eval/sets", {"set_key": "s1", "name": "S1"}), 200)
        app.eval_eval.upsert_regression_cases.return_value = {"upserted": 1}
        self.assertEqual(self._call(app, "POST", "/api/v1/data-core/eval-eval/sets/s1/cases", {"cases": [{"case_key": "c1", "case_type": "badcase", "expected_max_severity": "P0"}]}), 200)
        app.eval_eval.list_regression_cases.return_value = {"items": []}
        self.assertEqual(self._call(app, "GET", "/api/v1/data-core/eval-eval/sets/s1/cases"), 200)
        app.eval_eval.create_run.return_value = {"run_id": 9}
        self.assertEqual(self._call(app, "POST", "/api/v1/data-core/eval-eval/runs", {"run_key": "rk1", "evaluator_version": "r534"}), 200)
        app.eval_eval.commit_trials.return_value = {"run_id": 9, "committed": 1}
        self.assertEqual(self._call(app, "POST", "/api/v1/data-core/eval-eval/runs/9/trials", {"trials": [], "finalize": True}), 200)
        app.eval_eval.get_run.return_value = {"run_id": 9}
        self.assertEqual(self._call(app, "GET", "/api/v1/data-core/eval-eval/runs/9"), 200)
        app.eval_eval.compare_versions.return_value = {"versions": []}
        self.assertEqual(self._call(app, "GET", "/api/v1/data-core/eval-eval/compare?versions=r533,r534"), 200)

    @staticmethod
    def _call(app, method: str, path: str, body: dict | None = None) -> int | None:
        h = _FakeHTTPHandler(method, path, body)
        app.handle_http(h)
        return h.status

    def test_api_docs_pattern_matching_and_coverage(self) -> None:
        idx = build_docs_index()
        self.assertGreaterEqual(len(idx["endpoints"]), 40)
        self.assertEqual(find_endpoint_doc("/detail/by-trace")["slug"], "detail-by-trace")
        self.assertEqual(find_endpoint_doc("/detail/123")["slug"], "detail")
        self.assertEqual(find_endpoint_doc("/benches/references")["slug"], "benches-references-list")
        self.assertEqual(find_endpoint_doc("/benches/aime_fast_tier_500/items")["slug"], "benches-items")
        self.assertEqual(find_endpoint_doc("/eval-eval/runs/42/trials")["slug"], "eval-eval-trials-commit")
        self.assertEqual(allowed_methods_for_path("/query/traces"), ["GET", "POST"])
        md = render_docs_markdown()
        self.assertIn("/eval-eval/compare", md)
        self.assertIn("/clusters/claim", md)

    def test_reconcile_reclaims_both_step2_and_step3_leases(self) -> None:
        dc = mock.MagicMock()
        dc.cfg = SimpleNamespace(data_root=SimpleNamespace())
        dc.cfg.data_root = __import__("pathlib").Path("/tmp/nonexistent_reconcile_ut")

        executed_sql: list[str] = []

        class _Conn:
            def execute(self, sql, params=None):
                executed_sql.append(sql)
                r = mock.MagicMock()
                r.fetchall.return_value = []
                r.rowcount = 3 if "eval_inputs" in sql else (2 if "eval_problems" in sql else 0)
                return r

        @contextmanager
        def _ctx():
            yield _Conn()

        dc.db.connection = _ctx
        dc.db.transaction = _ctx
        rep = reconcile_tails(dc, scan_all_active=False)
        self.assertEqual(rep["leases_reclaimed"], 3)
        self.assertEqual(rep["cluster_leases_reclaimed"], 2)
        self.assertTrue(any("eval_status IN ('claimed', 'retrying')" in s for s in executed_sql))
        self.assertTrue(any("cluster_status = 'claimed'" in s for s in executed_sql))


if __name__ == "__main__":
    unittest.main()
