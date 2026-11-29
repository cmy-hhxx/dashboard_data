"""Stratified bench sampler: quota allocation, deterministic ordering, nested tiers."""

from __future__ import annotations

import collections
from typing import Any

from .common import stable_hash

GOLD = "GOLD"
SEVS = ("P0", "P1", "P2", "P3", "P4")
REST_W = {"P1": 4, "P2": 3, "P3": 2, "P4": 1}
TURN_W = {"single": 0.75, "multi": 0.25}


def allocate(total: int, weights: dict[Any, float], caps: dict[Any, int], min_one: bool = False) -> dict[Any, int]:
    """Allocate `total` slots across keys by `weights` honoring `caps` via largest-remainder."""
    keys = [k for k in weights if caps.get(k, 0) > 0]
    got = {k: 0 for k in weights}
    budget = min(int(total), sum(caps[k] for k in keys))
    if budget <= 0 or not keys:
        return got

    if min_one:
        for k in sorted(keys, key=lambda item: (-weights[item], item)):
            if budget <= 0:
                break
            got[k] = 1
            budget -= 1

    active = [k for k in keys if got[k] < caps[k]]
    while budget > 0 and active:
        wmap = {k: max(0.0, float(weights.get(k, 0.0))) for k in active}
        wsum = sum(wmap.values())
        if wsum <= 0:
            wmap = {k: 1.0 for k in active}
            wsum = float(len(active))
        raw = {k: budget * wmap[k] / wsum for k in active}
        add = {k: min(int(raw[k]), caps[k] - got[k]) for k in active}
        taken = sum(add.values())
        if taken == 0:
            order = sorted(active, key=lambda item: (-(raw[item] - int(raw[item])), item))
            for k in order:
                if budget <= 0:
                    break
                if got[k] < caps[k]:
                    got[k] += 1
                    budget -= 1
            active = [k for k in active if got[k] < caps[k]]
            continue
        for k, v in add.items():
            got[k] += v
        budget -= taken
        active = [k for k in active if got[k] < caps[k]]
    return got


def severity_targets(n: int, caps: dict[str, int], params: dict[str, Any]) -> dict[str, int]:
    """Compute per-severity quota for tier size `n`: golden share, P0 cap, rest 4:3:2:1."""
    golden = min(caps.get(GOLD, 0), int(round(n * float(params.get("golden_share", 0.20)))))
    bad_avail = sum(caps.get(s, 0) for s in SEVS)
    bad_budget = min(max(0, n - golden), bad_avail)
    p0 = min(caps.get("P0", 0), int(round(n * float(params.get("p0_cap", 0.25)))), bad_budget)
    rest = max(0, bad_budget - p0)
    rest_t = allocate(rest, REST_W, {s: caps.get(s, 0) for s in REST_W})
    out = {GOLD: golden, "P0": p0}
    out.update(rest_t)
    return out


def _order(cases: list[dict[str, Any]], seed: str) -> list[dict[str, Any]]:
    """Round-robin across L1 stages while ordering within each stage by `stable_hash(seed, trace_id)`."""
    by_l1: dict[str, list[dict[str, Any]]] = {}
    for c in cases:
        by_l1.setdefault(c.get("l1") or "NA", []).append(c)
    for stage_list in by_l1.values():
        stage_list.sort(key=lambda c: stable_hash(seed, c["trace_id"]))
    keys = sorted(by_l1)
    out: list[dict[str, Any]] = []
    idx = 0
    while True:
        added = 0
        for k in keys:
            lst = by_l1[k]
            if idx < len(lst):
                out.append(lst[idx])
                added += 1
        if not added:
            break
        idx += 1
    return out


def plan_tiers(pool: list[dict[str, Any]], tiers: list[int], params: dict[str, Any]) -> dict[int, dict[str, Any]]:
    """Plan nested tiers (`tier_500 ⊂ tier_1000 ⊂ ...`) with monotonic prefix rank ordering."""
    seed = str(params.get("seed") or "20261118")
    sorted_tiers = sorted({int(t) for t in tiers if int(t) > 0})
    buckets: dict[str, dict[str, dict[str, list[dict[str, Any]]]]] = {}
    for c in pool:
        sev = c.get("worst") or GOLD
        mech = c.get("l2") or "NA"
        turn = c.get("turn") or "single"
        buckets.setdefault(sev, {}).setdefault(mech, {}).setdefault(turn, []).append(c)

    for sev in buckets:
        for mech in buckets[sev]:
            for turn in buckets[sev][mech]:
                buckets[sev][mech][turn] = _order(buckets[sev][mech][turn], seed)

    caps_sev = {
        sev: sum(len(t) for turns in cells.values() for t in turns.values())
        for sev, cells in buckets.items()
    }
    prev: dict[tuple[str, str, str], int] = collections.defaultdict(int)
    raw_picked: dict[int, list[dict[str, Any]]] = {}
    raw_meta: dict[int, tuple[dict[str, int], int]] = {}
    min_tier_by_tid: dict[str, int] = {}

    for n in sorted_tiers:
        st = severity_targets(n, caps_sev, params)
        cell_target: dict[tuple[str, str, str], int] = {}
        for sev, tgt in st.items():
            if tgt <= 0 or sev not in buckets:
                continue
            mech_map = buckets[sev]
            caps_m = {m: sum(len(t) for t in turns.values()) for m, turns in mech_map.items()}
            mt = allocate(tgt, {m: 1.0 for m in mech_map}, caps_m, min_one=True)
            for m, mtg in mt.items():
                if mtg <= 0:
                    continue
                turns = mech_map[m]
                caps_t = {t: len(turns[t]) for t in turns}
                tt = allocate(mtg, TURN_W, caps_t, min_one=True)
                for t, cnt in tt.items():
                    if cnt > 0:
                        cell_target[(sev, m, t)] = cnt

        for k in list(prev):
            cell_target.setdefault(k, 0)
        for k, cnt in cell_target.items():
            prev[k] = max(prev[k], cnt)

        total = sum(prev.values())
        while total > n:
            over = [(k, prev[k] - cell_target.get(k, 0)) for k in prev if prev[k] > cell_target.get(k, 0) and prev[k] > 1]
            if over:
                over.sort(key=lambda kv: (-kv[1], kv[0]))
                k_drop = over[0][0]
            else:
                k_drop = max(prev, key=lambda k: (prev[k], k))
                if prev[k_drop] <= 0:
                    break
            prev[k_drop] -= 1
            total -= 1

        picked: list[dict[str, Any]] = []
        shortfall = 0
        for key in sorted(prev):
            sev, mech, turn = key
            lst = buckets.get(sev, {}).get(mech, {}).get(turn, [])
            take = prev[key]
            if take > len(lst):
                shortfall += take - len(lst)
                take = len(lst)
            picked.extend(lst[:take])

        for c in picked:
            min_tier_by_tid.setdefault(c["trace_id"], n)
        raw_picked[n] = picked
        raw_meta[n] = (st, shortfall)

    # Sort each tier by `(min_tier, pos_in_tier)` so `ORDER BY rank LIMIT small_tier` preserves nesting.
    plans: dict[int, dict[str, Any]] = {}
    for n in sorted_tiers:
        ordered = [
            c
            for _, c in sorted(
                enumerate(raw_picked[n]),
                key=lambda item: (min_tier_by_tid.get(item[1]["trace_id"], n), item[0]),
            )
        ]
        st, shortfall = raw_meta[n]
        plans[n] = {
            "cases": ordered,
            "min_tier_by_tid": {c["trace_id"]: min_tier_by_tid.get(c["trace_id"], n) for c in ordered},
            "severity_target": st,
            "shortfall": shortfall,
            "requested": n,
            "actual": len(ordered),
        }
    return plans
