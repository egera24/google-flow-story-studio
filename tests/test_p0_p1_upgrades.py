"""Unit tests for P0 + P1 pipeline upgrades (flow_generate, qa_media, compile_prompts, lint_prompts)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageDraw

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from compile_prompts import compile_episode  # noqa: E402
from flow_generate import (  # noqa: E402
    _classify_error_text,
    _project_label_matches,
    run_local_edit,
)
from lint_prompts import lint_episode  # noqa: E402
from qa_media import _compute_laplacian_variance  # noqa: E402


class TestP0P1Upgrades(unittest.TestCase):
    def test_classify_error_text_separates_usage_limit_and_ip_block(self) -> None:
        kind, _ = _classify_error_text(
            "Failed\nYou've reached your usage limit. Please try again later or upgrade for higher limits."
        )
        self.assertEqual(kind, "usage_limit")

        kind2, _ = _classify_error_text(
            "Failed\nI can't generate the image that you requested at the moment due to interests of third-party content providers."
        )
        self.assertEqual(kind2, "ip_blocked")

        kind3, _ = _classify_error_text("Failed\nUnexpected network error 503")
        self.assertEqual(kind3, "ui_error")

    def test_project_label_matches_truncated_and_non_greedy(self) -> None:
        self.assertTrue(_project_label_matches("STORY | CRUMB-HOUSE | 00-LIB", "STORY | CRUMB-HOU…"))
        self.assertTrue(_project_label_matches("00-LIB", "STORY | CRUMB-HOUSE | 00-LIB"))
        self.assertTrue(_project_label_matches("All projects", "All projects"))
        # Must NOT greedily match unrelated titles
        self.assertFalse(_project_label_matches("All projects", "STORY2 | HALLWAY | S01"))
        self.assertFalse(_project_label_matches("STORY | CRUMB-HOUSE | 00-LIB", "STORY2 | MIA…"))

    def test_laplacian_variance_normalized_across_2k_and_1k(self) -> None:
        im_2k = Image.new("RGB", (2752, 1536), (30, 30, 50))
        d = ImageDraw.Draw(im_2k)
        for x in range(100, 2600, 120):
            d.line([(x, 100), (x, 1400)], fill=(230, 220, 200), width=6)
        im_1k = im_2k.resize((1376, 768), Image.Resampling.LANCZOS)

        v2k = _compute_laplacian_variance(im_2k)
        v1k = _compute_laplacian_variance(im_1k)
        self.assertGreater(v2k, 0.0)
        ratio = min(v2k, v1k) / max(v2k, v1k)
        self.assertGreater(ratio, 0.90, f"Expected 2K/1K normalized Laplacian parity, got {v2k:.1f} vs {v1k:.1f}")

    def test_hand_only_framing_and_offscreen_scale_ruler_warning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td)
            ep_dir = proj / "episodes" / "ep01"
            (ep_dir / "images").mkdir(parents=True)

            cfg = {
                "projectTitle": "TEST",
                "visualStyle": {"promptPrefix": "2D illustration, 16:9 widescreen"},
                "setMaps": {
                    "shelf": {
                        "cameraZones": {
                            "medium_shelf": {
                                "flowName": "PLATE_Medium",
                                "localImage": "assets/plate.jpg",
                                "lightingMood": "warm_day",
                                "defaultShotScale": "medium",
                            }
                        }
                    }
                },
                "anchors": {
                    "characters": [
                        {
                            "id": "clara",
                            "flowName": "CHAR_Clara",
                            "promptAlias": "Aunt Clara (cat-eye glasses, red apron)",
                            "positiveSurfacePhrase": "gray rolled updo, cream sweater",
                            "scaleRuler": "full adult human scale",
                        },
                        {
                            "id": "steve",
                            "flowName": "CHAR_Steve",
                            "promptAlias": "small biscuit figure",
                            "positiveSurfacePhrase": "plain toasted torso",
                            "scaleRuler": "smaller than adult hand, 4 inches tall",
                        },
                        {
                            "id": "crumb",
                            "flowName": "CHAR_Crumb",
                            "promptAlias": "elder biscuit",
                            "positiveSurfacePhrase": "brow crack",
                            "scaleRuler": "50% of Big Jar height",
                        },
                    ],
                    "props": [],
                    "locations": [],
                },
                "flowWorkspace": {
                    "libraryProject": {"title": "STORY | TEST | 00-LIB", "url": "https://flow.google.com/project/lib"},
                    "productionProject": {"title": "STORY | TEST | S01", "url": "https://flow.google.com/project/prod"},
                },
            }
            (proj / "story_config.json").write_text(json.dumps(cfg), encoding="utf-8")

            ep = {
                "episode": "ep01",
                "title": "Test Ep",
                "scenes": [
                    {
                        "scene": 1,
                        "title": "Hand Only",
                        "speaker": "narrator",
                        "mood": "warm",
                        "cameraZone": "medium_shelf",
                        "text": "Her hand lifted the glass dome lid.",
                        "visualSpec": {
                            "shotScale": "medium",
                            "cameraAngle": "eye_level",
                            "cameraZone": "medium_shelf",
                            "lightingMood": "warm_day",
                            "subjects": [
                                {"id": "clara", "framing": "hand_only", "screenSide": "upper-right", "pose": "foreground hand lifting dome lid"},
                                {"id": "steve", "screenSide": "inside jar", "pose": "frozen stiff"},
                            ],
                            "atomicAction": "Foreground hand lifts dome lid above frozen Steve",
                            "surfaceContact": "Jars rest flat on shelf",
                        },
                    },
                    {
                        "scene": 2,
                        "title": "No Human Offscreen Ruler",
                        "speaker": "narrator",
                        "mood": "warm",
                        "cameraZone": "medium_shelf",
                        "text": "Two biscuits stared across the glass.",
                        "visualSpec": {
                            "shotScale": "medium",
                            "cameraAngle": "eye_level",
                            "cameraZone": "medium_shelf",
                            "lightingMood": "warm_day",
                            "subjects": [
                                {"id": "steve", "screenSide": "right jar", "pose": "standing"},
                                {"id": "crumb", "screenSide": "left jar", "pose": "frowning"},
                            ],
                            "atomicAction": "Steve and Crumb stare across glass",
                            "surfaceContact": "Jars rest flat on shelf",
                        },
                    },
                ],
            }
            (ep_dir / "episode.json").write_text(json.dumps(ep), encoding="utf-8")

            compile_episode(proj, "ep01", write=True)
            compiled = json.loads((ep_dir / "episode.json").read_text(encoding="utf-8"))
            p1 = compiled["scenes"][0]["prompt"]
            self.assertNotIn("gray rolled updo", p1)
            self.assertNotIn("cat-eye glasses", p1)
            self.assertIn("foreground hand lifting dome lid", p1)

            errors, warnings = lint_episode(proj, "ep01")
            # Scene 1 must NOT fail [SCALE-RULER] for hand_only clara
            self.assertFalse(any("[SCALE-RULER]" in e for e in errors), f"Unexpected scale-ruler errors: {errors}")
            # Scene 2 MUST emit [SCALE-RULER-OFFSCREEN] warning for steve's 'adult hand' ruler when no human present
            self.assertTrue(any("[SCALE-RULER-OFFSCREEN]" in w for w in warnings), f"Expected offscreen ruler warning: {warnings}")

            # Verify --edit dry_run stages lossless PNG cleanly
            src_jpg = ep_dir / "images" / "scene_01.jpg"
            Image.new("RGB", (1376, 768), (50, 60, 70)).save(src_jpg, format="JPEG")
            edit_res = run_local_edit(
                proj, "ep01", 1, src_jpg, "Fix lid", refs=["CHAR_Steve"], dry_run=True
            )
            self.assertTrue(edit_res["dryRun"])
            self.assertTrue(Path(edit_res["stagedPng"]).exists())
            self.assertEqual(Path(edit_res["stagedPng"]).suffix.lower(), ".png")


if __name__ == "__main__":
    unittest.main()
