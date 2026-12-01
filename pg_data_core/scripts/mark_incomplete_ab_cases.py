#!/usr/bin/env python3
"""Mark incomplete-coverage `ab_candidate_cases` as `failed (INCOMPLETE_EVAL_COVERAGE)` for retry-failed.

Preserves `input_file_id` / `trace_id` / targets so `POST /api/v1/internal-eval/runs/{run_id}/retry-failed`
re-evaluates those cases directly without re-running upstream inference.

Usage:
  PYTHONPATH=/opt/pg_data_core python3 -m pg_data_core.scripts.mark_incomplete_ab_cases --run-id version_20261127_aime_expert --dry-run
  PYTHONPATH=/opt/pg_data_core python3 -m pg_data_core.scripts.mark_incomplete_ab_cases --run-id version_20261127_aime_expert --apply
"""

from __future__ import annotations

import argparse
from psycopg.types.json import Jsonb

from pg_data_core.config import load_config
from pg_data_core.db import Database


def mark_incomplete(*, run_id: str, candidate_key: str | None = None, apply: bool = False) -> dict[str, int]:
    db = Database(load_config())
    try:
        with db.transaction() as conn:
            rrow = conn.execute(
                "SELECT round_id, round_key, status FROM public.ab_rounds WHERE round_key = %s",
                (run_id.strip(),),
            ).fetchone()
            if not rrow:
                raise SystemExit(f"ab_rounds.round_key={run_id!r} not found")
            round_id = int(rrow["round_id"])

            clauses = [
                "cc.round_id = %s",
                "cc.status IN ('ready', 'evaluated')",
                """(
                    cc.eval_coverage = 'partial'
                    OR (cc.extra->>'eval_coverage') = 'partial'
                    OR (cc.extra->>'attribution_summary') LIKE '%%评测覆盖不完整%%'
                    OR (cc.extra->>'attribution_summary') LIKE '%%评测覆盖不全%%'
                    OR (cc.extra->>'human_read_summary') LIKE '%%评测覆盖不完整%%'
                    OR (cc.extra->>'human_read_summary') LIKE '%%评测覆盖不全%%'
                )""",
            ]
            params: list[object] = [round_id]
            if candidate_key:
                clauses.append("c.candidate_key = %s")
                params.append(candidate_key.strip())

            hits = conn.execute(
                f"""
                SELECT cc.case_id, cc.candidate_id, c.candidate_key, t.case_key, cc.trace_id, cc.status,
                       cc.eval_coverage, LEFT(COALESCE(cc.extra->>'attribution_summary', ''), 120) AS summary_head
                FROM public.ab_candidate_cases cc
                JOIN public.ab_candidates c ON c.candidate_id = cc.candidate_id
                JOIN public.ab_targets t ON t.target_id = cc.target_id
                WHERE {' AND '.join(clauses)}
                ORDER BY c.candidate_idx ASC, cc.eq_index ASC
                """,
                params,
            ).fetchall()

            print(
                f"[mark_incomplete_ab_cases] mode={'APPLY' if apply else 'DRY-RUN'} "
                f"run_id={run_id} run_status={rrow['status']} matched={len(hits)}"
            )
            for h in hits[:15]:
                print(f"  {h['candidate_key']} {h['case_key']} ({h['status']}): {h['summary_head']}")
            if len(hits) > 15:
                print(f"  ... ({len(hits) - 15} more)")

            updated = 0
            events_inserted = 0
            err_msg = "历史存量评测覆盖不完整，已标记待重评（INCOMPLETE_EVAL_COVERAGE）"
            if apply and hits:
                case_ids = [int(h["case_id"]) for h in hits]
                conn.execute("DELETE FROM public.ab_candidate_problems WHERE case_id = ANY(%s)", (case_ids,))
                res = conn.execute(
                    """
                    UPDATE public.ab_candidate_cases
                    SET status = 'failed',
                        failed_stage = 'eval',
                        error_code = 'INCOMPLETE_EVAL_COVERAGE',
                        eval_coverage = 'partial',
                        is_gold = FALSE,
                        problem_count = 0,
                        max_severity = NULL,
                        p0_cnt = 0, p1_cnt = 0, p2_cnt = 0, p3_cnt = 0, p4_cnt = 0,
                        attr_file_id = NULL, attr_offset = NULL, attr_len = NULL,
                        hr_file_id = NULL, hr_offset = NULL, hr_len = NULL,
                        extra = (extra - 'human_read_summary' - 'human_read_status') || %s,
                        updated_at = now()
                    WHERE case_id = ANY(%s)
                    """,
                    (
                        Jsonb({"error_message": err_msg}),
                        case_ids,
                    ),
                )
                updated = int(res.rowcount or 0)
                conn.execute(
                    """
                    INSERT INTO public.ab_run_events(round_id, level, stage, event_type, error_code, message, details)
                    VALUES (%s, 'warn', 'eval', 'incomplete_coverage_marked_for_retry', 'INCOMPLETE_EVAL_COVERAGE', %s, %s)
                    """,
                    (
                        round_id,
                        f"已将 {updated} 条覆盖不全存量样本标记为 failed（INCOMPLETE_EVAL_COVERAGE），待 /retry-failed 重评",
                        Jsonb({"count": updated, "case_keys": [str(h["case_key"]) for h in hits]}),
                    ),
                )

            if apply:
                # Ensure every failed INCOMPLETE_EVAL_COVERAGE case has an unresolved per-case error event
                # so GET /runs/{run_id}/failures reflects them accurately.
                ev_clauses = [
                    "cc.round_id = %s",
                    "cc.status = 'failed'",
                    "cc.error_code = 'INCOMPLETE_EVAL_COVERAGE'",
                    """NOT EXISTS (
                        SELECT 1 FROM public.ab_run_events e
                        WHERE e.round_id = cc.round_id
                          AND e.candidate_id = cc.candidate_id
                          AND e.case_key = t.case_key
                          AND e.level = 'error'
                          AND e.error_code = 'INCOMPLETE_EVAL_COVERAGE'
                          AND NOT e.resolved
                    )""",
                ]
                ev_params: list[object] = [round_id]
                if candidate_key:
                    ev_clauses.append("c.candidate_key = %s")
                    ev_params.append(candidate_key.strip())
                missing_ev = conn.execute(
                    f"""
                    SELECT cc.candidate_id, t.case_key, cc.trace_id
                    FROM public.ab_candidate_cases cc
                    JOIN public.ab_candidates c ON c.candidate_id = cc.candidate_id
                    JOIN public.ab_targets t ON t.target_id = cc.target_id
                    WHERE {' AND '.join(ev_clauses)}
                    ORDER BY c.candidate_idx ASC, cc.eq_index ASC
                    """,
                    ev_params,
                ).fetchall()
                for m in missing_ev:
                    conn.execute(
                        """
                        INSERT INTO public.ab_run_events(
                            round_id, level, stage, candidate_id, case_key, event_type, error_code, message, resolved, details
                        )
                        VALUES (%s, 'error', 'eval', %s, %s, 'case_failed', 'INCOMPLETE_EVAL_COVERAGE', %s, FALSE, %s)
                        """,
                        (
                            round_id,
                            int(m["candidate_id"]),
                            str(m["case_key"]),
                            err_msg,
                            Jsonb({"trace_id": str(m["trace_id"] or "")}),
                        ),
                    )
                    events_inserted += 1

            return {"matched": len(hits), "updated": updated, "events_inserted": events_inserted}
    finally:
        db.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Mark incomplete-coverage AB cases as failed for retry-failed")
    parser.add_argument("--run-id", required=True, help="ab_rounds.round_key (e.g. version_20261127_aime_expert)")
    parser.add_argument("--candidate-key", default=None, help="Optional candidate_key scope")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--dry-run", action="store_true")
    group.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    res = mark_incomplete(run_id=args.run_id, candidate_key=args.candidate_key, apply=args.apply)
    print(f"[mark_incomplete_ab_cases] done: {res}")


if __name__ == "__main__":
    main()
