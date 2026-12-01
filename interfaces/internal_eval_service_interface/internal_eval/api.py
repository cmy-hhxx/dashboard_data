"""HTTP REST API router and standalone server for internal_eval_service_interface (v2.0).

- Unified auth via `DATA_CORE_API_TOKENS` (`ro` GET / `rw` POST / `admin` ops; localhost exempt; `/healthz` & `/docs` public).
- Direct PG `ab_*` single source of truth via `RunStore` (`PgRunStore` in prod).
- Native 1..N candidate contract (`candidate_key` replaces `side`; no `/versions`, `/trigger-after`, `/ingest`, `/collector-events`).
"""

from __future__ import annotations

import gzip
import json
import math
import secrets
import threading
import time
import traceback
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse

from . import errors
from .compare import build_compare_payload
from .config import (
    ALLOWED_RESULT_VIEWS,
    ROLE_LEVELS,
    SEVERITY_ORDER,
    ServiceConfig,
    load_config,
    validate_eval_type,
)
from .pipeline import PipelineManager, RunQueueFullError
from .store import RUNNING_STATUSES, PgRunStore, RunStore
from .timeutil import utc_rfc3339


def _request_id() -> str:
    return "req_" + secrets.token_hex(6).upper()


def _doc_title(content: str, fallback: str) -> str:
    for line in content.splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return fallback


def _int_param(query: dict[str, list[str]], name: str, default: int, *, minimum: int = 0, maximum: int = 10000) -> int:
    vals = query.get(name)
    if not vals or not vals[-1].strip():
        return default
    try:
        parsed = int(vals[-1].strip())
    except ValueError as exc:
        raise errors.invalid(f"{name} 必须是整数", name) from exc
    if parsed < minimum or parsed > maximum:
        raise errors.invalid(f"{name} 必须在 {minimum}..{maximum} 之间", name)
    return parsed


def _bool_param(query: dict[str, list[str]], name: str, default: bool) -> bool:
    vals = query.get(name)
    if not vals or not vals[-1].strip():
        return default
    return vals[-1].strip().lower() in ("1", "true", "yes", "on")


def _str_param(query: dict[str, list[str]], name: str) -> str | None:
    vals = query.get(name)
    if not vals:
        return None
    val = vals[-1].strip()
    return val or None


def _send_json(
    handler: BaseHTTPRequestHandler,
    status: int,
    payload: Any,
    *,
    gzip_min_bytes: int = 1024,
    headers: dict[str, str] | None = None,
) -> None:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "replace")
    accepts = handler.headers.get("Accept-Encoding", "") if handler.headers else ""
    compressed = len(body) >= gzip_min_bytes and "gzip" in accepts.lower()
    if compressed:
        body = gzip.compress(body, compresslevel=5, mtime=0)
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Vary", "Accept-Encoding")
    if compressed:
        handler.send_header("Content-Encoding", "gzip")
    for k, v in (headers or {}).items():
        handler.send_header(k, v)
    handler.end_headers()
    try:
        handler.wfile.write(body)
    except (BrokenPipeError, ConnectionResetError):
        pass


class _CallerConcurrencyGuard:
    """Per-caller in-flight HTTP concurrency and sliding-window rate limiter."""

    def __init__(self, max_inflight_per_caller: int, rate_limit_per_minute: int, window_sec: float = 60.0):
        self.max_inflight_per_caller = max(1, int(max_inflight_per_caller))
        self.rate_limit_per_minute = max(0, int(rate_limit_per_minute))
        self.window_sec = max(1.0, float(window_sec))
        self._lock = threading.Lock()
        self._inflight: dict[str, int] = {}
        self._windows: dict[str, deque[float]] = {}

    def acquire(self, caller_key: str) -> None:
        now = time.monotonic()
        cutoff = now - self.window_sec
        with self._lock:
            current = self._inflight.get(caller_key, 0)
            if current >= self.max_inflight_per_caller:
                raise errors.rate_limited(
                    f"当前调用方并发请求数已达上限（{self.max_inflight_per_caller}），请稍后重试",
                    retry_after=1,
                    limit_type="caller_inflight",
                )
            if self.rate_limit_per_minute > 0:
                q = self._windows.setdefault(caller_key, deque())
                while q and q[0] <= cutoff:
                    q.popleft()
                if len(q) >= self.rate_limit_per_minute:
                    retry_after = max(1, int(math.ceil(q[0] + self.window_sec - now)))
                    raise errors.rate_limited(
                        f"请求过于频繁（上限 {self.rate_limit_per_minute} 次/{int(self.window_sec)} 秒），请在 {retry_after} 秒后重试",
                        retry_after=retry_after,
                        limit_type="caller_rate_limit",
                    )
                q.append(now)
            self._inflight[caller_key] = current + 1

    def release(self, caller_key: str) -> None:
        with self._lock:
            cur = self._inflight.get(caller_key, 0)
            if cur <= 1:
                self._inflight.pop(caller_key, None)
            else:
                self._inflight[caller_key] = cur - 1


class InternalEvalApp:
    """Self-contained HTTP application for `/api/v1/internal-eval/*`."""

    def __init__(self, cfg: ServiceConfig, store: RunStore, pipeline: PipelineManager):
        self.cfg = cfg
        self.store = store
        self.pipeline = pipeline
        self.started_at = utc_rfc3339()
        self.inflight = threading.BoundedSemaphore(cfg.max_inflight)
        self._caller_guard = _CallerConcurrencyGuard(
            cfg.max_inflight_per_caller,
            cfg.rate_limit_per_minute,
            cfg.rate_limit_window_sec,
        )

    def can_handle(self, path: str) -> bool:
        clean = path.rstrip("/")
        prefix = self.cfg.api_prefix.rstrip("/")
        return clean == prefix or clean.startswith(prefix + "/")

    def handle_http(self, handler: BaseHTTPRequestHandler) -> None:
        request_id = _request_id()
        if not self.inflight.acquire(blocking=False):
            exc = errors.rate_limited(limit_type="server_inflight")
            _send_json(
                handler,
                exc.status,
                {"request_id": request_id, "error": {"code": exc.code, "message": exc.message, "details": exc.details}},
                gzip_min_bytes=self.cfg.gzip_min_bytes,
                headers={"Retry-After": str(exc.details["retry_after"])},
            )
            return

        caller_key: str | None = None
        caller_acquired = False
        try:
            parsed = urlparse(handler.path)
            raw_path = parsed.path.rstrip("/")
            query = parse_qs(parsed.query, keep_blank_values=False)
            method = handler.command.upper()

            caller_key, is_public = self._authenticate(handler, method, raw_path)
            if not is_public:
                self._caller_guard.acquire(caller_key)
                caller_acquired = True

            status, data, extra_meta = self._dispatch(method, raw_path, query, handler)
            envelope = {
                "request_id": request_id,
                "schema_version": self.cfg.schema_version,
                "data": data,
                "meta": {
                    "service": "internal_eval_service",
                    "api_prefix": self.cfg.api_prefix,
                    "timestamp": utc_rfc3339(),
                    **(extra_meta or {}),
                },
            }
            _send_json(handler, status, envelope, gzip_min_bytes=self.cfg.gzip_min_bytes)
        except errors.ApiError as exc:
            resp_headers: dict[str, str] = {}
            if exc.status == 401:
                resp_headers["WWW-Authenticate"] = 'Bearer realm="data-core"'
            elif exc.status == 429:
                retry_after = exc.details.get("retry_after")
                if retry_after is not None:
                    resp_headers["Retry-After"] = str(retry_after)
            _send_json(
                handler,
                exc.status,
                {"request_id": request_id, "error": {"code": exc.code, "message": exc.message, "details": exc.details}},
                gzip_min_bytes=self.cfg.gzip_min_bytes,
                headers=resp_headers or None,
            )
        except Exception as exc:  # noqa: BLE001
            print(f"[internal-eval][error] {exc}\n{traceback.format_exc()}", flush=True)
            _send_json(
                handler,
                503,
                {"request_id": request_id, "error": {"code": "UNAVAILABLE", "message": "服务内部错误", "details": {"error": str(exc)}}},
                gzip_min_bytes=self.cfg.gzip_min_bytes,
            )
        finally:
            if caller_acquired and caller_key is not None:
                self._caller_guard.release(caller_key)
            self.inflight.release()

    def _authenticate(self, handler: BaseHTTPRequestHandler, method: str, raw_path: str) -> tuple[str, bool]:
        """Unified auth aligned with `pg_data_core` (`DATA_CORE_API_TOKENS`: ro / rw / admin, localhost exempt)."""
        prefix = self.cfg.api_prefix.rstrip("/")
        is_public = (
            raw_path in ("/healthz", prefix + "/healthz", prefix + "/docs")
            or raw_path.startswith(prefix + "/docs/")
        )
        client_addr = getattr(handler, "client_address", None)
        client_ip = client_addr[0] if isinstance(client_addr, tuple) and client_addr else "unknown"

        if is_public:
            return f"public:{client_ip}", True

        tokens = self.cfg.auth_tokens
        if not tokens:
            return f"open:{client_ip}", False

        if self.cfg.allow_localhost and client_ip in ("127.0.0.1", "::1"):
            return f"localhost:{client_ip}", False

        auth = (handler.headers.get("Authorization") or "").strip() if handler.headers else ""
        presented = ""
        if auth.lower().startswith("bearer "):
            presented = auth[7:].strip()
        else:
            for hdr in ("X-Api-Token", "X-API-Key"):
                val = (handler.headers.get(hdr) or "").strip() if handler.headers else ""
                if val:
                    presented = val
                    break

        matched_role: str | None = None
        if presented:
            for role, expected in tokens:
                if secrets.compare_digest(presented, expected):
                    matched_role = role
                    break

        if matched_role is None:
            raise errors.unauthorized(
                "缺少或无效的 DATA_CORE_API_TOKENS 令牌（请通过 Authorization: Bearer <token> 或 X-API-Key 传入）"
            )

        is_admin_write = (raw_path == prefix + "/config") and method in ("POST", "PUT", "PATCH", "DELETE")
        required_role = "admin" if is_admin_write else ("rw" if method in ("POST", "PUT", "PATCH", "DELETE") else "ro")
        if ROLE_LEVELS.get(matched_role, 0) < ROLE_LEVELS[required_role]:
            raise errors.forbidden(
                f"当前令牌角色为 {matched_role!r}，该接口需要至少 {required_role!r} 权限",
                role=matched_role,
                required_role=required_role,
            )

        return f"role:{matched_role}:{presented[:6]}", False

    @staticmethod
    def _read_json_body(handler: BaseHTTPRequestHandler) -> dict[str, Any]:
        try:
            length = int(handler.headers.get("Content-Length") or 0)
        except ValueError as exc:
            raise errors.invalid("Content-Length 不合法") from exc
        if length <= 0:
            return {}
        raw = handler.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8", "replace"))
        except ValueError as exc:
            raise errors.invalid("请求体不是合法 JSON") from exc
        if not isinstance(payload, dict):
            raise errors.invalid("请求体必须是 JSON 对象")
        return payload

    def _dispatch(
        self,
        method: str,
        raw_path: str,
        query: dict[str, list[str]],
        handler: BaseHTTPRequestHandler,
    ) -> tuple[int, dict[str, Any], dict[str, Any]]:
        prefix = self.cfg.api_prefix.rstrip("/")
        if raw_path == "/healthz" or raw_path == prefix + "/healthz":
            if method != "GET":
                raise errors.invalid("healthz 仅支持 GET")
            return 200, self._health(), {}

        if not raw_path.startswith(prefix):
            raise errors.not_found("未知路径", path=raw_path)

        tail = raw_path[len(prefix) :] or "/"
        parts = [unquote(seg) for seg in tail.strip("/").split("/") if seg]

        if parts and parts[0] == "docs":
            if method != "GET":
                raise errors.invalid("文档接口仅支持 GET")
            name = "/".join(parts[1:]) if len(parts) > 1 else None
            return 200, self._docs(name), {"doc": name}

        if parts and parts[0] == "filter-options" and len(parts) == 1:
            if method != "GET":
                raise errors.invalid("filter-options 仅支持 GET")
            return 200, self._filter_options(query), {}

        if parts and parts[0] == "config" and len(parts) == 1:
            if method == "GET":
                return 200, self._get_runtime_config(), {}
            if method in ("POST", "PATCH", "PUT"):
                return 200, self._update_runtime_config(self._read_json_body(handler)), {}
            raise errors.invalid("config 仅支持 GET / POST / PATCH")

        if parts and parts[0] == "runs":
            if len(parts) == 1:
                if method == "POST":
                    return self._create_run(self._read_json_body(handler))
                if method == "GET":
                    return 200, self._list_runs(query), {}
                raise errors.invalid("不支持的 HTTP 方法")

            run_id = parts[1]
            if len(parts) == 2:
                if method == "GET":
                    return 200, self._get_run(run_id), {"run_id": run_id}
                raise errors.invalid("不支持的 HTTP 方法")

            sub = parts[2]
            if len(parts) == 3:
                if sub == "cancel" and method == "POST":
                    return 200, self._cancel_run(run_id), {"run_id": run_id}
                if sub == "retry-failed" and method == "POST":
                    return 200, self._retry_failed(run_id, self._read_json_body(handler)), {"run_id": run_id}
                if sub == "candidates" and method == "POST":
                    return 201, self._append_candidates(run_id, self._read_json_body(handler)), {"run_id": run_id}
                if sub == "failures" and method == "GET":
                    return 200, self._failures(run_id, query), {"run_id": run_id}
                if sub == "events" and method == "GET":
                    return 200, self._events(run_id, query), {"run_id": run_id}
                if sub == "results" and method == "GET":
                    return 200, self._results(run_id, query), {"run_id": run_id}
                if sub == "compare" and method == "GET":
                    return 200, self._compare(run_id, query), {"run_id": run_id}

            if len(parts) == 4 and sub == "results" and parts[3] == "changes" and method == "GET":
                return 200, self._result_changes(run_id, query), {"run_id": run_id}

        raise errors.not_found("未知路径或不支持的方法", path=raw_path, method=method)

    # ---- Endpoint Handlers -------------------------------------------------

    def _health(self) -> dict[str, Any]:
        active = self.store.list_runs_by_statuses(tuple(RUNNING_STATUSES))
        queued = self.store.list_runs_by_statuses(("queued",))
        all_runs, total_runs = self.store.list_runs(limit=1, offset=0)
        return {
            "ok": True,
            "started_at": self.started_at,
            "active_runs": len(active),
            "queued_runs": len(queued),
            "total_runs": total_runs,
            "latest_run_id": all_runs[0]["run_id"] if all_runs else None,
            "config": self.cfg.public_summary(),
        }

    def _get_runtime_config(self) -> dict[str, Any]:
        active = self.store.list_runs_by_statuses(tuple(RUNNING_STATUSES))
        queued = self.store.list_runs_by_statuses(("queued",))
        return {
            **self.cfg.runtime_config_snapshot(),
            "active_runs": len(active),
            "queued_runs": len(queued),
        }

    def _update_runtime_config(self, body: dict[str, Any]) -> dict[str, Any]:
        try:
            updated = self.pipeline.update_runtime_config(body)
        except ValueError as exc:
            raise errors.invalid(str(exc)) from exc
        active = self.store.list_runs_by_statuses(tuple(RUNNING_STATUSES))
        queued = self.store.list_runs_by_statuses(("queued",))
        return {
            **updated,
            "active_runs": len(active),
            "queued_runs": len(queued),
        }

    def _filter_options(self, query: dict[str, list[str]]) -> dict[str, Any]:
        try:
            return self.store.get_filter_options(
                bench_key=_str_param(query, "bench_key"),
                model=_str_param(query, "model"),
                allowed_eval_types=self.cfg.allowed_eval_types,
            )
        except FileNotFoundError as exc:
            raise errors.not_found(str(exc)) from exc
        except ValueError as exc:
            raise errors.invalid(str(exc)) from exc

    def _create_run(self, body: dict[str, Any]) -> tuple[int, dict[str, Any], dict[str, Any]]:
        try:
            run, created = self.pipeline.submit_run(body)
        except FileNotFoundError as exc:
            raise errors.not_found(str(exc)) from exc
        except FileExistsError as exc:
            raise errors.conflict(str(exc)) from exc
        except RunQueueFullError as exc:
            raise errors.rate_limited(
                str(exc),
                retry_after=exc.retry_after,
                limit_type="run_queue_full",
                active_run_ids=exc.active_run_ids,
                queued_run_ids=exc.queued_run_ids,
                max_concurrent_runs=exc.max_concurrent_runs,
                max_queued_runs=exc.max_queued_runs,
            ) from exc
        except ValueError as exc:
            raise errors.invalid(str(exc)) from exc
        enriched = self._decorate_run(self.store.get_run_progress(run["run_id"]) or run)
        return (201 if created else 200), enriched, {"created": created, "run_id": run["run_id"]}

    def _list_runs(self, query: dict[str, list[str]]) -> dict[str, Any]:
        limit = _int_param(query, "limit", 50, minimum=1, maximum=200)
        offset = _int_param(query, "offset", 0, minimum=0, maximum=100000)
        raw_et = _str_param(query, "eval_type")
        eval_type: str | None = None
        if raw_et is not None:
            try:
                eval_type = validate_eval_type(raw_et, self.cfg.allowed_eval_types)
            except ValueError as exc:
                raise errors.invalid(str(exc), "eval_type") from exc
        runs, total = self.store.list_runs(
            model=_str_param(query, "model"),
            eval_type=eval_type,
            bench_key=_str_param(query, "bench_key"),
            status=_str_param(query, "status"),
            agent_id=_str_param(query, "agent_id"),
            limit=limit,
            offset=offset,
        )
        items = [self._decorate_run(self.store.get_run_progress(r["run_id"]) or r) for r in runs]
        return {"total": total, "limit": limit, "offset": offset, "has_more": offset + len(items) < total, "items": items}

    def _get_run(self, run_id: str) -> dict[str, Any]:
        prog = self.store.get_run_progress(run_id)
        if not prog:
            raise errors.not_found(f"任务不存在：{run_id}", run_id=run_id)
        return self._decorate_run(prog)

    def _cancel_run(self, run_id: str) -> dict[str, Any]:
        run = self.pipeline.cancel_run(run_id)
        if not run:
            raise errors.not_found(f"任务不存在：{run_id}", run_id=run_id)
        return self._decorate_run(self.store.get_run_progress(run_id) or run)

    def _retry_failed(self, run_id: str, body: dict[str, Any]) -> dict[str, Any]:
        stages = body.get("stages")
        candidate_keys = body.get("candidate_keys")
        if stages is not None and not isinstance(stages, list):
            raise errors.invalid("stages 必须是字符串列表", "stages")
        if candidate_keys is not None and not isinstance(candidate_keys, list):
            raise errors.invalid("candidate_keys 必须是字符串列表", "candidate_keys")
        try:
            res = self.pipeline.retry_failed(run_id, stages=stages, candidate_keys=candidate_keys)
        except KeyError as exc:
            raise errors.not_found(f"任务不存在：{run_id}", run_id=run_id) from exc
        except RunQueueFullError as exc:
            raise errors.rate_limited(str(exc), retry_after=exc.retry_after, limit_type="run_queue_full") from exc
        except RuntimeError as exc:
            raise errors.conflict(str(exc), run_id=run_id) from exc
        return {"run_id": run_id, **res, "run": self._decorate_run(self.store.get_run_progress(run_id) or {})}

    def _append_candidates(self, run_id: str, body: dict[str, Any]) -> dict[str, Any]:
        try:
            res = self.pipeline.append_candidates(run_id, body)
        except KeyError as exc:
            raise errors.not_found(f"任务不存在：{run_id}", run_id=run_id) from exc
        except (FileExistsError, RuntimeError) as exc:
            raise errors.conflict(str(exc), run_id=run_id) from exc
        except RunQueueFullError as exc:
            raise errors.rate_limited(
                str(exc),
                retry_after=exc.retry_after,
                limit_type="run_queue_full",
                active_run_ids=exc.active_run_ids,
                queued_run_ids=exc.queued_run_ids,
                max_concurrent_runs=exc.max_concurrent_runs,
                max_queued_runs=exc.max_queued_runs,
            ) from exc
        except ValueError as exc:
            raise errors.invalid(str(exc)) from exc
        return {**res, "run": self._decorate_run(self.store.get_run_progress(run_id) or {})}

    def _failures(self, run_id: str, query: dict[str, list[str]]) -> dict[str, Any]:
        if not self.store.get_run(run_id):
            raise errors.not_found(f"任务不存在：{run_id}", run_id=run_id)
        return self.store.list_failures(
            run_id,
            stage=_str_param(query, "stage"),
            candidate_key=_str_param(query, "candidate_key"),
            unresolved_only=_bool_param(query, "unresolved_only", True),
            limit=_int_param(query, "limit", 100, minimum=1, maximum=1000),
            offset=_int_param(query, "offset", 0, minimum=0, maximum=100000),
        )

    def _events(self, run_id: str, query: dict[str, list[str]]) -> dict[str, Any]:
        if not self.store.get_run(run_id):
            raise errors.not_found(f"任务不存在：{run_id}", run_id=run_id)
        limit = _int_param(query, "limit", 100, minimum=1, maximum=500)
        offset = _int_param(query, "offset", 0, minimum=0, maximum=100000)
        items, total = self.store.list_events(
            run_id,
            level=_str_param(query, "level"),
            stage=_str_param(query, "stage"),
            candidate_key=_str_param(query, "candidate_key"),
            limit=limit,
            offset=offset,
        )
        return {"total": total, "limit": limit, "offset": offset, "has_more": offset + len(items) < total, "items": items}

    def _results(self, run_id: str, query: dict[str, list[str]]) -> dict[str, Any]:
        run = self.store.get_run(run_id)
        if not run:
            raise errors.not_found(f"任务不存在：{run_id}", run_id=run_id)
        ckey = _str_param(query, "candidate_key")
        if ckey:
            valid_keys = [c["candidate_key"] for c in self.store.get_candidates(run_id)]
            if ckey not in valid_keys:
                raise errors.unknown_value("candidate_key", ckey, valid_keys)
        sev = _str_param(query, "severity")
        if sev and sev.upper() not in SEVERITY_ORDER:
            raise errors.unknown_value("severity", sev, list(SEVERITY_ORDER))
        view = (_str_param(query, "view") or "flat").lower()
        if view not in ALLOWED_RESULT_VIEWS:
            raise errors.unknown_value("view", view, list(ALLOWED_RESULT_VIEWS))
        data = self.store.query_results(
            run_id,
            candidate_key=ckey,
            severity=sev,
            problem_code=_str_param(query, "problem_code"),
            case_key=_str_param(query, "case_key"),
            source_origin=_str_param(query, "source_origin"),
            only_ready=_bool_param(query, "only_ready", True),
            paired_only=_bool_param(query, "paired_only", False),
            view=view,
            include_answer=_bool_param(query, "include_answer", False),
            limit=_int_param(query, "limit", 50, minimum=1, maximum=500),
            offset=_int_param(query, "offset", 0, minimum=0, maximum=100000),
        )
        data["latest_seq"] = self.store.get_latest_seq(run_id)
        data["run_status"] = run["status"]
        return data

    def _result_changes(self, run_id: str, query: dict[str, list[str]]) -> dict[str, Any]:
        run = self.store.get_run(run_id)
        if not run:
            raise errors.not_found(f"任务不存在：{run_id}", run_id=run_id)
        ckey = _str_param(query, "candidate_key")
        if ckey:
            valid_keys = [c["candidate_key"] for c in self.store.get_candidates(run_id)]
            if ckey not in valid_keys:
                raise errors.unknown_value("candidate_key", ckey, valid_keys)
        data = self.store.query_result_changes(
            run_id,
            since_seq=_int_param(query, "since", 0, minimum=0, maximum=10**9),
            candidate_key=ckey,
            limit=_int_param(query, "limit", 200, minimum=1, maximum=1000),
        )
        data["run_status"] = run["status"]
        return data

    def _compare(self, run_id: str, query: dict[str, list[str]]) -> dict[str, Any]:
        run = self.store.get_run(run_id)
        if not run:
            raise errors.not_found(f"任务不存在：{run_id}", run_id=run_id)
        candidates = self.store.get_candidates(run_id)
        targets = self.store.get_targets(run_id)
        all_cases = self.store.get_candidate_cases(run_id)
        cases_by_cand: dict[str, dict[str, dict[str, Any]]] = {c["candidate_key"]: {} for c in candidates}
        for c in all_cases:
            cases_by_cand.setdefault(c["candidate_key"], {})[c["case_key"]] = c
        try:
            payload = build_compare_payload(
                run=run,
                candidates=candidates,
                targets=targets,
                cases_by_candidate=cases_by_cand,
                baseline_key=_str_param(query, "baseline"),
                target_key=_str_param(query, "target"),
                paired_only=_bool_param(query, "paired_only", False),
                top_leaves=_int_param(query, "top_leaves", 30, minimum=1, maximum=500),
                source_origin=_str_param(query, "source_origin"),
            )
        except ValueError as exc:
            raise errors.invalid(str(exc)) from exc
        payload["latest_seq"] = self.store.get_latest_seq(run_id)
        return payload

    def _docs(self, name: str | None) -> dict[str, Any]:
        docs_dir = self.cfg.docs_dir.resolve()
        if name:
            path = (docs_dir / f"{name}.md").resolve()
            if path.parent != docs_dir or not path.is_file():
                raise errors.not_found("文档不存在", name=name)
            content = path.read_text(encoding="utf-8", errors="replace")
            return {
                "name": name,
                "title": _doc_title(content, name),
                "format": "markdown",
                "content": content,
                "updated_at": utc_rfc3339(datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)),
            }
        docs = []
        if docs_dir.is_dir():
            for path in sorted(docs_dir.glob("*.md")):
                slug = path.stem
                content = path.read_text(encoding="utf-8", errors="replace")
                docs.append(
                    {
                        "name": slug,
                        "title": _doc_title(content, slug),
                        "url": f"{self.cfg.api_prefix}/docs/{quote(slug)}",
                        "updated_at": utc_rfc3339(datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)),
                    }
                )
        return {"docs": docs}

    def _decorate_run(self, run: dict[str, Any]) -> dict[str, Any]:
        if not run:
            return run
        out = dict(run)
        if self.cfg.page_base_url and out.get("run_id"):
            out["compare_page_url"] = f"{self.cfg.page_base_url}/compare/?product=aime&round={quote(str(out['run_id']))}"
        else:
            out["compare_page_url"] = None
        return out


class _StandaloneServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128


def create_app(
    cfg: ServiceConfig | None = None,
    *,
    store: RunStore | None = None,
    engine=None,
    collector=None,
    start_worker: bool = True,
) -> InternalEvalApp:
    resolved_cfg = cfg or load_config()
    resolved_store = store if store is not None else PgRunStore(resolved_cfg)
    pipeline = PipelineManager(
        resolved_cfg,
        resolved_store,
        engine=engine,
        collector=collector,
        start_worker=start_worker,
    )
    return InternalEvalApp(resolved_cfg, resolved_store, pipeline)


def serve_standalone(app: InternalEvalApp, *, host: str | None = None, port: int | None = None, log=print) -> None:
    bind_host = host or app.cfg.host
    bind_port = port or app.cfg.port

    class StandaloneHandler(BaseHTTPRequestHandler):
        server_version = "internal-eval-service/2.0"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
            log(f"[internal-eval][http] {self.address_string()} {fmt % args}")

        def do_GET(self) -> None:  # noqa: N802
            app.handle_http(self)

        def do_POST(self) -> None:  # noqa: N802
            app.handle_http(self)

    srv = _StandaloneServer((bind_host, bind_port), StandaloneHandler)
    log(f"[internal-eval] listening on http://{bind_host}:{bind_port}{app.cfg.api_prefix}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log("[internal-eval] 退出")
    finally:
        app.pipeline.stop()
        app.store.close()
        srv.server_close()
