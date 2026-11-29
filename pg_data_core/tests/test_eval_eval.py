"""Unit tests for the Eval-of-Eval (评测评测) pure metric engine and release gate logic."""

from __future__ import annotations

import unittest

from pg_data_core.eval_eval import (
    aggregate_run_metrics,
    compute_evidence_closure,
    compute_repeatability,
    compute_weighted_kappa,
    evaluate_gate,
    match_problems,
    score_trial,
)


class TestEvalOfEvalMetrics(unittest.TestCase):
    def test_weighted_kappa_and_confusion_matrix(self) -> None:
        # Perfect agreement
        res_perf = compute_weighted_kappa([("P0", "P0"), ("P2", "P2"), ("GOLD", "GOLD")])
        self.assertEqual(res_perf["exact_match_rate"], 1.0)
        self.assertEqual(res_perf["within_1_rate"], 1.0)
        self.assertEqual(res_perf["weighted_kappa"], 1.0)
        self.assertEqual(res_perf["over_severe_rate"], 0.0)
        self.assertEqual(res_perf["under_severe_rate"], 0.0)
        self.assertEqual(res_perf["confusion_matrix"]["P0"]["P0"], 1)

        # Constant single-class agreement should not divide by zero
        res_const = compute_weighted_kappa([("GOLD", "GOLD"), ("GOLD", "GOLD")])
        self.assertEqual(res_const["weighted_kappa"], 1.0)

        # Mixed over-severe / under-severe within +/-1
        res_mix = compute_weighted_kappa([
            ("P1", "P0"),   # over by 1
            ("P2", "P3"),   # under by 1
            ("P0", "P0"),   # exact
            ("GOLD", "P4"), # over by 1
        ])
        self.assertEqual(res_mix["count"], 4)
        self.assertEqual(res_mix["exact_match_rate"], 0.25)
        self.assertEqual(res_mix["within_1_rate"], 1.0)
        self.assertEqual(res_mix["over_severe_rate"], 0.5)
        self.assertEqual(res_mix["under_severe_rate"], 0.25)
        self.assertGreater(res_mix["weighted_kappa"], 0.7)

    def test_evidence_closure(self) -> None:
        # GOLD (0 problems) -> None
        gold_ev = compute_evidence_closure([])
        self.assertIsNone(gold_ev["closure_score"])
        self.assertIsNone(gold_ev["coverage_rate"])

        # 2 problems: first has 2 located evidences, second has 0 evidences
        probs = [
            {
                "severity": "P0",
                "evidence": [{"evidence_id": "e1"}, {"message_index": 3}],
            },
            {
                "severity": "P2",
                "evidence": [],
            },
        ]
        ev = compute_evidence_closure(probs)
        self.assertEqual(ev["problem_count"], 2)
        self.assertEqual(ev["evidence_total"], 2)
        self.assertEqual(ev["evidence_located"], 2)
        self.assertEqual(ev["coverage_rate"], 0.5)
        self.assertEqual(ev["located_rate"], 1.0)
        self.assertEqual(ev["closure_score"], 0.75)

        ev_with_logic = compute_evidence_closure(probs, logic_score=0.5)
        self.assertEqual(ev_with_logic["closure_score"], 0.7)

    def test_problem_matching_and_trial_scoring(self) -> None:
        actual = [
            {
                "severity": "P0",
                "component_family": "finquery",
                "cluster_code": "S3.M2.1",
                "label": "SQL 返回空行未提示",
                "evidence": [{"evidence_id": "e1"}],
            },
            {
                "severity": "P3",
                "component_family": "delivery",
                "label": "格式略冗余",
                "evidence": [],
            },
        ]
        expected = [
            {
                "severity": "P0",
                "component_family": "finquery",
                "cluster_code": "S3.M2.1",
            },
            {
                "severity": "P1",
                "component_family": "web_search",
                "match_keyword": "过期",
            },
        ]
        m = match_problems(actual, expected)
        self.assertEqual(m["tp"], 1)
        self.assertEqual(m["fp"], 1)
        self.assertEqual(m["fn"], 1)

        scored = score_trial(
            actual,
            None,
            {"expected_max_severity": "P0", "expected_problems": expected},
        )
        self.assertEqual(scored["actual_max_severity"], "P0")
        self.assertTrue(scored["sev_exact_match"])
        self.assertEqual(scored["sev_diff"], 0)
        self.assertEqual(scored["tp_count"], 1)
        self.assertEqual(scored["fp_count"], 1)
        self.assertEqual(scored["fn_count"], 1)

    def test_repeatability_krippendorff_jaccard_and_gold_flip(self) -> None:
        trials_by_case = {
            # Perfectly consistent badcase across 3 runs
            "c1": [
                {"actual_max_severity": "P0", "actual_problems": [{"component_family": "finquery", "cluster_code": "S3.M2.1"}]},
                {"actual_max_severity": "P0", "actual_problems": [{"component_family": "finquery", "cluster_code": "S3.M2.1"}]},
                {"actual_max_severity": "P0", "actual_problems": [{"component_family": "finquery", "cluster_code": "S3.M2.1"}]},
            ],
            # Flips between GOLD and P2 across 2 runs
            "c2": [
                {"actual_max_severity": "GOLD", "actual_problems": []},
                {"actual_max_severity": "P2", "actual_problems": [{"component_family": "delivery", "label": "缺日期"}]},
            ],
        }
        rep = compute_repeatability(trials_by_case)
        self.assertEqual(rep["cases_with_repeats"], 2)
        self.assertEqual(rep["repeat_sev_agreement"], 0.75)
        self.assertEqual(rep["repeat_problem_jaccard"], 0.5)
        self.assertEqual(rep["repeat_gold_flip_rate"], 0.5)
        self.assertIsNotNone(rep["repeat_krippendorff_alpha"])
        self.assertLess(rep["repeat_krippendorff_alpha"], 1.0)

    def test_aggregate_run_metrics_and_gate(self) -> None:
        cases_by_key = {
            "bc1": {
                "case_key": "bc1",
                "case_type": "badcase",
                "expected_max_severity": "P0",
                "expected_problems": [{"component_family": "finquery", "cluster_code": "S3.M2.1"}],
            },
            "gc1": {
                "case_key": "gc1",
                "case_type": "goldencase",
                "expected_max_severity": "GOLD",
                "expected_problems": [],
            },
            "gc2": {
                "case_key": "gc2",
                "case_type": "goldencase",
                "expected_max_severity": "GOLD",
                "expected_problems": [],
            },
        }
        raw_trials = [
            {
                "case_key": "bc1",
                "trial_idx": 1,
                "status": "ok",
                "actual_problems": [{"component_family": "finquery", "cluster_code": "S3.M2.1", "severity": "P0", "evidence": [{"evidence_id": "e1"}]}],
            },
            {
                "case_key": "bc1",
                "trial_idx": 2,
                "status": "ok",
                "actual_problems": [{"component_family": "finquery", "cluster_code": "S3.M2.1", "severity": "P0", "evidence": [{"evidence_id": "e1"}]}],
            },
            {
                "case_key": "gc1",
                "trial_idx": 1,
                "status": "ok",
                "actual_problems": [],
            },
            {
                "case_key": "gc2",
                "trial_idx": 1,
                "status": "ok",
                # False positive on goldencase!
                "actual_problems": [{"component_family": "delivery", "severity": "P3", "evidence": [{"evidence_id": "e2"}]}],
            },
        ]
        scored_trials = []
        for rt in raw_trials:
            sc = score_trial(rt["actual_problems"], None, cases_by_key[rt["case_key"]])
            scored_trials.append({**rt, **sc})

        agg = aggregate_run_metrics(scored_trials, cases_by_key)
        self.assertEqual(agg["severity"]["exact_match_rate"], 0.75)
        self.assertEqual(agg["problems"]["tp"], 2)
        self.assertEqual(agg["problems"]["fp"], 1)
        self.assertEqual(agg["problems"]["fn"], 0)
        self.assertEqual(agg["problems"]["golden_fpr"], 0.5)
        self.assertEqual(agg["problems"]["badcase_miss_rate"], 0.0)
        self.assertEqual(agg["evidence"]["evidence_closure_score"], 1.0)
        self.assertEqual(agg["repeatability"]["repeat_sev_agreement"], 1.0)

        passed_ok, checks_ok = evaluate_gate(agg, {"min_sev_exact_match": 0.7, "max_badcase_miss_rate": 0.0})
        self.assertTrue(passed_ok)
        self.assertEqual(len(checks_ok), 2)

        passed_fail, checks_fail = evaluate_gate(agg, {"max_golden_fpr": 0.1})
        self.assertFalse(passed_fail)
        self.assertFalse(checks_fail[0]["passed"])


if __name__ == "__main__":
    unittest.main()
