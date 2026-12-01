"""Benchmark question normalization helpers (multi-turn history & extra_traces).

All actual bench sampling reads directly from PG `bench_sets` / `bench_items`
via `RunStore.sample_bench_targets(...)`.
"""

from __future__ import annotations

import hashlib
import math
import re
from typing import Any

from .config import ALLOWED_TURN_TYPES, SEVERITY_ORDER

ORIGIN_BENCH = "bench"
ORIGIN_EXTRA = "算法提供"
ORIGIN_BOTH = "bench+算法提供"
_SEVERITY_SET = frozenset(SEVERITY_ORDER)
_ALLOWED_FILTER_KEYS = frozenset({"categories", "category", "severities", "severity", "turn_type", "turn"})

_LEADING_STAMP_RE = re.compile(
    r"^(?:\[client_id=[^\]]+\][ \t]+)?\[\d{4}-\d{2}-\d{2}T[^\]]{1,40}\][ \t]*"
)


def _clean_pool_content(content: Any) -> Any:
    if isinstance(content, str):
        return _LEADING_STAMP_RE.sub("", content).strip()
    return content


def _norm_match_text(text: Any) -> str:
    return re.sub(r"\s+", " ", _clean_pool_content(str(text or ""))).strip()


def extract_history_messages(row: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract prior conversation turns before the final target user question.

    Supports both top-level `messages`/`message_pool` and nested `traces[0].messages`/`traces[0].message_pool`.
    In `message_pool`, stops at any subsequent `role='system'` boundary so sub-agent internal prompts
    (e.g. FinQuery repeating the current query) never pollute the main conversation history.
    """
    traces = row.get("traces") if isinstance(row.get("traces"), list) else []
    t0 = traces[0] if traces and isinstance(traces[0], dict) else {}

    messages = row.get("messages")
    if not (isinstance(messages, list) and messages):
        messages = t0.get("messages")
    if isinstance(messages, list) and messages:
        last_user_idx = -1
        for idx, msg in enumerate(messages):
            if not isinstance(msg, dict):
                continue
            if msg.get("role") == "user" or msg.get("type") == "user_question":
                last_user_idx = idx

        if last_user_idx > 0:
            history: list[dict[str, Any]] = []
            for msg in messages[:last_user_idx]:
                if not isinstance(msg, dict):
                    continue
                role = msg.get("role")
                mtype = msg.get("type")
                if role not in ("user", "assistant") and mtype not in (
                    "user_question",
                    "final_answer",
                    "assistant_message",
                ):
                    continue
                content = msg.get("content")
                if content is None or (isinstance(content, str) and not content.strip()):
                    continue
                resolved_role = role or ("user" if mtype == "user_question" else "assistant")
                history.append({"role": resolved_role, "content": content})
            if history:
                return history

    pool = row.get("message_pool")
    if not (isinstance(pool, list) and pool):
        pool = t0.get("message_pool")
    if not isinstance(pool, list) or not pool:
        return []
    target_q = _norm_match_text(row.get("question") or "")
    pool_turns: list[dict[str, Any]] = []
    seen_non_system = False
    for msg in pool:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "").strip().lower()
        if role == "system":
            if seen_non_system:
                # Hit a sub-agent system prompt boundary; stop so main conversation stays pure.
                break
            continue
        seen_non_system = True
        if role not in ("user", "assistant"):
            continue
        content = _clean_pool_content(msg.get("content"))
        if content is None or (isinstance(content, str) and not content.strip()):
            continue
        if pool_turns and pool_turns[-1]["role"] == role and pool_turns[-1]["content"] == content:
            continue
        pool_turns.append({"role": role, "content": content})

    if not pool_turns:
        return []
    cut_idx = -1
    if target_q:
        for idx in range(len(pool_turns) - 1, -1, -1):
            if pool_turns[idx]["role"] == "user" and _norm_match_text(pool_turns[idx]["content"]) == target_q:
                cut_idx = idx
                break
    if cut_idx < 0:
        for idx in range(len(pool_turns) - 1, -1, -1):
            if pool_turns[idx]["role"] == "user":
                cut_idx = idx
                break
    return pool_turns[:cut_idx] if cut_idx > 0 else []


def normalize_extra_traces(raw: Any) -> list[dict[str, str]]:
    """Normalize `extra_traces` into ordered unique `{trace_id}` or `{question}` items."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("extra_traces 必须是数组（支持 trace_id 字符串、{trace_id} 或 {question} 对象）")
    items: list[dict[str, str]] = []
    seen_tids: set[str] = set()
    for idx, entry in enumerate(raw):
        if isinstance(entry, str):
            tid = entry.strip()
            if not tid or tid in seen_tids:
                continue
            seen_tids.add(tid)
            items.append({"trace_id": tid})
        elif isinstance(entry, dict):
            tid = str(entry.get("trace_id") or entry.get("id") or "").strip()
            q = str(entry.get("question") or entry.get("query") or "").strip()
            if tid:
                if tid in seen_tids:
                    continue
                seen_tids.add(tid)
                item: dict[str, str] = {"trace_id": tid}
                if q:
                    item["question"] = q
                items.append(item)
            elif q:
                items.append({"question": q})
            else:
                raise ValueError(f"extra_traces[{idx}] 缺少 trace_id 或 question")
        else:
            raise ValueError(f"extra_traces[{idx}] 必须是字符串或对象")
    return items


def validate_ratio(raw: Any) -> float | None:
    """Validate sampling `ratio` in `(0, 1]`; `None` means unspecified (default 1.0)."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError("ratio 必须是 (0, 1] 之间的数字（如 0.2 表示 20%）")
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"ratio 必须是 (0, 1] 之间的数字，收到：{raw!r}") from exc
    if not math.isfinite(val) or val <= 0.0 or val > 1.0:
        raise ValueError(f"ratio 必须在 (0, 1] 范围内（如 0.2 表示 20%），收到：{raw!r}")
    return round(val, 6)


def normalize_seed(raw: Any) -> str | None:
    """Normalize deterministic sampling `seed` (int or non-empty string)."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError("seed 必须是整数或非空字符串")
    if isinstance(raw, int):
        return str(raw)
    if isinstance(raw, str):
        clean = raw.strip()
        if not clean:
            return None
        if len(clean) > 128:
            raise ValueError("seed 长度不能超过 128 字符")
        return clean
    raise ValueError("seed 必须是整数或非空字符串")


def normalize_filters(raw: Any) -> dict[str, Any]:
    """Validate & normalize bench filter spec (`categories`, `severities`, `turn_type`).

    Canonical output omits empty dimensions:
      {
        "categories": [{"task": "个股分析"}, {"task": "宏观策略", "sub_task": "政策解读"}],
        "severities": ["P0", "P1"],
        "turn_type": "multi",
      }
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("filters 必须是 JSON 对象（支持 categories、severities、turn_type）")
    unknown = sorted(set(raw.keys()) - _ALLOWED_FILTER_KEYS)
    if unknown:
        raise ValueError(f"filters 包含不支持的字段：{unknown}（仅支持 categories、severities、turn_type）")

    out: dict[str, Any] = {}

    # 1. categories: list of "task" or {"task": "...", "sub_task"?: "...", "sub_tasks"?: [...]}
    raw_cats = raw.get("categories")
    if raw_cats is None and "category" in raw:
        raw_cats = raw.get("category")
    if raw_cats is not None:
        if isinstance(raw_cats, (str, dict)):
            raw_cats = [raw_cats]
        if not isinstance(raw_cats, list):
            raise ValueError("filters.categories 必须是数组（元素为 task 字符串或 {task, sub_task?} 对象）")
        cats: list[dict[str, str]] = []
        seen_cats: set[tuple[str, str]] = set()
        for idx, entry in enumerate(raw_cats):
            if isinstance(entry, str):
                task = entry.strip()
                if not task:
                    raise ValueError(f"filters.categories[{idx}] 不能为空字符串")
                key = (task, "")
                if key not in seen_cats:
                    seen_cats.add(key)
                    cats.append({"task": task})
            elif isinstance(entry, dict):
                task = str(entry.get("task") or entry.get("task_category") or "").strip()
                if not task:
                    raise ValueError(f"filters.categories[{idx}] 缺少必填字段 task")
                sub_single = entry.get("sub_task", entry.get("subtask", entry.get("subtask_category")))
                sub_list = entry.get("sub_tasks", entry.get("subtasks"))
                subs: list[str] = []
                if sub_single is not None:
                    s = str(sub_single).strip()
                    if s:
                        subs.append(s)
                if sub_list is not None:
                    if not isinstance(sub_list, list):
                        raise ValueError(f"filters.categories[{idx}].sub_tasks 必须是字符串数组")
                    for s_item in sub_list:
                        s = str(s_item or "").strip()
                        if s:
                            subs.append(s)
                if subs:
                    for s in subs:
                        key = (task, s)
                        if key not in seen_cats:
                            seen_cats.add(key)
                            cats.append({"task": task, "sub_task": s})
                else:
                    key = (task, "")
                    if key not in seen_cats:
                        seen_cats.add(key)
                        cats.append({"task": task})
            else:
                raise ValueError(f"filters.categories[{idx}] 必须是字符串或 {{task, sub_task?}} 对象")
        if cats:
            out["categories"] = cats

    # 2. severities: list of P0..P4 / GOLD
    raw_sevs = raw.get("severities")
    if raw_sevs is None and "severity" in raw:
        raw_sevs = raw.get("severity")
    if raw_sevs is not None:
        if isinstance(raw_sevs, str):
            raw_sevs = [raw_sevs]
        if not isinstance(raw_sevs, list):
            raise ValueError(f"filters.severities 必须是数组（可选枚举：{list(SEVERITY_ORDER)}）")
        sevs: list[str] = []
        for idx, s in enumerate(raw_sevs):
            sv = str(s or "").strip().upper()
            if sv not in _SEVERITY_SET:
                raise ValueError(
                    f"filters.severities[{idx}]={s!r} 不合法（可选枚举：{list(SEVERITY_ORDER)}）"
                )
            if sv not in sevs:
                sevs.append(sv)
        if sevs:
            out["severities"] = sevs

    # 3. turn_type: single | multi
    raw_turn = raw.get("turn_type")
    if raw_turn is None and "turn" in raw:
        raw_turn = raw.get("turn")
    if raw_turn is not None and str(raw_turn).strip() != "":
        tv = str(raw_turn).strip().lower()
        if tv not in ALLOWED_TURN_TYPES:
            raise ValueError(f"filters.turn_type={raw_turn!r} 不合法（可选枚举：{list(ALLOWED_TURN_TYPES)}）")
        out["turn_type"] = tv

    return out


def matches_filters(item: dict[str, Any], filters: dict[str, Any] | None) -> bool:
    """Return True if a candidate bench row matches all specified filter dimensions."""
    if not filters:
        return True

    cats = filters.get("categories")
    if cats:
        item_task = str(item.get("task") or item.get("task_category") or "").strip()
        item_sub = str(item.get("subtask") or item.get("sub_task") or item.get("subtask_category") or "").strip()
        cat_ok = False
        for c in cats:
            if isinstance(c, str):
                want_task = c.strip()
                want_sub = ""
            elif isinstance(c, dict):
                want_task = str(c.get("task") or "").strip()
                want_sub = str(c.get("sub_task") or c.get("subtask") or "").strip()
            else:
                continue
            if item_task != want_task:
                continue
            if want_sub and item_sub != want_sub:
                continue
            cat_ok = True
            break
        if not cat_ok:
            return False

    sevs = filters.get("severities")
    if sevs:
        item_sev = str(item.get("bench_severity") or item.get("severity") or "").strip().upper()
        if item_sev not in sevs:
            return False

    want_turn = filters.get("turn_type")
    if want_turn:
        raw_turn = str(item.get("turn") or item.get("turn_type") or "").strip().lower()
        tidx = int(item.get("turn_index") or 0)
        sround = int(item.get("session_round") or 1)
        eff_turn = "multi" if (raw_turn == "multi" or tidx > 1 or sround > 1) else "single"
        if eff_turn != want_turn:
            return False

    return True


def deterministic_sample(
    items: list[dict[str, Any]],
    *,
    ratio: float = 1.0,
    seed: str | None = None,
) -> list[dict[str, Any]]:
    """Deterministically sample `max(1, round(N * ratio))` items using `md5(seed\\x1fkey)`."""
    if not items:
        return []
    eff_ratio = 1.0 if ratio is None else float(ratio)
    if eff_ratio >= 1.0 and seed is None:
        return list(items)
    target_n = len(items) if eff_ratio >= 1.0 else max(1, min(len(items), int(round(len(items) * eff_ratio))))
    seed_str = str(seed if seed is not None else "0")

    def _sort_key(pair: tuple[int, dict[str, Any]]) -> tuple[str, int]:
        idx, it = pair
        ident = str(it.get("source_trace_id") or it.get("trace_id") or it.get("question") or it.get("question_text") or idx)
        digest = hashlib.md5(f"{seed_str}\x1f{ident}".encode("utf-8")).hexdigest()
        return (digest, idx)

    ordered = [it for _, it in sorted(enumerate(items), key=_sort_key)]
    return ordered[:target_n]
