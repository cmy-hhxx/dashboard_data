"""Unit tests for v2.0 internal_eval config, contract validation, routing, and 1..N compare."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

PKG_ROOT = Path(__file__).resolve().parent.parent
if str(PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(PKG_ROOT))

from internal_eval.compare import build_compare_payload
from internal_eval.config import load_config, parse_data_core_tokens, validate_model_name
from internal_eval.pipeline import PipelineManager
from internal_eval.store import InMemoryRunStore


class TestConfigAndAuthTokens(unittest.TestCase):
    def test_parse_data_core_tokens_roles(self) -> None:
        toks = parse_data_core_tokens("ro:tok_ro,rw:tok_rw,admin:tok_adm,bare_tok")
        self.assertEqual(
            toks,
            (("ro", "tok_ro"), ("rw", "tok_rw"), ("admin", "tok_adm"), ("rw", "bare_tok")),
        )

    def test_legacy_internal_eval_tokens_ignored(self) -> None:
        cfg = load_config(
            env={
                "INTERNAL_EVAL_API_TOKENS": "legacy:should_ignore",
                "DATA_CORE_API_TOKENS": "ro:r1,rw:w1",
            },
            env_file=Path("/nonexistent_env_file"),
        )
        self.assertEqual(cfg.auth_tokens, (("ro", "r1"), ("rw", "w1")))

    def test_dynamic_model_validation(self) -> None:
        self.assertEqual(validate_model_name("aime_expert"), "aime_expert")
        self.assertEqual(validate_model_name("aime_v3.2-preview"), "aime_v3.2-preview")
        with self.assertRaises(ValueError):
            validate_model_name("bad model/name")

    def test_tm_route_resolution(self) -> None:
        routes_json = json.dumps(
            {
                "default": {"template_task_id": "tpl_default", "concurrency_limit": 8, "is_pre": True},
                "aime_custom": {"template_task_id": "tpl_custom", "concurrency_limit": 4},
            }
        )
        cfg = load_config(
            env={"INTERNAL_EVAL_TM_ROUTES_JSON": routes_json},
            env_file=Path("/nonexistent_env_file"),
        )
        r_custom = cfg.resolve_tm_route("aime_custom")
        self.assertEqual(r_custom["template_task_id"], "tpl_custom")
        self.assertEqual(r_custom["concurrency_limit"], 4)
        self.assertTrue(r_custom["is_pre"])

        r_other = cfg.resolve_tm_route("aime_new_model")
        self.assertEqual(r_other["template_task_id"], "tpl_default")
        self.assertEqual(r_other["concurrency_limit"], 8)

    def test_tm_online_route_preserves_template_concurrency(self) -> None:
        cfg = load_config(
            env={
                "INTERNAL_EVAL_TASK_MANAGER_TEMPLATE_TASK_ID": "2740e85cb7b34909",
                "INTERNAL_EVAL_TASK_MANAGER_ONLINE_TEMPLATE_TASK_ID": "d2f68436629c4ac9",
                "INTERNAL_EVAL_TASK_MANAGER_CONCURRENCY": "10",
            },
            env_file=Path("/nonexistent_env_file"),
        )
        r_default = cfg.resolve_tm_route("aime_expert")
        self.assertEqual(r_default["template_task_id"], "2740e85cb7b34909")
        self.assertEqual(r_default["concurrency_limit"], 10)

        r_online = cfg.resolve_tm_route("aime_expert", online=True)
        self.assertEqual(r_online["template_task_id"], "d2f68436629c4ac9")
        self.assertNotIn("concurrency_limit", r_online)
        self.assertEqual(cfg.task_manager_max_history_turns, 5)

    def test_extract_history_from_nested_trace_message_pool_stops_at_subagent_system(self) -> None:
        from internal_eval.bench_sampler import extract_history_messages
        from internal_eval.task_manager import build_testset_cases

        doc = {
            "question": "Don't redo it. Just lock in this correct manner.",
            "traces": [
                {
                    "messages": [{"role": "user", "type": "user_question", "content": "Don't redo it. Just lock in this correct manner."}],
                    "message_pool": [
                        {"role": "system", "content": "Main AIME system prompt"},
                        {"role": "user", "content": "[2026-11-05T07:00:00-05:00] Daily market brief please"},
                        {"role": "assistant", "content": "Here is the brief"},
                        {"role": "user", "content": "Why is the 596 ticker list missing?"},
                        {"role": "assistant", "content": "You're right to push on this"},
                        {"role": "user", "content": "[2026-11-05T07:10:00-05:00] Don't redo it. Just lock in this correct manner."},
                        {"role": "system", "content": "Sub-agent FinQuery system prompt"},
                        {"role": "user", "content": "Don't redo it. Just lock in this correct manner."},
                    ],
                }
            ],
        }
        hist = extract_history_messages(doc)
        user_qs = [m["content"] for m in hist if m["role"] == "user"]
        self.assertEqual(user_qs, ["Daily market brief please", "Why is the 596 ticker list missing?"])

        cases = build_testset_cases(
            "run_mt",
            [{"case_key": "eq_00011", "eq_index": 11, "turn": "multi", "question": doc["question"], "history_messages": hist}],
            max_history_turns=5,
        )
        self.assertEqual(
            [x["query"] for x in cases[0]["input_list"]],
            [
                "Daily market brief please",
                "Why is the 596 ticker list missing?",
                "Don't redo it. Just lock in this correct manner.",
            ],
        )

    def test_runtime_config_hot_update_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {"INTERNAL_EVAL_WORK_ROOT": tmp, "INTERNAL_EVAL_MAX_CONCURRENT_RUNS": "1"}
            cfg = load_config(env=env, env_file=Path("/nonexistent_env_file"))
            self.assertEqual(cfg.max_concurrent_runs, 1)

            updated = cfg.update_runtime_config(
                {"max_concurrent_runs": 4, "max_queued_runs": 30, "allowed_eval_types": ["rsi", "internal_eval", "shadow"]}
            )
            self.assertEqual(updated["max_concurrent_runs"], 4)
            self.assertEqual(updated["max_queued_runs"], 30)
            self.assertEqual(updated["allowed_eval_types"], ["rsi", "internal_eval", "shadow"])

            # Reloading config preserves persisted runtime_config.json overrides
            reloaded = load_config(env=env, env_file=Path("/nonexistent_env_file"))
            self.assertEqual(reloaded.max_concurrent_runs, 4)
            self.assertEqual(reloaded.max_queued_runs, 30)
            self.assertEqual(reloaded.allowed_eval_types, ("rsi", "internal_eval", "shadow"))

            # Validation guards
            for bad in (
                {},
                {"unknown_key": 1},
                {"max_concurrent_runs": 0},
                {"max_concurrent_runs": 25},
                {"max_concurrent_runs": True},
                {"max_queued_runs": -1},
                {"allowed_eval_types": []},
            ):
                with self.assertRaises(ValueError):
                    cfg.update_runtime_config(bad)

    def test_inspect_eval_coverage_structured_and_legacy_fallback(self) -> None:
        from internal_eval.engines import extract_attribution_result, inspect_eval_coverage

        # 1. r534 structured complete
        c_ok = inspect_eval_coverage(
            {"turns": [{"summary": "回答完整", "eval_coverage": "complete", "failed_components": []}]}
        )
        self.assertFalse(c_ok["is_incomplete"])
        self.assertEqual(c_ok["eval_coverage"], "complete")
        self.assertEqual(c_ok["failed_components"], [])

        # 2. r534 structured partial with failed_components
        c_part = extract_attribution_result(
            {
                "case_key": "eq_00001",
                "turns": [
                    {
                        "meta": {"trace_id": "t1"},
                        "summary": "回答准确但缺增速拆解",
                        "eval_coverage": "partial",
                        "failed_components": ["web_search", "finquery.py", "web_search"],
                        "problem": [],
                    }
                ],
            }
        )
        self.assertTrue(c_part["is_incomplete_coverage"])
        self.assertEqual(c_part["eval_coverage"], "partial")
        self.assertEqual(c_part["failed_components"], ["web_search", "finquery.py"])

        # 3. r533 legacy text fallback (both markers)
        for marker_txt in (
            "评测覆盖不完整：部分组件调查未完成；主回答无明显错误",
            "本次存在评测覆盖不全情况，跳过该子模块",
        ):
            c_leg = inspect_eval_coverage({"turns": [{"summary": marker_txt}]})
            self.assertTrue(c_leg["is_incomplete"])
            self.assertEqual(c_leg["eval_coverage"], "partial")

        # 4. r533 legacy clean summary (no structured field)
        c_clean = inspect_eval_coverage({"turns": [{"summary": "回答清晰准确"}]})
        self.assertFalse(c_clean["is_incomplete"])
        self.assertIsNone(c_clean["eval_coverage"])


class TestMinimalContractValidation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = load_config(
            env={
                "INTERNAL_EVAL_WORK_ROOT": self.tmp.name,
                "INTERNAL_EVAL_COLLECTOR_MODE": "mock",
            },
            env_file=Path("/nonexistent_env_file"),
        )
        self.store = InMemoryRunStore()
        self.store.seed_bench(
            bench_key="bench_custom_v1",
            model="aime_v3_beta",
            bench_type="curated",
            items=[
                {"trace_id": "t1", "question": "Q1", "task": "个股分析", "subtask": "财报解读", "severity": "P0", "turn": "multi"},
                {"trace_id": "t2", "question": "Q2", "task": "个股分析", "subtask": "估值分析", "severity": "P1", "turn": "single"},
                {"trace_id": "t3", "question": "Q3", "task": "宏观策略", "subtask": "政策解读", "severity": "GOLD", "turn": "multi"},
            ],
        )
        self.store.seed_bench(
            bench_key="aime_expert:pool",
            model="aime_expert",
            bench_type="pool",
            items=[
                {
                    "trace_id": f"e{i}",
                    "question": f"EQ{i}",
                    "task": "个股分析" if i <= 12 else "宏观策略",
                    "subtask": "财报解读" if i <= 6 else ("估值分析" if i <= 12 else "政策解读"),
                    "severity": ("P0", "P1", "P2", "P3", "P4", "GOLD")[i % 6],
                    "turn": "multi" if i % 2 == 0 else "single",
                }
                for i in range(1, 21)
            ],
        )
        self.pm = PipelineManager(self.cfg, self.store, start_worker=False)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_single_candidate_shorthand_with_bench_key_inherits_model(self) -> None:
        run, created = self.pm.submit_run(
            {
                "eval_type": "internal_eval",
                "bench_key": "bench_custom_v1",
                "agent_id": "analyst-rc1",
                "base_url": "http://unused.internal/v1",
                "description": "新版分析师 Agent",
                "ratio": 0.67,
                "seed": 42,
            }
        )
        self.assertTrue(created)
        self.assertEqual(run["eval_type"], "internal_eval")
        self.assertEqual(run["model"], "aime_v3_beta")
        self.assertEqual(run["bench_key"], "bench_custom_v1")
        self.assertEqual(run["sampling"]["ratio"], 0.67)
        self.assertEqual(run["sampling"]["seed"], "42")
        self.assertEqual(run["sampling"]["expected_bench_count"], 2)
        self.assertEqual(run["status"], "queued")
        cands = self.store.get_candidates(run["run_id"])
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0]["candidate_key"], "candidate_1")
        self.assertEqual(cands[0]["agent_id"], "analyst-rc1")
        self.assertEqual(cands[0]["base_url"], "http://unused.internal/v1")
        self.assertEqual(cands[0]["description"], "新版分析师 Agent")

    def test_eval_type_required_and_extensible(self) -> None:
        # Missing eval_type -> 400 ValueError listing enums
        with self.assertRaisesRegex(ValueError, "eval_type"):
            self.pm.submit_run({"bench_key": "bench_custom_v1", "agent_id": "a1"})
        # Unknown eval_type -> 400 ValueError
        with self.assertRaisesRegex(ValueError, "eval_type"):
            self.pm.submit_run({"eval_type": "unknown_track", "bench_key": "bench_custom_v1", "agent_id": "a1"})
        # Extensible via INTERNAL_EVAL_ALLOWED_EVAL_TYPES
        cfg_ext = load_config(
            env={
                "INTERNAL_EVAL_WORK_ROOT": self.tmp.name,
                "INTERNAL_EVAL_COLLECTOR_MODE": "mock",
                "INTERNAL_EVAL_ALLOWED_EVAL_TYPES": "rsi,internal_eval,shadow_eval",
            },
            env_file=Path("/nonexistent_env_file"),
        )
        pm_ext = PipelineManager(cfg_ext, self.store, start_worker=False)
        run, _ = pm_ext.submit_run({"eval_type": "shadow_eval", "bench_key": "bench_custom_v1", "agent_id": "a1"})
        self.assertEqual(run["eval_type"], "shadow_eval")

    def test_deprecated_fields_rejected(self) -> None:
        for bad in (
            {"eval_type": "internal_eval", "bench_key": "bench_custom_v1", "agent_id": "a1", "count": 2},
            {"eval_type": "internal_eval", "bench_key": "bench_custom_v1", "agent_id": "a1", "question_count": 2},
            {"eval_type": "internal_eval", "bench_key": "bench_custom_v1", "agent_id": "a1", "tier": 500},
            {"eval_type": "internal_eval", "before_agent": "a", "after_agent": "b", "bench_key": "bench_custom_v1"},
            {"eval_type": "internal_eval", "agent_id": "a1", "bench_key": "bench_custom_v1", "sides": ["before", "after"]},
            {"eval_type": "internal_eval", "agent_id": "a1", "bench_key": "bench_custom_v1", "before_mode": "historical"},
            {"eval_type": "internal_eval", "agent_id": "a1", "bench_key": "bench_custom_v1", "task_manager": {"template_task_id": "x"}},
            {"eval_type": "internal_eval", "agent_id": "a1", "bench_key": "bench_custom_v1", "template_task_id": "x"},
            {"eval_type": "internal_eval", "agent_id": "a1", "bench_key": "bench_custom_v1", "is_pre": True},
            {"eval_type": "internal_eval", "agent_id": "a1", "bench_key": "bench_custom_v1", "concurrency_limit": 20},
            {"eval_type": "internal_eval", "candidates": [{"agent_id": "a1", "is_pre": True}], "bench_key": "bench_custom_v1"},
        ):
            with self.assertRaises(ValueError, msg=f"Should reject {bad}"):
                self.pm.submit_run(bad)

    def test_bench_key_model_conflict_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.pm.submit_run(
                {
                    "eval_type": "internal_eval",
                    "bench_key": "bench_custom_v1",
                    "model": "aime_expert",
                    "agent_id": "a1",
                }
            )

    def test_filters_ratio_seed_reproducibility_and_guardrails(self) -> None:
        # Guardrail: omitting bench_key, filters, and extra_traces -> rejected
        with self.assertRaisesRegex(ValueError, "bench_key"):
            self.pm.submit_run({"eval_type": "internal_eval", "agent_id": "a1", "ratio": 0.2})

        # Filters without bench_key default to <model>:pool
        run, _ = self.pm.submit_run(
            {
                "eval_type": "internal_eval",
                "agent_id": "a1",
                "ratio": 0.5,
                "filters": {
                    "categories": [{"task": "个股分析", "sub_task": "财报解读"}, "宏观策略"],
                    "severities": ["P0", "P1", "P2", "P3", "P4"],
                    "turn_type": "multi",
                },
            }
        )
        self.assertEqual(run["model"], "aime_expert")
        self.assertEqual(run["bench_key"], "aime_expert:pool")
        self.assertTrue(run["sampling"]["seed"])  # auto-generated because ratio < 1
        self.assertGreater(run["sampling"]["filtered_total"], 0)

        # Deterministic reproducibility: same filters + ratio + seed -> identical trace_ids
        t1, m1 = self.store.sample_bench_targets(
            bench_key="aime_expert:pool",
            model="aime_expert",
            filters={"categories": ["个股分析"], "turn_type": "multi"},
            ratio=0.5,
            seed="seed_abc",
        )
        t2, m2 = self.store.sample_bench_targets(
            bench_key="aime_expert:pool",
            model="aime_expert",
            filters={"categories": ["个股分析"], "turn_type": "multi"},
            ratio=0.5,
            seed="seed_abc",
        )
        self.assertEqual([x["source_trace_id"] for x in t1], [x["source_trace_id"] for x in t2])
        self.assertEqual(m1["filtered_total"], 6)
        self.assertEqual(len(t1), 3)

        # 0-match filter rejected synchronously at submit_run
        with self.assertRaisesRegex(ValueError, "命中 0 题"):
            self.pm.submit_run(
                {
                    "eval_type": "internal_eval",
                    "bench_key": "bench_custom_v1",
                    "agent_id": "a1",
                    "filters": {"categories": ["不存在的分类"]},
                }
            )

        # Invalid ratio rejected
        for bad_ratio in (0, -0.1, 1.5, True, "abc"):
            with self.assertRaises(ValueError):
                self.pm.submit_run(
                    {"eval_type": "internal_eval", "bench_key": "bench_custom_v1", "agent_id": "a1", "ratio": bad_ratio}
                )

    def test_online_candidate_validation(self) -> None:
        run, created = self.pm.submit_run(
            {
                "eval_type": "rsi",
                "bench_key": "bench_custom_v1",
                "online": True,
                "description": "线上默认模型",
            }
        )
        self.assertTrue(created)
        self.assertEqual(run["eval_type"], "rsi")
        cands = self.store.get_candidates(run["run_id"])
        self.assertEqual(len(cands), 1)
        self.assertTrue(cands[0]["online"])
        self.assertEqual(cands[0]["agent_id"], "")
        self.assertEqual(cands[0]["source_mode"], "live")

        # agent_id="online" (case-insensitive) normalizes to online=True & agent_id=""
        for payload_in in (
            {"eval_type": "rsi", "bench_key": "bench_custom_v1", "agent_id": "online"},
            {"eval_type": "rsi", "bench_key": "bench_custom_v1", "agent_id": "ONLINE", "online": True},
            {
                "eval_type": "internal_eval",
                "bench_key": "bench_custom_v1",
                "candidates": [
                    {"source_mode": "slice", "description": "历史基线", "is_baseline": True},
                    {"agent_id": " Online ", "description": "线上新发版"},
                ],
            },
        ):
            r_on, ok_on = self.pm.submit_run(payload_in)
            self.assertTrue(ok_on)
            cands_on = self.store.get_candidates(r_on["run_id"])
            live_c = next(c for c in cands_on if c["source_mode"] == "live")
            self.assertTrue(live_c["online"])
            self.assertEqual(live_c["agent_id"], "")
            if not payload_in.get("candidates"):
                self.assertEqual(live_c["description"], "线上默认模型")

        # Reject online=True with non-empty agent_id, slice mode, or mixed batch
        for bad in (
            {"eval_type": "rsi", "bench_key": "bench_custom_v1", "online": True, "agent_id": "a1"},
            {"eval_type": "rsi", "bench_key": "bench_custom_v1", "online": True, "source_mode": "slice"},
            {"eval_type": "rsi", "bench_key": "bench_custom_v1", "agent_id": "online", "source_mode": "slice"},
            {
                "eval_type": "rsi",
                "bench_key": "bench_custom_v1",
                "candidates": [
                    {"online": True, "description": "线上"},
                    {"agent_id": "a1", "description": "预发"},
                ],
            },
            {
                "eval_type": "rsi",
                "bench_key": "bench_custom_v1",
                "candidates": [
                    {"agent_id": "ONLINE", "description": "线上"},
                    {"agent_id": "a1", "description": "预发"},
                ],
            },
        ):
            with self.assertRaises(ValueError, msg=f"Should reject {bad}"):
                self.pm.submit_run(bad)


class TestCompare1ToN(unittest.TestCase):
    def test_compare_single_and_three_candidates(self) -> None:
        run = {"run_id": "version_20261130_aime_expert_abc123", "model": "aime_expert", "status": "succeeded"}
        targets = [
            {"case_key": "eq_00001", "question": "Q1", "source_origin": "bench"},
            {"case_key": "eq_00002", "question": "Q2", "source_origin": "算法提供"},
        ]
        cands = [
            {"candidate_key": "candidate_1", "candidate_idx": 1, "agent_id": "a1", "description": "基线", "source_mode": "slice", "is_baseline": True},
            {"candidate_key": "candidate_2", "candidate_idx": 2, "agent_id": "a2", "description": "新模型A", "source_mode": "live", "is_baseline": False},
            {"candidate_key": "candidate_3", "candidate_idx": 3, "agent_id": "a3", "description": "新模型B", "source_mode": "live", "is_baseline": False},
        ]
        cases_by_cand = {
            "candidate_1": {
                "eq_00001": {"status": "ready", "is_gold": False, "max_severity": "P1", "problem_count": 1, "cluster_paths": ["S1.M1.L1"], "problems": [{"cluster_code": "S1.M1.L1", "cluster_name": "叶子1"}]},
                "eq_00002": {"status": "ready", "is_gold": True, "max_severity": "GOLD", "problem_count": 0, "cluster_paths": [], "problems": []},
            },
            "candidate_2": {
                "eq_00001": {"status": "ready", "is_gold": True, "max_severity": "GOLD", "problem_count": 0, "cluster_paths": [], "problems": []},
                "eq_00002": {"status": "ready", "is_gold": True, "max_severity": "GOLD", "problem_count": 0, "cluster_paths": [], "problems": []},
            },
            "candidate_3": {
                "eq_00001": {"status": "ready", "is_gold": False, "max_severity": "P0", "problem_count": 2, "cluster_paths": ["S2.M2.L2"], "problems": [{"cluster_code": "S2.M2.L2", "cluster_name": "叶子2"}]},
                "eq_00002": {"status": "ready", "is_gold": False, "max_severity": "P2", "problem_count": 1, "cluster_paths": ["S2.M2.L2"], "problems": [{"cluster_code": "S2.M2.L2", "cluster_name": "叶子2"}]},
            },
        }
        # Single candidate -> 0 pairwise & no redundant round_key
        single = build_compare_payload(run=run, candidates=cands[:1], targets=targets, cases_by_candidate={"candidate_1": cases_by_cand["candidate_1"]})
        self.assertEqual(single["run_id"], run["run_id"])
        self.assertNotIn("round_key", single)
        self.assertEqual(len(single["candidates"]), 1)
        self.assertEqual(single["pairwise_comparisons"], [])

        # 3 candidates -> 2 pairwise (candidate_1 vs candidate_2, candidate_1 vs candidate_3)
        multi = build_compare_payload(run=run, candidates=cands, targets=targets, cases_by_candidate=cases_by_cand)
        self.assertEqual(len(multi["candidates"]), 3)
        self.assertEqual(len(multi["pairwise_comparisons"]), 2)
        pw1 = multi["pairwise_comparisons"][0]
        self.assertEqual(pw1["baseline_key"], "candidate_1")
        self.assertEqual(pw1["target_key"], "candidate_2")
        self.assertEqual(pw1["paired_summary"]["improved"], 1)
        self.assertEqual(pw1["severity_migration_matrix"]["P1"]["GOLD"], 1)

        # Explicit baseline & target
        explicit = build_compare_payload(
            run=run, candidates=cands, targets=targets, cases_by_candidate=cases_by_cand,
            baseline_key="candidate_2", target_key="candidate_3",
        )
        self.assertEqual(len(explicit["pairwise_comparisons"]), 1)
        self.assertEqual(explicit["pairwise_comparisons"][0]["paired_summary"]["regressed"], 2)


if __name__ == "__main__":
    unittest.main()
