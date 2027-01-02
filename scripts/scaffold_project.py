"""
Google Flow Story Studio — Project Scaffolder
Creates a clean, portable visual story project directory with story_config.json,
season_manifest.json, story_state.json, anchor folders, episode folders, and exports folder.

Usage:
    python scaffold_project.py <target_dir> --title "My Series" --season 1 --episodes 10
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from flow_workspace import DEFAULT_GRANULARITY, DEFAULT_PREFIX, VALID_GRANULARITIES, build_default_workspace


def scaffold_project(
    target_dir: Path,
    title: str,
    episodes: int,
    flow_url: str = "",
    season: int = 1,
    granularity: str = DEFAULT_GRANULARITY,
    library_url: str = "",
    production_url: str = "",
    prefix: str = DEFAULT_PREFIX,
) -> None:
    plugin_dir = Path(__file__).resolve().parent.parent
    template_path = plugin_dir / "templates" / "story_config.template.json"
    season_num = max(1, int(season or 1))
    effective_lib_url = library_url or flow_url

    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / "assets" / "anchors").mkdir(parents=True, exist_ok=True)
    (target_dir / "assets" / "voice_anchors").mkdir(parents=True, exist_ok=True)
    (target_dir / "exports").mkdir(parents=True, exist_ok=True)
    (target_dir / "_trash").mkdir(parents=True, exist_ok=True)

    for i in range(1, episodes + 1):
        ep_dir = target_dir / "episodes" / f"ep{i:02d}"
        (ep_dir / "images").mkdir(parents=True, exist_ok=True)
        (ep_dir / "audio").mkdir(parents=True, exist_ok=True)
        (ep_dir / "plates").mkdir(parents=True, exist_ok=True)
        (ep_dir / "_wide_2k_sources").mkdir(parents=True, exist_ok=True)
        (ep_dir / "_qa").mkdir(parents=True, exist_ok=True)

    ws = build_default_workspace(
        title=title,
        season=season_num,
        granularity=granularity,
        prefix=prefix,
        library_url=effective_lib_url,
        production_url=production_url,
        ep_id="ep01",
    )

    # story_config.json
    cfg_path = target_dir / "story_config.json"
    if not cfg_path.exists():
        cfg = json.loads(template_path.read_text(encoding="utf-8"))
        cfg["projectTitle"] = title
        cfg["subtitle"] = f"Season {season_num}"
        if effective_lib_url:
            cfg["flowProjectUrl"] = effective_lib_url
        cfg["flowWorkspace"] = ws
        cfg_path.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # season_manifest.json
    manifest_path = target_dir / "season_manifest.json"
    if not manifest_path.exists():
        manifest = {
            "seriesTitle": title,
            "season": season_num,
            "episodes": [
                {
                    "id": f"ep{i:02d}",
                    "number": i,
                    "title": f"Episode {i:02d}",
                    "targetImages": 28,
                    "status": "not_started",
                }
                for i in range(1, episodes + 1)
            ],
        }
        manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # story_state.json (persistent world-state, character knowledge, prop states, clue ledger)
    state_path = target_dir / "story_state.json"
    if not state_path.exists():
        state = {
            "seriesTitle": title,
            "season": season_num,
            "lastCompletedEpisode": None,
            "episodeSummaries": [],
            "characterStates": {},
            "propStates": {},
            "clueLedger": [],
            "openLoops": [],
        }
        state_path.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    print(f"Scaffolded Google Flow Story Studio project at: {target_dir}")
    print(f"  Title:      {title} (Season {season_num})")
    print(f"  Episodes:   ep01 .. ep{episodes:02d}")
    print(f"  Flow Lib:   {ws['libraryProject']['title']}")
    print(f"  Flow Prod:  {ws['productionProject']['title']} ({ws['projectGranularity']})")
    print(f"  Files:      {cfg_path.name}, {manifest_path.name}, {state_path.name}")
    print(f"  Next:       Create/rename those two Google Flow projects and record URLs via flow_workspace.py")


def main() -> None:
    parser = argparse.ArgumentParser(description="Scaffold a new Google Flow Story Studio project")
    parser.add_argument("target_dir", help="Path to create or initialize the project")
    parser.add_argument("--title", default="UNTITLED STORY", help="Series/project title")
    parser.add_argument("--season", type=int, default=1, help="Season number (default: 1)")
    parser.add_argument("--episodes", type=int, default=10, help="Number of episodes to scaffold")
    parser.add_argument(
        "--granularity",
        choices=sorted(VALID_GRANULARITIES),
        default=DEFAULT_GRANULARITY,
        help="Production project scope: per_season (default) or per_episode",
    )
    parser.add_argument("--prefix", default=DEFAULT_PREFIX, help="Google Flow project title prefix (default: STORY)")
    parser.add_argument("--library-url", default="", help="Permanent Google Flow 00-LIB Anchor Library URL")
    parser.add_argument("--production-url", default="", help="Google Flow Season/Episode production project URL")
    parser.add_argument("--flow-url", default="", help="Legacy alias for --library-url")
    args = parser.parse_args()
    scaffold_project(
        Path(args.target_dir).resolve(),
        args.title,
        max(1, args.episodes),
        flow_url=args.flow_url,
        season=args.season,
        granularity=args.granularity,
        library_url=args.library_url,
        production_url=args.production_url,
        prefix=args.prefix,
    )


if __name__ == "__main__":
    main()
