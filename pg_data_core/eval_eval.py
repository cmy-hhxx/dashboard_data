"""Eval-of-Eval (评测评测) Pure Metric Engine & PG Store (`pg_data_core.eval_eval`).

Quantifies evaluator quality per `evaluator_version`:
1. P0-P4 Severity Agreement (Exact Match, +/-1 Tolerance, Weighted Kappa, 6x6 Matrix)
2. Evidence Closure (Coverage Rate, Coordinate Location Rate, Optional Logic Score)
3. Problem Accuracy (Precision, Recall, F1, Golden FPR, Badcase Miss Rate)
4. Repeatability (Modal Agreement, Ordinal Krippendorff's alpha, Pairwise Jaccard, GOLD Flip Rate)
"""

from __future__ import annotations

import itertools
from collections import Counter
from datetime import date, datetime, timezone
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from .core import DataCore, _strict_int
from .models import clean_str, parse_severity, split_cluster_code, to_float_or_none, to_int_or_none
from .zst_pack import append_frames_batch, compress_record_line, eval_eval_rel_path, pread_json

SEV_LABELS = ("GOLD", "P4", "P3", "P2", "P1", "P0")
SEV_ORDINALS = {"GOLD": 0, "P4": 1, "P3": 2, "P2": 3, "P1": 4, "P0": 5}


def _iso(v: Any) -> Any:
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    return v


def _ser_row(r: dict[str, Any]) -> dict[str, Any]:
    return {k: _iso(v) for k, v in r.items()}


def _norm_sev(val: Any) -> str | None:
    s = str(val or "").strip().upper()
    if s == "GOLD":
        return "GOLD"
    return parse_severity(s)


def _infer_max_severity(problems: list[dict[str, Any]], explicit: Any = None) -> str:
    norm = _norm_sev(explicit)
    if norm is not None:
        return norm
    if not problems:
        return "GOLD"
    best = "P4"
    best_ord = SEV_ORDINALS["P4"]
    for p in problems:
        ps = parse_severity(p.get("severity"))
        if ps and SEV_ORDINALS[ps] > best_ord:
            best_ord = SEV_ORDINALS[ps]
            best = ps
    return best


def _extract_problem_list(trial: dict[str, Any]) -> list[dict[str, Any]]:
    raw = trial.get("actual_problems")
    if isinstance(raw, list):
        return [p for p in raw if isinstance(p, dict)]
    attr = trial.get("attribution_record")
    if isinstance(attr, dict):
        out: list[dict[str, Any]] = []
        for tidx, turn in enumerate(attr.get("turns") or []):
            if not isinstance(turn, dict):
                continue
            for pidx, p in enumerate(turn.get("problem") or []):
                if isinstance(p, dict):
                    out.append({"scope": "turn", "turn_index": tidx, "problem_index": pidx, **p})
        for pidx, p in enumerate(attr.get("session_problem") or []):
            if isinstance(p, dict):
                out.append({"scope": "session", "turn_index": max(0, len(attr.get("turns") or []) - 1), "problem_index": pidx, **p})
        return out
    return []


# ------------------------------------------------------------------ Pure Metric Functions


def compute_weighted_kappa(pairs: list[tuple[str, str]]) -> dict[str, Any]:
    """Compute Exact Match, +/-1 Tolerance, Quadratic Weighted Cohen's Kappa, and 6x6 matrix."""
    matrix: dict[str, dict[str, int]] = {s1: {s2: 0 for s2 in SEV_LABELS} for s1 in SEV_LABELS}
    valid: list[tuple[int, int]] = []
    for exp_raw, act_raw in pairs:
        exp_s = _norm_sev(exp_raw)
        act_s = _norm_sev(act_raw)
        if exp_s is None or act_s is None:
            continue
        matrix[exp_s][act_s] += 1
        valid.append((SEV_ORDINALS[exp_s], SEV_ORDINALS[act_s]))

    n = len(valid)
    if n == 0:
        return {
            "count": 0,
            "exact_match_rate": None,
            "within_1_rate": None,
            "weighted_kappa": None,
            "over_severe_rate": None,
            "under_severe_rate": None,
            "confusion_matrix": matrix,
        }

    exact = sum(1 for e, a in valid if e == a)
    within_1 = sum(1 for e, a in valid if abs(e - a) <= 1)
    over = sum(1 for e, a in valid if a > e)
    under = sum(1 for e, a in valid if a < e)

    k = len(SEV_LABELS)
    exp_counts = [0] * k
    act_counts = [0] * k
    obs = [[0] * k for _ in range(k)]
    for e, a in valid:
        exp_counts[e] += 1
        act_counts[a] += 1
        obs[e][a] += 1

    denom_scale = float((k - 1) ** 2)
    num = 0.0
    den = 0.0
    for i in range(k):
        for j in range(k):
            w = ((i - j) ** 2) / denom_scale
            o_ij = obs[i][j] / n
            e_ij = (exp_counts[i] * act_counts[j]) / (n * n)
            num += w * o_ij
            den += w * e_ij

    kappa = 1.0 if den == 0.0 and num == 0.0 else (0.0 if den == 0.0 else 1.0 - (num / den))
    return {
        "count": n,
        "exact_match_rate": round(exact / n, 4),
        "within_1_rate": round(within_1 / n, 4),
        "weighted_kappa": round(kappa, 4),
        "over_severe_rate": round(over / n, 4),
        "under_severe_rate": round(under / n, 4),
        "confusion_matrix": matrix,
    }


def compute_evidence_closure(
    problems: list[dict[str, Any]],
    *,
    logic_score: float | None = None,
) -> dict[str, Any]:
    """Compute evidence coverage, coordinate location rate, and composite closure score."""
    p_cnt = len(problems)
    if p_cnt == 0:
        return {
            "problem_count": 0,
            "evidence_total": 0,
            "evidence_located": 0,
            "coverage_rate": None,
            "located_rate": None,
            "logic_score": logic_score,
            "closure_score": None,
        }

    with_ev = 0
    ev_total = 0
    ev_located = 0
    for p in problems:
        ev = p.get("evidence")
        if isinstance(ev, list):
            cnt = len(ev)
            loc = sum(
                1
                for e in ev
                if isinstance(e, dict) and (e.get("evidence_id") is not None or e.get("message_index") is not None)
            )
        else:
            cnt = int(p.get("evidence_count") or 0)
            loc = int(p.get("located_count") or 0)
        if cnt > 0:
            with_ev += 1
        ev_total += cnt
        ev_located += min(cnt, loc) if cnt > 0 else 0

    cov_rate = with_ev / p_cnt
    loc_rate = (ev_located / ev_total) if ev_total > 0 else 0.0
    if logic_score is not None:
        lscore = max(0.0, min(1.0, float(logic_score)))
        closure = 0.4 * cov_rate + 0.4 * loc_rate + 0.2 * lscore
    else:
        lscore = None
        closure = 0.5 * cov_rate + 0.5 * loc_rate

    return {
        "problem_count": p_cnt,
        "evidence_total": ev_total,
        "evidence_located": ev_located,
        "coverage_rate": round(cov_rate, 4),
        "located_rate": round(loc_rate, 4),
        "logic_score": round(lscore, 4) if lscore is not None else None,
        "closure_score": round(closure, 4),
    }


def _problem_match_score(act: dict[str, Any], exp: dict[str, Any]) -> int:
    acode = str(act.get("cluster_code") or act.get("cluster_path") or "").strip()
    ecode = str(exp.get("cluster_code") or exp.get("cluster_path") or "").strip()
    if acode and ecode:
        if acode == ecode:
            return 4
        al1, al2, al3, _ = split_cluster_code(acode)
        el1, el2, el3, _ = split_cluster_code(ecode)
        if al3 and el3 and al3 == el3:
            return 3
        if al2 and el2 and al2 == el2:
            return 2

    afam = str(act.get("component_family") or act.get("component") or "").strip().lower()
    efam = str(exp.get("component_family") or exp.get("component") or "").strip().lower()
    albl = str(act.get("label") or "").strip().lower()
    elbl = str(exp.get("label") or "").strip().lower()
    kw = str(exp.get("match_keyword") or "").strip().lower()

    if kw and (kw in albl or kw in str(act.get("reason") or "").lower()):
        return 3 if (not efam or afam == efam) else 2
    if afam and efam and afam == efam:
        if albl and elbl and (albl in elbl or elbl in albl):
            return 3
        return 2
    if albl and elbl and (albl in elbl or elbl in albl):
        return 1
    return 0


def match_problems(
    actual_problems: list[dict[str, Any]],
    expected_problems: list[dict[str, Any]],
) -> dict[str, Any]:
    """Greedy maximum-score 1-to-1 matching between actual and expected problems."""
    pairs: list[tuple[int, int, int]] = []
    for ai, act in enumerate(actual_problems):
        for ei, exp in enumerate(expected_problems):
            sc = _problem_match_score(act, exp)
            if sc > 0:
                pairs.append((sc, ai, ei))
    pairs.sort(key=lambda x: (-x[0], x[1], x[2]))

    used_a: set[int] = set()
    used_e: set[int] = set()
    matched: list[dict[str, Any]] = []
    for sc, ai, ei in pairs:
        if ai in used_a or ei in used_e:
            continue
        used_a.add(ai)
        used_e.add(ei)
        matched.append({"actual_idx": ai, "expected_idx": ei, "score": sc})

    tp = len(matched)
    fp = len(actual_problems) - tp
    fn = len(expected_problems) - tp
    return {
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "matched_pairs": matched,
        "unmatched_actual": [i for i in range(len(actual_problems)) if i not in used_a],
        "unmatched_expected": [i for i in range(len(expected_problems)) if i not in used_e],
    }


def score_trial(
    actual_problems: list[dict[str, Any]],
    actual_max_severity: Any,
    expected_case: dict[str, Any] | None,
    *,
    logic_score: float | None = None,
) -> dict[str, Any]:
    """Score one trial against optional regression case ground truth."""
    act_sev = _infer_max_severity(actual_problems, actual_max_severity)
    ev = compute_evidence_closure(actual_problems, logic_score=logic_score)

    exp_sev = _norm_sev(expected_case.get("expected_max_severity")) if expected_case else None
    exp_probs_raw = expected_case.get("expected_problems") if expected_case else None
    exp_probs = [p for p in exp_probs_raw if isinstance(p, dict)] if isinstance(exp_probs_raw, list) else None

    sev_exact = (act_sev == exp_sev) if exp_sev is not None else None
    sev_diff = (SEV_ORDINALS[act_sev] - SEV_ORDINALS[exp_sev]) if exp_sev is not None else None

    if exp_probs is not None and (len(exp_probs) > 0 or exp_sev == "GOLD"):
        m = match_problems(actual_problems, exp_probs)
        tp, fp, fn = m["tp"], m["fp"], m["fn"]
        exp_cnt = len(exp_probs)
        diag: dict[str, Any] = {
            "matched_pairs": m["matched_pairs"],
            "unmatched_actual": m["unmatched_actual"],
            "unmatched_expected": m["unmatched_expected"],
        }
    elif exp_sev is not None and exp_sev != "GOLD":
        # Ground truth only annotated severity without problem list: treat detection (>=1 problem) as TP=1
        tp = 1 if len(actual_problems) > 0 else 0
        fp = 0
        fn = 0 if len(actual_problems) > 0 else 1
        exp_cnt = None
        diag = {"severity_only_ground_truth": True}
    else:
        tp = fp = fn = 0
        exp_cnt = None
        diag = {}

    return {
        "actual_max_severity": act_sev,
        "expected_max_severity": exp_sev,
        "sev_exact_match": sev_exact,
        "sev_diff": sev_diff,
        "actual_problem_count": len(actual_problems),
        "expected_problem_count": exp_cnt,
        "tp_count": tp,
        "fp_count": fp,
        "fn_count": fn,
        "evidence_total": ev["evidence_total"],
        "evidence_located": ev["evidence_located"],
        "evidence_coverage_rate": ev["coverage_rate"],
        "evidence_located_rate": ev["located_rate"],
        "evidence_closure_score": ev["closure_score"],
        "diagnostics": diag,
    }


def compute_repeatability(trials_by_case: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """Compute K-trial repeatability: modal severity agreement, Krippendorff's alpha, Jaccard, GOLD flip rate."""
    multi_cases = {ck: ts for ck, ts in trials_by_case.items() if len(ts) >= 2}
    if not multi_cases:
        return {
            "cases_with_repeats": 0,
            "repeat_sev_agreement": None,
            "repeat_krippendorff_alpha": None,
            "repeat_problem_jaccard": None,
            "repeat_gold_flip_rate": None,
        }

    modal_agreements: list[float] = []
    jaccards: list[float] = []
    gold_flips = 0

    all_ratings: list[int] = []
    do_num = 0.0
    total_n = 0

    for ts in multi_cases.values():
        sevs = [_norm_sev(t.get("actual_max_severity")) or "GOLD" for t in ts]
        counts = Counter(sevs)
        modal_agreements.append(max(counts.values()) / len(sevs))
        has_gold = any(s == "GOLD" for s in sevs)
        has_non_gold = any(s != "GOLD" for s in sevs)
        if has_gold and has_non_gold:
            gold_flips += 1

        ords = [SEV_ORDINALS[s] for s in sevs]
        k_c = len(ords)
        all_ratings.extend(ords)
        total_n += k_c
        pair_sq = sum((ords[i] - ords[j]) ** 2 for i in range(k_c) for j in range(i + 1, k_c))
        do_num += (2.0 * pair_sq) / (k_c - 1)

        sets: list[set[tuple[str, str]]] = []
        for t in ts:
            pset: set[tuple[str, str]] = set()
            for p in t.get("actual_problems") or []:
                if not isinstance(p, dict):
                    continue
                fam = str(p.get("component_family") or p.get("component") or "").strip().lower()
                key = str(p.get("cluster_code") or p.get("label") or "").strip().lower()
                pset.add((fam, key))
            sets.append(pset)
        pair_j: list[float] = []
        for s1, s2 in itertools.combinations(sets, 2):
            if not s1 and not s2:
                pair_j.append(1.0)
            else:
                pair_j.append(len(s1 & s2) / max(1, len(s1 | s2)))
        if pair_j:
            jaccards.append(sum(pair_j) / len(pair_j))

    d_o = do_num / total_n if total_n > 0 else 0.0
    if total_n <= 1:
        alpha = 1.0
    else:
        n_r = len(all_ratings)
        sum_r = sum(all_ratings)
        sum_sq = sum(x * x for x in all_ratings)
        # Sum over all i != j of (x_i - x_j)^2 = 2 * (n * sum_sq - sum_r^2)
        de_num = 2.0 * (n_r * sum_sq - sum_r * sum_r)
        d_e = de_num / (n_r * (n_r - 1))
        alpha = 1.0 if (d_e == 0.0 and d_o == 0.0) else (0.0 if d_e == 0.0 else 1.0 - (d_o / d_e))

    return {
        "cases_with_repeats": len(multi_cases),
        "repeat_sev_agreement": round(sum(modal_agreements) / len(modal_agreements), 4),
        "repeat_krippendorff_alpha": round(alpha, 4),
        "repeat_problem_jaccard": round(sum(jaccards) / len(jaccards), 4) if jaccards else None,
        "repeat_gold_flip_rate": round(gold_flips / len(multi_cases), 4),
    }


def aggregate_run_metrics(
    trials: list[dict[str, Any]],
    cases_by_key: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Aggregate all 4 Eval-of-Eval metric families across all `ok` trials in a run."""
    ok_trials = [t for t in trials if t.get("status", "ok") == "ok"]
    sev_pairs: list[tuple[str, str]] = []
    tp = fp = fn = 0
    ev_total = ev_loc = 0
    closure_scores: list[float] = []
    cov_rates: list[float] = []
    golden_total = golden_fp_cases = 0
    badcase_total = badcase_missed = 0
    by_expected_sev: dict[str, dict[str, int]] = {s: {"total": 0, "exact": 0, "within_1": 0} for s in SEV_LABELS}
    trials_by_case: dict[str, list[dict[str, Any]]] = {}

    for t in ok_trials:
        ck = str(t.get("case_key") or "")
        trials_by_case.setdefault(ck, []).append(t)

        act_sev = _norm_sev(t.get("actual_max_severity"))
        exp_sev = _norm_sev(t.get("expected_max_severity"))
        if exp_sev and act_sev:
            sev_pairs.append((exp_sev, act_sev))
            by_expected_sev[exp_sev]["total"] += 1
            if exp_sev == act_sev:
                by_expected_sev[exp_sev]["exact"] += 1
            if abs(SEV_ORDINALS[exp_sev] - SEV_ORDINALS[act_sev]) <= 1:
                by_expected_sev[exp_sev]["within_1"] += 1

        tp += int(t.get("tp_count") or 0)
        fp += int(t.get("fp_count") or 0)
        fn += int(t.get("fn_count") or 0)

        ev_total += int(t.get("evidence_total") or 0)
        ev_loc += int(t.get("evidence_located") or 0)
        if t.get("evidence_closure_score") is not None:
            closure_scores.append(float(t["evidence_closure_score"]))
        if t.get("evidence_coverage_rate") is not None:
            cov_rates.append(float(t["evidence_coverage_rate"]))

        case_obj = cases_by_key.get(ck)
        ctype = (case_obj or {}).get("case_type")
        if ctype == "goldencase" or exp_sev == "GOLD":
            golden_total += 1
            if int(t.get("actual_problem_count") or 0) > 0 or (act_sev is not None and act_sev != "GOLD"):
                golden_fp_cases += 1
        elif ctype == "badcase" or (exp_sev is not None and exp_sev != "GOLD"):
            badcase_total += 1
            if int(t.get("actual_problem_count") or 0) == 0 or act_sev == "GOLD":
                badcase_missed += 1

    sev_stats = compute_weighted_kappa(sev_pairs)
    rep_stats = compute_repeatability(trials_by_case)

    prec = (tp / (tp + fp)) if (tp + fp) > 0 else (1.0 if ok_trials and tp == 0 and fn == 0 and any(t.get("expected_max_severity") for t in ok_trials) else None)
    rec = (tp / (tp + fn)) if (tp + fn) > 0 else None
    f1 = (2 * prec * rec / (prec + rec)) if (prec is not None and rec is not None and (prec + rec) > 0) else (0.0 if prec is not None and rec is not None else None)

    ev_loc_rate = round(ev_loc / ev_total, 4) if ev_total > 0 else None
    ev_cov_rate = round(sum(cov_rates) / len(cov_rates), 4) if cov_rates else None
    ev_closure = round(sum(closure_scores) / len(closure_scores), 4) if closure_scores else None
    golden_fpr = round(golden_fp_cases / golden_total, 4) if golden_total > 0 else None
    badcase_miss = round(badcase_missed / badcase_total, 4) if badcase_total > 0 else None

    return {
        "total_trials": len(trials),
        "ok_trials": len(ok_trials),
        "severity": sev_stats,
        "by_expected_severity": by_expected_sev,
        "evidence": {
            "evidence_total": ev_total,
            "evidence_located": ev_loc,
            "evidence_coverage_rate": ev_cov_rate,
            "evidence_located_rate": ev_loc_rate,
            "evidence_closure_score": ev_closure,
        },
        "problems": {
            "tp": tp,
            "fp": fp,
            "fn": fn,
            "problem_precision": round(prec, 4) if prec is not None else None,
            "problem_recall": round(rec, 4) if rec is not None else None,
            "problem_f1": round(f1, 4) if f1 is not None else None,
            "golden_total": golden_total,
            "golden_fp_cases": golden_fp_cases,
            "golden_fpr": golden_fpr,
            "badcase_total": badcase_total,
            "badcase_missed": badcase_missed,
            "badcase_miss_rate": badcase_miss,
        },
        "repeatability": rep_stats,
    }


def evaluate_gate(metrics: dict[str, Any], gate_config: dict[str, Any] | None) -> tuple[bool, list[dict[str, Any]]]:
    """Evaluate configurable release gate thresholds against run metrics."""
    cfg = gate_config if isinstance(gate_config, dict) else {}
    if not cfg:
        return True, []

    sev = metrics.get("severity") or {}
    ev = metrics.get("evidence") or {}
    probs = metrics.get("problems") or {}
    rep = metrics.get("repeatability") or {}

    flat = {
        "sev_exact_match": sev.get("exact_match_rate"),
        "sev_within_1": sev.get("within_1_rate"),
        "sev_kappa": sev.get("weighted_kappa"),
        "evidence_closure": ev.get("evidence_closure_score"),
        "evidence_coverage": ev.get("evidence_coverage_rate"),
        "evidence_located": ev.get("evidence_located_rate"),
        "problem_precision": probs.get("problem_precision"),
        "problem_recall": probs.get("problem_recall"),
        "problem_f1": probs.get("problem_f1"),
        "golden_fpr": probs.get("golden_fpr"),
        "badcase_miss_rate": probs.get("badcase_miss_rate"),
        "repeat_sev_agreement": rep.get("repeat_sev_agreement"),
        "repeat_kappa": rep.get("repeat_krippendorff_alpha"),
        "repeat_jaccard": rep.get("repeat_problem_jaccard"),
        "repeat_gold_flip_rate": rep.get("repeat_gold_flip_rate"),
    }

    checks: list[dict[str, Any]] = []
    all_passed = True
    for raw_key, raw_thresh in sorted(cfg.items()):
        if raw_thresh is None:
            continue
        thresh = float(raw_thresh)
        if raw_key.startswith("min_"):
            metric_name = raw_key[4:]
            op = ">="
        elif raw_key.startswith("max_"):
            metric_name = raw_key[4:]
            op = "<="
        else:
            continue
        val = flat.get(metric_name)
        if val is None:
            passed = False
        elif op == ">=":
            passed = float(val) >= thresh
        else:
            passed = float(val) <= thresh
        if not passed:
            all_passed = False
        checks.append(
            {
                "rule": raw_key,
                "metric": metric_name,
                "op": op,
                "threshold": thresh,
                "actual": val,
                "passed": passed,
            }
        )
    return all_passed, checks


# ------------------------------------------------------------------ PG Store


class EvalEvalStore:
    """PG 16 + Multi-Frame Zstd store for evaluator versions, regression sets, runs, and comparisons."""

    def __init__(self, dc: DataCore):
        self.dc = dc

    def register_version(
        self,
        *,
        evaluator_version: str,
        git_commit: str | None = None,
        judge_model: str | None = None,
        thinking: str | None = None,
        prompt_hash: str | None = None,
        prompt_summary: str | None = None,
        rubric_version: str | None = None,
        status: str = "draft",
        is_current: bool = False,
        created_by: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ver = clean_str(evaluator_version)
        if not ver:
            raise ValueError("evaluator_version is required")
        st = str(status or "draft").strip()
        if st not in ("draft", "testing", "active", "deprecated"):
            raise ValueError(f"Unsupported evaluator status={st!r}")

        with self.dc.db.transaction() as conn:
            if is_current:
                conn.execute("UPDATE public.evaluator_versions SET is_current = FALSE WHERE is_current")
            row = conn.execute(
                """
                INSERT INTO public.evaluator_versions(
                    evaluator_version, git_commit, judge_model, thinking, prompt_hash,
                    prompt_summary, rubric_version, status, is_current, created_by, extra
                )
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (evaluator_version) DO UPDATE SET
                    git_commit = COALESCE(EXCLUDED.git_commit, public.evaluator_versions.git_commit),
                    judge_model = COALESCE(EXCLUDED.judge_model, public.evaluator_versions.judge_model),
                    thinking = COALESCE(EXCLUDED.thinking, public.evaluator_versions.thinking),
                    prompt_hash = COALESCE(EXCLUDED.prompt_hash, public.evaluator_versions.prompt_hash),
                    prompt_summary = COALESCE(EXCLUDED.prompt_summary, public.evaluator_versions.prompt_summary),
                    rubric_version = COALESCE(EXCLUDED.rubric_version, public.evaluator_versions.rubric_version),
                    status = EXCLUDED.status,
                    is_current = EXCLUDED.is_current,
                    created_by = COALESCE(EXCLUDED.created_by, public.evaluator_versions.created_by),
                    extra = public.evaluator_versions.extra || EXCLUDED.extra,
                    updated_at = now()
                RETURNING *
                """,
                (
                    ver,
                    clean_str(git_commit),
                    clean_str(judge_model),
                    clean_str(thinking),
                    clean_str(prompt_hash),
                    clean_str(prompt_summary),
                    clean_str(rubric_version),
                    st,
                    bool(is_current),
                    clean_str(created_by),
                    Jsonb(extra or {}),
                ),
            ).fetchone()
        return _ser_row(dict(row))

    def list_versions(self, *, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        lim = max(1, min(_strict_int(limit, "limit"), 500))
        clauses = ["TRUE"]
        params: list[Any] = []
        if status:
            clauses.append("status = %s")
            params.append(str(status).strip())
        params.append(lim)
        with self.dc.db.connection() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM public.evaluator_versions
                WHERE {' AND '.join(clauses)}
                ORDER BY is_current DESC, created_at DESC
                LIMIT %s
                """,
                params,
            ).fetchall()
        return [_ser_row(dict(r)) for r in rows]

    def upsert_regression_set(
        self,
        *,
        set_key: str,
        name: str,
        description: str | None = None,
        version: str = "v1",
        is_active: bool = True,
        gate_config: dict[str, Any] | None = None,
        created_by: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        skey = clean_str(set_key)
        nm = clean_str(name)
        if not skey or not nm:
            raise ValueError("set_key and name are required")
        with self.dc.db.transaction() as conn:
            row = conn.execute(
                """
                INSERT INTO public.eval_regression_sets(
                    set_key, product, name, description, version, is_active, gate_config, created_by, extra
                )
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (set_key) DO UPDATE SET
                    name = EXCLUDED.name,
                    description = COALESCE(EXCLUDED.description, public.eval_regression_sets.description),
                    version = EXCLUDED.version,
                    is_active = EXCLUDED.is_active,
                    gate_config = EXCLUDED.gate_config,
                    extra = public.eval_regression_sets.extra || EXCLUDED.extra,
                    updated_at = now()
                RETURNING *
                """,
                (
                    skey,
                    self.dc.cfg.product,
                    nm,
                    clean_str(description),
                    clean_str(version) or "v1",
                    bool(is_active),
                    Jsonb(gate_config or {}),
                    clean_str(created_by),
                    Jsonb(extra or {}),
                ),
            ).fetchone()
        return _ser_row(dict(row))

    def list_regression_sets(self, *, active_only: bool = False) -> list[dict[str, Any]]:
        where = "product = %s AND is_active = TRUE" if active_only else "product = %s"
        with self.dc.db.connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM public.eval_regression_sets WHERE {where} ORDER BY set_id DESC",
                (self.dc.cfg.product,),
            ).fetchall()
        return [_ser_row(dict(r)) for r in rows]

    def upsert_regression_cases(self, set_key: str, cases: list[dict[str, Any]]) -> dict[str, Any]:
        if not isinstance(cases, list) or not cases:
            raise ValueError("cases must be a non-empty list")
        if len(cases) > 500:
            raise ValueError("cases length exceeds max 500")

        skey = str(set_key).strip()
        rel_path = eval_eval_rel_path("regression_case", skey, 0)
        blob_items: list[tuple[int, bytes, int]] = []
        validated: list[dict[str, Any]] = []

        for idx, raw in enumerate(cases):
            if not isinstance(raw, dict):
                raise ValueError("each regression case must be an object")
            ckey = clean_str(raw.get("case_key"))
            if not ckey:
                raise ValueError("each regression case requires case_key")
            ctype = str(raw.get("case_type") or "").strip()
            if ctype not in ("badcase", "goldencase", "edge_case"):
                raise ValueError(f"Unsupported case_type={ctype!r}")
            exp_sev = _norm_sev(raw.get("expected_max_severity"))
            if exp_sev is None:
                raise ValueError(f"Invalid expected_max_severity={raw.get('expected_max_severity')!r}")
            rstat = str(raw.get("review_status") or "verified").strip()
            if rstat not in ("draft", "verified", "disputed", "retired"):
                raise ValueError(f"Unsupported review_status={rstat!r}")
            exp_probs = raw.get("expected_problems") if isinstance(raw.get("expected_problems"), list) else []
            payload = raw.get("payload") if isinstance(raw.get("payload"), dict) else None
            if payload is not None:
                fr, rlen = compress_record_line(payload, level=self.dc.cfg.zstd_level)
                blob_items.append((idx, fr, rlen))
            validated.append(
                {
                    "case_key": ckey,
                    "case_type": ctype,
                    "model": clean_str(raw.get("model")),
                    "source_input_id": to_int_or_none(raw.get("source_input_id")),
                    "source_trace_id": clean_str(raw.get("source_trace_id")),
                    "question_text": clean_str(raw.get("question_text") or raw.get("question")),
                    "expected_max_severity": exp_sev,
                    "expected_problems": exp_probs,
                    "severity_tolerance": int(raw.get("severity_tolerance") or 0),
                    "reviewer": clean_str(raw.get("reviewer")),
                    "review_status": rstat,
                    "review_notes": clean_str(raw.get("review_notes")),
                    "tags": [str(t) for t in (raw.get("tags") or []) if t],
                    "is_active": bool(raw.get("is_active", True)),
                    "extra": raw.get("extra") if isinstance(raw.get("extra"), dict) else {},
                }
            )

        with self.dc._local_lock, self.dc.db.transaction() as conn:
            srow = conn.execute(
                "SELECT set_id FROM public.eval_regression_sets WHERE set_key = %s",
                (skey,),
            ).fetchone()
            if not srow:
                raise KeyError(f"eval_regression_sets.set_key={set_key!r} not found")
            set_id = int(srow["set_id"])

            file_id = None
            ptrs_by_idx: dict[int, tuple[int, int]] = {}
            if blob_items:
                pf = conn.execute(
                    """
                    INSERT INTO public.pack_files(domain, kind, rel_path, status)
                    VALUES ('eval_eval', 'regression_case', %s, 'active')
                    ON CONFLICT (rel_path) DO UPDATE SET updated_at = now()
                    RETURNING file_id
                    """,
                    (rel_path,),
                ).fetchone()
                file_id = int(pf["file_id"])
                ptrs = append_frames_batch(self.dc.cfg.data_root / rel_path, [b[1] for b in blob_items], fsync=True)
                for (orig_idx, _, _), ptr in zip(blob_items, ptrs):
                    ptrs_by_idx[orig_idx] = ptr
                last_off, last_ln = ptrs[-1]
                conn.execute(
                    """
                    UPDATE public.pack_files
                    SET committed_bytes = GREATEST(committed_bytes, %s),
                        uncompressed_bytes = uncompressed_bytes + %s,
                        record_count = record_count + %s,
                        updated_at = now()
                    WHERE file_id = %s
                    """,
                    (last_off + last_ln, sum(b[2] for b in blob_items), len(blob_items), file_id),
                )

            case_ids: list[int] = []
            for idx, v in enumerate(validated):
                ptr = ptrs_by_idx.get(idx)
                crow = conn.execute(
                    """
                    INSERT INTO public.eval_regression_cases(
                        set_id, case_key, case_type, model, source_input_id, source_trace_id,
                        question_text, payload_file_id, payload_offset, payload_len,
                        expected_max_severity, expected_problems, severity_tolerance,
                        reviewer, review_status, review_notes, tags, is_active, extra
                    )
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (set_id, case_key) DO UPDATE SET
                        case_type = EXCLUDED.case_type,
                        model = COALESCE(EXCLUDED.model, public.eval_regression_cases.model),
                        source_input_id = COALESCE(EXCLUDED.source_input_id, public.eval_regression_cases.source_input_id),
                        source_trace_id = COALESCE(EXCLUDED.source_trace_id, public.eval_regression_cases.source_trace_id),
                        question_text = COALESCE(EXCLUDED.question_text, public.eval_regression_cases.question_text),
                        payload_file_id = COALESCE(EXCLUDED.payload_file_id, public.eval_regression_cases.payload_file_id),
                        payload_offset = COALESCE(EXCLUDED.payload_offset, public.eval_regression_cases.payload_offset),
                        payload_len = COALESCE(EXCLUDED.payload_len, public.eval_regression_cases.payload_len),
                        expected_max_severity = EXCLUDED.expected_max_severity,
                        expected_problems = EXCLUDED.expected_problems,
                        severity_tolerance = EXCLUDED.severity_tolerance,
                        reviewer = COALESCE(EXCLUDED.reviewer, public.eval_regression_cases.reviewer),
                        review_status = EXCLUDED.review_status,
                        review_notes = COALESCE(EXCLUDED.review_notes, public.eval_regression_cases.review_notes),
                        tags = EXCLUDED.tags,
                        is_active = EXCLUDED.is_active,
                        extra = public.eval_regression_cases.extra || EXCLUDED.extra,
                        updated_at = now()
                    RETURNING case_id
                    """,
                    (
                        set_id,
                        v["case_key"],
                        v["case_type"],
                        v["model"],
                        v["source_input_id"],
                        v["source_trace_id"],
                        v["question_text"],
                        file_id if ptr else None,
                        ptr[0] if ptr else None,
                        ptr[1] if ptr else None,
                        v["expected_max_severity"],
                        Jsonb(v["expected_problems"]),
                        v["severity_tolerance"],
                        v["reviewer"],
                        v["review_status"],
                        v["review_notes"],
                        v["tags"],
                        v["is_active"],
                        Jsonb(v["extra"]),
                    ),
                ).fetchone()
                case_ids.append(int(crow["case_id"]))

            cnt_row = conn.execute(
                "SELECT COUNT(*)::INT AS cnt FROM public.eval_regression_cases WHERE set_id = %s AND is_active = TRUE",
                (set_id,),
            ).fetchone()
            conn.execute(
                "UPDATE public.eval_regression_sets SET case_count = %s, updated_at = now() WHERE set_id = %s",
                (int(cnt_row["cnt"]), set_id),
            )
        return {"set_key": skey, "set_id": set_id, "upserted": len(case_ids), "case_ids": case_ids}

    def list_regression_cases(
        self,
        set_key: str,
        *,
        case_type: str | None = None,
        review_status: str | None = None,
        include_payload: bool = False,
        limit: int = 500,
        offset: int = 0,
    ) -> dict[str, Any]:
        lim = max(1, min(_strict_int(limit, "limit"), 2000))
        off = max(0, _strict_int(offset, "offset"))
        with self.dc.db.connection() as conn:
            srow = conn.execute("SELECT * FROM public.eval_regression_sets WHERE set_key = %s", (str(set_key).strip(),)).fetchone()
            if not srow:
                raise KeyError(f"eval_regression_sets.set_key={set_key!r} not found")
            set_id = int(srow["set_id"])

            clauses = ["c.set_id = %s", "c.is_active = TRUE"]
            params: list[Any] = [set_id]
            if case_type:
                clauses.append("c.case_type = %s")
                params.append(str(case_type).strip())
            if review_status:
                clauses.append("c.review_status = %s")
                params.append(str(review_status).strip())

            rows = conn.execute(
                f"""
                SELECT c.*,
                       pf_c.rel_path AS case_rel_path,
                       pf_i.rel_path AS src_in_path, i.input_offset AS src_in_off, i.input_len AS src_in_len
                FROM public.eval_regression_cases c
                LEFT JOIN public.pack_files pf_c ON pf_c.file_id = c.payload_file_id
                LEFT JOIN public.eval_inputs i ON i.input_id = c.source_input_id AND NOT i.is_deleted
                LEFT JOIN public.pack_files pf_i ON pf_i.file_id = i.input_file_id
                WHERE {' AND '.join(clauses)}
                ORDER BY c.case_id ASC
                LIMIT %s OFFSET %s
                """,
                [*params, lim, off],
            ).fetchall()

        items: list[dict[str, Any]] = []
        for r in rows:
            item = _ser_row(dict(r))
            c_rel = item.pop("case_rel_path", None)
            s_rel = item.pop("src_in_path", None)
            s_off = item.pop("src_in_off", None)
            s_len = item.pop("src_in_len", None)
            if include_payload:
                if c_rel and item.get("payload_len"):
                    try:
                        item["payload"] = pread_json(
                            self.dc.cfg.data_root / c_rel, int(item["payload_offset"] or 0), int(item["payload_len"])
                        )
                    except Exception:  # noqa: BLE001
                        item["payload"] = None
                elif s_rel and s_len:
                    try:
                        item["payload"] = pread_json(self.dc.cfg.data_root / s_rel, int(s_off or 0), int(s_len))
                    except Exception:  # noqa: BLE001
                        item["payload"] = None
                else:
                    item["payload"] = None
            items.append(item)
        return {"set": _ser_row(dict(srow)), "limit": lim, "offset": off, "items": items}

    def create_run(
        self,
        *,
        run_key: str,
        evaluator_version: str,
        run_kind: str = "regression",
        set_key: str | None = None,
        judge_model: str | None = None,
        thinking: str | None = None,
        repeat_k: int = 1,
        total_cases: int | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        rkey = clean_str(run_key)
        ever = clean_str(evaluator_version)
        if not rkey or not ever:
            raise ValueError("run_key and evaluator_version are required")
        rkind = str(run_kind or "regression").strip()
        if rkind not in ("regression", "repeatability", "audit"):
            raise ValueError(f"Unsupported run_kind={run_kind!r}")
        rk = max(1, _strict_int(repeat_k, "repeat_k"))

        with self.dc.db.transaction() as conn:
            vrow = conn.execute(
                "SELECT evaluator_version FROM public.evaluator_versions WHERE evaluator_version = %s",
                (ever,),
            ).fetchone()
            if not vrow:
                conn.execute(
                    """
                    INSERT INTO public.evaluator_versions(evaluator_version, judge_model, thinking, status)
                    VALUES (%s, %s, %s, 'testing')
                    ON CONFLICT (evaluator_version) DO NOTHING
                    """,
                    (ever, clean_str(judge_model), clean_str(thinking)),
                )

            set_id = None
            case_cnt = 0
            if set_key:
                srow = conn.execute(
                    "SELECT set_id, case_count FROM public.eval_regression_sets WHERE set_key = %s",
                    (str(set_key).strip(),),
                ).fetchone()
                if not srow:
                    raise KeyError(f"eval_regression_sets.set_key={set_key!r} not found")
                set_id = int(srow["set_id"])
                case_cnt = int(srow["case_count"] or 0)

            tot_cases = _strict_int(total_cases, "total_cases") if total_cases is not None else case_cnt
            row = conn.execute(
                """
                INSERT INTO public.eval_eval_runs(
                    run_key, evaluator_version, set_id, run_kind, judge_model, thinking,
                    repeat_k, status, total_cases, extra
                )
                VALUES (%s,%s,%s,%s,%s,%s,%s,'running',%s,%s)
                ON CONFLICT (run_key) DO UPDATE SET
                    judge_model = COALESCE(EXCLUDED.judge_model, public.eval_eval_runs.judge_model),
                    thinking = COALESCE(EXCLUDED.thinking, public.eval_eval_runs.thinking),
                    repeat_k = EXCLUDED.repeat_k,
                    total_cases = CASE WHEN EXCLUDED.total_cases > 0 THEN EXCLUDED.total_cases ELSE public.eval_eval_runs.total_cases END,
                    extra = public.eval_eval_runs.extra || EXCLUDED.extra,
                    updated_at = now()
                RETURNING *
                """,
                (rkey, ever, set_id, rkind, clean_str(judge_model), clean_str(thinking), rk, tot_cases, Jsonb(extra or {})),
            ).fetchone()
        return _ser_row(dict(row))

    def commit_trials(
        self,
        run_id: int,
        trials: list[dict[str, Any]],
        *,
        finalize: bool = False,
        gate_config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Commit trial results, score against ground truth, and recompute run metrics & gate."""
        rid = _strict_int(run_id, "run_id")
        if not isinstance(trials, list):
            raise ValueError("trials must be a list")
        if len(trials) > 500:
            raise ValueError("trials length exceeds max 500")

        with self.dc._local_lock, self.dc.db.transaction() as conn:
            rrow = conn.execute("SELECT * FROM public.eval_eval_runs WHERE run_id = %s FOR UPDATE", (rid,)).fetchone()
            if not rrow:
                raise KeyError(f"eval_eval_runs.run_id={rid} not found")

            cases_by_key: dict[str, dict[str, Any]] = {}
            set_gate: dict[str, Any] = {}
            if rrow["set_id"] is not None:
                srow = conn.execute(
                    "SELECT gate_config FROM public.eval_regression_sets WHERE set_id = %s",
                    (rrow["set_id"],),
                ).fetchone()
                if srow and isinstance(srow["gate_config"], dict):
                    set_gate = srow["gate_config"]
                for cr in conn.execute(
                    "SELECT * FROM public.eval_regression_cases WHERE set_id = %s",
                    (rrow["set_id"],),
                ).fetchall():
                    cases_by_key[str(cr["case_key"])] = dict(cr)

            eff_gate = gate_config if isinstance(gate_config, dict) and gate_config else set_gate

            # Optional Blob-First write of full attribution_record per trial
            blob_items: list[tuple[int, bytes, int]] = []
            for idx, tr in enumerate(trials):
                if isinstance(tr, dict) and isinstance(tr.get("attribution_record"), dict):
                    fr, rlen = compress_record_line(tr["attribution_record"], level=self.dc.cfg.zstd_level)
                    blob_items.append((idx, fr, rlen))

            file_id = None
            ptrs_by_idx: dict[int, tuple[int, int]] = {}
            if blob_items:
                rel_path = eval_eval_rel_path("eval_trial", str(rrow["run_key"]), 0)
                pf = conn.execute(
                    """
                    INSERT INTO public.pack_files(domain, kind, rel_path, status)
                    VALUES ('eval_eval', 'eval_trial', %s, 'active')
                    ON CONFLICT (rel_path) DO UPDATE SET updated_at = now()
                    RETURNING file_id
                    """,
                    (rel_path,),
                ).fetchone()
                file_id = int(pf["file_id"])
                ptrs = append_frames_batch(self.dc.cfg.data_root / rel_path, [b[1] for b in blob_items], fsync=True)
                for (orig_idx, _, _), ptr in zip(blob_items, ptrs):
                    ptrs_by_idx[orig_idx] = ptr
                last_off, last_ln = ptrs[-1]
                conn.execute(
                    """
                    UPDATE public.pack_files
                    SET committed_bytes = GREATEST(committed_bytes, %s),
                        uncompressed_bytes = uncompressed_bytes + %s,
                        record_count = record_count + %s,
                        updated_at = now()
                    WHERE file_id = %s
                    """,
                    (last_off + last_ln, sum(b[2] for b in blob_items), len(blob_items), file_id),
                )

            trial_ids: list[int] = []
            for idx, tr in enumerate(trials):
                if not isinstance(tr, dict):
                    raise ValueError("each trial must be a JSON object")
                ckey = clean_str(tr.get("case_key"))
                if not ckey:
                    raise ValueError("each trial requires case_key")
                t_idx = max(1, int(tr.get("trial_idx") or 1))
                t_status = str(tr.get("status") or "ok").strip()
                if t_status not in ("ok", "failed", "skipped"):
                    raise ValueError(f"Unsupported trial status={t_status!r}")

                case_obj = cases_by_key.get(ckey)
                if case_obj is None and tr.get("expected_max_severity") is not None:
                    case_obj = {
                        "case_key": ckey,
                        "case_type": tr.get("case_type"),
                        "expected_max_severity": tr.get("expected_max_severity"),
                        "expected_problems": tr.get("expected_problems") or [],
                    }
                    cases_by_key.setdefault(ckey, case_obj)

                act_probs = _extract_problem_list(tr)
                scored = (
                    score_trial(
                        act_probs,
                        tr.get("actual_max_severity"),
                        case_obj,
                        logic_score=to_float_or_none(tr.get("logic_score")),
                    )
                    if t_status == "ok"
                    else {
                        "actual_max_severity": None,
                        "expected_max_severity": _norm_sev((case_obj or {}).get("expected_max_severity")),
                        "sev_exact_match": None,
                        "sev_diff": None,
                        "actual_problem_count": 0,
                        "expected_problem_count": None,
                        "tp_count": 0,
                        "fp_count": 0,
                        "fn_count": 0,
                        "evidence_total": 0,
                        "evidence_located": 0,
                        "evidence_coverage_rate": None,
                        "evidence_closure_score": None,
                        "diagnostics": tr.get("diagnostics") if isinstance(tr.get("diagnostics"), dict) else {},
                    }
                )
                diag = dict(scored["diagnostics"])
                if scored.get("evidence_coverage_rate") is not None:
                    diag["evidence_coverage_rate"] = scored["evidence_coverage_rate"]
                if isinstance(tr.get("diagnostics"), dict):
                    diag.update(tr["diagnostics"])
                ptr = ptrs_by_idx.get(idx)

                trow = conn.execute(
                    """
                    INSERT INTO public.eval_eval_trials(
                        run_id, case_id, case_key, trial_idx, source_input_id, source_trace_id, output_id,
                        status, actual_max_severity, expected_max_severity, sev_exact_match, sev_diff,
                        actual_problem_count, expected_problem_count, tp_count, fp_count, fn_count,
                        evidence_total, evidence_located, evidence_closure_score,
                        eval_duration_ms, eval_cost_usd,
                        attr_file_id, attr_offset, attr_len, actual_problems, diagnostics
                    )
                    VALUES (
                        %s,%s,%s,%s,%s,%s,%s,
                        %s,%s,%s,%s,%s,
                        %s,%s,%s,%s,%s,
                        %s,%s,%s,
                        %s,%s,
                        %s,%s,%s,%s,%s
                    )
                    ON CONFLICT (run_id, case_key, trial_idx) DO UPDATE SET
                        status = EXCLUDED.status,
                        output_id = COALESCE(EXCLUDED.output_id, public.eval_eval_trials.output_id),
                        actual_max_severity = EXCLUDED.actual_max_severity,
                        expected_max_severity = EXCLUDED.expected_max_severity,
                        sev_exact_match = EXCLUDED.sev_exact_match,
                        sev_diff = EXCLUDED.sev_diff,
                        actual_problem_count = EXCLUDED.actual_problem_count,
                        expected_problem_count = EXCLUDED.expected_problem_count,
                        tp_count = EXCLUDED.tp_count,
                        fp_count = EXCLUDED.fp_count,
                        fn_count = EXCLUDED.fn_count,
                        evidence_total = EXCLUDED.evidence_total,
                        evidence_located = EXCLUDED.evidence_located,
                        evidence_closure_score = EXCLUDED.evidence_closure_score,
                        eval_duration_ms = COALESCE(EXCLUDED.eval_duration_ms, public.eval_eval_trials.eval_duration_ms),
                        eval_cost_usd = COALESCE(EXCLUDED.eval_cost_usd, public.eval_eval_trials.eval_cost_usd),
                        attr_file_id = COALESCE(EXCLUDED.attr_file_id, public.eval_eval_trials.attr_file_id),
                        attr_offset = COALESCE(EXCLUDED.attr_offset, public.eval_eval_trials.attr_offset),
                        attr_len = COALESCE(EXCLUDED.attr_len, public.eval_eval_trials.attr_len),
                        actual_problems = EXCLUDED.actual_problems,
                        diagnostics = EXCLUDED.diagnostics
                    RETURNING trial_id
                    """,
                    (
                        rid,
                        case_obj["case_id"] if case_obj and "case_id" in case_obj else None,
                        ckey,
                        t_idx,
                        to_int_or_none(tr.get("source_input_id")) or ((case_obj or {}).get("source_input_id") if case_obj else None),
                        clean_str(tr.get("source_trace_id")) or ((case_obj or {}).get("source_trace_id") if case_obj else None),
                        to_int_or_none(tr.get("output_id")),
                        t_status,
                        scored["actual_max_severity"],
                        scored["expected_max_severity"],
                        scored["sev_exact_match"],
                        scored["sev_diff"],
                        scored["actual_problem_count"],
                        scored["expected_problem_count"],
                        scored["tp_count"],
                        scored["fp_count"],
                        scored["fn_count"],
                        scored["evidence_total"],
                        scored["evidence_located"],
                        scored["evidence_closure_score"],
                        to_float_or_none(tr.get("eval_duration_ms")),
                        to_float_or_none(tr.get("eval_cost_usd")),
                        file_id if ptr else None,
                        ptr[0] if ptr else None,
                        ptr[1] if ptr else None,
                        Jsonb(act_probs),
                        Jsonb(diag),
                    ),
                ).fetchone()
                trial_ids.append(int(trow["trial_id"]))

            # Recompute run aggregates from all stored trials of this run
            all_trial_rows = conn.execute(
                "SELECT * FROM public.eval_eval_trials WHERE run_id = %s ORDER BY case_key, trial_idx",
                (rid,),
            ).fetchall()
            all_trials: list[dict[str, Any]] = []
            for row in all_trial_rows:
                td = dict(row)
                d = td.get("diagnostics") if isinstance(td.get("diagnostics"), dict) else {}
                td["evidence_coverage_rate"] = d.get("evidence_coverage_rate")
                all_trials.append(td)

            metrics = aggregate_run_metrics(all_trials, cases_by_key)
            gate_passed, gate_checks = evaluate_gate(metrics, eff_gate)
            gate_rep = {"passed": gate_passed, "checks": gate_checks}

            sev_m = metrics["severity"]
            ev_m = metrics["evidence"]
            pr_m = metrics["problems"]
            rp_m = metrics["repeatability"]

            next_status = "completed" if finalize else str(rrow["status"])
            finished_at = datetime.now(timezone.utc) if finalize else rrow["finished_at"]
            distinct_cases = len({t["case_key"] for t in all_trials})

            conn.execute(
                """
                UPDATE public.eval_eval_runs
                SET status = %s,
                    total_cases = GREATEST(total_cases, %s),
                    completed_trials = %s,
                    sev_exact_match_rate = %s,
                    sev_within_1_rate = %s,
                    sev_weighted_kappa = %s,
                    evidence_closure_score = %s,
                    evidence_coverage_rate = %s,
                    evidence_located_rate = %s,
                    problem_precision = %s,
                    problem_recall = %s,
                    problem_f1 = %s,
                    golden_fpr = %s,
                    badcase_miss_rate = %s,
                    repeat_sev_agreement = %s,
                    repeat_problem_jaccard = %s,
                    repeat_gold_flip_rate = %s,
                    metrics = %s,
                    gate_passed = %s,
                    gate_report = %s,
                    finished_at = %s,
                    updated_at = now()
                WHERE run_id = %s
                """,
                (
                    next_status,
                    distinct_cases,
                    len(all_trials),
                    sev_m["exact_match_rate"],
                    sev_m["within_1_rate"],
                    sev_m["weighted_kappa"],
                    ev_m["evidence_closure_score"],
                    ev_m["evidence_coverage_rate"],
                    ev_m["evidence_located_rate"],
                    pr_m["problem_precision"],
                    pr_m["problem_recall"],
                    pr_m["problem_f1"],
                    pr_m["golden_fpr"],
                    pr_m["badcase_miss_rate"],
                    rp_m["repeat_sev_agreement"],
                    rp_m["repeat_problem_jaccard"],
                    rp_m["repeat_gold_flip_rate"],
                    Jsonb(metrics),
                    gate_passed if eff_gate else None,
                    Jsonb(gate_rep),
                    finished_at,
                    rid,
                ),
            )
            if finalize:
                conn.execute(
                    """
                    UPDATE public.evaluator_versions
                    SET last_gate_passed = %s,
                        last_run_id = %s,
                        updated_at = now()
                    WHERE evaluator_version = %s
                    """,
                    (gate_passed if eff_gate else None, rid, rrow["evaluator_version"]),
                )

        return {
            "run_id": rid,
            "committed": len(trial_ids),
            "trial_ids": trial_ids,
            "finalized": bool(finalize),
            "gate_passed": gate_passed if eff_gate else None,
            "metrics": metrics,
        }

    def get_run(self, run_id: int, *, include_trials: bool = True) -> dict[str, Any]:
        rid = _strict_int(run_id, "run_id")
        with self.dc.db.connection() as conn:
            rrow = conn.execute(
                """
                SELECT r.*, s.set_key, s.name AS set_name
                FROM public.eval_eval_runs r
                LEFT JOIN public.eval_regression_sets s ON s.set_id = r.set_id
                WHERE r.run_id = %s
                """,
                (rid,),
            ).fetchone()
            if not rrow:
                raise KeyError(f"eval_eval_runs.run_id={rid} not found")
            out = _ser_row(dict(rrow))
            if include_trials:
                trows = conn.execute(
                    "SELECT * FROM public.eval_eval_trials WHERE run_id = %s ORDER BY case_key, trial_idx",
                    (rid,),
                ).fetchall()
                out["trials"] = [_ser_row(dict(t)) for t in trows]
        return out

    def list_runs(
        self,
        *,
        evaluator_version: str | None = None,
        set_key: str | None = None,
        run_kind: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        lim = max(1, min(_strict_int(limit, "limit"), 200))
        clauses = ["TRUE"]
        params: list[Any] = []
        if evaluator_version:
            clauses.append("r.evaluator_version = %s")
            params.append(str(evaluator_version).strip())
        if set_key:
            clauses.append("s.set_key = %s")
            params.append(str(set_key).strip())
        if run_kind:
            clauses.append("r.run_kind = %s")
            params.append(str(run_kind).strip())
        params.append(lim)
        with self.dc.db.connection() as conn:
            rows = conn.execute(
                f"""
                SELECT r.*, s.set_key, s.name AS set_name
                FROM public.eval_eval_runs r
                LEFT JOIN public.eval_regression_sets s ON s.set_id = r.set_id
                WHERE {' AND '.join(clauses)}
                ORDER BY r.started_at DESC, r.run_id DESC
                LIMIT %s
                """,
                params,
            ).fetchall()
        return [_ser_row(dict(r)) for r in rows]

    def compare_versions(
        self,
        versions: list[str],
        *,
        set_key: str | None = None,
        run_kind: str | None = None,
    ) -> dict[str, Any]:
        """Compare latest run metrics across multiple `evaluator_version`s."""
        clean_vers = list(dict.fromkeys(str(v).strip() for v in (versions or []) if str(v).strip()))
        if not clean_vers:
            raise ValueError("versions must be a non-empty list")

        clauses = ["r.evaluator_version = ANY(%s)"]
        params: list[Any] = [clean_vers]
        if set_key:
            clauses.append("s.set_key = %s")
            params.append(str(set_key).strip())
        if run_kind:
            clauses.append("r.run_kind = %s")
            params.append(str(run_kind).strip())

        with self.dc.db.connection() as conn:
            rows = conn.execute(
                f"""
                SELECT DISTINCT ON (r.evaluator_version)
                    r.*, s.set_key, v.status AS version_status, v.judge_model AS registered_judge_model
                FROM public.eval_eval_runs r
                JOIN public.evaluator_versions v ON v.evaluator_version = r.evaluator_version
                LEFT JOIN public.eval_regression_sets s ON s.set_id = r.set_id
                WHERE {' AND '.join(clauses)}
                ORDER BY r.evaluator_version, (r.status = 'completed') DESC, r.started_at DESC, r.run_id DESC
                """,
                params,
            ).fetchall()

        by_ver = {str(r["evaluator_version"]): _ser_row(dict(r)) for r in rows}
        ordered = [by_ver[v] for v in clean_vers if v in by_ver]

        headline_fields = (
            "sev_exact_match_rate",
            "sev_within_1_rate",
            "sev_weighted_kappa",
            "evidence_closure_score",
            "evidence_coverage_rate",
            "evidence_located_rate",
            "problem_precision",
            "problem_recall",
            "problem_f1",
            "golden_fpr",
            "badcase_miss_rate",
            "repeat_sev_agreement",
            "repeat_problem_jaccard",
            "repeat_gold_flip_rate",
        )
        baseline = ordered[0] if ordered else None
        entries: list[dict[str, Any]] = []
        for item in ordered:
            deltas: dict[str, float | None] = {}
            if baseline and item["evaluator_version"] != baseline["evaluator_version"]:
                for f in headline_fields:
                    v_cur = item.get(f)
                    v_base = baseline.get(f)
                    deltas[f] = round(float(v_cur) - float(v_base), 4) if (v_cur is not None and v_base is not None) else None
            entries.append(
                {
                    "evaluator_version": item["evaluator_version"],
                    "run_id": item["run_id"],
                    "run_key": item["run_key"],
                    "run_kind": item["run_kind"],
                    "status": item["status"],
                    "set_key": item.get("set_key"),
                    "gate_passed": item.get("gate_passed"),
                    "headline": {f: item.get(f) for f in headline_fields},
                    "delta_vs_baseline": deltas,
                }
            )
        return {
            "baseline_version": baseline["evaluator_version"] if baseline else None,
            "missing_versions": [v for v in clean_vers if v not in by_ver],
            "versions": entries,
        }
