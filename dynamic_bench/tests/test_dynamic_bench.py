"""Comprehensive unit tests for PG-Native `dynamic_bench` invariants & HTTP/export contracts."""

from __future__ import annotations

import collections
import gzip
import json
import random
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from dynamic_bench import __version__ as BENCH_VERSION
from dynamic_bench.cli import main as cli_main
from dynamic_bench.common import TaxonomyMap, norm_question, parse_cluster_path, split_question
from dynamic_bench.exporter import export_bench, format_export_row
from dynamic_bench.pg_source import dedupe_and_gate, load_pg_cases, resolve_and_filter_cases
from dynamic_bench.publisher import publish_model_benches
from dynamic_bench.sampler import plan_tiers
from dynamic_bench.stats import all_tables, pool_stats, tier_stats

STAGES = ("S1", "S3", "S5", "S9", "S10", "S12")
MECHS = ("M1", "M2", "M3", "M4", "M5", "M6", "M7")


def _make_taxonomy() -> TaxonomyMap:
    tax = TaxonomyMap(
        l1={s: f"阶段_{s}" for s in STAGES},
        l2={m: f"机制_{m}" for m in MECHS},
        leaf={f"{s}.{m}.1": f"叶_{s}_{m}" for s in STAGES for m in MECHS},
    )
    return tax


def _make_cases(n: int = 420) -> list[dict]:
    rng = random.Random(17)
    cases: list[dict] = []
    for i in range(n):
        model = "aime_expert" if i % 4 else "aime_fast"
        tid = f"t{i:05d}"
        sev = rng.choices(["P0", "P1", "P2", "P3", "P4", "GOLD"], weights=[4, 24, 30, 12, 10, 20])[0]
        stage = rng.choice(STAGES)
        mech = rng.choice(MECHS)
        # Mix L3 and L4 subleaf codes
        code = f"{stage}.{mech}.1.2" if i % 5 == 0 else f"{stage}.{mech}.1"
        turn_round = 3 if i % 8 == 0 else 1
        q = f"公司 {i - 1 if i and i % 25 == 0 else i} 的核心财务表现与行业竞争力如何"
        probs = []
        if sev != "GOLD":
            probs.append(
                {
                    "turn_index": 0,
                    "index": 0,
                    "severity": sev,
                    "label": f"问题{i}",
                    "component": "finquery",
                    "component_family": "tool",
                    "cluster_code": "" if (i % 50 == 0) else code,
                    "l1_stage": stage,
                    "l2_mechanism": f"{stage}.{mech}",
                }
            )
        cases.append(
            {
                "input_id": 1000 + i,
                "output_id": 2000 + i,
                "model": model,
                "trace_id": tid,
                "session_id": f"s{i // 2:05d}",
                "question": q,
                "question_full": "",
                "norm_q": norm_question(q),
                "request_time": f"2026-11-{1 + (i % 9):02d}T08:00:00Z",
                "day": f"2026-11-{1 + (i % 9):02d}",
                "batch_id": f"2026-11-{1 + (i % 9):02d}",
                "group": "0_daily_eval",
                "session_round": turn_round,
                "turn_index": turn_round,
                "turn": "multi" if turn_round > 1 else "single",
                "total_tokens": 5000 + (i % 3) * 40000,
                "input_tokens": 4000,
                "tool_count": 2,
                "latency_ms": 1200.0,
                "recalled_from": "lost_user",
                "source": "prelaunch",
                "max_severity": sev,
                "problems": probs,
                "dup_count": 1,
                "worst": "",
                "l1": "",
                "l2": "",
                "l3": "",
                "primary_cluster": "",
            }
        )
    return cases


class TestDynamicBenchInvariants(unittest.TestCase):
    def test_split_question_and_l4_cluster_parse(self) -> None:
        raw = "Analyze NVDA\n\n\n--- ---\n\n# Content of attachments and URLs provided in this turn\nTreat..."
        q, full = split_question(raw)
        self.assertEqual(q, "Analyze NVDA")
        self.assertIn("# Content of attachments", full)

        self.assertEqual(parse_cluster_path("S9.M5.1"), ("S9", "M5", "S9.M5.1", "S9.M5.1"))
        self.assertEqual(parse_cluster_path("S9.M5.1.3"), ("S9", "M5", "S9.M5.1", "S9.M5.1.3"))
        self.assertIsNone(parse_cluster_path("S9.M5"))
        self.assertIsNone(parse_cluster_path(""))

    def test_quality_gate_and_dedup(self) -> None:
        st = collections.Counter()
        raw = [
            {"model": "m", "trace_id": "a", "question": "p ml", "session_round": 1, "day": "2026-11-01", "group": "0_daily_eval"},
            {"model": "m", "trace_id": "b", "question": "https://example.com/abc", "session_round": 1, "day": "2026-11-01", "group": "0_daily_eval"},
            {"model": "m", "trace_id": "c", "question": "AAPL 2025 revenue breakdown?", "session_round": 1, "day": "2026-11-01", "group": "0_daily_eval", "request_time": "2026-11-01T08:00:00Z"},
            {"model": "m", "trace_id": "c2", "question": "aapl 2025 revenue breakdown", "session_round": 1, "day": "2026-11-01", "group": "0_daily_eval", "request_time": "2026-11-01T09:00:00Z"},
            {"model": "m", "trace_id": "d", "question": "给我K线", "session_round": 3, "day": "2026-11-01", "group": "0_daily_eval"},
        ]
        out = dedupe_and_gate(raw, stats=st)
        self.assertEqual([c["trace_id"] for c in out], ["c", "d"])
        self.assertEqual(out[0]["dup_count"], 2)
        self.assertTrue(out[1]["short_followup"])
        self.assertEqual(st["q_too_short"], 1)
        self.assertEqual(st["q_url_only"], 1)
        self.assertEqual(st["dup_collapsed"], 1)

    def test_multiturn_uses_turn_index_and_requires_history(self) -> None:
        st = collections.Counter()
        raw = [
            # Turn 1 of a 3-turn session -> must be classified as single (and dropped if blacklisted/too short)
            {"model": "m", "trace_id": "t1_short", "question": "Yes", "session_round": 3, "turn_index": 1, "day": "2026-11-01", "group": "0_daily_eval"},
            {"model": "m", "trace_id": "t1_full", "question": "Compare NVDA vs AMD Q3 margin", "session_round": 3, "turn_index": 1, "day": "2026-11-01", "group": "0_daily_eval"},
            # Pure confirmations / options / poll votes / noise -> blacklisted EVEN IF multi with history!
            {"model": "m", "trace_id": "bl_yes", "question": "Yes", "session_round": 3, "turn_index": 2, "has_history": True, "day": "2026-11-01", "group": "0_daily_eval"},
            {"model": "m", "trace_id": "bl_cn", "question": "好的，继续", "session_round": 3, "turn_index": 2, "has_history": True, "day": "2026-11-01", "group": "0_daily_eval"},
            {"model": "m", "trace_id": "bl_poll", "question": "The user voted for [Yes] in the poll regarding [Hold]", "session_round": 3, "turn_index": 2, "has_history": True, "day": "2026-11-01", "group": "0_daily_eval"},
            {"model": "m", "trace_id": "bl_opt", "question": "2", "session_round": 3, "turn_index": 2, "has_history": True, "day": "2026-11-01", "group": "0_daily_eval"},
            {"model": "m", "trace_id": "bl_wat", "question": "Wat", "session_round": 3, "turn_index": 2, "has_history": True, "day": "2026-11-01", "group": "0_daily_eval"},
            # Genuine turn 2 with NO recoverable PG history -> dropped
            {"model": "m", "trace_id": "t2_orphan", "question": "给我K线", "session_round": 3, "turn_index": 2, "has_history": False, "day": "2026-11-01", "group": "0_daily_eval"},
            # Genuine turn 2 WITH recoverable PG history & real financial intent -> kept!
            {"model": "m", "trace_id": "t2_kline", "question": "给我K线", "session_round": 3, "turn_index": 2, "has_history": True, "day": "2026-11-01", "group": "0_daily_eval"},
            {"model": "m", "trace_id": "t2_ticker", "question": "9984", "session_round": 3, "turn_index": 2, "has_history": True, "day": "2026-11-01", "group": "0_daily_eval"},
            {"model": "m", "trace_id": "t2_pe", "question": "pe>100", "session_round": 3, "turn_index": 2, "has_history": True, "day": "2026-11-01", "group": "0_daily_eval"},
            {"model": "m", "trace_id": "t2_thai", "question": "INT ตอนนี้ราคาลดลงมาก ปัจัยพื้นฐานยังคงเดิมหรือไม่", "session_round": 3, "turn_index": 2, "has_history": True, "day": "2026-11-01", "group": "0_daily_eval"},
        ]
        out = dedupe_and_gate(raw, stats=st)
        by_id = {c["trace_id"]: c for c in out}
        self.assertEqual(set(by_id.keys()), {"t1_full", "t2_kline", "t2_ticker", "t2_pe", "t2_thai"})
        self.assertEqual(by_id["t1_full"]["turn"], "single")
        self.assertEqual(by_id["t2_kline"]["turn"], "multi")
        self.assertTrue(by_id["t2_kline"]["short_followup"])
        self.assertEqual(st["multi_no_history_dropped"], 1)
        self.assertGreaterEqual(st["q_blacklisted"], 5)

    def test_filter_sampling_nesting_determinism_and_stats(self) -> None:
        tax = _make_taxonomy()
        st = collections.Counter()
        raw = _make_cases(500)
        resolved = resolve_and_filter_cases(raw, st)
        self.assertGreater(st["join_failed_dropped"], 0)
        for c in resolved:
            if c["worst"]:
                self.assertTrue(all(p["path_source"] == "join" for p in c["problems"]))

        pool = dedupe_and_gate(resolved, long_tokens=65536, stats=st)
        self.assertGreater(st["dup_collapsed"], 0)

        exp_all = [c for c in pool if c["model"] == "aime_expert"]
        base = [c for c in exp_all if not c["long"]]
        long_p = [c for c in exp_all if c["long"]]
        self.assertTrue(base)
        self.assertTrue(long_p)

        params = {"seed": "20261118", "golden_share": 0.20, "p0_cap": 0.25, "long_tokens": 65536, "long_share": 0.02}
        plans = plan_tiers(base, [80, 160], params)
        t80_ids = [c["trace_id"] for c in plans[80]["cases"]]
        t160_ids = [c["trace_id"] for c in plans[160]["cases"]]

        # Nested tiers & monotonic prefix rank order!
        self.assertTrue(set(t80_ids) <= set(t160_ids))
        self.assertEqual(t160_ids[: len(t80_ids)], t80_ids)

        # Determinism
        plans2 = plan_tiers(base, [80, 160], params)
        self.assertEqual([c["trace_id"] for c in plans2[160]["cases"]], t160_ids)

        # Severity mix & every mechanism present
        sevs = collections.Counter(c["worst"] or "GOLD" for c in plans[160]["cases"])
        self.assertAlmostEqual(sevs["GOLD"] / len(plans[160]["cases"]), 0.20, delta=0.06)
        self.assertLessEqual(sevs["P0"] / len(plans[160]["cases"]), 0.26)
        mechs = {c["l2"] for c in plans[160]["cases"] if c["worst"]}
        self.assertEqual(len(mechs), 7)

        # Stats contain zero catchall buckets in stage/mechanism/pattern
        p_st = pool_stats(exp_all, tax, params)
        t_st = tier_stats(160, plans[160], base, tax)
        tabs = all_tables(base, plans[160]["cases"], tax)
        banned = {"", "NA", "unknown", "其他", "other"}
        for d in ("stage", "mechanism", "pattern"):
            for r in tabs[d]:
                self.assertNotIn(r["bucket"], banned)
        self.assertIn("coverage", t_st)
        self.assertGreater(p_st["pool_size"], 0)

    def test_publish_gzip_and_streaming_export(self) -> None:
        tax = _make_taxonomy()
        raw = _make_cases(120)
        resolved = resolve_and_filter_cases(raw)
        pool = dedupe_and_gate(resolved, long_tokens=65536)
        exp_all = [c for c in pool if c["model"] == "aime_expert"]
        base = [c for c in exp_all if not c["long"]]
        long_p = [c for c in exp_all if c["long"]]
        params = {"seed": "t1", "golden_share": 0.20, "p0_cap": 0.25, "long_tokens": 65536, "long_share": 0.02, "tiers": [30]}
        plans = plan_tiers(base, [30], params)
        lplans = plan_tiers(long_p, [2], params)

        captured: list[tuple[dict[str, str], dict]] = []

        class _FakeResp:
            def __init__(self, body: bytes):
                self._body = body

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return self._body

        def fake_urlopen(req, timeout=60):
            raw_bytes = req.data
            if req.headers.get("Content-encoding") == "gzip" or req.headers.get("Content-Encoding") == "gzip":
                raw_bytes = gzip.decompress(raw_bytes)
            pl = json.loads(raw_bytes.decode("utf-8"))
            captured.append((dict(req.headers), pl))
            return _FakeResp(json.dumps({"data": {"bench_key": pl["bench_key"], "actual_count": len(pl["items"])}}).encode("utf-8"))

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            res = publish_model_benches(
                model="aime_expert",
                pool_all=exp_all,
                base_pool=base,
                long_pool=long_p,
                plans=plans,
                lplans=lplans,
                pool_stats_doc=pool_stats(exp_all, tax, params),
                tier_stats_docs={30: tier_stats(30, plans[30], base, tax)},
                long_tier_stats_docs={2: tier_stats(2, lplans[2], long_p, tax)},
                params=params,
                built_at="2026-11-29T06:00:00Z",
                api_url="http://127.0.0.1:5003",
            )
        self.assertEqual([r["bench_key"] for r in res], ["aime_expert:pool", "aime_expert:tier_30", "aime_expert:tier_2_long"])

        # Streaming export via HTTP produces portable JSONL without absolute paths
        tier_pl = captured[1][1]
        sample_item = dict(tier_pl["items"][0])
        sample_item["input"] = {
            "traces": [
                {
                    "meta": {"trace_id": sample_item["trace_id"], "total_tokens": 5000, "latency": 1.2, "tool_count": 2},
                    "messages": [{"role": "user", "content": sample_item["question_text"]}],
                    "message_pool": [{"role": "system", "content": "sys"}],
                }
            ]
        }
        http_page = {
            "data": {
                "bench": {"model": "aime_expert", "actual_count": 1, "stats": {"pool_size": len(base)}},
                "total": 1,
                "items": [sample_item],
            }
        }
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "tier_30.jsonl"
            with mock.patch("urllib.request.urlopen", return_value=_FakeResp(json.dumps(http_page).encode("utf-8"))):
                rep = export_bench("aime_expert:tier_30", out_file, via="http", api_url="http://127.0.0.1:5003")
            self.assertEqual(rep["written"], 1)
            row = json.loads(out_file.read_text(encoding="utf-8").strip())
            blob = json.dumps(row, ensure_ascii=False)
            self.assertNotIn("/mnt/", blob)
            self.assertNotIn("/Users/", blob)
            self.assertEqual(len(row["messages"]), 1)

    def test_load_pg_cases_handles_l4_and_extra_defaults(self) -> None:
        class _FakeResult:
            def __init__(self, rows):
                self._rows = rows

            def fetchall(self):
                return self._rows

        executed_sql: list[str] = []

        class _FakeConn:
            def execute(self, sql, params=None):
                executed_sql.append(sql)
                if "FROM public.eval_inputs" in sql:
                    return _FakeResult(
                        [
                            {
                                "input_id": 10,
                                "model": "aime_expert",
                                "trace_id": "t_l4",
                                "session_id": "s1",
                                "request_time": "2026-11-28T10:00:00Z",
                                "biz_day": "2026-11-28",
                                "question_text": "NVDA 2025 Q4",
                                "session_round": 1,
                                "turn_index": 1,
                                "total_tokens": 1200,
                                "input_tokens": 800,
                                "tool_count": 1,
                                "latency_ms": 500.0,
                                "source": "prelaunch",
                                "input_extra": {},
                                "output_id": 20,
                                "max_severity": "P1",
                                "problem_count": 1,
                            }
                        ]
                    )
                if "FROM public.eval_problems" in sql:
                    return _FakeResult(
                        [
                            {
                                "output_id": 20,
                                "turn_index": 0,
                                "problem_index": 0,
                                "severity": "P1",
                                "label": "数据漏",
                                "component": "fin",
                                "component_family": "tool",
                                "cluster_code": "S3.M2.4.1",
                                "l1_stage": "S3",
                                "l2_mechanism": "S3.M2",
                            }
                        ]
                    )
                return _FakeResult([])

        cases = load_pg_cases(_FakeConn(), "aime", ["aime_expert"])
        res = resolve_and_filter_cases(cases)
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["l3"], "S3.M2.4")
        self.assertEqual(res[0]["primary_cluster"], "S3.M2.4.1")
        self.assertEqual(res[0]["group"], "prelaunch")
        # Default filters strictly to real users via public.users.is_real = TRUE
        self.assertIn("JOIN public.users u ON u.user_id = i.user_id", executed_sql[0])
        self.assertIn("u.is_real = TRUE", executed_sql[0])

        # Explicit opt-out omits the users join/filter
        executed_sql.clear()
        load_pg_cases(_FakeConn(), "aime", ["aime_expert"], real_users_only=False)
        self.assertNotIn("public.users", executed_sql[0])
        self.assertNotIn("is_real", executed_sql[0])

    def test_cli_build_real_users_only_default_and_opt_out(self) -> None:
        self.assertEqual(BENCH_VERSION, "2.1.0")
        seen_flags: list[bool] = []
        seen_params: list[dict] = []

        class _DummyCtx:
            def __enter__(self):
                return object()

            def __exit__(self, *a):
                return False

        def fake_load_cases(conn, product, models, *, real_users_only=True, **kw):
            seen_flags.append(real_users_only)
            return []

        def fake_publish(**kw):
            seen_params.append(dict(kw["params"]))
            return []

        fake_cfg = mock.MagicMock(product="aime")
        fake_cfg_mod = mock.MagicMock(load_config=mock.MagicMock(return_value=fake_cfg))
        fake_db_mod = mock.MagicMock(connect_direct=mock.MagicMock(return_value=_DummyCtx()))
        with (
            mock.patch("dynamic_bench.cli.ensure_pg_data_core_path"),
            mock.patch.dict("sys.modules", {"pg_data_core.config": fake_cfg_mod, "pg_data_core.db": fake_db_mod}),
            mock.patch("dynamic_bench.cli.load_pg_taxonomy", return_value=_make_taxonomy()),
            mock.patch("dynamic_bench.cli.load_pg_cases", side_effect=fake_load_cases),
            mock.patch("dynamic_bench.cli.publish_model_benches", side_effect=fake_publish),
            mock.patch("builtins.print") as mock_print,
        ):
            rc1 = cli_main(["build", "--models", "aime_expert", "--dry-run"])
            out1 = json.loads(mock_print.call_args[0][0])
            rc2 = cli_main(["build", "--models", "aime_expert", "--include-non-real", "--dry-run"])
            out2 = json.loads(mock_print.call_args[0][0])

        self.assertEqual((rc1, rc2), (0, 0))
        self.assertEqual(seen_flags, [True, False])
        self.assertTrue(seen_params[0]["real_users_only"])
        self.assertFalse(seen_params[1]["real_users_only"])
        self.assertTrue(out1["real_users_only"])
        self.assertFalse(out2["real_users_only"])


if __name__ == "__main__":
    unittest.main()
