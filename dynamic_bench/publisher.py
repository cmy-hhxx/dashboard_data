"""Format & publish Dynamic Bench pools/tiers to PG via 5003 Data Core HTTP."""

from __future__ import annotations

import gzip
import json
import urllib.error
import urllib.request
from typing import Any

from . import __version__


def ensure_pg_data_core_path() -> None:
    """Add local repo root or `/opt/pg_data_core` to `sys.path` if not already importable."""
    import sys
    from pathlib import Path

    try:
        import pg_data_core  # noqa: F401
        return
    except ImportError:
        pass
    here = Path(__file__).resolve()
    for cand in (here.parent.parent, Path("/opt/pg_data_core")):
        if (cand / "pg_data_core").is_dir() and str(cand) not in sys.path:
            sys.path.insert(0, str(cand))


def build_publish_item(
    case: dict[str, Any],
    *,
    rank: int,
    tier: int | None,
    min_tier: int | None,
    pool_size: int,
    seed: str,
) -> dict[str, Any]:
    """Build a single item payload compatible with `/api/v1/data-core/benches/publish`."""
    sev = case.get("worst") or "GOLD"
    l2 = case.get("l2") or "NA"
    turn = case.get("turn") or "single"
    stratum_obj = {"severity": sev, "l2": l2, "turn": turn}
    bench_meta: dict[str, Any] = {
        "tier": tier,
        "rank": rank,
        "seed": seed,
        "pool_size": pool_size,
        "stratum": stratum_obj,
    }
    if min_tier is not None:
        bench_meta["min_tier"] = min_tier
    extra: dict[str, Any] = {
        "group": case.get("group") or "0_daily_eval",
        "batch_id": case.get("batch_id") or case.get("day") or "",
        "request_time": case.get("request_time") or "",
        "recalled_from": case.get("recalled_from") or "",
        "primary": {
            "l1": case.get("l1") or "",
            "l2": case.get("l2") or "",
            "l3": case.get("l3") or "",
        },
        "bench": bench_meta,
    }
    if case.get("question_full"):
        extra["question_full"] = case["question_full"]
    return {
        "input_id": case.get("input_id"),
        "trace_id": case["trace_id"],
        "session_id": case.get("session_id") or "",
        "rank": rank,
        "min_tier": min_tier,
        "stratum": json.dumps(stratum_obj, ensure_ascii=False, separators=(",", ":")),
        "turn_type": turn,
        "session_round": int(case.get("session_round") or 1),
        "severity": sev,
        "dup_question_cnt": max(1, int(case.get("dup_count") or 1)),
        "question_text": case.get("question") or "",
        "primary_cluster": case.get("primary_cluster") or "",
        "extra": extra,
    }


def post_publish_bench(
    api_url: str,
    payload: dict[str, Any],
    *,
    token: str | None = None,
    timeout: int = 120,
    compress: bool = True,
) -> dict[str, Any]:
    """POST `/api/v1/data-core/benches/publish` with optional gzip compression."""
    url = api_url.rstrip("/") + "/api/v1/data-core/benches/publish"
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if compress and len(raw) >= 1024:
        raw = gzip.compress(raw, compresslevel=5)
        headers["Content-Encoding"] = "gzip"
    if token:
        headers["Authorization"] = f"Bearer {token.strip()}"
    req = urllib.request.Request(url, data=raw, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            doc = json.loads(resp.read().decode("utf-8"))
            return doc.get("data") if isinstance(doc, dict) and "data" in doc else doc
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        raise RuntimeError(f"POST {url} failed ({exc.code}): {detail}") from exc


def publish_model_benches(
    *,
    model: str,
    pool_all: list[dict[str, Any]],
    base_pool: list[dict[str, Any]],
    long_pool: list[dict[str, Any]],
    plans: dict[int, dict[str, Any]],
    lplans: dict[int, dict[str, Any]],
    pool_stats_doc: dict[str, Any],
    tier_stats_docs: dict[int, dict[str, Any]],
    long_tier_stats_docs: dict[int, dict[str, Any]],
    params: dict[str, Any],
    built_at: str,
    api_url: str,
    token: str | None = None,
    pool_only: bool = False,
    dry_run: bool = False,
) -> list[dict[str, Any]]:
    """Build publish payloads for pool, standard tiers, and long tiers, then push to PG."""
    seed = str(params.get("seed") or "20261118")
    payloads: list[dict[str, Any]] = []

    # 1. Main pool (contains base + long so dashboard derives both counts from PG)
    pool_items = [
        build_publish_item(c, rank=idx, tier=None, min_tier=None, pool_size=len(pool_all), seed=seed)
        for idx, c in enumerate(pool_all, 1)
    ]
    payloads.append(
        {
            "bench_key": f"{model}:pool",
            "model": model,
            "bench_type": "pool",
            "tier_size": None,
            "version": __version__,
            "is_frozen": False,
            "requested_count": len(pool_all),
            "params": params,
            "stats": pool_stats_doc,
            "built_at": built_at,
            "items": pool_items,
        }
    )

    if not pool_only:
        for tier, plan in sorted(plans.items()):
            mt_map = plan.get("min_tier_by_tid") or {}
            items = [
                build_publish_item(
                    c,
                    rank=idx,
                    tier=tier,
                    min_tier=mt_map.get(c["trace_id"], tier),
                    pool_size=len(base_pool),
                    seed=seed,
                )
                for idx, c in enumerate(plan["cases"], 1)
            ]
            payloads.append(
                {
                    "bench_key": f"{model}:tier_{tier}",
                    "model": model,
                    "bench_type": "tier",
                    "tier_size": tier,
                    "version": __version__,
                    "is_frozen": False,
                    "requested_count": tier,
                    "params": params,
                    "stats": tier_stats_docs.get(tier) or {},
                    "built_at": built_at,
                    "items": items,
                }
            )

        for ltier, plan in sorted(lplans.items()):
            mt_map = plan.get("min_tier_by_tid") or {}
            items = [
                build_publish_item(
                    c,
                    rank=idx,
                    tier=ltier,
                    min_tier=mt_map.get(c["trace_id"], ltier),
                    pool_size=len(long_pool),
                    seed=seed,
                )
                for idx, c in enumerate(plan["cases"], 1)
            ]
            payloads.append(
                {
                    "bench_key": f"{model}:tier_{ltier}_long",
                    "model": model,
                    "bench_type": "long",
                    "tier_size": ltier,
                    "version": __version__,
                    "is_frozen": False,
                    "requested_count": ltier,
                    "params": params,
                    "stats": long_tier_stats_docs.get(ltier) or {},
                    "built_at": built_at,
                    "items": items,
                }
            )

    results: list[dict[str, Any]] = []
    for pl in payloads:
        if dry_run:
            results.append(
                {
                    "bench_key": pl["bench_key"],
                    "bench_type": pl["bench_type"],
                    "tier_size": pl["tier_size"],
                    "actual_count": len(pl["items"]),
                    "dry_run": True,
                }
            )
        else:
            res = post_publish_bench(api_url, pl, token=token)
            results.append(res)
    return results
