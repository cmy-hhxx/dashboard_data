"""Real-time 1..N candidate evaluation summary & pairwise comparison engine."""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any

from .config import SEVERITY_ORDER, SEVERITY_RANK


def _match_source_origin(target_origin: str, wanted: str | None) -> bool:
    if not wanted or not wanted.strip():
        return True
    w = wanted.strip()
    o = (target_origin or "bench").strip() or "bench"
    if w == "bench":
        return o in ("bench", "bench+算法提供")
    if w == "算法提供":
        return o in ("算法提供", "bench+算法提供")
    return o == w


def _leaf_stats(cases: list[dict[str, Any]]) -> tuple[Counter[str], Counter[str], dict[str, str]]:
    trace_hits: Counter[str] = Counter()
    prob_hits: Counter[str] = Counter()
    names: dict[str, str] = {}
    for c in cases:
        seen: set[str] = set()
        for prob in c.get("problems") or []:
            path = prob.get("cluster_code") or prob.get("cluster_path")
            if not path:
                continue
            prob_hits[path] += 1
            seen.add(path)
            if prob.get("cluster_name"):
                names[path] = prob["cluster_name"]
        for path in seen:
            trace_hits[path] += 1
    return trace_hits, prob_hits, names


def _stage_mechanism_counts(cases: list[dict[str, Any]]) -> Counter[tuple[str, str]]:
    counts: Counter[tuple[str, str]] = Counter()
    for c in cases:
        for prob in c.get("problems") or []:
            path = prob.get("cluster_code") or prob.get("cluster_path")
            if not path:
                continue
            parts = path.split(".")
            if len(parts) >= 2:
                counts[(parts[0], parts[1])] += 1
    return counts


def _candidate_summary(
    cand: dict[str, Any],
    cases: dict[str, dict[str, Any]],
    total_targets: int,
    top_leaves: int,
    ready_statuses: set[str],
) -> dict[str, Any]:
    ready = [c for c in cases.values() if c["status"] in ready_statuses]
    failed = sum(1 for c in cases.values() if c["status"] == "failed")
    rejected = sum(1 for c in cases.values() if c["status"] == "rejected")
    ready_n = len(ready)
    gold_n = sum(1 for c in ready if c.get("is_gold"))
    problem_traces = ready_n - gold_n
    total_problems = sum(int(c.get("problem_count") or 0) for c in ready)
    sev_dist = {s: 0 for s in SEVERITY_ORDER}
    for c in ready:
        sev = c.get("max_severity") or ("GOLD" if c.get("is_gold") else "P4")
        if sev in sev_dist:
            sev_dist[sev] += 1
    p0p1 = sev_dist["P0"] + sev_dist["P1"]

    leaf_t, leaf_p, leaf_names = _leaf_stats(ready)
    leaves = []
    for path in sorted(leaf_t, key=lambda p: (-leaf_t[p], -leaf_p[p], p))[:top_leaves]:
        parts = path.split(".")
        leaves.append(
            {
                "path": path,
                "stage": parts[0] if len(parts) >= 1 else "",
                "mechanism": parts[1] if len(parts) >= 2 else "",
                "name": leaf_names.get(path, path),
                "traces": int(leaf_t[path]),
                "problems": int(leaf_p[path]),
            }
        )

    sm = _stage_mechanism_counts(ready)
    stage_mech = [
        {"stage": st, "mechanism": mech, "count": int(cnt)}
        for (st, mech), cnt in sorted(sm.items())
    ]

    return {
        "candidate_key": cand["candidate_key"],
        "candidate_idx": cand["candidate_idx"],
        "agent_id": cand.get("agent_id") or "",
        "description": cand.get("description") or cand["candidate_key"],
        "source_mode": cand.get("source_mode") or "live",
        "is_baseline": bool(cand.get("is_baseline")),
        "total_targets": total_targets,
        "ready_traces": ready_n,
        "failed_traces": failed,
        "rejected_traces": rejected,
        "gold_traces": gold_n,
        "problem_traces": problem_traces,
        "total_problems": total_problems,
        "pass_rate": round(gold_n / ready_n, 4) if ready_n else 0.0,
        "problem_trace_rate": round(problem_traces / ready_n, 4) if ready_n else 0.0,
        "avg_problems_per_trace": round(total_problems / ready_n, 4) if ready_n else 0.0,
        "p0p1_traces": p0p1,
        "p0p1_rate": round(p0p1 / ready_n, 4) if ready_n else 0.0,
        "severity_distribution": sev_dist,
        "top_leaves": leaves,
        "leaf_total_count": len(leaf_t),
        "stage_mechanism_matrix": stage_mech,
    }


def _build_pairwise(
    *,
    baseline_cand: dict[str, Any],
    target_cand: dict[str, Any],
    targets: list[dict[str, Any]],
    all_targets: list[dict[str, Any]],
    base_cases: dict[str, dict[str, Any]],
    tgt_cases: dict[str, dict[str, Any]],
    all_base_cases: dict[str, dict[str, Any]],
    all_tgt_cases: dict[str, dict[str, Any]],
    paired_only: bool,
    top_leaves: int,
    ready_statuses: set[str],
) -> dict[str, Any]:
    total_targets = len(targets)
    target_by_key = {t["case_key"]: t for t in targets}

    paired_keys = [
        t["case_key"]
        for t in targets
        if (bc := base_cases.get(t["case_key"]))
        and (tc := tgt_cases.get(t["case_key"]))
        and bc["status"] in ready_statuses
        and tc["status"] in ready_statuses
    ]
    paired_n = len(paired_keys)

    migration = {b: {a: 0 for a in SEVERITY_ORDER} for b in SEVERITY_ORDER}
    improved = regressed = unchanged = 0
    b_gold = t_gold = b_p0p1 = t_p0p1 = 0
    improved_examples: list[dict[str, Any]] = []
    regressed_examples: list[dict[str, Any]] = []

    for ck in paired_keys:
        bc = base_cases[ck]
        tc = tgt_cases[ck]
        b_sev = bc.get("max_severity") or ("GOLD" if bc.get("is_gold") else "P4")
        t_sev = tc.get("max_severity") or ("GOLD" if tc.get("is_gold") else "P4")
        if b_sev in migration and t_sev in migration[b_sev]:
            migration[b_sev][t_sev] += 1
        if b_sev == "GOLD":
            b_gold += 1
        if t_sev == "GOLD":
            t_gold += 1
        if b_sev in ("P0", "P1"):
            b_p0p1 += 1
        if t_sev in ("P0", "P1"):
            t_p0p1 += 1

        b_rank = SEVERITY_RANK.get(b_sev, 4)
        t_rank = SEVERITY_RANK.get(t_sev, 4)
        b_pc = int(bc.get("problem_count") or 0)
        t_pc = int(tc.get("problem_count") or 0)
        if t_rank > b_rank or (t_rank == b_rank and t_pc < b_pc):
            improved += 1
            if len(improved_examples) < 20:
                improved_examples.append(
                    {
                        "case_key": ck,
                        "question": target_by_key[ck].get("question") or "",
                        "baseline_severity": b_sev,
                        "target_severity": t_sev,
                        "baseline_problems": b_pc,
                        "target_problems": t_pc,
                        "baseline_paths": bc.get("cluster_paths") or [],
                        "target_paths": tc.get("cluster_paths") or [],
                    }
                )
        elif t_rank < b_rank or (t_rank == b_rank and t_pc > b_pc):
            regressed += 1
            if len(regressed_examples) < 20:
                regressed_examples.append(
                    {
                        "case_key": ck,
                        "question": target_by_key[ck].get("question") or "",
                        "baseline_severity": b_sev,
                        "target_severity": t_sev,
                        "baseline_problems": b_pc,
                        "target_problems": t_pc,
                        "baseline_paths": bc.get("cluster_paths") or [],
                        "target_paths": tc.get("cluster_paths") or [],
                    }
                )
        else:
            unchanged += 1

    b_pool = [base_cases[ck] for ck in paired_keys] if paired_only else [
        c for c in base_cases.values() if c["status"] in ready_statuses
    ]
    t_pool = [tgt_cases[ck] for ck in paired_keys] if paired_only else [
        c for c in tgt_cases.values() if c["status"] in ready_statuses
    ]

    b_sev_cnt = Counter(c.get("max_severity") or ("GOLD" if c.get("is_gold") else "P4") for c in b_pool)
    t_sev_cnt = Counter(c.get("max_severity") or ("GOLD" if c.get("is_gold") else "P4") for c in t_pool)
    b_den = max(1, len(b_pool))
    t_den = max(1, len(t_pool))
    severity_comparison: dict[str, dict[str, Any]] = {}
    for sev in SEVERITY_ORDER:
        bn = int(b_sev_cnt.get(sev, 0))
        tn = int(t_sev_cnt.get(sev, 0))
        br = round(bn / b_den, 4) if b_pool else 0.0
        tr = round(tn / t_den, 4) if t_pool else 0.0
        severity_comparison[sev] = {
            "baseline": bn,
            "target": tn,
            "delta": tn - bn,
            "baseline_rate": br,
            "target_rate": tr,
            "rate_delta": round(tr - br, 4),
        }

    b_lt, b_lp, b_names = _leaf_stats(b_pool)
    t_lt, t_lp, t_names = _leaf_stats(t_pool)
    all_names = {**b_names, **t_names}
    leaf_comparison = []
    for path in set(b_lt) | set(t_lt):
        bt, tt = int(b_lt.get(path, 0)), int(t_lt.get(path, 0))
        bp, tp = int(b_lp.get(path, 0)), int(t_lp.get(path, 0))
        parts = path.split(".")
        leaf_comparison.append(
            {
                "path": path,
                "stage": parts[0] if len(parts) >= 1 else "",
                "mechanism": parts[1] if len(parts) >= 2 else "",
                "name": all_names.get(path, path),
                "baseline_traces": bt,
                "target_traces": tt,
                "delta_traces": tt - bt,
                "baseline_problems": bp,
                "target_problems": tp,
                "delta_problems": tp - bp,
            }
        )
    leaf_comparison.sort(key=lambda x: (-max(x["baseline_traces"], x["target_traces"]), -abs(x["delta_traces"]), x["path"]))

    b_sm = _stage_mechanism_counts(b_pool)
    t_sm = _stage_mechanism_counts(t_pool)
    sm_cells = []
    stage_totals: dict[str, dict[str, int]] = defaultdict(lambda: {"baseline": 0, "target": 0})
    for st, mech in sorted(set(b_sm) | set(t_sm)):
        bn, tn = int(b_sm.get((st, mech), 0)), int(t_sm.get((st, mech), 0))
        stage_totals[st]["baseline"] += bn
        stage_totals[st]["target"] += tn
        sm_cells.append({"stage": st, "mechanism": mech, "baseline": bn, "target": tn, "delta": tn - bn})

    b_pass = round(b_gold / paired_n, 4) if paired_n else 0.0
    t_pass = round(t_gold / paired_n, 4) if paired_n else 0.0
    b_p = round(b_p0p1 / paired_n, 4) if paired_n else 0.0
    t_p = round(t_p0p1 / paired_n, 4) if paired_n else 0.0

    # Source breakdown across bench vs extra_traces
    source_breakdown: dict[str, dict[str, Any]] = {}
    for label, sub in (
        ("bench", [t for t in all_targets if _match_source_origin(str(t.get("source_origin") or "bench"), "bench")]),
        ("算法提供", [t for t in all_targets if _match_source_origin(str(t.get("source_origin") or "bench"), "算法提供")]),
        ("bench+算法提供", [t for t in all_targets if str(t.get("source_origin") or "bench") == "bench+算法提供"]),
    ):
        if not sub:
            continue
        p_keys = [
            t["case_key"]
            for t in sub
            if (bc := all_base_cases.get(t["case_key"]))
            and (tc := all_tgt_cases.get(t["case_key"]))
            and bc["status"] in ready_statuses
            and tc["status"] in ready_statuses
        ]
        pn = len(p_keys)
        sub_imp = sub_reg = sub_unc = sub_bg = sub_tg = 0
        for ck in p_keys:
            bc, tc = all_base_cases[ck], all_tgt_cases[ck]
            bs = bc.get("max_severity") or ("GOLD" if bc.get("is_gold") else "P4")
            ts = tc.get("max_severity") or ("GOLD" if tc.get("is_gold") else "P4")
            sub_bg += int(bs == "GOLD")
            sub_tg += int(ts == "GOLD")
            br, tr = SEVERITY_RANK.get(bs, 4), SEVERITY_RANK.get(ts, 4)
            if tr > br or (tr == br and int(tc.get("problem_count") or 0) < int(bc.get("problem_count") or 0)):
                sub_imp += 1
            elif tr < br or (tr == br and int(tc.get("problem_count") or 0) > int(bc.get("problem_count") or 0)):
                sub_reg += 1
            else:
                sub_unc += 1
        source_breakdown[label] = {
            "total_targets": len(sub),
            "paired_ready_count": pn,
            "improved": sub_imp,
            "regressed": sub_reg,
            "unchanged": sub_unc,
            "baseline_pass_rate": round(sub_bg / pn, 4) if pn else 0.0,
            "target_pass_rate": round(sub_tg / pn, 4) if pn else 0.0,
            "pass_rate_delta": round((sub_tg - sub_bg) / pn, 4) if pn else 0.0,
        }

    return {
        "baseline_key": baseline_cand["candidate_key"],
        "baseline_description": baseline_cand.get("description") or baseline_cand["candidate_key"],
        "target_key": target_cand["candidate_key"],
        "target_description": target_cand.get("description") or target_cand["candidate_key"],
        "paired_summary": {
            "paired_ready_count": paired_n,
            "total_targets": total_targets,
            "paired_coverage_rate": round(paired_n / total_targets, 4) if total_targets else 0.0,
            "improved": improved,
            "regressed": regressed,
            "unchanged": unchanged,
            "net_improved": improved - regressed,
            "net_improvement_rate": round((improved - regressed) / paired_n, 4) if paired_n else 0.0,
            "baseline_pass_rate": b_pass,
            "target_pass_rate": t_pass,
            "pass_rate_delta": round(t_pass - b_pass, 4),
            "baseline_p0p1_rate": b_p,
            "target_p0p1_rate": t_p,
            "p0p1_rate_delta": round(t_p - b_p, 4),
        },
        "source_breakdown": source_breakdown,
        "severity_comparison": severity_comparison,
        "severity_migration_matrix": migration,
        "leaf_comparison": leaf_comparison[:top_leaves],
        "leaf_total_count": len(leaf_comparison),
        "stage_mechanism_matrix": sm_cells,
        "stage_totals": [
            {"stage": st, "baseline": vals["baseline"], "target": vals["target"], "delta": vals["target"] - vals["baseline"]}
            for st, vals in sorted(stage_totals.items())
        ],
        "highlights": {
            "improved_examples": improved_examples,
            "regressed_examples": regressed_examples,
        },
    }


def build_compare_payload(
    *,
    run: dict[str, Any],
    candidates: list[dict[str, Any]],
    targets: list[dict[str, Any]],
    cases_by_candidate: dict[str, dict[str, dict[str, Any]]],
    baseline_key: str | None = None,
    target_key: str | None = None,
    paired_only: bool = False,
    top_leaves: int = 30,
    source_origin: str | None = None,
) -> dict[str, Any]:
    """Compute real-time 1..N candidate summaries & pairwise comparisons."""
    all_targets = list(targets)
    all_cases_by_cand = cases_by_candidate
    if source_origin:
        filtered_targets = [
            t for t in all_targets if _match_source_origin(str(t.get("source_origin") or "bench"), source_origin)
        ]
        allowed_keys = {t["case_key"] for t in filtered_targets}
        filtered_cases = {
            ckey: {k: v for k, v in cmap.items() if k in allowed_keys}
            for ckey, cmap in all_cases_by_cand.items()
        }
    else:
        filtered_targets = all_targets
        filtered_cases = all_cases_by_cand

    cand_by_key = {c["candidate_key"]: c for c in candidates}
    if baseline_key and baseline_key not in cand_by_key:
        raise ValueError(f"baseline={baseline_key!r} 不在候选列表 {list(cand_by_key)} 中")
    if target_key and target_key not in cand_by_key:
        raise ValueError(f"target={target_key!r} 不在候选列表 {list(cand_by_key)} 中")

    ready_statuses = (
        {"ready", "evaluated"}
        if str(run.get("status") or "") in ("succeeded", "completed_with_errors", "failed", "cancelled")
        else {"ready"}
    )
    total_targets = len(filtered_targets)
    cand_summaries = [
        _candidate_summary(c, filtered_cases.get(c["candidate_key"], {}), total_targets, top_leaves, ready_statuses)
        for c in candidates
    ]

    pairwise: list[dict[str, Any]] = []
    if len(candidates) >= 2:
        base_cand = (
            cand_by_key[baseline_key]
            if baseline_key
            else next((c for c in candidates if c.get("is_baseline")), candidates[0])
        )
        if target_key:
            target_cands = [cand_by_key[target_key]] if target_key != base_cand["candidate_key"] else []
        else:
            target_cands = [c for c in candidates if c["candidate_key"] != base_cand["candidate_key"]]

        bkey = base_cand["candidate_key"]
        for tcand in target_cands:
            tkey = tcand["candidate_key"]
            pairwise.append(
                _build_pairwise(
                    baseline_cand=base_cand,
                    target_cand=tcand,
                    targets=filtered_targets,
                    all_targets=all_targets,
                    base_cases=filtered_cases.get(bkey, {}),
                    tgt_cases=filtered_cases.get(tkey, {}),
                    all_base_cases=all_cases_by_cand.get(bkey, {}),
                    all_tgt_cases=all_cases_by_cand.get(tkey, {}),
                    paired_only=paired_only,
                    top_leaves=top_leaves,
                    ready_statuses=ready_statuses,
                )
            )

    return {
        "run_id": run["run_id"],
        "model": run["model"],
        "bench_key": run.get("bench_key"),
        "run_status": run["status"],
        "total_targets": total_targets,
        "paired_only": paired_only,
        "source_origin_filter": source_origin or None,
        "candidates": cand_summaries,
        "pairwise_comparisons": pairwise,
    }
