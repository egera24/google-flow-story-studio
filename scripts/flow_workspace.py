"""
Google Flow Story Studio — Permanent Hub-and-Spoke Flow Workspace Manager
Standardizes consequent naming and separation between:
  - Permanent Story Anchor Library:   STORY | <STORY-SLUG> | 00-LIB
  - Permanent Season Production Proj: STORY | <STORY-SLUG> | S<NN>
    (or optional per-episode mode:    STORY | <STORY-SLUG> | S<NN>-EP<MM>)

Approved episode images and completed projects are NEVER deleted from Google Flow.
Only Failed generation error cards are removed during production.

Usage:
    python flow_workspace.py <project_dir> status [--episode ep01]
    python flow_workspace.py <project_dir> set-library <url> [--title "..."]
    python flow_workspace.py <project_dir> set-production <url> [--season 1] [--episode ep01] [--title "..."]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from pathlib import Path

DEFAULT_PREFIX = "STORY"
DEFAULT_GRANULARITY = "per_season"
VALID_GRANULARITIES = {"per_season", "per_episode"}

FLOW_PROJECT_URL_RE = re.compile(
    r"^https?://flow\.google\.com/project/([0-9a-zA-Z_-]{8,})/?(?:\?.*)?$"
)
EPISODE_NUM_RE = re.compile(r"(\d+)")


def make_story_slug(title: str, max_len: int = 20) -> str:
    """Convert a story title into a compact, deterministic ASCII uppercase slug."""
    raw = unicodedata.normalize("NFKD", str(title or "")).encode("ascii", "ignore").decode("ascii")
    cleaned = re.sub(r"[^A-Za-z0-9]+", "-", raw.upper()).strip("-")
    cleaned = re.sub(r"-{2,}", "-", cleaned)
    if not cleaned:
        return "UNTITLED"
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[:max_len].rstrip("-") or "UNTITLED"


def _parse_episode_num(ep_id: str | None) -> int:
    if not ep_id:
        return 1
    m = EPISODE_NUM_RE.search(str(ep_id))
    return max(1, int(m.group(1))) if m else 1


def library_project_title(story_slug: str, prefix: str = DEFAULT_PREFIX) -> str:
    pfx = str(prefix or DEFAULT_PREFIX).strip().upper() or DEFAULT_PREFIX
    slug = make_story_slug(story_slug)
    return f"{pfx} | {slug} | 00-LIB"


def production_project_title(
    story_slug: str,
    season: int = 1,
    ep_id: str | None = None,
    granularity: str = DEFAULT_GRANULARITY,
    prefix: str = DEFAULT_PREFIX,
) -> str:
    pfx = str(prefix or DEFAULT_PREFIX).strip().upper() or DEFAULT_PREFIX
    slug = make_story_slug(story_slug)
    s_num = max(1, int(season or 1))
    mode = str(granularity or DEFAULT_GRANULARITY).strip().lower()
    if mode == "per_episode":
        ep_num = _parse_episode_num(ep_id)
        return f"{pfx} | {slug} | S{s_num:02d}-EP{ep_num:02d}"
    return f"{pfx} | {slug} | S{s_num:02d}"


def canonical_anchor_name(kind: str, raw_name: str, season: int = 1) -> str:
    """Build a canonical CHAR_ / PROP_ / PLATE_S<NN>_ anchor flowName."""
    k = str(kind or "").strip().lower()
    cleaned = unicodedata.normalize("NFKD", str(raw_name or "")).encode("ascii", "ignore").decode("ascii")
    cleaned = re.sub(r"[^A-Za-z0-9]+", "_", cleaned).strip("_")
    cleaned = re.sub(r"_{2,}", "_", cleaned) or "Anchor"

    if k in ("character", "characters"):
        return cleaned if cleaned.startswith("CHAR_") else f"CHAR_{cleaned}"
    if k in ("prop", "props"):
        return cleaned if cleaned.startswith("PROP_") else f"PROP_{cleaned}"
    if k in ("location", "locations", "plate", "plates"):
        if cleaned.startswith("PLATE_"):
            return cleaned
        return f"PLATE_S{max(1, int(season or 1)):02d}_{cleaned}"
    return cleaned


def extract_project_id(url: str | None) -> str | None:
    if not url:
        return None
    s = str(url).strip()
    if "<" in s or ">" in s:
        return None
    m = FLOW_PROJECT_URL_RE.match(s)
    return m.group(1) if m else None


def is_real_flow_url(url: str | None) -> bool:
    return extract_project_id(url) is not None


def build_default_workspace(
    title: str,
    season: int = 1,
    granularity: str = DEFAULT_GRANULARITY,
    prefix: str = DEFAULT_PREFIX,
    library_url: str = "",
    production_url: str = "",
    ep_id: str | None = "ep01",
) -> dict:
    slug = make_story_slug(title)
    s_num = max(1, int(season or 1))
    mode = granularity if granularity in VALID_GRANULARITIES else DEFAULT_GRANULARITY
    pfx = str(prefix or DEFAULT_PREFIX).strip().upper() or DEFAULT_PREFIX
    return {
        "prefix": pfx,
        "storySlug": slug,
        "season": s_num,
        "projectGranularity": mode,
        "libraryProject": {
            "title": library_project_title(slug, prefix=pfx),
            "url": library_url or "https://flow.google.com/project/<LIBRARY_PROJECT_ID>",
        },
        "productionProject": {
            "title": production_project_title(
                slug, season=s_num, ep_id=ep_id, granularity=mode, prefix=pfx
            ),
            "url": production_url or "https://flow.google.com/project/<SEASON_PROJECT_ID>",
        },
    }


def resolve_workspace(cfg: dict, ep_id: str | None = None) -> dict:
    """Resolve flowWorkspace from story_config.json with legacy flowProjectUrl fallback."""
    fw = cfg.get("flowWorkspace") if isinstance(cfg.get("flowWorkspace"), dict) else {}
    prefix = str(fw.get("prefix") or DEFAULT_PREFIX).strip().upper() or DEFAULT_PREFIX
    slug = make_story_slug(fw.get("storySlug") or cfg.get("projectTitle") or "UNTITLED")
    season = max(1, int(fw.get("season") or 1))
    granularity = str(fw.get("projectGranularity") or DEFAULT_GRANULARITY).strip().lower()
    if granularity not in VALID_GRANULARITIES:
        granularity = DEFAULT_GRANULARITY

    lib_cfg = fw.get("libraryProject") if isinstance(fw.get("libraryProject"), dict) else {}
    prod_cfg = fw.get("productionProject") if isinstance(fw.get("productionProject"), dict) else {}

    expected_lib_title = library_project_title(slug, prefix=prefix)
    expected_prod_title = production_project_title(
        slug, season=season, ep_id=ep_id, granularity=granularity, prefix=prefix
    )

    legacy_url = str(cfg.get("flowProjectUrl") or "").strip()
    lib_url = str(lib_cfg.get("url") or legacy_url).strip()
    prod_url = str(prod_cfg.get("url") or "").strip()

    return {
        "configured": bool(fw),
        "prefix": prefix,
        "storySlug": slug,
        "season": season,
        "projectGranularity": granularity,
        "expectedLibraryTitle": expected_lib_title,
        "expectedProductionTitle": expected_prod_title,
        "libraryProject": {
            "title": str(lib_cfg.get("title") or expected_lib_title).strip(),
            "url": lib_url,
        },
        "productionProject": {
            "title": str(prod_cfg.get("title") or expected_prod_title).strip(),
            "url": prod_url,
        },
    }


def validate_workspace(cfg: dict, ep_id: str | None = None) -> tuple[list[str], list[str]]:
    """
    Validate flowWorkspace separation and naming conventions.
    Returns (errors, warnings).
    - Blocking ERROR only when libraryProject and productionProject point to the exact
      same real Google Flow project ID (prevents generating episode scenes inside 00-LIB).
    - Non-blocking WARNINGS for legacy configs or naming drift.
    """
    errors: list[str] = []
    warnings: list[str] = []

    ws = resolve_workspace(cfg, ep_id=ep_id)
    if not ws["configured"]:
        warnings.append(
            "Workspace [FLOW-WORKSPACE]: story_config.json uses legacy 'flowProjectUrl' without 'flowWorkspace' "
            f"(recommended: library '{ws['expectedLibraryTitle']}' + production '{ws['expectedProductionTitle']}')"
        )
        return errors, warnings

    lib_id = extract_project_id(ws["libraryProject"]["url"])
    prod_id = extract_project_id(ws["productionProject"]["url"])
    if lib_id and prod_id and lib_id == prod_id:
        errors.append(
            f"Workspace [FLOW-WORKSPACE]: libraryProject and productionProject share the same Google Flow "
            f"project ID '{lib_id}' — never generate episode scenes inside the permanent 00-LIB anchor library"
        )

    lib_title = ws["libraryProject"]["title"]
    if lib_title != ws["expectedLibraryTitle"]:
        warnings.append(
            f"Workspace [FLOW-WORKSPACE]: libraryProject.title '{lib_title}' does not match "
            f"expected '{ws['expectedLibraryTitle']}'"
        )

    prod_title = ws["productionProject"]["title"]
    expected_prod = ws["expectedProductionTitle"]
    if ws["projectGranularity"] == "per_season" and prod_title != expected_prod:
        warnings.append(
            f"Workspace [FLOW-WORKSPACE]: productionProject.title '{prod_title}' does not match "
            f"expected '{expected_prod}'"
        )
    elif ws["projectGranularity"] == "per_episode":
        ep_prefix = f"{ws['prefix']} | {ws['storySlug']} | S{ws['season']:02d}-EP"
        if not prod_title.startswith(ep_prefix):
            warnings.append(
                f"Workspace [FLOW-WORKSPACE]: productionProject.title '{prod_title}' does not start with "
                f"expected '{ep_prefix}'"
            )

    # Check canonical anchor flowName prefixes (non-blocking warnings for legacy names)
    anchors = cfg.get("anchors") if isinstance(cfg.get("anchors"), dict) else {}
    prefix_map = (
        ("characters", "CHAR_"),
        ("props", "PROP_"),
        ("locations", "PLATE_"),
    )
    for group, expected_pfx in prefix_map:
        for item in anchors.get(group, []) or []:
            if not isinstance(item, dict):
                continue
            fname = str(item.get("flowName") or "").strip()
            aid = str(item.get("id") or "?")
            if fname and not fname.startswith(expected_pfx):
                warnings.append(
                    f"Anchor [FLOW-WORKSPACE]: {group} '{aid}' has flowName '{fname}' "
                    f"(recommended prefix '{expected_pfx}', e.g. '{canonical_anchor_name(group, fname, ws['season'])}')"
                )

    return errors, warnings


def _load_config(project_dir: Path) -> tuple[Path, dict]:
    cfg_path = project_dir / "story_config.json"
    if not cfg_path.exists():
        print(f"[ERROR] Missing {cfg_path}")
        sys.exit(2)
    return cfg_path, json.loads(cfg_path.read_text(encoding="utf-8-sig"))


def _save_config(cfg_path: Path, cfg: dict) -> None:
    cfg_path.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def cmd_status(project_dir: Path, ep_id: str | None) -> int:
    _, cfg = _load_config(project_dir)
    ws = resolve_workspace(cfg, ep_id=ep_id)
    errors, warnings = validate_workspace(cfg, ep_id=ep_id)

    print(f"=== Google Flow Workspace: {cfg.get('projectTitle', project_dir.name)} ===")
    print(f"  Configured:         {'yes' if ws['configured'] else 'no (legacy flowProjectUrl)'}")
    print(f"  Story Slug:         {ws['storySlug']} (prefix: {ws['prefix']}, season: S{ws['season']:02d})")
    print(f"  Granularity:        {ws['projectGranularity']} (permanent storage — no deletion of approved images)")
    print(f"  Library Project:    {ws['libraryProject']['title']}")
    print(f"    URL:              {ws['libraryProject']['url'] or '(unset)'}")
    print(f"  Production Project: {ws['productionProject']['title']}")
    print(f"    URL:              {ws['productionProject']['url'] or '(unset)'}")
    if errors:
        print(f"\n[ERRORS: {len(errors)}]")
        for e in errors:
            print(f"  - {e}")
    if warnings:
        print(f"\n[WARNINGS: {len(warnings)}]")
        for w in warnings:
            print(f"  - {w}")
    if not errors and not warnings:
        print("\nWORKSPACE OK (0 errors, 0 warnings).")
    return 1 if errors else 0


def cmd_set_library(project_dir: Path, url: str, title: str | None) -> int:
    cfg_path, cfg = _load_config(project_dir)
    if not is_real_flow_url(url):
        print(f"[ERROR] Invalid Google Flow project URL: '{url}'")
        return 1

    ws = resolve_workspace(cfg)
    prod_id = extract_project_id(ws["productionProject"]["url"])
    lib_id = extract_project_id(url)
    if prod_id and lib_id == prod_id:
        print(f"[ERROR] Refusing to set libraryProject to the same project ID ('{lib_id}') as productionProject.")
        return 1

    fw = cfg.get("flowWorkspace") if isinstance(cfg.get("flowWorkspace"), dict) else build_default_workspace(
        cfg.get("projectTitle", "UNTITLED"),
        season=ws["season"],
        granularity=ws["projectGranularity"],
        prefix=ws["prefix"],
    )
    fw["libraryProject"] = {
        "title": title.strip() if title else ws["expectedLibraryTitle"],
        "url": url.strip(),
    }
    cfg["flowWorkspace"] = fw
    if not is_real_flow_url(cfg.get("flowProjectUrl")):
        cfg["flowProjectUrl"] = url.strip()
    _save_config(cfg_path, cfg)
    print(f"[OK] Saved libraryProject: {fw['libraryProject']['title']} -> {fw['libraryProject']['url']}")
    return 0


def cmd_set_production(
    project_dir: Path,
    url: str,
    season: int | None,
    ep_id: str | None,
    title: str | None,
) -> int:
    cfg_path, cfg = _load_config(project_dir)
    if not is_real_flow_url(url):
        print(f"[ERROR] Invalid Google Flow project URL: '{url}'")
        return 1

    ws = resolve_workspace(cfg, ep_id=ep_id)
    lib_id = extract_project_id(ws["libraryProject"]["url"])
    prod_id = extract_project_id(url)
    if lib_id and prod_id == lib_id:
        print(
            f"[ERROR] Refusing to set productionProject to the same project ID ('{prod_id}') as libraryProject "
            f"('{ws['libraryProject']['title']}'). Create a separate season/episode project so 00-LIB stays clean."
        )
        return 1

    s_num = max(1, int(season)) if season is not None else ws["season"]
    expected_title = production_project_title(
        ws["storySlug"],
        season=s_num,
        ep_id=ep_id,
        granularity=ws["projectGranularity"],
        prefix=ws["prefix"],
    )
    fw = cfg.get("flowWorkspace") if isinstance(cfg.get("flowWorkspace"), dict) else build_default_workspace(
        cfg.get("projectTitle", "UNTITLED"),
        season=s_num,
        granularity=ws["projectGranularity"],
        prefix=ws["prefix"],
        library_url=ws["libraryProject"]["url"],
    )
    fw["season"] = s_num
    fw["productionProject"] = {
        "title": title.strip() if title else expected_title,
        "url": url.strip(),
    }
    cfg["flowWorkspace"] = fw
    _save_config(cfg_path, cfg)
    print(f"[OK] Saved productionProject: {fw['productionProject']['title']} -> {fw['productionProject']['url']}")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Manage Google Flow Story Studio library & production projects")
    parser.add_argument("project_dir", help="Path to project directory containing story_config.json")
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Show workspace titles, URLs, and naming/separation checks")
    p_status.add_argument("--episode", default=None, help="Optional episode ID (e.g. ep03)")

    p_lib = sub.add_parser("set-library", help="Record permanent 00-LIB Anchor Library project URL")
    p_lib.add_argument("url", help="Google Flow project URL (https://flow.google.com/project/<id>)")
    p_lib.add_argument("--title", default=None, help="Optional custom project title")

    p_prod = sub.add_parser("set-production", help="Record season/episode production project URL")
    p_prod.add_argument("url", help="Google Flow project URL (https://flow.google.com/project/<id>)")
    p_prod.add_argument("--season", type=int, default=None, help="Season number (default from config)")
    p_prod.add_argument("--episode", default=None, help="Optional episode ID for per_episode granularity")
    p_prod.add_argument("--title", default=None, help="Optional custom project title")

    args = parser.parse_args()
    project_dir = Path(args.project_dir).resolve()

    if args.command == "status":
        sys.exit(cmd_status(project_dir, args.episode))
    if args.command == "set-library":
        sys.exit(cmd_set_library(project_dir, args.url, args.title))
    if args.command == "set-production":
        sys.exit(cmd_set_production(project_dir, args.url, args.season, args.episode, args.title))


if __name__ == "__main__":
    main()
