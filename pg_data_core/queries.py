"""Standardized read/query SDK for dashboards, 5003 services, and status consumers (`pg_data_core.queries`)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any

from .core import DataCore, _parse_iso_day, _strict_int


def _clean_list(vals: list[str] | None) -> list[str] | None:
    if not vals:
        return None
    cleaned = list(dict.fromkeys(str(v).strip() for v in vals if v is not None and str(v).strip()))
    return cleaned or None


def _iso_val(v: Any) -> Any:
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, date):
        return v.isoformat()
    return v


def _serialize_row(row: dict[str, Any]) -> dict[str, Any]:
    return {k: _iso_val(v) for k, v in row.items()}


class DataCoreQueries:
    """Unified read queries backed by PG 16 materialized views, indexes, and O(1) Zstd pread."""

    def __init__(self, dc: DataCore):
        self.dc = dc

    def query_overview(
        self,
        *,
        models: list[str] | None = None,
        biz_day_from: date | str | None = None,
        biz_day_to: date | str | None = None,
        source: str | None = None,
        is_real: bool | None = None,
        is_lost: bool | None = None,
        group_by: str = "day,model",
        realtime: bool = False,
        limit: int = 500,
    ) -> dict[str, Any]:
        """Aggregate daily overview metrics from `stats_daily_overview` or live base tables."""
        f_models = _clean_list(models)
        d_from = _parse_iso_day(biz_day_from, "biz_day_from")
        d_to = _parse_iso_day(biz_day_to, "biz_day_to")
        lim = max(1, min(_strict_int(limit, "limit"), 2000))
        gb = str(group_by or "day,model").strip().lower()
        gb_cols_map = {
            "none": [],
            "day": ["biz_day"],
            "model": ["model"],
            "source": ["source"],
            "day,model": ["biz_day", "model"],
            "model,day": ["biz_day", "model"],
        }
        if gb not in gb_cols_map:
            raise ValueError(f"Unsupported group_by={group_by!r}; allowed={sorted(gb_cols_map)}")
        gb_cols = gb_cols_map[gb]

        if realtime:
            clauses = ["NOT i.is_deleted"]
            params: list[Any] = []
            if f_models:
                clauses.append("i.model = ANY(%s)")
                params.append(f_models)
            if d_from is not None:
                clauses.append("i.biz_day >= %s")
                params.append(d_from)
            if d_to is not None:
                clauses.append("i.biz_day <= %s")
                params.append(d_to)
            if source:
                clauses.append("COALESCE(i.source, 'prelaunch') = %s")
                params.append(str(source).strip())
            if is_real is not None:
                clauses.append("COALESCE(u.is_real, FALSE) = %s")
                params.append(bool(is_real))
            if is_lost is not None:
                clauses.append("COALESCE(u.is_lost, FALSE) = %s")
                params.append(bool(is_lost))
            base_cte = f"""
                WITH base AS (
                    SELECT
                        i.biz_day,
                        i.model,
                        COALESCE(i.source, 'prelaunch') AS source,
                        COALESCE(u.is_real, FALSE) AS is_real,
                        COALESCE(u.is_lost, FALSE) AS is_lost,
                        COUNT(*)::BIGINT AS total_traces,
                        COUNT(*) FILTER (WHERE i.has_input_blob)::BIGINT AS blob_inputs,
                        COUNT(DISTINCT NULLIF(i.session_id, ''))::BIGINT AS unique_sessions,
                        COUNT(DISTINCT NULLIF(i.user_id, ''))::BIGINT AS unique_users,
                        COUNT(*) FILTER (WHERE i.eval_status = 'pending')::BIGINT AS pending_cnt,
                        COUNT(*) FILTER (WHERE i.eval_status = 'claimed')::BIGINT AS claimed_cnt,
                        COUNT(*) FILTER (WHERE i.eval_status = 'retrying')::BIGINT AS retrying_cnt,
                        COUNT(o.output_id)::BIGINT AS evaluated_cnt,
                        COUNT(*) FILTER (WHERE i.eval_status = 'failed')::BIGINT AS failed_cnt,
                        COUNT(*) FILTER (WHERE i.eval_status = 'skipped')::BIGINT AS skipped_cnt,
                        COUNT(*) FILTER (WHERE o.max_severity = 'GOLD')::BIGINT AS gold_cnt,
                        COUNT(*) FILTER (WHERE o.max_severity = 'P0')::BIGINT AS max_p0_cnt,
                        COUNT(*) FILTER (WHERE o.max_severity = 'P1')::BIGINT AS max_p1_cnt,
                        COUNT(*) FILTER (WHERE o.max_severity = 'P2')::BIGINT AS max_p2_cnt,
                        COUNT(*) FILTER (WHERE o.max_severity = 'P3')::BIGINT AS max_p3_cnt,
                        COUNT(*) FILTER (WHERE o.max_severity = 'P4')::BIGINT AS max_p4_cnt,
                        COALESCE(SUM(o.problem_count), 0)::BIGINT AS prob_total_cnt,
                        COALESCE(SUM(o.p0_cnt), 0)::BIGINT AS prob_p0_cnt,
                        COALESCE(SUM(o.p1_cnt), 0)::BIGINT AS prob_p1_cnt,
                        COALESCE(SUM(o.p2_cnt), 0)::BIGINT AS prob_p2_cnt,
                        COALESCE(SUM(o.p3_cnt), 0)::BIGINT AS prob_p3_cnt,
                        COALESCE(SUM(o.p4_cnt), 0)::BIGINT AS prob_p4_cnt,
                        COALESCE(SUM(pc.clustered_cnt), 0)::BIGINT AS clustered_prob_cnt,
                        COUNT(*) FILTER (WHERE hr.has_hr_attr)::BIGINT AS hr_attr_cnt,
                        COUNT(*) FILTER (WHERE hr.has_hr_compact)::BIGINT AS hr_compact_cnt,
                        COUNT(*) FILTER (WHERE i.category_status = 'done')::BIGINT AS cat_done_cnt
                    FROM public.eval_inputs i
                    LEFT JOIN public.users u ON u.user_id = i.user_id
                    LEFT JOIN public.eval_outputs o ON o.input_id = i.input_id AND o.is_latest = TRUE
                    LEFT JOIN LATERAL (
                        SELECT COUNT(*) FILTER (WHERE cluster_code IS NOT NULL) AS clustered_cnt
                        FROM public.eval_problems WHERE output_id = o.output_id
                    ) pc ON o.output_id IS NOT NULL
                    LEFT JOIN LATERAL (
                        SELECT
                            BOOL_OR(target_kind = 'attribution' AND status = 'done') AS has_hr_attr,
                            BOOL_OR(target_kind = 'compact' AND status = 'done') AS has_hr_compact
                        FROM public.human_read_overlays WHERE output_id = o.output_id
                    ) hr ON o.output_id IS NOT NULL
                    WHERE {' AND '.join(clauses)}
                    GROUP BY i.biz_day, i.model, COALESCE(i.source, 'prelaunch'),
                             COALESCE(u.is_real, FALSE), COALESCE(u.is_lost, FALSE)
                )
            """
        else:
            clauses = ["TRUE"]
            params = []
            if f_models:
                clauses.append("model = ANY(%s)")
                params.append(f_models)
            if d_from is not None:
                clauses.append("biz_day >= %s")
                params.append(d_from)
            if d_to is not None:
                clauses.append("biz_day <= %s")
                params.append(d_to)
            if source:
                clauses.append("source = %s")
                params.append(str(source).strip())
            if is_real is not None:
                clauses.append("is_real = %s")
                params.append(bool(is_real))
            if is_lost is not None:
                clauses.append("is_lost = %s")
                params.append(bool(is_lost))
            base_cte = f"WITH base AS (SELECT *, 0::BIGINT AS retrying_cnt FROM public.stats_daily_overview WHERE {' AND '.join(clauses)})"

        agg_cols = """
            COALESCE(SUM(total_traces), 0)::BIGINT AS total_traces,
            COALESCE(SUM(blob_inputs), 0)::BIGINT AS blob_inputs,
            COALESCE(SUM(unique_sessions), 0)::BIGINT AS unique_sessions,
            COALESCE(SUM(unique_users), 0)::BIGINT AS unique_users,
            COALESCE(SUM(pending_cnt), 0)::BIGINT AS pending_cnt,
            COALESCE(SUM(claimed_cnt), 0)::BIGINT AS claimed_cnt,
            COALESCE(SUM(retrying_cnt), 0)::BIGINT AS retrying_cnt,
            COALESCE(SUM(evaluated_cnt), 0)::BIGINT AS evaluated_cnt,
            COALESCE(SUM(failed_cnt), 0)::BIGINT AS failed_cnt,
            COALESCE(SUM(skipped_cnt), 0)::BIGINT AS skipped_cnt,
            COALESCE(SUM(evaluated_cnt)::DOUBLE PRECISION / NULLIF(SUM(total_traces), 0), 0.0) AS eval_coverage_rate,
            COALESCE(SUM(gold_cnt), 0)::BIGINT AS gold_cnt,
            COALESCE(SUM(max_p0_cnt), 0)::BIGINT AS max_p0_cnt,
            COALESCE(SUM(max_p1_cnt), 0)::BIGINT AS max_p1_cnt,
            COALESCE(SUM(max_p2_cnt), 0)::BIGINT AS max_p2_cnt,
            COALESCE(SUM(max_p3_cnt), 0)::BIGINT AS max_p3_cnt,
            COALESCE(SUM(max_p4_cnt), 0)::BIGINT AS max_p4_cnt,
            COALESCE(SUM(prob_total_cnt), 0)::BIGINT AS prob_total_cnt,
            COALESCE(SUM(prob_p0_cnt), 0)::BIGINT AS prob_p0_cnt,
            COALESCE(SUM(prob_p1_cnt), 0)::BIGINT AS prob_p1_cnt,
            COALESCE(SUM(prob_p2_cnt), 0)::BIGINT AS prob_p2_cnt,
            COALESCE(SUM(prob_p3_cnt), 0)::BIGINT AS prob_p3_cnt,
            COALESCE(SUM(prob_p4_cnt), 0)::BIGINT AS prob_p4_cnt,
            COALESCE(SUM(clustered_prob_cnt), 0)::BIGINT AS clustered_prob_cnt,
            COALESCE(SUM(clustered_prob_cnt)::DOUBLE PRECISION / NULLIF(SUM(prob_total_cnt), 0), 0.0) AS cluster_rate,
            COALESCE(SUM(hr_attr_cnt), 0)::BIGINT AS hr_attr_cnt,
            COALESCE(SUM(hr_compact_cnt), 0)::BIGINT AS hr_compact_cnt,
            COALESCE(SUM(hr_attr_cnt)::DOUBLE PRECISION / NULLIF(SUM(evaluated_cnt), 0), 0.0) AS hr_rate,
            COALESCE(SUM(cat_done_cnt), 0)::BIGINT AS cat_done_cnt,
            COALESCE(SUM(cat_done_cnt)::DOUBLE PRECISION / NULLIF(SUM(total_traces), 0), 0.0) AS cat_backfill_rate
        """

        with self.dc.db.connection() as conn:
            totals_row = conn.execute(f"{base_cte} SELECT {agg_cols} FROM base", params).fetchone()
            rows: list[dict[str, Any]] = []
            if gb_cols:
                sel_gb = ", ".join(gb_cols)
                order_col = "biz_day DESC" if "biz_day" in gb_cols else f"{gb_cols[0]} ASC"
                qrows = conn.execute(
                    f"""
                    {base_cte}
                    SELECT {sel_gb}, {agg_cols}
                    FROM base
                    GROUP BY {sel_gb}
                    ORDER BY {order_col}
                    LIMIT %s
                    """,
                    [*params, lim],
                ).fetchall()
                rows = [_serialize_row(dict(r)) for r in qrows]
        return {
            "realtime": bool(realtime),
            "group_by": gb,
            "totals": _serialize_row(dict(totals_row)) if totals_row else {},
            "rows": rows,
        }

    def query_intents(
        self,
        *,
        models: list[str] | None = None,
        biz_day_from: date | str | None = None,
        biz_day_to: date | str | None = None,
        taxonomy_version: str | None = None,
        task_category: str | None = None,
        limit: int = 500,
    ) -> dict[str, Any]:
        """Query intent distribution from `stats_daily_intent`."""
        f_models = _clean_list(models)
        d_from = _parse_iso_day(biz_day_from, "biz_day_from")
        d_to = _parse_iso_day(biz_day_to, "biz_day_to")
        lim = max(1, min(_strict_int(limit, "limit"), 2000))

        clauses = ["TRUE"]
        params: list[Any] = []
        if f_models:
            clauses.append("model = ANY(%s)")
            params.append(f_models)
        if d_from is not None:
            clauses.append("biz_day >= %s")
            params.append(d_from)
        if d_to is not None:
            clauses.append("biz_day <= %s")
            params.append(d_to)
        if taxonomy_version:
            clauses.append("taxonomy_version = %s")
            params.append(str(taxonomy_version).strip())
        if task_category:
            clauses.append("task_category = %s")
            params.append(str(task_category).strip())

        with self.dc.db.connection() as conn:
            rows = conn.execute(
                f"""
                SELECT
                    model,
                    task_category,
                    subtask_category,
                    taxonomy_version,
                    SUM(input_cnt)::BIGINT AS input_cnt,
                    SUM(evaluated_cnt)::BIGINT AS evaluated_cnt,
                    SUM(gold_cnt)::BIGINT AS gold_cnt,
                    SUM(max_p0_cnt)::BIGINT AS max_p0_cnt,
                    SUM(max_p1_cnt)::BIGINT AS max_p1_cnt,
                    SUM(max_p2_cnt)::BIGINT AS max_p2_cnt,
                    SUM(max_p3_cnt)::BIGINT AS max_p3_cnt,
                    SUM(max_p4_cnt)::BIGINT AS max_p4_cnt,
                    SUM(prob_total_cnt)::BIGINT AS prob_total_cnt,
                    SUM(prob_p0_cnt)::BIGINT AS prob_p0_cnt,
                    SUM(prob_p1_cnt)::BIGINT AS prob_p1_cnt,
                    SUM(prob_p2_cnt)::BIGINT AS prob_p2_cnt,
                    SUM(prob_p3_cnt)::BIGINT AS prob_p3_cnt,
                    SUM(prob_p4_cnt)::BIGINT AS prob_p4_cnt
                FROM public.stats_daily_intent
                WHERE {' AND '.join(clauses)}
                GROUP BY model, task_category, subtask_category, taxonomy_version
                ORDER BY SUM(input_cnt) DESC
                LIMIT %s
                """,
                [*params, lim],
            ).fetchall()
        return {"rows": [_serialize_row(dict(r)) for r in rows]}

    def query_clusters(
        self,
        *,
        models: list[str] | None = None,
        biz_day_from: date | str | None = None,
        biz_day_to: date | str | None = None,
        l1_stage: str | None = None,
        l2_mechanism: str | None = None,
        l3_leaf: str | None = None,
        component: str | None = None,
        severity: str | None = None,
        group_by: str = "l3",
        limit: int = 500,
    ) -> dict[str, Any]:
        """Query clustered problem breakdown from `stats_daily_cluster` with Chinese node labels."""
        f_models = _clean_list(models)
        d_from = _parse_iso_day(biz_day_from, "biz_day_from")
        d_to = _parse_iso_day(biz_day_to, "biz_day_to")
        lim = max(1, min(_strict_int(limit, "limit"), 2000))
        gb = str(group_by or "l3").strip().lower()
        gb_cols_map = {
            "l1": ["model", "l1_stage"],
            "l2": ["model", "l1_stage", "l2_mechanism"],
            "l3": ["model", "l1_stage", "l2_mechanism", "l3_leaf"],
            "l4": ["model", "l1_stage", "l2_mechanism", "l3_leaf", "l4_subleaf"],
            "component": ["model", "component"],
            "day": ["biz_day", "model", "l1_stage"],
        }
        if gb not in gb_cols_map:
            raise ValueError(f"Unsupported group_by={group_by!r}; allowed={sorted(gb_cols_map)}")
        gb_cols = gb_cols_map[gb]

        clauses = ["TRUE"]
        params: list[Any] = []
        if f_models:
            clauses.append("model = ANY(%s)")
            params.append(f_models)
        if d_from is not None:
            clauses.append("biz_day >= %s")
            params.append(d_from)
        if d_to is not None:
            clauses.append("biz_day <= %s")
            params.append(d_to)
        for col, val in (
            ("l1_stage", l1_stage),
            ("l2_mechanism", l2_mechanism),
            ("l3_leaf", l3_leaf),
            ("component", component),
            ("severity", severity),
        ):
            if val:
                clauses.append(f"{col} = %s")
                params.append(str(val).strip())

        sel_gb = ", ".join(gb_cols)
        with self.dc.db.connection() as conn:
            rows = conn.execute(
                f"""
                SELECT
                    {sel_gb},
                    SUM(problem_cnt)::BIGINT AS problem_cnt,
                    SUM(unique_traces)::BIGINT AS unique_traces,
                    SUM(unique_sessions)::BIGINT AS unique_sessions,
                    SUM(problem_cnt) FILTER (WHERE severity = 'P0')::BIGINT AS p0_cnt,
                    SUM(problem_cnt) FILTER (WHERE severity = 'P1')::BIGINT AS p1_cnt,
                    SUM(problem_cnt) FILTER (WHERE severity = 'P2')::BIGINT AS p2_cnt,
                    SUM(problem_cnt) FILTER (WHERE severity = 'P3')::BIGINT AS p3_cnt,
                    SUM(problem_cnt) FILTER (WHERE severity = 'P4')::BIGINT AS p4_cnt
                FROM public.stats_daily_cluster
                WHERE {' AND '.join(clauses)}
                GROUP BY {sel_gb}
                ORDER BY SUM(problem_cnt) DESC
                LIMIT %s
                """,
                [*params, lim],
            ).fetchall()

            node_names: dict[tuple[str, str], str] = {}
            for nr in conn.execute(
                """
                SELECT ct.model, cn.code, cn.name_zh
                FROM public.cluster_nodes cn
                JOIN public.cluster_trees ct ON ct.tree_id = cn.tree_id
                WHERE ct.product = %s AND ct.is_current = TRUE
                """,
                (self.dc.cfg.product,),
            ).fetchall():
                node_names[(str(nr["model"]), str(nr["code"]))] = str(nr["name_zh"])

        items: list[dict[str, Any]] = []
        for r in rows:
            d = _serialize_row(dict(r))
            m = str(d.get("model") or "")
            for lvl_col in ("l4_subleaf", "l3_leaf", "l2_mechanism", "l1_stage"):
                code = d.get(lvl_col)
                if code:
                    d[f"{lvl_col}_name"] = node_names.get((m, str(code)))
            items.append(d)
        return {"group_by": gb, "rows": items}

    def list_cluster_trees(
        self,
        *,
        model: str | None = None,
        current_only: bool = True,
        include_nodes: bool = False,
    ) -> list[dict[str, Any]]:
        """List published cluster trees and optional taxonomy nodes."""
        clauses = ["product = %s"]
        params: list[Any] = [self.dc.cfg.product]
        if model:
            clauses.append("model = %s")
            params.append(str(model).strip())
        if current_only:
            clauses.append("is_current = TRUE")

        with self.dc.db.connection() as conn:
            trows = conn.execute(
                f"""
                SELECT tree_id, product, model, version, release_tag, taxonomy_desc, is_current,
                       total_items, total_traces, total_sessions, leaf_count, verify_errors,
                       verify_mismatch, edge_flagged, data_cutoff, artifact_rel_dir, generated_at
                FROM public.cluster_trees
                WHERE {' AND '.join(clauses)}
                ORDER BY model ASC, generated_at DESC NULLS LAST, tree_id DESC
                """,
                params,
            ).fetchall()
            trees = [_serialize_row(dict(r)) for r in trows]
            if include_nodes and trees:
                tids = [int(t["tree_id"]) for t in trees]
                nrows = conn.execute(
                    """
                    SELECT tree_id, code, parent_code, level, sort_order, name_zh, name_en,
                           plain_desc, definition, legacy_code, mechanism, item_count,
                           trace_count, session_count, share, severity_dist, components, tags
                    FROM public.cluster_nodes
                    WHERE tree_id = ANY(%s)
                    ORDER BY tree_id, level, sort_order, code
                    """,
                    (tids,),
                ).fetchall()
                by_tree: dict[int, list[dict[str, Any]]] = {}
                for nr in nrows:
                    by_tree.setdefault(int(nr["tree_id"]), []).append(_serialize_row(dict(nr)))
                for t in trees:
                    t["nodes"] = by_tree.get(int(t["tree_id"]), [])
        return trees

    def query_traces(
        self,
        *,
        models: list[str] | None = None,
        biz_day_from: date | str | None = None,
        biz_day_to: date | str | None = None,
        source: str | None = None,
        is_real: bool | None = None,
        is_lost: bool | None = None,
        eval_status: str | None = None,
        is_attributed: bool | None = None,
        is_clustered: bool | None = None,
        has_human_read: bool | None = None,
        category_status: str | None = None,
        severities: list[str] | None = None,
        cluster_code: str | None = None,
        task_category: str | None = None,
        subtask_category: str | None = None,
        evaluator_version: str | None = None,
        user_ids: list[str] | None = None,
        trace_ids: list[str] | None = None,
        q: str | None = None,
        sort: str = "newest",
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Multi-dimensional paginated trace search for dashboards & downstream consumers."""
        lim = max(1, min(_strict_int(limit, "limit"), 200))
        off = max(0, _strict_int(offset, "offset"))
        d_from = _parse_iso_day(biz_day_from, "biz_day_from")
        d_to = _parse_iso_day(biz_day_to, "biz_day_to")
        f_models = _clean_list(models)
        f_sevs = _clean_list([s.upper() for s in (severities or [])])
        f_users = _clean_list(user_ids)
        f_tids = _clean_list(trace_ids)
        sort_norm = str(sort or "newest").strip().lower()
        order_map = {
            "newest": "i.biz_day DESC, i.input_id DESC",
            "oldest": "i.biz_day ASC, i.input_id ASC",
            "severity": (
                "CASE o.max_severity "
                "WHEN 'P0' THEN 0 WHEN 'P1' THEN 1 WHEN 'P2' THEN 2 "
                "WHEN 'P3' THEN 3 WHEN 'P4' THEN 4 WHEN 'GOLD' THEN 5 ELSE 6 END ASC, "
                "i.biz_day DESC, i.input_id DESC"
            ),
        }
        if sort_norm not in order_map:
            raise ValueError(f"Unsupported sort={sort!r}; allowed={sorted(order_map)}")

        clauses = ["i.product = %s", "NOT i.is_deleted"]
        params: list[Any] = [self.dc.cfg.product]
        if f_models:
            clauses.append("i.model = ANY(%s)")
            params.append(f_models)
        if d_from is not None:
            clauses.append("i.biz_day >= %s")
            params.append(d_from)
        if d_to is not None:
            clauses.append("i.biz_day <= %s")
            params.append(d_to)
        if source:
            clauses.append("i.source = %s")
            params.append(str(source).strip())
        if is_real is not None:
            clauses.append("COALESCE(u.is_real, FALSE) = %s")
            params.append(bool(is_real))
        if is_lost is not None:
            clauses.append("COALESCE(u.is_lost, FALSE) = %s")
            params.append(bool(is_lost))
        if eval_status:
            clauses.append("i.eval_status = %s")
            params.append(str(eval_status).strip())
        if category_status:
            clauses.append("i.category_status = %s")
            params.append(str(category_status).strip())
        if is_attributed is True:
            clauses.append("o.output_id IS NOT NULL")
        elif is_attributed is False:
            clauses.append("o.output_id IS NULL")
        if is_clustered is True:
            clauses.append("o.output_id IS NOT NULL AND (o.problem_count = 0 OR COALESCE(pc.clustered_problems, 0) >= o.problem_count)")
        elif is_clustered is False:
            clauses.append("o.output_id IS NOT NULL AND o.problem_count > 0 AND COALESCE(pc.clustered_problems, 0) < o.problem_count")
        if has_human_read is True:
            clauses.append("COALESCE(hr.has_hr_attr, FALSE)")
        elif has_human_read is False:
            clauses.append("NOT COALESCE(hr.has_hr_attr, FALSE)")
        if f_sevs:
            clauses.append("o.max_severity = ANY(%s)")
            params.append(f_sevs)
        if cluster_code:
            cc = str(cluster_code).strip()
            clauses.append(
                "EXISTS (SELECT 1 FROM public.eval_problems ep WHERE ep.output_id = o.output_id "
                "AND (ep.cluster_code = %s OR ep.cluster_code LIKE %s))"
            )
            params.extend([cc, f"{cc}.%"])
        if task_category:
            clauses.append("i.task_category = %s")
            params.append(str(task_category).strip())
        if subtask_category:
            clauses.append("i.subtask_category = %s")
            params.append(str(subtask_category).strip())
        if evaluator_version:
            clauses.append("o.evaluator_version = %s")
            params.append(str(evaluator_version).strip())
        if f_users:
            clauses.append("i.user_id = ANY(%s)")
            params.append(f_users[:5000])
        if f_tids:
            clauses.append("i.trace_id = ANY(%s)")
            params.append(f_tids[:5000])
        if q and str(q).strip():
            clauses.append("i.question_text ILIKE %s")
            params.append(f"%{str(q).strip()[:200]}%")

        base_from = """
            FROM public.eval_inputs i
            LEFT JOIN public.users u ON u.user_id = i.user_id
            LEFT JOIN public.eval_outputs o ON o.input_id = i.input_id AND o.is_latest = TRUE
            LEFT JOIN LATERAL (
                SELECT COUNT(*) FILTER (WHERE p.cluster_code IS NOT NULL)::INT AS clustered_problems
                FROM public.eval_problems p WHERE p.output_id = o.output_id
            ) pc ON o.output_id IS NOT NULL
            LEFT JOIN LATERAL (
                SELECT
                    BOOL_OR(h.target_kind = 'attribution' AND h.status = 'done') AS has_hr_attr,
                    BOOL_OR(h.target_kind = 'compact' AND h.status = 'done') AS has_hr_compact
                FROM public.human_read_overlays h WHERE h.output_id = o.output_id
            ) hr ON o.output_id IS NOT NULL
        """
        where_sql = " AND ".join(clauses)
        with self.dc.db.connection() as conn:
            total = int(conn.execute(f"SELECT COUNT(*) AS cnt {base_from} WHERE {where_sql}", params).fetchone()["cnt"])
            rows = conn.execute(
                f"""
                SELECT
                    i.input_id, i.model, i.trace_id, i.session_id, i.user_id, i.biz_day, i.source,
                    i.request_time, i.question_text, i.is_multi_turn, i.session_round,
                    i.total_tokens, i.tool_count, i.latency_ms,
                    i.eval_status, i.eval_attempts, i.eval_error, i.is_deleted,
                    i.category_status, i.task_category, i.subtask_category, i.taxonomy_version,
                    COALESCE(u.is_real, FALSE) AS is_real,
                    COALESCE(u.is_lost, FALSE) AS is_lost,
                    o.output_id AS latest_output_id, o.evaluator_version, o.judge_model,
                    o.evaluated_at, o.max_severity, o.problem_count, o.summary,
                    COALESCE(pc.clustered_problems, 0) AS clustered_problems,
                    COALESCE(hr.has_hr_attr, FALSE) AS has_hr_attr,
                    COALESCE(hr.has_hr_compact, FALSE) AS has_hr_compact
                {base_from}
                WHERE {where_sql}
                ORDER BY {order_map[sort_norm]}
                LIMIT %s OFFSET %s
                """,
                [*params, lim, off],
            ).fetchall()

        items = []
        for r in rows:
            st = DataCore._format_trace_status_row(r)
            st.update(
                {
                    "request_time": _iso_val(r.get("request_time")),
                    "question_text": r.get("question_text"),
                    "is_multi_turn": bool(r.get("is_multi_turn")),
                    "session_round": int(r.get("session_round") or 1),
                    "total_tokens": r.get("total_tokens"),
                    "tool_count": int(r.get("tool_count") or 0),
                    "latency_ms": r.get("latency_ms"),
                    "is_real": bool(r.get("is_real")),
                    "is_lost": bool(r.get("is_lost")),
                    "summary": r.get("summary"),
                }
            )
            items.append(st)
        return {"total": total, "limit": lim, "offset": off, "items": items}

    def query_speed(
        self,
        *,
        hours: int = 48,
        bucket_minutes: int = 15,
        models: list[str] | None = None,
    ) -> dict[str, Any]:
        """Bucketed evaluation & clustering throughput telemetry for speed monitor."""
        hrs = max(1, min(_strict_int(hours, "hours"), 720))
        bmin = max(1, min(_strict_int(bucket_minutes, "bucket_minutes"), 1440))
        f_models = _clean_list(models)
        since = datetime.now(timezone.utc) - timedelta(hours=hrs)
        bsec = bmin * 60

        eval_filter = " AND model = ANY(%s)" if f_models else ""
        eval_params: list[Any] = [bsec, bsec, since] + ([f_models] if f_models else [])
        cl_params: list[Any] = [bsec, bsec, since] + ([f_models] if f_models else [])

        with self.dc.db.connection() as conn:
            eval_rows = conn.execute(
                f"""
                SELECT
                    to_timestamp(floor(extract(epoch FROM evaluated_at) / %s) * %s) AT TIME ZONE 'UTC' AS bucket,
                    model,
                    COUNT(*)::BIGINT AS evaluated_traces,
                    COALESCE(SUM(problem_count), 0)::BIGINT AS problems,
                    AVG(eval_duration_ms)::DOUBLE PRECISION AS avg_duration_ms
                FROM public.eval_outputs
                WHERE is_latest = TRUE AND evaluated_at >= %s{eval_filter}
                GROUP BY 1, 2
                ORDER BY 1 ASC, 2 ASC
                """,
                eval_params,
            ).fetchall()

            cl_rows = conn.execute(
                f"""
                SELECT
                    to_timestamp(floor(extract(epoch FROM clustered_at) / %s) * %s) AT TIME ZONE 'UTC' AS bucket,
                    model,
                    COUNT(*)::BIGINT AS clustered_problems
                FROM public.eval_problems
                WHERE clustered_at >= %s{eval_filter}
                GROUP BY 1, 2
                ORDER BY 1 ASC, 2 ASC
                """,
                cl_params,
            ).fetchall()

        return {
            "hours": hrs,
            "bucket_minutes": bmin,
            "since": since.isoformat(),
            "eval_buckets": [_serialize_row(dict(r)) for r in eval_rows],
            "cluster_buckets": [_serialize_row(dict(r)) for r in cl_rows],
        }

    def read_enriched_detail(
        self,
        *,
        input_id: int | None = None,
        model: str | None = None,
        trace_id: str | None = None,
        text_mode: str = "raw",
        include_blobs: bool = True,
    ) -> dict[str, Any]:
        """Read trace detail with optional Zstd blobs + full lifecycle status + clustered problems."""
        if input_id is None:
            m = str(model or "").strip()
            t = str(trace_id or "").strip()
            if not m or not t:
                raise ValueError("input_id or (model, trace_id) is required")
            with self.dc.db.connection() as conn:
                row = conn.execute(
                    "SELECT input_id FROM public.eval_inputs WHERE product=%s AND model=%s AND trace_id=%s",
                    (self.dc.cfg.product, m, t),
                ).fetchone()
            if not row:
                raise KeyError(f"eval_inputs not found for ({m}, {t})")
            iid = int(row["input_id"])
        else:
            iid = _strict_int(input_id, "input_id")

        status_res = self.dc.batch_trace_statuses(input_ids=[iid], include_deleted=True)
        if not status_res["items"]:
            raise KeyError(f"eval_inputs.input_id={iid} not found")
        status_obj = status_res["items"][0]

        with self.dc.db.connection() as conn:
            probs = []
            if status_obj["latest_output_id"] is not None:
                prows = conn.execute(
                    """
                    SELECT problem_id, scope, turn_index, problem_index, severity, component,
                           component_family, label, evidence_count, located_count,
                           cluster_status, cluster_version, cluster_code,
                           l1_stage, l2_mechanism, l3_leaf, l4_subleaf, is_edge, tags, clustered_at
                    FROM public.eval_problems
                    WHERE output_id = %s
                    ORDER BY CASE WHEN scope = 'turn' THEN 0 ELSE 1 END, turn_index, problem_index
                    """,
                    (status_obj["latest_output_id"],),
                ).fetchall()
                probs = [_serialize_row(dict(pr)) for pr in prows]

        if include_blobs:
            detail = self.dc.read_daily_detail(iid, text_mode=text_mode)
        else:
            detail = {
                "input_id": iid,
                "output_id": status_obj["latest_output_id"],
                "model": status_obj["model"],
                "trace_id": status_obj["trace_id"],
                "biz_day": status_obj["biz_day"],
                "text_mode": "none",
            }
        detail["status"] = status_obj
        detail["problems"] = probs
        return detail
