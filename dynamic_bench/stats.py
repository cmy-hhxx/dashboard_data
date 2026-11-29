"""Dimension tables, coverage audit, crosstab, and pool/tier stats for PG `bench_sets.stats`."""

from __future__ import annotations

import collections
from typing import Any, Callable

from .common import TaxonomyMap, round_bucket

BY_DESIGN = frozenset(("severity", "stage", "mechanism", "pattern", "turn_type"))


def dim_defs(tax: TaxonomyMap) -> list[tuple[str, Callable[[dict[str, Any]], str], Callable[[str], str], bool]]:
    """Return `(dim_name, key_fn, label_fn, defects_only)` definitions matching legacy Bench math."""
    return [
        ("severity", lambda c: c.get("worst") or "GOLD", lambda k: k, False),
        ("stage", lambda c: c.get("l1") or "NA", tax.stage_name, True),
        ("mechanism", lambda c: c.get("l2") or "NA", tax.mech_name, True),
        ("pattern", lambda c: c.get("l3") or "NA", lambda k: tax.leaf_name(k) or k, True),
        ("turn_type", lambda c: c.get("turn") or "single", lambda k: k, False),
        ("day", lambda c: c.get("day") or "", lambda k: k, False),
        ("round", lambda c: round_bucket(c.get("session_round")), lambda k: k, False),
        ("group", lambda c: c.get("group") or "", lambda k: k, False),
    ]


def dim_table(
    pool: list[dict[str, Any]],
    bench: list[dict[str, Any]],
    name: str,
    key_fn: Callable[[dict[str, Any]], str],
    label_fn: Callable[[str], str],
    only_defect: bool = False,
) -> list[dict[str, Any]]:
    src_pool = [c for c in pool if c.get("worst")] if only_defect else pool
    src_bench = [c for c in bench if c.get("worst")] if only_defect else bench
    pc = collections.Counter(key_fn(c) for c in src_pool)
    bc = collections.Counter(key_fn(c) for c in src_bench)
    npool = len(src_pool) or 1
    nbench = len(src_bench) or 1
    rows: list[dict[str, Any]] = []
    for k in sorted(set(pc) | set(bc)):
        sp, sb = pc[k] / npool, bc[k] / nbench
        rows.append(
            {
                "dim": name,
                "key": k,
                "bucket": label_fn(k),
                "count": int(bc[k]),
                "share_in_bench": round(sb, 6),
                "share_in_pool": round(sp, 6),
                "delta_pp": round((sb - sp) * 100.0, 2),
            }
        )
    return rows


def all_tables(pool: list[dict[str, Any]], bench: list[dict[str, Any]], tax: TaxonomyMap) -> dict[str, list[dict[str, Any]]]:
    return {
        name: dim_table(pool, bench, name, kf, lf, only_defect)
        for name, kf, lf, only_defect in dim_defs(tax)
    }


def coverage_summary(tables: dict[str, list[dict[str, Any]]], tol_pp: float = 10.0) -> list[dict[str, Any]]:
    """Summarize max |delta_pp| and missing pool buckets per dimension."""
    out: list[dict[str, Any]] = []
    for name, rows in tables.items():
        mx = max((abs(float(r["delta_pp"])) for r in rows), default=0.0)
        missing = sum(1 for r in rows if float(r["share_in_pool"]) >= 0.01 and int(r["count"]) == 0)
        designed = name in BY_DESIGN
        out.append(
            {
                "dim": name,
                "max_abs_delta_pp": round(mx, 2),
                "n_keys": len(rows),
                "n_keys_missing": int(missing),
                "tolerance_pp": tol_pp,
                "by_design": designed,
                "ok": "by_design" if designed else ("yes" if mx <= tol_pp else "no"),
            }
        )
    return out


def pool_stats(pool: list[dict[str, Any]], tax: TaxonomyMap, params: dict[str, Any]) -> dict[str, Any]:
    """Compute baseline pool distribution JSON stored on `<model>:pool`."""
    tabs: dict[str, list[dict[str, Any]]] = {}
    for name, kf, lf, only_defect in dim_defs(tax):
        src = [c for c in pool if c.get("worst")] if only_defect else pool
        cnt = collections.Counter(kf(c) for c in src)
        n = len(src) or 1
        tabs[name] = [
            {"key": k, "bucket": lf(k), "count": int(v), "share": round(v / n, 6)}
            for k, v in sorted(cnt.items())
        ]
    return {
        "pool_size": len(pool),
        "by_severity": dict(sorted(collections.Counter(c.get("worst") or "GOLD" for c in pool).items())),
        "by_turn": dict(collections.Counter(c.get("turn") or "single" for c in pool)),
        "by_model": dict(collections.Counter(c.get("model") or "" for c in pool)),
        "n_patterns": len({c.get("l3") for c in pool if c.get("l3")}),
        "n_mechanisms": len({c.get("l2") for c in pool if c.get("l2")}),
        "n_stages": len({c.get("l1") for c in pool if c.get("l1")}),
        "dims": tabs,
        "params": params,
    }


def tier_stats(
    tier: int,
    plan: dict[str, Any],
    pool: list[dict[str, Any]],
    tax: TaxonomyMap,
    *,
    tol_pp: float = 10.0,
) -> dict[str, Any]:
    """Compute tier distribution & coverage audit JSON stored on `<model>:tier_<N>`."""
    bench = plan["cases"]
    tabs = all_tables(pool, bench, tax)
    return {
        "tier": tier,
        "requested": plan["requested"],
        "actual": plan["actual"],
        "shortfall": plan["shortfall"],
        "severity_target": plan["severity_target"],
        "severity_actual": dict(sorted(collections.Counter(c.get("worst") or "GOLD" for c in bench).items())),
        "stage_actual": {k: v for k, v in sorted(collections.Counter(c["l1"] for c in bench if c.get("worst")).items())},
        "mechanism_actual": {k: v for k, v in sorted(collections.Counter(c["l2"] for c in bench if c.get("worst")).items())},
        "turn_actual": dict(collections.Counter(c.get("turn") or "single" for c in bench)),
        "pool_size": len(pool),
        "coverage": coverage_summary(tabs, tol_pp=tol_pp),
    }
