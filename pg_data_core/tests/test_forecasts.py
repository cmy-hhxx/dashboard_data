"""Unit tests for the Forecast Evaluation Layer (`pg_data_core.forecasts` + HTTP API + docs)."""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from pg_data_core.api_docs import allowed_methods_for_path, find_endpoint_doc, render_docs_markdown
from pg_data_core.forecasts import (
    ForecastStore,
    build_forecast_panel,
    extract_question_and_answer,
    normalize_forecast_item,
)
from pg_data_core.http_api import DataCoreHTTPApp, _parse_tokens
from pg_data_core.zst_pack import append_frames_batch, compress_record_line, pread_json


class _FakeHTTPHandler:
    def __init__(self, method: str, path: str, body: dict | None = None, *, headers: dict | None = None, client_ip: str = "127.0.0.1"):
        self.command = method
        self.path = path
        self.client_address = (client_ip, 12345)
        raw = json.dumps(body).encode("utf-8") if body is not None else b""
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

    def json(self) -> dict:
        return json.loads(self.wfile.getvalue().decode("utf-8"))


class _FakeResult:
    def __init__(self, rows=None, one=None):
        self._rows = list(rows or [])
        self._one = one if one is not None else (self._rows[0] if self._rows else None)

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._one


class TestForecastNormalization(unittest.TestCase):
    def test_extract_question_and_answer_aime_and_wencai(self) -> None:
        aime_raw = {
            "meta": {"question": "fallback q"},
            "traces": [
                {
                    "meta": {"trace_id": "t_1"},
                    "messages": [
                        {"role": "user", "content": "Will NVDA go up next week?"},
                        {"role": "assistant", "content": "Checking price..."},
                        {"role": "assistant", "type": "final_answer", "content": [{"text": "NVDA likely rises 5%."}]},
                    ],
                },
                {
                    "meta": {"trace_id": "t_2"},
                    "messages": [
                        {"role": "user", "content": "What about AAPL?"},
                        {"role": "assistant", "content": "AAPL looks flat."},
                    ],
                },
            ],
        }
        q1, a1 = extract_question_and_answer(aime_raw, trace_id="t_1")
        self.assertEqual(q1, "Will NVDA go up next week?")
        self.assertEqual(a1, "NVDA likely rises 5%.")

        q2, a2 = extract_question_and_answer(aime_raw, trace_id="t_2")
        self.assertEqual(q2, "What about AAPL?")
        self.assertEqual(a2, "AAPL looks flat.")

        wc_raw = {
            "messages": [
                {"role": "user", "content": "明天茅台会涨吗"},
                {"role": "assistant", "content": "预计小幅反弹"},
            ]
        }
        qw, aw = extract_question_and_answer(wc_raw)
        self.assertEqual(qw, "明天茅台会涨吗")
        self.assertEqual(aw, "预计小幅反弹")

    def test_normalize_minimal_validation_and_derivation(self) -> None:
        # Lightweight skipped placeholder
        sk = normalize_forecast_item({"input_id": 10, "status": "skipped"}, 0)
        self.assertEqual(sk["status"], "skipped")
        self.assertFalse(sk["has_targets"])

        # Pending derives answer_at from target due_date
        pend = normalize_forecast_item(
            {
                "input_id": 11,
                "status": "pending",
                "targets": [
                    {
                        "target_id": "t1",
                        "source": "question",
                        "instrument": {"name": "NVDA", "code": "NVDA.O", "type": "stock", "market": "US"},
                        "metric": "direction",
                        "window": {"kind": "next_week", "start_date": "2026-11-24", "end_date": "2026-11-28"},
                        "truth": {"due": "2026-11-29", "status": "not_matured"},
                        "prediction": {"stance": "up", "quote": "看涨"},
                    }
                ],
            },
            0,
        )
        self.assertEqual(pend["answer_at"], date(2026, 11, 29))
        self.assertEqual(pend["asset_class"], "us")
        self.assertEqual(pend["target_count"], 1)

        # Pending without answer_at and without target due_date fails cleanly
        with self.assertRaisesRegex(ValueError, "answer_at"):
            normalize_forecast_item({"input_id": 12, "status": "pending"}, 0)

        # Revealed derives result/score/is_correct_strict from targets
        rev = normalize_forecast_item(
            {
                "model": "aime_fast",
                "trace_id": "abc123",
                "status": "revealed",
                "targets": [
                    {"target_id": "t1", "verdict": "hit", "instrument": {"name": "SPY", "type": "etf", "market": "US"}},
                    {"target_id": "t2", "verdict": "partial", "instrument": {"name": "QQQ", "type": "etf", "market": "US"}},
                ],
            },
            0,
        )
        self.assertEqual(rev["result"], "correct")
        self.assertEqual(rev["score"], 0.75)
        self.assertFalse(rev["is_correct_strict"])
        self.assertEqual(rev["asset_class"], "etf")

        # Revealed with neither result nor verdicts fails
        with self.assertRaisesRegex(ValueError, "result"):
            normalize_forecast_item({"input_id": 13, "status": "revealed"}, 0)

        # Invalid status fails
        with self.assertRaisesRegex(ValueError, "status"):
            normalize_forecast_item({"input_id": 14, "status": "bogus"}, 0)

    def test_build_forecast_panel(self) -> None:
        panel = build_forecast_panel(
            {
                "status": "revealed",
                "result": "wrong",
                "score": 0.0,
                "answer_at": date(2026, 11, 28),
                "forecast_type": "price_forecast_single",
                "asset_class": "us",
                "error_cause": "trend_extrapolation",
                "error_cause_note": "Over-extrapolated rally",
            },
            [
                {
                    "description": "NVDA 1w close higher",
                    "instrument_name": "NVDA",
                    "instrument_code": "NVDA.O",
                    "metric": "direction",
                    "start_date": date(2026, 11, 24),
                    "end_date": date(2026, 11, 28),
                    "prediction_text": "stance=up",
                    "truth_answer": "Down -2.1%",
                    "verdict": "miss",
                    "error_note": "Reversed on earnings",
                    "asset_class": "us",
                }
            ],
        )
        self.assertEqual(panel["status"], "已揭晓")
        self.assertEqual(panel["result"], "错误")
        self.assertEqual(panel["type"], "个股走势")
        self.assertEqual(panel["cls"], "美股")
        self.assertEqual(panel["cause"], "趋势外推")
        self.assertEqual(len(panel["targets"]), 1)
        self.assertEqual(panel["targets"][0]["inst"], "NVDA NVDA.O")


class TestForecastStoreBlobFirst(unittest.TestCase):
    def _make_store(self, root: Path, conn_obj):
        @contextmanager
        def _ctx():
            yield conn_obj

        dc = SimpleNamespace(
            cfg=SimpleNamespace(data_root=root),
            _local_lock=threading.Lock(),
            db=SimpleNamespace(connection=_ctx, transaction=_ctx),
        )
        return ForecastStore(dc)

    def test_list_inputs_and_content_with_real_zstd(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rel = "eval_input/aime_fast/2026/1128/part_0000.jsonl.zst"
            raw_rec = {
                "traces": [
                    {
                        "meta": {"trace_id": "tr_01"},
                        "messages": [
                            {"role": "user", "content": "Will BTC hit 100k this week?"},
                            {"role": "assistant", "type": "final_answer", "content": "Yes, likely breaks 100k."},
                        ],
                    }
                ]
            }
            frame, _ = compress_record_line(raw_rec)
            (off, ln) = append_frames_batch(root / rel, [frame], fsync=False)[0]

            row = {
                "input_id": 42,
                "product": "aime",
                "model": "aime_fast",
                "trace_id": "tr_01",
                "session_id": "s_01",
                "case_id": "c_01",
                "batch_id": "2026-11-28",
                "user_id": "12345",
                "biz_day": date(2026, 11, 28),
                "request_time": datetime(2026, 11, 28, 15, 0, tzinfo=timezone.utc),
                "turn_index": 0,
                "session_round": 1,
                "question_text": "Will BTC hit 100k this week?",
                "task_category": "预测推演类",
                "subtask_category": "行情预测",
                "category_status": "done",
                "answer_len": 24,
                "has_input_blob": True,
                "created_at": datetime(2026, 11, 28, 15, 5, tzinfo=timezone.utc),
                "forecast_status": None,
                "in_path": rel,
                "input_offset": off,
                "input_len": ln,
            }
            conn = mock.MagicMock()
            conn.execute.return_value = _FakeResult([row])
            store = self._make_store(root, conn)

            res = store.list_inputs(include_answer=True, limit=10)
            self.assertEqual(res["count"], 1)
            self.assertEqual(res["next_since_input_id"], 42)
            self.assertFalse(res["has_more"])
            self.assertEqual(res["items"][0]["answer_text"], "Yes, likely breaks 100k.")

            # Batch content endpoint
            cres = store.get_inputs_content(input_ids=[42, 999])
            self.assertEqual(cres["count"], 1)
            self.assertEqual(cres["missing"], [999])
            self.assertEqual(cres["items"][0]["answer_text"], "Yes, likely breaks 100k.")

    def test_upsert_writes_blob_first_zstd_and_skips_blob_for_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            executed_sql: list[tuple[str, tuple]] = []

            def _exec(sql: str, params=()):
                executed_sql.append((sql, params))
                if "FROM public.eval_inputs" in sql:
                    return _FakeResult([
                        {
                            "input_id": 101,
                            "product": "aime",
                            "model": "aime_fast",
                            "trace_id": "tr_101",
                            "session_id": "s_101",
                            "biz_day": date(2026, 11, 28),
                        },
                        {
                            "input_id": 102,
                            "product": "aime",
                            "model": "aime_fast",
                            "trace_id": "tr_102",
                            "session_id": "s_102",
                            "biz_day": date(2026, 11, 28),
                        },
                    ])
                if "INSERT INTO public.pack_files" in sql:
                    return _FakeResult(one={"file_id": 7})
                if "INSERT INTO public.forecast_records" in sql:
                    return _FakeResult(one={"forecast_id": 501, "is_insert": True})
                return _FakeResult([])

            conn = mock.MagicMock()
            conn.execute.side_effect = _exec
            store = self._make_store(root, conn)

            res = store.upsert_items([
                {"input_id": 101, "status": "skipped"},
                {
                    "input_id": 102,
                    "status": "pending",
                    "answer_at": "2026-12-05",
                    "forecast_type": "price_forecast_single",
                    "detail": {"custom_worker_state": {"foo": "bar"}},
                    "targets": [
                        {
                            "target_id": "t1",
                            "instrument": {"name": "TSLA", "code": "TSLA.O", "type": "stock", "market": "US"},
                            "metric": "direction",
                            "due_date": "2026-12-05",
                        }
                    ],
                },
                {"input_id": 9999, "status": "skipped"},
            ])
            self.assertEqual(res["accepted"], 2)
            self.assertEqual(res["inserted"], 2)
            self.assertEqual(res["rejected"], 1)
            self.assertFalse(res["items"][0]["has_detail_blob"])
            self.assertTrue(res["items"][1]["has_detail_blob"])

            pack_path = root / "forecast/aime_fast/2026/1128/part_0000.jsonl.zst"
            self.assertTrue(pack_path.is_file())
            blob = pread_json(pack_path, 0, pack_path.stat().st_size)
            self.assertEqual(blob, {"custom_worker_state": {"foo": "bar"}})


class TestForecastHTTPRoutesAndAuth(unittest.TestCase):
    def _make_app(self):
        app = object.__new__(DataCoreHTTPApp)
        app.log = lambda *_a, **_kw: None
        toks, roles = _parse_tokens("ro:tok_ro,rw:tok_rw,admin:tok_adm")
        app.tokens = toks
        app.token_roles = roles
        app.allow_localhost = False
        app.dc = mock.MagicMock()
        app.queries = mock.MagicMock()
        app.bench_ab = mock.MagicMock()
        app.eval_eval = mock.MagicMock()
        app.forecasts = mock.MagicMock()
        return app

    def test_forecast_http_routes_and_roles(self) -> None:
        app = self._make_app()
        app.forecasts.list_inputs.return_value = {"count": 0, "next_since_input_id": 0, "has_more": False, "items": []}
        app.forecasts.get_inputs_content.return_value = {"count": 1, "items": [{"input_id": 1, "answer_text": "hi"}], "missing": []}
        app.forecasts.list_items.return_value = {"count": 0, "next_since_input_id": 0, "has_more": False, "items": []}
        app.forecasts.upsert_items.return_value = {"accepted": 1, "inserted": 1, "updated": 0, "rejected": 0, "items": [], "errors": []}
        app.forecasts.summary.return_value = {"as_of": "2026-11-30", "totals": {}}
        app.forecasts.refresh_daily_snapshots.return_value = {"as_of": "2026-11-30", "snapshots": []}

        # ro allowed on supply & read-back
        for method, path, body in (
            ("GET", "/api/v1/data-core/forecasts/inputs?only_unwritten=true&limit=50", None),
            ("POST", "/api/v1/data-core/forecasts/inputs/content", {"input_ids": [1]}),
            ("GET", "/api/v1/data-core/forecasts/items?statuses=pending,unresolved&due_before=2026-11-30", None),
            ("GET", "/api/v1/data-core/forecasts/summary", None),
        ):
            h = _FakeHTTPHandler(method, path, body, headers={"X-API-Key": "tok_ro"}, client_ip="10.0.0.5")
            app.handle_http(h)
            self.assertEqual(h.status, 200, f"{method} {path} failed: {h.status}")

        # ro denied on POST /forecasts/items
        h_ro_write = _FakeHTTPHandler(
            "POST",
            "/api/v1/data-core/forecasts/items",
            {"items": [{"input_id": 1, "status": "skipped"}]},
            headers={"X-API-Key": "tok_ro"},
            client_ip="10.0.0.5",
        )
        app.handle_http(h_ro_write)
        self.assertEqual(h_ro_write.status, 403)

        # rw allowed on POST /forecasts/items, denied on admin snapshot refresh
        h_rw_write = _FakeHTTPHandler(
            "POST",
            "/api/v1/data-core/forecasts/items",
            {"items": [{"input_id": 1, "status": "skipped"}]},
            headers={"Authorization": "Bearer tok_rw"},
            client_ip="10.0.0.5",
        )
        app.handle_http(h_rw_write)
        self.assertEqual(h_rw_write.status, 200)

        h_rw_snap = _FakeHTTPHandler(
            "POST",
            "/api/v1/data-core/forecasts/snapshots/refresh",
            {},
            headers={"Authorization": "Bearer tok_rw"},
            client_ip="10.0.0.5",
        )
        app.handle_http(h_rw_snap)
        self.assertEqual(h_rw_snap.status, 403)

        # admin allowed on snapshot refresh
        h_adm_snap = _FakeHTTPHandler(
            "POST",
            "/api/v1/data-core/forecasts/snapshots/refresh",
            {"as_of": "2026-11-30"},
            headers={"Authorization": "Bearer tok_adm"},
            client_ip="10.0.0.5",
        )
        app.handle_http(h_adm_snap)
        self.assertEqual(h_adm_snap.status, 200)

    def test_forecast_docs_registration(self) -> None:
        self.assertEqual(allowed_methods_for_path("/forecasts/items"), ["GET", "POST"])
        self.assertEqual(allowed_methods_for_path("/forecasts/inputs"), ["GET"])
        self.assertEqual(allowed_methods_for_path("/forecasts/inputs/content"), ["POST"])
        self.assertIsNotNone(find_endpoint_doc("forecasts-items-upsert"))
        md = render_docs_markdown()
        self.assertIn("/forecasts/inputs", md)
        self.assertIn("/forecasts/items", md)


if __name__ == "__main__":
    unittest.main()
