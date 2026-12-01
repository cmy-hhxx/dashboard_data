#!/usr/bin/env python3
"""AIME evaluation speed & live gateway telemetry monitor for the dashboard server.

Migrated and upgraded from eval_agent_harness/server_monitor:
- Uses direct local filesystem access when Virginia SSD paths exist locally,
  or SSH when EVAL_SPEED_SSH_HOST is explicitly configured.
- Probes authenticated OpenAI-compatible gateways (/v1/models + /key/info)
  for real-time health, latency, last_active, and MaAS QoS RPM quota.
- Incrementally scans .parts/*.jsonl and .orchestrator/locks/* for live
  in-flight throughput, active writers, running chunks, and real-time RPM.
"""
from __future__ import annotations

import collections
import configparser
import glob
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

DEFAULTS = {
    "output_root": "/mnt/aime_eval_ssd/1_aime/eval_output/0_daily_eval",
    "input_root": "/mnt/aime_eval_ssd/1_aime/eval_input/0_daily_eval_input",
    "chunk_root": "/mnt/aime_eval_ssd/1_aime/eval_input/0_daily_eval_chunks",
    "lost_input_root": "/mnt/aime_eval_ssd/1_aime/eval_input/1_lost_user_eval",
    "lost_output_root": "/mnt/aime_eval_ssd/1_aime/eval_output/1_lost_user_eval",
    "cluster_root": "/mnt/aime_eval_ssd/1_aime/eval_output/cluster",
    "runtime_root": "/mnt/aime_eval_ssd/code/1_eval_harnes/runtime",
    "gateway_state": "/mnt/aime_eval_ssd/code/1_eval_harnes/runtime/orchestrator-state/gateway-health.json",
    "conf_ini": "/opt/eval_harness/main/config.ini",
    "refresh_seconds": 15,
    "input_refresh_seconds": 60,
    "history_seconds": 172800,
    "rpm_window_seconds": 180,
    "rate_window_seconds": 300,
    "ssh_host": "",
    "ssh_port": None,
    "identity_file": None,
    "ssh_options": [],
}

_LOCK = threading.Lock()
_STARTED = False
_CACHE_FILE: Path | None = None
# Mirror of the cache on the persistent datasets disk: /opt is rolled back when the
# container is rebuilt, and losing the cache means re-reading (and JSON-parsing) the
# whole 55 GB input tree just to show the counts again.
_PERSIST_FILE: Path | None = None
_MIRROR_AT = 0.0
_CONFIG: dict = dict(DEFAULTS)
_CONTROL_SOCKET = Path("/tmp/eval-dash-speed-%C")
_IDS_DIR: Path | None = None
_EVAL_IDS_CACHE: dict = {"sig": None, "ids": {}}

# 输入文件的 trace 键提取与 scripts/aime_data_inventory.py 完全一致：
# 行尾窗口里的最后一个 trace_id；没有就全行取最后一个（不回退到头部 meta.trace_id），
# 再没有才用 session_id。行尾没写完整的半行留给下一轮。
HEAD_HASH_BYTES = 4096
TAIL_WIN = 4096
HEAD_WIN = 1024
TID = re.compile(rb'"trace_id"\s*:\s*"([^"]+)"')
SID = re.compile(rb'"session_id"\s*:\s*"([^"]+)"')

_STATE: dict = {
    "available": False,
    "mode": "disabled",
    "ok": False,
    "error": "正在初始化实时统计…",
    "input_error": "",
    "updated_at": None,
    "last_success": None,
    "input_updated_at": None,
    "input_total": None,
    "models": {},
    "output_key_stats": {},
    "keys_sig": "",
    "input": {},
    "input_files": {},
    "input_ids": {},
    "output_files": {},
    "lost_user": {
        "input_sessions": 0,
        "input_traces": 0,
        "attr_sessions": 0,
        "attr_traces": 0,
        "attr_items": 0,
    },
    "gateways": {},
    "gateway_prev": {},
    "control": {},
    "rpm_limit_info": {},
    "cluster": {},
    "cluster_stats": {},
    "cluster_files": {},
    "cluster_output_sig": "",
    "cluster_updated_at": 0,
    "queue": {},
    "queue_history": collections.deque(),
    "locks": [],
    "part_files": {},
    "parts_seeded": False,
    "parts_seeded_at": 0.0,
    "part_events": collections.deque(),
    "active_writers": 0,
    "newest_part_age_s": None,
    "history": collections.deque(),
    "rpm_history": collections.deque(),
}


def _to_iso(ts) -> str | None:
    if not ts:
        return None
    return datetime.fromtimestamp(float(ts), timezone.utc).isoformat(timespec="seconds")


def _parse_iso_ts(value: str | None) -> float | None:
    if not value:
        return None
    try:
        s = str(value).strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        return None


def load_config(overrides: dict | None = None) -> dict:
    cfg = dict(DEFAULTS)
    env_map = {
        "output_root": "EVAL_SPEED_OUTPUT_ROOT",
        "input_root": "EVAL_SPEED_INPUT_ROOT",
        "chunk_root": "EVAL_SPEED_CHUNK_ROOT",
        "lost_input_root": "EVAL_SPEED_LOST_INPUT_ROOT",
        "lost_output_root": "EVAL_SPEED_LOST_OUTPUT_ROOT",
        "cluster_root": "EVAL_SPEED_CLUSTER_ROOT",
        "runtime_root": "EVAL_SPEED_RUNTIME_ROOT",
        "gateway_state": "EVAL_SPEED_GATEWAY_STATE",
        "conf_ini": "EVAL_SPEED_CONF_INI",
        "ssh_host": "EVAL_SPEED_SSH_HOST",
    }
    for key, env_name in env_map.items():
        val = os.environ.get(env_name)
        if val:
            cfg[key] = val
    for key, env_name in (
        ("refresh_seconds", "EVAL_SPEED_REFRESH_SECONDS"),
        ("input_refresh_seconds", "EVAL_SPEED_INPUT_REFRESH_SECONDS"),
        ("history_seconds", "EVAL_SPEED_HISTORY_SECONDS"),
        ("ssh_port", "EVAL_SPEED_SSH_PORT"),
    ):
        val = os.environ.get(env_name)
        if val and val.isdigit():
            cfg[key] = int(val)
    if os.environ.get("EVAL_SPEED_IDENTITY_FILE"):
        cfg["identity_file"] = os.environ["EVAL_SPEED_IDENTITY_FILE"]
    if overrides:
        cfg.update(overrides)
    if cfg["runtime_root"] and not (overrides and "gateway_state" in overrides) and not os.environ.get("EVAL_SPEED_GATEWAY_STATE"):
        cfg["gateway_state"] = str(Path(cfg["runtime_root"]) / "orchestrator-state" / "gateway-health.json")
    return cfg


def detect_mode(cfg: dict) -> tuple[str, bool, str]:
    """Choose local direct filesystem access, explicit SSH, or disabled."""
    if cfg.get("ssh_host"):
        return "ssh", True, ""
    if os.path.isdir(cfg["output_root"]) or os.path.isdir(cfg["input_root"]):
        return "local", True, ""
    products_env = os.environ.get("EVAL_PRODUCTS", "")
    if products_env and "aime" not in {x.strip() for x in products_env.split(",") if x.strip()}:
        return "disabled", False, "当前节点未部署 AIME 评测流水线（请切换至 AIME · 弗吉尼亚查看）"
    return "disabled", False, "当前环境未挂载 AIME 实时监控目录"


def _ssh_command(cfg: dict) -> list[str]:
    cmd = [
        "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
        "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=2",
        "-o", "LogLevel=ERROR",
        "-o", "ControlMaster=auto", "-o", f"ControlPath={_CONTROL_SOCKET}",
        "-o", "ControlPersist=10m",
    ]
    if cfg.get("identity_file"):
        cmd += ["-i", str(cfg["identity_file"])]
    if cfg.get("ssh_port"):
        cmd += ["-p", str(cfg["ssh_port"])]
    cmd += [str(opt) for opt in cfg.get("ssh_options", [])]
    cmd.append(str(cfg["ssh_host"]))
    return cmd


def _ssh_run(cfg: dict, script: str, timeout: int) -> str:
    proc = subprocess.run(_ssh_command(cfg) + [script], capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise RuntimeError(detail[-1] if detail else f"ssh exit {proc.returncode}")
    return proc.stdout


def _read_json_file(path: str | Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _read_channels_ini(cfg: dict) -> dict[str, dict]:
    candidates = [cfg.get("conf_ini") or ""]
    if cfg.get("runtime_root"):
        candidates.append(str(Path(cfg["runtime_root"]) / "config" / "config.ini"))
    channels: dict[str, dict] = {}
    for candidate in candidates:
        if not candidate or not os.path.isfile(candidate):
            continue
        parser = configparser.ConfigParser()
        try:
            parser.read(candidate, encoding="utf-8")
        except (OSError, configparser.Error):
            continue
        for section in parser.sections():
            if not section.startswith("channel."):
                continue
            name = section.removeprefix("channel.")
            if name in channels:
                continue
            vals = parser[section]
            base = (vals.get("base_url") or "").strip().rstrip("/")
            key = (vals.get("api_key") or "").strip()
            models = [m.strip() for m in (vals.get("models") or "").split(",") if m.strip()]
            if base:
                channels[name] = {
                    "channel": name,
                    "base_url": base,
                    "api_key": key,
                    "models": models,
                }
        if channels:
            break
    return channels


def _extract_maas_rpm(payload: dict, preferred_models: list[str]) -> tuple[int | None, str | None, str | None, list[str]]:
    info = payload.get("info") or {}
    models = [str(m) for m in (info.get("models") or []) if m]
    qos = ((info.get("metadata") or {}).get("maas_qos") or {})
    workload = qos.get("workload")
    qos_models = qos.get("models") or {}
    now_hm = datetime.now(timezone.utc).strftime("%H:%M")
    candidates = [m for m in preferred_models if m in qos_models] or list(qos_models.keys())
    active, configured = [], []
    for model in candidates:
        mrule = qos_models.get(model) or {}
        for rule in mrule.get("rules") or []:
            for win in rule.get("windows") or []:
                rpm = win.get("rpm")
                if not isinstance(rpm, int) or rpm <= 0:
                    continue
                start = str(win.get("start") or "00:00")
                end = str(win.get("end") or "24:00")
                entry = (rpm, f"{start}–{end} UTC")
                configured.append(entry)
                if start <= now_hm < end:
                    active.append(entry)
    picks = active or configured
    if picks:
        best_rpm, best_win = max(picks, key=lambda x: x[0])
        return best_rpm, best_win, workload, models
    fallback = info.get("rpm_limit")
    if isinstance(fallback, int) and fallback > 0:
        return fallback, None, workload, models
    return None, None, workload, models


def _probe_http(url: str, headers: dict[str, str] | None = None, timeout: float = 3.0) -> tuple[int, str, float]:
    t0 = time.monotonic()
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "ignore")
            return int(resp.status), body, round((time.monotonic() - t0) * 1000.0, 1)
    except urllib.error.HTTPError as err:
        try:
            body = err.read().decode("utf-8", "ignore")
        except Exception:
            body = ""
        return int(err.code), body, round((time.monotonic() - t0) * 1000.0, 1)
    except Exception:
        return 0, "", round((time.monotonic() - t0) * 1000.0, 1)


def _parse_vllm_metrics(text: str) -> tuple[int, int, float]:
    running = waiting = 0
    gen = 0.0
    for line in text.splitlines():
        if line.startswith("#") or " " not in line:
            continue
        if line.startswith("vllm:num_requests_running{"):
            try:
                running += int(float(line.rsplit(" ", 1)[1]))
            except ValueError:
                pass
        elif line.startswith("vllm:num_requests_waiting{"):
            try:
                waiting += int(float(line.rsplit(" ", 1)[1]))
            except ValueError:
                pass
        elif line.startswith("vllm:generation_tokens_total{"):
            try:
                gen += float(line.rsplit(" ", 1)[1])
            except ValueError:
                pass
    return running, waiting, gen


def _normalize_gateway_root(url: str) -> str:
    clean = url.strip().rstrip("/")
    if clean.endswith("/v1"):
        clean = clean[:-3]
    return clean


def _gateway_host_label(url: str) -> str:
    s = url.strip()
    s = re.sub(r"^https?://", "", s)
    return s.split("/", 1)[0]


def collect_gateway_local(cfg: dict) -> tuple[dict, dict, dict]:
    runtime_root = Path(cfg["runtime_root"]) if cfg.get("runtime_root") else None
    control = _read_json_file(runtime_root / "control.json") if runtime_root else {}
    rpm_limit_info = _read_json_file(runtime_root / "rpm-limit.json") if runtime_root else {}
    health = _read_json_file(cfg["gateway_state"]) if cfg.get("gateway_state") else {}
    ini_channels = _read_channels_ini(cfg)

    assignments = health.get("assignments") or {}
    healthy_urls = health.get("healthy") or []
    url_to_channels: dict[str, list[str]] = collections.defaultdict(list)
    for sec, url in assignments.items():
        ch_name = str(sec).removeprefix("channel.")
        url_to_channels[_normalize_gateway_root(str(url))].append(ch_name)

    targets: dict[str, dict] = {}
    ordered_urls = [_normalize_gateway_root(str(u)) for u in healthy_urls if u]
    for u in assignments.values():
        norm = _normalize_gateway_root(str(u))
        if norm and norm not in ordered_urls:
            ordered_urls.append(norm)
    if not ordered_urls:
        for ch in ini_channels.values():
            norm = _normalize_gateway_root(ch["base_url"])
            if norm and norm not in ordered_urls:
                ordered_urls.append(norm)
                url_to_channels[norm].append(ch["channel"])

    now = time.time()
    for root_url in ordered_urls:
        ch_names = sorted(set(url_to_channels.get(root_url) or []))
        matched_ini = None
        for ch_name in ch_names:
            if ch_name in ini_channels:
                matched_ini = ini_channels[ch_name]
                break
        if matched_ini is None:
            for ch in ini_channels.values():
                if _normalize_gateway_root(ch["base_url"]) == root_url:
                    matched_ini = ch
                    break
        api_key = matched_ini["api_key"] if matched_ini else ""
        pref_models = matched_ini["models"] if matched_ini else []
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}

        models_url = root_url + "/v1/models"
        code, models_body, latency_ms = _probe_http(models_url, headers=headers, timeout=2.5)
        models_list = list(pref_models)
        if code == 200 and models_body:
            try:
                m_payload = json.loads(models_body)
                data_items = m_payload.get("data") or []
                if isinstance(data_items, list) and data_items:
                    parsed_ids = [str(item.get("id")) for item in data_items if isinstance(item, dict) and item.get("id")]
                    if parsed_ids:
                        models_list = parsed_ids
            except ValueError:
                pass

        rpm_limit = rpm_limit_info.get("rpm") if isinstance(rpm_limit_info.get("rpm"), int) else None
        # Where the number came from: the key itself (authoritative), the harness's cached
        # rpm-limit.json, or nothing. The UI shows it so a stale cache is never read as real.
        rpm_source = "runtime" if rpm_limit else "none"
        rpm_window = None
        workload = None
        last_active = None
        active_ago_s = None
        cooldown = False
        tpm_limit = None
        has_key_info = False

        if api_key:
            ki_code, ki_body, _ = _probe_http(root_url + "/key/info", headers=headers, timeout=2.5)
            if ki_code == 200 and ki_body:
                try:
                    ki = json.loads(ki_body)
                    has_key_info = True
                    q_rpm, q_win, q_work, q_models = _extract_maas_rpm(ki, pref_models or models_list)
                    if q_rpm is not None:
                        rpm_limit = q_rpm
                        rpm_source = "key"
                    rpm_window = q_win
                    workload = q_work
                    if q_models:
                        models_list = q_models
                    info = ki.get("info") or {}
                    last_active = info.get("last_active")
                    ts = _parse_iso_ts(last_active)
                    if ts is not None:
                        active_ago_s = round(max(0.0, now - ts), 1)
                    meta = info.get("metadata") or {}
                    mgmt = meta.get("gateway_management") or {}
                    cooldown = bool(info.get("soft_budget_cooldown") or info.get("blocked") or mgmt.get("security_blocked"))
                    if isinstance(info.get("tpm_limit"), int):
                        tpm_limit = info.get("tpm_limit")
                except ValueError:
                    pass

        running = waiting = 0
        gen = 0.0
        has_vllm_metrics = False
        if not has_key_info:
            m_code, m_body, _ = _probe_http(root_url + "/metrics", timeout=1.5)
            if m_code == 200 and "vllm:" in m_body:
                has_vllm_metrics = True
                running, waiting, gen = _parse_vllm_metrics(m_body)

        host = _gateway_host_label(root_url)
        label = ch_names[0] if len(ch_names) == 1 else (matched_ini["channel"] if matched_ini else host)
        targets[label] = {
            "name": label,
            "host": host,
            "url": root_url + "/v1",
            "channels": ch_names or ([matched_ini["channel"]] if matched_ini else []),
            "code": code,
            "ok": code > 0 and code < 500,
            "healthy": code == 200,
            "latency_ms": latency_ms,
            "models": models_list,
            "workload": workload,
            "rpm_limit": rpm_limit,
            "rpm_source": rpm_source,
            "rpm_window": rpm_window,
            "tpm_limit": tpm_limit,
            "last_active": last_active,
            "active_ago_s": active_ago_s,
            "cooldown": cooldown,
            "metrics": has_vllm_metrics,
            "running": running,
            "waiting": waiting,
            "gen": gen,
        }

    return targets, control, rpm_limit_info


def _collect_local_output_files(cfg: dict) -> dict[str, dict]:
    files: dict[str, dict] = {}
    for src, root in (("daily", cfg["output_root"]), ("lost_user", cfg["lost_output_root"])):
        if not root or not os.path.isdir(root):
            continue
        try:
            entries = sorted(os.scandir(root), key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            model = entry.name
            for path in glob.glob(os.path.join(entry.path, "*attribution-*.jsonl")):
                if not os.path.isfile(path):
                    continue
                ma = re.search(r"attribution-(\d{4}-\d{2}-\d{2})", path)
                if not ma:
                    continue
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                files[path] = {
                    "source": src, "model": model, "kind": "attr",
                    "date": ma.group(1), "size": st.st_size, "mtime": st.st_mtime,
                }
            compact_dir = os.path.join(entry.path, "compact")
            if os.path.isdir(compact_dir):
                for path in glob.glob(os.path.join(compact_dir, "*compact-*.jsonl")):
                    if not os.path.isfile(path):
                        continue
                    mc = re.search(r"compact-(\d{4}-\d{2}-\d{2})", path)
                    if not mc:
                        continue
                    try:
                        st = os.stat(path)
                    except OSError:
                        continue
                    files[path] = {
                        "source": src, "model": model, "kind": "compact",
                        "date": mc.group(1), "size": st.st_size, "mtime": st.st_mtime,
                    }
    return files


def _collect_local_cluster_meta(cfg: dict) -> tuple[dict[str, dict], dict[str, dict]]:
    clusters: dict[str, dict] = {}
    cluster_files: dict[str, dict] = {}
    root = cfg["cluster_root"]
    if not root or not os.path.isdir(root):
        return clusters, cluster_files
    for entry in sorted(os.scandir(root), key=lambda e: e.name):
        if not entry.is_dir():
            continue
        manifest = os.path.join(entry.path, "MANIFEST.json")
        if not os.path.isfile(manifest):
            continue
        m = entry.name
        idx_path = os.path.join(entry.path, "item_index.jsonl")
        if os.path.isfile(idx_path):
            try:
                st = os.stat(idx_path)
                cluster_files[m] = {"size": st.st_size, "mtime": int(st.st_mtime)}
            except OSError:
                pass
        try:
            d = json.loads(Path(manifest).read_text(encoding="utf-8"))
            ds = d.get("dataset") or {}
            clusters[m] = {
                "items": int(ds.get("total_items") or 0),
                "traces": int(ds.get("total_traces") or 0),
                "generated_at": str(d.get("generated_at") or ""),
            }
        except (OSError, ValueError, TypeError):
            pass
    return clusters, cluster_files


def _collect_local_queue(cfg: dict) -> tuple[dict, list[dict]]:
    chunk_root = cfg["chunk_root"]
    output_root = cfg["output_root"]
    queue_root = os.path.join(output_root, ".orchestrator", "queue")
    locks_root = os.path.join(output_root, ".orchestrator", "locks")
    models: dict[str, dict] = collections.defaultdict(lambda: {"total": 0, "done": 0, "running": 0, "retry": 0})
    done_times: list[float] = []
    if chunk_root and os.path.isdir(chunk_root):
        for path in glob.glob(os.path.join(chunk_root, "*", "*", "*.jsonl")):
            if not os.path.isfile(path):
                continue
            rel = os.path.relpath(path, chunk_root).split(os.sep)
            if len(rel) >= 3:
                models[rel[0]]["total"] += 1
    if os.path.isdir(queue_root):
        for path in glob.glob(os.path.join(queue_root, "*.state")):
            key = os.path.basename(path)[:-6]
            if ".c" not in key:
                continue
            model = key.split("__", 1)[0]
            if model not in models:
                continue
            try:
                lines = Path(path).read_text(encoding="utf-8").splitlines()
            except OSError:
                continue
            status = lines[1] if len(lines) > 1 else ""
            if status == "0":
                models[model]["done"] += 1
                try:
                    done_times.append(os.stat(path).st_mtime)
                except OSError:
                    pass
            elif status == "running":
                models[model]["running"] += 1
            else:
                models[model]["retry"] += 1
    rows = []
    total = done = running = retry = 0
    for model in sorted(models):
        rec = models[model]
        rec["pending"] = max(0, rec["total"] - rec["done"] - rec["running"] - rec["retry"])
        total += rec["total"]
        done += rec["done"]
        running += rec["running"]
        retry += rec["retry"]
        rows.append({"name": model, **rec})
    queue = {
        "total": total,
        "done": done,
        "running": running,
        "retry": retry,
        "pending": max(0, total - done - running - retry),
        "done_since": min(done_times) if done_times else None,
        "done_last": max(done_times) if done_times else None,
        "models": rows,
    }
    locks: list[dict] = []
    now = time.time()
    if os.path.isdir(locks_root):
        for entry in sorted(os.scandir(locks_root), key=lambda e: e.name):
            if not entry.is_dir():
                continue
            unit = entry.name
            hb = os.path.join(entry.path, "heartbeat")
            cr = os.path.join(entry.path, "created")
            ow = os.path.join(entry.path, "owner")
            try:
                hb_t = os.stat(hb).st_mtime if os.path.exists(hb) else os.stat(entry.path).st_mtime
            except OSError:
                hb_t = now
            cr_t = hb_t
            if os.path.isfile(cr):
                try:
                    cr_t = float(Path(cr).read_text(encoding="utf-8").strip())
                except (OSError, ValueError):
                    pass
            owner = ""
            if os.path.isfile(ow):
                try:
                    owner = Path(ow).read_text(encoding="utf-8").strip()
                except OSError:
                    pass
            m_match = re.match(r"^([^_]+(?:_[^_]+)?)__(\d{4}-\d{2}-\d{2})\.(.+)$", unit)
            locks.append({
                "unit": unit,
                "model": m_match.group(1) if m_match else "",
                "date": m_match.group(2) if m_match else "",
                "chunk": m_match.group(3) if m_match else unit,
                "owner": owner,
                "elapsed_m": round(max(0.0, now - cr_t) / 60.0, 1),
                "heartbeat_age_s": round(max(0.0, now - hb_t), 1),
            })
    return queue, locks


def _keys_signature(cfg: dict) -> str:
    keys_root = os.path.join(cfg["output_root"], ".keys")
    if not os.path.isdir(keys_root):
        return ""
    parts = []
    for path in sorted(glob.glob(os.path.join(keys_root, "**", "*.keys"), recursive=True)):
        if not os.path.isfile(path):
            continue
        try:
            st = os.stat(path)
            parts.append(f"{os.path.relpath(path, keys_root)}:{st.st_size}:{st.st_mtime_ns}")
        except OSError:
            continue
    return "|".join(parts)


def _compute_local_key_stats(cfg: dict) -> dict[str, dict]:
    keys_root = os.path.join(cfg["output_root"], ".keys")
    if not os.path.isdir(keys_root):
        return {}
    models = collections.defaultdict(lambda: {
        "attr": set(), "compact": set(), "attr_dates": {}, "compact_dates": {},
        "attr_sessions": set(),
        "dates": collections.defaultdict(lambda: {"attr": set(), "compact": set(),
                                                  "completed": set(), "attr_sessions": set()}),
    })
    all_attr, all_compact = set(), set()
    for path in glob.glob(os.path.join(keys_root, "**", "*.keys"), recursive=True):
        if not os.path.isfile(path):
            continue
        rel = os.path.relpath(path, keys_root)
        parts = rel.split(os.sep)
        if not parts or not parts[0].startswith("aime_"):
            continue
        model = parts[0]
        kind = "compact" if ("compact" in rel) else "attr"
        match = re.search(r"(\d{4}-\d{2}-\d{2})", rel)
        date = match.group(1) if match else ""
        keys = models[model][kind]
        dates = models[model]["dates"][date][kind]
        try:
            with open(path, "r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        sid, traces = json.loads(line)
                    except Exception:
                        continue
                    if not isinstance(traces, list) or not traces:
                        continue
                    key = (str(sid), tuple(str(t) for t in traces))
                    keys.add(key)
                    dates.add(key)
                    if kind == "attr":
                        models[model]["attr_sessions"].add(str(sid))
                        models[model]["dates"][date]["attr_sessions"].add(str(sid))
                    (all_compact if kind == "compact" else all_attr).add(key)
                    models[model][kind + "_dates"][key] = date
        except OSError:
            continue
    all_completed = all_attr & all_compact
    base_completed = {model: row["attr"] & row["compact"] for model, row in models.items()}
    extra = {model: set() for model in models}
    for key in all_completed:
        if any(key in base_completed[model] for model in models):
            continue
        candidates = [m for m, row in models.items() if key in row["attr"]] or [m for m, row in models.items() if key in row["compact"]]
        if not candidates:
            continue
        model = candidates[0]
        extra[model].add(key)
        date = models[model]["attr_dates"].get(key) or models[model]["compact_dates"].get(key) or ""
        models[model]["dates"][date]["completed"].add(key)
    out: dict[str, dict] = {}
    for model, row in sorted(models.items()):
        attr, compact = row["attr"], row["compact"]
        completed = (attr & compact) | extra[model]
        dates = {}
        for date, drow in row["dates"].items():
            date_completed = (drow["attr"] & drow["compact"]) | drow["completed"]
            dates[date] = {
                "attr": len(drow["attr"]),
                "attr_sessions": len(drow["attr_sessions"]),
                "compact": len(drow["compact"]),
                "completed": len(date_completed),
                "sessions": len({k[0] for k in date_completed}),
            }
        out[model] = {
            "attr_rows": len(attr),
            "attr_sessions": len(row["attr_sessions"]),
            "compact_rows": len(compact),
            "completed": len(completed),
            "sessions": len({k[0] for k in completed}),
            "dates": dates,
        }
    out["__total"] = {
        "attr_rows": len(all_attr),
        "attr_sessions": len({k[0] for k in all_attr}),
        "compact_rows": len(all_compact),
        "completed": len(all_completed),
        "sessions": len({k[0] for k in all_completed}),
    }
    return out


def _count_local_output_files(items: list[tuple[str, int, str, int]]) -> dict[str, dict]:
    counts: dict[str, dict] = {}
    for path, offset, kind, size in items:
        try:
            with open(path, "rb") as fh:
                fh.seek(offset)
                data = fh.read()
        except OSError:
            continue
        end = data.rfind(b"\n")
        if end < 0:
            counts[path] = {"lines": 0, "items": 0, "used": 0, "sessions": [], "traces": 0, "trace_ids": []}
            continue
        complete = data[:end + 1]
        if kind != "attr":
            lines = sum(1 for raw in complete.split(b"\n") if raw.strip())
            counts[path] = {"lines": lines, "items": 0, "used": len(complete), "sessions": [], "traces": 0}
            continue
        lines = items_n = 0
        sessions: set[str] = set()
        trace_ids: set[str] = set()
        for raw in complete.split(b"\n"):
            raw = raw.strip()
            if not raw:
                continue
            try:
                row = json.loads(raw)
            except Exception:
                continue
            lines += 1
            sm = row.get("session_meta") or {}
            sid = sm.get("session_id")
            if sid:
                sessions.add(str(sid))
            for turn in (row.get("turns") or []):
                items_n += len(turn.get("problem") or [])
                tm = turn.get("meta") or {}
                sid2 = tm.get("session_id")
                if sid2:
                    sessions.add(str(sid2))
                tid = tm.get("trace_id")
                if tid:
                    trace_ids.add(str(tid))
        counts[path] = {
            "lines": lines,
            "items": items_n,
            "used": len(complete),
            "sessions": sorted(sessions),
            "traces": len(trace_ids),
            "trace_ids": sorted(trace_ids),
        }
    return counts


def _collect_local_input_meta(cfg: dict) -> dict[str, dict]:
    files: dict[str, dict] = {}
    for src, root in (("daily", cfg["input_root"]), ("lost_user", cfg["lost_input_root"])):
        if not root or not os.path.isdir(root):
            continue
        for entry in sorted(os.scandir(root), key=lambda e: e.name):
            if not entry.is_dir():
                continue
            model = entry.name
            for path in glob.glob(os.path.join(entry.path, "*.jsonl")):
                if not os.path.isfile(path):
                    continue
                date = Path(path).stem
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
                    continue
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                files[path] = {
                    "source": src, "model": model, "date": date,
                    "size": st.st_size, "mtime_ns": st.st_mtime_ns,
                    "ctime_ns": st.st_ctime_ns,
                }
    return files


def _head_md5(path: str, limit: int) -> str:
    """只哈希文件前缀 limit 字节，用来判断「只是追加」还是「被回填重写」。"""
    if limit <= 0:
        return ""
    h = hashlib.md5()
    try:
        with open(path, "rb") as fh:
            h.update(fh.read(limit))
    except OSError:
        return ""
    return h.hexdigest()


def _count_local_input_files(items: list[tuple[str, int]]) -> dict[str, dict]:
    """从 offset 起扫描完整行，返回行数、唯一 trace 键和 session。

    ``keys`` 与盘点脚本同名口径：``T:<trace_id>``，没有 trace_id 时回退
    ``S:<session_id>``，两者都没有记 ``NONE``。``traces`` 就是键的个数。
    """
    counts: dict[str, dict] = {}
    for path, offset in items:
        lines = used = 0
        sessions: set[str] = set()
        keys: set[str] = set()
        try:
            # Line-by-line: a cold start walks the whole input tree (61 GB), and slurping
            # each file kept ~1 GB per file resident for no reason.
            with open(path, "rb") as fh:
                fh.seek(offset)
                while True:
                    raw = fh.readline()
                    if not raw or not raw.endswith(b"\n"):
                        break  # a half-written line stays for the next run
                    used += len(raw)
                    if not raw.strip():
                        continue
                    lines += 1
                    raw = raw.rstrip(b"\n")
                    m = TID.findall(raw[-TAIL_WIN:]) or TID.findall(raw)
                    if m:
                        keys.add("T:" + m[-1].decode("ascii", "ignore"))
                    else:
                        s = SID.search(raw[:HEAD_WIN])
                        keys.add("S:" + s.group(1).decode("ascii", "ignore") if s else "NONE")
                    s = SID.search(raw[:HEAD_WIN])
                    if s:
                        sessions.add(s.group(1).decode("ascii", "ignore"))
        except OSError:
            continue
        counts[path] = {
            "lines": lines,
            "used": used,
            "sessions": sorted(sessions),
            "keys": sorted(keys),
            "traces": len(keys),
        }
    return counts


def _compute_local_cluster_dist(cfg: dict) -> dict[str, dict]:
    cluster_root = cfg["cluster_root"]
    if not cluster_root or not os.path.isdir(cluster_root):
        return {}
    output_roots = [r for r in (cfg["output_root"], cfg["lost_output_root"]) if r and os.path.isdir(r)]
    dist: dict[str, dict] = {}
    for model in sorted(os.listdir(cluster_root)):
        index = os.path.join(cluster_root, model, "item_index.jsonl")
        if not os.path.isfile(index):
            continue
        out: dict[str, bool] = {}
        for root in output_roots:
            for path in glob.glob(os.path.join(root, model, "*attribution-*.jsonl")):
                if not os.path.isfile(path):
                    continue
                try:
                    with open(path, encoding="utf-8") as fh:
                        for line in fh:
                            try:
                                row = json.loads(line)
                            except Exception:
                                continue
                            for turn in row.get("turns") or []:
                                tid = (turn.get("meta") or {}).get("trace_id")
                                if not tid:
                                    continue
                                tid_s = str(tid)
                                out[tid_s] = out.get(tid_s, False) or bool(turn.get("problem"))
                except OSError:
                    continue
        index_ids: set[str] = set()
        try:
            with open(index, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        row = json.loads(line)
                    except Exception:
                        continue
                    tid = row.get("trace_id")
                    if tid:
                        index_ids.add(str(tid))
        except OSError:
            continue
        landed = len(out)
        problem = sum(1 for v in out.values() if v)
        clustered = sum(1 for tid, v in out.items() if v and tid in index_ids)
        pending = problem - clustered
        handled = landed - pending
        dist[model] = {
            "landed": landed,
            "problem": problem,
            "zero": landed - problem,
            "clustered": clustered,
            "pending": pending,
            "handled": handled,
            "index_only": len(index_ids - set(out)),
            "index_unique": len(index_ids),
        }
    return dist


def _scan_parts_local(cfg: dict, old_part_files: dict[str, dict], seeded: bool) -> tuple[dict[str, dict], dict]:
    parts_root = os.path.join(cfg["output_root"], ".parts")
    now = time.time()
    new_files: dict[str, dict] = {}
    attr_rows = compact_rows = reqs = active_writers = 0
    newest_mtime = 0.0
    if not os.path.isdir(parts_root):
        return new_files, {"a": 0, "c": 0, "r": 0, "active_writers": 0, "newest_age_s": None}

    for dirpath, _dirnames, filenames in os.walk(parts_root):
        for fname in filenames:
            if not fname.endswith(".jsonl"):
                continue
            path = os.path.join(dirpath, fname)
            try:
                st = os.stat(path)
            except OSError:
                continue
            size = st.st_size
            mtime = st.st_mtime
            if mtime > newest_mtime:
                newest_mtime = mtime
            if now - mtime <= 60.0:
                active_writers += 1
            prev = old_part_files.get(path)
            prev_offset = int(prev.get("offset", 0)) if prev else 0
            if not seeded:
                new_files[path] = {"size": size, "mtime": mtime, "offset": size}
                continue
            if prev and size == int(prev.get("size", 0)) and mtime == float(prev.get("mtime", 0)):
                new_files[path] = prev
                continue
            offset = prev_offset if (prev and size >= prev_offset) else 0
            used = 0
            if size > offset:
                try:
                    with open(path, "rb") as fh:
                        fh.seek(offset)
                        data = fh.read()
                    end = data.rfind(b"\n")
                    if end >= 0:
                        complete = data[:end + 1]
                        used = len(complete)
                        is_compact = f"{os.sep}compact{os.sep}" in path
                        for raw in complete.split(b"\n"):
                            raw = raw.strip()
                            if not raw:
                                continue
                            try:
                                row = json.loads(raw)
                            except Exception:
                                continue
                            turns = row.get("turns") or []
                            t_cnt = max(1, len(turns))
                            if is_compact:
                                compact_rows += 1
                                comps = sum(len(t.get("components") or []) for t in turns)
                                reqs += 9 * t_cnt + comps
                            else:
                                attr_rows += 1
                                probs = sum(len(t.get("problem") or []) for t in turns)
                                reqs += t_cnt + max(t_cnt, probs) * 3
                except OSError:
                    pass
            new_files[path] = {"size": size, "mtime": mtime, "offset": min(size, offset + used)}

    newest_age_s = round(max(0.0, now - newest_mtime), 1) if newest_mtime > 0 else None
    return new_files, {
        "a": attr_rows,
        "c": compact_rows,
        "r": reqs,
        "active_writers": active_writers,
        "newest_age_s": newest_age_s,
    }


def _ssh_parts_script(cfg: dict, prev_files: dict[str, dict], seeded: bool) -> str:
    payload = json.dumps({"prev": {k: int(v.get("offset", 0)) for k, v in prev_files.items()}, "seeded": seeded})
    return f"python3 - <<'PY'\nimport json, os, time\nroot = {repr(os.path.join(cfg['output_root'], '.parts'))}\nreq = json.loads({repr(payload)})\nprev = req['prev']\nseeded = bool(req['seeded'])\nnow = time.time()\nfiles = {{}}\na = c = r = active = 0\nnewest = 0.0\nif os.path.isdir(root):\n  for dp, _, fns in os.walk(root):\n    for fn in fns:\n      if not fn.endswith('.jsonl'): continue\n      p = os.path.join(dp, fn)\n      try: st = os.stat(p)\n      except OSError: continue\n      sz, mt = st.st_size, st.st_mtime\n      if mt > newest: newest = mt\n      if now - mt <= 60.0: active += 1\n      if not seeded:\n        files[p] = {{'size': sz, 'mtime': mt, 'offset': sz}}\n        continue\n      off = prev.get(p, 0)\n      if sz < off: off = 0\n      used = 0\n      if sz > off:\n        try:\n          with open(p, 'rb') as fh:\n            fh.seek(off)\n            data = fh.read()\n          end = data.rfind(b'\\n')\n          if end >= 0:\n            comp = data[:end+1]\n            used = len(comp)\n            is_c = '/compact/' in p\n            for raw in comp.split(b'\\n'):\n              raw = raw.strip()\n              if not raw: continue\n              try: row = json.loads(raw)\n              except Exception: continue\n              turns = row.get('turns') or []\n              tc = max(1, len(turns))\n              if is_c:\n                c += 1\n                r += 9 * tc + sum(len(t.get('components') or []) for t in turns)\n              else:\n                a += 1\n                probs = sum(len(t.get('problem') or []) for t in turns)\n                r += tc + max(tc, probs) * 3\n        except OSError: pass\n      files[p] = {{'size': sz, 'mtime': mt, 'offset': min(sz, off + used)}}\nprint(json.dumps({{'files': files, 'delta': {{'a': a, 'c': c, 'r': r, 'active_writers': active, 'newest_age_s': round(max(0.0, now - newest), 1) if newest > 0 else None}}}}))\nPY"


def _ssh_gateway_script(cfg: dict) -> str:
    return f"""python3 - <<'PY'
import collections, configparser, json, os, re, time, urllib.error, urllib.request
from datetime import datetime, timezone
runtime_root = {repr(str(cfg.get('runtime_root') or ''))}
gw_state_path = {repr(str(cfg.get('gateway_state') or ''))}
conf_candidates = [{repr(str(cfg.get('conf_ini') or ''))}, os.path.join(runtime_root, 'config', 'config.ini') if runtime_root else '']
def rj(p):
  try: return json.loads(open(p, encoding='utf-8').read()) if p and os.path.isfile(p) else {{}}
  except Exception: return {{}}
control = rj(os.path.join(runtime_root, 'control.json')) if runtime_root else {{}}
rpm_info = rj(os.path.join(runtime_root, 'rpm-limit.json')) if runtime_root else {{}}
health = rj(gw_state_path)
ini = {{}}
for cpath in conf_candidates:
  if not cpath or not os.path.isfile(cpath): continue
  cp = configparser.ConfigParser()
  try: cp.read(cpath, encoding='utf-8')
  except Exception: continue
  for s in cp.sections():
    if not s.startswith('channel.'): continue
    n = s[8:]
    if n in ini: continue
    b = (cp[s].get('base_url') or '').strip().rstrip('/')
    if b: ini[n] = {{'channel': n, 'base_url': b, 'api_key': (cp[s].get('api_key') or '').strip(), 'models': [m.strip() for m in (cp[s].get('models') or '').split(',') if m.strip()]}}
  if ini: break
def norm(u):
  u = str(u).strip().rstrip('/')
  return u[:-3] if u.endswith('/v1') else u
def probe(url, hdrs, timeout=2.5):
  t0 = time.monotonic()
  req = urllib.request.Request(url, headers=hdrs or {{}})
  try:
    with urllib.request.urlopen(req, timeout=timeout) as resp:
      return int(resp.status), resp.read().decode('utf-8', 'ignore'), round((time.monotonic()-t0)*1000, 1)
  except urllib.error.HTTPError as e:
    return int(e.code), '', round((time.monotonic()-t0)*1000, 1)
  except Exception:
    return 0, '', round((time.monotonic()-t0)*1000, 1)
assign = health.get('assignments') or {{}}
u2c = collections.defaultdict(list)
for k, v in assign.items(): u2c[norm(v)].append(str(k).removeprefix('channel.'))
urls = []
for u in list(health.get('healthy') or []) + list(assign.values()):
  nu = norm(u)
  if nu and nu not in urls: urls.append(nu)
if not urls:
  for ch in ini.values():
    nu = norm(ch['base_url'])
    if nu and nu not in urls:
      urls.append(nu); u2c[nu].append(ch['channel'])
gws = {{}}
now = time.time()
now_hm = datetime.now(timezone.utc).strftime('%H:%M')
for ru in urls:
  chs = sorted(set(u2c.get(ru) or []))
  m_ini = next((ini[c] for c in chs if c in ini), None) or next((c for c in ini.values() if norm(c['base_url']) == ru), None)
  key = m_ini['api_key'] if m_ini else ''
  pref = m_ini['models'] if m_ini else []
  hdrs = {{'Authorization': 'Bearer ' + key}} if key else {{}}
  code, body, lat = probe(ru + '/v1/models', hdrs)
  models = list(pref)
  if code == 200 and body:
    try:
      ds = json.loads(body).get('data') or []
      ids = [str(x.get('id')) for x in ds if isinstance(x, dict) and x.get('id')]
      if ids: models = ids
    except Exception: pass
  rpm_limit = rpm_info.get('rpm') if isinstance(rpm_info.get('rpm'), int) else None
  rpm_win = workload = last_active = ago = tpm = None
  cooldown = False
  if key:
    kc, kb, _ = probe(ru + '/key/info', hdrs)
    if kc == 200 and kb:
      try:
        ki = json.loads(kb); info = ki.get('info') or {{}}
        meta = info.get('metadata') or {{}}; qos = meta.get('maas_qos') or {{}}
        workload = qos.get('workload'); qm = qos.get('models') or {{}}
        cands = [m for m in (pref or models) if m in qm] or list(qm.keys())
        act, cfgd = [], []
        for m in cands:
          for r in (qm.get(m) or {{}}).get('rules') or []:
            for w in r.get('windows') or []:
              rv = w.get('rpm')
              if isinstance(rv, int) and rv > 0:
                st, en = str(w.get('start') or '00:00'), str(w.get('end') or '24:00')
                cfgd.append((rv, st + '–' + en + ' UTC'))
                if st <= now_hm < en: act.append((rv, st + '–' + en + ' UTC'))
        pks = act or cfgd
        if pks: rpm_limit, rpm_win = max(pks, key=lambda x: x[0])
        elif isinstance(info.get('rpm_limit'), int): rpm_limit = info.get('rpm_limit')
        last_active = info.get('last_active')
        if last_active:
          try:
            s = last_active[:-1] + '+00:00' if last_active.endswith('Z') else last_active
            ago = round(max(0.0, now - datetime.fromisoformat(s).timestamp()), 1)
          except Exception: pass
        cooldown = bool(info.get('soft_budget_cooldown') or info.get('blocked') or (meta.get('gateway_management') or {{}}).get('security_blocked'))
        if isinstance(info.get('tpm_limit'), int): tpm = info.get('tpm_limit')
      except Exception: pass
  host = re.sub(r'^https?://', '', ru).split('/', 1)[0]
  label = chs[0] if len(chs) == 1 else (m_ini['channel'] if m_ini else host)
  gws[label] = {{'name': label, 'host': host, 'url': ru + '/v1', 'channels': chs, 'code': code, 'ok': 0 < code < 500, 'healthy': code == 200, 'latency_ms': lat, 'models': models, 'workload': workload, 'rpm_limit': rpm_limit, 'rpm_window': rpm_win, 'tpm_limit': tpm, 'last_active': last_active, 'active_ago_s': ago, 'cooldown': cooldown, 'metrics': False, 'running': 0, 'waiting': 0, 'gen': 0.0}}
print(json.dumps({{'gateways': gws, 'control': control, 'rpm_limit_info': rpm_info}}, ensure_ascii=False))
PY"""


def _load_eval_ids(cfg: dict, sig: str) -> dict[tuple[str, str], set[str]]:
    """读取 .keys，按 (model, date) 建评测过的 trace 键集合（与盘点脚本一致）。"""
    if _EVAL_IDS_CACHE["sig"] == sig and _EVAL_IDS_CACHE["ids"]:
        return _EVAL_IDS_CACHE["ids"]
    ids: dict[tuple[str, str], set[str]] = {}
    keys_root = os.path.join(cfg["output_root"], ".keys")
    if os.path.isdir(keys_root):
        for path in glob.glob(os.path.join(keys_root, "**", "*.keys"), recursive=True):
            if not os.path.isfile(path):
                continue
            rel = os.path.relpath(path, keys_root)
            parts = rel.split(os.sep)
            if not parts or not parts[0].startswith("aime_"):
                continue
            model = parts[0]
            if not os.path.basename(path).startswith(model + "_attribution-"):
                continue
            m = re.search(r"(\d{4}-\d{2}-\d{2})", rel)
            if not m:
                continue
            bucket = ids.setdefault((model, m.group(1)), set())
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                        except ValueError:
                            continue
                        if not isinstance(obj, list) or len(obj) < 2:
                            continue
                        if isinstance(obj[0], str):
                            bucket.add("S:" + obj[0])
                        val = obj[1]
                        for tid in (val if isinstance(val, list) else [val]):
                            if isinstance(tid, str):
                                bucket.add("T:" + tid)
            except OSError:
                continue
    _EVAL_IDS_CACHE["sig"] = sig
    _EVAL_IDS_CACHE["ids"] = ids
    return ids


def _input_ids_path(rec: dict) -> Path | None:
    if _IDS_DIR is None:
        return None
    return _IDS_DIR / str(rec["model"]) / (str(rec["date"]) + ".ids")


def _read_input_ids(rec: dict) -> list[str] | None:
    path = _input_ids_path(rec)
    if path is None or not path.is_file():
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return [line.rstrip("\n") for line in fh if line.strip()]
    except OSError:
        return None


def _write_input_ids(rec: dict, keys: list[str]) -> None:
    path = _input_ids_path(rec)
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text("\n".join(keys) + ("\n" if keys else ""), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def _update_input_cache(old: dict[str, dict], meta: dict[str, dict],
                        counts: dict[str, dict], old_ids: dict[str, list[str]]) -> tuple[dict[str, dict], dict[str, list[str]]]:
    """合并本次扫描结果。

    ``offset > 0`` 表示只是在旧内容后追加；否则是整文件重读（新增、被回填重写、
    或与旧 offset 对不上）。只有追加才把旧的 trace 键并进来，重写必须丢掉旧计数，
    否则上游清洗一次就会把页面数字叠高（2026-11-20 的 182,292 就是这么来的）。
    """
    new: dict[str, dict] = {}
    ids_out: dict[str, list[str]] = {}
    for path, rec in meta.items():
        prev = old.get(path)
        size = int(rec["size"])
        old_offset = int(prev.get("offset", 0)) if prev else 0
        got = counts.get(path)
        if got is None:
            if prev:
                new[path] = prev
            continue
        append = bool(prev and int(got.get("offset", 0)) > 0)
        if append:
            keys = sorted(set(old_ids.get(path) or []) | set(got.get("keys") or []))
            lines = int(prev.get("lines", 0)) + int(got.get("lines", 0))
            sessions = sorted(set(prev.get("sessions") or []) | set(got.get("sessions") or []))
            offset = min(size, old_offset + int(got.get("used", 0)))
        else:
            keys = list(got.get("keys") or [])
            lines = int(got.get("lines", 0))
            sessions = list(got.get("sessions") or [])
            offset = min(size, int(got.get("used", 0)))
        limit = min(HEAD_HASH_BYTES, offset)
        ids_out[path] = keys
        new[path] = {
            **rec, "size": size, "offset": offset, "lines": lines,
            "sessions": sessions, "traces": len(keys),
            "head_limit": limit, "head": _head_md5(path, limit) if limit else "",
        }
    return new, ids_out


def _output_attr_ids() -> dict[tuple[str, str], set[str]]:
    """该 (model, date) 已评测的 trace 键，取自 attribution 输出文件本身。

    2026-11-06 起 fast 模型不再落 ``.keys`` 侧车（只有 ``.meta``），只读 .keys 会让
    这些天整段变成「待评测」。输出文件里的 ``turns[].meta.trace_id`` 与旧 .keys
    内容逐条一致（2026-11-20 实测 expert 11-19 / 11-05、fast 11-05 完全相同）。
    """
    out: dict[tuple[str, str], set[str]] = {}
    for rec in _STATE["output_files"].values():
        if rec.get("kind") != "attr":
            continue
        key = (str(rec.get("model")), str(rec.get("date")))
        bucket = out.setdefault(key, set())
        bucket.update("T:" + str(t) for t in (rec.get("trace_ids") or []))
    return out


def _apply_eval_ids_locked(input_ids: dict[str, list[str]],
                           eval_ids: dict[tuple[str, str], set[str]]) -> None:
    out_ids = _output_attr_ids()
    for path, rec in _STATE["input_files"].items():
        keys = set(input_ids.get(path) or [])
        bucket = (str(rec.get("model")), str(rec.get("date")))
        ev = eval_ids.get(bucket, set()) | out_ids.get(bucket, set())
        rec["evaluated"] = len(keys & ev) if keys else 0
        rec["pending"] = len(keys - ev) if keys else 0


def _rebuild_input_locked() -> None:
    models: dict[str, dict] = {}
    lost_in_sessions: set[str] = set()
    lost_in_traces = 0
    for rec in _STATE["input_files"].values():
        row = models.setdefault(rec["model"], {
            "input": 0, "sessions": set(), "traces": 0,
            "evaluated": 0, "pending": 0, "dates": {},
        })
        lines = int(rec.get("lines", 0))
        traces = int(rec.get("traces", 0))
        evaluated = int(rec.get("evaluated", 0))
        pending = int(rec.get("pending", 0))
        row["input"] += lines
        row["sessions"].update(rec.get("sessions") or [])
        row["traces"] += traces
        row["evaluated"] += evaluated
        row["pending"] += pending
        drow = row["dates"].setdefault(rec["date"], {
            "input": 0, "sessions": set(), "traces": 0, "evaluated": 0, "pending": 0,
        })
        drow["input"] += lines
        drow["sessions"].update(rec.get("sessions") or [])
        drow["traces"] += traces
        drow["evaluated"] += evaluated
        drow["pending"] += pending
        if rec.get("source") == "lost_user":
            lost_in_sessions.update(rec.get("sessions") or [])
            lost_in_traces += traces
    for row in models.values():
        row["sessions"] = len(row["sessions"])
        for drow in row["dates"].values():
            drow["sessions"] = len(drow["sessions"])
    _STATE["input"] = models
    _STATE["input_total"] = sum(v["input"] for v in models.values()) or None
    _STATE["lost_user"]["input_sessions"] = len(lost_in_sessions)
    _STATE["lost_user"]["input_traces"] = lost_in_traces


def _rebuild_output_locked() -> None:
    models: dict[str, dict] = {}
    lost_out_sessions: set[str] = set()
    lost_out_trace_ids: set[str] = set()
    lost_out_items = 0
    for rec in _STATE["output_files"].values():
        row = models.setdefault(rec["model"], {
            "attr": 0, "compact": 0, "items": 0, "attr_sessions": set(),
            "trace_ids": set(), "attr_dates": {}, "compact_dates": {}, "date_sessions": {},
            "date_trace_ids": {}, "daily_attr_sessions": set(), "daily_compact": 0,
        })
        lines = int(rec.get("lines", 0))
        if rec["kind"] == "attr":
            row["attr"] += lines
            row["items"] += int(rec.get("items", 0))
            row["attr_sessions"].update(rec.get("sessions") or [])
            ids = set(rec.get("trace_ids") or [])
            row["trace_ids"].update(ids)
            row["attr_dates"][rec["date"]] = row["attr_dates"].get(rec["date"], 0) + lines
            row["date_sessions"].setdefault(rec["date"], set()).update(rec.get("sessions") or [])
            row["date_trace_ids"].setdefault(rec["date"], set()).update(ids)
            if rec.get("source", "daily") == "daily":
                row["daily_attr_sessions"].update(rec.get("sessions") or [])
            if rec.get("source") == "lost_user":
                lost_out_sessions.update(rec.get("sessions") or [])
                lost_out_trace_ids.update(ids)
                lost_out_items += int(rec.get("items", 0))
        else:
            row["compact"] += lines
            row["compact_dates"][rec["date"]] = row["compact_dates"].get(rec["date"], 0) + lines
            if rec.get("source", "daily") == "daily":
                row["daily_compact"] += lines
    for row in models.values():
        row["attr_sessions"] = len(row["attr_sessions"])
        row["daily_attr_sessions"] = len(row["daily_attr_sessions"])
        row["attr_traces"] = len(row.pop("trace_ids"))
        row["attr_date_sessions"] = {d: len(v) for d, v in row.pop("date_sessions").items()}
        row["attr_date_traces"] = {d: len(v) for d, v in row.pop("date_trace_ids").items()}
    _STATE["models"] = models
    _STATE["lost_user"]["attr_sessions"] = len(lost_out_sessions)
    _STATE["lost_user"]["attr_traces"] = len(lost_out_trace_ids)
    _STATE["lost_user"]["attr_items"] = lost_out_items


def _trim_history_locked() -> None:
    cutoff = time.time() - float(_CONFIG["history_seconds"])
    while _STATE["history"] and _STATE["history"][0]["t"] < cutoff:
        _STATE["history"].popleft()
    while _STATE["rpm_history"] and _STATE["rpm_history"][0]["t"] < cutoff:
        _STATE["rpm_history"].popleft()
    while _STATE["queue_history"] and _STATE["queue_history"][0]["t"] < cutoff:
        _STATE["queue_history"].popleft()
    ev_cutoff = time.time() - 1800.0
    while _STATE["part_events"] and _STATE["part_events"][0]["t"] < ev_cutoff:
        _STATE["part_events"].popleft()


def _update_output_cache(old: dict[str, dict], meta: dict[str, dict], counts: dict[str, dict]) -> dict[str, dict]:
    new: dict[str, dict] = {}
    for path, rec in meta.items():
        prev = old.get(path)
        size = int(rec["size"])
        old_size = int(prev.get("size", 0)) if prev else 0
        old_offset = int(prev.get("offset", old_size)) if prev else 0
        needs = prev is None or size != old_size
        if needs and path not in counts:
            if prev:
                new[path] = prev
            continue
        got = counts.get(path)
        if got:
            append = bool(prev and size >= old_offset and old_offset > 0)
            lines = int(got.get("lines", 0)) + (int(prev.get("lines", 0)) if append else 0)
            items = int(got.get("items", 0)) + (int(prev.get("items", 0)) if append else 0)
            sessions = sorted(set(prev.get("sessions") or []) | set(got.get("sessions") or [])) if append else (got.get("sessions") or [])
            trace_ids = set(prev.get("trace_ids") or []) if append else set()
            trace_ids.update(got.get("trace_ids") or [])
            traces = len(trace_ids)
            offset = min(size, (old_offset if append else 0) + int(got.get("used", 0)))
        else:
            lines = int(prev.get("lines", 0)) if prev else 0
            items = int(prev.get("items", 0)) if prev else 0
            sessions = prev.get("sessions") if prev else []
            trace_ids = set(prev.get("trace_ids") or [])
            traces = len(trace_ids)
            offset = old_offset
        new[path] = {
            **rec, "size": size, "offset": offset, "lines": lines, "items": items,
            "sessions": sessions, "traces": traces,
            "trace_ids": sorted(trace_ids) if rec["kind"] == "attr" else [],
        }
    return new


def _mirror_stats(text: str) -> None:
    """Copy the 48h stats cache to the persistent disk every 60s (survives container rebuild)."""
    global _MIRROR_AT
    if not _PERSIST_FILE:
        return
    now = time.time()
    if now - _MIRROR_AT < 60:
        return
    try:
        _PERSIST_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = _PERSIST_FILE.with_suffix(".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(_PERSIST_FILE)
        _MIRROR_AT = now
    except OSError:
        pass


def _load_stats(source: Path | None = None) -> bool:
    target = source or _CACHE_FILE
    if not target or not target.is_file():
        return False
    try:
        payload_data = json.loads(target.read_text(encoding="utf-8"))
        version = int(payload_data.get("version") or 0)
        if version not in (4, 5, 6):
            return False
        hist = payload_data.get("history") or []
        if version < 6:
            # v5 accidentally summed __total into k, doubling it; normalize once on load.
            for pt in hist:
                if isinstance(pt, dict) and "k" in pt and "a" in pt and pt["k"] > pt["a"] * 1.5:
                    pt["k"] = pt["k"] // 2
        rpm_hist = payload_data.get("rpm_history") or []
        if not rpm_hist and len(hist) >= 2:
            # Seed the 48h RPM trend from landed attribution/compact deltas when migrating from v5.
            j = 0
            for cur in hist:
                t = float(cur.get("t") or 0)
                while j + 1 < len(hist) and float(hist[j + 1].get("t") or 0) <= t - 300:
                    j += 1
                base = hist[j]
                span = t - float(base.get("t") or 0)
                if span < 30:
                    continue
                pa = round(max(0.0, (float(cur.get("a") or 0) - float(base.get("a") or 0)) / span * 60.0), 1)
                pc = round(max(0.0, (float(cur.get("c") or 0) - float(base.get("c") or 0)) / span * 60.0), 1)
                # No cap here: the real ceiling is whatever the key reports, not a hardcoded 500.
                rpm_hist.append({"t": t, "rpm": round(pa * 13.0 + pc * 14.0, 1), "pa": pa, "pc": pc})
        saved_at = float(payload_data.get("saved_at") or 0.0)
        stale_gap = max(90.0, float(_CONFIG.get("refresh_seconds", 15)) * 4.0)
        parts_fresh = bool(saved_at and (time.time() - saved_at) <= stale_gap)
        with _LOCK:
            _STATE["input_files"] = payload_data.get("input_files") or {}
            _STATE["input_ids"] = {}
            _STATE["output_files"] = payload_data.get("output_files") or {}
            _STATE["output_key_stats"] = payload_data.get("output_key_stats") or {}
            _STATE["keys_sig"] = payload_data.get("keys_sig") or ""
            _STATE["history"] = collections.deque(hist)
            _STATE["rpm_history"] = collections.deque(rpm_hist)
            _STATE["queue_history"] = collections.deque(payload_data.get("queue_history") or [])
            if parts_fresh:
                _STATE["part_files"] = payload_data.get("part_files") or {}
                _STATE["parts_seeded"] = bool(payload_data.get("parts_seeded", False))
                _STATE["parts_seeded_at"] = float(payload_data.get("parts_seeded_at") or 0.0)
                _STATE["part_events"] = collections.deque(payload_data.get("part_events") or [])
            else:
                # Downtime gap: keep full 48h history, re-seed .parts baseline to avoid fake RPM spike.
                _STATE["part_files"] = {}
                _STATE["parts_seeded"] = False
                _STATE["parts_seeded_at"] = 0.0
                _STATE["part_events"] = collections.deque()
            _STATE["gateway_prev"] = {k: tuple(v) for k, v in (payload_data.get("gateway_prev") or {}).items()}
            _STATE["cluster"] = payload_data.get("cluster") or {}
            _STATE["cluster_stats"] = payload_data.get("cluster_stats") or {}
            _STATE["cluster_files"] = payload_data.get("cluster_files") or {}
            _STATE["cluster_output_sig"] = payload_data.get("cluster_output_sig") or ""
            _STATE["cluster_updated_at"] = payload_data.get("cluster_updated_at") or 0
            _STATE["input_updated_at"] = payload_data.get("input_updated") or payload_data.get("saved_at")
            _rebuild_input_locked()
            _rebuild_output_locked()
            _trim_history_locked()
        return True
    except (OSError, ValueError, TypeError):
        return False


def _save_stats() -> None:
    if not _CACHE_FILE:
        return
    try:
        with _LOCK:
            data = {
                "version": 6,
                "input_files": _STATE["input_files"],
                "output_files": _STATE["output_files"],
                "output_key_stats": _STATE["output_key_stats"],
                "keys_sig": _STATE["keys_sig"],
                "history_metric": "traces",
                "history": list(_STATE["history"]),
                "rpm_history": list(_STATE["rpm_history"]),
                "queue_history": list(_STATE["queue_history"]),
                "part_files": _STATE["part_files"],
                "parts_seeded": _STATE["parts_seeded"],
                "parts_seeded_at": _STATE["parts_seeded_at"],
                "part_events": list(_STATE["part_events"]),
                "gateway_prev": {k: list(v) for k, v in _STATE["gateway_prev"].items()},
                "cluster": _STATE["cluster"],
                "cluster_stats": _STATE["cluster_stats"],
                "cluster_files": _STATE["cluster_files"],
                "cluster_output_sig": _STATE["cluster_output_sig"],
                "cluster_updated_at": _STATE["cluster_updated_at"],
                "input_updated": _STATE["input_updated_at"],
                "saved_at": time.time(),
            }
        _CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        tmp = _CACHE_FILE.with_suffix(".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(_CACHE_FILE)
        _mirror_stats(text)
    except OSError:
        pass


def _window_rate(history: list[dict], key: str, limit: int = 300):
    if len(history) < 2:
        return None, None
    last = history[-1]
    if time.time() - last["t"] > 120:
        return None, None
    base = None
    for point in reversed(history):
        if point["t"] <= last["t"] - limit:
            base = point
            break
    if base is None:
        base = history[0]
    span = last["t"] - base["t"]
    if span < 30:
        return None, None
    return max(0.0, (last[key] - base[key]) / span * 60.0), span


def _parts_rates(events: list[dict], seeded_at: float, now: float, window_s: int,
                 rpm_limit: int | None = None) -> tuple[float | None, float | None, float | None, int | None]:
    if not seeded_at or now - seeded_at < 15:
        return None, None, None, None
    cutoff = max(seeded_at, now - window_s)
    span = now - cutoff
    if span < 15:
        return None, None, None, None
    a_sum = c_sum = r_sum = 0
    for ev in events:
        if cutoff < ev["t"] <= now:
            a_sum += int(ev.get("a", 0))
            c_sum += int(ev.get("c", 0))
            r_sum += int(ev.get("r", 0))
    pa = round(max(0.0, a_sum / span * 60.0), 1)
    pc = round(max(0.0, c_sum / span * 60.0), 1)
    rpm = max(0.0, r_sum / span * 60.0)
    return pa, pc, round(rpm, 1), int(round(span))


def _ensure_cluster_dist_local(cfg: dict, cluster_files: dict[str, dict], output_sig: str) -> None:
    if not cluster_files:
        return
    now = time.time()
    with _LOCK:
        changed = (cluster_files != _STATE["cluster_files"] or not _STATE["cluster_stats"])
        stale = output_sig != _STATE["cluster_output_sig"]
        need = changed or (stale and now - float(_STATE["cluster_updated_at"] or 0) >= 60)
    if not need:
        return
    dist = _compute_local_cluster_dist(cfg)
    with _LOCK:
        _STATE["cluster_stats"] = dist
        _STATE["cluster_files"] = cluster_files
        _STATE["cluster_output_sig"] = output_sig
        _STATE["cluster_updated_at"] = time.time()


def collect_outputs() -> None:
    cfg = _CONFIG
    mode = _STATE["mode"]
    if mode == "disabled":
        return
    try:
        if mode == "local":
            meta = _collect_local_output_files(cfg)
            clusters, cluster_files = _collect_local_cluster_meta(cfg)
            gateways, control, rpm_limit_info = collect_gateway_local(cfg)
            queue, locks = _collect_local_queue(cfg)
            sig = _keys_signature(cfg)
            with _LOCK:
                old_sig = _STATE["keys_sig"]
                old_ks = _STATE["output_key_stats"]
                old_files = dict(_STATE["output_files"])
                old_part_files = dict(_STATE["part_files"])
                parts_seeded = _STATE["parts_seeded"]
            key_stats = _compute_local_key_stats(cfg) if (sig != old_sig or not old_ks) else old_ks
            changed = []
            for path, rec in meta.items():
                prev = old_files.get(path)
                size = int(rec["size"])
                if prev is None or int(prev.get("size", 0)) != size:
                    offset = int(prev.get("offset", 0)) if prev and size > int(prev.get("offset", 0)) else 0
                    changed.append((path, offset, rec["kind"], size))
            counts = _count_local_output_files(changed) if changed else {}
            new_files = _update_output_cache(old_files, meta, counts)
            output_sig = "|".join(f"{p}:{r['size']}" for p, r in sorted(new_files.items()) if r.get("kind") == "attr")
            _ensure_cluster_dist_local(cfg, cluster_files, output_sig)
            new_part_files, parts_delta = _scan_parts_local(cfg, old_part_files, parts_seeded)
        else:
            # Explicit SSH fallback for local laptop development
            from pathlib import PurePosixPath  # noqa: F401
            gw_out = json.loads(_ssh_run(cfg, _ssh_gateway_script(cfg), timeout=20).strip().splitlines()[-1])
            gateways = gw_out.get("gateways") or {}
            control = gw_out.get("control") or {}
            rpm_limit_info = gw_out.get("rpm_limit_info") or {}
            parts_raw = json.loads(_ssh_run(cfg, _ssh_parts_script(cfg, _STATE["part_files"], _STATE["parts_seeded"]), timeout=30).strip().splitlines()[-1])
            new_part_files = parts_raw.get("files") or {}
            parts_delta = parts_raw.get("delta") or {"a": 0, "c": 0, "r": 0, "active_writers": 0, "newest_age_s": None}
            # Minimal output/queue/key stats over SSH reusing server_monitor layout
            queue_script = f"python3 - <<'PY'\nimport collections, glob, json, os\ncr={repr(cfg['chunk_root'])}; qr={repr(cfg['output_root'] + '/.orchestrator/queue')}\nms=collections.defaultdict(lambda:{{'total':0,'done':0,'running':0,'retry':0}})\ndt=[]\nfor p in glob.glob(cr+'/*/*/*.jsonl'):\n rel=os.path.relpath(p,cr).split(os.sep)\n if len(rel)>=3: ms[rel[0]]['total']+=1\nfor p in glob.glob(qr+'/*.state'):\n k=os.path.basename(p)[:-6]\n if '.c' not in k: continue\n m=k.split('__',1)[0]\n if m not in ms: continue\n ls=open(p).read().splitlines(); s=ls[1] if len(ls)>1 else ''\n if s=='0': ms[m]['done']+=1; dt.append(os.stat(p).st_mtime)\n elif s=='running': ms[m]['running']+=1\n else: ms[m]['retry']+=1\nrows=[];t=d=r=rt=0\nfor m in sorted(ms):\n rc=ms[m]; rc['pending']=max(0,rc['total']-rc['done']-rc['running']-rc['retry']); t+=rc['total']; d+=rc['done']; r+=rc['running']; rt+=rc['retry']; rows.append({{'name':m,**rc}})\nprint(json.dumps({{'total':t,'done':d,'running':r,'retry':rt,'pending':max(0,t-d-r-rt),'done_since':min(dt) if dt else None,'done_last':max(dt) if dt else None,'models':rows}}))\nPY"
            queue = json.loads(_ssh_run(cfg, queue_script, timeout=30).strip().splitlines()[-1])
            locks = []
            meta, clusters, cluster_files = {}, {}, {}
            sig = _STATE["keys_sig"]
            key_stats = _STATE["output_key_stats"]
            new_files = _STATE["output_files"]

        now = time.time()
        with _LOCK:
            if new_files or not _STATE["output_files"]:
                _STATE["output_files"] = new_files
            if queue is not None:
                queue["updated_at"] = now
                _STATE["queue"] = queue
                qh = _STATE["queue_history"]
                qh.append({"t": now, "done": int(queue.get("done") or 0)})
                q_cutoff = now - float(_CONFIG["history_seconds"])
                while qh and qh[0]["t"] < q_cutoff:
                    qh.popleft()
            _STATE["locks"] = locks
            if key_stats:
                _STATE["output_key_stats"] = key_stats
                _STATE["keys_sig"] = sig
            if clusters:
                _STATE["cluster"] = clusters
            _rebuild_output_locked()
            _STATE["control"] = control
            _STATE["rpm_limit_info"] = rpm_limit_info
            prevs = _STATE["gateway_prev"]
            for name, gw in gateways.items():
                old_prev = prevs.get(name)
                gw["tps"] = None
                if gw.get("metrics") and gw.get("code") == 200 and old_prev:
                    dt = now - old_prev[0]
                    if 0 < dt <= 120 and gw.get("gen", 0) >= old_prev[1]:
                        gw["tps"] = round((gw["gen"] - old_prev[1]) / dt, 1)
                if gw.get("metrics") and gw.get("code") == 200 and gw.get("gen", 0) > 0:
                    prevs[name] = (now, gw["gen"])
                else:
                    prevs.pop(name, None)
            _STATE["gateways"] = gateways

            _STATE["part_files"] = new_part_files
            was_seeded = _STATE["parts_seeded"]
            _STATE["parts_seeded"] = True
            if not was_seeded or not _STATE["parts_seeded_at"]:
                _STATE["parts_seeded_at"] = now
            else:
                _STATE["part_events"].append({
                    "t": now,
                    "a": int(parts_delta.get("a") or 0),
                    "c": int(parts_delta.get("c") or 0),
                    "r": int(parts_delta.get("r") or 0),
                })
            _STATE["active_writers"] = int(parts_delta.get("active_writers") or 0)
            _STATE["newest_part_age_s"] = parts_delta.get("newest_age_s")

            active_gws = [g for g in gateways.values() if g.get("ok")] or list(gateways.values())
            rpm_limits = [g["rpm_limit"] for g in active_gws if isinstance(g.get("rpm_limit"), int) and g["rpm_limit"] > 0]
            cap_rpm = sum(rpm_limits) if rpm_limits else (rpm_limit_info.get("rpm") if isinstance(rpm_limit_info.get("rpm"), int) else None)
            pa, pc, live_rpm, _ = _parts_rates(
                list(_STATE["part_events"]), _STATE["parts_seeded_at"], now, int(cfg["rpm_window_seconds"]), cap_rpm,
            )
            if live_rpm is not None:
                _STATE["rpm_history"].append({"t": now, "rpm": live_rpm, "pa": pa or 0.0, "pc": pc or 0.0})

            attr = sum(int(v.get("attr", 0)) for v in _STATE["models"].values())
            compact = sum(int(v.get("compact", 0)) for v in _STATE["models"].values())
            evaluated = sum(
                int(v.get("attr_rows", 0))
                for k, v in (_STATE["output_key_stats"] or {}).items()
                if k != "__total" and isinstance(v, dict)
            )
            _STATE["history"].append({"t": now, "a": attr, "c": compact, "k": evaluated})
            _trim_history_locked()
            _STATE["ok"] = True
            _STATE["error"] = ""
            _STATE["updated_at"] = now
            _STATE["last_success"] = now
        _save_stats()
    except Exception as exc:  # noqa: BLE001 - keep last good stats
        with _LOCK:
            _STATE["ok"] = False
            _STATE["error"] = str(exc)[:240]


def refresh_inputs() -> None:
    cfg = _CONFIG
    if _STATE["mode"] != "local":
        return
    try:
        meta = _collect_local_input_meta(cfg)
        if not meta:
            raise RuntimeError("没有读到 daily 输入")
        sig = _keys_signature(cfg)
        eval_ids = _load_eval_ids(cfg, sig)
        with _LOCK:
            files = dict(_STATE["input_files"])
            ids = dict(_STATE["input_ids"])
        changed = []
        for path, rec in meta.items():
            prev = files.get(path)
            size = int(rec["size"])
            mtime_ns = int(rec.get("mtime_ns") or 0)
            ctime_ns = int(rec.get("ctime_ns") or 0)
            if path not in ids and prev:
                loaded = _read_input_ids(rec)
                if loaded is not None:
                    ids[path] = loaded
            same_basic = bool(
                prev
                and int(prev.get("size", 0)) == size
                and int(prev.get("mtime_ns", 0)) == mtime_ns
            )
            if same_basic and int(prev.get("ctime_ns") or 0) == ctime_ns:
                continue
            if same_basic and not prev.get("ctime_ns") and prev.get("head") and path in ids:
                # 旧缓存没有 ctime：当前计数已是新扫描器产出，补上时间戳即可，不必重扫 61 GB。
                files[path] = {**prev, "ctime_ns": ctime_ns}
                continue
            needs = (
                prev is None
                or int(prev.get("size", 0)) != size
                or int(prev.get("mtime_ns", 0)) != mtime_ns
                or int(prev.get("ctime_ns") or 0) != ctime_ns
                or path not in ids
            )
            if not needs:
                continue
            offset = 0
            if prev and path in ids:
                prev_offset = int(prev.get("offset", 0))
                # 只有「前缀没变、只是变长」才算追加；回填重写（含同大小重写）必须整读。
                if (
                    0 < prev_offset < size
                    and prev.get("head")
                    and _head_md5(path, int(prev.get("head_limit") or 0)) == prev.get("head")
                ):
                    offset = prev_offset
            changed.append((path, offset))
        # Newest first, and publish after every file: a cold start (cache lost with /opt)
        # has to re-read 61 GB, and waiting for the whole batch left the page at all zeros
        # for half an hour.
        changed.sort(key=lambda item: meta[item[0]]["date"], reverse=True)
        for path, offset in changed:
            counts = _count_local_input_files([(path, offset)])
            for got in counts.values():
                got["offset"] = offset
            with _LOCK:
                files, ids_out = _update_input_cache(files, meta, counts, ids)
                ids.update(ids_out)
                _STATE["input_files"] = files
                _STATE["input_ids"] = ids
                rec = files.get(path)
                if rec is not None:
                    _write_input_ids(rec, ids.get(path, []))
                _apply_eval_ids_locked(ids, eval_ids)
                _rebuild_input_locked()
                _STATE["input_error"] = ""
                _STATE["input_updated_at"] = time.time()
            _save_stats()
        with _LOCK:
            _STATE["input_files"] = files
            _apply_eval_ids_locked(ids, eval_ids)
            _rebuild_input_locked()
            _STATE["input_error"] = ""
            _STATE["input_updated_at"] = time.time()
        _save_stats()
    except Exception as exc:  # noqa: BLE001
        with _LOCK:
            _STATE["input_error"] = str(exc)[:240]


def _output_loop() -> None:
    interval = max(5.0, float(_CONFIG["refresh_seconds"]))
    while True:
        started = time.time()
        collect_outputs()
        time.sleep(max(5.0, interval - (time.time() - started)))


def _input_loop() -> None:
    interval = max(15.0, float(_CONFIG["input_refresh_seconds"]))
    while True:
        started = time.time()
        refresh_inputs()
        time.sleep(max(15.0, interval - (time.time() - started)))


_PG_CACHE_LOCK = threading.Lock()
_PG_CACHE: dict = {"ts": 0.0, "payload": None}
# Initial bulk PG migration completed before 2026-11-27T03:30:00Z; live cluster
# timestamps after this cutoff reflect real-time incremental clustering throughput.
_PG_LIVE_CUTOFF_ISO = "2026-11-27T03:30:00Z"


def _dt_to_epoch(val) -> float | None:
    if val is None:
        return None
    if hasattr(val, "timestamp"):
        return float(val.timestamp())
    return None


def _pg_gateway_snapshot(cfg: dict) -> tuple[dict, dict, dict]:
    """Probe configured local gateways safely without blocking or failing PG speed telemetry."""
    try:
        return collect_gateway_local(cfg)
    except Exception:  # noqa: BLE001
        return {}, {}, {}


def _pg_payload() -> dict:
    """Serve live evaluation, clustering & gateway RPM telemetry directly from PostgreSQL 16."""
    now = time.time()
    ttl = max(5.0, float(_CONFIG.get("refresh_seconds", 15)))
    with _PG_CACHE_LOCK:
        cached = _PG_CACHE.get("payload")
        if cached is not None and (now - float(_PG_CACHE.get("ts") or 0.0)) < ttl:
            return cached

    # Probe local gateway health & /key/info concurrently with PG queries so it adds zero latency.
    gw_box: dict = {"res": ({}, {}, {})}
    gw_cfg = dict(_CONFIG)

    def _run_gw() -> None:
        gw_box["res"] = _pg_gateway_snapshot(gw_cfg)

    gw_thread = threading.Thread(target=_run_gw, name="speed-pg-gw", daemon=True)
    gw_thread.start()

    hr_bucket_rows: list[dict] = []
    try:
        import pg_backend

        _, connect_direct, _, _ = pg_backend._ensure_pg()
        cfg = pg_backend._load_pg_config()
        with connect_direct(cfg, app_name="dashboard_speed") as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        i.model,
                        i.biz_day,
                        COUNT(*)::BIGINT AS input_traces,
                        COUNT(DISTINCT NULLIF(i.session_id, ''))::BIGINT AS input_sessions,
                        COUNT(*) FILTER (WHERE i.eval_status = 'evaluated' AND o.output_id IS NOT NULL)::BIGINT AS attr_traces,
                        COUNT(DISTINCT CASE WHEN i.eval_status = 'evaluated' AND o.output_id IS NOT NULL THEN NULLIF(i.session_id, '') END)::BIGINT AS attr_sessions,
                        COUNT(*) FILTER (WHERE i.eval_status = 'evaluated' AND o.compact_file_id IS NOT NULL)::BIGINT AS compact_cnt,
                        COALESCE(SUM(o.problem_count) FILTER (WHERE i.eval_status = 'evaluated'), 0)::BIGINT AS items_cnt,
                        COUNT(*) FILTER (
                            WHERE i.eval_status = 'pending'
                               OR (i.eval_status IN ('claimed', 'retrying') AND (i.lease_expires_at IS NULL OR i.lease_expires_at < now()))
                        )::BIGINT AS pending_cnt,
                        COUNT(*) FILTER (
                            WHERE i.eval_status = 'claimed'
                              AND i.claimed_by IS NOT NULL
                              AND i.claimed_by <> ''
                              AND i.lease_expires_at >= now()
                        )::BIGINT AS claimed_cnt,
                        COUNT(*) FILTER (
                            WHERE (i.eval_status = 'retrying' AND i.lease_expires_at >= now())
                               OR (i.eval_status = 'claimed' AND (i.claimed_by IS NULL OR i.claimed_by = '') AND i.lease_expires_at >= now())
                        )::BIGINT AS retrying_cnt,
                        COUNT(*) FILTER (WHERE i.eval_status IN ('pending', 'claimed', 'retrying') AND o.output_id IS NULL)::BIGINT AS pending_new_cnt,
                        COUNT(*) FILTER (WHERE i.eval_status IN ('pending', 'claimed', 'retrying') AND o.output_id IS NOT NULL)::BIGINT AS pending_reeval_cnt,
                        COUNT(*) FILTER (WHERE i.eval_status = 'failed')::BIGINT AS failed_cnt,
                        COUNT(*) FILTER (WHERE i.eval_status = 'skipped')::BIGINT AS skipped_cnt
                    FROM public.eval_inputs i
                    LEFT JOIN public.eval_outputs o
                        ON o.input_id = i.input_id AND o.is_latest = TRUE
                    WHERE NOT i.is_deleted
                    GROUP BY i.model, i.biz_day
                    ORDER BY i.model, i.biz_day DESC
                    """
                )
                day_rows = cur.fetchall()

                cur.execute(
                    """
                    SELECT
                        i.model,
                        COUNT(DISTINCT NULLIF(i.session_id, ''))::BIGINT AS input_sessions,
                        COUNT(DISTINCT CASE WHEN i.eval_status = 'evaluated' AND o.output_id IS NOT NULL THEN NULLIF(i.session_id, '') END)::BIGINT AS attr_sessions
                    FROM public.eval_inputs i
                    LEFT JOIN public.eval_outputs o
                        ON o.input_id = i.input_id AND o.is_latest = TRUE
                    WHERE NOT i.is_deleted
                    GROUP BY i.model
                    """
                )
                sess_by_model = {
                    str(r["model"]): (int(r["input_sessions"] or 0), int(r["attr_sessions"] or 0))
                    for r in cur.fetchall()
                }

                cur.execute(
                    """
                    SELECT
                        COUNT(DISTINCT NULLIF(i.session_id, ''))::BIGINT AS input_sessions,
                        COUNT(*)::BIGINT AS input_traces,
                        COUNT(DISTINCT CASE WHEN i.eval_status = 'evaluated' AND o.output_id IS NOT NULL THEN NULLIF(i.session_id, '') END)::BIGINT AS attr_sessions,
                        COUNT(*) FILTER (WHERE i.eval_status = 'evaluated' AND o.output_id IS NOT NULL)::BIGINT AS attr_traces,
                        COALESCE(SUM(o.problem_count) FILTER (WHERE i.eval_status = 'evaluated'), 0)::BIGINT AS attr_items
                    FROM public.eval_inputs i
                    LEFT JOIN public.users u ON u.user_id = i.user_id
                    LEFT JOIN public.eval_outputs o
                        ON o.input_id = i.input_id AND o.is_latest = TRUE
                    WHERE NOT i.is_deleted
                      AND (COALESCE(u.is_lost, FALSE) = TRUE OR i.source = 'feedback')
                    """
                )
                lost_row = cur.fetchone() or {}

                # Fast partial-index scan (idx_eval_problems_unclustered) for pending cluster traces & problems
                cur.execute(
                    """
                    SELECT
                        p.model,
                        p.biz_day,
                        COUNT(DISTINCT p.output_id)::BIGINT AS pending_traces,
                        COUNT(*)::BIGINT AS pending_problems
                    FROM public.eval_problems p
                    JOIN public.eval_outputs o ON o.output_id = p.output_id AND o.is_latest = TRUE
                    JOIN public.eval_inputs i ON i.input_id = o.input_id AND NOT i.is_deleted AND i.eval_status = 'evaluated'
                    WHERE p.cluster_code IS NULL
                    GROUP BY p.model, p.biz_day
                    """
                )
                uncl_rows = cur.fetchall()

                # 48h minute-bucket evaluation throughput + problem volume for RPM calculation
                cur.execute(
                    """
                    SELECT
                        FLOOR(EXTRACT(EPOCH FROM date_trunc('minute', evaluated_at)))::BIGINT AS b_s,
                        COUNT(*)::BIGINT AS attr_cnt,
                        COUNT(*) FILTER (WHERE compact_file_id IS NOT NULL)::BIGINT AS comp_cnt,
                        COALESCE(SUM(GREATEST(1, problem_count)), 0)::BIGINT AS probs_g1
                    FROM public.eval_outputs
                    WHERE is_latest = TRUE
                      AND evaluated_at IS NOT NULL
                      AND evaluated_at >= now() - interval '48 hours'
                    GROUP BY 1
                    ORDER BY 1 ASC
                    """
                )
                eval_bucket_rows = cur.fetchall()

                cur.execute(
                    """
                    SELECT MAX(evaluated_at) AS max_eval
                    FROM public.eval_outputs
                    WHERE is_latest = TRUE AND evaluated_at IS NOT NULL
                    """
                )
                max_eval_row = cur.fetchone() or {}

                # 48h minute-bucket live clustering throughput (post-migration cutoff avoids ETL spike)
                cur.execute(
                    """
                    SELECT
                        FLOOR(EXTRACT(EPOCH FROM date_trunc('minute', p.clustered_at)))::BIGINT AS b_s,
                        COUNT(DISTINCT p.output_id)::BIGINT AS cl_traces,
                        COUNT(*)::BIGINT AS cl_probs
                    FROM public.eval_problems p
                    JOIN public.eval_outputs o ON o.output_id = p.output_id AND o.is_latest = TRUE
                    WHERE p.clustered_at IS NOT NULL
                      AND p.clustered_at >= GREATEST(now() - interval '48 hours', %s::timestamptz)
                    GROUP BY 1
                    ORDER BY 1 ASC
                    """,
                    (_PG_LIVE_CUTOFF_ISO,),
                )
                cl_bucket_rows = cur.fetchall()

                cur.execute(
                    """
                    SELECT MAX(clustered_at) AS max_cl
                    FROM public.eval_problems
                    WHERE clustered_at IS NOT NULL
                    """
                )
                max_cl_row = cur.fetchone() or {}

                # 48h minute-bucket human-read translations sharing the gateway key
                try:
                    cur.execute(
                        """
                        SELECT
                            FLOOR(EXTRACT(EPOCH FROM date_trunc('minute', translated_at)))::BIGINT AS b_s,
                            COUNT(*) FILTER (WHERE target_kind = 'attribution')::BIGINT AS hr_attr,
                            COUNT(*) FILTER (WHERE target_kind = 'compact')::BIGINT AS hr_comp
                        FROM public.human_read_overlays
                        WHERE translated_at IS NOT NULL
                          AND translated_at >= now() - interval '48 hours'
                        GROUP BY 1
                        ORDER BY 1 ASC
                        """
                    )
                    hr_bucket_rows = cur.fetchall()
                except Exception:  # noqa: BLE001
                    hr_bucket_rows = []

                # Active PG Step 2 leases / workers (uses idx_eval_inputs_claim)
                cur.execute(
                    """
                    SELECT
                        model,
                        claimed_by AS worker,
                        COUNT(*)::BIGINT AS claimed_cnt,
                        COUNT(*) FILTER (WHERE lease_expires_at IS NOT NULL AND lease_expires_at <= now())::BIGINT AS expired_cnt,
                        MAX(updated_at) AS last_upd
                    FROM public.eval_inputs
                    WHERE NOT is_deleted
                      AND eval_status = 'claimed'
                      AND claimed_by IS NOT NULL
                      AND claimed_by <> ''
                    GROUP BY 1, 2
                    ORDER BY claimed_cnt DESC, worker ASC
                    """
                )
                worker_rows = cur.fetchall()

                ie_badge = {"available": True, "running": 0, "queued": 0, "active": 0}
                try:
                    cur.execute(
                        """
                        SELECT
                            COUNT(*) FILTER (
                                WHERE status IN ('preparing_bench','dispatching','waiting_inference','evaluating','finalizing','cancelling')
                            )::BIGINT AS running_cnt,
                            COUNT(*) FILTER (WHERE status = 'queued')::BIGINT AS queued_cnt
                        FROM public.ab_rounds
                        WHERE status IN ('queued','preparing_bench','dispatching','waiting_inference','evaluating','finalizing','cancelling')
                        """
                    )
                    ie_row = cur.fetchone() or {}
                    ie_r = int(ie_row.get("running_cnt") or 0)
                    ie_q = int(ie_row.get("queued_cnt") or 0)
                    ie_badge = {"available": True, "running": ie_r, "queued": ie_q, "active": ie_r + ie_q}
                except Exception:  # noqa: BLE001
                    ie_badge = {"available": True, "running": 0, "queued": 0, "active": 0}
    except Exception as exc:  # noqa: BLE001
        return {
            "available": True,
            "mode": "pg",
            "ok": False,
            "error": str(exc)[:240],
            "input_error": "",
            "updated_at": _to_iso(now),
            "models": [],
        }

    gw_thread.join(timeout=4.0)
    gateway_rows, control, rpm_limit_info = gw_box["res"]

    cluster_pending_map: dict[str, int] = collections.defaultdict(int)
    day_uncl_map: dict[tuple[str, str], int] = {}
    unclustered_probs_total = 0
    for r in uncl_rows:
        m_name = str(r["model"])
        bd = r["biz_day"]
        day_str = bd.isoformat() if hasattr(bd, "isoformat") else str(bd)
        pt = int(r["pending_traces"] or 0)
        pp = int(r["pending_problems"] or 0)
        cluster_pending_map[m_name] += pt
        day_uncl_map[(m_name, day_str)] = pt
        unclustered_probs_total += pp

    by_model: dict[str, list[dict]] = collections.defaultdict(list)
    total_pending = total_claimed = total_retrying = total_failed = total_skipped = 0
    new_remaining_traces = reeval_remaining_traces = 0
    for row in day_rows:
        by_model[str(row["model"])].append(row)
        total_pending += int(row.get("pending_cnt") or 0)
        total_claimed += int(row.get("claimed_cnt") or 0)
        total_retrying += int(row.get("retrying_cnt") or 0)
        total_failed += int(row.get("failed_cnt") or 0)
        total_skipped += int(row.get("skipped_cnt") or 0)

    models = []
    for name in sorted(by_model):
        dates = []
        inp_tr_sum = attr_tr_sum = compact_sum = items_sum = rem_sum = 0
        new_rem_sum = reeval_rem_sum = failed_sum = skipped_sum = 0
        for row in by_model[name]:
            bd = row["biz_day"]
            day_str = bd.isoformat() if hasattr(bd, "isoformat") else str(bd)
            itr = int(row["input_traces"] or 0)
            isess = int(row["input_sessions"] or 0)
            atr = int(row["attr_traces"] or 0)
            asess = int(row["attr_sessions"] or 0)
            cv = int(row["compact_cnt"] or 0)
            items_sum += int(row["items_cnt"] or 0)
            if "pending_new_cnt" in row or "pending_reeval_cnt" in row:
                d_new = int(row.get("pending_new_cnt") or 0)
                d_reeval = int(row.get("pending_reeval_cnt") or 0)
                rem = d_new + d_reeval
            elif any(k in row for k in ("pending_cnt", "claimed_cnt", "retrying_cnt")):
                rem = int(row.get("pending_cnt") or 0) + int(row.get("claimed_cnt") or 0) + int(row.get("retrying_cnt") or 0)
                d_new = rem
                d_reeval = 0
            else:
                rem = max(0, itr - atr)
                d_new = rem
                d_reeval = 0
            failed_sum += int(row.get("failed_cnt") or 0)
            skipped_sum += int(row.get("skipped_cnt") or 0)
            day_uncl = min(atr, day_uncl_map.get((name, day_str), 0))
            inp_tr_sum += itr
            attr_tr_sum += atr
            compact_sum += cv
            rem_sum += rem
            new_rem_sum += d_new
            reeval_rem_sum += d_reeval
            dates.append({
                "date": day_str,
                "input": itr,
                "input_sessions": isess,
                "input_traces": itr,
                "attr": atr,
                "attr_sessions": asess,
                "attr_traces": atr,
                "clustered": max(0, atr - day_uncl),
                "compact": cv,
                "remaining": rem,
                "remaining_sessions": max(0, isess - asess),
                "remaining_traces": rem,
                "new_remaining": d_new,
                "reeval_remaining": d_reeval,
            })
        ms_in, ms_out = sess_by_model.get(name, (0, 0))
        new_remaining_traces += new_rem_sum
        reeval_remaining_traces += reeval_rem_sum
        models.append({
            "name": name,
            "input": inp_tr_sum,
            "input_sessions": ms_in,
            "input_traces": inp_tr_sum,
            "attr": attr_tr_sum,
            "attr_sessions": ms_out,
            "attr_traces": attr_tr_sum,
            "output_traces": attr_tr_sum,
            "compact": compact_sum,
            "items": items_sum,
            "remaining": rem_sum,
            "new_remaining": new_rem_sum,
            "reeval_remaining": reeval_rem_sum,
            "failed": failed_sum,
            "skipped": skipped_sum,
            "dates": dates,
        })

    attr_total = sum(m["attr"] for m in models)
    compact_total = sum(m["compact"] for m in models)
    input_sessions = sum(m["input_sessions"] for m in models)
    input_traces = sum(m["input_traces"] for m in models)
    attr_sessions = sum(m["attr_sessions"] for m in models)
    attr_traces = sum(m["attr_traces"] for m in models)
    remaining_sessions = max(0, input_sessions - attr_sessions)
    remaining_traces = sum(m["remaining"] for m in models)

    cluster_models = []
    for m in models:
        landed = int(m["output_traces"])
        pending = min(cluster_pending_map.get(m["name"], 0), landed)
        cluster_models.append({
            "name": m["name"],
            "traces": landed - pending,
            "output_traces": landed,
            "pending": pending,
        })
    cluster_traces_total = sum(cm["traces"] for cm in cluster_models)
    cluster_pending_total = sum(cm["pending"] for cm in cluster_models)

    # Merge 48h minute buckets for eval, cluster & gateway RPM charts + rolling window KPIs
    buckets: dict[int, list[int]] = {}
    rpm_buckets: dict[int, list[float]] = {}
    for r in eval_bucket_rows:
        ts = int(r["b_s"])
        ea = int(r["attr_cnt"] or 0)
        ec = int(r["comp_cnt"] or 0)
        pg1 = int(r.get("probs_g1") or ea)
        buckets[ts] = [ea, ec, 0, 0]
        # Same LLM request accounting as harness .parts scanner:
        # attribution = 1 + max(1, problems) * 3, compact = ~13 calls/trace.
        eval_reqs = float(ea + pg1 * 3 + ec * 13)
        rpm_buckets[ts] = [eval_reqs, float(ea), float(ec)]
    for r in cl_bucket_rows:
        ts = int(r["b_s"])
        rec = buckets.get(ts)
        if rec is None:
            buckets[ts] = [0, 0, int(r["cl_traces"] or 0), int(r["cl_probs"] or 0)]
        else:
            rec[2] = int(r["cl_traces"] or 0)
            rec[3] = int(r["cl_probs"] or 0)
    for r in hr_bucket_rows:
        ts = int(r["b_s"])
        hr_reqs = float(int(r.get("hr_attr") or 0) * 2 + int(r.get("hr_comp") or 0))
        if hr_reqs <= 0:
            continue
        rrec = rpm_buckets.get(ts)
        if rrec is None:
            rpm_buckets[ts] = [hr_reqs, 0.0, 0.0]
        else:
            rrec[0] += hr_reqs

    series = [[ts, v[0], v[1], v[2], v[3]] for ts, v in sorted(buckets.items())]
    pg_rpm_history = [[ts, round(v[0], 1), round(v[1], 1), round(v[2], 1)] for ts, v in sorted(rpm_buckets.items())]

    # Align the rolling 5-minute window to the start of the earliest included minute bucket
    # so rates stay smooth across :00 minute rollovers (span is always 4.0..5.0 min).
    win_start_ts = (int(now) // 60 - 4) * 60
    win_min = max(1.0, (now - win_start_ts) / 60.0)
    cut_1h = now - 3600.0
    cut_24h = now - 86400.0
    ev_5m = cp_5m = cl_5m = clp_5m = 0
    ev_1h = cp_1h = cl_1h = 0
    ev_24h = cp_24h = cl_24h = clp_24h = 0
    for ts, ea, ec, ct, cp in series:
        if ts >= cut_24h:
            ev_24h += ea
            cp_24h += ec
            cl_24h += ct
            clp_24h += cp
            if ts >= cut_1h:
                ev_1h += ea
                cp_1h += ec
                cl_1h += ct
                if ts >= win_start_ts:
                    ev_5m += ea
                    cp_5m += ec
                    cl_5m += ct
                    clp_5m += cp

    reqs_5m = 0.0
    reqs_1h = 0.0
    for ts, req_cnt, _pa, _pc in pg_rpm_history:
        if ts >= cut_1h:
            reqs_1h += req_cnt
            if ts >= win_start_ts:
                reqs_5m += req_cnt

    eval_rate_5m = round(ev_5m / win_min, 2)
    comp_rate_5m = round(cp_5m / win_min, 2)
    cl_rate_5m = round(cl_5m / win_min, 2)
    cl_prob_rate_5m = round(clp_5m / win_min, 2)
    eval_rate_1h = round(ev_1h / 60.0, 2)
    comp_rate_1h = round(cp_1h / 60.0, 2)
    cl_rate_1h = round(cl_1h / 60.0, 2)
    realtime_rpm = round(reqs_5m / win_min, 1)
    rpm_1h = round(reqs_1h / 60.0, 1)
    rpm_window_s = int(round(win_min * 60.0))

    if remaining_traces == 0:
        eta = 0
    elif eval_rate_5m >= 0.05:
        eta = round(remaining_traces / eval_rate_5m, 1)
    elif eval_rate_1h >= 0.05:
        eta = round(remaining_traces / eval_rate_1h, 1)
    else:
        eta = None

    if cluster_pending_total == 0:
        cl_eta = 0
    elif cl_rate_5m >= 0.05:
        cl_eta = round(cluster_pending_total / cl_rate_5m, 1)
    elif cl_rate_1h >= 0.05:
        cl_eta = round(cluster_pending_total / cl_rate_1h, 1)
    else:
        cl_eta = None

    # Build backward-cumulative `history` from 48h buckets for legacy compatibility
    tot_48h_a = sum(s[1] for s in series)
    tot_48h_c = sum(s[2] for s in series)
    cur_a = max(0, attr_total - tot_48h_a)
    cur_c = max(0, compact_total - tot_48h_c)
    pg_history: list[list[int]] = []
    if series:
        pg_history.append([max(0, series[0][0] - 60), cur_a, cur_c])
        for ts, ea, ec, _ct, _cp in series:
            cur_a += ea
            cur_c += ec
            pg_history.append([ts, cur_a, cur_c])
        if now - series[-1][0] > 60:
            pg_history.append([round(now), attr_total, compact_total])
    else:
        pg_history = [[round(now), attr_total, compact_total]]

    last_eval_ts = _dt_to_epoch(max_eval_row.get("max_eval"))
    last_cl_ts = _dt_to_epoch(max_cl_row.get("max_cl"))

    active_workers = []
    locks = []
    expired_leases = 0
    active_worker_names: set[str] = set()
    for wr in worker_rows:
        w_name = str(wr["worker"])
        m_name = str(wr["model"])
        c_cnt = int(wr["claimed_cnt"] or 0)
        e_cnt = int(wr["expired_cnt"] or 0)
        upd_ts = _dt_to_epoch(wr.get("last_upd"))
        age_s = round(max(0.0, now - upd_ts), 1) if upd_ts else None
        expired_leases += e_cnt
        if c_cnt > e_cnt:
            active_worker_names.add(w_name)
        active_workers.append({
            "worker": w_name,
            "model": m_name,
            "claimed": c_cnt,
            "expired": e_cnt,
            "updated_at": _to_iso(upd_ts),
            "age_s": age_s,
        })
        locks.append({
            "owner": w_name,
            "model": m_name,
            "claimed": c_cnt,
            "heartbeat_age_s": age_s,
        })

    active_worker_cnt = len(active_worker_names)

    # Assemble live gateway RPM, ceiling, and utilization from probed gateways + runtime control.
    active_gw_rows = [g for g in gateway_rows.values() if g.get("ok")] or list(gateway_rows.values())
    rpm_limits = [g["rpm_limit"] for g in active_gw_rows if isinstance(g.get("rpm_limit"), int) and g["rpm_limit"] > 0]
    rt_rpm = rpm_limit_info.get("rpm") if isinstance(rpm_limit_info.get("rpm"), int) and rpm_limit_info.get("rpm") > 0 else None
    total_rpm_limit = sum(rpm_limits) if rpm_limits else rt_rpm
    rpm_sources = [g.get("rpm_source") for g in active_gw_rows
                   if isinstance(g.get("rpm_limit"), int) and g["rpm_limit"] > 0]
    total_rpm_source = "key" if rpm_sources and all(x == "key" for x in rpm_sources) else (
        "runtime" if total_rpm_limit else "none")
    rpm_util = round(realtime_rpm / total_rpm_limit, 4) if (realtime_rpm is not None and total_rpm_limit) else None

    ctrl_channels = control.get("channels") if isinstance(control.get("channels"), dict) else {}
    sorted_gws = sorted(gateway_rows.items())
    total_gw = len(sorted_gws)
    healthy_names = [name for name, row in sorted_gws if row.get("ok")]
    healthy_count = len(healthy_names)
    alloc_names = healthy_names if healthy_count > 0 else [name for name, _ in sorted_gws]
    alloc_set = set(alloc_names)
    all_have_own_limit = bool(alloc_names) and all(
        isinstance(gateway_rows[n].get("rpm_limit"), int) and gateway_rows[n]["rpm_limit"] > 0
        for n in alloc_names
    )
    alloc_weight_sum = sum(gateway_rows[n]["rpm_limit"] for n in alloc_names) if all_have_own_limit else len(alloc_names)
    eff_replicas = active_worker_cnt or (rpm_limit_info.get("replicas") if eval_rate_5m >= 0.05 else None)

    gateway_items = []
    for name, row in sorted_gws:
        ok = bool(row.get("ok"))
        ch_list = row.get("channels") or [name]
        permits = sum(int(ctrl_channels[c]) for c in ch_list if isinstance(ctrl_channels.get(c), int))
        if not permits and isinstance(control.get("modelRequests"), int):
            permits = int(control["modelRequests"])
        own_limit = row.get("rpm_limit") if (isinstance(row.get("rpm_limit"), int) and row.get("rpm_limit") > 0) else None
        item_rpm_limit = own_limit if own_limit is not None else (total_rpm_limit if len(alloc_names) == 1 and name in alloc_set else None)
        item_rpm = None
        if realtime_rpm is not None and total_gw > 0:
            if name not in alloc_set:
                item_rpm = 0.0
            elif alloc_weight_sum > 0:
                weight = own_limit if all_have_own_limit else 1
                item_rpm = round(realtime_rpm * (weight / alloc_weight_sum), 1)
        item_util = round(item_rpm / item_rpm_limit, 4) if (item_rpm is not None and item_rpm_limit) else None
        gateway_items.append({
            "name": name,
            "host": row.get("host") or name,
            "url": row.get("url") or f"http://{name}/v1",
            "channels": ch_list,
            "ok": ok,
            "healthy": bool(row.get("healthy")),
            "metrics": bool(row.get("metrics")),
            "code": row.get("code"),
            "latency_ms": row.get("latency_ms"),
            "models": row.get("models") or [],
            "workload": row.get("workload"),
            "rpm": item_rpm,
            "rpm_limit": item_rpm_limit,
            "rpm_utilization": item_util,
            "rpm_source": row.get("rpm_source") or ("none" if not item_rpm_limit else "runtime"),
            "rpm_window": row.get("rpm_window"),
            "tpm_limit": row.get("tpm_limit"),
            "permits": permits or None,
            "concurrency": control.get("concurrency"),
            "active_writers": active_worker_cnt,
            "active_replicas": eff_replicas,
            "last_active": row.get("last_active"),
            "active_ago_s": row.get("active_ago_s"),
            "cooldown": bool(row.get("cooldown")),
            "running": int(row.get("running", 0)),
            "waiting": int(row.get("waiting", 0)),
            "tps": row.get("tps"),
        })

    with _LOCK:
        _STATE["ok"] = True
        _STATE["error"] = ""
        _STATE["updated_at"] = now
        _STATE["last_success"] = now
        _STATE["input_updated_at"] = now

    iso = _to_iso(now)
    result = {
        "available": True,
        "mode": "pg",
        "ok": True,
        "error": "",
        "input_error": "",
        "updated_at": iso,
        "last_success": iso,
        "input_updated_at": iso,
        "total": input_traces,
        "attr": attr_total,
        "compact": compact_total,
        "input_sessions": input_sessions,
        "input_traces": input_traces,
        "attr_sessions": attr_sessions,
        "attr_traces": attr_traces,
        "remaining_sessions": remaining_sessions,
        "remaining_traces": remaining_traces,
        "remaining": remaining_traces,
        "new_remaining_traces": new_remaining_traces,
        "reeval_remaining_traces": reeval_remaining_traces,
        "retrying_traces": total_retrying,
        "failed_traces": total_failed,
        "skipped_traces": total_skipped,
        "progress": (attr_traces / input_traces) if input_traces else None,
        "session_progress": (attr_sessions / input_sessions) if input_sessions else None,
        "rates": {
            "attr": eval_rate_5m,
            "compact": comp_rate_5m,
            "cluster": cl_rate_5m,
            "cluster_problems": cl_prob_rate_5m,
            "attr_1h": eval_rate_1h,
            "compact_1h": comp_rate_1h,
            "cluster_1h": cl_rate_1h,
            "window_seconds": rpm_window_s,
            "parts_attr": None,
            "parts_compact": None,
            "parts_window_seconds": None,
            "realtime_rpm": realtime_rpm,
            "rpm_1h": rpm_1h,
            "rpm_window_seconds": rpm_window_s,
            "active_writers": active_worker_cnt,
            "newest_part_age_s": round(max(0.0, now - last_eval_ts), 1) if last_eval_ts else None,
        },
        "eta_minutes": eta,
        "queue": {
            "total": input_traces,
            "done": attr_traces,
            "pending": total_pending,
            "running": total_claimed,
            "retrying": total_retrying,
            "failed": total_failed,
            "skipped": total_skipped,
            "new_pending": new_remaining_traces,
            "reeval_pending": reeval_remaining_traces,
            "active_workers": active_worker_cnt,
            "locks": locks,
            "active_replicas": eff_replicas,
            "eta_minutes": eta,
            "updated_at": iso,
        },
        "models": models,
        "lost_user": {
            "input_sessions": int(lost_row.get("input_sessions") or 0),
            "input_traces": int(lost_row.get("input_traces") or 0),
            "attr_sessions": int(lost_row.get("attr_sessions") or 0),
            "attr_traces": int(lost_row.get("attr_traces") or 0),
            "attr_items": int(lost_row.get("attr_items") or 0),
        },
        "cluster": {
            "traces": cluster_traces_total,
            "pending": cluster_pending_total,
            "pending_problems": unclustered_probs_total,
            "rate_5m": cl_rate_5m,
            "rate_1h": cl_rate_1h,
            "eta_minutes": cl_eta,
            "models": cluster_models,
        },
        "pg_pipeline": {
            "now_epoch": round(now),
            "eval_rate_5m": eval_rate_5m,
            "eval_rate_1h": eval_rate_1h,
            "eval_24h": ev_24h,
            "compact_rate_5m": comp_rate_5m,
            "compact_rate_1h": comp_rate_1h,
            "compact_24h": cp_24h,
            "cluster_rate_5m": cl_rate_5m,
            "cluster_rate_1h": cl_rate_1h,
            "cluster_24h": cl_24h,
            "cluster_prob_rate_5m": cl_prob_rate_5m,
            "cluster_probs_24h": clp_24h,
            "cluster_pending_problems": unclustered_probs_total,
            "cluster_eta_minutes": cl_eta,
            "last_eval_at": _to_iso(last_eval_ts),
            "last_eval_ago_s": round(max(0.0, now - last_eval_ts), 1) if last_eval_ts else None,
            "last_cluster_at": _to_iso(last_cl_ts),
            "last_cluster_ago_s": round(max(0.0, now - last_cl_ts), 1) if last_cl_ts else None,
            "expired_leases": expired_leases,
            "active_workers": active_workers,
            "active_worker_count": active_worker_cnt,
            "new_remaining": new_remaining_traces,
            "reeval_remaining": reeval_remaining_traces,
            "retrying": total_retrying,
            "skipped": total_skipped,
            "series": series,
        },
        "gateways": {
            "count": total_gw,
            "healthy": healthy_count,
            "realtime_rpm": realtime_rpm,
            "rpm_1h": rpm_1h,
            "rpm_method": "pg_estimate",
            "rpm_window_seconds": rpm_window_s,
            "rpm_limit": total_rpm_limit,
            "rpm_source": total_rpm_source,
            "rpm_utilization": rpm_util,
            "parts_attr_rate": None,
            "parts_compact_rate": None,
            "active_writers": active_worker_cnt,
            "newest_part_age_s": round(max(0.0, now - last_eval_ts), 1) if last_eval_ts else None,
            "active_replicas": eff_replicas,
            "control": {
                "model_requests": control.get("modelRequests"),
                "concurrency": control.get("concurrency"),
                "task_concurrency": control.get("taskConcurrency"),
                "heavy_concurrency": control.get("heavyConcurrency"),
                "heavy_model_requests": control.get("heavyModelRequests"),
                "compact_backlog": control.get("compactBacklog"),
                "paused": bool(control.get("paused", False)),
                "auto_tune_at": rpm_limit_info.get("updated_at"),
                "rpm_limit": rt_rpm,
                "target_rpm": rpm_limit_info.get("target_rpm"),
                "daily_target_rpm": rpm_limit_info.get("daily_target_rpm"),
                "human_read_target_rpm": rpm_limit_info.get("human_read_target_rpm"),
                "rpm_source": "runtime" if rt_rpm else "none",
                "permits": rpm_limit_info.get("permits"),
            },
            "running": total_claimed,
            "waiting": total_pending,
            "output_tps": None,
            "items": gateway_items,
        },
        "history": pg_history,
        "rpm_history": pg_rpm_history,
        "internal_eval": ie_badge,
    }
    with _PG_CACHE_LOCK:
        _PG_CACHE["ts"] = now
        _PG_CACHE["payload"] = result
    return result


_IE_ACTIVE_STATUSES = (
    "queued",
    "preparing_bench",
    "dispatching",
    "waiting_inference",
    "evaluating",
    "finalizing",
    "cancelling",
)
_IE_RUNNING_STATUSES = frozenset({
    "preparing_bench",
    "dispatching",
    "waiting_inference",
    "evaluating",
    "finalizing",
    "cancelling",
})
_IE_TERMINAL_STATUSES = frozenset({"succeeded", "completed_with_errors", "failed", "cancelled"})
_IE_STAGE_ORDER = (
    ("queued", "排队"),
    ("preparing_bench", "抽题"),
    ("dispatching", "下发"),
    ("waiting_inference", "推理"),
    ("evaluating", "评测"),
    ("finalizing", "收尾"),
)
_IE_STEP_NUM = {
    "queued": 1,
    "preparing_bench": 2,
    "dispatching": 3,
    "waiting_inference": 4,
    "evaluating": 5,
    "finalizing": 6,
    "cancelling": 6,
    "succeeded": 6,
    "completed_with_errors": 6,
    "failed": 6,
    "cancelled": 6,
}
_IE_EVAL_TYPE_LABELS = {
    "rsi": "RSI迭代评测",
    "internal_eval": "训练中评测",
}
_PG_INTERNAL_CACHE_LOCK = threading.Lock()
_PG_INTERNAL_CACHE: dict = {"ts": 0.0, "payload": None}
_IE_LIMITS_CACHE: dict = {"ts": 0.0, "data": None}
_IE_INF_HIST: dict[str, collections.deque] = {}
_PG_AB_HAS_EVAL_TYPE: bool | None = None


def _load_internal_eval_limits(now: float) -> dict:
    """Read live concurrency/queue caps & allowed eval_types from local 5003 config or file."""
    with _PG_INTERNAL_CACHE_LOCK:
        cached = _IE_LIMITS_CACHE.get("data")
        if cached is not None and (now - float(_IE_LIMITS_CACHE.get("ts") or 0.0)) < 15.0:
            return dict(cached)

    limits = {
        "max_concurrent_runs": 3,
        "max_queued_runs": 20,
        "allowed_eval_types": ["rsi", "internal_eval"],
        "source": "default",
    }

    cfg_url = (os.environ.get("INTERNAL_EVAL_CONFIG_URL") or "http://127.0.0.1:5003/api/v1/internal-eval/config").strip()
    if cfg_url and cfg_url.lower() not in ("off", "none", "false", "0"):
        try:
            req = urllib.request.Request(cfg_url, headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=0.8) as resp:
                if resp.status == 200:
                    raw = json.loads(resp.read().decode("utf-8"))
                    data = raw.get("data") if isinstance(raw, dict) and isinstance(raw.get("data"), dict) else raw
                    if isinstance(data, dict):
                        mc = data.get("max_concurrent_runs")
                        mq = data.get("max_queued_runs")
                        et = data.get("allowed_eval_types")
                        if isinstance(mc, int) and mc > 0:
                            limits["max_concurrent_runs"] = mc
                        if isinstance(mq, int) and mq >= 0:
                            limits["max_queued_runs"] = mq
                        if isinstance(et, list) and et:
                            limits["allowed_eval_types"] = [str(x).strip() for x in et if str(x).strip()]
                        limits["source"] = "service"
        except Exception:  # noqa: BLE001
            pass

    if limits["source"] == "default":
        cfg_file = Path(
            os.environ.get("INTERNAL_EVAL_RUNTIME_CONFIG_FILE")
            or "/opt/internal_eval_service/work/runtime_config.json"
        )
        if cfg_file.is_file():
            try:
                raw = json.loads(cfg_file.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    mc = raw.get("max_concurrent_runs")
                    mq = raw.get("max_queued_runs")
                    et = raw.get("allowed_eval_types")
                    if isinstance(mc, int) and mc > 0:
                        limits["max_concurrent_runs"] = mc
                    if isinstance(mq, int) and mq >= 0:
                        limits["max_queued_runs"] = mq
                    if isinstance(et, list) and et:
                        limits["allowed_eval_types"] = [str(x).strip() for x in et if str(x).strip()]
                    limits["source"] = "file"
            except Exception:  # noqa: BLE001
                pass

    with _PG_INTERNAL_CACHE_LOCK:
        _IE_LIMITS_CACHE["ts"] = now
        _IE_LIMITS_CACHE["data"] = dict(limits)
    return limits


def _compute_stage_timings(
    *,
    created_ts: float | None,
    started_ts: float | None,
    finished_ts: float | None,
    status: str,
    stage_starts: dict[str, float],
    now: float,
    first_eval_ts: float | None = None,
    last_case_ts: float | None = None,
    inf_complete: bool = False,
) -> list[dict]:
    """Reconstruct monotonic 6-stage durations from round timestamps + ab_run_events + case timestamps."""
    end_ts = finished_ts if (status in _IE_TERMINAL_STATUSES and finished_ts) else now
    if created_ts is None:
        return [{"stage": k, "label": lbl, "seconds": 0} for k, lbl in _IE_STAGE_ORDER]
    if end_ts < created_ts:
        end_ts = created_ts

    # Legacy migrated runs without any ab_run_events have no stage breakdown
    if not stage_starts and status in _IE_TERMINAL_STATUSES:
        return [{"stage": k, "label": lbl, "seconds": 0} for k, lbl in _IE_STAGE_ORDER]

    past_dispatch = status in ("waiting_inference", "evaluating", "finalizing", "cancelling") or status in _IE_TERMINAL_STATUSES
    eff_starts = dict(stage_starts)

    # pipeline.py emits stage='dispatching' (task_manager_started) right when dispatching finishes
    # and immediately transitions DB status to waiting_inference without emitting a waiting_inference event.
    if past_dispatch and "waiting_inference" not in eff_starts and "dispatching" in eff_starts:
        eff_starts["waiting_inference"] = eff_starts["dispatching"]

    # If streaming evaluation has already produced cases (or inference finished) without an explicit
    # 'evaluating' event yet, anchor evaluating at first_eval_ts (or last_case_ts when inf_complete).
    if past_dispatch and "evaluating" not in eff_starts:
        if first_eval_ts is not None:
            eff_starts["evaluating"] = first_eval_ts
        elif inf_complete and last_case_ts is not None:
            eff_starts["evaluating"] = last_case_ts

    anchors: list[tuple[str, float]] = [("queued", created_ts)]
    prep_ts = eff_starts.get("preparing_bench") or started_ts
    if prep_ts is not None and prep_ts >= created_ts:
        anchors.append(("preparing_bench", prep_ts))
    for st_key in ("dispatching", "waiting_inference", "evaluating", "finalizing"):
        ts = eff_starts.get(st_key)
        if ts is not None:
            anchors.append((st_key, ts))

    # Keep anchors monotonically non-decreasing in stage order
    clean: list[tuple[str, float]] = []
    for st_key, ts in anchors:
        clamped = min(max(ts, clean[-1][1] if clean else created_ts), end_ts)
        clean.append((st_key, clamped))

    durations: dict[str, float] = {k: 0.0 for k, _ in _IE_STAGE_ORDER}
    for idx, (st_key, ts) in enumerate(clean):
        nxt = clean[idx + 1][1] if idx + 1 < len(clean) else end_ts
        durations[st_key] = max(0.0, nxt - ts)

    return [
        {"stage": k, "label": lbl, "seconds": int(round(durations[k]))}
        for k, lbl in _IE_STAGE_ORDER
    ]


def _derive_display_state(
    *,
    status: str,
    has_live: bool,
    tm_status: str,
    tm_done_cnt: int,
    tm_total: int,
    live_total: int,
    live_pending: int,
    live_done: int,
    live_in_progress: int,
) -> tuple[str, list[int], bool]:
    """Derive a logically closed-loop (display_status, active_steps, inf_complete) tuple."""
    inf_complete = (
        (not has_live)
        or (tm_status in ("completed", "done", "not_needed"))
        or (tm_total > 0 and tm_done_cnt >= tm_total)
        or (live_total > 0 and live_pending == 0)
    )
    if status == "queued":
        return "queued", [1], False
    if status == "preparing_bench":
        return "preparing_bench", [2], False
    if status == "dispatching":
        return "dispatching", [3], False
    if status == "waiting_inference":
        if live_total > 0 and live_done >= live_total:
            return "finalizing", [6], True
        if inf_complete:
            if live_in_progress > 0 or live_pending == 0:
                return "evaluating", [5], True
            return "waiting_drop", [5], True
        if live_done > 0 or live_in_progress > 0:
            return "streaming", [4, 5], False
        return "waiting_inference", [4], False
    if status == "evaluating":
        return "evaluating", [5], True
    if status == "finalizing":
        return "finalizing", [6], True
    if status == "cancelling":
        return "cancelling", [6], inf_complete
    return status, [6], True


def _record_and_rate_inference(
    round_key: str,
    inf_done: int,
    *,
    now: float,
    fallback_start_ts: float | None,
) -> float | None:
    """Estimate live inference output rate (traces/min) using a 5-min sliding window in memory."""
    with _PG_INTERNAL_CACHE_LOCK:
        dq = _IE_INF_HIST.setdefault(round_key, collections.deque(maxlen=64))
        if not dq or (now - dq[-1][0]) >= 5.0 or inf_done != dq[-1][1]:
            dq.append((now, inf_done))
        cutoff = now - 600.0
        while len(dq) > 2 and dq[0][0] < cutoff:
            dq.popleft()
        pts = list(dq)

    win_cut = now - 300.0
    base = pts[0]
    for p in pts:
        if p[0] >= win_cut:
            base = p
            break
    span = pts[-1][0] - base[0]
    delta = pts[-1][1] - base[1]
    if span >= 15.0 and delta >= 0:
        return round(delta / span * 60.0, 2)
    if inf_done > 0 and fallback_start_ts and now > fallback_start_ts:
        elapsed = max(15.0, now - fallback_start_ts)
        return round(inf_done / elapsed * 60.0, 2)
    return None


def _pg_internal_payload() -> dict:
    """Serve live internal_eval queue, active runs, 48h throughput & recent history from PG 16."""
    global _PG_AB_HAS_EVAL_TYPE
    now = time.time()
    ttl = 5.0
    with _PG_INTERNAL_CACHE_LOCK:
        cached = _PG_INTERNAL_CACHE.get("payload")
        if cached is not None and (now - float(_PG_INTERNAL_CACHE.get("ts") or 0.0)) < ttl:
            return cached

    limits = _load_internal_eval_limits(now)
    try:
        import pg_backend

        _, connect_direct, _, _ = pg_backend._ensure_pg()
        cfg = pg_backend._load_pg_config()
        with connect_direct(cfg, app_name="dashboard_speed_internal") as conn:
            with conn.cursor() as cur:
                if _PG_AB_HAS_EVAL_TYPE is None:
                    try:
                        cur.execute(
                            """
                            SELECT 1 FROM information_schema.columns
                            WHERE table_schema = 'public'
                              AND table_name = 'ab_rounds'
                              AND column_name = 'eval_type'
                            LIMIT 1
                            """
                        )
                        _PG_AB_HAS_EVAL_TYPE = bool(cur.fetchone())
                    except Exception:  # noqa: BLE001
                        _PG_AB_HAS_EVAL_TYPE = False

                et_expr = (
                    "COALESCE(NULLIF(r.eval_type, ''), NULLIF(r.extra->>'eval_type', ''), 'rsi')"
                    if _PG_AB_HAS_EVAL_TYPE
                    else "COALESCE(NULLIF(r.extra->>'eval_type', ''), 'rsi')"
                )

                cur.execute(
                    f"""
                    WITH active_r AS (
                        SELECT round_id FROM public.ab_rounds
                        WHERE status IN ('queued','preparing_bench','dispatching','waiting_inference','evaluating','finalizing','cancelling')
                    ),
                    recent_r AS (
                        SELECT round_id FROM public.ab_rounds
                        WHERE status NOT IN ('queued','preparing_bench','dispatching','waiting_inference','evaluating','finalizing','cancelling')
                          AND COALESCE(finished_at, updated_at, created_at) >= now() - interval '30 days'
                        ORDER BY COALESCE(finished_at, updated_at, created_at) DESC, round_id DESC
                        LIMIT 100
                    ),
                    fallback_r AS (
                        SELECT round_id FROM public.ab_rounds
                        WHERE status NOT IN ('queued','preparing_bench','dispatching','waiting_inference','evaluating','finalizing','cancelling')
                        ORDER BY COALESCE(finished_at, updated_at, created_at) DESC, round_id DESC
                        LIMIT 40
                    ),
                    picked AS (
                        SELECT round_id FROM active_r
                        UNION
                        SELECT round_id FROM recent_r
                        UNION
                        SELECT round_id FROM fallback_r
                    )
                    SELECT
                        r.round_id,
                        r.round_key,
                        r.model,
                        {et_expr} AS eval_type,
                        r.version_tag,
                        r.title,
                        r.status,
                        r.stage,
                        r.requested_count,
                        r.actual_count,
                        r.created_at,
                        r.finished_at,
                        r.updated_at,
                        r.extra
                    FROM public.ab_rounds r
                    JOIN picked p ON p.round_id = r.round_id
                    ORDER BY r.created_at DESC, r.round_id DESC
                    """
                )
                round_rows = cur.fetchall()
                round_ids = [int(r["round_id"]) for r in round_rows]

                cand_rows: list[dict] = []
                stage_rows: list[dict] = []
                event_rows: list[dict] = []
                if round_ids:
                    cur.execute(
                        """
                        SELECT
                            c.round_id,
                            c.candidate_id,
                            c.candidate_idx,
                            c.candidate_key,
                            c.description,
                            c.is_baseline,
                            c.source_mode,
                            COUNT(cc.case_id)::BIGINT AS total_cases,
                            COUNT(*) FILTER (WHERE cc.status = 'pending')::BIGINT AS pending_cnt,
                            COUNT(*) FILTER (WHERE cc.status = 'fetched')::BIGINT AS fetched_cnt,
                            COUNT(*) FILTER (WHERE cc.status = 'prepared')::BIGINT AS prepared_cnt,
                            COUNT(*) FILTER (WHERE cc.status = 'evaluating')::BIGINT AS evaluating_cnt,
                            COUNT(*) FILTER (WHERE cc.status = 'evaluated')::BIGINT AS evaluated_cnt,
                            COUNT(*) FILTER (WHERE cc.status = 'translated')::BIGINT AS translated_cnt,
                            COUNT(*) FILTER (WHERE cc.status = 'ready')::BIGINT AS ready_cnt,
                            COUNT(*) FILTER (WHERE cc.status = 'failed')::BIGINT AS failed_cnt,
                            COUNT(*) FILTER (WHERE cc.status = 'rejected')::BIGINT AS rejected_cnt,
                            COUNT(*) FILTER (WHERE cc.status = 'ready' AND cc.updated_at >= now() - interval '5 minutes')::BIGINT AS ready_5m,
                            COUNT(*) FILTER (WHERE cc.status = 'ready' AND cc.updated_at >= now() - interval '1 hour')::BIGINT AS ready_1h,
                            MIN(cc.updated_at) FILTER (WHERE cc.status IN ('evaluating', 'evaluated', 'translated', 'ready')) AS first_eval_at,
                            MAX(cc.updated_at) AS last_case_at
                        FROM public.ab_candidates c
                        LEFT JOIN public.ab_candidate_cases cc
                            ON cc.round_id = c.round_id AND cc.candidate_id = c.candidate_id
                        WHERE c.round_id = ANY(%s)
                        GROUP BY c.round_id, c.candidate_id, c.candidate_idx, c.candidate_key,
                                 c.description, c.is_baseline, c.source_mode
                        ORDER BY c.round_id, c.candidate_idx ASC
                        """,
                        (round_ids,),
                    )
                    cand_rows = cur.fetchall()

                    cur.execute(
                        """
                        SELECT round_id, stage, MIN(created_at) AS first_at
                        FROM public.ab_run_events
                        WHERE round_id = ANY(%s)
                        GROUP BY round_id, stage
                        """,
                        (round_ids,),
                    )
                    stage_rows = cur.fetchall()

                    cur.execute(
                        """
                        SELECT round_id, event_id, level, stage, event_type, error_code, message, created_at
                        FROM (
                            SELECT
                                round_id, event_id, level, stage, event_type, error_code, message, created_at,
                                ROW_NUMBER() OVER (PARTITION BY round_id ORDER BY event_id DESC) AS rn
                            FROM public.ab_run_events
                            WHERE round_id = ANY(%s)
                        ) t
                        WHERE rn <= 15
                        ORDER BY round_id, event_id DESC
                        """,
                        (round_ids,),
                    )
                    event_rows = cur.fetchall()

                # 48h minute-bucket live evaluation throughput by task (exclude zero-copy slice clones)
                cur.execute(
                    f"""
                    SELECT
                        FLOOR(EXTRACT(EPOCH FROM date_trunc('minute', cc.updated_at)))::BIGINT AS b_s,
                        {et_expr} AS eval_type,
                        r.round_key,
                        COALESCE(NULLIF(r.title, ''), NULLIF(r.version_tag, ''), r.round_key) AS run_title,
                        r.status AS run_status,
                        COUNT(*) FILTER (WHERE cc.status = 'ready')::BIGINT AS ready_cnt,
                        COUNT(*) FILTER (WHERE cc.status IN ('failed', 'rejected'))::BIGINT AS err_cnt
                    FROM public.ab_candidate_cases cc
                    JOIN public.ab_candidates c ON c.candidate_id = cc.candidate_id
                    JOIN public.ab_rounds r ON r.round_id = cc.round_id
                    WHERE c.source_mode <> 'slice'
                      AND cc.status IN ('ready', 'failed', 'rejected')
                      AND cc.updated_at >= now() - interval '48 hours'
                    GROUP BY 1, 2, 3, 4, 5
                    ORDER BY 1 ASC
                    """
                )
                bucket_rows = cur.fetchall()

                # 7-day roll-up stats by eval_type
                cur.execute(
                    f"""
                    SELECT
                        {et_expr} AS eval_type,
                        COUNT(*) FILTER (WHERE r.status IN ('succeeded','completed_with_errors','failed','cancelled'))::BIGINT AS finished_runs,
                        COUNT(*) FILTER (WHERE r.status = 'succeeded')::BIGINT AS succeeded_runs,
                        COUNT(*) FILTER (WHERE r.status = 'completed_with_errors')::BIGINT AS partial_runs,
                        COUNT(*) FILTER (WHERE r.status = 'failed')::BIGINT AS failed_runs,
                        COUNT(*) FILTER (WHERE r.status = 'cancelled')::BIGINT AS cancelled_runs
                    FROM public.ab_rounds r
                    WHERE COALESCE(r.finished_at, r.updated_at, r.created_at) >= now() - interval '7 days'
                    GROUP BY 1
                    """
                )
                week_round_rows = cur.fetchall()

                cur.execute(
                    f"""
                    SELECT
                        {et_expr} AS eval_type,
                        COUNT(*) FILTER (WHERE cc.status = 'ready')::BIGINT AS ready_7d,
                        COUNT(*) FILTER (WHERE cc.status IN ('failed', 'rejected'))::BIGINT AS err_7d
                    FROM public.ab_candidate_cases cc
                    JOIN public.ab_candidates c ON c.candidate_id = cc.candidate_id
                    JOIN public.ab_rounds r ON r.round_id = cc.round_id
                    WHERE c.source_mode <> 'slice'
                      AND cc.updated_at >= now() - interval '7 days'
                      AND cc.status IN ('ready', 'failed', 'rejected')
                    GROUP BY 1
                    """
                )
                week_case_rows = cur.fetchall()
    except Exception as exc:  # noqa: BLE001
        return {
            "available": True,
            "mode": "pg",
            "ok": False,
            "error": str(exc)[:240],
            "updated_at": _to_iso(now),
            "slots": {
                "running": 0,
                "max_concurrent": limits["max_concurrent_runs"],
                "queued": 0,
                "max_queued": limits["max_queued_runs"],
            },
            "active_runs": [],
            "queued_runs": [],
            "history_runs": [],
            "eval_types": [],
            "series": [],
            "series_by_type": {},
            "series_by_run": [],
        }

    cands_by_round: dict[int, list[dict]] = collections.defaultdict(list)
    for cr in cand_rows:
        cands_by_round[int(cr["round_id"])].append(cr)

    stages_by_round: dict[int, dict[str, float]] = collections.defaultdict(dict)
    for sr in stage_rows:
        ts = _dt_to_epoch(sr.get("first_at"))
        if ts is not None:
            stages_by_round[int(sr["round_id"])][str(sr["stage"] or "")] = ts

    events_by_round: dict[int, list[dict]] = collections.defaultdict(list)
    for er in event_rows:
        ts = _dt_to_epoch(er.get("created_at"))
        events_by_round[int(er["round_id"])].append({
            "event_id": int(er["event_id"]),
            "level": str(er.get("level") or "info").lower(),
            "stage": str(er.get("stage") or ""),
            "event_type": str(er.get("event_type") or ""),
            "error_code": str(er.get("error_code") or "") or None,
            "message": str(er.get("message") or ""),
            "created_at": _to_iso(ts),
        })

    # Queue positions ordered FIFO by (created_at, round_id)
    queued_order = sorted(
        [r for r in round_rows if str(r.get("status") or "") == "queued"],
        key=lambda r: (_dt_to_epoch(r.get("created_at")) or 0.0, int(r["round_id"])),
    )
    queue_pos_map = {int(r["round_id"]): idx + 1 for idx, r in enumerate(queued_order)}

    active_runs: list[dict] = []
    queued_runs: list[dict] = []
    history_runs: list[dict] = []
    seen_eval_types: list[str] = list(limits.get("allowed_eval_types") or ["rsi", "internal_eval"])
    active_round_keys: set[str] = set()

    for rr in round_rows:
        rid = int(rr["round_id"])
        rkey = str(rr["round_key"])
        status = str(rr.get("status") or "succeeded")
        stage = str(rr.get("stage") or status)
        eval_type = str(rr.get("eval_type") or "rsi").strip() or "rsi"
        if eval_type not in seen_eval_types:
            seen_eval_types.append(eval_type)
        extra = rr.get("extra") if isinstance(rr.get("extra"), dict) else {}
        runtime = extra.get("runtime") if isinstance(extra.get("runtime"), dict) else {}
        inf_raw = runtime.get("inference") if isinstance(runtime.get("inference"), dict) else {}
        tm_raw = runtime.get("task_manager") if isinstance(runtime.get("task_manager"), dict) else {}

        created_ts = _dt_to_epoch(rr.get("created_at"))
        finished_ts = _dt_to_epoch(rr.get("finished_at"))
        updated_ts = _dt_to_epoch(rr.get("updated_at"))
        started_ts = _parse_iso_ts(runtime.get("started_at")) or created_ts

        raw_cands = cands_by_round.get(rid, [])
        is_terminal = status in _IE_TERMINAL_STATUSES
        candidates = []
        tot_cases = tot_pending = tot_fetched = tot_prepared = 0
        tot_evaluating = tot_evaluated = tot_translated = tot_ready = tot_failed = tot_rejected = 0
        live_total = live_pending = live_ready = live_done = live_in_progress = 0
        live_ready_5m = live_ready_1h = live_fetched_or_past = 0
        has_live = False
        first_eval_ts: float | None = None
        last_case_ts: float | None = None

        for cr in raw_cands:
            smode = str(cr.get("source_mode") or "live")
            c_tot = int(cr.get("total_cases") or 0)
            c_pend = int(cr.get("pending_cnt") or 0)
            c_fetc = int(cr.get("fetched_cnt") or 0)
            c_prep = int(cr.get("prepared_cnt") or 0)
            c_evaling = int(cr.get("evaluating_cnt") or 0)
            c_evaled = int(cr.get("evaluated_cnt") or 0)
            c_trans = int(cr.get("translated_cnt") or 0)
            c_ready_raw = int(cr.get("ready_cnt") or 0)
            c_fail = int(cr.get("failed_cnt") or 0)
            c_rej = int(cr.get("rejected_cnt") or 0)
            # Legacy ETL terminal rounds store completed cases with status='evaluated'/'translated' (or answer_only)
            if is_terminal:
                c_ready = c_ready_raw + c_evaled + c_trans
                if smode == "answer_only" and c_ready == 0:
                    c_ready = max(0, c_tot - c_fail - c_rej - c_pend)
                c_done = min(c_tot, c_ready + c_fail + c_rej)
                c_in_prog = 0
            else:
                c_ready = c_ready_raw
                c_done = c_ready + c_fail + c_rej
                c_in_prog = max(0, c_tot - c_pend - c_done)
            c_first = _dt_to_epoch(cr.get("first_eval_at"))
            if c_first and (first_eval_ts is None or c_first < first_eval_ts):
                first_eval_ts = c_first
            c_last = _dt_to_epoch(cr.get("last_case_at"))
            if c_last and (last_case_ts is None or c_last > last_case_ts):
                last_case_ts = c_last

            tot_cases += c_tot
            tot_pending += c_pend
            tot_fetched += c_fetc
            tot_prepared += c_prep
            tot_evaluating += c_evaling
            tot_evaluated += c_evaled
            tot_translated += c_trans
            tot_ready += c_ready
            tot_failed += c_fail
            tot_rejected += c_rej

            if smode != "slice":
                has_live = True
                live_total += c_tot
                live_pending += c_pend
                live_ready += c_ready
                live_done += c_done
                live_in_progress += c_in_prog
                live_ready_5m += int(cr.get("ready_5m") or 0)
                live_ready_1h += int(cr.get("ready_1h") or 0)
                live_fetched_or_past += max(0, c_tot - c_pend)

            candidates.append({
                "candidate_key": str(cr.get("candidate_key") or ""),
                "description": str(cr.get("description") or cr.get("candidate_key") or ""),
                "is_baseline": bool(cr.get("is_baseline")),
                "source_mode": smode,
                "total": c_tot,
                "pending": c_pend,
                "fetched": c_fetc,
                "prepared": c_prep,
                "evaluating": c_evaling,
                "evaluated": c_evaled,
                "translated": c_trans,
                "ready": c_ready,
                "failed": c_fail,
                "rejected": c_rej,
                "in_progress": c_in_prog,
                "ready_pct": round(c_ready / c_tot * 100.0, 1) if c_tot else 0.0,
            })

        total_targets = int(rr.get("actual_count") or rr.get("requested_count") or 0)
        if total_targets <= 0 and candidates:
            total_targets = max(c["total"] for c in candidates)
        done_cases = min(tot_cases, tot_ready + tot_failed + tot_rejected)
        in_progress_cases = 0 if is_terminal else max(0, tot_cases - tot_pending - done_cases)

        tm_total = int(inf_raw.get("total_count") or total_targets)
        tm_completed = int(inf_raw.get("completed_count") or 0)
        tm_partial = int(inf_raw.get("partial_count") or 0)
        tm_failed = int(inf_raw.get("failed_count") or 0)
        tm_active = int(inf_raw.get("active_count") or 0)
        tm_status = str(inf_raw.get("tm_status") or ("not_needed" if not has_live else "pending"))
        tm_done_cnt = tm_completed + tm_partial + tm_failed

        display_status, active_steps, inf_complete = _derive_display_state(
            status=status,
            has_live=has_live,
            tm_status=tm_status,
            tm_done_cnt=tm_done_cnt,
            tm_total=tm_total,
            live_total=live_total,
            live_pending=live_pending,
            live_done=live_done,
            live_in_progress=live_in_progress,
        )

        if status in ("succeeded", "completed_with_errors"):
            inf_pct = 100.0
            eval_pct = round(tot_ready / tot_cases * 100.0, 1) if tot_cases else 100.0
        elif not has_live:
            inf_pct = 100.0 if status != "queued" else 0.0
            eval_pct = round(done_cases / tot_cases * 100.0, 1) if tot_cases else 0.0
        else:
            tm_ratio = min(1.0, tm_done_cnt / tm_total) if tm_total > 0 else 0.0
            fetch_ratio = (live_fetched_or_past / live_total) if live_total > 0 else 0.0
            inf_pct = round(max(tm_ratio, fetch_ratio) * 100.0, 1)
            eval_pct = round(live_done / live_total * 100.0, 1) if live_total > 0 else 0.0

        stage_starts = stages_by_round.get(rid, {})
        stage_timings = _compute_stage_timings(
            created_ts=created_ts,
            started_ts=started_ts,
            finished_ts=finished_ts,
            status=status,
            stage_starts=stage_starts,
            now=now,
            first_eval_ts=first_eval_ts,
            last_case_ts=last_case_ts,
            inf_complete=inf_complete,
        )
        end_ref = finished_ts if (is_terminal and finished_ts) else now
        total_duration_s = int(round(max(0.0, end_ref - created_ts))) if created_ts else None
        exec_duration_s = int(round(max(0.0, end_ref - started_ts))) if started_ts else total_duration_s

        # Rate & ETA (no phantom rate/ETA when inference finished or stream has been idle >10m)
        eval_rate_per_min: float | None = None
        inf_rate_per_min: float | None = None
        eta_seconds: int | None = None
        if status in _IE_RUNNING_STATUSES:
            active_round_keys.add(rkey)
            stale_eval = last_case_ts is None or (now - last_case_ts) > 600.0
            if live_ready_5m > 0:
                eval_rate_per_min = round(live_ready_5m / 5.0, 2)
            elif live_ready_1h > 0:
                eval_rate_per_min = round(live_ready_1h / 60.0, 2)
            elif live_done > 0 and not stale_eval and exec_duration_s and exec_duration_s >= 15:
                eval_rate_per_min = round(live_done / exec_duration_s * 60.0, 2)
            elif live_done > 0:
                eval_rate_per_min = 0.0

            if has_live and not inf_complete:
                inf_progress_units = max(tm_completed + tm_partial, live_fetched_or_past)
                inf_start = stage_starts.get("waiting_inference") or stage_starts.get("dispatching") or started_ts
                inf_rate_per_min = _record_and_rate_inference(
                    rkey, inf_progress_units, now=now, fallback_start_ts=inf_start,
                )

            rem_live = max(0, live_total - live_done)
            if rem_live == 0:
                eta_seconds = 0
            elif eval_rate_per_min and eval_rate_per_min > 0.02 and not stale_eval:
                eta_seconds = int(round(rem_live / eval_rate_per_min * 60.0))
        elif is_terminal and exec_duration_s and exec_duration_s > 0:
            denom_done = live_ready if live_total > 0 else tot_ready
            if denom_done > 0:
                eval_rate_per_min = round(denom_done / exec_duration_s * 60.0, 2)

        ev_list = events_by_round.get(rid, [])
        warn_err_cnt = sum(1 for e in ev_list if e["level"] in ("warn", "warning", "error"))

        item = {
            "round_id": rid,
            "round_key": rkey,
            "model": str(rr.get("model") or ""),
            "eval_type": eval_type,
            "eval_type_label": _IE_EVAL_TYPE_LABELS.get(eval_type, eval_type),
            "version_tag": str(rr.get("version_tag") or ""),
            "title": str(rr.get("title") or rr.get("version_tag") or rkey),
            "status": status,
            "display_status": display_status,
            "stage": stage,
            "current_step": max(active_steps) if active_steps else _IE_STEP_NUM.get(status, 1),
            "active_steps": active_steps,
            "inf_complete": inf_complete,
            "queue_position": queue_pos_map.get(rid, 0),
            "created_at": _to_iso(created_ts),
            "started_at": _to_iso(started_ts),
            "finished_at": _to_iso(finished_ts),
            "updated_at": _to_iso(updated_ts),
            "last_case_at": _to_iso(last_case_ts),
            "total_duration_s": total_duration_s,
            "exec_duration_s": exec_duration_s,
            "total_targets": total_targets,
            "candidate_count": len(candidates),
            "total_cases": tot_cases,
            "live_cases": live_total,
            "live_ready": live_ready,
            "live_done": live_done,
            "pending": tot_pending,
            "fetched": tot_fetched,
            "prepared": tot_prepared,
            "evaluating": tot_evaluating,
            "evaluated": tot_evaluated,
            "translated": tot_translated,
            "ready": tot_ready,
            "failed": tot_failed,
            "rejected": tot_rejected,
            "in_progress": in_progress_cases,
            "inf_pct": inf_pct,
            "eval_pct": eval_pct,
            "eval_rate_per_min": eval_rate_per_min,
            "inf_rate_per_min": inf_rate_per_min,
            "eta_seconds": eta_seconds,
            "inference": {
                "tm_task_id": inf_raw.get("tm_task_id") or tm_raw.get("task_id"),
                "tm_status": tm_status,
                "total_count": tm_total,
                "completed_count": tm_completed,
                "partial_count": tm_partial,
                "failed_count": tm_failed,
                "active_count": tm_active,
                "last_poll_at": inf_raw.get("last_poll_at"),
            },
            "candidates": candidates,
            "stage_timings": stage_timings,
            "events": ev_list,
            "warn_error_events": warn_err_cnt,
        }

        if status in _IE_RUNNING_STATUSES:
            active_runs.append(item)
        elif status == "queued":
            queued_runs.append(item)
        else:
            history_runs.append(item)

    # Prune stale inference rate histories for finished runs
    with _PG_INTERNAL_CACHE_LOCK:
        for old_k in list(_IE_INF_HIST.keys()):
            if old_k not in active_round_keys:
                _IE_INF_HIST.pop(old_k, None)

    queued_runs.sort(key=lambda x: (x["queue_position"] or 999999, x["round_id"]))
    history_runs.sort(
        key=lambda x: (_parse_iso_ts(x.get("finished_at") or x.get("updated_at") or x.get("created_at")) or 0.0, x["round_id"]),
        reverse=True,
    )

    # Build 48h series (total, per eval_type, and per task/round)
    tot_buckets: dict[int, list[int]] = {}
    type_buckets: dict[str, dict[int, list[int]]] = collections.defaultdict(dict)
    run_buckets: dict[str, dict[int, list[int]]] = collections.defaultdict(dict)
    run_meta: dict[str, dict] = {}
    for r in active_runs + queued_runs + history_runs:
        run_meta[r["round_key"]] = {
            "round_key": r["round_key"],
            "title": r["title"],
            "eval_type": r["eval_type"],
            "status": r["status"],
            "is_active": r["status"] in _IE_RUNNING_STATUSES,
        }
    for br in bucket_rows:
        ts = int(br["b_s"])
        et = str(br.get("eval_type") or "rsi").strip() or "rsi"
        if et not in seen_eval_types:
            seen_eval_types.append(et)
        rc = int(br.get("ready_cnt") or 0)
        ec = int(br.get("err_cnt") or 0)
        rec = tot_buckets.get(ts)
        if rec is None:
            tot_buckets[ts] = [rc, ec]
        else:
            rec[0] += rc
            rec[1] += ec
        trec = type_buckets[et].get(ts)
        if trec is None:
            type_buckets[et][ts] = [rc, ec]
        else:
            trec[0] += rc
            trec[1] += ec
        rk = str(br.get("round_key") or "").strip()
        if rk:
            if rk not in run_meta:
                r_st = str(br.get("run_status") or "")
                run_meta[rk] = {
                    "round_key": rk,
                    "title": str(br.get("run_title") or rk),
                    "eval_type": et,
                    "status": r_st,
                    "is_active": r_st in _IE_RUNNING_STATUSES,
                }
            rrec = run_buckets[rk].get(ts)
            if rrec is None:
                run_buckets[rk][ts] = [rc, ec]
            else:
                rrec[0] += rc
                rrec[1] += ec

    series = [[ts, v[0], v[1]] for ts, v in sorted(tot_buckets.items())]
    series_by_type = {
        et: [[ts, v[0], v[1]] for ts, v in sorted(bmap.items())]
        for et, bmap in type_buckets.items()
    }
    series_by_run: list[dict] = []
    for rk, bmap in run_buckets.items():
        pts = [[ts, v[0], v[1]] for ts, v in sorted(bmap.items())]
        meta = run_meta.get(rk) or {"round_key": rk, "title": rk, "eval_type": "rsi", "status": "", "is_active": False}
        last_ts = pts[-1][0] if pts else 0
        series_by_run.append({
            "round_key": rk,
            "title": meta["title"],
            "eval_type": meta["eval_type"],
            "status": meta["status"],
            "is_active": bool(meta["is_active"]),
            "last_ts": last_ts,
            "points": pts,
        })
    series_by_run.sort(key=lambda x: (1 if x["is_active"] else 0, x["last_ts"]), reverse=True)
    series_by_run = [
        {k: v for k, v in item.items() if k != "last_ts"}
        for item in series_by_run[:30]
    ]

    # Rolling 5m / 1h / 24h throughput from 48h series
    win_start_ts = (int(now) // 60 - 4) * 60
    win_min = max(1.0, (now - win_start_ts) / 60.0)
    cut_1h = now - 3600.0
    cut_24h = now - 86400.0
    ev_5m = ev_1h = ev_24h = 0
    for ts, rc, _ec in series:
        if ts >= cut_24h:
            ev_24h += rc
            if ts >= cut_1h:
                ev_1h += rc
                if ts >= win_start_ts:
                    ev_5m += rc

    eval_rate_5m = round(ev_5m / win_min, 2)
    eval_rate_1h = round(ev_1h / 60.0, 2)
    inf_rates = [r["inf_rate_per_min"] for r in active_runs if r.get("inf_rate_per_min") is not None]
    inf_rate_total = round(sum(inf_rates), 2) if inf_rates else None
    etas = [r["eta_seconds"] for r in active_runs if isinstance(r.get("eta_seconds"), int)]
    max_eta_seconds = max(etas) if etas else (0 if not active_runs and not queued_runs else None)

    active_in_progress = sum(r["in_progress"] + r["pending"] for r in active_runs) + sum(r["total_cases"] for r in queued_runs)
    active_failed = sum(r["failed"] + r["rejected"] for r in active_runs)
    active_warn_events = sum(r["warn_error_events"] for r in active_runs)

    # 7d summary (total + by eval_type)
    week_by_type: dict[str, dict] = {}
    for wr in week_round_rows:
        et = str(wr.get("eval_type") or "rsi").strip() or "rsi"
        if et not in seen_eval_types:
            seen_eval_types.append(et)
        fin = int(wr.get("finished_runs") or 0)
        suc = int(wr.get("succeeded_runs") or 0)
        par = int(wr.get("partial_runs") or 0)
        fai = int(wr.get("failed_runs") or 0)
        can = int(wr.get("cancelled_runs") or 0)
        week_by_type[et] = {
            "finished_runs": fin,
            "succeeded_runs": suc,
            "partial_runs": par,
            "failed_runs": fai,
            "cancelled_runs": can,
            "ready_cases": 0,
            "error_cases": 0,
        }
    for wc in week_case_rows:
        et = str(wc.get("eval_type") or "rsi").strip() or "rsi"
        slot = week_by_type.setdefault(et, {
            "finished_runs": 0, "succeeded_runs": 0, "partial_runs": 0,
            "failed_runs": 0, "cancelled_runs": 0, "ready_cases": 0, "error_cases": 0,
        })
        slot["ready_cases"] += int(wc.get("ready_7d") or 0)
        slot["error_cases"] += int(wc.get("err_7d") or 0)

    fin_7d = sum(v["finished_runs"] for v in week_by_type.values())
    suc_7d = sum(v["succeeded_runs"] + v["partial_runs"] for v in week_by_type.values())
    non_cancel_7d = sum(v["finished_runs"] - v["cancelled_runs"] for v in week_by_type.values())
    ready_7d = sum(v["ready_cases"] for v in week_by_type.values())
    err_7d = sum(v["error_cases"] for v in week_by_type.values())
    success_rate_7d = round(suc_7d / non_cancel_7d, 4) if non_cancel_7d > 0 else None

    eval_type_meta = [
        {"key": et, "label": _IE_EVAL_TYPE_LABELS.get(et, et)}
        for et in seen_eval_types
    ]

    result = {
        "available": True,
        "mode": "pg",
        "ok": True,
        "error": "",
        "updated_at": _to_iso(now),
        "now_epoch": round(now),
        "slots": {
            "running": len(active_runs),
            "max_concurrent": limits["max_concurrent_runs"],
            "queued": len(queued_runs),
            "max_queued": limits["max_queued_runs"],
            "config_source": limits["source"],
        },
        "rates": {
            "eval_5m": eval_rate_5m,
            "eval_1h": eval_rate_1h,
            "eval_24h": ev_24h,
            "inference_per_min": inf_rate_total,
            "eta_seconds": max_eta_seconds,
            "window_seconds": int(round(win_min * 60.0)),
        },
        "summary": {
            "active_remaining_cases": active_in_progress,
            "active_failed_cases": active_failed,
            "active_warn_events": active_warn_events,
            "finished_runs_7d": fin_7d,
            "ready_cases_7d": ready_7d,
            "error_cases_7d": err_7d,
            "success_rate_7d": success_rate_7d,
            "by_eval_type": week_by_type,
        },
        "eval_types": eval_type_meta,
        "active_runs": active_runs,
        "queued_runs": queued_runs,
        "history_runs": history_runs,
        "series": series,
        "series_by_type": series_by_type,
        "series_by_run": series_by_run,
    }
    with _PG_INTERNAL_CACHE_LOCK:
        _PG_INTERNAL_CACHE["ts"] = now
        _PG_INTERNAL_CACHE["payload"] = result
    return result


def internal_payload() -> dict:
    with _LOCK:
        is_pg_mode = _STATE.get("mode") == "pg"
    if not is_pg_mode:
        return {
            "available": False,
            "mode": _STATE.get("mode", "disabled"),
            "ok": False,
            "error": "",
            "updated_at": _to_iso(time.time()),
        }
    return _pg_internal_payload()


def payload() -> dict:
    with _LOCK:
        if _STATE.get("mode") == "pg":
            is_pg_mode = True
        else:
            is_pg_mode = False
    if is_pg_mode:
        return _pg_payload()
    with _LOCK:
        meta = {
            k: _STATE[k]
            for k in ("available", "mode", "ok", "error", "input_error", "updated_at",
                      "last_success", "input_total", "input_updated_at",
                      "active_writers", "newest_part_age_s", "parts_seeded_at")
        }
        out_models = {name: {k: (dict(v) if isinstance(v, dict) else v) for k, v in row.items()}
                      for name, row in _STATE["models"].items()}
        key_stats = {name: {k: (dict(v) if isinstance(v, dict) else v) for k, v in row.items()}
                     for name, row in _STATE["output_key_stats"].items()}
        inp_models = {name: {k: (dict(v) if isinstance(v, dict) else v) for k, v in row.items()}
                      for name, row in _STATE["input"].items()}
        gateway_rows = {name: dict(row) for name, row in _STATE["gateways"].items()}
        control = dict(_STATE["control"])
        rpm_limit_info = dict(_STATE["rpm_limit_info"])
        cluster_rows = {name: dict(row) for name, row in _STATE["cluster"].items()}
        cluster_dist_rows = {name: dict(row) for name, row in _STATE["cluster_stats"].items()}
        lost_user = dict(_STATE["lost_user"])
        history = [dict(p) for p in _STATE["history"]]
        rpm_history = [dict(p) for p in _STATE["rpm_history"]]
        part_events = [dict(p) for p in _STATE["part_events"]]
        queue = dict(_STATE["queue"])
        queue_history = [dict(p) for p in _STATE["queue_history"]]
        locks = [dict(x) for x in _STATE["locks"]]

    if not meta["available"]:
        return {
            "available": False,
            "mode": meta["mode"],
            "ok": False,
            "error": meta["error"],
            "updated_at": _to_iso(time.time()),
        }

    names = list(inp_models) + [n for n in out_models if n not in inp_models]
    models = []
    for name in names:
        inp = inp_models.get(name, {})
        out = out_models.get(name, {})
        ks = key_stats.get(name, {})
        kdates = ks.get("dates", {})
        ids = inp.get("dates", {})
        adates = out.get("attr_dates", {})
        cdates = out.get("compact_dates", {})
        ads = out.get("attr_date_sessions", {})
        # .keys 只是历史侧车；输出文件才是评测结果本体。两者都存在时数值一致，
        # 缺 .keys 的日期（2026-11-06 起的 fast）用输出文件补齐。
        completed = max(int(ks.get("attr_rows", 0)), int(out.get("attr", 0)))
        completed_sessions = max(int(ks.get("attr_sessions", 0)), int(out.get("attr_sessions", 0)))
        dates = []
        for date in sorted(set(ids) | set(adates) | set(cdates) | set(kdates), reverse=True):
            irow = ids.get(date, {})
            iv = int(irow.get("input", 0))
            isess = int(irow.get("sessions", 0))
            itr = int(irow.get("traces", 0))
            kd = kdates.get(date, {})
            av = max(int(kd.get("attr", 0)), int(adates.get(date, 0)))
            asess = max(int(kd.get("attr_sessions", 0)), int(ads.get(date, 0)))
            cv = max(int(kd.get("compact", 0)), int(cdates.get(date, 0)))
            if irow and "evaluated" in irow:
                # 输入 trace 集合 ∩ 该日已评测集合（.keys ∪ 输出文件）；pending 是集合差。
                atr = int(irow.get("evaluated", 0))
                rem = int(irow.get("pending", max(0, itr - atr)))
            elif irow:
                atr = av
                rem = max(0, itr - atr)
            else:
                atr = 0
                rem = 0
            dates.append({
                "date": date, "input": iv, "input_sessions": isess,
                "input_traces": itr, "attr": av,
                "attr_sessions": asess, "attr_traces": atr,
                "compact": cv,
                "remaining": rem,
                "remaining_sessions": max(0, isess - asess),
                "remaining_traces": rem,
            })
        input_sessions = int(inp.get("sessions", 0))
        input_traces = int(inp.get("traces", 0))
        matched_traces = sum(d["attr_traces"] for d in dates)
        pending_traces = sum(d["remaining_traces"] for d in dates)
        models.append({
            "name": name,
            "input": int(inp.get("input", 0)),
            "input_sessions": input_sessions,
            "input_traces": input_traces,
            "attr": completed,
            "attr_sessions": completed_sessions,
            "attr_traces": matched_traces,
            "output_traces": completed,
            "compact": max(int(ks.get("compact_rows", 0)), int(out.get("compact", 0))) or completed,
            "items": int(out.get("items", 0)),
            "remaining": pending_traces,
            "dates": dates,
        })

    attr_total = sum(m["attr"] for m in models)
    compact_total = sum(m["compact"] for m in models)
    input_sessions = sum(m["input_sessions"] for m in models)
    input_traces = sum(m["input_traces"] for m in models)
    attr_sessions = sum(m["attr_sessions"] for m in models)
    attr_traces = sum(m["attr_traces"] for m in models)
    total = input_traces
    remaining_sessions = max(0, input_sessions - attr_sessions)
    remaining_traces = sum(m["remaining"] for m in models)
    remaining = remaining_traces

    a_rate, a_span = _window_rate(history, "a", int(_CONFIG["rate_window_seconds"]))
    c_rate, _ = _window_rate(history, "c", int(_CONFIG["rate_window_seconds"]))
    k_rate, _ = _window_rate(history, "k", int(_CONFIG["rate_window_seconds"]))

    now = time.time()
    rpm_win = int(_CONFIG["rpm_window_seconds"])
    # Anchor the .parts rate window to the actual scan timestamp while polls are fresh so
    # inter-poll wall-clock drift (15-38s) never slices events off the left edge and undercounts RPM.
    updated_ts = float(meta["updated_at"] or 0)
    parts_ref_t = updated_ts if (updated_ts > 0 and 0 <= now - updated_ts <= rpm_win) else now

    active_gw_rows = [g for g in gateway_rows.values() if g.get("ok")] or list(gateway_rows.values())
    rpm_limits = [g["rpm_limit"] for g in active_gw_rows if isinstance(g.get("rpm_limit"), int) and g["rpm_limit"] > 0]
    total_rpm_limit = sum(rpm_limits) if rpm_limits else (rpm_limit_info.get("rpm") if isinstance(rpm_limit_info.get("rpm"), int) else None)
    # "key" only when every active gateway with a ceiling got it from /key/info; otherwise the total
    # leans on the harness cache and the UI says so.
    rpm_sources = [g.get("rpm_source") for g in active_gw_rows
                   if isinstance(g.get("rpm_limit"), int) and g["rpm_limit"] > 0]
    total_rpm_source = "key" if rpm_sources and all(x == "key" for x in rpm_sources) else (
        "runtime" if total_rpm_limit else "none")
    parts_attr_rate, parts_compact_rate, realtime_rpm, rpm_span = _parts_rates(
        part_events, meta["parts_seeded_at"], parts_ref_t, rpm_win, total_rpm_limit,
    )
    parts_span = rpm_span
    # Initial startup grace: if .parts hasn't spanned 15s yet, provide an indicative activity reading
    # only if workers are actively writing and the gateway was active within 30s.
    if realtime_rpm is None and meta["active_writers"] > 0:
        any_fresh = any(g.get("active_ago_s") is not None and g["active_ago_s"] <= 30 for g in gateway_rows.values())
        if any_fresh and (a_rate is not None or c_rate is not None):
            realtime_rpm = round((a_rate or 0.0) * 10.0 + (c_rate or 0.0) * 13.0, 1)

    eta = None
    if remaining_traces == 0:
        eta = 0
    elif k_rate and k_rate > 0:
        eta = remaining_traces / k_rate
    elif parts_attr_rate and parts_attr_rate > 0:
        eta = remaining_traces / parts_attr_rate

    queue_eta = None
    if int(queue.get("total", 0)) > 0:
        remaining_chunks = max(0, int(queue["total"]) - int(queue["done"]))
        if remaining_chunks == 0:
            queue_eta = 0
        elif len(queue_history) >= 2:
            last = queue_history[-1]
            base = queue_history[0]
            for point in queue_history:
                if point["t"] >= last["t"] - 1800:
                    base = point
                    break
            span = last["t"] - base["t"]
            delta = last["done"] - base["done"]
            if span >= 60 and delta > 0:
                queue_eta = remaining_chunks / (delta / span * 60.0)
        if queue_eta is None and int(queue["done"]) > 0 and queue.get("done_since"):
            elapsed = now - float(queue["done_since"])
            if elapsed >= 300:
                queue_eta = remaining_chunks / (int(queue["done"]) / elapsed * 60.0)

    active_replicas = len({x["owner"] for x in locks if x.get("owner") != ""}) or None
    ctrl_channels = control.get("channels") if isinstance(control.get("channels"), dict) else {}
    gateway_items = []
    sorted_gws = sorted(gateway_rows.items())
    total_gw = len(sorted_gws)
    healthy_names = [name for name, row in sorted_gws if row.get("ok")]
    healthy_count = len(healthy_names)
    alloc_names = healthy_names if healthy_count > 0 else [name for name, _ in sorted_gws]
    alloc_set = set(alloc_names)
    all_have_own_limit = bool(alloc_names) and all(
        isinstance(gateway_rows[n].get("rpm_limit"), int) and gateway_rows[n]["rpm_limit"] > 0
        for n in alloc_names
    )
    alloc_weight_sum = sum(gateway_rows[n]["rpm_limit"] for n in alloc_names) if all_have_own_limit else len(alloc_names)

    for name, row in sorted_gws:
        ok = bool(row.get("ok"))
        ch_list = row.get("channels") or [name]
        permits = sum(int(ctrl_channels[c]) for c in ch_list if isinstance(ctrl_channels.get(c), int))
        if not permits and isinstance(control.get("modelRequests"), int):
            permits = int(control["modelRequests"])
        own_limit = row.get("rpm_limit") if (isinstance(row.get("rpm_limit"), int) and row.get("rpm_limit") > 0) else None
        item_rpm_limit = own_limit if own_limit is not None else (total_rpm_limit if len(alloc_names) == 1 and name in alloc_set else None)
        item_rpm = None
        if realtime_rpm is not None and total_gw > 0:
            if name not in alloc_set:
                item_rpm = 0.0
            elif alloc_weight_sum > 0:
                weight = own_limit if all_have_own_limit else 1
                item_rpm = round(realtime_rpm * (weight / alloc_weight_sum), 1)
        gateway_items.append({
            "name": name,
            "host": row.get("host") or name,
            "url": row.get("url") or f"http://{name}/v1",
            "channels": ch_list,
            "ok": ok,
            "healthy": bool(row.get("healthy")),
            "metrics": bool(row.get("metrics")),
            "code": row.get("code"),
            "latency_ms": row.get("latency_ms"),
            "models": row.get("models") or [],
            "workload": row.get("workload"),
            "rpm": item_rpm,
            "rpm_limit": item_rpm_limit,
            "rpm_utilization": round(item_rpm / item_rpm_limit, 4) if (item_rpm is not None and item_rpm_limit) else None,
            "rpm_source": row.get("rpm_source") or ("none" if not item_rpm_limit else "runtime"),
            "rpm_window": row.get("rpm_window"),
            "tpm_limit": row.get("tpm_limit"),
            "permits": permits or None,
            "concurrency": control.get("concurrency"),
            "active_writers": meta["active_writers"],
            "active_replicas": active_replicas,
            "last_active": row.get("last_active"),
            "active_ago_s": row.get("active_ago_s"),
            "cooldown": bool(row.get("cooldown")),
            "running": int(row.get("running", 0)),
            "waiting": int(row.get("waiting", 0)),
            "tps": row.get("tps"),
        })

    running_sum = sum(g["running"] for g in gateway_items if g["ok"])
    waiting_sum = sum(g["waiting"] for g in gateway_items if g["ok"])
    tps_values = [g["tps"] for g in gateway_items if g["tps"] is not None]
    rpm_util = round(realtime_rpm / total_rpm_limit, 4) if (realtime_rpm is not None and total_rpm_limit) else None

    cluster_models = []
    output_traces_by_model = {m["name"]: m.get("output_traces", m["attr_traces"]) for m in models}
    for name in sorted(set(cluster_rows) | set(cluster_dist_rows)):
        out_traces = int(output_traces_by_model.get(name, 0))
        dist = cluster_dist_rows.get(name, {})
        if dist:
            landed = out_traces
            pending = min(int(dist.get("pending", 0)), landed)
            handled = landed - pending
        else:
            landed = out_traces
            handled = out_traces
            pending = 0
        cluster_models.append({
            "name": name,
            "traces": handled,
            "output_traces": landed,
            "pending": pending,
        })
    cluster_traces = sum(m["traces"] for m in cluster_models)
    cluster_pending = sum(m["pending"] for m in cluster_models)

    return {
        "available": True,
        "mode": meta["mode"],
        "ok": meta["ok"],
        "error": meta["error"],
        "input_error": meta["input_error"],
        "updated_at": _to_iso(meta["updated_at"]),
        "last_success": _to_iso(meta["last_success"]),
        "input_updated_at": _to_iso(meta["input_updated_at"]),
        "total": total,
        "attr": attr_total,
        "compact": compact_total,
        "input_sessions": input_sessions,
        "input_traces": input_traces,
        "attr_sessions": attr_sessions,
        "attr_traces": attr_traces,
        "remaining_sessions": remaining_sessions,
        "remaining_traces": remaining_traces,
        "remaining": remaining,
        "progress": (attr_traces / input_traces) if input_traces else None,
        "session_progress": (attr_sessions / input_sessions) if input_sessions else None,
        "rates": {
            "attr": a_rate,
            "compact": c_rate,
            "window_seconds": int(a_span) if a_span else None,
            "parts_attr": parts_attr_rate,
            "parts_compact": parts_compact_rate,
            "parts_window_seconds": parts_span,
            "realtime_rpm": realtime_rpm,
            "rpm_window_seconds": rpm_span,
            "active_writers": meta["active_writers"],
            "newest_part_age_s": meta["newest_part_age_s"],
        },
        "eta_minutes": eta,
        "queue": {
            **queue,
            "locks": locks,
            "active_replicas": active_replicas,
            "eta_minutes": queue_eta,
            "updated_at": _to_iso(queue.get("updated_at")),
        },
        "models": models,
        "lost_user": lost_user,
        "cluster": {
            "traces": cluster_traces,
            "pending": cluster_pending,
            "models": cluster_models,
        },
        "gateways": {
            "count": total_gw,
            "healthy": healthy_count,
            "realtime_rpm": realtime_rpm,
            "rpm_method": "parts_estimate",
            "rpm_window_seconds": rpm_span,
            "rpm_limit": total_rpm_limit,
            "rpm_source": total_rpm_source,
            "rpm_utilization": rpm_util,
            "parts_attr_rate": parts_attr_rate,
            "parts_compact_rate": parts_compact_rate,
            "active_writers": meta["active_writers"],
            "newest_part_age_s": meta["newest_part_age_s"],
            "active_replicas": active_replicas,
            "control": {
                "model_requests": control.get("modelRequests"),
                "concurrency": control.get("concurrency"),
                "task_concurrency": control.get("taskConcurrency"),
                "heavy_concurrency": control.get("heavyConcurrency"),
                "heavy_model_requests": control.get("heavyModelRequests"),
                "compact_backlog": control.get("compactBacklog"),
                "unit_concurrency": control.get("unitConcurrency"),
                "chunk_cases": control.get("chunkCases"),
                "paused": bool(control.get("paused", False)),
                "auto_tune_at": rpm_limit_info.get("updated_at"),
                "rpm_limit": rpm_limit_info.get("rpm"),
                "target_rpm": rpm_limit_info.get("target_rpm"),
                "rpm_source": "runtime" if rpm_limit_info.get("rpm") else "none",
                "permits": rpm_limit_info.get("permits"),
            },
            "running": running_sum,
            "waiting": waiting_sum,
            "output_tps": round(sum(tps_values), 1) if tps_values else None,
            "items": gateway_items,
        },
        "history": [[round(p["t"]), p["a"], p["c"]] for p in history],
        "rpm_history": [[round(p["t"]), p["rpm"], p["pa"], p["pc"]] for p in rpm_history],
    }


def start(cache_dir: str | Path, overrides: dict | None = None,
          persist_path: str | Path | None = None) -> bool:
    """Configure and launch background speed polling if the AIME pipeline is reachable."""
    global _STARTED, _CACHE_FILE, _PERSIST_FILE, _CONFIG, _IDS_DIR
    if os.environ.get("EVAL_STORAGE_BACKEND", "").strip().lower() in ("pg", "postgres", "postgresql"):
        with _LOCK:
            _STARTED = True
            _CONFIG = load_config(overrides)
            _STATE["mode"] = "pg"
            _STATE["available"] = True
            _STATE["ok"] = True
            _STATE["error"] = ""
        return True
    with _LOCK:
        if _STARTED:
            return _STATE["available"]
        _STARTED = True
        _CONFIG = load_config(overrides)
        mode, available, reason = detect_mode(_CONFIG)
        _STATE["mode"] = mode
        _STATE["available"] = available
        _STATE["error"] = "" if available else reason
        _CACHE_FILE = Path(cache_dir) / "speed_stats.json"
        _PERSIST_FILE = Path(persist_path) if persist_path else None
        # Trace 键索引按文件落盘：容器重建丢掉 /opt 时不必重扫 61 GB 输入。
        base = _PERSIST_FILE.parent if _PERSIST_FILE else Path(cache_dir)
        _IDS_DIR = base / "speed_input_ids"
        _EVAL_IDS_CACHE["sig"] = None
        _EVAL_IDS_CACHE["ids"] = {}
    if not available:
        return False
    candidates = []
    for p in (_CACHE_FILE, _PERSIST_FILE):
        if p and p.is_file():
            try:
                candidates.append((p.stat().st_mtime, p))
            except OSError:
                pass
    candidates.sort(key=lambda item: item[0], reverse=True)
    loaded = False
    for _, src in candidates:
        if _load_stats(src):
            loaded = True
            if src != _CACHE_FILE and _CACHE_FILE:
                try:
                    _CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(src, _CACHE_FILE)
                except OSError:
                    pass
            break
    if not loaded:
        _load_stats()
    threading.Thread(target=_output_loop, name="speed-output", daemon=True).start()
    threading.Thread(target=_input_loop, name="speed-input", daemon=True).start()
    return True


def reset_for_test(cache_dir: str | Path | None = None, overrides: dict | None = None) -> None:
    """Reset module state for isolated unit tests."""
    global _STARTED, _CACHE_FILE, _CONFIG, _IDS_DIR, _PG_AB_HAS_EVAL_TYPE
    with _PG_INTERNAL_CACHE_LOCK:
        _PG_INTERNAL_CACHE["ts"] = 0.0
        _PG_INTERNAL_CACHE["payload"] = None
        _IE_LIMITS_CACHE["ts"] = 0.0
        _IE_LIMITS_CACHE["data"] = None
        _IE_INF_HIST.clear()
        _PG_AB_HAS_EVAL_TYPE = None
    with _LOCK:
        _STARTED = False
        _CONFIG = load_config(overrides)
        mode, available, reason = detect_mode(_CONFIG)
        _CACHE_FILE = Path(cache_dir) / "speed_stats.json" if cache_dir else None
        _IDS_DIR = Path(cache_dir) / "speed_input_ids" if cache_dir else None
        _EVAL_IDS_CACHE["sig"] = None
        _EVAL_IDS_CACHE["ids"] = {}
        _STATE.update({
            "available": available,
            "mode": mode,
            "ok": False,
            "error": "" if available else reason,
            "input_error": "",
            "updated_at": None,
            "last_success": None,
            "input_updated_at": None,
            "input_total": None,
            "models": {},
            "output_key_stats": {},
            "keys_sig": "",
            "input": {},
            "input_files": {},
            "input_ids": {},
            "output_files": {},
            "lost_user": {"input_sessions": 0, "input_traces": 0, "attr_sessions": 0, "attr_traces": 0, "attr_items": 0},
            "gateways": {},
            "gateway_prev": {},
            "control": {},
            "rpm_limit_info": {},
            "cluster": {},
            "cluster_stats": {},
            "cluster_files": {},
            "cluster_output_sig": "",
            "cluster_updated_at": 0,
            "queue": {},
            "queue_history": collections.deque(),
            "locks": [],
            "part_files": {},
            "parts_seeded": False,
            "parts_seeded_at": 0.0,
            "part_events": collections.deque(),
            "active_writers": 0,
            "newest_part_age_s": None,
            "history": collections.deque(),
            "rpm_history": collections.deque(),
        })
