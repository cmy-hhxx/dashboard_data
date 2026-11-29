"""On-demand streaming JSONL exporter (replaces static `3_dynamic_bench/*.jsonl` copies)."""

from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .publisher import ensure_pg_data_core_path

META_KEYS = (
    "trace_id",
    "session_id",
    "turn_index",
    "model",
    "agent_id",
    "name",
    "mode",
    "runtime_mode",
    "timestamp",
    "latency",
    "n_messages",
    "n_observations",
    "total_tokens",
    "input_tokens",
    "output_tokens",
    "tool_count",
    "tool_names_text",
    "skill_count",
    "skill_names_text",
    "outcome",
    "status",
    "comefrom",
    "source",
    "recalled_from",
    "recalled_date",
    "question_at",
    "run_started_at",
    "ended_at",
    "question_length",
    "rued",
    "rued_hits",
    "answer_preview",
)


def format_export_row(item: dict[str, Any], model: str, pool_size: int) -> dict[str, Any]:
    """Format a bench item + raw Zstd input payload into clean portable JSONL row (no abs paths)."""
    raw_in = item.get("input") if isinstance(item.get("input"), dict) else {}
    traces = raw_in.get("traces") if isinstance(raw_in.get("traces"), list) else []
    tr = traces[0] if traces and isinstance(traces[0], dict) else {}
    tmeta = tr.get("meta") if isinstance(tr.get("meta"), dict) else {}
    meta = {k: tmeta.get(k) for k in META_KEYS}

    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    bench_meta = extra.get("bench") if isinstance(extra.get("bench"), dict) else {}
    primary = extra.get("primary") if isinstance(extra.get("primary"), dict) else {}
    sev = str(item.get("severity") or "GOLD")

    row: dict[str, Any] = {
        "trace_id": item.get("trace_id") or "",
        "session_id": item.get("session_id") or "",
        "model": model,
        "question": item.get("question_text") or "",
        "request_time": extra.get("request_time") or "",
        "batch_id": extra.get("batch_id") or "",
        "group": extra.get("group") or "0_daily_eval",
        "turn": item.get("turn_type") or "single",
        "session_round": int(item.get("session_round") or 1),
        "severity": sev,
        "primary": {
            "l1": primary.get("l1") or "",
            "l2": primary.get("l2") or "",
            "l3": primary.get("l3") or "",
            "code": item.get("primary_cluster") or "",
        },
        "stats": {
            "total_tokens": tmeta.get("total_tokens"),
            "input_tokens": tmeta.get("input_tokens"),
            "tool_count": tmeta.get("tool_count"),
            "latency": tmeta.get("latency"),
            "dup_question": int(item.get("dup_question_cnt") or 1),
        },
        "meta": meta,
        "messages": tr.get("messages") if isinstance(tr.get("messages"), list) else [],
        "message_pool": tr.get("message_pool") if isinstance(tr.get("message_pool"), list) else [],
        "bench": {
            "tier": bench_meta.get("tier"),
            "min_tier": item.get("min_tier"),
            "rank": int(item.get("rank") or 0),
            "seed": bench_meta.get("seed") or "",
            "pool_size": pool_size,
            "stratum": bench_meta.get("stratum") or {},
        },
    }
    if extra.get("question_full"):
        row["question_full"] = extra["question_full"]
    return row


def _http_get_json(url: str, *, token: str | None = None, timeout: int = 60) -> dict[str, Any]:
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token.strip()}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        doc = json.loads(resp.read().decode("utf-8"))
        return doc.get("data") if isinstance(doc, dict) and "data" in doc else doc


def iter_bench_items_http(
    bench_key: str,
    *,
    api_url: str,
    token: str | None = None,
    limit: int | None = None,
    page_size: int = 200,
):
    """Stream items for `bench_key` from `GET /api/v1/data-core/benches/<key>/items?include_payload=1`."""
    encoded_key = urllib.parse.quote(bench_key, safe=":")
    offset = 0
    yielded = 0
    step = max(1, min(int(page_size), 500))
    bench_meta: dict[str, Any] = {}
    while True:
        batch_lim = min(step, limit - yielded) if limit is not None else step
        if batch_lim <= 0:
            break
        url = f"{api_url.rstrip('/')}/api/v1/data-core/benches/{encoded_key}/items?include_payload=1&limit={batch_lim}&offset={offset}"
        data = _http_get_json(url, token=token)
        if not bench_meta:
            bench_meta = data.get("bench") or {}
        items = data.get("items") or []
        if not items:
            break
        for it in items:
            yield bench_meta, it
            yielded += 1
            if limit is not None and yielded >= limit:
                return
        offset += len(items)
        if offset >= int(data.get("total") or 0):
            break


def iter_bench_items_pg(
    bench_key: str,
    *,
    data_root: str | None = None,
    limit: int | None = None,
):
    """Stream items directly from PG RO + Zstd `pread_json`."""
    ensure_pg_data_core_path()
    from pg_data_core.config import load_config
    from pg_data_core.db import connect_direct
    from pg_data_core.zst_pack import pread_json

    cfg = load_config(role="ro", data_root=data_root or os.environ.get("AIME_DATA_ROOT") or None)
    with connect_direct(cfg, app_name="dynamic_bench_export") as conn:
        brow = conn.execute(
            "SELECT bench_id, bench_key, model, actual_count, stats FROM public.bench_sets WHERE bench_key = %s",
            (bench_key,),
        ).fetchone()
        if not brow:
            raise KeyError(f"bench_sets.bench_key={bench_key!r} not found")
        bench_meta = dict(brow)
        lim_sql = "LIMIT %s" if limit is not None else ""
        params: list[Any] = [int(brow["bench_id"])]
        if limit is not None:
            params.append(int(limit))
        rows = conn.execute(
            f"""
            SELECT bi.bench_item_id, bi.bench_id, bi.input_id, bi.trace_id, bi.session_id,
                   bi.rank, bi.min_tier, bi.stratum, bi.turn_type, bi.session_round,
                   COALESCE(o.max_severity, bi.severity) AS severity,
                   bi.dup_question_cnt,
                   COALESCE(NULLIF(i.question_text, ''), bi.question_text) AS question_text,
                   bi.primary_cluster, bi.extra,
                   pf.rel_path AS in_path, i.input_offset, i.input_len
            FROM public.bench_items bi
            LEFT JOIN public.eval_inputs i ON i.input_id = bi.input_id AND NOT i.is_deleted
            LEFT JOIN public.eval_outputs o ON o.input_id = i.input_id AND o.is_latest = TRUE
            LEFT JOIN public.pack_files pf ON pf.file_id = i.input_file_id
            WHERE bi.bench_id = %s
            ORDER BY bi.rank ASC, bi.bench_item_id ASC
            {lim_sql}
            """,
            params,
        ).fetchall()
    for r in rows:
        it = dict(r)
        in_path = it.pop("in_path", None)
        in_off = it.pop("input_offset", None)
        in_len = it.pop("input_len", None)
        it["input"] = pread_json(cfg.data_root / in_path, int(in_off or 0), int(in_len)) if in_path and in_len else None
        yield bench_meta, it


def export_bench(
    bench_key: str,
    out_path: str | Path,
    *,
    via: str = "http",
    api_url: str = "http://127.0.0.1:5003",
    token: str | None = None,
    data_root: str | None = None,
    limit: int | None = None,
    page_size: int = 200,
) -> dict[str, Any]:
    """Write portable JSONL export atomically to `out_path`."""
    dst = Path(out_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(dst.suffix + f".tmp.{os.getpid()}")

    stream = (
        iter_bench_items_pg(bench_key, data_root=data_root, limit=limit)
        if via == "pg"
        else iter_bench_items_http(bench_key, api_url=api_url, token=token, limit=limit, page_size=page_size)
    )
    count = 0
    missing_payload = 0
    try:
        with tmp.open("w", encoding="utf-8") as fh:
            for bench_meta, item in stream:
                if item.get("input") is None:
                    missing_payload += 1
                model = str(bench_meta.get("model") or "")
                psize = int((bench_meta.get("stats") or {}).get("pool_size") or bench_meta.get("actual_count") or 0)
                row = format_export_row(item, model=model, pool_size=psize)
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                count += 1
        os.replace(tmp, dst)
    except BaseException:
        if tmp.exists():
            tmp.unlink()
        raise
    return {"bench_key": bench_key, "out": str(dst), "via": via, "written": count, "missing_payload": missing_payload}
