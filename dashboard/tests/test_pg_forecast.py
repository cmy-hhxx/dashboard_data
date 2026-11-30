"""Tests for AIME PG dashboard forecast integration (`dashboard/pg_backend.py`)."""

from __future__ import annotations

import sys
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

DASH_DIR = Path(__file__).resolve().parents[1]
if str(DASH_DIR) not in sys.path:
    sys.path.insert(0, str(DASH_DIR))

import build
import pg_backend


class _FakeResult:
    def __init__(self, rows=None, one=None):
        self._rows = list(rows or [])
        self._one = one if one is not None else (self._rows[0] if self._rows else None)

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._one


class TestPGDashboardForecast(unittest.TestCase):
    def test_graceful_none_when_table_absent(self) -> None:
        conn = mock.MagicMock()
        conn.execute.return_value = _FakeResult(one={"ok": False})
        slug_map: dict[str, list[int]] = {}
        self.assertIsNone(pg_backend._build_pg_prediction(conn, [], slug_map))
        self.assertEqual(slug_map, {})

    def test_build_pg_prediction_payload_parity(self) -> None:
        fc_rows = [
            {
                "forecast_id": 1,
                "input_id": 101,
                "model": "aime_fast",
                "trace_id": "tr_101",
                "biz_day": date(2026, 11, 25),
                "status": "revealed",
                "forecast_type": "price_forecast_single",
                "asset_class": "us",
                "horizon": "1w",
                "answer_at": date(2026, 11, 28),
                "premise_failed": False,
                "result": "correct",
                "score": 1.0,
                "error_cause": None,
                "error_cause_note": None,
                "question_text": "Will NVDA rise next week?",
                "case_id": "c_101",
            },
            {
                "forecast_id": 2,
                "input_id": 102,
                "model": "aime_expert",
                "trace_id": "tr_102",
                "biz_day": date(2026, 11, 26),
                "status": "revealed",
                "forecast_type": "index_or_sector_forecast",
                "asset_class": "index",
                "horizon": "1d",
                "answer_at": date(2026, 11, 27),
                "premise_failed": False,
                "result": "wrong",
                "score": 0.0,
                "error_cause": "trend_extrapolation",
                "error_cause_note": "Assumed momentum continues",
                "question_text": "Will SPX close higher tomorrow?",
                "case_id": "c_102",
            },
            {
                "forecast_id": 3,
                "input_id": 103,
                "model": "aime_fast",
                "trace_id": "tr_103",
                "biz_day": date(2026, 11, 29),
                "status": "pending",
                "forecast_type": "price_forecast_single",
                "asset_class": "crypto",
                "horizon": "1w",
                "answer_at": date(2026, 12, 6),
                "premise_failed": False,
                "result": None,
                "score": None,
                "error_cause": None,
                "error_cause_note": None,
                "question_text": "Will BTC break 100k next week?",
                "case_id": "c_103",
            },
            {
                "forecast_id": 4,
                "input_id": 104,
                "model": "aime_fast",
                "trace_id": "tr_104",
                "biz_day": date(2026, 11, 29),
                "status": "unverifiable",
                "forecast_type": "other",
                "asset_class": "other",
                "horizon": None,
                "answer_at": None,
                "premise_failed": False,
                "result": None,
                "score": None,
                "error_cause": None,
                "error_cause_note": None,
                "question_text": "What is the long term vibe?",
                "case_id": "c_104",
            },
            {
                "forecast_id": 5,
                "input_id": 105,
                "model": "aime_fast",
                "trace_id": "tr_105",
                "biz_day": date(2026, 11, 29),
                "status": "skipped",
                "forecast_type": None,
                "asset_class": None,
                "horizon": None,
                "answer_at": None,
                "premise_failed": False,
                "result": None,
                "score": None,
                "error_cause": None,
                "error_cause_note": None,
                "question_text": "What is AAPL PE ratio?",
                "case_id": "c_105",
            },
        ]
        snap_rows = [
            {"model": "aime_fast", "as_of": date(2026, 11, 28), "correct_cnt": 1, "total_cnt": 1},
        ]

        def _exec(sql: str, params=()):
            if "to_regclass" in sql:
                return _FakeResult(one={"ok": True})
            if "FROM public.forecast_records" in sql:
                return _FakeResult(fc_rows)
            if "FROM public.forecast_daily_snapshots" in sql:
                return _FakeResult(snap_rows)
            return _FakeResult([])

        conn = mock.MagicMock()
        conn.execute.side_effect = _exec

        # tr_101 already exists as an evaluated sample; tr_102/tr_103 are forecast-only
        samples_list = [
            ("evalslug01", {}, {"d": "2026-11-25", "case": "c_101", "m": "aime_fast", "tid": "tr_101"}, {}),
        ]
        slug_map: dict[str, list[int]] = {"evalslug01": [101, 901]}

        pred = pg_backend._build_pg_prediction(conn, samples_list, slug_map)
        self.assertIsNotNone(pred)
        self.assertEqual(pred["bank"], 5)
        self.assertEqual(pred["unverifiable"], 1)
        self.assertEqual(len(pred["questions"]), 3)
        self.assertEqual(len(pred["items"]), 3)
        self.assertEqual(pred["dates"], ["2026-11-25", "2026-11-26", "2026-11-29"])

        # Attribution flows must be a dict keyed by model matching data.js
        attr = pred["attribution"]
        self.assertEqual(attr["errors"], ["趋势外推"])
        self.assertEqual(attr["flows"]["aime_expert"], [1])
        self.assertEqual(attr["flows"]["aime_fast"], [0])

        # Accuracy includes both snapshot history and live today entries
        self.assertTrue(any(a["model"] == "aime_fast" and a["correct"] == 1 and a["total"] == 1 for a in pred["accuracy"]))
        self.assertTrue(any(a["model"] == "aime_expert" and a["correct"] == 0 and a["total"] == 1 for a in pred["accuracy"]))

        # Evaluated trace reuses its sample slug `s` and attaches forecast slug `f`
        it0 = pred["items"][0]
        self.assertEqual(it0["s"], "evalslug01")
        self.assertEqual(it0["f"], build.forecast_slug("aime", "aime_fast", "tr_101"))
        # Forecast-only trace registers [input_id, 0] in slug_map
        fslug_103 = build.forecast_slug("aime", "aime_fast", "tr_103")
        self.assertEqual(pred["items"][2]["s"], fslug_103)
        self.assertEqual(slug_map[fslug_103], [103, 0])

    def test_pg_forecast_panel_matches_frontend_contract(self) -> None:
        panel = pg_backend._pg_forecast_panel(
            {
                "status": "revealed",
                "result": "correct",
                "score": 1.0,
                "answer_at": date(2026, 11, 28),
                "forecast_type": "price_forecast_single",
                "asset_class": "us",
                "error_cause": None,
                "error_cause_note": None,
            },
            [
                {
                    "description": "NVDA up",
                    "instrument_name": "NVDA",
                    "instrument_code": "NVDA.O",
                    "metric": "direction",
                    "start_date": date(2026, 11, 24),
                    "end_date": date(2026, 11, 28),
                    "prediction_text": "up",
                    "truth_answer": "+3.2%",
                    "verdict": "hit",
                    "error_note": None,
                    "asset_class": "us",
                }
            ],
        )
        self.assertEqual(panel["status"], "已揭晓")
        self.assertEqual(panel["result"], "正确")
        self.assertEqual(panel["cls"], "美股")
        self.assertEqual(panel["targets"][0]["verdict"], "hit")


if __name__ == "__main__":
    unittest.main()
