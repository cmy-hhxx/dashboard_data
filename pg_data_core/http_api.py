"""HTTP Gateway for the Unified 5003 Data Core (`/api/v1/data-core/*`).

Mounted cleanly inside 5003 (`analysis_api/server.py`) alongside `/api/v1/analysis/*`
and `/api/v1/internal-eval/*`. Provides a single-writer HTTP endpoint & standardized
read/query gateway so all evaluation, clustering, dynamic bench, AB test, and
Eval-of-Eval pipelines interact through PG 16 + Multi-Frame Zstd consistently.
"""

from __future__ import annotations

import gzip
import json
import os
import secrets
import traceback
from datetime import date, datetime
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from .api_docs import (
    PREFIX,
    allowed_methods_for_path,
    build_docs_index,
    find_endpoint_doc,
    render_docs_markdown,
    render_endpoint_markdown,
    suggest_route_hint,
)
from .config import load_config
from .core import DataCore
from .bench_ab import BenchABStore
from .eval_eval import EvalEvalStore
from .forecasts import ForecastStore
from .queries import DataCoreQueries
from .reconcile import reconcile_tails

ROLE_LEVELS = {"ro": 1, "rw": 2, "admin": 3}


def _json_default(obj: Any) -> str:
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    return str(obj)


def _parse_csv(raw: str | None) -> list[str]:
    if not raw:
        return []
    return list(dict.fromkeys(p.strip() for p in str(raw).split(",") if p.strip()))


def _parse_optional_bool(val: Any) -> bool | None:
    if val is None or val == "":
        return None
    if isinstance(val, bool):
        return val
    low = str(val).strip().lower()
    if low in ("1", "true", "yes"):
        return True
    if low in ("0", "false", "no"):
        return False
    raise ValueError(f"invalid boolean value: {val!r}")


def _parse_bool(val: Any, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("1", "true", "yes")


def _parse_int(val: Any, default: int, *, lo: int | None = None, hi: int | None = None, name: str = "param") -> int:
    if val is None or val == "":
        n = default
    elif isinstance(val, bool):
        raise ValueError(f"{name} must be an integer")
    else:
        try:
            n = int(val)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{name} must be an integer") from exc
    if lo is not None:
        n = max(lo, n)
    if hi is not None:
        n = min(hi, n)
    return n


def _parse_optional_int(val: Any, name: str = "param") -> int | None:
    if val is None or val == "":
        return None
    return _parse_int(val, 0, name=name)


def _parse_tokens(raw: str) -> tuple[set[str], dict[str, str]]:
    """Parse `DATA_CORE_API_TOKENS` supporting `ro:<tok>`, `rw:<tok>`, `admin:<tok>`, or bare `<tok>`."""
    tokens: set[str] = set()
    roles: dict[str, str] = {}
    for part in (raw or "").split(","):
        p = part.strip()
        if not p:
            continue
        if ":" in p:
            prefix, tok = p.split(":", 1)
            prefix = prefix.strip().lower()
            tok = tok.strip()
            if not tok:
                continue
            role = prefix if prefix in ROLE_LEVELS else "rw"
            tokens.add(tok)
            roles[tok] = role
        else:
            tokens.add(p)
            roles[p] = "rw"
    return tokens, roles


class DataCoreHTTPApp:
    """Thread-safe HTTP adapter around `DataCore`, `DataCoreQueries`, `BenchABStore`, and `EvalEvalStore`."""

    def __init__(self, *, data_root: str | None = None, log=print):
        self.log = log
        self.cfg = load_config(role="rw", data_root=data_root)
        self.admin_cfg = load_config(role="admin", data_root=data_root)
        self.dc = DataCore(self.cfg, min_pool=2, max_pool=16)
        self.queries = DataCoreQueries(self.dc)
        self.bench_ab = BenchABStore(self.dc)
        self.eval_eval = EvalEvalStore(self.dc)
        self.forecasts = ForecastStore(self.dc)
        raw_toks = os.environ.get("DATA_CORE_API_TOKENS") or ""
        self.tokens, self.token_roles = _parse_tokens(raw_toks)
        self.allow_localhost = os.environ.get("DATA_CORE_ALLOW_LOCALHOST", "true").lower() in ("1", "true", "yes")
        self.log(
            f"[data-core] mounted {PREFIX} -> PG {self.cfg.pg_host}:{self.cfg.pg_port}/{self.cfg.pg_database} "
            f"(data_root={self.cfg.data_root})"
        )

    def _queries(self) -> DataCoreQueries:
        q = getattr(self, "queries", None)
        return q if q is not None else DataCoreQueries(self.dc)

    def _bench_ab(self) -> BenchABStore:
        b = getattr(self, "bench_ab", None)
        return b if b is not None else BenchABStore(self.dc)

    def _eval_eval(self) -> EvalEvalStore:
        e = getattr(self, "eval_eval", None)
        return e if e is not None else EvalEvalStore(self.dc)

    def _forecasts(self) -> ForecastStore:
        f = getattr(self, "forecasts", None)
        return f if f is not None else ForecastStore(self.dc)

    def can_handle(self, path: str) -> bool:
        return path == PREFIX or path.startswith(PREFIX + "/")

    def _extract_token(self, handler) -> str:
        auth = (handler.headers.get("Authorization") or "").strip()
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        for header_name in ("X-Api-Token", "X-API-Key"):
            x_tok = (handler.headers.get(header_name) or "").strip()
            if x_tok:
                return x_tok
        return ""

    def _resolve_role(self, handler) -> str | None:
        tokens = getattr(self, "tokens", set()) or set()
        token_roles = getattr(self, "token_roles", None)
        if not tokens and not token_roles:
            return "admin"
        if getattr(self, "allow_localhost", True):
            client_ip = (handler.client_address[0] if handler.client_address else "") or ""
            if client_ip in ("127.0.0.1", "::1"):
                return "admin"
        cand = self._extract_token(handler)
        if not cand:
            return None
        if isinstance(token_roles, dict) and token_roles:
            for valid_tok, role in token_roles.items():
                if secrets.compare_digest(cand, valid_tok):
                    return role if role in ROLE_LEVELS else "rw"
            return None
        for valid_tok in tokens:
            if secrets.compare_digest(cand, valid_tok):
                return "rw"
        return None

    def _authorized(self, handler) -> bool:
        return self._resolve_role(handler) is not None

    def _require_role(self, handler, req_id: str, min_role: str) -> bool:
        role = self._resolve_role(handler)
        if role is None:
            self._send_error(
                handler,
                401,
                req_id,
                "UNAUTHORIZED",
                "missing or invalid token",
                hint=f"Pass Authorization: Bearer <token>, X-Api-Token, or X-API-Key. Public docs: GET {PREFIX}/docs",
            )
            return False
        if ROLE_LEVELS.get(role, 0) < ROLE_LEVELS.get(min_role, 99):
            self._send_error(
                handler,
                403,
                req_id,
                "FORBIDDEN",
                f"insufficient role: endpoint requires '{min_role}', token has '{role}'",
                hint=f"Use a token with '{min_role}' (or higher) privileges.",
            )
            return False
        return True

    @staticmethod
    def _send_json(handler, status: int, payload: dict[str, Any], *, extra_headers: dict[str, str] | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=_json_default).encode("utf-8", "replace")
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Cache-Control", "no-store")
        for k, v in (extra_headers or {}).items():
            handler.send_header(k, v)
        handler.end_headers()
        try:
            handler.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    @staticmethod
    def _send_markdown(handler, status: int, text: str) -> None:
        body = text.encode("utf-8", "replace")
        handler.send_response(status)
        handler.send_header("Content-Type", "text/markdown; charset=utf-8")
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        try:
            handler.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    @staticmethod
    def _wants_markdown(handler, query: dict[str, str]) -> bool:
        fmt = (query.get("format") or "").strip().lower()
        if fmt in ("md", "markdown"):
            return True
        if fmt == "json":
            return False
        accept = (handler.headers.get("Accept") or "").lower() if getattr(handler, "headers", None) else ""
        return "text/markdown" in accept

    @staticmethod
    def _read_json(handler) -> dict[str, Any]:
        raw_len = handler.headers.get("Content-Length") or "0"
        try:
            length = int(raw_len)
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid Content-Length header") from exc
        if length <= 0:
            return {}
        raw = handler.rfile.read(length)
        if (handler.headers.get("Content-Encoding") or "").strip().lower() == "gzip":
            try:
                raw = gzip.decompress(raw)
            except (OSError, EOFError) as exc:
                raise ValueError(f"invalid gzip body: {exc}") from exc
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"invalid JSON body: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def _refresh_stats_views_admin(self, *, concurrently: bool = True) -> dict[str, float]:
        admin_cfg = getattr(self, "admin_cfg", None)
        if admin_cfg is None:
            return self.dc.refresh_stats_views(concurrently=concurrently)
        with DataCore(admin_cfg, min_pool=1, max_pool=2) as adc:
            return adc.refresh_stats_views(concurrently=concurrently)

    def _send_error(
        self,
        handler,
        status: int,
        req_id: str,
        code: str,
        message: str,
        *,
        hint: str | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        err: dict[str, Any] = {"code": code, "message": message}
        if hint:
            err["hint"] = hint
        self._send_json(handler, status, {"request_id": req_id, "error": err}, extra_headers=extra_headers)

    def _handle_docs(self, handler, req_id: str, tail: str, query: dict[str, str]) -> None:
        wants_md = self._wants_markdown(handler, query)
        selector = ""
        if tail.startswith("/docs/"):
            selector = unquote(tail[len("/docs/") :]).strip("/")
        elif query.get("path"):
            selector = query["path"].strip()

        if selector:
            ep = find_endpoint_doc(selector)
            if ep is None:
                self._send_error(
                    handler,
                    404,
                    req_id,
                    "NOT_FOUND",
                    f"unknown endpoint doc: {selector}",
                    hint=f"See GET {PREFIX}/docs for valid slugs and paths.",
                )
                return
            if wants_md:
                self._send_markdown(handler, 200, render_endpoint_markdown(ep))
                return
            self._send_json(
                handler,
                200,
                {
                    "request_id": req_id,
                    "data": {
                        "slug": ep["slug"],
                        "group": ep["group"],
                        "method": ep["method"],
                        "path": f"{PREFIX}{ep['path']}",
                        "auth": ep["auth"],
                        "role": ep.get("role", "rw" if ep["auth"] else "public"),
                        "summary": ep["summary"],
                        "params": ep["params"],
                        "example": ep["example"],
                        "returns": ep["returns"],
                    },
                },
            )
            return

        if wants_md:
            self._send_markdown(handler, 200, render_docs_markdown())
            return
        self._send_json(handler, 200, {"request_id": req_id, "data": build_docs_index()})

    def _handle_get(self, handler, req_id: str, tail: str, query: dict[str, str]) -> None:
        if tail == "/detail/by-trace":
            if not self._require_role(handler, req_id, "ro"):
                return
            detail = self._queries().read_enriched_detail(
                model=query.get("model"),
                trace_id=query.get("trace_id"),
                text_mode=query.get("text_mode", "raw"),
                include_blobs=_parse_bool(query.get("include_blobs"), True),
            )
            self._send_json(handler, 200, {"request_id": req_id, "data": detail})
            return

        if tail.startswith("/detail/"):
            if not self._require_role(handler, req_id, "ro"):
                return
            raw_id = tail[len("/detail/") :]
            try:
                iid = int(raw_id)
            except ValueError as exc:
                raise ValueError(f"input_id must be an integer, got {raw_id!r}") from exc
            detail = self._queries().read_enriched_detail(
                input_id=iid,
                text_mode=query.get("text_mode", "raw"),
                include_blobs=_parse_bool(query.get("include_blobs"), True),
            )
            self._send_json(handler, 200, {"request_id": req_id, "data": detail})
            return

        if tail == "/human-read/pending":
            if not self._require_role(handler, req_id, "ro"):
                return
            items = self.dc.list_pending_human_read(
                models=_parse_csv(query.get("models")) or None,
                dates=_parse_csv(query.get("dates")) or None,
                kinds=_parse_csv(query.get("kinds")) or None,
                prompt_version=query.get("prompt_version") or "",
                include_failed=_parse_bool(query.get("include_failed"), False),
                limit=_parse_int(query.get("limit"), 100, lo=1, hi=500, name="limit"),
            )
            self._send_json(handler, 200, {"request_id": req_id, "data": {"items": items}})
            return

        if tail == "/monitor/summary":
            if not self._require_role(handler, req_id, "ro"):
                return
            summary = self.dc.get_monitor_summary(models=_parse_csv(query.get("models")) or None)
            self._send_json(handler, 200, {"request_id": req_id, "data": summary})
            return

        if tail == "/categories/pending":
            if not self._require_role(handler, req_id, "ro"):
                return
            items = self.dc.list_pending_categories(
                models=_parse_csv(query.get("models")) or None,
                biz_day_from=query.get("biz_day_from"),
                biz_day_to=query.get("biz_day_to"),
                dates=_parse_csv(query.get("dates")) or None,
                skip_hex32=_parse_bool(query.get("skip_hex32"), True),
                include_empty=_parse_bool(query.get("include_empty"), False),
                limit=_parse_int(query.get("limit"), 500, lo=1, hi=5000, name="limit"),
            )
            self._send_json(handler, 200, {"request_id": req_id, "data": {"count": len(items), "items": items}})
            return

        if tail == "/status/traces":
            if not self._require_role(handler, req_id, "ro"):
                return
            res = self.dc.get_trace_statuses(
                models=_parse_csv(query.get("models")) or None,
                biz_day_from=query.get("biz_day_from"),
                biz_day_to=query.get("biz_day_to"),
                eval_status=query.get("eval_status"),
                eval_coverage=query.get("eval_coverage"),
                is_attributed=_parse_optional_bool(query.get("is_attributed")),
                is_clustered=_parse_optional_bool(query.get("is_clustered")),
                has_human_read=_parse_optional_bool(query.get("has_human_read")),
                category_status=query.get("category_status"),
                include_deleted=_parse_bool(query.get("include_deleted"), False),
                limit=_parse_int(query.get("limit"), 100, lo=1, hi=500, name="limit"),
                offset=_parse_int(query.get("offset"), 0, lo=0, name="offset"),
            )
            self._send_json(handler, 200, {"request_id": req_id, "data": res})
            return

        if tail == "/query/overview":
            if not self._require_role(handler, req_id, "ro"):
                return
            res = self._queries().query_overview(
                models=_parse_csv(query.get("models")) or None,
                biz_day_from=query.get("biz_day_from"),
                biz_day_to=query.get("biz_day_to"),
                source=query.get("source"),
                is_real=_parse_optional_bool(query.get("is_real")),
                is_lost=_parse_optional_bool(query.get("is_lost")),
                group_by=query.get("group_by") or "day,model",
                realtime=_parse_bool(query.get("realtime"), False),
                limit=_parse_int(query.get("limit"), 500, lo=1, hi=2000, name="limit"),
            )
            self._send_json(handler, 200, {"request_id": req_id, "data": res})
            return

        if tail == "/query/intents":
            if not self._require_role(handler, req_id, "ro"):
                return
            res = self._queries().query_intents(
                models=_parse_csv(query.get("models")) or None,
                biz_day_from=query.get("biz_day_from"),
                biz_day_to=query.get("biz_day_to"),
                taxonomy_version=query.get("taxonomy_version"),
                task_category=query.get("task_category"),
                limit=_parse_int(query.get("limit"), 500, lo=1, hi=2000, name="limit"),
            )
            self._send_json(handler, 200, {"request_id": req_id, "data": res})
            return

        if tail == "/query/clusters":
            if not self._require_role(handler, req_id, "ro"):
                return
            res = self._queries().query_clusters(
                models=_parse_csv(query.get("models")) or None,
                biz_day_from=query.get("biz_day_from"),
                biz_day_to=query.get("biz_day_to"),
                l1_stage=query.get("l1_stage"),
                l2_mechanism=query.get("l2_mechanism"),
                l3_leaf=query.get("l3_leaf"),
                component=query.get("component"),
                severity=query.get("severity"),
                group_by=query.get("group_by") or "l3",
                limit=_parse_int(query.get("limit"), 500, lo=1, hi=2000, name="limit"),
            )
            self._send_json(handler, 200, {"request_id": req_id, "data": res})
            return

        if tail == "/query/traces":
            if not self._require_role(handler, req_id, "ro"):
                return
            res = self._queries().query_traces(
                models=_parse_csv(query.get("models")) or None,
                biz_day_from=query.get("biz_day_from"),
                biz_day_to=query.get("biz_day_to"),
                source=query.get("source"),
                is_real=_parse_optional_bool(query.get("is_real")),
                is_lost=_parse_optional_bool(query.get("is_lost")),
                eval_status=query.get("eval_status"),
                is_attributed=_parse_optional_bool(query.get("is_attributed")),
                is_clustered=_parse_optional_bool(query.get("is_clustered")),
                has_human_read=_parse_optional_bool(query.get("has_human_read")),
                category_status=query.get("category_status"),
                severities=_parse_csv(query.get("severities") or query.get("severity")) or None,
                cluster_code=query.get("cluster_code"),
                task_category=query.get("task_category"),
                subtask_category=query.get("subtask_category"),
                evaluator_version=query.get("evaluator_version"),
                user_ids=_parse_csv(query.get("user_ids")) or None,
                trace_ids=_parse_csv(query.get("trace_ids")) or None,
                q=query.get("q"),
                sort=query.get("sort") or "newest",
                limit=_parse_int(query.get("limit"), 50, lo=1, hi=200, name="limit"),
                offset=_parse_int(query.get("offset"), 0, lo=0, name="offset"),
            )
            self._send_json(handler, 200, {"request_id": req_id, "data": res})
            return

        if tail == "/query/speed":
            if not self._require_role(handler, req_id, "ro"):
                return
            res = self._queries().query_speed(
                hours=_parse_int(query.get("hours"), 48, lo=1, hi=720, name="hours"),
                bucket_minutes=_parse_int(query.get("bucket_minutes"), 15, lo=1, hi=1440, name="bucket_minutes"),
                models=_parse_csv(query.get("models")) or None,
            )
            self._send_json(handler, 200, {"request_id": req_id, "data": res})
            return

        if tail == "/clusters/trees":
            if not self._require_role(handler, req_id, "ro"):
                return
            trees = self._queries().list_cluster_trees(
                model=query.get("model"),
                current_only=_parse_bool(query.get("current_only"), True),
                include_nodes=_parse_bool(query.get("include_nodes"), False),
            )
            self._send_json(handler, 200, {"request_id": req_id, "data": {"trees": trees}})
            return

        if tail == "/benches":
            if not self._require_role(handler, req_id, "ro"):
                return
            benches = self._bench_ab().list_benches(
                model=query.get("model"),
                bench_type=query.get("bench_type"),
                include_frozen=_parse_bool(query.get("include_frozen"), True),
            )
            self._send_json(handler, 200, {"request_id": req_id, "data": {"benches": benches}})
            return

        if tail == "/benches/references":
            if not self._require_role(handler, req_id, "ro"):
                return
            refs = self._bench_ab().list_references(
                input_id=_parse_optional_int(query.get("input_id"), "input_id"),
                trace_id=query.get("trace_id"),
                question_hash=query.get("question_hash"),
                ref_type=query.get("ref_type"),
                active_only=_parse_bool(query.get("active_only"), True),
                limit=_parse_int(query.get("limit"), 100, lo=1, hi=1000, name="limit"),
            )
            self._send_json(handler, 200, {"request_id": req_id, "data": {"references": refs}})
            return

        if tail.startswith("/benches/"):
            if not self._require_role(handler, req_id, "ro"):
                return
            sub = tail[len("/benches/") :]
            if sub.endswith("/items"):
                bkey = unquote(sub[: -len("/items")]).strip("/")
                res = self._bench_ab().list_bench_items(
                    bkey,
                    min_tier=_parse_optional_int(query.get("min_tier"), "min_tier"),
                    severity=query.get("severity"),
                    stratum=query.get("stratum"),
                    turn_type=query.get("turn_type"),
                    limit=_parse_int(query.get("limit"), 100, lo=1, hi=1000, name="limit"),
                    offset=_parse_int(query.get("offset"), 0, lo=0, name="offset"),
                    include_payload=_parse_bool(query.get("include_payload"), False),
                )
                self._send_json(handler, 200, {"request_id": req_id, "data": res})
                return
            if "/" not in sub:
                bkey = unquote(sub).strip("/")
                self._send_json(handler, 200, {"request_id": req_id, "data": self._bench_ab().get_bench(bkey)})
                return

        if tail == "/ab/rounds":
            if not self._require_role(handler, req_id, "ro"):
                return
            rounds = self._bench_ab().list_ab_rounds(
                model=query.get("model"),
                eval_type=query.get("eval_type"),
                status=query.get("status"),
                limit=_parse_int(query.get("limit"), 50, lo=1, hi=200, name="limit"),
            )
            self._send_json(handler, 200, {"request_id": req_id, "data": {"rounds": rounds}})
            return

        if tail.startswith("/ab/rounds/"):
            if not self._require_role(handler, req_id, "ro"):
                return
            sub = tail[len("/ab/rounds/") :]
            if sub.endswith("/cases"):
                rkey = unquote(sub[: -len("/cases")]).strip("/")
                res = self._bench_ab().list_ab_cases(
                    rkey,
                    candidate_key=query.get("candidate_key"),
                    status=query.get("status"),
                    severity=query.get("severity"),
                    since_seq=_parse_optional_int(query.get("since_seq"), "since_seq"),
                    limit=_parse_int(query.get("limit"), 100, lo=1, hi=500, name="limit"),
                    offset=_parse_int(query.get("offset"), 0, lo=0, name="offset"),
                    include_payload=_parse_bool(query.get("include_payload"), False),
                    text_mode=query.get("text_mode") or "raw",
                )
                self._send_json(handler, 200, {"request_id": req_id, "data": res})
                return
            if "/" not in sub:
                rkey = unquote(sub).strip("/")
                res = self._bench_ab().get_ab_round(
                    rkey,
                    baseline_key=query.get("baseline_key"),
                    target_key=query.get("target_key"),
                )
                self._send_json(handler, 200, {"request_id": req_id, "data": res})
                return

        if tail == "/eval-eval/versions":
            if not self._require_role(handler, req_id, "ro"):
                return
            vers = self._eval_eval().list_versions(
                status=query.get("status"),
                limit=_parse_int(query.get("limit"), 100, lo=1, hi=500, name="limit"),
            )
            self._send_json(handler, 200, {"request_id": req_id, "data": {"versions": vers}})
            return

        if tail == "/eval-eval/sets":
            if not self._require_role(handler, req_id, "ro"):
                return
            sets = self._eval_eval().list_regression_sets(active_only=_parse_bool(query.get("active_only"), False))
            self._send_json(handler, 200, {"request_id": req_id, "data": {"sets": sets}})
            return

        if tail.startswith("/eval-eval/sets/") and tail.endswith("/cases"):
            if not self._require_role(handler, req_id, "ro"):
                return
            skey = unquote(tail[len("/eval-eval/sets/") : -len("/cases")]).strip("/")
            res = self._eval_eval().list_regression_cases(
                skey,
                case_type=query.get("case_type"),
                review_status=query.get("review_status"),
                include_payload=_parse_bool(query.get("include_payload"), False),
                limit=_parse_int(query.get("limit"), 500, lo=1, hi=2000, name="limit"),
                offset=_parse_int(query.get("offset"), 0, lo=0, name="offset"),
            )
            self._send_json(handler, 200, {"request_id": req_id, "data": res})
            return

        if tail == "/eval-eval/runs":
            if not self._require_role(handler, req_id, "ro"):
                return
            runs = self._eval_eval().list_runs(
                evaluator_version=query.get("evaluator_version"),
                set_key=query.get("set_key"),
                run_kind=query.get("run_kind"),
                limit=_parse_int(query.get("limit"), 50, lo=1, hi=200, name="limit"),
            )
            self._send_json(handler, 200, {"request_id": req_id, "data": {"runs": runs}})
            return

        if tail.startswith("/eval-eval/runs/"):
            if not self._require_role(handler, req_id, "ro"):
                return
            raw_rid = tail[len("/eval-eval/runs/") :]
            if "/" not in raw_rid:
                try:
                    rid = int(raw_rid)
                except ValueError as exc:
                    raise ValueError(f"run_id must be an integer, got {raw_rid!r}") from exc
                res = self._eval_eval().get_run(rid, include_trials=_parse_bool(query.get("include_trials"), True))
                self._send_json(handler, 200, {"request_id": req_id, "data": res})
                return

        if tail == "/eval-eval/compare":
            if not self._require_role(handler, req_id, "ro"):
                return
            vers = _parse_csv(query.get("versions"))
            res = self._eval_eval().compare_versions(
                vers,
                set_key=query.get("set_key"),
                run_kind=query.get("run_kind"),
            )
            self._send_json(handler, 200, {"request_id": req_id, "data": res})
            return

        if tail == "/forecasts/inputs":
            if not self._require_role(handler, req_id, "ro"):
                return
            models = _parse_csv(query.get("models") or query.get("model")) or None
            inc_ans = _parse_bool(query.get("include_answer"), False)
            inc_raw = _parse_bool(query.get("include_raw"), False)
            max_lim = 100 if (inc_ans or inc_raw) else 500
            res = self._forecasts().list_inputs(
                models=models,
                since_input_id=_parse_int(query.get("since_input_id"), 0, lo=0, name="since_input_id"),
                day_from=query.get("day_from") or query.get("biz_day_from"),
                day_to=query.get("day_to") or query.get("biz_day_to"),
                only_unwritten=_parse_bool(query.get("only_unwritten"), True),
                category_ready=_parse_bool(query.get("category_ready"), True),
                category_wait_minutes=_parse_int(
                    query.get("category_wait_minutes"), 120, lo=0, hi=10080, name="category_wait_minutes"
                ),
                only_real_users=_parse_bool(query.get("only_real_users"), False),
                include_answer=inc_ans,
                include_raw=inc_raw,
                limit=_parse_int(query.get("limit"), min(200, max_lim), lo=1, hi=max_lim, name="limit"),
            )
            self._send_json(handler, 200, {"request_id": req_id, "data": res})
            return

        if tail == "/forecasts/items":
            if not self._require_role(handler, req_id, "ro"):
                return
            models = _parse_csv(query.get("models") or query.get("model")) or None
            statuses = _parse_csv(query.get("statuses") or query.get("status")) or None
            inc_det = _parse_bool(query.get("include_detail"), False)
            inc_ans = _parse_bool(query.get("include_answer"), False)
            max_lim = 100 if (inc_det or inc_ans) else 500
            res = self._forecasts().list_items(
                models=models,
                statuses=statuses,
                due_before=query.get("due_before"),
                day_from=query.get("day_from") or query.get("biz_day_from"),
                day_to=query.get("day_to") or query.get("biz_day_to"),
                result=query.get("result"),
                error_cause=query.get("error_cause"),
                only_real_users=_parse_bool(query.get("only_real_users"), False),
                since_input_id=_parse_int(query.get("since_input_id"), 0, lo=0, name="since_input_id"),
                include_targets=_parse_bool(query.get("include_targets"), False),
                include_detail=inc_det,
                include_answer=inc_ans,
                limit=_parse_int(query.get("limit"), min(100, max_lim), lo=1, hi=max_lim, name="limit"),
            )
            self._send_json(handler, 200, {"request_id": req_id, "data": res})
            return

        if tail == "/forecasts/summary":
            if not self._require_role(handler, req_id, "ro"):
                return
            models = _parse_csv(query.get("models") or query.get("model")) or None
            res = self._forecasts().summary(
                models=models,
                day_from=query.get("day_from") or query.get("biz_day_from"),
                day_to=query.get("day_to") or query.get("biz_day_to"),
                only_real_users=_parse_bool(query.get("only_real_users"), False),
                as_of=query.get("as_of"),
            )
            self._send_json(handler, 200, {"request_id": req_id, "data": res})
            return

        self._method_or_404(handler, req_id, tail)

    def _method_or_404(self, handler, req_id: str, tail: str) -> None:
        if not self._require_role(handler, req_id, "ro"):
            return
        allowed = allowed_methods_for_path(tail)
        if allowed:
            ep = find_endpoint_doc(tail)
            doc_ref = f" (docs: GET {PREFIX}/docs/{ep['slug']})" if ep else f" (docs: GET {PREFIX}/docs)"
            self._send_error(
                handler,
                405,
                req_id,
                "METHOD_NOT_ALLOWED",
                f"{handler.command} is not allowed for {tail}",
                hint=f"Use {', '.join(allowed)} {PREFIX}{tail}{doc_ref}",
                extra_headers={"Allow": ", ".join(allowed)},
            )
        else:
            self._send_error(handler, 404, req_id, "NOT_FOUND", tail, hint=suggest_route_hint(tail))

    def handle_http(self, handler) -> None:
        req_id = "dc_" + secrets.token_hex(6)
        parsed = urlparse(handler.path)
        tail = parsed.path[len(PREFIX) :].rstrip("/") or "/"
        query = {k: v[-1] for k, v in parse_qs(parsed.query).items() if v}

        try:
            # Public endpoints: embedded docs & health
            if handler.command == "GET" and (tail in ("/", "/docs") or tail.startswith("/docs/")):
                self._handle_docs(handler, req_id, tail, query)
                return

            if handler.command == "GET" and tail in ("/health", "/healthz"):
                with self.dc.db.connection() as conn:
                    counts = conn.execute(
                        """
                        SELECT
                            (SELECT COUNT(*) FROM public.pack_files) AS pack_files,
                            (SELECT COUNT(*) FROM public.eval_inputs WHERE NOT is_deleted) AS eval_inputs,
                            (SELECT COUNT(*) FROM public.eval_outputs WHERE is_latest) AS eval_outputs,
                            (SELECT COUNT(*) FROM public.eval_problems) AS eval_problems,
                            (SELECT COUNT(*) FROM public.human_read_overlays WHERE status = 'done') AS human_read_overlays,
                            (SELECT COALESCE(MAX(seq), 0) FROM public.changes) AS latest_seq
                        """
                    ).fetchone()
                self._send_json(
                    handler,
                    200,
                    {
                        "request_id": req_id,
                        "ok": True,
                        "db_epoch": self.dc.db_epoch,
                        "data_root": str(self.cfg.data_root),
                        "pg": f"{self.cfg.pg_host}:{self.cfg.pg_port}/{self.cfg.pg_database}",
                        "counts": dict(counts),
                        "docs_url": f"{PREFIX}/docs",
                    },
                )
                return

            if handler.command == "GET":
                self._handle_get(handler, req_id, tail, query)
                return

            if handler.command != "POST":
                self._method_or_404(handler, req_id, tail)
                return

            # Authenticate before reading POST body (avoid unauthenticated body parsing)
            if not self._require_role(handler, req_id, "ro"):
                return
            body = self._read_json(handler)

            if tail == "/status/traces/batch":
                res = self.dc.batch_trace_statuses(
                    input_ids=body.get("input_ids"),
                    items=body.get("items"),
                    include_deleted=_parse_bool(body.get("include_deleted"), False),
                )
                self._send_json(handler, 200, {"request_id": req_id, "data": res})
                return

            if tail == "/forecasts/inputs/content":
                res = self._forecasts().get_inputs_content(
                    input_ids=body.get("input_ids"),
                    trace_items=body.get("items"),
                    include_raw=_parse_bool(body.get("include_raw"), False),
                )
                self._send_json(handler, 200, {"request_id": req_id, "data": res})
                return

            if tail == "/query/traces":
                res = self._queries().query_traces(
                    models=body.get("models"),
                    biz_day_from=body.get("biz_day_from"),
                    biz_day_to=body.get("biz_day_to"),
                    source=body.get("source"),
                    is_real=_parse_optional_bool(body.get("is_real")),
                    is_lost=_parse_optional_bool(body.get("is_lost")),
                    eval_status=body.get("eval_status"),
                    is_attributed=_parse_optional_bool(body.get("is_attributed")),
                    is_clustered=_parse_optional_bool(body.get("is_clustered")),
                    has_human_read=_parse_optional_bool(body.get("has_human_read")),
                    category_status=body.get("category_status"),
                    severities=body.get("severities"),
                    cluster_code=body.get("cluster_code"),
                    task_category=body.get("task_category"),
                    subtask_category=body.get("subtask_category"),
                    evaluator_version=body.get("evaluator_version"),
                    user_ids=body.get("user_ids"),
                    trace_ids=body.get("trace_ids"),
                    q=body.get("q"),
                    sort=str(body.get("sort") or "newest"),
                    limit=_parse_int(body.get("limit"), 50, lo=1, hi=200, name="limit"),
                    offset=_parse_int(body.get("offset"), 0, lo=0, name="offset"),
                )
                self._send_json(handler, 200, {"request_id": req_id, "data": res})
                return

            # Write routes (rw+)
            if tail == "/inputs":
                if not self._require_role(handler, req_id, "rw"):
                    return
                model = str(body.get("model") or "").strip()
                if not model:
                    raise ValueError("model is required")
                source = str(body.get("source") or "prelaunch")
                if "records" in body:
                    if not isinstance(body["records"], list) or not body["records"]:
                        raise ValueError("records must be a non-empty list")
                    records = body["records"]
                elif isinstance(body.get("record"), dict):
                    records = [body["record"]]
                else:
                    raise ValueError("records (list) or record (object) is required")
                res = self.dc.ingest_daily_inputs_batch(
                    records,
                    model,
                    source=source,
                    fallback_day=body.get("fallback_day"),
                    validate=_parse_bool(body.get("validate"), True),
                    require_messages=_parse_bool(body.get("require_messages"), False),
                    max_message_bytes=_parse_int(body.get("max_message_bytes"), 2 * 1024 * 1024, lo=0, name="max_message_bytes"),
                )
                self._send_json(handler, 200, {"request_id": req_id, "data": res})
                return

            if tail == "/inputs/claim":
                if not self._require_role(handler, req_id, "rw"):
                    return
                claimed = self.dc.claim_pending_inputs(
                    model=body.get("model"),
                    models=body.get("models"),
                    worker_id=str(body.get("worker_id") or "worker"),
                    limit=_parse_int(body.get("limit"), 10, lo=1, hi=200, name="limit"),
                    lease_seconds=_parse_int(body.get("lease_seconds"), 600, lo=30, hi=86400, name="lease_seconds"),
                    strategy=str(body.get("strategy") or "newest_first"),
                    priority_days=_parse_int(body.get("priority_days"), 7, lo=1, hi=60, name="priority_days"),
                    biz_day=body.get("biz_day"),
                    include_payload=_parse_bool(body.get("include_payload"), False),
                )
                self._send_json(handler, 200, {"request_id": req_id, "data": {"claimed": claimed}})
                return

            if tail == "/inputs/heartbeat":
                if not self._require_role(handler, req_id, "rw"):
                    return
                res = self.dc.heartbeat_inputs(
                    worker_id=str(body.get("worker_id") or ""),
                    input_ids=body.get("input_ids"),
                    lease_seconds=_parse_int(body.get("lease_seconds"), 900, lo=30, hi=86400, name="lease_seconds"),
                )
                self._send_json(handler, 200, {"request_id": req_id, "data": res})
                return

            if tail == "/inputs/release":
                if not self._require_role(handler, req_id, "rw"):
                    return
                res = self.dc.release_inputs(
                    worker_id=str(body.get("worker_id") or ""),
                    input_ids=body.get("input_ids"),
                    decrement_attempts=_parse_bool(body.get("decrement_attempts"), True),
                )
                self._send_json(handler, 200, {"request_id": req_id, "data": res})
                return

            if tail == "/inputs/fail":
                if not self._require_role(handler, req_id, "rw"):
                    return
                results = self.dc.fail_inputs(
                    worker_id=str(body.get("worker_id") or ""),
                    items=body.get("items"),
                    max_attempts=_parse_int(body.get("max_attempts"), 3, lo=1, name="max_attempts"),
                )
                self._send_json(handler, 200, {"request_id": req_id, "data": {"results": results}})
                return

            if tail == "/inputs/requeue":
                if not self._require_role(handler, req_id, "rw"):
                    return
                biz_day = body.get("biz_day")
                res = self.dc.requeue_inputs(
                    items=body.get("items"),
                    input_ids=body.get("input_ids"),
                    eval_coverage=body.get("eval_coverage"),
                    models=body.get("models"),
                    biz_day_from=body.get("biz_day_from") or biz_day,
                    biz_day_to=body.get("biz_day_to") or biz_day,
                    limit=_parse_int(body.get("limit"), 1000, lo=1, hi=5000, name="limit"),
                    only_statuses=body.get("only_statuses"),
                    require_blob=_parse_bool(body.get("require_blob"), True),
                    reset_attempts=_parse_bool(body.get("reset_attempts"), True),
                    reason=str(body.get("reason") or ""),
                    dry_run=_parse_bool(body.get("dry_run"), False),
                )
                self._send_json(handler, 200, {"request_id": req_id, "data": res})
                return

            if tail == "/inputs/delete":
                if not self._require_role(handler, req_id, "admin"):
                    return
                dry_run = _parse_bool(body.get("dry_run"), False)
                refresh_views = _parse_bool(body.get("refresh_views"), True)
                res = self.dc.delete_inputs(
                    status=body.get("status"),
                    models=body.get("models"),
                    error_prefix=str(body.get("error_prefix") or ""),
                    input_ids=body.get("input_ids"),
                    items=body.get("items"),
                    allow_with_outputs=_parse_bool(body.get("allow_with_outputs"), False),
                    reason=str(body.get("reason") or ""),
                    dry_run=dry_run,
                    refresh_views=False,
                )
                if refresh_views and not dry_run and int(res.get("deleted") or 0) > 0:
                    try:
                        self._refresh_stats_views_admin(concurrently=True)
                        res["views_refreshed"] = True
                    except Exception as exc:  # noqa: BLE001
                        self.log(f"[data-core] warning: view refresh after delete failed: {exc}")
                        res["views_refreshed"] = False
                        res["views_refresh_error"] = str(exc)
                self._send_json(handler, 200, {"request_id": req_id, "data": res})
                return

            if tail == "/outputs":
                if not self._require_role(handler, req_id, "rw"):
                    return
                model = str(body.get("model") or "").strip()
                if not model or "attribution" not in body:
                    raise ValueError("model and attribution are required")
                oids = self.dc.commit_daily_output(
                    body["attribution"],
                    model,
                    compact_record=body.get("compact"),
                    evaluator_version=body.get("evaluator_version"),
                    judge_model=body.get("judge_model"),
                    eval_duration_ms=body.get("eval_duration_ms"),
                    eval_cost_usd=body.get("eval_cost_usd"),
                    input_id=body.get("input_id"),
                    fallback_day=body.get("fallback_day"),
                )
                self._send_json(handler, 200, {"request_id": req_id, "data": {"output_ids": oids}})
                return

            if tail == "/human-read":
                if not self._require_role(handler, req_id, "rw"):
                    return
                target_kind = str(body.get("target_kind") or "attribution")
                hr_record = body.get("record")
                if not isinstance(hr_record, dict):
                    raise ValueError("record object is required")
                oid = body.get("output_id")
                if oid is None:
                    model = str(body.get("model") or "").strip()
                    trace_id = str(body.get("trace_id") or "").strip()
                    if not model or not trace_id:
                        raise ValueError("output_id or (model, trace_id) is required")
                    with self.dc.db.connection() as conn:
                        row = conn.execute(
                            "SELECT output_id FROM public.eval_outputs WHERE model=%s AND trace_id=%s AND is_latest=TRUE",
                            (model, trace_id),
                        ).fetchone()
                    if not row:
                        raise KeyError(f"latest output not found for ({model}, {trace_id})")
                    oid = int(row["output_id"])
                res = self.dc.commit_human_read_overlay(output_id=int(oid), hr_record=hr_record, target_kind=target_kind)
                self._send_json(handler, 200, {"request_id": req_id, "data": res})
                return

            if tail == "/human-read/fail":
                if not self._require_role(handler, req_id, "rw"):
                    return
                res = self.dc.fail_human_read_overlay(
                    output_id=body.get("output_id"),
                    target_kind=str(body.get("target_kind") or "").strip(),
                    prompt_version=body.get("prompt_version"),
                    translator_model=body.get("translator_model"),
                    source_hash=body.get("source_hash"),
                    error=str(body.get("error") or ""),
                )
                self._send_json(handler, 200, {"request_id": req_id, "data": res})
                return

            if tail == "/categories":
                if not self._require_role(handler, req_id, "rw"):
                    return
                res = self.dc.update_categories_batch(
                    body.get("items"),
                    overwrite=_parse_bool(body.get("overwrite"), False),
                )
                self._send_json(handler, 200, {"request_id": req_id, "data": res})
                return

            if tail == "/clusters/claim":
                if not self._require_role(handler, req_id, "rw"):
                    return
                claimed = self.dc.claim_pending_clusters(
                    model=body.get("model"),
                    models=body.get("models"),
                    worker_id=str(body.get("worker_id") or "cluster-worker"),
                    mode=str(body.get("mode") or "l3"),
                    l3_leaves=body.get("l3_leaves"),
                    force_l4=_parse_bool(body.get("force_l4"), False),
                    limit=_parse_int(body.get("limit"), 500, lo=1, hi=2000, name="limit"),
                    lease_seconds=_parse_int(body.get("lease_seconds"), 900, lo=30, hi=86400, name="lease_seconds"),
                    include_payload=_parse_bool(body.get("include_payload"), False),
                )
                self._send_json(handler, 200, {"request_id": req_id, "data": {"claimed": claimed}})
                return

            if tail == "/clusters/bind":
                if not self._require_role(handler, req_id, "rw"):
                    return
                bindings = body.get("bindings") or []
                stats = self.dc.bind_problem_clusters(
                    bindings,
                    tree_id=body.get("tree_id"),
                    cluster_version=body.get("cluster_version"),
                    data_cutoff=body.get("data_cutoff"),
                    return_stats=True,
                )
                self._send_json(handler, 200, {"request_id": req_id, "data": stats})
                return

            if tail == "/clusters/fail":
                if not self._require_role(handler, req_id, "rw"):
                    return
                res = self.dc.fail_problem_clusters(
                    worker_id=str(body.get("worker_id") or ""),
                    items=body.get("items"),
                    max_attempts=_parse_int(body.get("max_attempts"), 3, lo=1, name="max_attempts"),
                )
                self._send_json(handler, 200, {"request_id": req_id, "data": {"results": res}})
                return

            if tail == "/clusters/requeue":
                if not self._require_role(handler, req_id, "rw"):
                    return
                res = self.dc.requeue_problem_clusters(
                    model=body.get("model"),
                    models=body.get("models"),
                    statuses=body.get("statuses"),
                    problem_ids=body.get("problem_ids"),
                    limit=_parse_int(body.get("limit"), 5000, lo=1, hi=20000, name="limit"),
                    dry_run=_parse_bool(body.get("dry_run"), False),
                )
                self._send_json(handler, 200, {"request_id": req_id, "data": res})
                return

            if tail == "/clusters/publish":
                if not self._require_role(handler, req_id, "admin"):
                    return
                res = self.dc.publish_cluster_tree(
                    model=str(body.get("model") or ""),
                    tree_doc=body.get("tree_doc"),
                    release_tag=body.get("release_tag"),
                    verify_doc=body.get("verify_doc"),
                    manifest_doc=body.get("manifest_doc"),
                    artifact_rel_dir=body.get("artifact_rel_dir"),
                    set_current=_parse_bool(body.get("set_current"), True),
                )
                self._send_json(handler, 200, {"request_id": req_id, "data": res})
                return

            if tail == "/benches/publish":
                if not self._require_role(handler, req_id, "rw"):
                    return
                res = self._bench_ab().publish_bench(
                    bench_key=str(body.get("bench_key") or ""),
                    model=str(body.get("model") or ""),
                    bench_type=str(body.get("bench_type") or ""),
                    items=body.get("items"),
                    tier_size=body.get("tier_size"),
                    version=str(body.get("version") or "1.0.0"),
                    is_frozen=_parse_bool(body.get("is_frozen"), False),
                    requested_count=body.get("requested_count"),
                    params=body.get("params"),
                    stats=body.get("stats"),
                    built_at=body.get("built_at"),
                    extra=body.get("extra"),
                )
                self._send_json(handler, 200, {"request_id": req_id, "data": res})
                return

            if tail == "/benches/references":
                if not self._require_role(handler, req_id, "rw"):
                    return
                res = self._bench_ab().upsert_references(body.get("items"))
                self._send_json(handler, 200, {"request_id": req_id, "data": res})
                return

            if tail == "/ab/rounds":
                if not self._require_role(handler, req_id, "rw"):
                    return
                res = self._bench_ab().create_or_update_ab_round(
                    round_key=str(body.get("round_key") or ""),
                    model=str(body.get("model") or ""),
                    eval_type=str(body.get("eval_type") or "rsi"),
                    version_tag=str(body.get("version_tag") or ""),
                    candidates=body.get("candidates"),
                    targets=body.get("targets"),
                    idempotency_key=body.get("idempotency_key"),
                    released_at=body.get("released_at"),
                    title=body.get("title"),
                    bench_id=body.get("bench_id"),
                    tier_size=body.get("tier_size"),
                    requested_count=body.get("requested_count"),
                    status=str(body.get("status") or "running"),
                    stage=str(body.get("stage") or "init"),
                    evaluator_version=body.get("evaluator_version"),
                    cluster_version=body.get("cluster_version"),
                    extra=body.get("extra"),
                )
                self._send_json(handler, 200, {"request_id": req_id, "data": res})
                return

            if tail.startswith("/ab/rounds/"):
                sub = tail[len("/ab/rounds/") :]
                if sub.endswith("/cases"):
                    if not self._require_role(handler, req_id, "rw"):
                        return
                    rkey = unquote(sub[: -len("/cases")]).strip("/")
                    res = self._bench_ab().commit_ab_cases(
                        rkey,
                        str(body.get("candidate_key") or ""),
                        body.get("cases"),
                        store_blobs=_parse_bool(body.get("store_blobs"), True),
                    )
                    self._send_json(handler, 200, {"request_id": req_id, "data": res})
                    return
                if sub.endswith("/events"):
                    if not self._require_role(handler, req_id, "rw"):
                        return
                    rkey = unquote(sub[: -len("/events")]).strip("/")
                    res = self._bench_ab().append_ab_event(
                        rkey,
                        stage=str(body.get("stage") or ""),
                        event_type=str(body.get("event_type") or ""),
                        message=str(body.get("message") or ""),
                        level=str(body.get("level") or "info"),
                        candidate_key=body.get("candidate_key"),
                        case_key=body.get("case_key"),
                        error_code=body.get("error_code"),
                        resolved=_parse_bool(body.get("resolved"), False),
                        details=body.get("details"),
                    )
                    self._send_json(handler, 200, {"request_id": req_id, "data": res})
                    return

            if tail == "/eval-eval/versions":
                if not self._require_role(handler, req_id, "admin"):
                    return
                res = self._eval_eval().register_version(
                    evaluator_version=str(body.get("evaluator_version") or ""),
                    git_commit=body.get("git_commit"),
                    judge_model=body.get("judge_model"),
                    thinking=body.get("thinking"),
                    prompt_hash=body.get("prompt_hash"),
                    prompt_summary=body.get("prompt_summary"),
                    rubric_version=body.get("rubric_version"),
                    status=str(body.get("status") or "draft"),
                    is_current=_parse_bool(body.get("is_current"), False),
                    created_by=body.get("created_by"),
                    extra=body.get("extra"),
                )
                self._send_json(handler, 200, {"request_id": req_id, "data": res})
                return

            if tail == "/eval-eval/sets":
                if not self._require_role(handler, req_id, "rw"):
                    return
                res = self._eval_eval().upsert_regression_set(
                    set_key=str(body.get("set_key") or ""),
                    name=str(body.get("name") or ""),
                    description=body.get("description"),
                    version=str(body.get("version") or "v1"),
                    is_active=_parse_bool(body.get("is_active"), True),
                    gate_config=body.get("gate_config"),
                    created_by=body.get("created_by"),
                    extra=body.get("extra"),
                )
                self._send_json(handler, 200, {"request_id": req_id, "data": res})
                return

            if tail.startswith("/eval-eval/sets/") and tail.endswith("/cases"):
                if not self._require_role(handler, req_id, "rw"):
                    return
                skey = unquote(tail[len("/eval-eval/sets/") : -len("/cases")]).strip("/")
                res = self._eval_eval().upsert_regression_cases(skey, body.get("cases"))
                self._send_json(handler, 200, {"request_id": req_id, "data": res})
                return

            if tail == "/eval-eval/runs":
                if not self._require_role(handler, req_id, "rw"):
                    return
                res = self._eval_eval().create_run(
                    run_key=str(body.get("run_key") or ""),
                    evaluator_version=str(body.get("evaluator_version") or ""),
                    run_kind=str(body.get("run_kind") or "regression"),
                    set_key=body.get("set_key"),
                    judge_model=body.get("judge_model"),
                    thinking=body.get("thinking"),
                    repeat_k=_parse_int(body.get("repeat_k"), 1, lo=1, hi=20, name="repeat_k"),
                    total_cases=body.get("total_cases"),
                    extra=body.get("extra"),
                )
                self._send_json(handler, 200, {"request_id": req_id, "data": res})
                return

            if tail.startswith("/eval-eval/runs/") and tail.endswith("/trials"):
                if not self._require_role(handler, req_id, "rw"):
                    return
                raw_rid = tail[len("/eval-eval/runs/") : -len("/trials")].strip("/")
                try:
                    rid = int(raw_rid)
                except ValueError as exc:
                    raise ValueError(f"run_id must be an integer, got {raw_rid!r}") from exc
                res = self._eval_eval().commit_trials(
                    rid,
                    body.get("trials"),
                    finalize=_parse_bool(body.get("finalize"), False),
                    gate_config=body.get("gate_config"),
                )
                self._send_json(handler, 200, {"request_id": req_id, "data": res})
                return

            if tail == "/forecasts/items":
                if not self._require_role(handler, req_id, "rw"):
                    return
                res = self._forecasts().upsert_items(
                    body.get("items"),
                    store_detail=_parse_bool(body.get("store_detail"), True),
                )
                self._send_json(handler, 200, {"request_id": req_id, "data": res})
                return

            if tail == "/forecasts/snapshots/refresh":
                if not self._require_role(handler, req_id, "admin"):
                    return
                res = self._forecasts().refresh_daily_snapshots(as_of=body.get("as_of"))
                self._send_json(handler, 200, {"request_id": req_id, "data": res})
                return

            if tail == "/reconcile":
                if not self._require_role(handler, req_id, "admin"):
                    return
                lookback = _parse_int(body.get("lookback_minutes"), 60, lo=1, hi=10080, name="lookback_minutes")
                rep = reconcile_tails(self.dc, lookback_minutes=lookback)
                self._send_json(handler, 200, {"request_id": req_id, "data": rep})
                return

            if tail == "/views/refresh":
                if not self._require_role(handler, req_id, "admin"):
                    return
                timings = self._refresh_stats_views_admin(concurrently=_parse_bool(body.get("concurrently"), True))
                self._send_json(handler, 200, {"request_id": req_id, "data": {"timings": timings}})
                return

            self._method_or_404(handler, req_id, tail)
        except KeyError as exc:
            self._send_error(handler, 404, req_id, "NOT_FOUND", str(exc))
        except ValueError as exc:
            ep = find_endpoint_doc(tail)
            hint = f"See GET {PREFIX}/docs/{ep['slug']}" if ep else f"See GET {PREFIX}/docs"
            self._send_error(handler, 422, req_id, "INVALID_PARAM", str(exc), hint=hint)
        except Exception as exc:  # noqa: BLE001
            self.log(f"[data-core] error {tail}: {exc}\n{traceback.format_exc()}")
            self._send_error(handler, 500, req_id, "INTERNAL_ERROR", str(exc))


def build_data_core_http_app(*, data_root: str | None = None, log=print) -> DataCoreHTTPApp:
    return DataCoreHTTPApp(data_root=data_root, log=log)
