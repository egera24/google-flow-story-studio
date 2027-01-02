"""
Unit tests for P1 Deterministic Runner (`flow_generate.py` & `produce_episode.py`).
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS_DIR))
sys.path.insert(0, str(TESTS_DIR))

from compile_prompts import compile_episode  # noqa: E402
from flow_generate import load_generation_manifest, run_batch, select_target_scenes  # noqa: E402
from produce_episode import advance_episode  # noqa: E402
from test_delta_qc_and_briefs import _make_mini_project  # noqa: E402


class TestP1Runner(unittest.TestCase):
    def test_flow_generate_scene_selection_and_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj = _make_mini_project(Path(td))
            compile_episode(proj, "ep01", write=True)
            # Remove scenes 2 and 4 to simulate missing images
            (proj / "episodes" / "ep01" / "images" / "scene_02.jpg").unlink()
            (proj / "episodes" / "ep01" / "images" / "scene_04.jpg").unlink()

            man = load_generation_manifest(proj, "ep01")
            missing = select_target_scenes(proj, man, missing_only=True)
            self.assertEqual([s["scene"] for s in missing], [2, 4])

            pilot = select_target_scenes(proj, man, pilot=True)
            self.assertEqual(len(pilot), 3)

            res = run_batch(proj, "ep01", missing_only=True, dry_run=True)
            self.assertTrue(res["dryRun"])
            self.assertEqual(res["selectedScenes"], [2, 4])
            self.assertTrue((proj / "episodes" / "ep01" / "_qa" / "generation_results.json").exists())

    def test_produce_episode_resumable_dag_pauses_at_gate0(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj = _make_mini_project(Path(td))
            out = advance_episode(proj, "ep01", skip_generate=True)
            # Mini project passes compile + lint, then pauses cleanly at Gate 0 story-critic
            self.assertEqual(out["nextAction"], "RUN_GATE0_STORY_CRITIC")
            self.assertTrue(Path(out["briefPath"]).exists())


if __name__ == "__main__":
    unittest.main()
