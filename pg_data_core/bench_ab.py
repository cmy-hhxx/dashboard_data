"""Dynamic Bench, Reference Answers, and 1..N Candidate AB Test storage (`pg_data_core.bench_ab`)."""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timezone
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from .core import DataCore, _parse_iso_day, _strict_int
from .models import (
    apply_human_read_delta,
    clean_str,
    extract_attribution_fields,
    extract_human_read_delta,
    parse_severity,
    parse_timestamp,
    parse_tri_bool,
    split_cluster_code,
    to_float_or_none,
    to_int_or_none,
    validate_model_name,
)
from .zst_pack import (
    ab_candidate_rel_path,
    append_frames_batch,
    compress_record_line,
    pread_json,
    reference_rel_path,
)

SAFE_KEY_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")
SEV_LABELS = ("GOLD", "P0", "P1", "P2", "P3", "P4")


def _iso(v: Any) -> Any:
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    return v


def _ser_row(r: dict[str, Any]) -> dict[str, Any]:
    return {k: _iso(v) for k, v in r.items()}


def _safe_key(val: str, name: str = "key") -> str:
    s = str(val or "").strip()
    if not s or not SAFE_KEY_RE.match(s):
        raise ValueError(f"Invalid {name}={val!r}; expected ^[A-Za-z0-9_.:-]+$")
    return s


class BenchABStore:
    """PG 16 + Multi-Frame Zstd store for Dynamic Bench, References, and Multi-Candidate AB rounds."""

    def __init__(self, dc: DataCore):
        self.dc = dc

    # ------------------------------------------------------------------ Dynamic Bench

    def list_benches(
        self,
        *,
        model: str | None = None,
        bench_type: str | None = None,
        include_frozen: bool = True,
    ) -> list[dict[str, Any]]:
        clauses = ["product = %s"]
        params: list[Any] = [self.dc.cfg.product]
        if model:
            clauses.append("model = %s")
            params.append(validate_model_name(model))
        if bench_type:
            clauses.append("bench_type = %s")
            params.append(str(bench_type).strip())
        if not include_frozen:
            clauses.append("NOT is_frozen")
        with self.dc.db.connection() as conn:
            rows = conn.execute(
                f"""
                SELECT bench_id, bench_key, product, model, bench_type, tier_size, version,
                       is_frozen, requested_count, actual_count, params, stats, built_at, created_at, updated_at
                FROM public.bench_sets
                WHERE {' AND '.join(clauses)}
                ORDER BY model ASC, bench_type ASC, tier_size ASC NULLS LAST, bench_id DESC
                """,
                params,
            ).fetchall()
        return [_ser_row(dict(r)) for r in rows]

    def get_bench(self, bench_key: str) -> dict[str, Any]:
        with self.dc.db.connection() as conn:
            row = conn.execute(
                """
                SELECT bench_id, bench_key, product, model, bench_type, tier_size, version,
                       is_frozen, requested_count, actual_count, params, stats, built_at, created_at, updated_at, extra
                FROM public.bench_sets
                WHERE bench_key = %s
                """,
                (str(bench_key).strip(),),
            ).fetchone()
        if not row:
            raise KeyError(f"bench_sets.bench_key={bench_key!r} not found")
        return _ser_row(dict(row))

    def list_bench_items(
        self,
        bench_key: str,
        *,
        min_tier: int | None = None,
        severity: str | None = None,
        stratum: str | None = None,
        turn_type: str | None = None,
        limit: int = 100,
        offset: int = 0,
        include_payload: bool = False,
    ) -> dict[str, Any]:
        lim = max(1, min(_strict_int(limit, "limit"), 1000))
        off = max(0, _strict_int(offset, "offset"))
        bench = self.get_bench(bench_key)
        bid = int(bench["bench_id"])

        clauses = ["bi.bench_id = %s"]
        params: list[Any] = [bid]
        if min_tier is not None:
            clauses.append("(bi.min_tier IS NOT NULL AND bi.min_tier <= %s)")
            params.append(_strict_int(min_tier, "min_tier"))
        if severity:
            clauses.append("COALESCE(o.max_severity, bi.severity) = %s")
            params.append(str(severity).strip().upper())
        if stratum:
            clauses.append("bi.stratum = %s")
            params.append(str(stratum).strip())
        if turn_type:
            clauses.append("bi.turn_type = %s")
            params.append(str(turn_type).strip())

        base_from = """
            FROM public.bench_items bi
            LEFT JOIN public.eval_inputs i ON i.input_id = bi.input_id AND NOT i.is_deleted
            LEFT JOIN public.eval_outputs o ON o.input_id = i.input_id AND o.is_latest = TRUE
            LEFT JOIN public.pack_files pf ON pf.file_id = i.input_file_id
        """
        where_sql = " AND ".join(clauses)
        with self.dc.db.connection() as conn:
            total = int(conn.execute(f"SELECT COUNT(*) AS cnt {base_from} WHERE {where_sql}", params).fetchone()["cnt"])
            rows = conn.execute(
                f"""
                SELECT bi.bench_item_id, bi.bench_id, bi.input_id, bi.trace_id, bi.session_id,
                       bi.rank, bi.min_tier, bi.stratum, bi.turn_type, bi.session_round,
                       COALESCE(o.max_severity, bi.severity) AS severity,
                       bi.severity AS snapshot_severity,
                       bi.dup_question_cnt,
                       COALESCE(NULLIF(i.question_text, ''), bi.question_text) AS question_text,
                       bi.primary_cluster, bi.extra,
                       i.task_category, i.subtask_category,
                       pf.rel_path AS in_path, i.input_offset, i.input_len
                {base_from}
                WHERE {where_sql}
                ORDER BY bi.rank ASC, bi.bench_item_id ASC
                LIMIT %s OFFSET %s
                """,
                [*params, lim, off],
            ).fetchall()

        items: list[dict[str, Any]] = []
        for r in rows:
            item = _ser_row(dict(r))
            in_path = item.pop("in_path", None)
            in_off = item.pop("input_offset", None)
            in_len = item.pop("input_len", None)
            if include_payload:
                if in_path and in_len:
                    try:
                        item["input"] = pread_json(self.dc.cfg.data_root / in_path, int(in_off or 0), int(in_len))
                    except Exception:  # noqa: BLE001
                        item["input"] = None
                else:
                    item["input"] = None
            items.append(item)
        return {"bench": bench, "total": total, "limit": lim, "offset": off, "items": items}

    def publish_bench(
        self,
        *,
        bench_key: str,
        model: str,
        bench_type: str,
        items: list[dict[str, Any]],
        tier_size: int | None = None,
        version: str = "1.0.0",
        is_frozen: bool = False,
        requested_count: int | None = None,
        params: dict[str, Any] | None = None,
        stats: dict[str, Any] | None = None,
        built_at: str | datetime | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Atomically upsert a dynamic `bench_sets` entry and replace its `bench_items`."""
        bkey = _safe_key(bench_key, "bench_key")
        norm_model = validate_model_name(model)
        btype = str(bench_type or "").strip()
        if btype not in ("pool", "tier", "long", "frozen", "curated", "ab_snapshot"):
            raise ValueError(f"Unsupported bench_type={bench_type!r}")
        if not isinstance(items, list):
            raise ValueError("items must be a list")

        seen: dict[str, dict[str, Any]] = {}
        for idx, raw in enumerate(items, 1):
            if not isinstance(raw, dict):
                raise ValueError("each bench item must be an object")
            tid = clean_str(raw.get("trace_id"))
            if not tid:
                raise ValueError("each bench item requires trace_id")
            sev = clean_str(raw.get("severity"))
            if sev and sev.upper() != "GOLD":
                sev = parse_severity(sev) or sev.upper()
            elif sev:
                sev = "GOLD"
            seen[tid] = {
                "input_id": to_int_or_none(raw.get("input_id")),
                "trace_id": tid,
                "session_id": clean_str(raw.get("session_id")),
                "rank": to_int_or_none(raw.get("rank")) or idx,
                "min_tier": to_int_or_none(raw.get("min_tier")),
                "stratum": clean_str(raw.get("stratum")),
                "turn_type": clean_str(raw.get("turn_type") or raw.get("turn")),
                "session_round": to_int_or_none(raw.get("session_round")),
                "severity": sev,
                "dup_question_cnt": max(1, to_int_or_none(raw.get("dup_question_cnt")) or 1),
                "question_text": clean_str(raw.get("question_text") or raw.get("question")),
                "primary_cluster": clean_str(raw.get("primary_cluster")),
                "extra": raw.get("extra") if isinstance(raw.get("extra"), dict) else {},
            }

        dedup_items = list(seen.values())
        built_dt = parse_timestamp(built_at) or datetime.now(timezone.utc)

        with self.dc.db.transaction() as conn:
            row = conn.execute(
                """
                INSERT INTO public.bench_sets(
                    bench_key, product, model, bench_type, tier_size, version, is_frozen,
                    requested_count, actual_count, params, stats, built_at, extra
                )
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (bench_key) DO UPDATE SET
                    model = EXCLUDED.model,
                    bench_type = EXCLUDED.bench_type,
                    tier_size = EXCLUDED.tier_size,
                    version = EXCLUDED.version,
                    is_frozen = EXCLUDED.is_frozen,
                    requested_count = EXCLUDED.requested_count,
                    actual_count = EXCLUDED.actual_count,
                    params = EXCLUDED.params,
                    stats = EXCLUDED.stats,
                    built_at = EXCLUDED.built_at,
                    extra = EXCLUDED.extra,
                    updated_at = now()
                RETURNING bench_id
                """,
                (
                    bkey,
                    self.dc.cfg.product,
                    norm_model,
                    btype,
                    to_int_or_none(tier_size),
                    str(version or "1.0.0"),
                    bool(is_frozen),
                    to_int_or_none(requested_count),
                    len(dedup_items),
                    Jsonb(params or {}),
                    Jsonb(stats or {}),
                    built_dt,
                    Jsonb(extra or {}),
                ),
            ).fetchone()
            bench_id = int(row["bench_id"])

            tids = [it["trace_id"] for it in dedup_items if it["input_id"] is None]
            input_map: dict[str, int] = {}
            if tids:
                for ir in conn.execute(
                    "SELECT trace_id, input_id FROM public.eval_inputs WHERE product=%s AND model=%s AND trace_id = ANY(%s)",
                    (self.dc.cfg.product, norm_model, tids),
                ).fetchall():
                    input_map[str(ir["trace_id"])] = int(ir["input_id"])

            conn.execute("DELETE FROM public.bench_items WHERE bench_id = %s", (bench_id,))
            linked = 0
            if dedup_items:
                with conn.cursor().copy(
                    """
                    COPY public.bench_items(
                        bench_id, input_id, trace_id, session_id, rank, min_tier, stratum,
                        turn_type, session_round, severity, dup_question_cnt, question_text, primary_cluster, extra
                    ) FROM STDIN
                    """
                ) as cp:
                    for it in dedup_items:
                        iid = it["input_id"] if it["input_id"] is not None else input_map.get(it["trace_id"])
                        if iid is not None:
                            linked += 1
                        cp.write_row(
                            (
                                bench_id,
                                iid,
                                it["trace_id"],
                                it["session_id"],
                                it["rank"],
                                it["min_tier"],
                                it["stratum"],
                                it["turn_type"],
                                it["session_round"],
                                it["severity"],
                                it["dup_question_cnt"],
                                it["question_text"],
                                it["primary_cluster"],
                                json.dumps(it["extra"], ensure_ascii=False),
                            )
                        )
        return {
            "bench_id": bench_id,
            "bench_key": bkey,
            "model": norm_model,
            "bench_type": btype,
            "actual_count": len(dedup_items),
            "linked_inputs": linked,
        }

    # ------------------------------------------------------------------ Reference Answers

    def list_references(
        self,
        *,
        input_id: int | None = None,
        trace_id: str | None = None,
        question_hash: str | None = None,
        ref_type: str | None = None,
        active_only: bool = True,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        lim = max(1, min(_strict_int(limit, "limit"), 1000))
        clauses = ["TRUE"]
        params: list[Any] = []
        if active_only:
            clauses.append("r.is_active = TRUE")
        if input_id is not None:
            clauses.append("r.input_id = %s")
            params.append(_strict_int(input_id, "input_id"))
        if trace_id:
            clauses.append("r.trace_id = %s")
            params.append(str(trace_id).strip())
        if question_hash:
            clauses.append("r.question_hash = %s")
            params.append(str(question_hash).strip())
        if ref_type:
            clauses.append("r.ref_type = %s")
            params.append(str(ref_type).strip())
        params.append(lim)

        with self.dc.db.connection() as conn:
            rows = conn.execute(
                f"""
                SELECT r.*, pf.rel_path AS answer_rel_path
                FROM public.bench_references r
                LEFT JOIN public.pack_files pf ON pf.file_id = r.answer_file_id
                WHERE {' AND '.join(clauses)}
                ORDER BY r.ref_id DESC
                LIMIT %s
                """,
                params,
            ).fetchall()
        out = []
        for r in rows:
            d = _ser_row(dict(r))
            rel = d.pop("answer_rel_path", None)
            if rel and d.get("answer_len"):
                try:
                    d["answer_payload"] = pread_json(
                        self.dc.cfg.data_root / rel, int(d["answer_offset"] or 0), int(d["answer_len"])
                    )
                except Exception:  # noqa: BLE001
                    d["answer_payload"] = None
            out.append(d)
        return out

    def upsert_references(self, items: list[dict[str, Any]]) -> dict[str, Any]:
        """Store standard reference answers (inline text + optional Blob-First Zstd payload)."""
        if not isinstance(items, list) or not items:
            raise ValueError("items must be a non-empty list")
        if len(items) > 500:
            raise ValueError("items length exceeds max 500")

        yr = datetime.now(timezone.utc).strftime("%Y")
        rel_path = reference_rel_path(yr, 0)
        blob_items: list[tuple[int, bytes, int]] = []
        validated: list[dict[str, Any]] = []
        for idx, raw in enumerate(items):
            if not isinstance(raw, dict):
                raise ValueError("each reference must be a JSON object")
            rtype = str(raw.get("ref_type") or "").strip()
            if rtype not in ("objective_answer", "expert_answer"):
                raise ValueError(f"Unsupported ref_type={rtype!r}")
            if raw.get("input_id") is None and not clean_str(raw.get("trace_id")) and not clean_str(raw.get("question_hash")):
                raise ValueError("reference requires at least one of input_id, trace_id, or question_hash")
            payload = raw.get("answer_payload")
            if payload is not None:
                fr, rlen = compress_record_line(payload, level=self.dc.cfg.zstd_level)
                blob_items.append((idx, fr, rlen))
            validated.append(
                {
                    "input_id": to_int_or_none(raw.get("input_id")),
                    "trace_id": clean_str(raw.get("trace_id")),
                    "question_hash": clean_str(raw.get("question_hash")),
                    "ref_type": rtype,
                    "version": clean_str(raw.get("version")) or "v1",
                    "answer_text": clean_str(raw.get("answer_text")),
                    "source": clean_str(raw.get("source")),
                    "is_active": bool(raw.get("is_active", True)),
                    "extra": raw.get("extra") if isinstance(raw.get("extra"), dict) else {},
                }
            )

        ref_ids: list[int] = []
        with self.dc._local_lock, self.dc.db.transaction() as conn:
            file_id = None
            ptrs_by_idx: dict[int, tuple[int, int]] = {}
            if blob_items:
                pf = conn.execute(
                    """
                    INSERT INTO public.pack_files(domain, kind, biz_day, part_no, rel_path, status)
                    VALUES ('ref', 'reference', %s, 0, %s, 'active')
                    ON CONFLICT (rel_path) DO UPDATE SET updated_at = now()
                    RETURNING file_id
                    """,
                    (date(int(yr), 1, 1), rel_path),
                ).fetchone()
                file_id = int(pf["file_id"])
                ptrs = append_frames_batch(self.dc.cfg.data_root / rel_path, [b[1] for b in blob_items], fsync=True)
                for (orig_idx, _, _), ptr in zip(blob_items, ptrs):
                    ptrs_by_idx[orig_idx] = ptr
                last_off, last_len = ptrs[-1]
                conn.execute(
                    """
                    UPDATE public.pack_files
                    SET committed_bytes = GREATEST(committed_bytes, %s),
                        uncompressed_bytes = uncompressed_bytes + %s,
                        record_count = record_count + %s,
                        updated_at = now()
                    WHERE file_id = %s
                    """,
                    (last_off + last_len, sum(b[2] for b in blob_items), len(blob_items), file_id),
                )

            for idx, v in enumerate(validated):
                ptr = ptrs_by_idx.get(idx)
                row = conn.execute(
                    """
                    INSERT INTO public.bench_references(
                        input_id, trace_id, question_hash, ref_type, version,
                        answer_text, answer_file_id, answer_offset, answer_len,
                        source, is_active, extra
                    )
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    RETURNING ref_id
                    """,
                    (
                        v["input_id"],
                        v["trace_id"],
                        v["question_hash"],
                        v["ref_type"],
                        v["version"],
                        v["answer_text"],
                        file_id if ptr else None,
                        ptr[0] if ptr else None,
                        ptr[1] if ptr else None,
                        v["source"],
                        v["is_active"],
                        Jsonb(v["extra"]),
                    ),
                ).fetchone()
                ref_ids.append(int(row["ref_id"]))
        return {"count": len(ref_ids), "ref_ids": ref_ids}

    # ------------------------------------------------------------------ Multi-Candidate AB (Internal Eval)

    def create_or_update_ab_round(
        self,
        *,
        round_key: str,
        model: str,
        version_tag: str,
        candidates: list[dict[str, Any]],
        targets: list[dict[str, Any]] | None = None,
        eval_type: str = "rsi",
        idempotency_key: str | None = None,
        released_at: str | date | None = None,
        title: str | None = None,
        bench_id: int | None = None,
        tier_size: int | None = None,
        requested_count: int | None = None,
        status: str = "running",
        stage: str = "init",
        evaluator_version: str | None = None,
        cluster_version: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Idempotently register an AB round, its 1..N candidates, and optional targets."""
        rkey = _safe_key(round_key, "round_key")
        norm_model = validate_model_name(model)
        norm_eval_type = _safe_key(str(eval_type or "rsi"), "eval_type").lower()
        if not isinstance(candidates, list) or not candidates:
            raise ValueError("candidates must be a non-empty list")
        rel_date = _parse_iso_day(released_at, "released_at") if released_at is not None else None
        t_list = targets if isinstance(targets, list) else []

        with self.dc.db.transaction() as conn:
            if idempotency_key:
                existing = conn.execute(
                    "SELECT round_id, round_key FROM public.ab_rounds WHERE idempotency_key = %s",
                    (str(idempotency_key).strip(),),
                ).fetchone()
                if existing and existing["round_key"] != rkey:
                    rkey = str(existing["round_key"])

            rrow = conn.execute(
                """
                INSERT INTO public.ab_rounds(
                    round_key, idempotency_key, product, model, eval_type, version_tag, released_at, title,
                    bench_id, tier_size, requested_count, actual_count, status, stage,
                    evaluator_version, cluster_version, extra
                )
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (round_key) DO UPDATE SET
                    model = EXCLUDED.model,
                    eval_type = COALESCE(NULLIF(EXCLUDED.eval_type, ''), public.ab_rounds.eval_type),
                    version_tag = EXCLUDED.version_tag,
                    released_at = COALESCE(EXCLUDED.released_at, public.ab_rounds.released_at),
                    title = COALESCE(EXCLUDED.title, public.ab_rounds.title),
                    bench_id = COALESCE(EXCLUDED.bench_id, public.ab_rounds.bench_id),
                    tier_size = COALESCE(EXCLUDED.tier_size, public.ab_rounds.tier_size),
                    requested_count = COALESCE(EXCLUDED.requested_count, public.ab_rounds.requested_count),
                    actual_count = CASE WHEN EXCLUDED.actual_count > 0 THEN EXCLUDED.actual_count ELSE public.ab_rounds.actual_count END,
                    status = EXCLUDED.status,
                    stage = EXCLUDED.stage,
                    evaluator_version = COALESCE(EXCLUDED.evaluator_version, public.ab_rounds.evaluator_version),
                    cluster_version = COALESCE(EXCLUDED.cluster_version, public.ab_rounds.cluster_version),
                    extra = public.ab_rounds.extra || EXCLUDED.extra,
                    updated_at = now()
                RETURNING round_id
                """,
                (
                    rkey,
                    clean_str(idempotency_key),
                    self.dc.cfg.product,
                    norm_model,
                    norm_eval_type,
                    str(version_tag or rkey),
                    rel_date,
                    clean_str(title),
                    to_int_or_none(bench_id),
                    to_int_or_none(tier_size),
                    to_int_or_none(requested_count),
                    len(t_list),
                    str(status or "running"),
                    str(stage or "init"),
                    clean_str(evaluator_version),
                    clean_str(cluster_version),
                    Jsonb(extra or {}),
                ),
            ).fetchone()
            round_id = int(rrow["round_id"])

            cand_map: dict[str, int] = {}
            for idx, c in enumerate(candidates, 1):
                if not isinstance(c, dict):
                    raise ValueError("each candidate must be an object")
                ckey = _safe_key(str(c.get("candidate_key") or f"candidate_{idx}"), "candidate_key")
                smode = str(c.get("source_mode") or "live").strip()
                if smode not in ("live", "slice", "answer_only"):
                    raise ValueError(f"Unsupported candidate source_mode={smode!r}")
                crow = conn.execute(
                    """
                    INSERT INTO public.ab_candidates(
                        round_id, candidate_idx, candidate_key, description, is_baseline,
                        source_mode, checkpoint_ref, agent_config, cluster_rel_dir, extra
                    )
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (round_id, candidate_key) DO UPDATE SET
                        candidate_idx = EXCLUDED.candidate_idx,
                        description = EXCLUDED.description,
                        is_baseline = EXCLUDED.is_baseline,
                        source_mode = EXCLUDED.source_mode,
                        checkpoint_ref = COALESCE(EXCLUDED.checkpoint_ref, public.ab_candidates.checkpoint_ref),
                        agent_config = EXCLUDED.agent_config,
                        cluster_rel_dir = COALESCE(EXCLUDED.cluster_rel_dir, public.ab_candidates.cluster_rel_dir),
                        extra = public.ab_candidates.extra || EXCLUDED.extra
                    RETURNING candidate_id
                    """,
                    (
                        round_id,
                        int(c.get("candidate_idx") or idx),
                        ckey,
                        str(c.get("description") or ckey),
                        bool(c.get("is_baseline", idx == 1)),
                        smode,
                        clean_str(c.get("checkpoint_ref")),
                        Jsonb(c.get("agent_config") if isinstance(c.get("agent_config"), dict) else {}),
                        clean_str(c.get("cluster_rel_dir")),
                        Jsonb(c.get("extra") if isinstance(c.get("extra"), dict) else {}),
                    ),
                ).fetchone()
                cand_map[ckey] = int(crow["candidate_id"])

            if t_list:
                for pos, t in enumerate(t_list, 1):
                    if not isinstance(t, dict):
                        raise ValueError("each target must be an object")
                    eq_idx = int(t.get("eq_index") or pos)
                    ckey = str(t.get("case_key") or f"eq_{eq_idx:05d}").strip()
                    conn.execute(
                        """
                        INSERT INTO public.ab_targets(
                            round_id, eq_index, case_key, source_input_id, source_trace_id,
                            ref_id, question_text, turn_type, session_round, task_category,
                            subtask_category, bench_rank, bench_severity, extra
                        )
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                        ON CONFLICT (round_id, case_key) DO UPDATE SET
                            eq_index = EXCLUDED.eq_index,
                            source_input_id = COALESCE(EXCLUDED.source_input_id, public.ab_targets.source_input_id),
                            source_trace_id = COALESCE(EXCLUDED.source_trace_id, public.ab_targets.source_trace_id),
                            question_text = COALESCE(EXCLUDED.question_text, public.ab_targets.question_text),
                            extra = public.ab_targets.extra || EXCLUDED.extra
                        """,
                        (
                            round_id,
                            eq_idx,
                            ckey,
                            to_int_or_none(t.get("source_input_id")),
                            clean_str(t.get("source_trace_id")),
                            to_int_or_none(t.get("ref_id")),
                            clean_str(t.get("question_text") or t.get("question")),
                            clean_str(t.get("turn_type") or t.get("turn")),
                            to_int_or_none(t.get("session_round")),
                            clean_str(t.get("task_category") or t.get("task")),
                            clean_str(t.get("subtask_category") or t.get("subtask")),
                            to_int_or_none(t.get("bench_rank")),
                            clean_str(t.get("bench_severity")),
                            Jsonb(t.get("extra") if isinstance(t.get("extra"), dict) else {}),
                        ),
                    )
        return {"round_id": round_id, "round_key": rkey, "model": norm_model, "eval_type": norm_eval_type, "candidates": cand_map, "targets_count": len(t_list)}

    def commit_ab_cases(
        self,
        round_key: str,
        candidate_key: str,
        cases: list[dict[str, Any]],
        *,
        store_blobs: bool = True,
    ) -> dict[str, Any]:
        """Batch commit evaluated/clustered candidate cases (with Blob-First Zstd storage) for an AB round."""
        if not isinstance(cases, list) or not cases:
            raise ValueError("cases must be a non-empty list")
        if len(cases) > 500:
            raise ValueError("cases length exceeds max 500")

        with self.dc._local_lock, self.dc.db.transaction() as conn:
            rrow = conn.execute(
                "SELECT round_id, model, eval_type, version_tag, released_at FROM public.ab_rounds WHERE round_key = %s",
                (str(round_key).strip(),),
            ).fetchone()
            if not rrow:
                raise KeyError(f"ab_rounds.round_key={round_key!r} not found")
            round_id = int(rrow["round_id"])
            model = str(rrow["model"])
            eval_type = str(rrow.get("eval_type") or "rsi")
            yr = rrow["released_at"].strftime("%Y") if isinstance(rrow["released_at"], date) else datetime.now(timezone.utc).strftime("%Y")

            crow = conn.execute(
                "SELECT candidate_id FROM public.ab_candidates WHERE round_id = %s AND candidate_key = %s",
                (round_id, str(candidate_key).strip()),
            ).fetchone()
            if not crow:
                raise KeyError(f"ab_candidates ({round_key}, {candidate_key}) not found")
            candidate_id = int(crow["candidate_id"])

            target_rows = conn.execute(
                "SELECT target_id, case_key, eq_index FROM public.ab_targets WHERE round_id = %s",
                (round_id,),
            ).fetchall()
            targets_by_key = {str(t["case_key"]): t for t in target_rows}
            targets_by_eq = {int(t["eq_index"]): t for t in target_rows}

            max_seq_row = conn.execute(
                "SELECT COALESCE(MAX(change_seq), 0) AS s FROM public.ab_candidate_cases WHERE round_id = %s",
                (round_id,),
            ).fetchone()
            seq = int(max_seq_row["s"] or 0)

            # Optional Blob-First batch append per kind
            blob_ptrs: dict[tuple[int, str], tuple[int, int, int]] = {}
            if store_blobs:
                for kind, field in (
                    ("input", "input_record"),
                    ("attribution", "attribution_record"),
                    ("compact", "compact_record"),
                    ("human_read", "human_read_record"),
                ):
                    to_pack: list[tuple[int, bytes, int]] = []
                    for idx, c in enumerate(cases):
                        rec = c.get(field)
                        if isinstance(rec, dict):
                            if kind == "human_read":
                                delta, _, _ = extract_human_read_delta(
                                    rec,
                                    "attribution",
                                    trace_id=str(c.get("trace_id") or ""),
                                    model=model,
                                    biz_day=date.today().isoformat(),
                                )
                                rec_to_write = delta
                            else:
                                rec_to_write = rec
                            fr, rlen = compress_record_line(rec_to_write, level=self.dc.cfg.zstd_level)
                            to_pack.append((idx, fr, rlen))
                    if to_pack:
                        rel_path = ab_candidate_rel_path(model, yr, str(round_key), str(candidate_key), kind, eval_type=eval_type)
                        pf = conn.execute(
                            """
                            INSERT INTO public.pack_files(domain, kind, model, rel_path, status)
                            VALUES ('ab', %s, %s, %s, 'active')
                            ON CONFLICT (rel_path) DO UPDATE SET updated_at = now()
                            RETURNING file_id
                            """,
                            (kind, model, rel_path),
                        ).fetchone()
                        fid = int(pf["file_id"])
                        ptrs = append_frames_batch(self.dc.cfg.data_root / rel_path, [x[1] for x in to_pack], fsync=True)
                        for (orig_idx, _, _), (off, ln) in zip(to_pack, ptrs):
                            blob_ptrs[(orig_idx, kind)] = (fid, off, ln)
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
                            (last_off + last_ln, sum(x[2] for x in to_pack), len(to_pack), fid),
                        )

            committed_ids: list[int] = []
            for idx, c in enumerate(cases):
                if not isinstance(c, dict):
                    raise ValueError("each case must be an object")
                t_row = None
                if c.get("case_key"):
                    t_row = targets_by_key.get(str(c["case_key"]).strip())
                if t_row is None and c.get("eq_index") is not None:
                    t_row = targets_by_eq.get(_strict_int(c["eq_index"], "eq_index"))
                if t_row is None:
                    raise KeyError(f"ab_target not found for round={round_key!r} case={c.get('case_key') or c.get('eq_index')!r}")

                seq += 1
                attr_rec = c.get("attribution_record") if isinstance(c.get("attribution_record"), dict) else None
                probs = c.get("problems") if isinstance(c.get("problems"), list) else None
                parsed_attr = None
                if attr_rec and probs is None:
                    parsed_list = extract_attribution_fields(attr_rec, model, intent_tax=self.dc.intent_tax)
                    if parsed_list:
                        parsed_attr = parsed_list[0]

                if probs is None and parsed_attr is not None:
                    probs = parsed_attr["problems"]
                probs = probs or []

                sev_counts = {"P0": 0, "P1": 0, "P2": 0, "P3": 0, "P4": 0}
                for p in probs:
                    sv = parse_severity(p.get("severity"))
                    if sv:
                        sev_counts[sv] += 1
                max_sev = clean_str(c.get("max_severity"))
                if max_sev:
                    max_sev = max_sev.upper()
                elif parsed_attr is not None:
                    max_sev = parsed_attr["max_severity"]
                elif probs:
                    max_sev = next((s for s in ("P0", "P1", "P2", "P3", "P4") if sev_counts[s] > 0), "P4")
                else:
                    max_sev = "GOLD" if str(c.get("status") or "evaluated") in ("evaluated", "ready") else None

                is_gold = bool(c["is_gold"]) if "is_gold" in c else (max_sev == "GOLD" and len(probs) == 0)
                in_p = blob_ptrs.get((idx, "input"), (None, None, None))
                at_p = blob_ptrs.get((idx, "attribution"), (None, None, None))
                cp_p = blob_ptrs.get((idx, "compact"), (None, None, None))
                hr_p = blob_ptrs.get((idx, "human_read"), (None, None, None))

                cc_row = conn.execute(
                    """
                    INSERT INTO public.ab_candidate_cases(
                        round_id, candidate_id, target_id, eq_index, status, eval_bucket,
                        failed_stage, error_code, retry_count, linked_input_id, linked_output_id,
                        trace_id, session_id, request_time,
                        input_file_id, input_offset, input_len,
                        attr_file_id, attr_offset, attr_len,
                        compact_file_id, compact_offset, compact_len,
                        hr_file_id, hr_offset, hr_len,
                        is_gold, problem_count, max_severity,
                        p0_cnt, p1_cnt, p2_cnt, p3_cnt, p4_cnt,
                        is_correct, total_tokens, tool_count, latency_ms, change_seq, extra
                    )
                    VALUES (
                        %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                        %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                        %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s
                    )
                    ON CONFLICT (round_id, candidate_id, target_id) DO UPDATE SET
                        status = EXCLUDED.status,
                        eval_bucket = EXCLUDED.eval_bucket,
                        failed_stage = EXCLUDED.failed_stage,
                        error_code = EXCLUDED.error_code,
                        retry_count = EXCLUDED.retry_count,
                        linked_input_id = COALESCE(EXCLUDED.linked_input_id, public.ab_candidate_cases.linked_input_id),
                        linked_output_id = COALESCE(EXCLUDED.linked_output_id, public.ab_candidate_cases.linked_output_id),
                        trace_id = COALESCE(EXCLUDED.trace_id, public.ab_candidate_cases.trace_id),
                        session_id = COALESCE(EXCLUDED.session_id, public.ab_candidate_cases.session_id),
                        request_time = COALESCE(EXCLUDED.request_time, public.ab_candidate_cases.request_time),
                        input_file_id = COALESCE(EXCLUDED.input_file_id, public.ab_candidate_cases.input_file_id),
                        input_offset = COALESCE(EXCLUDED.input_offset, public.ab_candidate_cases.input_offset),
                        input_len = COALESCE(EXCLUDED.input_len, public.ab_candidate_cases.input_len),
                        attr_file_id = COALESCE(EXCLUDED.attr_file_id, public.ab_candidate_cases.attr_file_id),
                        attr_offset = COALESCE(EXCLUDED.attr_offset, public.ab_candidate_cases.attr_offset),
                        attr_len = COALESCE(EXCLUDED.attr_len, public.ab_candidate_cases.attr_len),
                        compact_file_id = COALESCE(EXCLUDED.compact_file_id, public.ab_candidate_cases.compact_file_id),
                        compact_offset = COALESCE(EXCLUDED.compact_offset, public.ab_candidate_cases.compact_offset),
                        compact_len = COALESCE(EXCLUDED.compact_len, public.ab_candidate_cases.compact_len),
                        hr_file_id = COALESCE(EXCLUDED.hr_file_id, public.ab_candidate_cases.hr_file_id),
                        hr_offset = COALESCE(EXCLUDED.hr_offset, public.ab_candidate_cases.hr_offset),
                        hr_len = COALESCE(EXCLUDED.hr_len, public.ab_candidate_cases.hr_len),
                        is_gold = EXCLUDED.is_gold,
                        problem_count = EXCLUDED.problem_count,
                        max_severity = EXCLUDED.max_severity,
                        p0_cnt = EXCLUDED.p0_cnt,
                        p1_cnt = EXCLUDED.p1_cnt,
                        p2_cnt = EXCLUDED.p2_cnt,
                        p3_cnt = EXCLUDED.p3_cnt,
                        p4_cnt = EXCLUDED.p4_cnt,
                        is_correct = EXCLUDED.is_correct,
                        total_tokens = COALESCE(EXCLUDED.total_tokens, public.ab_candidate_cases.total_tokens),
                        tool_count = COALESCE(EXCLUDED.tool_count, public.ab_candidate_cases.tool_count),
                        latency_ms = COALESCE(EXCLUDED.latency_ms, public.ab_candidate_cases.latency_ms),
                        change_seq = EXCLUDED.change_seq,
                        updated_at = now(),
                        extra = public.ab_candidate_cases.extra || EXCLUDED.extra
                    RETURNING case_id
                    """,
                    (
                        round_id,
                        candidate_id,
                        t_row["target_id"],
                        int(t_row["eq_index"]),
                        str(c.get("status") or "evaluated"),
                        clean_str(c.get("eval_bucket")),
                        clean_str(c.get("failed_stage")),
                        clean_str(c.get("error_code")),
                        int(c.get("retry_count") or 0),
                        to_int_or_none(c.get("linked_input_id")),
                        to_int_or_none(c.get("linked_output_id")),
                        clean_str(c.get("trace_id")),
                        clean_str(c.get("session_id")),
                        parse_timestamp(c.get("request_time")),
                        in_p[0], in_p[1], in_p[2],
                        at_p[0], at_p[1], at_p[2],
                        cp_p[0], cp_p[1], cp_p[2],
                        hr_p[0], hr_p[1], hr_p[2],
                        is_gold,
                        len(probs),
                        max_sev,
                        sev_counts["P0"], sev_counts["P1"], sev_counts["P2"], sev_counts["P3"], sev_counts["P4"],
                        parse_tri_bool(c.get("is_correct")),
                        to_int_or_none(c.get("total_tokens")),
                        to_int_or_none(c.get("tool_count")),
                        to_float_or_none(c.get("latency_ms")),
                        seq,
                        Jsonb(c.get("extra") if isinstance(c.get("extra"), dict) else {}),
                    ),
                ).fetchone()
                cid = int(cc_row["case_id"])
                committed_ids.append(cid)

                conn.execute("DELETE FROM public.ab_candidate_problems WHERE case_id = %s", (cid,))
                for pidx, p in enumerate(probs):
                    code = clean_str(p.get("cluster_code") or p.get("cluster_path"))
                    l1, l2, l3, l4 = split_cluster_code(code)
                    conn.execute(
                        """
                        INSERT INTO public.ab_candidate_problems(
                            round_id, case_id, candidate_id, eq_index, scope, turn_index, problem_index,
                            severity, component, label, cluster_code, l1_stage, l2_mechanism, l3_leaf, l4_subleaf,
                            is_edge, extra
                        )
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                        """,
                        (
                            round_id,
                            cid,
                            candidate_id,
                            int(t_row["eq_index"]),
                            str(p.get("scope") or "turn"),
                            int(p.get("turn_index") or 0),
                            int(p.get("problem_index") if p.get("problem_index") is not None else pidx),
                            parse_severity(p.get("severity")),
                            clean_str(p.get("component")),
                            clean_str(p.get("label")),
                            code,
                            l1, l2, l3, l4,
                            bool(p.get("is_edge", False)),
                            Jsonb(p.get("extra") if isinstance(p.get("extra"), dict) else {}),
                        ),
                    )
        return {"round_key": round_key, "candidate_key": candidate_key, "committed": len(committed_ids), "case_ids": committed_ids, "latest_seq": seq}

    def append_ab_event(
        self,
        round_key: str,
        *,
        stage: str,
        event_type: str,
        message: str,
        level: str = "info",
        candidate_key: str | None = None,
        case_key: str | None = None,
        error_code: str | None = None,
        resolved: bool = False,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self.dc.db.transaction() as conn:
            rrow = conn.execute("SELECT round_id FROM public.ab_rounds WHERE round_key = %s", (str(round_key).strip(),)).fetchone()
            if not rrow:
                raise KeyError(f"ab_rounds.round_key={round_key!r} not found")
            round_id = int(rrow["round_id"])
            cand_id = None
            if candidate_key:
                crow = conn.execute(
                    "SELECT candidate_id FROM public.ab_candidates WHERE round_id = %s AND candidate_key = %s",
                    (round_id, str(candidate_key).strip()),
                ).fetchone()
                cand_id = int(crow["candidate_id"]) if crow else None
            erow = conn.execute(
                """
                INSERT INTO public.ab_run_events(
                    round_id, level, stage, candidate_id, case_key, event_type, error_code, message, resolved, details
                )
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                RETURNING event_id, created_at
                """,
                (
                    round_id,
                    str(level or "info"),
                    str(stage or "system"),
                    cand_id,
                    clean_str(case_key),
                    str(event_type or "log"),
                    clean_str(error_code),
                    str(message or ""),
                    bool(resolved),
                    Jsonb(details or {}),
                ),
            ).fetchone()
        return {"event_id": int(erow["event_id"]), "created_at": _iso(erow["created_at"])}

    def list_ab_rounds(
        self,
        *,
        model: str | None = None,
        eval_type: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        lim = max(1, min(_strict_int(limit, "limit"), 200))
        clauses = ["product = %s"]
        params: list[Any] = [self.dc.cfg.product]
        if model:
            clauses.append("model = %s")
            params.append(validate_model_name(model))
        if eval_type:
            clauses.append("eval_type = %s")
            params.append(_safe_key(eval_type, "eval_type").lower())
        if status:
            clauses.append("status = %s")
            params.append(str(status).strip())
        params.append(lim)
        with self.dc.db.connection() as conn:
            rows = conn.execute(
                f"""
                SELECT round_id, round_key, product, model, eval_type, version_tag, released_at, title,
                       bench_id, tier_size, requested_count, actual_count, status, stage,
                       evaluator_version, cluster_version, created_at, finished_at, updated_at
                FROM public.ab_rounds
                WHERE {' AND '.join(clauses)}
                ORDER BY released_at DESC NULLS LAST, round_id DESC
                LIMIT %s
                """,
                params,
            ).fetchall()
        return [_ser_row(dict(r)) for r in rows]

    def get_ab_round(
        self,
        round_key: str,
        *,
        baseline_key: str | None = None,
        target_key: str | None = None,
    ) -> dict[str, Any]:
        with self.dc.db.connection() as conn:
            rrow = conn.execute("SELECT * FROM public.ab_rounds WHERE round_key = %s", (str(round_key).strip(),)).fetchone()
            if not rrow:
                raise KeyError(f"ab_rounds.round_key={round_key!r} not found")
            round_id = int(rrow["round_id"])

            cands = conn.execute(
                """
                SELECT c.*,
                       COUNT(cc.case_id)::INT AS total_cases,
                       COUNT(cc.case_id) FILTER (WHERE cc.status IN ('evaluated', 'ready'))::INT AS evaluated_cases,
                       COUNT(cc.case_id) FILTER (WHERE cc.status = 'ready')::INT AS ready_cases,
                       COUNT(cc.case_id) FILTER (WHERE cc.status = 'failed')::INT AS failed_cases,
                       COUNT(cc.case_id) FILTER (WHERE cc.is_gold)::INT AS gold_cases,
                       COALESCE(SUM(cc.problem_count), 0)::INT AS total_problems,
                       COALESCE(SUM(cc.p0_cnt), 0)::INT AS p0_cnt,
                       COALESCE(SUM(cc.p1_cnt), 0)::INT AS p1_cnt,
                       COALESCE(SUM(cc.p2_cnt), 0)::INT AS p2_cnt,
                       COALESCE(SUM(cc.p3_cnt), 0)::INT AS p3_cnt,
                       COALESCE(SUM(cc.p4_cnt), 0)::INT AS p4_cnt,
                       COUNT(cc.case_id) FILTER (WHERE cc.max_severity = 'P0')::INT AS max_p0,
                       COUNT(cc.case_id) FILTER (WHERE cc.max_severity = 'P1')::INT AS max_p1,
                       COUNT(cc.case_id) FILTER (WHERE cc.max_severity = 'P2')::INT AS max_p2,
                       COUNT(cc.case_id) FILTER (WHERE cc.max_severity = 'P3')::INT AS max_p3,
                       COUNT(cc.case_id) FILTER (WHERE cc.max_severity = 'P4')::INT AS max_p4,
                       AVG(cc.latency_ms)::DOUBLE PRECISION AS avg_latency_ms,
                       AVG(cc.total_tokens)::DOUBLE PRECISION AS avg_total_tokens
                FROM public.ab_candidates c
                LEFT JOIN public.ab_candidate_cases cc ON cc.candidate_id = c.candidate_id
                WHERE c.round_id = %s
                GROUP BY c.candidate_id
                ORDER BY c.candidate_idx ASC
                """,
                (round_id,),
            ).fetchall()

            cand_list = [_ser_row(dict(c)) for c in cands]
            comparison = None
            if len(cand_list) >= 2:
                b_cand = next((c for c in cand_list if baseline_key and c["candidate_key"] == baseline_key), None)
                if b_cand is None:
                    b_cand = next((c for c in cand_list if c["is_baseline"]), cand_list[0])
                t_cand = next((c for c in cand_list if target_key and c["candidate_key"] == target_key), None)
                if t_cand is None:
                    t_cand = next((c for c in cand_list if c["candidate_id"] != b_cand["candidate_id"]), cand_list[-1])

                paired = conn.execute(
                    """
                    SELECT b.max_severity AS b_sev, t.max_severity AS t_sev
                    FROM public.ab_candidate_cases b
                    JOIN public.ab_candidate_cases t
                      ON t.round_id = b.round_id AND t.target_id = b.target_id
                    WHERE b.round_id = %s AND b.candidate_id = %s AND t.candidate_id = %s
                      AND b.status IN ('evaluated', 'ready') AND t.status IN ('evaluated', 'ready')
                    """,
                    (round_id, b_cand["candidate_id"], t_cand["candidate_id"]),
                ).fetchall()
                matrix = {s1: {s2: 0 for s2 in SEV_LABELS} for s1 in SEV_LABELS}
                for pr in paired:
                    bs = pr["b_sev"]
                    ts = pr["t_sev"]
                    if bs in matrix and ts in matrix[bs]:
                        matrix[bs][ts] += 1

                leaf_rows = conn.execute(
                    """
                    SELECT
                        COALESCE(cluster_code, 'UNCLUSTERED') AS cluster_code,
                        COUNT(*) FILTER (WHERE candidate_id = %s)::INT AS baseline_cnt,
                        COUNT(*) FILTER (WHERE candidate_id = %s)::INT AS target_cnt
                    FROM public.ab_candidate_problems
                    WHERE round_id = %s AND candidate_id IN (%s, %s)
                    GROUP BY COALESCE(cluster_code, 'UNCLUSTERED')
                    ORDER BY ABS(COUNT(*) FILTER (WHERE candidate_id = %s) - COUNT(*) FILTER (WHERE candidate_id = %s)) DESC
                    LIMIT 30
                    """,
                    (
                        b_cand["candidate_id"], t_cand["candidate_id"],
                        round_id, b_cand["candidate_id"], t_cand["candidate_id"],
                        t_cand["candidate_id"], b_cand["candidate_id"],
                    ),
                ).fetchall()
                comparison = {
                    "baseline_key": b_cand["candidate_key"],
                    "target_key": t_cand["candidate_key"],
                    "paired_count": len(paired),
                    "severity_migration_matrix": matrix,
                    "leaf_deltas": [
                        {
                            "cluster_code": lr["cluster_code"],
                            "baseline_cnt": lr["baseline_cnt"],
                            "target_cnt": lr["target_cnt"],
                            "delta": int(lr["target_cnt"]) - int(lr["baseline_cnt"]),
                        }
                        for lr in leaf_rows
                    ],
                }
        return {"round": _ser_row(dict(rrow)), "candidates": cand_list, "comparison": comparison}

    def list_ab_cases(
        self,
        round_key: str,
        *,
        candidate_key: str | None = None,
        status: str | None = None,
        severity: str | None = None,
        since_seq: int | None = None,
        limit: int = 100,
        offset: int = 0,
        include_payload: bool = False,
        text_mode: str = "raw",
    ) -> dict[str, Any]:
        lim = max(1, min(_strict_int(limit, "limit"), 500))
        off = max(0, _strict_int(offset, "offset"))
        with self.dc.db.connection() as conn:
            rrow = conn.execute("SELECT round_id FROM public.ab_rounds WHERE round_key = %s", (str(round_key).strip(),)).fetchone()
            if not rrow:
                raise KeyError(f"ab_rounds.round_key={round_key!r} not found")
            round_id = int(rrow["round_id"])

            clauses = ["cc.round_id = %s"]
            params: list[Any] = [round_id]
            if candidate_key:
                clauses.append("c.candidate_key = %s")
                params.append(str(candidate_key).strip())
            if status:
                clauses.append("cc.status = %s")
                params.append(str(status).strip())
            if severity:
                clauses.append("cc.max_severity = %s")
                params.append(str(severity).strip().upper())
            if since_seq is not None:
                clauses.append("cc.change_seq > %s")
                params.append(_strict_int(since_seq, "since_seq"))

            where_sql = " AND ".join(clauses)
            base_from = """
                FROM public.ab_candidate_cases cc
                JOIN public.ab_candidates c ON c.candidate_id = cc.candidate_id
                JOIN public.ab_targets t ON t.target_id = cc.target_id
                LEFT JOIN public.pack_files pf_in ON pf_in.file_id = cc.input_file_id
                LEFT JOIN public.pack_files pf_at ON pf_at.file_id = cc.attr_file_id
                LEFT JOIN public.pack_files pf_hr ON pf_hr.file_id = cc.hr_file_id
            """
            total = int(conn.execute(f"SELECT COUNT(*) AS cnt {base_from} WHERE {where_sql}", params).fetchone()["cnt"])
            rows = conn.execute(
                f"""
                SELECT cc.*, c.candidate_key, t.case_key, t.question_text, t.turn_type,
                       t.task_category, t.subtask_category,
                       pf_in.rel_path AS in_path,
                       pf_at.rel_path AS attr_path,
                       pf_hr.rel_path AS hr_path
                {base_from}
                WHERE {where_sql}
                ORDER BY cc.change_seq ASC, cc.case_id ASC
                LIMIT %s OFFSET %s
                """,
                [*params, lim, off],
            ).fetchall()

            case_ids = [int(r["case_id"]) for r in rows]
            probs_by_case: dict[int, list[dict[str, Any]]] = {}
            if case_ids:
                for pr in conn.execute(
                    """
                    SELECT case_id, scope, turn_index, problem_index, severity, component,
                           label, cluster_code, l1_stage, l2_mechanism, l3_leaf, l4_subleaf, is_edge
                    FROM public.ab_candidate_problems
                    WHERE case_id = ANY(%s)
                    ORDER BY case_id, CASE WHEN scope='turn' THEN 0 ELSE 1 END, turn_index, problem_index
                    """,
                    (case_ids,),
                ).fetchall():
                    probs_by_case.setdefault(int(pr["case_id"]), []).append(_ser_row(dict(pr)))

        items: list[dict[str, Any]] = []
        for r in rows:
            item = _ser_row(dict(r))
            in_path = item.pop("in_path", None)
            attr_path = item.pop("attr_path", None)
            hr_path = item.pop("hr_path", None)
            item["problems"] = probs_by_case.get(int(item["case_id"]), [])
            if include_payload:
                item["input"] = (
                    pread_json(self.dc.cfg.data_root / in_path, int(item["input_offset"] or 0), int(item["input_len"]))
                    if in_path and item.get("input_len")
                    else None
                )
                attr_obj = (
                    pread_json(self.dc.cfg.data_root / attr_path, int(item["attr_offset"] or 0), int(item["attr_len"]))
                    if attr_path and item.get("attr_len")
                    else None
                )
                if text_mode == "human" and attr_obj is not None and hr_path and item.get("hr_len"):
                    hr_delta = pread_json(self.dc.cfg.data_root / hr_path, int(item["hr_offset"] or 0), int(item["hr_len"]))
                    attr_obj = apply_human_read_delta(attr_obj, hr_delta, "attribution")
                item["attribution"] = attr_obj
            items.append(item)

        next_since = max((int(it["change_seq"]) for it in items), default=int(since_seq or 0))
        return {"round_key": round_key, "total": total, "limit": lim, "offset": off, "next_since": next_since, "items": items}
