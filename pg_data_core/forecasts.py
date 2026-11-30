"""Forecast Evaluation Layer Store (`pg_data_core.forecasts`).

Pure data-provider & idempotent result-sink for the AIME forecast evaluation
layer (e.g. `forecastX`), intentionally decoupled from upstream screening,
extraction, market-data backfill, and LLM judging workflows:

1. Supply (`list_inputs` / `get_inputs_content`):
   Incremental cursor feed over `eval_inputs` (`only_unwritten`, `since_input_id`,
   optional `category_ready` wait with timeout fallback, optional O(1) Zstd
   `pread` extraction of `final_answer`).
2. Read-back (`list_items`):
   Filter persisted forecast records by `status`, `due_before`, `model`, `biz_day`,
   optionally returning structured `targets[]`, opaque Zstd `detail`, and original
   `answer_text`.
3. Idempotent Sink (`upsert_items`):
   Single batch upsert endpoint (1..200 records) keyed by `input_id` (or
   `model + trace_id`). Enforces only minimal dashboard/query constraints and
   persists arbitrary `detail` / `extra` payloads via Blob-First multi-frame Zstd.
4. Daily Snapshots (`refresh_daily_snapshots`) & Summary (`summary`):
   Automatically maintains `forecast_daily_snapshots` for dashboard accuracy
   trends without requiring extra push calls from upstream workers.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any

from psycopg.types.json import Jsonb

from .core import DataCore, _normalize_id_list, _normalize_trace_items, _parse_iso_day, _strict_int
from .models import clean_str, decode_question, parse_tri_bool, to_float_or_none
from .zst_pack import append_frames_batch, compress_record_line, forecast_rel_path, pread_json

BJ_TZ = timezone(timedelta(hours=8))

FORECAST_STATUSES = frozenset(("skipped", "no_forecast", "unverifiable", "pending", "unresolved", "revealed"))
FORECAST_RESULTS = frozenset(("correct", "wrong", "undetermined"))

STATUS_LABELS: dict[str, str] = {
    "revealed": "已揭晓",
    "pending": "待揭晓",
    "unresolved": "回填未完成",
    "unverifiable": "暂不可核验",
    "no_forecast": "非预测",
    "skipped": "已跳过",
}

RESULT_LABELS: dict[str, str] = {
    "correct": "正确",
    "wrong": "错误",
    "undetermined": "无法判定",
    "pending": "待揭晓",
    "unresolved": "回填未完成",
}

FORECAST_TYPE_LABELS: dict[str, str] = {
    "price_forecast_single": "个股走势",
    "price_forecast_multi": "多股对比",
    "index_or_sector_forecast": "指数板块",
    "macro_or_commodity_forecast": "宏观商品",
    "earnings_or_event_forecast": "业绩事件",
    "other": "其他",
}

ASSET_CLASS_LABELS: dict[str, str] = {
    "a_share": "A股",
    "hk": "港股",
    "us": "美股",
    "index": "指数",
    "etf": "ETF",
    "option": "期权",
    "bond": "债券",
    "commodity": "大宗商品",
    "crypto": "加密货币",
    "other": "其他",
}

ERROR_CAUSE_LABELS: dict[str, str] = {
    "missing_data": "数据缺失",
    "stale_premise": "信息滞后",
    "horizon_mismatch": "窗口错配",
    "trend_extrapolation": "趋势外推",
    "reversal_misjudged": "反转误判",
    "logic_leap": "逻辑跳跃",
    "magnitude_miss": "幅度偏差",
    "other": "其他",
}

_MARKET_CLASS = {"A_share": "a_share", "HK": "hk", "US": "us"}
_TYPE_CLASS = {
    "index": "index",
    "etf": "etf",
    "option": "option",
    "bond": "bond",
    "commodity": "commodity",
    "futures": "commodity",
    "future": "commodity",
    "crypto": "crypto",
}
_OPTION_WORDS = ("期权", "认购", "认沽", "option", "call", "put")


def _iso(v: Any) -> Any:
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    return v


def _ser_row(row: dict[str, Any]) -> dict[str, Any]:
    return {k: _iso(v) for k, v in row.items()}


def _today_bj() -> date:
    return datetime.now(BJ_TZ).date()


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(_text_of(x) for x in content)
    if isinstance(content, dict):
        if isinstance(content.get("text"), str):
            return content["text"]
        return _text_of(content.get("content"))
    return ""


def extract_question_and_answer(raw_input: dict[str, Any] | None, *, trace_id: str = "") -> tuple[str, str]:
    """Extract `(question_text, final_answer_text)` from a raw AIME/Wencai input record."""
    if not isinstance(raw_input, dict):
        return "", ""

    traces = raw_input.get("traces")
    target_trace: dict[str, Any] | None = None
    if isinstance(traces, list) and traces:
        if trace_id:
            for t in traces:
                if not isinstance(t, dict):
                    continue
                tm = t.get("meta") if isinstance(t.get("meta"), dict) else {}
                if clean_str(tm.get("trace_id")) == trace_id or clean_str(t.get("trace_id")) == trace_id:
                    target_trace = t
                    break
        if target_trace is None:
            for t in reversed(traces):
                if isinstance(t, dict):
                    target_trace = t
                    break

    msgs = target_trace.get("messages") if isinstance(target_trace, dict) else raw_input.get("messages")
    msgs = msgs if isinstance(msgs, list) else []

    question = ""
    for m in msgs:
        if isinstance(m, dict) and m.get("role") == "user":
            txt = _text_of(m.get("content")).strip()
            if txt:
                question = txt
                break
    if not question:
        meta = raw_input.get("meta") if isinstance(raw_input.get("meta"), dict) else {}
        tmeta = target_trace.get("meta") if isinstance(target_trace, dict) and isinstance(target_trace.get("meta"), dict) else {}
        question = decode_question(
            tmeta.get("question_text")
            or tmeta.get("question")
            or meta.get("question_text")
            or meta.get("question")
            or raw_input.get("question")
        )

    answer = ""
    # Prefer explicit `type == "final_answer"` first, then latest non-empty assistant message
    for m in reversed(msgs):
        if isinstance(m, dict) and m.get("type") == "final_answer":
            txt = _text_of(m.get("content")).strip()
            if txt:
                answer = txt
                break
    if not answer:
        for m in reversed(msgs):
            if isinstance(m, dict) and m.get("role") == "assistant":
                txt = _text_of(m.get("content")).strip()
                if txt:
                    answer = txt
                    break
    return question, answer


def infer_instrument_asset_class(inst: dict[str, Any] | None) -> str:
    if not isinstance(inst, dict):
        return "other"
    name = str(inst.get("name") or "").lower()
    if any(w in name for w in _OPTION_WORDS):
        return "option"
    t = clean_str(inst.get("type")) or ""
    if t in _TYPE_CLASS:
        return _TYPE_CLASS[t]
    m = clean_str(inst.get("market")) or ""
    if m in _MARKET_CLASS:
        return _MARKET_CLASS[m]
    return "other"


def infer_main_asset_class(explicit: Any, targets: list[dict[str, Any]]) -> str:
    val = clean_str(explicit)
    if val in ASSET_CLASS_LABELS:
        return val
    # Map Chinese label back to canonical code if provided
    for code, lbl in ASSET_CLASS_LABELS.items():
        if val == lbl:
            return code
    q_targets = [t for t in targets if t.get("source") == "question"]
    for pool in (
        [t for t in q_targets if t.get("eligible")],
        q_targets,
        [t for t in targets if t.get("eligible")],
        targets,
    ):
        for t in pool:
            ac = clean_str(t.get("asset_class"))
            if ac and ac in ASSET_CLASS_LABELS:
                return ac
            inst = t.get("instrument") if isinstance(t.get("instrument"), dict) else None
            if inst:
                return infer_instrument_asset_class(inst)
    return "other"


def _prediction_text(pred: Any) -> str | None:
    if pred is None:
        return None
    if isinstance(pred, str):
        return pred.strip() or None
    if isinstance(pred, dict):
        parts: list[str] = []
        for k in ("stance", "point", "low", "high", "unit", "quote"):
            v = pred.get(k)
            if v not in (None, ""):
                parts.append(f"{k}={v}" if k != "quote" else str(v))
        return " ".join(parts).strip() or None
    return str(pred)


def normalize_forecast_target(raw: dict[str, Any], idx: int) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"targets[{idx}] must be an object")
    target_id = clean_str(raw.get("target_id")) or f"t{idx + 1}"
    inst = raw.get("instrument") if isinstance(raw.get("instrument"), dict) else {}
    win = raw.get("window") if isinstance(raw.get("window"), dict) else {}
    truth = raw.get("truth") if isinstance(raw.get("truth"), dict) else {}
    verdict_obj = raw.get("verdict") if isinstance(raw.get("verdict"), dict) else {}

    inst_name = clean_str(raw.get("instrument_name") or inst.get("name"))
    inst_code = clean_str(raw.get("instrument_code") or inst.get("code"))
    inst_type = clean_str(raw.get("instrument_type") or inst.get("type"))
    inst_market = clean_str(raw.get("instrument_market") or inst.get("market"))
    asset_cls = clean_str(raw.get("asset_class"))
    if asset_cls not in ASSET_CLASS_LABELS:
        asset_cls = infer_instrument_asset_class(
            {"name": inst_name, "code": inst_code, "type": inst_type, "market": inst_market}
        )

    start_date = _parse_iso_day(raw.get("start_date") or win.get("start_date"), "target.start_date")
    end_date = _parse_iso_day(raw.get("end_date") or win.get("end_date"), "target.end_date")
    due_date = _parse_iso_day(raw.get("due_date") or raw.get("due") or truth.get("due"), "target.due_date")

    raw_pred = raw.get("prediction")
    pred_dict = raw_pred if isinstance(raw_pred, dict) else {}
    pred_text = clean_str(raw.get("prediction_text")) or _prediction_text(raw_pred) or clean_str(verdict_obj.get("prediction"))

    truth_status = clean_str(raw.get("truth_status") or truth.get("status"))
    truth_source = clean_str(raw.get("truth_source") or truth.get("source"))
    truth_answer = clean_str(
        raw.get("truth_answer")
        or (raw.get("truth") if isinstance(raw.get("truth"), str) else truth.get("answer"))
    )

    verdict_val = clean_str(
        raw.get("verdict") if isinstance(raw.get("verdict"), str) else verdict_obj.get("verdict")
    )
    rule_verdict = clean_str(raw.get("rule_verdict") or verdict_obj.get("rule_verdict"))
    error_note = clean_str(raw.get("error_note") or verdict_obj.get("error_note"))

    eligible_raw = raw.get("eligible")
    if eligible_raw is None:
        eligible_raw = raw.get("judge_eligible", True)
    eligible = bool(eligible_raw)

    raw_inelig = raw.get("ineligible_reasons")
    inelig = [str(x).strip() for x in raw_inelig if str(x).strip()] if isinstance(raw_inelig, list) else []

    extra = raw.get("extra") if isinstance(raw.get("extra"), dict) else {}
    return {
        "target_idx": idx,
        "target_id": target_id,
        "description": clean_str(raw.get("description")),
        "source": clean_str(raw.get("source")),
        "instrument_name": inst_name,
        "instrument_code": inst_code,
        "instrument_type": inst_type,
        "instrument_market": inst_market,
        "asset_class": asset_cls,
        "metric": clean_str(raw.get("metric")),
        "window_kind": clean_str(raw.get("window_kind") or win.get("kind")),
        "window_phrase": clean_str(raw.get("window_phrase") or win.get("phrase")),
        "start_date": start_date,
        "end_date": end_date,
        "due_date": due_date,
        "eligible": eligible,
        "ineligible_reasons": inelig,
        "prediction_text": pred_text,
        "prediction": pred_dict,
        "truth_status": truth_status,
        "truth_source": truth_source,
        "truth_answer": truth_answer,
        "verdict": verdict_val,
        "rule_verdict": rule_verdict,
        "error_note": error_note,
        "extra": extra,
    }


def derive_result_from_targets(targets: list[dict[str, Any]]) -> tuple[str | None, float | None, dict[str, int]]:
    counts = Counter(t["verdict"] for t in targets if t.get("verdict"))
    if not counts:
        return None, None, {}
    judged = counts["hit"] + counts["partial"] + counts["miss"]
    if judged <= 0:
        return "undetermined", None, dict(counts)
    score = round((counts["hit"] + 0.5 * counts["partial"]) / judged, 3)
    return ("correct" if score >= 0.5 else "wrong"), score, dict(counts)


def normalize_forecast_item(raw: dict[str, Any], idx: int) -> dict[str, Any]:
    """Validate minimal dashboard/query contract for one forecast upsert item."""
    if not isinstance(raw, dict):
        raise ValueError(f"items[{idx}] must be an object")

    input_id = None
    if raw.get("input_id") is not None:
        input_id = _strict_int(raw.get("input_id"), f"items[{idx}].input_id")
    model = clean_str(raw.get("model") or raw.get("version"))
    trace_id = clean_str(raw.get("trace_id"))
    if input_id is None and not (model and trace_id):
        raise ValueError(f"items[{idx}] requires input_id or both model and trace_id")

    status = (clean_str(raw.get("status")) or "").lower()
    if status not in FORECAST_STATUSES:
        raise ValueError(
            f"items[{idx}].status must be one of {sorted(FORECAST_STATUSES)}, got {raw.get('status')!r}"
        )

    has_targets = "targets" in raw and raw.get("targets") is not None
    targets: list[dict[str, Any]] = []
    if has_targets:
        raw_targets = raw.get("targets")
        if not isinstance(raw_targets, list):
            raise ValueError(f"items[{idx}].targets must be a list")
        seen_tids: set[str] = set()
        for tidx, rt in enumerate(raw_targets):
            nt = normalize_forecast_target(rt, tidx)
            if nt["target_id"] in seen_tids:
                nt["target_id"] = f"{nt['target_id']}#{tidx + 1}"
            seen_tids.add(nt["target_id"])
            targets.append(nt)

    answer_at = _parse_iso_day(raw.get("answer_at"), f"items[{idx}].answer_at")
    if answer_at is None and targets:
        due_dates = [t["due_date"] for t in targets if t.get("due_date") is not None and t.get("eligible")]
        if not due_dates:
            due_dates = [t["due_date"] for t in targets if t.get("due_date") is not None]
        if due_dates:
            answer_at = max(due_dates)
    if status == "pending" and answer_at is None:
        raise ValueError(f"items[{idx}] with status='pending' requires answer_at (YYYY-MM-DD) or targets[].due_date")

    result = clean_str(raw.get("result"))
    if result is not None:
        result = result.lower()
        if result not in FORECAST_RESULTS:
            raise ValueError(
                f"items[{idx}].result must be one of {sorted(FORECAST_RESULTS)}, got {raw.get('result')!r}"
            )
    score = to_float_or_none(raw.get("score"))
    verdict_counts = raw.get("verdict_counts") or raw.get("verdicts")
    verdict_counts = verdict_counts if isinstance(verdict_counts, dict) else {}

    if status == "revealed":
        if result is None and targets:
            derived_res, derived_score, derived_vc = derive_result_from_targets(targets)
            result = derived_res
            if score is None:
                score = derived_score
            if not verdict_counts:
                verdict_counts = derived_vc
        if result is None:
            raise ValueError(f"items[{idx}] with status='revealed' requires result ('correct'|'wrong'|'undetermined')")

    if not verdict_counts and targets:
        _, _, derived_vc = derive_result_from_targets(targets)
        verdict_counts = derived_vc

    asset_cls = infer_main_asset_class(raw.get("asset_class"), targets) if (raw.get("asset_class") or targets) else None

    quality = raw.get("quality_scores") if isinstance(raw.get("quality_scores"), dict) else (
        raw.get("quality") if isinstance(raw.get("quality"), dict) else {}
    )
    overall_quality = to_float_or_none(raw.get("overall_quality"))
    if overall_quality is None and isinstance(quality, dict):
        overall_quality = to_float_or_none(quality.get("overall") or quality.get("overall_quality"))

    is_strict = parse_tri_bool(raw.get("is_correct_strict"))
    if is_strict is None and status == "revealed" and targets:
        verdicts = [t["verdict"] for t in targets if t.get("verdict") in ("hit", "partial", "miss")]
        if verdicts:
            is_strict = all(v == "hit" for v in verdicts)

    judged_at = None
    if raw.get("judged_at"):
        try:
            judged_at = datetime.fromisoformat(str(raw["judged_at"]).replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"items[{idx}].judged_at is not a valid ISO timestamp") from exc
    elif status == "revealed":
        judged_at = datetime.now(timezone.utc)

    detail = raw.get("detail")
    if detail is not None and not isinstance(detail, dict):
        raise ValueError(f"items[{idx}].detail must be a JSON object when provided")
    extra = raw.get("extra") if isinstance(raw.get("extra"), dict) else {}

    return {
        "input_id": input_id,
        "model": model,
        "trace_id": trace_id,
        "status": status,
        "tier": clean_str(raw.get("tier")),
        "forecast_type": clean_str(raw.get("forecast_type") or raw.get("question_kind")),
        "asset_class": asset_cls,
        "horizon": clean_str(raw.get("horizon")),
        "answer_at": answer_at,
        "unverifiable_reason": clean_str(raw.get("unverifiable_reason") or raw.get("exclusion_reason")),
        "premise_failed": bool(raw.get("premise_failed", False)),
        "result": result,
        "score": score,
        "is_correct_strict": is_strict,
        "error_cause": clean_str(raw.get("error_cause")),
        "error_cause_note": clean_str(raw.get("error_cause_note")),
        "overall_quality": overall_quality,
        "quality_scores": quality,
        "verdict_counts": verdict_counts,
        "has_targets": has_targets,
        "targets": targets,
        "target_count": len(targets) if has_targets else None,
        "eligible_target_count": sum(1 for t in targets if t["eligible"]) if has_targets else None,
        "extractor_version": clean_str(raw.get("extractor_version")),
        "judge_version": clean_str(raw.get("judge_version") or raw.get("judge_prompt_version")),
        "judged_at": judged_at,
        "detail": detail,
        "extra": extra,
    }


def build_forecast_panel(record: dict[str, Any], targets: list[dict[str, Any]]) -> dict[str, Any]:
    """Build the `detail['forecast']` object rendered above the trajectory in dashboard sample detail."""
    t_out: list[dict[str, Any]] = []
    for t in targets:
        inst_parts = [x for x in (t.get("instrument_name"), t.get("instrument_code")) if x]
        t_out.append({
            "desc": t.get("description"),
            "inst": " ".join(inst_parts),
            "metric": t.get("metric"),
            "from": _iso(t.get("start_date")),
            "to": _iso(t.get("end_date")),
            "pred": (t.get("prediction_text") or "")[:400] or None,
            "truth": (t.get("truth_answer") or "")[:700] or None,
            "verdict": t.get("verdict"),
            "note": (t.get("error_note") or "")[:400] or None,
            "cls": t.get("asset_class"),
        })

    status = record.get("status") or ""
    res = record.get("result") or ""
    ftype = record.get("forecast_type") or ""
    acls = record.get("asset_class") or ""
    cause = record.get("error_cause") or ""
    return {
        "status": STATUS_LABELS.get(status, status or None),
        "result": RESULT_LABELS.get(res or status, res or status or None),
        "score": record.get("score"),
        "answer_at": _iso(record.get("answer_at")),
        "type": FORECAST_TYPE_LABELS.get(ftype, ftype or "其他"),
        "cls": ASSET_CLASS_LABELS.get(acls, acls or "其他"),
        "cause": ERROR_CAUSE_LABELS.get(cause, cause or None) if cause else None,
        "note": (record.get("error_cause_note") or "")[:500] or None,
        "targets": t_out,
    }


class ForecastStore:
    """Data-provider & idempotent result-sink backed by PG 16 + Multi-Frame Zstd."""

    def __init__(self, dc: DataCore):
        self.dc = dc

    # ------------------------------------------------------------------ 1. Supply (Inputs)

    def list_inputs(
        self,
        *,
        models: list[str] | None = None,
        since_input_id: int = 0,
        day_from: str | date | None = None,
        day_to: str | date | None = None,
        only_unwritten: bool = True,
        category_ready: bool = True,
        category_wait_minutes: int = 120,
        only_real_users: bool = False,
        include_answer: bool = False,
        include_raw: bool = False,
        limit: int = 200,
    ) -> dict[str, Any]:
        max_lim = 100 if (include_answer or include_raw) else 500
        lim = max(1, min(int(limit), max_lim))
        since_id = max(0, int(since_input_id))
        d_from = _parse_iso_day(day_from, "day_from")
        d_to = _parse_iso_day(day_to, "day_to")
        wait_mins = max(0, min(int(category_wait_minutes), 10080))

        joins = ["LEFT JOIN public.forecast_records fr ON fr.input_id = i.input_id"]
        if include_answer or include_raw:
            joins.append("LEFT JOIN public.pack_files ipf ON ipf.file_id = i.input_file_id")
        if only_real_users:
            joins.append("JOIN public.users u ON u.user_id = i.user_id AND u.is_real")

        where = ["i.product = 'aime'", "NOT i.is_deleted", "i.input_id > %s"]
        params: list[Any] = [since_id]
        if models:
            where.append("i.model = ANY(%s)")
            params.append(list(models))
        if d_from is not None:
            where.append("i.biz_day >= %s")
            params.append(d_from)
        if d_to is not None:
            where.append("i.biz_day <= %s")
            params.append(d_to)
        if only_unwritten:
            where.append("fr.forecast_id IS NULL")
        if category_ready:
            where.append(
                "(i.category_status <> 'pending' OR i.created_at <= now() - (%s * interval '1 minute'))"
            )
            params.append(wait_mins)

        blob_cols = (
            ", ipf.rel_path AS in_path, i.input_offset, i.input_len"
            if (include_answer or include_raw)
            else ""
        )
        sql = f"""
            SELECT i.input_id, i.product, i.model, i.trace_id, i.session_id,
                   i.case_id, i.batch_id, i.user_id, i.biz_day, i.request_time,
                   i.turn_index, i.session_round, i.question_text,
                   i.task_category, i.subtask_category, i.category_status,
                   i.answer_len, i.has_input_blob, i.created_at,
                   fr.status AS forecast_status
                   {blob_cols}
            FROM public.eval_inputs i
            {' '.join(joins)}
            WHERE {' AND '.join(where)}
            ORDER BY i.input_id ASC
            LIMIT %s
        """
        params.append(lim + 1)

        with self.dc.db.connection() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()

        has_more = len(rows) > lim
        rows = rows[:lim]
        root = self.dc.cfg.data_root
        items: list[dict[str, Any]] = []
        next_since = since_id
        for r in rows:
            item = {
                "input_id": int(r["input_id"]),
                "product": r["product"],
                "model": r["model"],
                "trace_id": r["trace_id"],
                "session_id": r["session_id"],
                "case_id": r["case_id"],
                "batch_id": r["batch_id"],
                "user_id": r["user_id"],
                "biz_day": _iso(r["biz_day"]),
                "request_time": _iso(r["request_time"]),
                "turn_index": int(r["turn_index"] or 0),
                "session_round": int(r["session_round"] or 1),
                "question_text": r["question_text"],
                "task_category": r["task_category"],
                "subtask_category": r["subtask_category"],
                "category_status": r["category_status"],
                "answer_len": r["answer_len"],
                "has_input_blob": bool(r["has_input_blob"]),
                "forecast_status": r["forecast_status"],
            }
            if include_answer or include_raw:
                raw_obj = None
                if r.get("in_path") and r.get("input_len"):
                    try:
                        raw_obj = pread_json(root / r["in_path"], int(r["input_offset"]), int(r["input_len"]))
                    except (OSError, EOFError, ValueError):
                        raw_obj = None
                if include_answer:
                    q_blob, ans_blob = extract_question_and_answer(raw_obj, trace_id=r["trace_id"])
                    if not item["question_text"] and q_blob:
                        item["question_text"] = q_blob
                    item["answer_text"] = ans_blob
                if include_raw:
                    item["raw_input"] = raw_obj
            next_since = item["input_id"]
            items.append(item)

        return {
            "count": len(items),
            "next_since_input_id": next_since,
            "has_more": has_more,
            "items": items,
        }

    def get_inputs_content(
        self,
        *,
        input_ids: list[int] | None = None,
        trace_items: list[dict[str, Any]] | None = None,
        include_raw: bool = False,
    ) -> dict[str, Any]:
        """Batch O(1) Zstd pread returning `(question_text, answer_text)` for chosen inputs."""
        if input_ids is not None:
            ids = _normalize_id_list(input_ids, max_len=100)
            if not ids:
                return {"count": 0, "items": [], "missing": []}
            with self.dc.db.connection() as conn:
                rows = conn.execute(
                    """
                    SELECT i.input_id, i.product, i.model, i.trace_id, i.session_id,
                           i.case_id, i.batch_id, i.biz_day, i.request_time,
                           i.question_text, i.task_category, i.subtask_category,
                           ipf.rel_path AS in_path, i.input_offset, i.input_len
                    FROM public.eval_inputs i
                    LEFT JOIN public.pack_files ipf ON ipf.file_id = i.input_file_id
                    WHERE i.input_id = ANY(%s) AND NOT i.is_deleted
                    """,
                    (ids,),
                ).fetchall()
            by_id = {int(r["input_id"]): r for r in rows}
            ordered = [by_id[i] for i in ids if i in by_id]
            missing: list[Any] = [i for i in ids if i not in by_id]
        elif trace_items is not None:
            pairs = _normalize_trace_items(trace_items, max_len=100)
            models = [m for m, _ in pairs]
            tids = [t for _, t in pairs]
            with self.dc.db.connection() as conn:
                rows = conn.execute(
                    """
                    WITH req(model, trace_id) AS (
                        SELECT * FROM unnest(%s::text[], %s::text[])
                    )
                    SELECT i.input_id, i.product, i.model, i.trace_id, i.session_id,
                           i.case_id, i.batch_id, i.biz_day, i.request_time,
                           i.question_text, i.task_category, i.subtask_category,
                           ipf.rel_path AS in_path, i.input_offset, i.input_len
                    FROM req
                    JOIN public.eval_inputs i
                      ON i.product = 'aime' AND i.model = req.model AND i.trace_id = req.trace_id
                     AND NOT i.is_deleted
                    LEFT JOIN public.pack_files ipf ON ipf.file_id = i.input_file_id
                    """,
                    (models, tids),
                ).fetchall()
            by_pair = {(r["model"], r["trace_id"]): r for r in rows}
            ordered = [by_pair[p] for p in pairs if p in by_pair]
            missing = [{"model": m, "trace_id": t} for m, t in pairs if (m, t) not in by_pair]
        else:
            raise ValueError("input_ids or items is required")

        root = self.dc.cfg.data_root
        out: list[dict[str, Any]] = []
        for r in ordered:
            raw_obj = None
            if r.get("in_path") and r.get("input_len"):
                try:
                    raw_obj = pread_json(root / r["in_path"], int(r["input_offset"]), int(r["input_len"]))
                except (OSError, EOFError, ValueError):
                    raw_obj = None
            q_blob, ans_blob = extract_question_and_answer(raw_obj, trace_id=r["trace_id"])
            entry: dict[str, Any] = {
                "input_id": int(r["input_id"]),
                "product": r["product"],
                "model": r["model"],
                "trace_id": r["trace_id"],
                "session_id": r["session_id"],
                "case_id": r["case_id"],
                "batch_id": r["batch_id"],
                "biz_day": _iso(r["biz_day"]),
                "request_time": _iso(r["request_time"]),
                "question_text": r["question_text"] or q_blob,
                "answer_text": ans_blob,
                "task_category": r["task_category"],
                "subtask_category": r["subtask_category"],
            }
            if include_raw:
                entry["raw_input"] = raw_obj
            out.append(entry)

        return {"count": len(out), "items": out, "missing": missing}

    # ------------------------------------------------------------------ 2. Read-back (Persisted Items)

    def list_items(
        self,
        *,
        models: list[str] | None = None,
        statuses: list[str] | None = None,
        due_before: str | date | None = None,
        day_from: str | date | None = None,
        day_to: str | date | None = None,
        result: str | None = None,
        error_cause: str | None = None,
        only_real_users: bool = False,
        since_input_id: int = 0,
        include_targets: bool = False,
        include_detail: bool = False,
        include_answer: bool = False,
        limit: int = 100,
    ) -> dict[str, Any]:
        max_lim = 100 if (include_detail or include_answer) else 500
        lim = max(1, min(int(limit), max_lim))
        since_id = max(0, int(since_input_id))
        d_due = _parse_iso_day(due_before, "due_before")
        d_from = _parse_iso_day(day_from, "day_from")
        d_to = _parse_iso_day(day_to, "day_to")

        if statuses:
            bad = [s for s in statuses if s not in FORECAST_STATUSES]
            if bad:
                raise ValueError(f"invalid status filter: {bad}")
        if result and result not in FORECAST_RESULTS:
            raise ValueError(f"invalid result filter: {result!r}")

        joins = ["JOIN public.eval_inputs i ON i.input_id = fr.input_id"]
        if include_detail:
            joins.append("LEFT JOIN public.pack_files dpf ON dpf.file_id = fr.detail_file_id")
        if include_answer:
            joins.append("LEFT JOIN public.pack_files ipf ON ipf.file_id = i.input_file_id")
        if only_real_users:
            joins.append("JOIN public.users u ON u.user_id = i.user_id AND u.is_real")

        where = ["fr.product = 'aime'", "NOT i.is_deleted", "fr.input_id > %s"]
        params: list[Any] = [since_id]
        if models:
            where.append("fr.model = ANY(%s)")
            params.append(list(models))
        if statuses:
            where.append("fr.status = ANY(%s)")
            params.append(list(statuses))
        if d_due is not None:
            where.append("fr.answer_at IS NOT NULL AND fr.answer_at <= %s")
            params.append(d_due)
        if d_from is not None:
            where.append("fr.biz_day >= %s")
            params.append(d_from)
        if d_to is not None:
            where.append("fr.biz_day <= %s")
            params.append(d_to)
        if result:
            where.append("fr.result = %s")
            params.append(result)
        if error_cause:
            where.append("fr.error_cause = %s")
            params.append(error_cause)

        extra_cols = ""
        if include_detail:
            extra_cols += ", dpf.rel_path AS detail_path"
        if include_answer:
            extra_cols += ", ipf.rel_path AS in_path, i.input_offset, i.input_len"

        sql = f"""
            SELECT fr.*, i.question_text, i.request_time, i.case_id, i.batch_id,
                   i.task_category, i.subtask_category, i.user_id
                   {extra_cols}
            FROM public.forecast_records fr
            {' '.join(joins)}
            WHERE {' AND '.join(where)}
            ORDER BY fr.input_id ASC
            LIMIT %s
        """
        params.append(lim + 1)

        with self.dc.db.connection() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
            has_more = len(rows) > lim
            rows = rows[:lim]

            targets_by_fid: dict[int, list[dict[str, Any]]] = defaultdict(list)
            if include_targets and rows:
                fids = [int(r["forecast_id"]) for r in rows]
                trows = conn.execute(
                    """
                    SELECT *
                    FROM public.forecast_targets
                    WHERE forecast_id = ANY(%s)
                    ORDER BY forecast_id, target_idx
                    """,
                    (fids,),
                ).fetchall()
                for tr in trows:
                    targets_by_fid[int(tr["forecast_id"])].append(_ser_row(dict(tr)))

        root = self.dc.cfg.data_root
        items: list[dict[str, Any]] = []
        next_since = since_id
        for r in rows:
            fid = int(r["forecast_id"])
            item = {
                "forecast_id": fid,
                "input_id": int(r["input_id"]),
                "product": r["product"],
                "model": r["model"],
                "trace_id": r["trace_id"],
                "session_id": r["session_id"],
                "case_id": r["case_id"],
                "batch_id": r["batch_id"],
                "user_id": r["user_id"],
                "biz_day": _iso(r["biz_day"]),
                "request_time": _iso(r["request_time"]),
                "question_text": r["question_text"],
                "task_category": r["task_category"],
                "subtask_category": r["subtask_category"],
                "status": r["status"],
                "tier": r["tier"],
                "forecast_type": r["forecast_type"],
                "asset_class": r["asset_class"],
                "horizon": r["horizon"],
                "answer_at": _iso(r["answer_at"]),
                "unverifiable_reason": r["unverifiable_reason"],
                "premise_failed": bool(r["premise_failed"]),
                "result": r["result"],
                "score": r["score"],
                "is_correct_strict": r["is_correct_strict"],
                "error_cause": r["error_cause"],
                "error_cause_note": r["error_cause_note"],
                "overall_quality": r["overall_quality"],
                "quality_scores": r["quality_scores"] or {},
                "verdict_counts": r["verdict_counts"] or {},
                "target_count": int(r["target_count"] or 0),
                "eligible_target_count": int(r["eligible_target_count"] or 0),
                "extractor_version": r["extractor_version"],
                "judge_version": r["judge_version"],
                "judged_at": _iso(r["judged_at"]),
                "updated_at": _iso(r["updated_at"]),
                "extra": r["extra"] or {},
            }
            if include_targets:
                item["targets"] = targets_by_fid.get(fid, [])
            if include_detail:
                detail_obj = None
                if r.get("detail_path") and r.get("detail_len"):
                    try:
                        detail_obj = pread_json(root / r["detail_path"], int(r["detail_offset"]), int(r["detail_len"]))
                    except (OSError, EOFError, ValueError):
                        detail_obj = None
                item["detail"] = detail_obj
            if include_answer:
                raw_obj = None
                if r.get("in_path") and r.get("input_len"):
                    try:
                        raw_obj = pread_json(root / r["in_path"], int(r["input_offset"]), int(r["input_len"]))
                    except (OSError, EOFError, ValueError):
                        raw_obj = None
                q_blob, ans_blob = extract_question_and_answer(raw_obj, trace_id=r["trace_id"])
                if not item["question_text"] and q_blob:
                    item["question_text"] = q_blob
                item["answer_text"] = ans_blob
            next_since = item["input_id"]
            items.append(item)

        return {
            "count": len(items),
            "next_since_input_id": next_since,
            "has_more": has_more,
            "items": items,
        }

    # ------------------------------------------------------------------ 3. Idempotent Sink (Upsert)

    def upsert_items(self, items: Any, *, store_detail: bool = True) -> dict[str, Any]:
        """Idempotently upsert 1..200 forecast records (and optional targets + Zstd detail)."""
        if not isinstance(items, list) or not items:
            raise ValueError("items must be a non-empty list")
        if len(items) > 200:
            raise ValueError("items batch size exceeds max 200")

        validated: list[dict[str, Any]] = []
        for idx, raw in enumerate(items):
            validated.append(normalize_forecast_item(raw, idx))

        with self.dc._local_lock, self.dc.db.transaction() as conn:
            # Resolve all referenced eval_inputs in batch
            req_ids = list({v["input_id"] for v in validated if v["input_id"] is not None})
            req_pairs = list({(v["model"], v["trace_id"]) for v in validated if v["input_id"] is None})

            inputs_by_id: dict[int, dict[str, Any]] = {}
            inputs_by_pair: dict[tuple[str, str], dict[str, Any]] = {}
            if req_ids:
                for r in conn.execute(
                    """
                    SELECT input_id, product, model, trace_id, session_id, biz_day
                    FROM public.eval_inputs
                    WHERE input_id = ANY(%s) AND NOT is_deleted
                    """,
                    (req_ids,),
                ).fetchall():
                    d = dict(r)
                    inputs_by_id[int(d["input_id"])] = d
                    inputs_by_pair[(d["model"], d["trace_id"])] = d
            if req_pairs:
                for r in conn.execute(
                    """
                    WITH req(model, trace_id) AS (
                        SELECT * FROM unnest(%s::text[], %s::text[])
                    )
                    SELECT i.input_id, i.product, i.model, i.trace_id, i.session_id, i.biz_day
                    FROM req
                    JOIN public.eval_inputs i
                      ON i.product = 'aime' AND i.model = req.model AND i.trace_id = req.trace_id
                     AND NOT i.is_deleted
                    """,
                    ([m for m, _ in req_pairs], [t for _, t in req_pairs]),
                ).fetchall():
                    d = dict(r)
                    inputs_by_id[int(d["input_id"])] = d
                    inputs_by_pair[(d["model"], d["trace_id"])] = d

            resolved: list[tuple[int, dict[str, Any], dict[str, Any]]] = []
            errors: list[dict[str, Any]] = []
            for idx, v in enumerate(validated):
                inp = (
                    inputs_by_id.get(v["input_id"])
                    if v["input_id"] is not None
                    else inputs_by_pair.get((v["model"], v["trace_id"]))
                )
                if inp is None:
                    errors.append({
                        "index": idx,
                        "input_id": v["input_id"],
                        "model": v["model"],
                        "trace_id": v["trace_id"],
                        "error": "eval_inputs row not found",
                    })
                    continue
                resolved.append((idx, v, inp))

            # Blob-First: group optional detail blobs by (model, biz_day) pack file
            blob_groups: dict[tuple[str, str], list[tuple[int, bytes, int]]] = defaultdict(list)
            if store_detail:
                for idx, v, inp in resolved:
                    if v["detail"] is not None:
                        blob_payload = v["detail"]
                    elif v["has_targets"] and v["targets"]:
                        blob_payload = {
                            "input_id": int(inp["input_id"]),
                            "model": inp["model"],
                            "trace_id": inp["trace_id"],
                            "status": v["status"],
                            "result": v["result"],
                            "targets": [
                                {k: _iso(val) for k, val in t.items()}
                                for t in v["targets"]
                            ],
                            "extra": v["extra"],
                        }
                    else:
                        continue
                    frame, raw_len = compress_record_line(blob_payload)
                    bday_str = inp["biz_day"].isoformat()
                    blob_groups[(inp["model"], bday_str)].append((idx, frame, raw_len))

            blob_ptrs: dict[int, tuple[int, int, int]] = {}
            for (b_model, b_day), frames_list in blob_groups.items():
                rel_path = forecast_rel_path(b_model, b_day, 0)
                pf = conn.execute(
                    """
                    INSERT INTO public.pack_files(domain, kind, model, biz_day, part_no, rel_path, status)
                    VALUES ('forecast', 'forecast_record', %s, %s, 0, %s, 'active')
                    ON CONFLICT (rel_path) DO UPDATE SET updated_at = now()
                    RETURNING file_id
                    """,
                    (b_model, date.fromisoformat(b_day), rel_path),
                ).fetchone()
                file_id = int(pf["file_id"])
                ptrs = append_frames_batch(
                    self.dc.cfg.data_root / rel_path,
                    [f for _, f, _ in frames_list],
                    fsync=True,
                )
                for (orig_idx, _, _), (off, ln) in zip(frames_list, ptrs):
                    blob_ptrs[orig_idx] = (file_id, off, ln)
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
                    (last_off + last_ln, sum(rl for _, _, rl in frames_list), len(frames_list), file_id),
                )

            inserted = 0
            updated = 0
            out_items: list[dict[str, Any]] = []
            for idx, v, inp in resolved:
                iid = int(inp["input_id"])
                bptr = blob_ptrs.get(idx)
                dfid = bptr[0] if bptr else None
                doff = bptr[1] if bptr else None
                dlen = bptr[2] if bptr else None

                row = conn.execute(
                    """
                    INSERT INTO public.forecast_records(
                        input_id, product, model, trace_id, session_id, biz_day,
                        status, tier, forecast_type, asset_class, horizon,
                        answer_at, unverifiable_reason, premise_failed,
                        result, score, is_correct_strict, error_cause, error_cause_note,
                        overall_quality, quality_scores, verdict_counts,
                        target_count, eligible_target_count,
                        extractor_version, judge_version, judged_at,
                        detail_file_id, detail_offset, detail_len,
                        extra, updated_at
                    )
                    VALUES (
                        %s,%s,%s,%s,%s,%s,
                        %s,%s,%s,%s,%s,
                        %s,%s,%s,
                        %s,%s,%s,%s,%s,
                        %s,%s,%s,
                        %s,%s,
                        %s,%s,%s,
                        %s,%s,%s,
                        %s,now()
                    )
                    ON CONFLICT (input_id) DO UPDATE SET
                        status = EXCLUDED.status,
                        tier = COALESCE(EXCLUDED.tier, public.forecast_records.tier),
                        forecast_type = COALESCE(EXCLUDED.forecast_type, public.forecast_records.forecast_type),
                        asset_class = COALESCE(EXCLUDED.asset_class, public.forecast_records.asset_class),
                        horizon = COALESCE(EXCLUDED.horizon, public.forecast_records.horizon),
                        answer_at = COALESCE(EXCLUDED.answer_at, public.forecast_records.answer_at),
                        unverifiable_reason = CASE
                            WHEN EXCLUDED.status IN ('unverifiable', 'unresolved')
                                THEN COALESCE(EXCLUDED.unverifiable_reason, public.forecast_records.unverifiable_reason)
                            ELSE EXCLUDED.unverifiable_reason
                        END,
                        premise_failed = EXCLUDED.premise_failed,
                        result = EXCLUDED.result,
                        score = EXCLUDED.score,
                        is_correct_strict = EXCLUDED.is_correct_strict,
                        error_cause = EXCLUDED.error_cause,
                        error_cause_note = EXCLUDED.error_cause_note,
                        overall_quality = COALESCE(EXCLUDED.overall_quality, public.forecast_records.overall_quality),
                        quality_scores = CASE
                            WHEN EXCLUDED.quality_scores <> '{}'::jsonb THEN EXCLUDED.quality_scores
                            ELSE public.forecast_records.quality_scores
                        END,
                        verdict_counts = CASE
                            WHEN EXCLUDED.verdict_counts <> '{}'::jsonb THEN EXCLUDED.verdict_counts
                            ELSE public.forecast_records.verdict_counts
                        END,
                        target_count = CASE
                            WHEN %s THEN EXCLUDED.target_count
                            ELSE public.forecast_records.target_count
                        END,
                        eligible_target_count = CASE
                            WHEN %s THEN EXCLUDED.eligible_target_count
                            ELSE public.forecast_records.eligible_target_count
                        END,
                        extractor_version = COALESCE(EXCLUDED.extractor_version, public.forecast_records.extractor_version),
                        judge_version = COALESCE(EXCLUDED.judge_version, public.forecast_records.judge_version),
                        judged_at = COALESCE(EXCLUDED.judged_at, public.forecast_records.judged_at),
                        detail_file_id = COALESCE(EXCLUDED.detail_file_id, public.forecast_records.detail_file_id),
                        detail_offset = COALESCE(EXCLUDED.detail_offset, public.forecast_records.detail_offset),
                        detail_len = COALESCE(EXCLUDED.detail_len, public.forecast_records.detail_len),
                        extra = CASE
                            WHEN EXCLUDED.extra <> '{}'::jsonb THEN public.forecast_records.extra || EXCLUDED.extra
                            ELSE public.forecast_records.extra
                        END,
                        updated_at = now()
                    RETURNING forecast_id, (xmax = 0) AS is_insert
                    """,
                    (
                        iid, inp["product"], inp["model"], inp["trace_id"], inp["session_id"] or "", inp["biz_day"],
                        v["status"], v["tier"], v["forecast_type"], v["asset_class"], v["horizon"],
                        v["answer_at"], v["unverifiable_reason"], v["premise_failed"],
                        v["result"], v["score"], v["is_correct_strict"], v["error_cause"], v["error_cause_note"],
                        v["overall_quality"], Jsonb(v["quality_scores"]), Jsonb(v["verdict_counts"]),
                        v["target_count"] or 0, v["eligible_target_count"] or 0,
                        v["extractor_version"], v["judge_version"], v["judged_at"],
                        dfid, doff, dlen,
                        Jsonb(v["extra"]),
                        v["has_targets"], v["has_targets"],
                    ),
                ).fetchone()
                fid = int(row["forecast_id"])
                if row["is_insert"]:
                    inserted += 1
                else:
                    updated += 1

                if v["has_targets"]:
                    conn.execute("DELETE FROM public.forecast_targets WHERE forecast_id = %s", (fid,))
                    for t in v["targets"]:
                        conn.execute(
                            """
                            INSERT INTO public.forecast_targets(
                                forecast_id, input_id, target_idx, target_id,
                                description, source,
                                instrument_name, instrument_code, instrument_type, instrument_market, asset_class,
                                metric, window_kind, window_phrase, start_date, end_date, due_date,
                                eligible, ineligible_reasons,
                                prediction_text, prediction,
                                truth_status, truth_source, truth_answer,
                                verdict, rule_verdict, error_note, extra
                            )
                            VALUES (
                                %s,%s,%s,%s,
                                %s,%s,
                                %s,%s,%s,%s,%s,
                                %s,%s,%s,%s,%s,%s,
                                %s,%s,
                                %s,%s,
                                %s,%s,%s,
                                %s,%s,%s,%s
                            )
                            """,
                            (
                                fid, iid, t["target_idx"], t["target_id"],
                                t["description"], t["source"],
                                t["instrument_name"], t["instrument_code"], t["instrument_type"],
                                t["instrument_market"], t["asset_class"],
                                t["metric"], t["window_kind"], t["window_phrase"],
                                t["start_date"], t["end_date"], t["due_date"],
                                t["eligible"], t["ineligible_reasons"],
                                t["prediction_text"], Jsonb(t["prediction"]),
                                t["truth_status"], t["truth_source"], t["truth_answer"],
                                t["verdict"], t["rule_verdict"], t["error_note"], Jsonb(t["extra"]),
                            ),
                        )

                out_items.append({
                    "forecast_id": fid,
                    "input_id": iid,
                    "model": inp["model"],
                    "trace_id": inp["trace_id"],
                    "status": v["status"],
                    "result": v["result"],
                    "answer_at": _iso(v["answer_at"]),
                    "target_count": v["target_count"] if v["has_targets"] else None,
                    "has_detail_blob": bptr is not None,
                })

        return {
            "accepted": len(out_items),
            "inserted": inserted,
            "updated": updated,
            "rejected": len(errors),
            "items": out_items,
            "errors": errors,
        }

    # ------------------------------------------------------------------ 4. Daily Snapshots & Summary

    def refresh_daily_snapshots(self, *, as_of: str | date | None = None, product: str = "aime") -> dict[str, Any]:
        """Compute and upsert daily accuracy snapshots for both `all` and `real` user scopes."""
        snap_day = _parse_iso_day(as_of, "as_of") or _today_bj()
        written: list[dict[str, Any]] = []
        with self.dc.db.transaction() as conn:
            for scope, real_join in (
                ("all", ""),
                ("real", "JOIN public.users u ON u.user_id = i.user_id AND u.is_real"),
            ):
                rows = conn.execute(
                    f"""
                    SELECT fr.model,
                           COUNT(*) AS scanned_cnt,
                           COUNT(*) FILTER (WHERE fr.status = 'revealed') AS revealed_cnt,
                           COUNT(*) FILTER (WHERE fr.status = 'pending') AS pending_cnt,
                           COUNT(*) FILTER (WHERE fr.status = 'unverifiable') AS unverifiable_cnt,
                           COUNT(*) FILTER (WHERE fr.status = 'unresolved') AS unresolved_cnt,
                           COUNT(*) FILTER (
                               WHERE fr.status = 'revealed' AND NOT fr.premise_failed AND fr.result = 'correct'
                           ) AS correct_cnt,
                           COUNT(*) FILTER (
                               WHERE fr.status = 'revealed' AND NOT fr.premise_failed AND fr.result IN ('correct', 'wrong')
                           ) AS total_cnt
                    FROM public.forecast_records fr
                    JOIN public.eval_inputs i ON i.input_id = fr.input_id AND NOT i.is_deleted
                    {real_join}
                    WHERE fr.product = %s
                    GROUP BY fr.model
                    ORDER BY fr.model
                    """,
                    (product,),
                ).fetchall()
                for r in rows:
                    conn.execute(
                        """
                        INSERT INTO public.forecast_daily_snapshots(
                            product, model, as_of, user_scope,
                            correct_cnt, total_cnt, revealed_cnt, pending_cnt,
                            unverifiable_cnt, unresolved_cnt, scanned_cnt, updated_at
                        )
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,now())
                        ON CONFLICT (product, model, as_of, user_scope) DO UPDATE SET
                            correct_cnt = EXCLUDED.correct_cnt,
                            total_cnt = EXCLUDED.total_cnt,
                            revealed_cnt = EXCLUDED.revealed_cnt,
                            pending_cnt = EXCLUDED.pending_cnt,
                            unverifiable_cnt = EXCLUDED.unverifiable_cnt,
                            unresolved_cnt = EXCLUDED.unresolved_cnt,
                            scanned_cnt = EXCLUDED.scanned_cnt,
                            updated_at = now()
                        """,
                        (
                            product, r["model"], snap_day, scope,
                            int(r["correct_cnt"]), int(r["total_cnt"]),
                            int(r["revealed_cnt"]), int(r["pending_cnt"]),
                            int(r["unverifiable_cnt"]), int(r["unresolved_cnt"]),
                            int(r["scanned_cnt"]),
                        ),
                    )
                    written.append({
                        "model": r["model"],
                        "as_of": snap_day.isoformat(),
                        "user_scope": scope,
                        "correct": int(r["correct_cnt"]),
                        "total": int(r["total_cnt"]),
                        "revealed": int(r["revealed_cnt"]),
                        "pending": int(r["pending_cnt"]),
                        "scanned": int(r["scanned_cnt"]),
                    })
        return {"as_of": snap_day.isoformat(), "snapshots": written}

    def summary(
        self,
        *,
        models: list[str] | None = None,
        day_from: str | date | None = None,
        day_to: str | date | None = None,
        only_real_users: bool = False,
        as_of: str | date | None = None,
    ) -> dict[str, Any]:
        """Return operational & accuracy summary of the forecast layer."""
        d_as_of = _parse_iso_day(as_of, "as_of") or _today_bj()
        d_from = _parse_iso_day(day_from, "day_from")
        d_to = _parse_iso_day(day_to, "day_to")

        real_join = "JOIN public.users u ON u.user_id = i.user_id AND u.is_real" if only_real_users else ""
        where = ["fr.product = 'aime'", "NOT i.is_deleted"]
        params: list[Any] = []
        if models:
            where.append("fr.model = ANY(%s)")
            params.append(list(models))
        if d_from is not None:
            where.append("fr.biz_day >= %s")
            params.append(d_from)
        if d_to is not None:
            where.append("fr.biz_day <= %s")
            params.append(d_to)
        where_sql = " AND ".join(where)

        with self.dc.db.connection() as conn:
            by_model_rows = conn.execute(
                f"""
                SELECT fr.model,
                       COUNT(*) AS total_records,
                       COUNT(*) FILTER (WHERE fr.status = 'skipped') AS skipped,
                       COUNT(*) FILTER (WHERE fr.status = 'no_forecast') AS no_forecast,
                       COUNT(*) FILTER (WHERE fr.status = 'unverifiable') AS unverifiable,
                       COUNT(*) FILTER (WHERE fr.status = 'pending') AS pending,
                       COUNT(*) FILTER (WHERE fr.status = 'pending' AND fr.answer_at <= %s) AS pending_due,
                       COUNT(*) FILTER (WHERE fr.status = 'unresolved') AS unresolved,
                       COUNT(*) FILTER (WHERE fr.status = 'revealed') AS revealed,
                       COUNT(*) FILTER (
                           WHERE fr.status = 'revealed' AND NOT fr.premise_failed AND fr.result = 'correct'
                       ) AS correct_cnt,
                       COUNT(*) FILTER (
                           WHERE fr.status = 'revealed' AND NOT fr.premise_failed AND fr.result = 'wrong'
                       ) AS wrong_cnt,
                       COUNT(*) FILTER (
                           WHERE fr.status = 'revealed' AND (fr.premise_failed OR fr.result = 'undetermined')
                       ) AS undetermined_cnt
                FROM public.forecast_records fr
                JOIN public.eval_inputs i ON i.input_id = fr.input_id
                {real_join}
                WHERE {where_sql}
                GROUP BY fr.model
                ORDER BY fr.model
                """,
                (d_as_of, *params),
            ).fetchall()

            cause_rows = conn.execute(
                f"""
                SELECT fr.model, COALESCE(fr.error_cause, 'other') AS error_cause, COUNT(*) AS cnt
                FROM public.forecast_records fr
                JOIN public.eval_inputs i ON i.input_id = fr.input_id
                {real_join}
                WHERE {where_sql}
                  AND fr.status = 'revealed' AND NOT fr.premise_failed AND fr.result = 'wrong'
                GROUP BY fr.model, COALESCE(fr.error_cause, 'other')
                ORDER BY cnt DESC
                """,
                tuple(params),
            ).fetchall()

            unwritten_where = ["i.product = 'aime'", "NOT i.is_deleted", "fr.forecast_id IS NULL"]
            unwritten_params: list[Any] = []
            if models:
                unwritten_where.append("i.model = ANY(%s)")
                unwritten_params.append(list(models))
            if d_from is not None:
                unwritten_where.append("i.biz_day >= %s")
                unwritten_params.append(d_from)
            if d_to is not None:
                unwritten_where.append("i.biz_day <= %s")
                unwritten_params.append(d_to)
            unwritten_row = conn.execute(
                f"""
                SELECT COUNT(*) AS cnt
                FROM public.eval_inputs i
                LEFT JOIN public.forecast_records fr ON fr.input_id = i.input_id
                {real_join}
                WHERE {' AND '.join(unwritten_where)}
                """,
                tuple(unwritten_params),
            ).fetchone()

        by_model: list[dict[str, Any]] = []
        totals: Counter[str] = Counter()
        for r in by_model_rows:
            corr = int(r["correct_cnt"])
            wrong = int(r["wrong_cnt"])
            judged = corr + wrong
            entry = {
                "model": r["model"],
                "total_records": int(r["total_records"]),
                "skipped": int(r["skipped"]),
                "no_forecast": int(r["no_forecast"]),
                "unverifiable": int(r["unverifiable"]),
                "pending": int(r["pending"]),
                "pending_due": int(r["pending_due"]),
                "unresolved": int(r["unresolved"]),
                "revealed": int(r["revealed"]),
                "correct": corr,
                "wrong": wrong,
                "undetermined": int(r["undetermined_cnt"]),
                "accuracy": round(corr / judged, 4) if judged > 0 else None,
            }
            by_model.append(entry)
            for k in (
                "total_records", "skipped", "no_forecast", "unverifiable",
                "pending", "pending_due", "unresolved", "revealed",
                "correct", "wrong", "undetermined",
            ):
                totals[k] += entry[k]

        judged_all = totals["correct"] + totals["wrong"]
        causes: dict[str, dict[str, int]] = defaultdict(dict)
        for cr in cause_rows:
            causes[cr["model"]][cr["error_cause"]] = int(cr["cnt"])

        return {
            "as_of": d_as_of.isoformat(),
            "only_real_users": bool(only_real_users),
            "unwritten_inputs": int(unwritten_row["cnt"]) if unwritten_row else 0,
            "totals": {
                **dict(totals),
                "accuracy": round(totals["correct"] / judged_all, 4) if judged_all > 0 else None,
            },
            "by_model": by_model,
            "error_causes": dict(causes),
        }
