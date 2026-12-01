#!/usr/bin/env python3
"""Backfill historical `< r534` `eval_outputs.eval_coverage = 'partial'` from summary markers.

Usage:
  PYTHONPATH=/opt/pg_data_core python3 -m pg_data_core.scripts.backfill_eval_coverage --dry-run
  PYTHONPATH=/opt/pg_data_core python3 -m pg_data_core.scripts.backfill_eval_coverage --apply
"""

from __future__ import annotations

import argparse

from pg_data_core.config import load_config
from pg_data_core.db import Database


_PREDICATE_SQL = """
    eval_coverage IS NULL
    AND (
        summary LIKE '%%评测覆盖不完整%%'
        OR summary LIKE '%%评测覆盖不全%%'
        OR session_summary LIKE '%%评测覆盖不完整%%'
        OR session_summary LIKE '%%评测覆盖不全%%'
    )
"""


def run_backfill(*, apply: bool = False) -> dict[str, int]:
    db = Database(load_config())
    try:
        with db.transaction() as conn:
            rows = conn.execute(
                f"""
                SELECT model,
                       COUNT(*)::INT AS total_rows,
                       COUNT(*) FILTER (WHERE is_latest)::INT AS latest_rows
                FROM public.eval_outputs
                WHERE {_PREDICATE_SQL}
                GROUP BY model
                ORDER BY model
                """
            ).fetchall()
            planned_total = sum(int(r["total_rows"]) for r in rows)
            planned_latest = sum(int(r["latest_rows"]) for r in rows)
            print(
                f"[backfill_eval_coverage] mode={'APPLY' if apply else 'DRY-RUN'} "
                f"planned_total={planned_total} planned_latest={planned_latest}"
            )
            for r in rows:
                print(f"  model={r['model']} total={r['total_rows']} latest={r['latest_rows']}")

            updated = 0
            if apply and planned_total > 0:
                res = conn.execute(
                    f"""
                    UPDATE public.eval_outputs
                    SET eval_coverage = 'partial',
                        updated_at = now()
                    WHERE {_PREDICATE_SQL}
                    """
                )
                updated = int(res.rowcount or 0)
            return {"planned_total": planned_total, "planned_latest": planned_latest, "updated": updated}
    finally:
        db.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Backfill historical eval_outputs.eval_coverage='partial'")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--dry-run", action="store_true")
    group.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    res = run_backfill(apply=args.apply)
    print(f"[backfill_eval_coverage] done: {res}")


if __name__ == "__main__":
    main()
