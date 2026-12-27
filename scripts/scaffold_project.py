"""
Google Flow Story Studio — Project Scaffolder
Creates a clean, portable visual story project directory with story_config.json,
season_manifest.json, anchor folders, episode folders, and exports folder.

Usage:
    python scaffold_project.py <target_dir> --title "My Series" --episodes 10
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def scaffold_project(target_dir: Path, title: str, episodes: int, flow_url: str) -> None:
    plugin_dir = Path(__file__).resolve().parent.parent
    template_path = plugin_dir / "templates" / "story_config.template.json"

    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / "assets" / "anchors").mkdir(parents=True, exist_ok=True)
    (target_dir / "exports").mkdir(parents=True, exist_ok=True)

    for i in range(1, episodes + 1):
        ep_dir = target_dir / "episodes" / f"ep{i:02d}"
        (ep_dir / "images").mkdir(parents=True, exist_ok=True)
        (ep_dir / "audio").mkdir(parents=True, exist_ok=True)

    # story_config.json
    cfg_path = target_dir / "story_config.json"
    if not cfg_path.exists():
        cfg = json.loads(template_path.read_text(encoding="utf-8"))
        cfg["projectTitle"] = title
        if flow_url:
            cfg["flowProjectUrl"] = flow_url
        cfg_path.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # season_manifest.json
    manifest_path = target_dir / "season_manifest.json"
    if not manifest_path.exists():
        manifest = {
            "seriesTitle": title,
            "season": 1,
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
            "season": 1,
            "lastCompletedEpisode": None,
            "episodeSummaries": [],
            "characterStates": {},
            "propStates": {},
            "clueLedger": [],
            "openLoops": [],
        }
        state_path.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    print(f"Scaffolded Google Flow Story Studio project at: {target_dir}")
    print(f"  Title:    {title}")
    print(f"  Episodes: ep01 .. ep{episodes:02d}")
    print(f"  Files:    {cfg_path.name}, {manifest_path.name}, {state_path.name}")
    print(f"  Next:     Review/populate {cfg_path.name} and lock canonical anchors in assets/anchors/")


def main() -> None:
    parser = argparse.ArgumentParser(description="Scaffold a new Google Flow Story Studio project")
    parser.add_argument("target_dir", help="Path to create or initialize the project")
    parser.add_argument("--title", default="UNTITLED STORY", help="Series/project title")
    parser.add_argument("--episodes", type=int, default=10, help="Number of episodes to scaffold")
    parser.add_argument("--flow-url", default="", help="Optional Google Flow project URL")
    args = parser.parse_args()
    scaffold_project(Path(args.target_dir).resolve(), args.title, max(1, args.episodes), args.flow_url)


if __name__ == "__main__":
    main()
