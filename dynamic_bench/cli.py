"""CLI entry point for PG-Native `dynamic_bench` (`build`, `export`, `status`)."""

from __future__ import annotations

import argparse
import collections
import datetime
import json
import os
import sys
import time
import urllib.request
from typing import Any

from . import __version__
from .exporter import export_bench
from .pg_source import dedupe_and_gate, load_pg_cases, load_pg_taxonomy, resolve_and_filter_cases
from .publisher import ensure_pg_data_core_path, publish_model_benches
from .sampler import plan_tiers
from .stats import pool_stats, tier_stats

DEFAULT_API_URL = os.environ.get("DATA_CORE_API_URL", "http://127.0.0.1:5003")


def _resolve_token(cli_token: str | None) -> str | None:
    return (cli_token or os.environ.get("DATA_CORE_TOKEN") or os.environ.get("DATA_CORE_API_TOKEN") or "").strip() or None


def run_build(args: argparse.Namespace) -> dict[str, Any]:
    t0 = time.monotonic()
    ensure_pg_data_core_path()
    from pg_data_core.config import load_config
    from pg_data_core.db import connect_direct

    cfg = load_config(role="ro", data_root=args.data_root or None)
    models = [m.strip() for m in str(args.models).split(",") if m.strip()]
    tiers = sorted({int(t) for t in str(args.tiers).split(",") if t.strip()})
    real_users_only = not bool(getattr(args, "include_non_real", False))
    params = {
        "seed": str(args.seed),
        "golden_share": float(args.golden_share),
        "p0_cap": float(args.p0_cap),
        "long_tokens": int(args.long_tokens),
        "long_share": float(args.long_share),
        "min_question_chars": int(args.min_question_chars),
        "drop_low_quality": not args.keep_low_quality,
        "real_users_only": real_users_only,
        "tiers": tiers,
        "long_tiers": sorted({max(1, int(round(t * float(args.long_share)))) for t in tiers}),
        "models": models,
        "channel": "aime",
    }

    stats = collections.Counter()
    with connect_direct(cfg, app_name="dynamic_bench_build") as conn:
        tax = load_pg_taxonomy(conn, cfg.product, models)
        raw_cases = load_pg_cases(
            conn,
            cfg.product,
            models,
            real_users_only=real_users_only,
            data_root=cfg.data_root,
            verify_pg_history=True,
        )

    stats["raw_evaluated_cases"] = len(raw_cases)
    clustered_cases = resolve_and_filter_cases(raw_cases, stats)
    usable_cases = dedupe_and_gate(
        clustered_cases,
        long_tokens=params["long_tokens"],
        min_question_chars=params["min_question_chars"],
        drop_low_quality=params["drop_low_quality"],
        stats=stats,
    )

    built_at = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
    total_join = stats["join_ok"] + stats["join_miss"]
    join_rate = round(stats["join_ok"] / total_join, 4) if total_join else 0.0

    model_reports: dict[str, Any] = {}
    published: list[dict[str, Any]] = []
    for model in models:
        pool_all = [c for c in usable_cases if c["model"] == model]
        base_pool = [c for c in pool_all if not c.get("long")]
        long_pool = [c for c in pool_all if c.get("long")]

        plans = {} if (args.pool_only or not base_pool) else plan_tiers(base_pool, tiers, params)
        lplans = {} if (args.pool_only or not long_pool) else plan_tiers(long_pool, params["long_tiers"], params)

        pstats = pool_stats(pool_all, tax, params)
        tstats = {t: tier_stats(t, pl, base_pool, tax) for t, pl in plans.items()}
        ltstats = {lt: tier_stats(lt, pl, long_pool, tax) for lt, pl in lplans.items()}

        res_list = publish_model_benches(
            model=model,
            pool_all=pool_all,
            base_pool=base_pool,
            long_pool=long_pool,
            plans=plans,
            lplans=lplans,
            pool_stats_doc=pstats,
            tier_stats_docs=tstats,
            long_tier_stats_docs=ltstats,
            params=params,
            built_at=built_at,
            api_url=args.api_url,
            token=_resolve_token(args.token),
            pool_only=bool(args.pool_only),
            dry_run=bool(args.dry_run),
        )
        published.extend(res_list)
        model_reports[model] = {
            "pool_total": len(pool_all),
            "base_pool": len(base_pool),
            "long_pool": len(long_pool),
            "by_severity": pstats["by_severity"],
            "tiers": {t: {"requested": pl["requested"], "actual": pl["actual"], "shortfall": pl["shortfall"], "coverage": tstats[t]["coverage"]} for t, pl in plans.items()},
            "long": {lt: {"requested": pl["requested"], "actual": pl["actual"], "shortfall": pl["shortfall"]} for lt, pl in lplans.items()},
        }

    return {
        "cmd": "build",
        "version": __version__,
        "built_at": built_at,
        "dry_run": bool(args.dry_run),
        "pool_only": bool(args.pool_only),
        "real_users_only": real_users_only,
        "raw_evaluated_cases": stats["raw_evaluated_cases"],
        "usable_cases": len(usable_cases),
        "join_rate": join_rate,
        "join_failed_dropped": stats["join_failed_dropped"],
        "dup_collapsed": stats["dup_collapsed"],
        "empty_question": stats["empty_question"],
        "q_too_short": stats["q_too_short"],
        "q_url_only": stats["q_url_only"],
        "q_short_followup_kept": stats["q_short_followup_kept"],
        "models": model_reports,
        "published": published,
        "seconds": round(time.monotonic() - t0, 2),
    }


def run_status(args: argparse.Namespace) -> dict[str, Any]:
    url = args.api_url.rstrip("/") + "/api/v1/data-core/benches"
    headers = {}
    tok = _resolve_token(args.token)
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="AIME PG-Native Dynamic Bench CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)

    pb = sub.add_parser("build", help="Query PG 16, sample tiers, and publish to Data Core HTTP")
    pb.add_argument("--api-url", default=DEFAULT_API_URL)
    pb.add_argument("--token", default="")
    pb.add_argument("--data-root", default="")
    pb.add_argument("--models", default="aime_expert,aime_fast")
    pb.add_argument("--tiers", default="500,1000,5000,10000")
    pb.add_argument("--seed", default="20261118")
    pb.add_argument("--golden-share", type=float, default=0.20)
    pb.add_argument("--p0-cap", type=float, default=0.25)
    pb.add_argument("--long-tokens", type=int, default=65536)
    pb.add_argument("--long-share", type=float, default=0.02)
    pb.add_argument("--min-question-chars", type=int, default=6)
    pb.add_argument("--keep-low-quality", action="store_true")
    pb.add_argument("--include-non-real", action="store_true", help="Include non-real/test users (default: real users only)")
    pb.add_argument("--pool-only", action="store_true")
    pb.add_argument("--dry-run", action="store_true")
    pb.set_defaults(func=run_build)

    pe = sub.add_parser("export", help="Stream bench items + Zstd raw messages on demand to JSONL")
    pe.add_argument("--bench-key", required=True)
    pe.add_argument("--out", required=True)
    pe.add_argument("--via", choices=("http", "pg"), default="http")
    pe.add_argument("--api-url", default=DEFAULT_API_URL)
    pe.add_argument("--token", default="")
    pe.add_argument("--data-root", default="")
    pe.add_argument("--limit", type=int, default=None)
    pe.add_argument("--page-size", type=int, default=200)
    pe.set_defaults(
        func=lambda a: export_bench(
            a.bench_key,
            a.out,
            via=a.via,
            api_url=a.api_url,
            token=_resolve_token(a.token),
            data_root=a.data_root or None,
            limit=a.limit,
            page_size=a.page_size,
        )
    )

    ps = sub.add_parser("status", help="List published PG bench_sets from Data Core HTTP")
    ps.add_argument("--api-url", default=DEFAULT_API_URL)
    ps.add_argument("--token", default="")
    ps.set_defaults(func=run_status)

    args = ap.parse_args(argv)
    out = args.func(args)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
