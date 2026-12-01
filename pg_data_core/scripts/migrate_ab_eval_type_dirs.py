#!/usr/bin/env python3
"""Migrate legacy AB cold-data directories into `ab_test/<model>/<eval_type>/<YYYY>/...`.

Usage:
  PYTHONPATH=/opt/pg_data_core python3 -m pg_data_core.scripts.migrate_ab_eval_type_dirs --dry-run
  PYTHONPATH=/opt/pg_data_core python3 -m pg_data_core.scripts.migrate_ab_eval_type_dirs --apply
"""

from __future__ import annotations

import argparse
import re
import shutil
from pathlib import Path

from pg_data_core.config import load_config
from pg_data_core.db import Database

# Matches legacy: ab_test/<model>/<4-digit-year>/<rest>
_LEGACY_AB_PATH_RE = re.compile(r"^ab_test/([^/]+)/(\d{4})/(.+)$")


def _rewrite_rel_path(rel_path: str, eval_type: str) -> str | None:
    m = _LEGACY_AB_PATH_RE.match(rel_path.strip("/"))
    if not m:
        return None
    model, year, rest = m.group(1), m.group(2), m.group(3)
    return f"ab_test/{model}/{eval_type}/{year}/{rest}"


def migrate(*, apply: bool = False, default_eval_type: str = "rsi") -> dict[str, int]:
    cfg = load_config()
    db = Database(cfg)
    data_root = Path(cfg.data_root)
    stats = {
        "pack_files_planned": 0,
        "pack_files_updated": 0,
        "cluster_dirs_planned": 0,
        "cluster_dirs_updated": 0,
        "dirs_moved": 0,
        "files_moved": 0,
    }

    try:
        with db.transaction() as conn:
            # Map round_key -> eval_type (fallback to default_eval_type)
            round_rows = conn.execute(
                "SELECT round_id, round_key, model, COALESCE(NULLIF(eval_type, ''), %s) AS eval_type FROM public.ab_rounds",
                (default_eval_type,),
            ).fetchall()
            et_by_round_key = {str(r["round_key"]): str(r["eval_type"]) for r in round_rows}
            et_by_round_id = {int(r["round_id"]): str(r["eval_type"]) for r in round_rows}

            # 1. Plan & migrate pack_files (domain = 'ab')
            pf_rows = conn.execute(
                "SELECT file_id, model, rel_path FROM public.pack_files WHERE domain = 'ab' ORDER BY file_id ASC"
            ).fetchall()
            pf_plan: list[tuple[int, str, str]] = []
            for row in pf_rows:
                old_rel = str(row["rel_path"] or "")
                m = _LEGACY_AB_PATH_RE.match(old_rel.strip("/"))
                if not m:
                    continue
                round_key = m.group(3).split("/", 1)[0]
                et = et_by_round_key.get(round_key, default_eval_type)
                new_rel = _rewrite_rel_path(old_rel, et)
                if new_rel and new_rel != old_rel:
                    pf_plan.append((int(row["file_id"]), old_rel, new_rel))
            stats["pack_files_planned"] = len(pf_plan)

            # 2. Plan & migrate ab_candidates.cluster_rel_dir
            cand_rows = conn.execute(
                """
                SELECT candidate_id, round_id, cluster_rel_dir
                FROM public.ab_candidates
                WHERE cluster_rel_dir IS NOT NULL AND cluster_rel_dir <> ''
                ORDER BY candidate_id ASC
                """
            ).fetchall()
            cand_plan: list[tuple[int, str, str]] = []
            for row in cand_rows:
                old_rel = str(row["cluster_rel_dir"] or "")
                et = et_by_round_id.get(int(row["round_id"]), default_eval_type)
                new_rel = _rewrite_rel_path(old_rel, et)
                if new_rel and new_rel != old_rel:
                    cand_plan.append((int(row["candidate_id"]), old_rel, new_rel))
            stats["cluster_dirs_planned"] = len(cand_plan)

            # 3. Also detect any legacy on-disk year folders under ab_test/<model>/<YYYY>
            disk_dir_plan: list[tuple[Path, Path]] = []
            ab_root = data_root / "ab_test"
            if ab_root.is_dir():
                for model_dir in sorted(ab_root.iterdir()):
                    if not model_dir.is_dir() or model_dir.name.startswith("."):
                        continue
                    for sub in sorted(model_dir.iterdir()):
                        if sub.is_dir() and re.fullmatch(r"\d{4}", sub.name):
                            for round_dir in sorted(sub.iterdir()):
                                if not round_dir.is_dir():
                                    continue
                                et = et_by_round_key.get(round_dir.name, default_eval_type)
                                dst = model_dir / et / sub.name / round_dir.name
                                disk_dir_plan.append((round_dir, dst))

            print(
                f"[migrate_ab_eval_type_dirs] mode={'APPLY' if apply else 'DRY-RUN'} "
                f"data_root={data_root} pack_files={len(pf_plan)} cluster_dirs={len(cand_plan)} disk_rounds={len(disk_dir_plan)}"
            )
            for src, dst in disk_dir_plan:
                print(f"  [DIR] {src.relative_to(data_root)} -> {dst.relative_to(data_root)}")
            for fid, old_rel, new_rel in pf_plan[:20]:
                print(f"  [PACK #{fid}] {old_rel} -> {new_rel}")
            if len(pf_plan) > 20:
                print(f"  ... ({len(pf_plan) - 20} more pack_files)")
            for cid, old_rel, new_rel in cand_plan[:20]:
                print(f"  [CLUSTER #{cid}] {old_rel} -> {new_rel}")

            if not apply:
                return stats

            # Move directories first (preserve all files atomically on same FS)
            for src, dst in disk_dir_plan:
                if not src.exists():
                    continue
                if dst.exists():
                    raise RuntimeError(f"Destination already exists, aborting to avoid overwrite: {dst}")
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dst))
                stats["dirs_moved"] += 1

            # Move any individual pack files not covered by round dirs above
            for _fid, old_rel, new_rel in pf_plan:
                src = data_root / old_rel
                dst = data_root / new_rel
                if src.is_file() and not dst.exists():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(src), str(dst))
                    stats["files_moved"] += 1

            # Clean up now-empty legacy <YYYY> directories
            if ab_root.is_dir():
                for model_dir in sorted(ab_root.iterdir()):
                    if not model_dir.is_dir():
                        continue
                    for sub in sorted(model_dir.iterdir()):
                        if sub.is_dir() and re.fullmatch(r"\d{4}", sub.name):
                            try:
                                sub.rmdir()
                            except OSError:
                                pass

            # Update PG paths transactionally
            for fid, _old_rel, new_rel in pf_plan:
                conn.execute(
                    "UPDATE public.pack_files SET rel_path = %s, updated_at = now() WHERE file_id = %s",
                    (new_rel, fid),
                )
                stats["pack_files_updated"] += 1

            for cid, _old_rel, new_rel in cand_plan:
                conn.execute(
                    "UPDATE public.ab_candidates SET cluster_rel_dir = %s WHERE candidate_id = %s",
                    (new_rel, cid),
                )
                stats["cluster_dirs_updated"] += 1

        return stats
    finally:
        db.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Migrate legacy ab_test/<model>/<YYYY>/ dirs into <eval_type>/")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--dry-run", action="store_true", help="Preview planned directory & PG path updates")
    group.add_argument("--apply", action="store_true", help="Execute migration and update PG")
    parser.add_argument("--default-eval-type", default="rsi", help="Fallback eval_type for unmapped legacy dirs")
    args = parser.parse_args()
    res = migrate(apply=args.apply, default_eval_type=args.default_eval_type)
    print(f"[migrate_ab_eval_type_dirs] done: {res}")


if __name__ == "__main__":
    main()
