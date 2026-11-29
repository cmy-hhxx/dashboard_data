#!/usr/bin/env python3
"""Resumable `0_litefusion_data` -> 5003 Data Core (`POST /api/v1/data-core/inputs`) ingestor.

Supports `.jsonl`, `.jsonl.gz`, and `.jsonl.zst` files with per-file `(size, mtime_ns, offset)`
state tracking so interrupted runs resume cleanly without resending already-ingested lines.
"""

from __future__ import annotations

import argparse
import gzip
import io
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_SOURCE_DIR = "/mnt/aime_eval_ssd/0_litefusion_data"
DEFAULT_DATA_ROOT = "/mnt/aime_eval_ssd/1_aime"
DEFAULT_STATE_FILE = "/mnt/aime_eval_ssd/code/3_scripts/cache/ingest_litefusion_state.json"


def resolve_data_core_url(explicit: str | None, data_root: str) -> str:
    if explicit:
        return explicit.rstrip("/")
    ep_path = Path(data_root) / ".runtime" / "pg_endpoint.json"
    if ep_path.is_file():
        try:
            ep = json.loads(ep_path.read_text(encoding="utf-8"))
            host = str(ep.get("host") or "").strip()
            if host:
                port = int(os.environ.get("DATA_CORE_PORT") or 5003)
                return f"http://{host}:{port}"
        except Exception:  # noqa: BLE001
            pass
    return os.environ.get("DATA_CORE_URL", "http://127.0.0.1:5003").rstrip("/")


def post_inputs_batch(
    base_url: str,
    *,
    model: str,
    source: str,
    records: list[dict[str, Any]],
    fallback_day: str | None = None,
    token: str | None = None,
    timeout: int = 120,
) -> dict[str, Any]:
    url = f"{base_url}/api/v1/data-core/inputs"
    payload: dict[str, Any] = {
        "model": model,
        "source": source,
        "records": records,
        "validate": True,
    }
    if fallback_day:
        payload["fallback_day"] = fallback_day
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    headers = {"Content-Type": "application/json; charset=utf-8", "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8")).get("data") or {}
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")[:400]
        raise RuntimeError(f"POST {url} HTTP {exc.code}: {err_body}") from exc


def _open_jsonl_stream(path: Path):
    name = path.name.lower()
    if name.endswith(".gz"):
        return gzip.open(path, "rb")
    if name.endswith(".zst"):
        import zstandard as zstd

        fh = path.open("rb")
        dctx = zstd.ZstdDecompressor()
        reader = dctx.stream_reader(fh)
        return io.BufferedReader(reader)
    return path.open("rb", buffering=4 << 20)


def discover_files(source_dir: Path) -> list[Path]:
    if source_dir.is_file():
        return [source_dir]
    if not source_dir.is_dir():
        return []
    files: list[Path] = []
    for ext in ("*.jsonl", "*.jsonl.gz", "*.jsonl.zst"):
        files.extend(source_dir.rglob(ext))
    return sorted(set(files))


def infer_model_from_path(path: Path, explicit_model: str | None) -> str:
    if explicit_model:
        return explicit_model
    parts = [p for p in path.parts]
    for cand in ("aime_expert", "aime_fast"):
        if cand in parts or cand in path.name:
            return cand
    raise ValueError(f"Cannot infer model from {path}; pass --model explicitly")


def load_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def run_ingest(args: argparse.Namespace) -> dict[str, Any]:
    src_path = Path(args.source_dir)
    state_path = Path(args.state_file)
    state = load_state(state_path)
    base_url = resolve_data_core_url(args.data_core_url, args.data_root)
    token = args.token or os.environ.get("DATA_CORE_TOKEN") or os.environ.get("DATA_CORE_API_TOKEN") or ""
    batch_size = max(1, min(int(args.batch_size), 500))
    files = discover_files(src_path)

    totals = {"files": len(files), "scanned": 0, "inserted": 0, "deduplicated": 0, "rejected": 0, "parse_errors": 0}
    remaining = int(args.limit) if args.limit and args.limit > 0 else None

    for fpath in files:
        if remaining is not None and remaining <= 0:
            break
        st = fpath.stat()
        key = str(fpath)
        fstate = state.get(key) if isinstance(state.get(key), dict) else {}
        is_plain = fpath.name.lower().endswith(".jsonl")
        if fstate.get("size") == st.st_size and fstate.get("mtime_ns") == st.st_mtime_ns and fstate.get("done"):
            continue
        start_offset = int(fstate.get("offset") or 0) if (is_plain and fstate.get("inode") == st.st_ino and st.st_size >= int(fstate.get("offset") or 0)) else 0
        start_line = 0 if is_plain else int(fstate.get("line") or 0)
        if not is_plain and fstate.get("size") != st.st_size:
            start_line = 0

        model = infer_model_from_path(fpath, args.model)
        batch: list[dict[str, Any]] = []
        last_offset = start_offset
        line_no = 0

        def flush() -> None:
            nonlocal batch
            if not batch:
                return
            if args.dry_run:
                totals["inserted"] += len(batch)
            else:
                res = post_inputs_batch(
                    base_url,
                    model=model,
                    source=args.source,
                    records=batch,
                    fallback_day=args.fallback_day,
                    token=token or None,
                )
                totals["inserted"] += int(res.get("inserted") or 0)
                totals["deduplicated"] += int(res.get("deduplicated") or 0)
                totals["rejected"] += int(res.get("rejected") or 0)
            batch = []

        with _open_jsonl_stream(fpath) as fh:
            if is_plain and start_offset > 0:
                fh.seek(start_offset)
            while True:
                raw = fh.readline()
                if not raw:
                    break
                if is_plain and not raw.endswith(b"\n"):
                    break
                line_no += 1
                if not is_plain and line_no <= start_line:
                    continue
                if is_plain:
                    last_offset = fh.tell()
                if not raw.strip():
                    continue
                totals["scanned"] += 1
                try:
                    rec = json.loads(raw.decode("utf-8", errors="replace"))
                except ValueError:
                    totals["parse_errors"] += 1
                    continue
                if not isinstance(rec, dict):
                    totals["parse_errors"] += 1
                    continue
                batch.append(rec)
                if remaining is not None:
                    remaining -= 1
                if len(batch) >= batch_size or (remaining is not None and remaining <= 0):
                    flush()
                    if not args.dry_run:
                        state[key] = {
                            "inode": st.st_ino,
                            "size": st.st_size,
                            "mtime_ns": st.st_mtime_ns,
                            "offset": last_offset,
                            "line": line_no,
                            "done": False,
                        }
                        save_state(state_path, state)
                if remaining is not None and remaining <= 0:
                    break
            flush()

        if not args.dry_run and (remaining is None or remaining > 0):
            state[key] = {
                "inode": st.st_ino,
                "size": st.st_size,
                "mtime_ns": st.st_mtime_ns,
                "offset": last_offset,
                "line": line_no,
                "done": True,
            }
            save_state(state_path, state)

    return totals


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Resumable 0_litefusion_data -> 5003 Data Core ingestor")
    ap.add_argument("--source-dir", default=DEFAULT_SOURCE_DIR)
    ap.add_argument("--data-root", default=DEFAULT_DATA_ROOT)
    ap.add_argument("--state-file", default=DEFAULT_STATE_FILE)
    ap.add_argument("--model", default=None, help="Explicit model name (auto-inferred if path contains aime_expert/aime_fast)")
    ap.add_argument("--source", default="prelaunch")
    ap.add_argument("--fallback-day", default=None)
    ap.add_argument("--data-core-url", default=None)
    ap.add_argument("--token", default=None)
    ap.add_argument("--batch-size", type=int, default=200)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--once", action="store_true", help="Compatibility flag (single pass)")
    args = ap.parse_args(argv)

    summary = run_ingest(args)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
