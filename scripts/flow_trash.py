"""
Google Flow Story Studio — Standardized Local `_trash/` Image Archive (v6)
Preserves rejected, superseded, or pre-delete Google Flow rendered images inside
`<project_dir>/_trash/` with shallow 1-level organization (`00_anchors/`, `epXX/`,
`_misc/`), self-describing collision-proof filenames, optional SHA-256 dedup,
and an append-only `_trash/trash_index.jsonl` manifest.

Usage:
    python flow_trash.py <project_dir> stash <file_path> --episode ep01 --scene 4 \\
        --action generate --resolution 1k --attempt 1 --reason flow_delete
    python flow_trash.py <project_dir> stash <file_path> --anchor PLATE_Prep_Counter \\
        --action generate --resolution 2k --attempt 1 --reason superseded
    python flow_trash.py <project_dir> list [--episode ep01] [--scene 4] [--anchor PLATE_...]
    python flow_trash.py <project_dir> stats
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timezone
import hashlib
import json
import re
import shutil
import sys
import unicodedata
from pathlib import Path

TRASH_DIR_NAME = "_trash"
INDEX_FILE_NAME = "trash_index.jsonl"
ANCHORS_SUBDIR = "00_anchors"
MISC_SUBDIR = "_misc"

ACTION_SHORT_MAP: dict[str, str] = {
    "generate": "gen",
    "gen": "gen",
    "flow_local_edit": "edit",
    "local_edit": "edit",
    "edit": "edit",
    "crop_2k": "wide2k",
    "wide_2k": "wide2k",
    "wide2k": "wide2k",
    "superseded": "superseded",
    "keep_best": "keepbest",
    "legacy": "legacy",
    "legacy_backup": "legacy",
}


def trash_root(project_dir: Path) -> Path:
    return project_dir / TRASH_DIR_NAME


def index_path(project_dir: Path) -> Path:
    return trash_root(project_dir) / INDEX_FILE_NAME


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _sanitize_slug(raw: str, max_len: int = 48) -> str:
    text = unicodedata.normalize("NFKD", str(raw or "")).encode("ascii", "ignore").decode("ascii")
    cleaned = re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_")
    cleaned = re.sub(r"_{2,}", "_", cleaned)
    if not cleaned:
        return "item"
    return cleaned[:max_len].rstrip("_") or "item"


def _normalize_episode_id(ep_id: str) -> str:
    s = str(ep_id or "").strip().lower()
    m = re.match(r"^(?:ep)?(\d+)$", s)
    if m:
        return f"ep{int(m.group(1)):02d}"
    return _sanitize_slug(s, max_len=20).lower()


def _detect_season(project_dir: Path, override: int | None = None) -> int:
    if override is not None:
        return max(1, int(override))
    cfg_path = project_dir / "story_config.json"
    if cfg_path.exists():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            fw = cfg.get("flowWorkspace") if isinstance(cfg.get("flowWorkspace"), dict) else {}
            if fw.get("season") is not None:
                return max(1, int(fw["season"]))
            sub = str(cfg.get("subtitle") or "")
            m = re.search(r"season\s*(\d+)", sub, re.IGNORECASE)
            if m:
                return max(1, int(m.group(1)))
        except Exception:
            pass
    m_dir = re.search(r"season[_\-\s]*(\d+)", project_dir.name, re.IGNORECASE)
    if m_dir:
        return max(1, int(m_dir.group(1)))
    return 1


def _resolve_scope_and_target(
    *,
    source_path: Path,
    episode: str | None = None,
    scene: int | None = None,
    anchor: str | None = None,
    label: str | None = None,
) -> tuple[str, str, str]:
    """
    Returns (subfolder_name, filename_scope_tag, target_slug).
    """
    if anchor:
        target = _sanitize_slug(anchor, max_len=48)
        return ANCHORS_SUBDIR, "00LIB", target
    if episode:
        ep_norm = _normalize_episode_id(episode)
        if scene is not None:
            target = f"s{int(scene):02d}"
        elif label:
            target = _sanitize_slug(label, max_len=36)
        else:
            target = _sanitize_slug(source_path.stem, max_len=36)
        return ep_norm, ep_norm, target
    target = _sanitize_slug(label or source_path.stem, max_len=48)
    return MISC_SUBDIR, "misc", target


def build_trash_filename(
    *,
    season: int,
    scope_tag: str,
    target_slug: str,
    ext: str,
    action: str = "generate",
    resolution: str = "",
    attempt: int | None = None,
    timestamp: datetime | None = None,
    seq: int | None = None,
) -> str:
    ts = (timestamp or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y%m%d-%H%M%S")
    act_key = str(action or "generate").strip().lower()
    act_tag = ACTION_SHORT_MAP.get(act_key, _sanitize_slug(act_key, max_len=16).lower())

    parts = [f"S{max(1, int(season)):02d}", scope_tag, target_slug, act_tag]
    res_clean = str(resolution or "").strip().lower()
    if res_clean:
        parts.append(_sanitize_slug(res_clean, max_len=8).lower())
    if attempt is not None and int(attempt) > 0:
        parts.append(f"a{int(attempt):02d}")
    parts.append(ts)
    if seq is not None and seq >= 2:
        parts.append(f"{int(seq):02d}")

    norm_ext = ext if ext.startswith(".") else (f".{ext}" if ext else ".jpg")
    return "_".join(parts) + norm_ext.lower()


def _load_index(project_dir: Path) -> list[dict]:
    ip = index_path(project_dir)
    if not ip.exists():
        return []
    entries: list[dict] = []
    for raw in ip.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                entries.append(obj)
        except json.JSONDecodeError:
            continue
    return entries


def _find_duplicate(project_dir: Path, scope: str, target: str, digest: str) -> dict | None:
    for entry in reversed(_load_index(project_dir)):
        if (
            entry.get("scope") == scope
            and entry.get("target") == target
            and entry.get("sha256") == digest
        ):
            rel = entry.get("archivedPath")
            if rel and (project_dir / rel).exists():
                return entry
    return None


def _rel_or_str(project_dir: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(project_dir.resolve()).as_posix()
    except ValueError:
        return str(path.resolve())


def stash_image(
    project_dir: Path,
    source_path: Path,
    *,
    episode: str | None = None,
    scene: int | None = None,
    anchor: str | None = None,
    label: str | None = None,
    season: int | None = None,
    action: str = "generate",
    resolution: str = "",
    attempt: int | None = None,
    reason: str = "rejected",
    copy_only: bool = False,
    allow_duplicate: bool = False,
    notes: str = "",
    timestamp: datetime | None = None,
) -> dict:
    """
    Archive a rendered image into `<project_dir>/_trash/<scope>/` without ever
    overwriting an existing file, and append an entry to `_trash/trash_index.jsonl`.
    """
    proj = Path(project_dir).resolve()
    src = Path(source_path)
    if not src.is_absolute():
        candidate = (proj / src).resolve()
        src = candidate if candidate.exists() else src.resolve()
    if not src.exists() or not src.is_file():
        raise FileNotFoundError(f"Source image not found: {source_path}")

    s_num = _detect_season(proj, override=season)
    scope, scope_tag, target = _resolve_scope_and_target(
        source_path=src,
        episode=episode,
        scene=scene,
        anchor=anchor,
        label=label,
    )
    digest = _sha256_file(src)
    size_bytes = src.stat().st_size

    if not allow_duplicate:
        existing = _find_duplicate(proj, scope, target, digest)
        if existing is not None:
            existing_abs = (proj / existing["archivedPath"]).resolve()
            if not copy_only and src.resolve() != existing_abs:
                src.unlink(missing_ok=True)
            return {
                **existing,
                "deduplicated": True,
                "absolutePath": str(existing_abs),
            }

    dest_dir = trash_root(proj) / scope
    dest_dir.mkdir(parents=True, exist_ok=True)

    now = (timestamp or datetime.now(timezone.utc)).astimezone(timezone.utc)
    ext = src.suffix or ".jpg"

    seq = 1
    while True:
        fname = build_trash_filename(
            season=s_num,
            scope_tag=scope_tag,
            target_slug=target,
            ext=ext,
            action=action,
            resolution=resolution,
            attempt=attempt,
            timestamp=now,
            seq=(None if seq == 1 else seq),
        )
        dest = dest_dir / fname
        if not dest.exists():
            break
        seq += 1

    if copy_only:
        shutil.copy2(src, dest)
    else:
        shutil.move(str(src), str(dest))

    rel_archived = dest.relative_to(proj).as_posix()
    entry = {
        "timestamp": now.isoformat(timespec="seconds"),
        "season": s_num,
        "scope": scope,
        "target": target,
        "action": action,
        "resolution": resolution,
        "attempt": int(attempt) if attempt is not None else None,
        "reason": reason,
        "mode": "copy" if copy_only else "move",
        "originalName": src.name,
        "sourcePath": _rel_or_str(proj, src),
        "archivedPath": rel_archived,
        "sha256": digest,
        "sizeBytes": size_bytes,
    }
    if notes:
        entry["notes"] = notes

    ip = index_path(proj)
    ip.parent.mkdir(parents=True, exist_ok=True)
    with ip.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    return {
        **entry,
        "deduplicated": False,
        "absolutePath": str(dest),
    }


def list_trash(
    project_dir: Path,
    *,
    episode: str | None = None,
    scene: int | None = None,
    anchor: str | None = None,
) -> list[dict]:
    proj = Path(project_dir).resolve()
    entries = _load_index(proj)
    out: list[dict] = []
    ep_filter = _normalize_episode_id(episode) if episode else None
    scene_filter = f"s{int(scene):02d}" if scene is not None else None
    anchor_filter = _sanitize_slug(anchor, max_len=48).lower() if anchor else None

    for e in entries:
        if ep_filter and e.get("scope") != ep_filter:
            continue
        if scene_filter and e.get("target") != scene_filter:
            continue
        if anchor_filter:
            if e.get("scope") != ANCHORS_SUBDIR:
                continue
            if anchor_filter not in str(e.get("target", "")).lower():
                continue
        out.append(e)
    return out


def compute_stats(project_dir: Path) -> dict:
    proj = Path(project_dir).resolve()
    root = trash_root(proj)
    by_scope: dict[str, dict[str, int]] = defaultdict(lambda: {"files": 0, "bytes": 0})
    total_files = 0
    total_bytes = 0

    if root.exists():
        for p in root.rglob("*"):
            if not p.is_file() or p.name == INDEX_FILE_NAME:
                continue
            rel = p.relative_to(root)
            scope = rel.parts[0] if len(rel.parts) > 1 else "_root"
            sz = p.stat().st_size
            by_scope[scope]["files"] += 1
            by_scope[scope]["bytes"] += sz
            total_files += 1
            total_bytes += sz

    return {
        "trashRoot": str(root),
        "totalFiles": total_files,
        "totalBytes": total_bytes,
        "totalMB": round(total_bytes / (1024 * 1024), 2),
        "indexedEntries": len(_load_index(proj)),
        "byScope": {
            k: {
                "files": v["files"],
                "bytes": v["bytes"],
                "mb": round(v["bytes"] / (1024 * 1024), 2),
            }
            for k, v in sorted(by_scope.items())
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Standardized collision-proof local _trash/ archive for Google Flow Story Studio"
    )
    parser.add_argument("project_dir", help="Project directory containing story_config.json")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_stash = sub.add_parser("stash", help="Archive a rendered image into _trash/ without overwriting")
    p_stash.add_argument("source", help="Path to the downloaded or superseded image file")
    p_stash.add_argument("--episode", default=None, help="Episode ID (e.g. ep01)")
    p_stash.add_argument("--scene", type=int, default=None, help="Scene number (e.g. 4)")
    p_stash.add_argument("--anchor", default=None, help="00-LIB anchor/plate ID or flowName (routes to 00_anchors/)")
    p_stash.add_argument("--label", default=None, help="Optional target label when --scene/--anchor not set")
    p_stash.add_argument("--season", type=int, default=None, help="Season number override (auto-detected by default)")
    p_stash.add_argument("--action", default="generate", help="generate | flow_local_edit | crop_2k | superseded | legacy")
    p_stash.add_argument("--resolution", default="", help="Optional resolution tag: 1k or 2k")
    p_stash.add_argument("--attempt", type=int, default=None, help="Attempt number (e.g. 1)")
    p_stash.add_argument("--reason", default="rejected", help="Short reason: flow_delete | superseded | keep_best | rejected | legacy_consolidation")
    p_stash.add_argument("--copy", dest="copy_only", action="store_true", help="Copy instead of moving source file")
    p_stash.add_argument("--allow-duplicate", action="store_true", help="Store even if identical SHA-256 already exists in same scope+target")
    p_stash.add_argument("--notes", default="", help="Optional short note")

    p_list = sub.add_parser("list", help="List archived images from _trash/trash_index.jsonl")
    p_list.add_argument("--episode", default=None, help="Filter by episode ID")
    p_list.add_argument("--scene", type=int, default=None, help="Filter by scene number")
    p_list.add_argument("--anchor", default=None, help="Filter by anchor substring")
    p_list.add_argument("--limit", type=int, default=50, help="Max rows to print (default: 50)")

    sub.add_parser("stats", help="Show _trash/ file counts and disk usage by subfolder")

    args = parser.parse_args()
    project_dir = Path(args.project_dir).resolve()

    if args.cmd == "stash":
        try:
            res = stash_image(
                project_dir,
                Path(args.source),
                episode=args.episode,
                scene=args.scene,
                anchor=args.anchor,
                label=args.label,
                season=args.season,
                action=args.action,
                resolution=args.resolution,
                attempt=args.attempt,
                reason=args.reason,
                copy_only=args.copy_only,
                allow_duplicate=args.allow_duplicate,
                notes=args.notes,
            )
        except FileNotFoundError as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            sys.exit(2)
        tag = "DEDUP" if res.get("deduplicated") else "STASHED"
        print(f"[TRASH:{tag}] {res['archivedPath']}")
        sys.exit(0)

    if args.cmd == "list":
        rows = list_trash(
            project_dir,
            episode=args.episode,
            scene=args.scene,
            anchor=args.anchor,
        )
        print(f"=== _trash/ Archive ({len(rows)} matching entries) ===")
        for r in rows[-max(1, args.limit):]:
            print(
                f"  {r.get('archivedPath')}  "
                f"[{r.get('reason', '?')}, {r.get('action', '?')}, "
                f"{round((r.get('sizeBytes') or 0) / 1024, 1)} KB]"
            )
        sys.exit(0)

    st = compute_stats(project_dir)
    print(f"=== _trash/ Stats: {project_dir.name} ===")
    print(f"  Total files:     {st['totalFiles']} ({st['totalMB']:.2f} MB)")
    print(f"  Indexed entries: {st['indexedEntries']}")
    for scope, info in st["byScope"].items():
        print(f"  - {scope:14s} {info['files']:4d} files ({info['mb']:.2f} MB)")


if __name__ == "__main__":
    main()
