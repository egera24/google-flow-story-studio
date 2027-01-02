#!/usr/bin/env python3
"""
Google Flow Story Studio — Ledger-Safe Episode Housekeeping CLI

Enforces the clean 5-folder episode layout without breaking gate_status.json hashes:
  episodes/<epXX>/
    ├── episode.json, gate_status.json, gate_history.jsonl, QC_REPORT.md,
    │   visual_facts.json, alignment_facts.json, visual_qc_result.json,
    │   generation_log.jsonl, qa_metrics.json, telemetry_scorecard.json, TELEMETRY_SCORECARD.md
    ├── images/           ONLY final scene_01..NN.jpg (plus any active statePlates already bound in episode.json)
    ├── audio/            ONLY final scene_01..NN.mp3
    ├── plates/           2K intra-episode statePlates (for new episodes)
    ├── _wide_2k_sources/ 2K uncropped wide_2k_crop source masters (_sXX_wide_2k.jpg)
    └── _qa/              Regenerable QA sheets, schema, _qa_preview.mp3 (prunable post-export)

Modes:
  status   — Report loose QA files, _wide_2k clutter, obsolete leftovers, and _qa/ size
  organize — Idempotently move QA sheets -> _qa/, _wide_2k -> _wide_2k_sources/, stash obsolete files -> _trash/
  clean-qa — Prune regenerable _qa/ cache (requires video_qa PASS in gate_status.json unless --force)

Usage:
  python housekeep_episode.py <project_dir> <ep01|ep02|all> --mode {status,organize,clean-qa} [--dry-run] [--force]
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

QA_ROOT_PATTERNS = (
    re.compile(r"^_anchors_(cast|sets)\.jpg$", re.IGNORECASE),
    re.compile(r"^_contact_sheet_.*\.jpg$", re.IGNORECASE),
    re.compile(r"^_detail_crops_.*\.jpg$", re.IGNORECASE),
    re.compile(r"^_scale_check_.*\.jpg$", re.IGNORECASE),
    re.compile(r"^_expected_facts_schema_.*\.json$", re.IGNORECASE),
)
QA_AUDIO_FILES = ("_qa_preview.mp3", "_qa_preview_map.json")
WIDE_2K_PATTERN = re.compile(r"^_s\d+_wide_2k\.(jpg|jpeg|png)$", re.IGNORECASE)
OBSOLETE_IMAGE_PATTERNS = (
    re.compile(r"^_anchors_sheet\.jpg$", re.IGNORECASE),
)
OBSOLETE_DOC_PATTERNS = (
    re.compile(r"^HANDOFF.*\.md$", re.IGNORECASE),
    re.compile(r"^(CONTINUITY_AUDIT|JAR_AUDIT|MASTER_QC_REPORT)\.md$", re.IGNORECASE),
)


def _load_json(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _referenced_paths(project_dir: Path, ep_dir: Path) -> set[Path]:
    """Return all resolved file paths referenced by episode.json or gate_status.json (never move/delete!)."""
    refs: set[Path] = set()
    ep = _load_json(ep_dir / "episode.json") or {}
    for sc in ep.get("scenes", []) if isinstance(ep.get("scenes"), list) else []:
        for k in ("image", "audio"):
            v = sc.get(k)
            if v:
                refs.add((project_dir / str(v)).resolve())
    sp = ep.get("statePlates")
    sp_vals = sp.values() if isinstance(sp, dict) else (sp if isinstance(sp, list) else [])
    for item in sp_vals:
        if isinstance(item, dict) and item.get("localImage"):
            refs.add((project_dir / str(item["localImage"])).resolve())
    gs = _load_json(ep_dir / "gate_status.json") or {}
    for gdata in (gs.get("gates") or {}).values():
        if isinstance(gdata, dict):
            for k in ("report", "qc_json"):
                v = gdata.get(k)
                if v:
                    refs.add((project_dir / str(v)).resolve())
    return refs


def _stash_file(project_dir: Path, ep_id: str, file_path: Path, reason: str, dry_run: bool) -> str:
    """Stash an image/file safely into _trash/<epXX>/ via flow_trash.py (or move non-images)."""
    if dry_run:
        return f"[DRY-RUN STASH] {file_path.name} -> _trash/{ep_id}/ ({reason})"
    trash_script = Path(__file__).resolve().parent / "flow_trash.py"
    if file_path.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp") and trash_script.exists():
        res = subprocess.run(
            [
                sys.executable,
                str(trash_script),
                str(project_dir),
                "stash",
                str(file_path),
                "--episode",
                ep_id,
                "--action",
                "housekeep",
                "--resolution",
                "1k",
                "--reason",
                reason,
            ],
            capture_output=True,
            text=True,
        )
        if res.returncode == 0:
            return res.stdout.strip() or f"[STASHED] {file_path.name}"
    # Fallback for non-image obsolete docs (e.g. HANDOFF.md) -> _trash/<epXX>/
    dst_dir = project_dir / "_trash" / ep_id
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst = dst_dir / file_path.name
    if dst.exists():
        dst = dst_dir / f"{file_path.stem}_{reason}{file_path.suffix}"
    shutil.move(str(file_path), str(dst))
    return f"[TRASH:MOVED] {file_path.name} -> _trash/{ep_id}/{dst.name}"


def _move_file(src: Path, dst: Path, dry_run: bool) -> str:
    if dry_run:
        return f"[DRY-RUN MOVE] {src.name} -> {dst.parent.name}/{dst.name}"
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dst))
    return f"[MOVED] {src.name} -> {dst.parent.name}/{dst.name}"


def _dir_size_mb(p: Path) -> float:
    if not p.exists():
        return 0.0
    total = sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
    return total / (1024 * 1024)


def inspect_episode(project_dir: Path, ep_id: str) -> dict:
    ep_dir = project_dir / "episodes" / ep_id
    refs = _referenced_paths(project_dir, ep_dir)

    qa_root_loose: list[Path] = []
    obsolete_images: list[Path] = []
    obsolete_docs: list[Path] = []
    lock_files: list[Path] = []

    for f in sorted(ep_dir.iterdir()):
        if not f.is_file():
            continue
        if f.resolve() in refs:
            continue
        if any(pat.match(f.name) for pat in QA_ROOT_PATTERNS):
            qa_root_loose.append(f)
        elif any(pat.match(f.name) for pat in OBSOLETE_IMAGE_PATTERNS):
            obsolete_images.append(f)
        elif any(pat.match(f.name) for pat in OBSOLETE_DOC_PATTERNS):
            obsolete_docs.append(f)
        elif f.name.endswith(".lock") and f.stat().st_size == 0:
            lock_files.append(f)

    qa_audio_loose: list[Path] = []
    audio_dir = ep_dir / "audio"
    if audio_dir.exists():
        for name in QA_AUDIO_FILES:
            p = audio_dir / name
            if p.exists() and p.is_file() and p.resolve() not in refs:
                qa_audio_loose.append(p)

    wide_2k_loose: list[Path] = []
    legacy_wide_dir = ep_dir / "images" / "_wide_2k_sources"
    img_dir = ep_dir / "images"
    if img_dir.exists():
        for f in sorted(img_dir.iterdir()):
            if f.is_file() and WIDE_2K_PATTERN.match(f.name) and f.resolve() not in refs:
                wide_2k_loose.append(f)

    unreferenced_plates: list[Path] = []
    plates_dir = ep_dir / "plates"
    if plates_dir.exists():
        for f in sorted(plates_dir.iterdir()):
            if f.is_file() and f.resolve() not in refs:
                unreferenced_plates.append(f)

    return {
        "ep_dir": ep_dir,
        "qa_root_loose": qa_root_loose,
        "qa_audio_loose": qa_audio_loose,
        "wide_2k_loose": wide_2k_loose,
        "legacy_wide_dir": legacy_wide_dir if legacy_wide_dir.exists() else None,
        "obsolete_images": obsolete_images,
        "obsolete_docs": obsolete_docs,
        "unreferenced_plates": unreferenced_plates,
        "lock_files": lock_files,
        "qa_dir_mb": _dir_size_mb(ep_dir / "_qa"),
    }


def run_episode(project_dir: Path, ep_id: str, mode: str, dry_run: bool, force: bool) -> int:
    info = inspect_episode(project_dir, ep_id)
    ep_dir: Path = info["ep_dir"]
    print(f"=== Housekeeping ({mode}): {project_dir.name} / {ep_id} ===")

    if mode == "status":
        print(f"  Loose QA sheets in root:      {len(info['qa_root_loose'])}")
        print(f"  Loose QA audio previews:      {len(info['qa_audio_loose'])}")
        print(f"  Loose _wide_2k in images/:    {len(info['wide_2k_loose'])}")
        print(f"  Legacy images/_wide_2k_src:   {'YES' if info['legacy_wide_dir'] else 'no'}")
        print(f"  Unreferenced plates/:         {len(info['unreferenced_plates'])}")
        print(f"  Obsolete images/docs/locks:   {len(info['obsolete_images'])} img, {len(info['obsolete_docs'])} doc, {len(info['lock_files'])} lock")
        print(f"  Current _qa/ cache size:      {info['qa_dir_mb']:.2f} MB")
        return 0

    if mode == "organize":
        qa_dir = ep_dir / "_qa"
        w2k_dir = ep_dir / "_wide_2k_sources"
        actions = 0

        for f in info["qa_root_loose"]:
            print(" ", _move_file(f, qa_dir / f.name, dry_run))
            actions += 1
        for f in info["qa_audio_loose"]:
            print(" ", _move_file(f, qa_dir / f.name, dry_run))
            actions += 1
        for f in info["wide_2k_loose"]:
            print(" ", _move_file(f, w2k_dir / f.name, dry_run))
            actions += 1
        if info["legacy_wide_dir"]:
            leg = info["legacy_wide_dir"]
            for f in sorted(leg.iterdir()):
                if f.is_file():
                    print(" ", _move_file(f, w2k_dir / f.name, dry_run))
                    actions += 1
            if not dry_run and leg.exists() and not any(leg.iterdir()):
                leg.rmdir()
                print("  [RMDIR] images/_wide_2k_sources (empty)")
        for f in info["obsolete_images"]:
            print(" ", _stash_file(project_dir, ep_id, f, "obsolete_qa_sheet", dry_run))
            actions += 1
        for f in info["unreferenced_plates"]:
            print(" ", _stash_file(project_dir, ep_id, f, "unreferenced_plate", dry_run))
            actions += 1
        if not dry_run and (ep_dir / "plates").exists() and not any((ep_dir / "plates").iterdir()):
            (ep_dir / "plates").rmdir()
            print("  [RMDIR] plates/ (empty)")
        for f in info["obsolete_docs"]:
            print(" ", _stash_file(project_dir, ep_id, f, "obsolete_doc", dry_run))
            actions += 1
        for f in info["lock_files"]:
            if dry_run:
                print(f"  [DRY-RUN REMOVE] {f.name} (0-byte lockfile)")
            else:
                f.unlink()
                print(f"  [REMOVED] {f.name} (0-byte lockfile)")
            actions += 1

        if actions == 0:
            print("  Already clean (0 actions needed).")
        return 0

    if mode == "clean-qa":
        qa_dir = ep_dir / "_qa"
        if not qa_dir.exists():
            print("  No _qa/ cache directory present.")
            return 0
        gs = _load_json(ep_dir / "gate_status.json") or {}
        video_passed = bool(((gs.get("gates") or {}).get("video_qa") or {}).get("passed"))
        if not video_passed and not force:
            print("  [BLOCKED] Refusing to prune _qa/ before video_qa PASS (pass --force to override).")
            return 1
        mb = _dir_size_mb(qa_dir)
        if dry_run:
            print(f"  [DRY-RUN PRUNE] Would remove {qa_dir} ({mb:.2f} MB)")
        else:
            shutil.rmtree(qa_dir)
            print(f"  [PRUNED] Removed {qa_dir} ({mb:.2f} MB reclaimed)")
        return 0

    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="Ledger-safe episode housekeeping for Google Flow Story Studio.")
    p.add_argument("project_dir", type=Path)
    p.add_argument("episode", help="Episode id (e.g. ep02) or 'all'")
    p.add_argument("--mode", choices=["status", "organize", "clean-qa"], default="status")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--force", action="store_true")
    args = p.parse_args()

    eps_root = args.project_dir / "episodes"
    if args.episode == "all":
        ep_ids = sorted(d.name for d in eps_root.iterdir() if d.is_dir() and re.match(r"^ep\d+$", d.name))
    else:
        ep_ids = [args.episode]

    rc = 0
    for ep_id in ep_ids:
        rc = max(rc, run_episode(args.project_dir, ep_id, args.mode, args.dry_run, args.force))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
