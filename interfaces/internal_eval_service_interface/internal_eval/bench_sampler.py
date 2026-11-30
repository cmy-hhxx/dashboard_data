"""Benchmark question normalization helpers (multi-turn history & extra_traces).

All actual bench sampling reads directly from PG `bench_sets` / `bench_items`
via `RunStore.sample_bench_targets(...)`.
"""

from __future__ import annotations

import re
from typing import Any

ORIGIN_BENCH = "bench"
ORIGIN_EXTRA = "算法提供"
ORIGIN_BOTH = "bench+算法提供"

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
