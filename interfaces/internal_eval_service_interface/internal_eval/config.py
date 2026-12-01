"""Runtime configuration for internal_eval_service_interface.

Zero legacy baggage:
- Single data core: PG 16 + Multi-Frame Zstd (`pg_data_core`), no local SQLite.
- Unified auth: `DATA_CORE_API_TOKENS` (`ro:` / `rw:` / `admin:`, localhost exempt).
- Dynamic model names aligned with PG `ab_rounds` (`^[A-Za-z0-9_.-]+$`).
- Server-side TaskManager routing table (`model -> default`), hidden from callers.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
VENDOR_DIR = PACKAGE_ROOT / "vendor"
EVAL_HARNESS_VENDOR_DIR = VENDOR_DIR / "eval_harness_pkg"
CLUSTER_PKG_VENDOR_DIR = VENDOR_DIR / "cluster_pkg"
DOCS_DIR = PACKAGE_ROOT / "docs"

MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
SAFE_KEY_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")
DEFAULT_MODEL = "aime_expert"
DEFAULT_ALLOWED_EVAL_TYPES = ("rsi", "internal_eval")
EVAL_TYPE_LABELS: dict[str, str] = {
    "rsi": "RSI 发版评测",
    "internal_eval": "内部评估",
}
ALLOWED_SOURCE_MODES = ("live", "slice")
ALLOWED_TURN_TYPES = ("single", "multi")
ALLOWED_RESULT_VIEWS = ("flat", "by_case")
ALLOWED_DIFF_VALUES = ("improved", "regressed", "unchanged")
SEVERITY_ORDER = ("P0", "P1", "P2", "P3", "P4", "GOLD")
SEVERITY_RANK = {"P0": 0, "P1": 1, "P2": 2, "P3": 3, "P4": 4, "GOLD": 5}
ROLE_LEVELS = {"ro": 1, "rw": 2, "admin": 3}


def validate_model_name(model: str) -> str:
    clean = (model or "").strip()
    if not clean or not MODEL_NAME_RE.match(clean):
        raise ValueError(f"model={model!r} 不合法（需匹配 ^[A-Za-z0-9_.-]+$）")
    return clean


def parse_allowed_eval_types(raw: str | None) -> tuple[str, ...]:
    if not raw or not raw.strip():
        return DEFAULT_ALLOWED_EVAL_TYPES
    out: list[str] = []
    for part in raw.replace(";", ",").split(","):
        val = part.strip().lower()
        if not val:
            continue
        if not MODEL_NAME_RE.match(val):
            continue
        if val not in out:
            out.append(val)
    return tuple(out) if out else DEFAULT_ALLOWED_EVAL_TYPES


def validate_eval_type(eval_type: Any, allowed: tuple[str, ...] = DEFAULT_ALLOWED_EVAL_TYPES) -> str:
    if eval_type is None or not isinstance(eval_type, str) or not eval_type.strip():
        raise ValueError(f"缺少必填参数 eval_type（可选枚举：{list(allowed)}）")
    clean = eval_type.strip().lower()
    if clean not in allowed:
        raise ValueError(f"eval_type={eval_type!r} 不合法（可选枚举：{list(allowed)}）")
    return clean


def build_enum_catalog(allowed_eval_types: tuple[str, ...] = DEFAULT_ALLOWED_EVAL_TYPES) -> dict[str, Any]:
    """Canonical enum values exposed to business callers via API."""
    return {
        "eval_type": [
            {"value": k, "label": EVAL_TYPE_LABELS.get(k, k)}
            for k in allowed_eval_types
        ],
        "severity": list(SEVERITY_ORDER),
        "turn_type": [
            {"value": "single", "label": "单轮"},
            {"value": "multi", "label": "多轮"},
        ],
        "source_mode": [
            {"value": "live", "label": "实时推理评测"},
            {"value": "slice", "label": "PG 历史线上基线零拷贝复用"},
        ],
        "result_view": [
            {"value": "flat", "label": "按候选×题目展开（默认兼容）"},
            {"value": "by_case", "label": "按题目聚合对比（推荐业务消费）"},
        ],
        "diff": [
            {"value": "improved", "label": "较基线变好"},
            {"value": "regressed", "label": "较基线变差"},
            {"value": "unchanged", "label": "与基线持平"},
        ],
        "run_status": [
            "queued",
            "preparing_bench",
            "dispatching",
            "waiting_inference",
            "evaluating",
            "finalizing",
            "cancelling",
            "succeeded",
            "completed_with_errors",
            "failed",
            "cancelled",
        ],
    }


def _normalize_gateway_url(raw: str) -> str:
    url = (raw or "").strip().rstrip("/")
    if not url:
        return "http://10.217.220.51/ai-gateway/v1"
    if url.endswith("/responses"):
        url = url[: -len("/responses")].rstrip("/")
    if not url.endswith("/v1"):
        url = url + "/v1"
    return url


def _normalize_task_manager_url(raw: str) -> str:
    url = (raw or "").strip().rstrip("/")
    if not url:
        return ""
    if not url.endswith("/api/v1/task"):
        if url.endswith("/api/v1"):
            url = url + "/task"
        elif "/api/v1/task" not in url:
            url = url + "/api/v1/task"
    return url.rstrip("/")


def _load_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            values[key] = val
    return values


def _as_bool(value: str | None, default: bool) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _as_int(value: str | None, default: int, minimum: int = 0) -> int:
    if value is None or value == "":
        return default
    try:
        parsed = int(value.strip())
    except ValueError:
        return default
    return max(minimum, parsed)


def _as_float(value: str | None, default: float, minimum: float = 0.0) -> float:
    if value is None or value == "":
        return default
    try:
        parsed = float(value.strip())
    except ValueError:
        return default
    return max(minimum, parsed)


def parse_data_core_tokens(raw: str) -> tuple[tuple[str, str], ...]:
    """Parse `DATA_CORE_API_TOKENS` into `(role, token)` tuples.

    Supports `ro:<tok>`, `rw:<tok>`, `admin:<tok>`, or bare `<tok>` (defaults to `rw`).
    """
    entries: list[tuple[str, str]] = []
    seen: set[str] = set()
    for chunk in (raw or "").replace("\n", ",").replace(";", ",").split(","):
        p = chunk.strip()
        if not p:
            continue
        if ":" in p:
            prefix, tok = p.split(":", 1)
            prefix = prefix.strip().lower()
            tok = tok.strip()
            if not tok:
                continue
            role = prefix if prefix in ROLE_LEVELS else "rw"
        else:
            role = "rw"
            tok = p
        if tok not in seen:
            seen.add(tok)
            entries.append((role, tok))
    return tuple(entries)


def _load_tm_routes(
    raw_json: str,
    routes_file: Path | None,
    *,
    default_template_task_id: str,
    online_template_task_id: str = "",
    default_concurrency: int,
    default_is_pre: bool | None,
) -> dict[str, dict[str, Any]]:
    routes: dict[str, dict[str, Any]] = {}
    if routes_file and routes_file.is_file():
        try:
            loaded = json.loads(routes_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                for k, v in loaded.items():
                    if isinstance(v, dict):
                        routes[str(k).strip()] = dict(v)
        except ValueError:
            pass
    if raw_json.strip():
        try:
            loaded = json.loads(raw_json)
            if isinstance(loaded, dict):
                for k, v in loaded.items():
                    if isinstance(v, dict):
                        routes[str(k).strip()] = dict(v)
        except ValueError:
            pass

    default_route = dict(routes.get("default") or {})
    if default_template_task_id and "template_task_id" not in default_route:
        default_route["template_task_id"] = default_template_task_id
    if "concurrency_limit" not in default_route:
        default_route["concurrency_limit"] = default_concurrency
    if default_is_pre is not None and "is_pre" not in default_route:
        default_route["is_pre"] = default_is_pre
    routes["default"] = default_route

    if online_template_task_id:
        online_route = dict(routes.get("online") or {})
        online_route.setdefault("template_task_id", online_template_task_id)
        routes["online"] = online_route
    return routes


@dataclass(frozen=True)
class ServiceConfig:
    data_root: Path
    work_root: Path
    task_manager_drop_root: Path
    base_taxonomy_dir: Path
    docs_dir: Path = DOCS_DIR

    # Converged LLM gateway settings (never exposed to callers)
    gateway_base_url: str = "http://10.217.220.51/ai-gateway/v1"
    gateway_api_key: str = ""

    # Eval harness defaults
    eval_model: str = "deepseek-v4.1-flash"
    eval_thinking: str = "low"
    eval_compact_thinking: str = "off"
    eval_trace_thinking: str = "off"
    eval_concurrency: int = 8
    eval_task_concurrency: int = 12
    eval_model_requests: int = 32
    eval_worker_slots: int = 4
    eval_timeout_seconds: int = 900
    eval_idle_timeout_seconds: int = 120
    eval_retries: int = 3
    eval_coverage_retries: int = 1

    # Cluster engine defaults
    cluster_model: str = "deepseek-v4.1-flash"
    cluster_reasoning_effort: str = "none"
    cluster_concurrency: int = 8
    cluster_microbatch_size: int = 15
    cluster_microbatch_interval_sec: float = 25.0
    cluster_final_auto_leaf: bool = True
    cluster_l4_enabled: bool = True

    # Human-read translation defaults (streaming per-sample/micro-batch)
    human_read_enabled: bool = True
    human_read_model: str = ""
    human_read_api: str = "openai-completions"
    human_read_workers: int = 8

    # Inference collector (`task_manager` in production, `mock` in tests)
    collector_mode: str = "task_manager"
    task_manager_base_url: str = ""
    task_manager_user_id: str = ""
    task_manager_template_task_id: str = "2740e85cb7b34909"
    task_manager_online_template_task_id: str = ""
    task_manager_concurrency: int = 10
    task_manager_batch_size: int = 100
    task_manager_poll_interval_sec: float = 10.0
    task_manager_recovery_interval_sec: float = 900.0
    task_manager_max_recovery_rounds: int = 10
    task_manager_retry_recall_wait_sec: int = 60
    task_manager_max_history_turns: int = 5
    task_manager_judge_source: str = "drop_dir"  # drop_dir | auto | api
    task_manager_drop_wait_timeout_sec: float = 3600.0
    task_manager_routes: dict[str, dict[str, Any]] = field(default_factory=dict)

    # Queue & orchestrator settings
    max_concurrent_runs: int = 3
    max_queued_runs: int = 20
    runtime_config_path: Path = field(default_factory=lambda: Path("/opt/internal_eval_service/work/runtime_config.json"))
    auto_resume_on_startup: bool = True
    cleanup_work_on_finish: bool = False
    eval_poll_interval_sec: float = 1.5
    webhook_timeout_sec: float = 10.0
    webhook_retries: int = 3

    # Unified HTTP & DATA_CORE_API_TOKENS auth settings
    api_prefix: str = "/api/v1/internal-eval"
    schema_version: str = "2.1"
    allowed_eval_types: tuple[str, ...] = DEFAULT_ALLOWED_EVAL_TYPES
    auth_tokens: tuple[tuple[str, str], ...] = ()
    allow_localhost: bool = True
    page_base_url: str = ""
    host: str = "0.0.0.0"
    port: int = 5003
    max_inflight: int = 32
    max_inflight_per_caller: int = 8
    rate_limit_per_minute: int = 120
    rate_limit_window_sec: float = 60.0
    gzip_min_bytes: int = 1024

    def resolve_tm_route(self, model: str, *, online: bool = False) -> dict[str, Any]:
        """Resolve server-side TaskManager routing table entry for `model` (or `online` prod route)."""
        if online:
            base = dict(self.task_manager_routes.get("online") or {})
            specific = self.task_manager_routes.get(f"{model}:online")
            if isinstance(specific, dict):
                base.update(specific)
            if not base.get("template_task_id"):
                tpl = self.task_manager_online_template_task_id or self.task_manager_template_task_id
                if tpl:
                    base["template_task_id"] = tpl
            # Do NOT inject default `task_manager_concurrency` into online routes so
            # the online template's own `concurrency_limit` & `concurrency_schedule` take effect.
            return base
        base = dict(self.task_manager_routes.get("default") or {})
        specific = self.task_manager_routes.get(model)
        if isinstance(specific, dict):
            base.update(specific)
        base.setdefault("template_task_id", self.task_manager_template_task_id)
        base.setdefault("concurrency_limit", self.task_manager_concurrency)
        return base

    def runtime_config_snapshot(self) -> dict[str, Any]:
        """Current hot-configurable runtime parameters."""
        return {
            "max_concurrent_runs": int(self.max_concurrent_runs),
            "max_queued_runs": int(self.max_queued_runs),
            "allowed_eval_types": list(self.allowed_eval_types),
            "config_file": str(self.runtime_config_path),
        }

    def update_runtime_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        """Validate, apply in-memory, and atomically persist hot-configurable runtime settings."""
        if not isinstance(patch, dict) or not patch:
            raise ValueError("请求体必须是非空 JSON 对象（支持 max_concurrent_runs、max_queued_runs、allowed_eval_types）")
        allowed_keys = {"max_concurrent_runs", "max_queued_runs", "allowed_eval_types"}
        unknown = sorted(set(patch.keys()) - allowed_keys)
        if unknown:
            raise ValueError(f"包含不支持的动态配置项：{unknown}（仅支持 {sorted(allowed_keys)}）")

        new_max_conc = int(self.max_concurrent_runs)
        new_max_queued = int(self.max_queued_runs)
        new_eval_types = tuple(self.allowed_eval_types)

        if "max_concurrent_runs" in patch:
            raw = patch["max_concurrent_runs"]
            if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1 or raw > 20:
                raise ValueError("max_concurrent_runs 必须是 1..20 之间的整数")
            new_max_conc = raw

        if "max_queued_runs" in patch:
            raw = patch["max_queued_runs"]
            if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0 or raw > 200:
                raise ValueError("max_queued_runs 必须是 0..200 之间的整数")
            new_max_queued = raw

        if "allowed_eval_types" in patch:
            raw = patch["allowed_eval_types"]
            if isinstance(raw, str):
                parsed = parse_allowed_eval_types(raw)
            elif isinstance(raw, list) and raw:
                cleaned: list[str] = []
                for idx, item in enumerate(raw):
                    if not isinstance(item, str) or not item.strip() or not MODEL_NAME_RE.match(item.strip()):
                        raise ValueError(f"allowed_eval_types[{idx}]={item!r} 不合法（需匹配 ^[A-Za-z0-9_.-]+$）")
                    val = item.strip().lower()
                    if val not in cleaned:
                        cleaned.append(val)
                parsed = tuple(cleaned)
            else:
                raise ValueError("allowed_eval_types 必须是非空字符串数组或逗号分隔字符串")
            if not parsed:
                raise ValueError("allowed_eval_types 不能为空")
            new_eval_types = parsed

        persisted = {
            "max_concurrent_runs": new_max_conc,
            "max_queued_runs": new_max_queued,
            "allowed_eval_types": list(new_eval_types),
        }
        self.runtime_config_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.runtime_config_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(persisted, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_path, self.runtime_config_path)

        object.__setattr__(self, "max_concurrent_runs", new_max_conc)
        object.__setattr__(self, "max_queued_runs", new_max_queued)
        object.__setattr__(self, "allowed_eval_types", new_eval_types)
        return self.runtime_config_snapshot()

    def public_summary(self) -> dict[str, Any]:
        """Safe runtime summary with zero secret leakage."""
        return {
            "api_prefix": self.api_prefix,
            "schema_version": self.schema_version,
            "storage_backend": "pg_data_core",
            "data_root": str(self.data_root),
            "work_root": str(self.work_root),
            "task_manager_drop_root": str(self.task_manager_drop_root),
            "collector_mode": self.collector_mode,
            "human_read_enabled": self.human_read_enabled,
            "task_manager_base_url": self.task_manager_base_url or None,
            "task_manager_auth_configured": bool(self.task_manager_user_id),
            "task_manager_routes": sorted(self.task_manager_routes.keys()),
            "task_manager_judge_source": self.task_manager_judge_source,
            "task_manager_recovery_interval_sec": self.task_manager_recovery_interval_sec,
            "max_concurrent_runs": self.max_concurrent_runs,
            "max_queued_runs": self.max_queued_runs,
            "eval_coverage_retries": self.eval_coverage_retries,
            "auth_scheme": "DATA_CORE_API_TOKENS",
            "auth_enabled": bool(self.auth_tokens),
            "auth_token_count": len(self.auth_tokens),
            "allow_localhost": self.allow_localhost,
            "gateway_configured": bool(self.gateway_api_key),
            "dynamic_models": True,
            "allowed_eval_types": list(self.allowed_eval_types),
            "enums": build_enum_catalog(self.allowed_eval_types),
        }


def load_config(
    env: Mapping[str, str] | None = None,
    env_file: str | Path | None = None,
) -> ServiceConfig:
    merged: dict[str, str] = {}

    candidate_env_files: list[Path] = []
    if env_file is not None:
        candidate_env_files.append(Path(env_file).expanduser())
    else:
        env_file_from_os = (env or os.environ).get("INTERNAL_EVAL_ENV_FILE")
        if env_file_from_os:
            candidate_env_files.append(Path(env_file_from_os).expanduser())
        for default_file in (
            PACKAGE_ROOT / "internal_eval.env",
            Path("/opt/eval_analysis/deploy.env"),
            Path("/opt/eval_analysis/internal_eval.env"),
            Path("/opt/internal_eval_service/internal_eval.env"),
        ):
            if default_file.is_file():
                candidate_env_files.append(default_file)

    for path in candidate_env_files:
        merged.update(_load_env_file(path))

    source = dict(os.environ) if env is None else dict(env)
    merged.update(source)

    def get(key: str, default: str = "") -> str:
        val = merged.get(key)
        return default if val is None or val == "" else val

    aime_root_raw = get("AIME_DATA_ROOT")
    if aime_root_raw:
        data_root = Path(aime_root_raw).expanduser()
    else:
        datasets_raw = get("EVAL_DATASETS")
        if datasets_raw:
            data_root = Path(datasets_raw).expanduser() / "1_aime"
        elif Path("/mnt/aime_eval_ssd/1_aime").is_dir():
            data_root = Path("/mnt/aime_eval_ssd/1_aime")
        else:
            data_root = PACKAGE_ROOT.parent.parent / "datasets" / "1_aime"

    work_root = Path(
        get("INTERNAL_EVAL_WORK_ROOT", "/opt/internal_eval_service/work")
    ).expanduser()
    drop_root = Path(
        get("INTERNAL_EVAL_TASK_MANAGER_DROP_ROOT", str(data_root / "ab_test"))
    ).expanduser()

    tax_raw = get("INTERNAL_EVAL_TAXONOMY_DIR")
    if tax_raw:
        base_taxonomy_dir = Path(tax_raw).expanduser()
    else:
        prod_tax = data_root.parent / "code" / "2_cluster_algorithm" / "taxonomy"
        base_taxonomy_dir = (
            prod_tax if prod_tax.is_dir() else CLUSTER_PKG_VENDOR_DIR / "builtin_taxonomy"
        )

    gateway_base_url = _normalize_gateway_url(
        get("INTERNAL_EVAL_GATEWAY_BASE_URL", "http://10.217.220.51/ai-gateway/v1")
    )
    gateway_api_key = (
        get("INTERNAL_EVAL_GATEWAY_API_KEY")
        or get("EVAL_GATEWAY_API_KEY")
        or get("OPENAI_API_KEY")
    )

    judge_source_raw = get("INTERNAL_EVAL_TASK_MANAGER_JUDGE_SOURCE", "drop_dir").strip().lower()
    judge_source = judge_source_raw if judge_source_raw in ("auto", "api", "drop_dir") else "drop_dir"

    tpl_task_raw = merged.get("INTERNAL_EVAL_TASK_MANAGER_TEMPLATE_TASK_ID")
    template_task_id = "2740e85cb7b34909" if tpl_task_raw is None else str(tpl_task_raw).strip()
    online_template_task_id = get("INTERNAL_EVAL_TASK_MANAGER_ONLINE_TEMPLATE_TASK_ID")
    tm_concurrency = _as_int(merged.get("INTERNAL_EVAL_TASK_MANAGER_CONCURRENCY"), 10, minimum=1)
    default_is_pre_raw = merged.get("INTERNAL_EVAL_TASK_MANAGER_IS_PRE")
    default_is_pre = _as_bool(default_is_pre_raw, False) if default_is_pre_raw not in (None, "") else None
    routes_file_raw = get("INTERNAL_EVAL_TM_ROUTES_FILE")
    routes_file = Path(routes_file_raw).expanduser() if routes_file_raw else (PACKAGE_ROOT / "tm_routes.json")
    tm_routes = _load_tm_routes(
        get("INTERNAL_EVAL_TM_ROUTES_JSON"),
        routes_file,
        default_template_task_id=template_task_id,
        online_template_task_id=online_template_task_id,
        default_concurrency=tm_concurrency,
        default_is_pre=default_is_pre,
    )

    collector_raw = get("INTERNAL_EVAL_COLLECTOR_MODE", "task_manager").strip().lower()
    collector_mode = "mock" if collector_raw == "mock" else "task_manager"

    # Unified auth strictly from DATA_CORE_API_TOKENS
    auth_tokens = parse_data_core_tokens(get("DATA_CORE_API_TOKENS"))
    allow_localhost = _as_bool(merged.get("DATA_CORE_ALLOW_LOCALHOST"), True)

    runtime_cfg_raw = get("INTERNAL_EVAL_RUNTIME_CONFIG_FILE")
    runtime_config_path = (
        Path(runtime_cfg_raw).expanduser() if runtime_cfg_raw else (work_root / "runtime_config.json")
    )
    max_concurrent_runs = _as_int(merged.get("INTERNAL_EVAL_MAX_CONCURRENT_RUNS"), 3, minimum=1)
    max_queued_runs = _as_int(merged.get("INTERNAL_EVAL_MAX_QUEUED_RUNS"), 20, minimum=0)
    allowed_eval_types = parse_allowed_eval_types(get("INTERNAL_EVAL_ALLOWED_EVAL_TYPES"))

    if runtime_config_path.is_file():
        try:
            rt_saved = json.loads(runtime_config_path.read_text(encoding="utf-8"))
            if isinstance(rt_saved, dict):
                if isinstance(rt_saved.get("max_concurrent_runs"), int) and not isinstance(rt_saved.get("max_concurrent_runs"), bool):
                    max_concurrent_runs = max(1, min(20, int(rt_saved["max_concurrent_runs"])))
                if isinstance(rt_saved.get("max_queued_runs"), int) and not isinstance(rt_saved.get("max_queued_runs"), bool):
                    max_queued_runs = max(0, min(200, int(rt_saved["max_queued_runs"])))
                if isinstance(rt_saved.get("allowed_eval_types"), list) and rt_saved["allowed_eval_types"]:
                    allowed_eval_types = parse_allowed_eval_types(",".join(str(x) for x in rt_saved["allowed_eval_types"]))
        except (OSError, ValueError):
            pass

    return ServiceConfig(
        data_root=data_root,
        work_root=work_root,
        task_manager_drop_root=drop_root,
        base_taxonomy_dir=base_taxonomy_dir,
        docs_dir=DOCS_DIR,
        gateway_base_url=gateway_base_url,
        gateway_api_key=gateway_api_key,
        eval_model=get("INTERNAL_EVAL_MODEL", "deepseek-v4.1-flash"),
        eval_thinking=get("INTERNAL_EVAL_THINKING", "low"),
        eval_compact_thinking=get("INTERNAL_EVAL_COMPACT_THINKING", "off"),
        eval_trace_thinking=get("INTERNAL_EVAL_TRACE_THINKING", "off"),
        eval_concurrency=_as_int(merged.get("INTERNAL_EVAL_CONCURRENCY"), 8, minimum=1),
        eval_task_concurrency=_as_int(merged.get("INTERNAL_EVAL_TASK_CONCURRENCY"), 12, minimum=1),
        eval_model_requests=_as_int(merged.get("INTERNAL_EVAL_MODEL_REQUESTS"), 32, minimum=1),
        eval_worker_slots=_as_int(merged.get("INTERNAL_EVAL_WORKER_SLOTS"), 4, minimum=1),
        eval_timeout_seconds=_as_int(merged.get("INTERNAL_EVAL_TIMEOUT_SECONDS"), 900, minimum=30),
        eval_idle_timeout_seconds=_as_int(merged.get("INTERNAL_EVAL_IDLE_TIMEOUT_SECONDS"), 120, minimum=10),
        eval_retries=_as_int(merged.get("INTERNAL_EVAL_RETRIES"), 3, minimum=0),
        eval_coverage_retries=min(5, _as_int(merged.get("INTERNAL_EVAL_COVERAGE_RETRIES"), 1, minimum=0)),
        cluster_model=get("INTERNAL_EVAL_CLUSTER_MODEL", "deepseek-v4.1-flash"),
        cluster_reasoning_effort=get("INTERNAL_EVAL_CLUSTER_REASONING", "none"),
        cluster_concurrency=_as_int(merged.get("INTERNAL_EVAL_CLUSTER_CONCURRENCY"), 8, minimum=1),
        cluster_microbatch_size=_as_int(merged.get("INTERNAL_EVAL_CLUSTER_BATCH_SIZE"), 15, minimum=1),
        cluster_microbatch_interval_sec=_as_float(merged.get("INTERNAL_EVAL_CLUSTER_INTERVAL_SEC"), 25.0, minimum=0.1),
        cluster_final_auto_leaf=_as_bool(merged.get("INTERNAL_EVAL_CLUSTER_FINAL_AUTO_LEAF"), True),
        cluster_l4_enabled=_as_bool(merged.get("INTERNAL_EVAL_CLUSTER_L4_ENABLED"), True),
        human_read_enabled=_as_bool(merged.get("INTERNAL_EVAL_HUMAN_READ_ENABLED"), True),
        human_read_model=get("INTERNAL_EVAL_HUMAN_READ_MODEL"),
        human_read_api=get("INTERNAL_EVAL_HUMAN_READ_API", "openai-completions"),
        human_read_workers=_as_int(merged.get("INTERNAL_EVAL_HUMAN_READ_WORKERS"), 8, minimum=1),
        collector_mode=collector_mode,
        task_manager_base_url=_normalize_task_manager_url(get("INTERNAL_EVAL_TASK_MANAGER_BASE_URL")),
        task_manager_user_id=get("INTERNAL_EVAL_TASK_MANAGER_USER_ID"),
        task_manager_template_task_id=template_task_id,
        task_manager_online_template_task_id=online_template_task_id,
        task_manager_concurrency=tm_concurrency,
        task_manager_batch_size=_as_int(merged.get("INTERNAL_EVAL_TASK_MANAGER_BATCH_SIZE"), 100, minimum=1),
        task_manager_poll_interval_sec=_as_float(merged.get("INTERNAL_EVAL_TASK_MANAGER_POLL_INTERVAL_SEC"), 10.0, minimum=0.05),
        task_manager_recovery_interval_sec=_as_float(merged.get("INTERNAL_EVAL_TASK_MANAGER_RECOVERY_INTERVAL_SEC"), 900.0, minimum=0.5),
        task_manager_max_recovery_rounds=_as_int(merged.get("INTERNAL_EVAL_TASK_MANAGER_MAX_RECOVERY_ROUNDS"), 10, minimum=0),
        task_manager_retry_recall_wait_sec=_as_int(merged.get("INTERNAL_EVAL_TASK_MANAGER_RETRY_RECALL_WAIT_SEC"), 60, minimum=1),
        task_manager_max_history_turns=_as_int(merged.get("INTERNAL_EVAL_TASK_MANAGER_MAX_HISTORY_TURNS"), 5, minimum=0),
        task_manager_judge_source=judge_source,
        task_manager_drop_wait_timeout_sec=_as_float(merged.get("INTERNAL_EVAL_TASK_MANAGER_DROP_WAIT_TIMEOUT_SEC"), 3600.0, minimum=1.0),
        task_manager_routes=tm_routes,
        max_concurrent_runs=max_concurrent_runs,
        max_queued_runs=max_queued_runs,
        runtime_config_path=runtime_config_path,
        auto_resume_on_startup=_as_bool(merged.get("INTERNAL_EVAL_AUTO_RESUME"), True),
        cleanup_work_on_finish=_as_bool(merged.get("INTERNAL_EVAL_CLEANUP_WORK"), False),
        eval_poll_interval_sec=_as_float(merged.get("INTERNAL_EVAL_POLL_INTERVAL_SEC"), 1.5, minimum=0.05),
        webhook_timeout_sec=_as_float(merged.get("INTERNAL_EVAL_WEBHOOK_TIMEOUT_SEC"), 10.0, minimum=1.0),
        webhook_retries=_as_int(merged.get("INTERNAL_EVAL_WEBHOOK_RETRIES"), 3, minimum=0),
        api_prefix=get("INTERNAL_EVAL_API_PREFIX", "/api/v1/internal-eval").rstrip("/"),
        allowed_eval_types=allowed_eval_types,
        auth_tokens=auth_tokens,
        allow_localhost=allow_localhost,
        page_base_url=get("INTERNAL_EVAL_PAGE_BASE_URL").rstrip("/"),
        host=get("HOST", "0.0.0.0"),
        port=_as_int(merged.get("PORT"), 5003, minimum=1),
        max_inflight=_as_int(merged.get("INTERNAL_EVAL_MAX_INFLIGHT"), 32, minimum=1),
        max_inflight_per_caller=_as_int(merged.get("INTERNAL_EVAL_MAX_INFLIGHT_PER_CALLER"), 8, minimum=1),
        rate_limit_per_minute=_as_int(merged.get("INTERNAL_EVAL_RATE_LIMIT_PER_MINUTE"), 120, minimum=0),
        rate_limit_window_sec=_as_float(merged.get("INTERNAL_EVAL_RATE_LIMIT_WINDOW_SEC"), 60.0, minimum=1.0),
        gzip_min_bytes=_as_int(merged.get("INTERNAL_EVAL_GZIP_MIN_BYTES"), 1024, minimum=0),
    )
