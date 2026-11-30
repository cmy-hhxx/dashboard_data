"""PG 16 Read Source for `dynamic_bench`: Taxonomy + Evaluated Pool + Quality Gate + Dedup."""

from __future__ import annotations

import collections
from typing import Any

from .common import (
    SEV_ORDER,
    URL_ONLY_RE,
    TaxonomyMap,
    clean,
    iso_time,
    norm_question,
    parse_cluster_path,
    request_day,
    split_question,
)


def load_pg_taxonomy(conn, product: str, models: list[str]) -> TaxonomyMap:
    """Load current cluster node names (`level` 1..4) from `cluster_trees` + `cluster_nodes`."""
    tax = TaxonomyMap()
    rows = conn.execute(
        """
        SELECT n.level, n.code, n.name_zh
        FROM public.cluster_nodes n
        JOIN public.cluster_trees t ON t.tree_id = n.tree_id
        WHERE t.product = %s AND t.model = ANY(%s) AND t.is_current = TRUE
        ORDER BY t.tree_id ASC, n.level ASC, n.sort_order ASC
        """,
        (product, models),
    ).fetchall()
    for r in rows:
        lvl = int(r["level"])
        code = clean(r["code"]).strip()
        name = clean(r["name_zh"]).strip()
        if not code or not name:
            continue
        if lvl == 1:
            tax.l1.setdefault(code, name)
        elif lvl == 2:
            tax.l2.setdefault(code, name)
            if "." in code:
                tax.l2.setdefault(code.split(".")[-1], name)
        elif lvl >= 3:
            tax.leaf.setdefault(code, name)
    return tax


def load_pg_cases(
    conn,
    product: str,
    models: list[str],
    *,
    batch_size: int = 20000,
    real_users_only: bool = True,
) -> list[dict[str, Any]]:
    """Query evaluated non-deleted inputs with blobs + latest outputs + problems from PG.

    When `real_users_only=True` (default), joins `public.users` with `u.is_real = TRUE`
    to exclude test/internal/unrecognized accounts before quality gating and dedup.
    """
    user_join = "        JOIN public.users u ON u.user_id = i.user_id\n" if real_users_only else ""
    user_where = "          AND u.is_real = TRUE\n" if real_users_only else ""
    in_rows = conn.execute(
        f"""
        SELECT i.input_id, i.model, i.trace_id, i.session_id, i.request_time, i.biz_day,
               i.question_text, i.session_round, i.turn_index, i.total_tokens, i.input_tokens,
               i.tool_count, i.latency_ms, i.source, i.extra AS input_extra,
               o.output_id, o.max_severity, o.problem_count
        FROM public.eval_inputs i
        JOIN public.eval_outputs o ON o.input_id = i.input_id AND o.is_latest = TRUE
{user_join}        WHERE i.product = %s
          AND NOT i.is_deleted
          AND i.eval_status = 'evaluated'
          AND i.has_input_blob = TRUE
          AND i.model = ANY(%s)
{user_where}        ORDER BY i.model ASC, i.input_id ASC
        """,
        (product, models),
    ).fetchall()

    probs_by_oid: dict[int, list[dict[str, Any]]] = collections.defaultdict(list)
    oids = [int(r["output_id"]) for r in in_rows if r["output_id"] is not None]
    for start in range(0, len(oids), max(1, int(batch_size))):
        chunk = oids[start : start + batch_size]
        p_rows = conn.execute(
            """
            SELECT output_id, turn_index, problem_index, severity, label,
                   component, component_family, cluster_code, l1_stage, l2_mechanism
            FROM public.eval_problems
            WHERE output_id = ANY(%s)
            ORDER BY output_id ASC, turn_index ASC, problem_index ASC
            """,
            (chunk,),
        ).fetchall()
        for pr in p_rows:
            probs_by_oid[int(pr["output_id"])].append(dict(pr))

    cases: list[dict[str, Any]] = []
    for r in in_rows:
        ex = r["input_extra"] if isinstance(r["input_extra"], dict) else {}
        q, qfull = split_question(r["question_text"])
        rt = iso_time(r["request_time"])
        bday = request_day(r["biz_day"]) or request_day(rt)
        sround = int(r["session_round"] or 0) or int(r["turn_index"] or 0) or 1
        oid = int(r["output_id"])
        raw_probs = probs_by_oid.get(oid, [])
        norm_probs: list[dict[str, Any]] = []
        for p in raw_probs:
            sev = clean(p.get("severity")).strip().upper()
            if sev not in SEV_ORDER:
                continue
            norm_probs.append(
                {
                    "turn_index": int(p.get("turn_index") or 0),
                    "index": int(p.get("problem_index") or 0),
                    "severity": sev,
                    "label": clean(p.get("label")),
                    "component": clean(p.get("component")),
                    "component_family": clean(p.get("component_family")),
                    "cluster_code": clean(p.get("cluster_code")).strip(),
                    "l1_stage": clean(p.get("l1_stage")).strip(),
                    "l2_mechanism": clean(p.get("l2_mechanism")).strip(),
                }
            )
        cases.append(
            {
                "input_id": int(r["input_id"]),
                "output_id": oid,
                "model": clean(r["model"]).strip(),
                "trace_id": clean(r["trace_id"]).strip(),
                "session_id": clean(r["session_id"]).strip(),
                "question": q,
                "question_full": qfull,
                "norm_q": norm_question(q),
                "request_time": rt,
                "day": bday,
                "batch_id": clean(ex.get("batch_id")) or bday,
                "group": clean(ex.get("group")) or clean(r["source"]) or "0_daily_eval",
                "session_round": sround,
                "turn_index": int(r["turn_index"] or 1),
                "turn": "multi" if sround > 1 else "single",
                "total_tokens": int(r["total_tokens"] or 0),
                "input_tokens": int(r["input_tokens"] or 0),
                "tool_count": int(r["tool_count"] or 0),
                "latency_ms": float(r["latency_ms"] or 0.0),
                "recalled_from": clean(ex.get("recalled_from")),
                "source": clean(r["source"]),
                "max_severity": clean(r["max_severity"]).strip().upper(),
                "problems": norm_probs,
                "dup_count": 1,
                "worst": "",
                "l1": "",
                "l2": "",
                "l3": "",
                "primary_cluster": "",
            }
        )
    return cases


def resolve_and_filter_cases(cases: list[dict[str, Any]], stats: collections.Counter | None = None) -> list[dict[str, Any]]:
    """Keep GOLD traces and defect traces whose every problem has a valid L3/L4 `cluster_code`."""
    st = stats if stats is not None else collections.Counter()
    keep: list[dict[str, Any]] = []
    for c in cases:
        probs = c.get("problems") or []
        if not probs:
            if c.get("max_severity") and c["max_severity"] != "GOLD":
                # Defective output lacking problem items cannot be explained reliably.
                st["join_failed_dropped"] += 1
                continue
            c["worst"] = ""
            c["l1"] = c["l2"] = c["l3"] = c["primary_cluster"] = ""
            keep.append(c)
            continue

        all_clustered = True
        for p in probs:
            parsed = parse_cluster_path(p.get("cluster_code"))
            if parsed is None:
                st["join_miss"] += 1
                all_clustered = False
                continue
            st["join_ok"] += 1
            l1, l2, l3, full = parsed
            p["l1"] = l1
            p["l2"] = l2
            p["path"] = full
            p["l3"] = l3
            p["path_source"] = "join"

        if not all_clustered:
            st["join_failed_dropped"] += 1
            continue

        primary = min(probs, key=lambda p: (SEV_ORDER[p["severity"]], p["turn_index"], p["index"]))
        c["worst"] = primary["severity"]
        c["l1"] = primary["l1"]
        c["l2"] = primary["l2"]
        c["l3"] = primary["l3"]
        c["primary_cluster"] = primary["path"]
        keep.append(c)
    return keep


def _better(a: dict[str, Any], b: dict[str, Any]) -> bool:
    ta = a.get("request_time") or "9999"
    tb = b.get("request_time") or "9999"
    if ta != tb:
        return ta < tb
    la, lb = len(a.get("problems") or ()), len(b.get("problems") or ())
    if la != lb:
        return la > lb
    sa, sb = SEV_ORDER.get(a.get("worst") or "", 9), SEV_ORDER.get(b.get("worst") or "", 9)
    if sa != sb:
        return sa < sb
    return (a.get("trace_id") or "") < (b.get("trace_id") or "")


def dedupe_and_gate(
    cases: list[dict[str, Any]],
    *,
    long_tokens: int = 65536,
    min_question_chars: int = 6,
    drop_low_quality: bool = True,
    stats: collections.Counter | None = None,
) -> list[dict[str, Any]]:
    """Apply quality gate + `(model, norm_q, turn)` dedup matching `bench_module`."""
    st = stats if stats is not None else collections.Counter()
    best: dict[tuple[str, str, str], dict[str, Any]] = {}
    for raw_c in cases:
        c = dict(raw_c)
        nq = c.get("norm_q") or norm_question(c.get("question"))
        c["norm_q"] = nq
        if not nq:
            st["empty_question"] += 1
            continue
        sround = int(c.get("session_round") or 1)
        multi = sround > 1
        c["turn"] = "multi" if multi else "single"
        if drop_low_quality and not multi:
            if len(nq) < min_question_chars:
                st["q_too_short"] += 1
                continue
            if URL_ONLY_RE.match(c.get("question") or ""):
                st["q_url_only"] += 1
                continue
        elif multi and len(nq) < min_question_chars:
            c["short_followup"] = True
            st["q_short_followup_kept"] += 1

        c["long"] = int(c.get("total_tokens") or 0) >= long_tokens
        day = c.get("day") or request_day(c.get("request_time"))
        c["day"] = day
        grp = c.get("group") or ""
        if not day or not grp:
            st["meta_incomplete_dropped"] += 1
            continue
        c["dup_count"] = 1

        key = (c["model"], nq, c["turn"])
        cur = best.get(key)
        if cur is None:
            best[key] = c
        elif _better(c, cur):
            c["dup_count"] = cur["dup_count"] + 1
            best[key] = c
        else:
            cur["dup_count"] += 1

    st["cases_dedup"] = len(best)
    st["dup_collapsed"] = sum(c["dup_count"] - 1 for c in best.values())
    return sorted(best.values(), key=lambda c: (c["model"], c["trace_id"]))
