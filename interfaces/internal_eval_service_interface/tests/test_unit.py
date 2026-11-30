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
                {"trace_id": "t1", "question": "Q1"},
                {"trace_id": "t2", "question": "Q2"},
                {"trace_id": "t3", "question": "Q3"},
            ],
        )
        self.store.seed_bench(
            bench_key="tier_aime_expert_500",
            model="aime_expert",
            bench_type="tier",
            tier_size=500,
            items=[{"trace_id": f"e{i}", "question": f"EQ{i}"} for i in range(1, 21)],
        )
        self.pm = PipelineManager(self.cfg, self.store, start_worker=False)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_single_candidate_shorthand_with_bench_key_inherits_model(self) -> None:
        run, created = self.pm.submit_run(
            {
                "bench_key": "bench_custom_v1",
                "agent_id": "analyst-rc1",
                "base_url": "http://unused.internal/v1",
                "description": "新版分析师 Agent",
                "count": 2,
            }
        )
        self.assertTrue(created)
        self.assertEqual(run["model"], "aime_v3_beta")
        self.assertEqual(run["bench_key"], "bench_custom_v1")
        self.assertEqual(run["requested_count"], 2)
        self.assertEqual(run["status"], "queued")
        cands = self.store.get_candidates(run["run_id"])
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0]["candidate_key"], "candidate_1")
        self.assertEqual(cands[0]["agent_id"], "analyst-rc1")
        self.assertEqual(cands[0]["base_url"], "http://unused.internal/v1")
        self.assertEqual(cands[0]["description"], "新版分析师 Agent")

    def test_deprecated_fields_rejected(self) -> None:
        for bad in (
            {"before_agent": "a", "after_agent": "b", "count": 5},
            {"agent_id": "a1", "count": 5, "sides": ["before", "after"]},
            {"agent_id": "a1", "count": 5, "before_mode": "historical"},
            {"agent_id": "a1", "count": 5, "task_manager": {"template_task_id": "x"}},
            {"agent_id": "a1", "count": 5, "template_task_id": "x"},
            {"agent_id": "a1", "count": 5, "is_pre": True},
            {"agent_id": "a1", "count": 5, "concurrency_limit": 20},
            {"candidates": [{"agent_id": "a1", "is_pre": True}], "count": 5},
        ):
            with self.assertRaises(ValueError, msg=f"Should reject {bad}"):
                self.pm.submit_run(bad)

    def test_bench_key_model_conflict_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.pm.submit_run(
                {
                    "bench_key": "bench_custom_v1",
                    "model": "aime_expert",
                    "agent_id": "a1",
                }
            )

    def test_arbitrary_count_without_bench_key_defaults_to_aime_expert(self) -> None:
        run, _ = self.pm.submit_run({"agent_id": "a1", "count": 7, "description": "抽7题"})
        self.assertEqual(run["model"], "aime_expert")
        self.assertEqual(run["requested_count"], 7)

    def test_online_candidate_validation(self) -> None:
        run, created = self.pm.submit_run(
            {
                "bench_key": "bench_custom_v1",
                "online": True,
                "description": "线上默认模型",
            }
        )
        self.assertTrue(created)
        cands = self.store.get_candidates(run["run_id"])
        self.assertEqual(len(cands), 1)
        self.assertTrue(cands[0]["online"])
        self.assertEqual(cands[0]["agent_id"], "")
        self.assertEqual(cands[0]["source_mode"], "live")

        # Reject online=True with non-empty agent_id, slice mode, or mixed batch
        for bad in (
            {"bench_key": "bench_custom_v1", "online": True, "agent_id": "a1"},
            {"bench_key": "bench_custom_v1", "online": True, "source_mode": "slice"},
            {
                "bench_key": "bench_custom_v1",
                "candidates": [
                    {"online": True, "description": "线上"},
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
