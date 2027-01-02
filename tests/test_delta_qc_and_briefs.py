"""
Unit tests for P0 Antigravity Token & Quota Optimizations:
  - Normalized v3 _expected_facts_schema (checkCatalog)
  - Per-scene hash-bound Delta QC & cross-episode Pass 0 anchor cache
  - Exception-only delta expansion (qa_expand_facts) + deterministic QC_REPORT.md
  - External auditor IDs (ext:<provider>:<id>) & gateModelFallbacks validation
  - Compact per-gate brief packets (make_brief.py)
  - IP pre-routing & generation_manifest.json (compile_prompts.py)
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from compile_prompts import compile_episode  # noqa: E402
from gate_ledger import compute_delta_qc_plan, record_gate  # noqa: E402
from make_brief import build_gate0_brief, build_gate1_brief, build_gate2_brief  # noqa: E402
from qa_media import build_expected_facts_schema, qa_expand_facts, qa_verify_facts  # noqa: E402


def _make_mini_project(tmp_path: Path) -> Path:
    proj = tmp_path / "mini_story"
    (proj / "assets").mkdir(parents=True)
    (proj / "episodes" / "ep01" / "images").mkdir(parents=True)
    (proj / "episodes" / "ep01" / "_qa").mkdir(parents=True)

    (proj / "assets" / "hero.jpg").write_bytes(b"HERO_V1")
    (proj / "assets" / "cat.jpg").write_bytes(b"CAT_V1")
    (proj / "assets" / "plate_wide.jpg").write_bytes(b"PLATE_WIDE_V1")
    for i in range(1, 6):
        (proj / "episodes" / "ep01" / "images" / f"scene_{i:02d}.jpg").write_bytes(f"SCENE_{i}_V1".encode())

    cfg = {
        "projectTitle": "MINI",
        "authoringMode": "ai",
        "flowProjectUrl": "https://flow.google.com/project/test-prod",
        "flowSettings": {
            "mode": "image_only",
            "aspectRatio": "16:9",
            "model": "Nano Banana 3",
            "resolution": "1k",
            "outputs": 1,
            "ipRiskCharacters": ["hero"],
        },
        "qualityControl": {
            "criticModel": "Gemini Helium (Medium)",
            "criticModelPreference": ["Gemini Helium (Medium)", "Gemini Hydrogen (Medium)"],
            "gateModelFallbacks": {
                "continuity": ["Gemini Helium (Medium)", "Gemini Hydrogen (High)"],
                "alignment": ["Gemini Hydrogen (Medium)", "flash"],
            },
        },
        "visualStyle": {"promptPrefix": "2D hand-drawn illustration."},
        "colorPalettes": {"warm_day": {"description": "warm golden sunlight"}},
        "setMaps": {
            "room": {
                "cameraZones": {
                    "wide_day": {
                        "flowName": "PLATE_Wide_Day",
                        "localImage": "assets/plate_wide.jpg",
                        "lightingMood": "warm_day",
                        "defaultShotScale": "wide",
                    }
                },
                "invariants": [
                    {
                        "id": "radio_right",
                        "appliesToZones": ["wide_day"],
                        "question": "Is radio on the right?",
                        "checkType": "bool",
                        "expected": True,
                        "allowedWhenCropped": ["not_visible"],
                        "severity": "hard_blocker",
                    }
                ],
            }
        },
        "anchors": {
            "characters": [
                {
                    "id": "hero",
                    "flowName": "CHAR_Hero",
                    "localImage": "assets/hero.jpg",
                    "silhouetteLock": "Blue scarf, white-sclera eyes",
                    "scaleRuler": "~50% of jar height",
                    "immutableTraits": ["white-sclera eyes", "blue scarf"],
                    "forbiddenTraits": ["solid black dot eyes"],
                    "promptAlias": "the small biscuit figure",
                    "ipSensitive": True,
                },
                {
                    "id": "cat",
                    "flowName": "CHAR_Cat",
                    "localImage": "assets/cat.jpg",
                    "silhouetteLock": "Orange tabby cat",
                    "scaleRuler": "full-size house cat",
                    "immutableTraits": ["orange tabby stripes"],
                    "forbiddenTraits": ["blue fur"],
                    "promptAlias": "the orange tabby cat",
                },
            ],
            "props": [],
            "locations": [],
        },
        "physicsRules": ["Objects rest solidly on surfaces."],
    }
    (proj / "story_config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    scenes = []
    for i in range(1, 6):
        subjs = [{"id": "hero", "pose": "standing"}]
        if i == 3:
            subjs.append({"id": "cat", "pose": "watching"})
        scenes.append(
            {
                "scene": i,
                "title": f"Beat {i}",
                "speaker": "hero" if i % 2 else "narrator",
                "text": f"Spoken line for scene {i}.",
                "image": f"episodes/ep01/images/scene_{i:02d}.jpg",
                "visualSpec": {
                    "shotScale": "close_up" if i == 5 else "wide",
                    "cameraAngle": "eye_level",
                    "cameraZone": "wide_day",
                    "lightingMood": "warm_day",
                    "subjects": subjs,
                    "atomicAction": f"Hero acts in beat {i}",
                    "surfaceContact": "Feet flat on shelf",
                },
            }
        )
    ep = {"number": 1, "title": "Pilot", "scenes": scenes}
    (proj / "episodes" / "ep01" / "episode.json").write_text(json.dumps(ep, indent=2), encoding="utf-8")
    return proj


class TestP0DeltaQcAndBriefs(unittest.TestCase):
    def test_v3_schema_normalization_and_briefs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj = _make_mini_project(Path(td))
            cfg = json.loads((proj / "story_config.json").read_text(encoding="utf-8"))
            ep = json.loads((proj / "episodes" / "ep01" / "episode.json").read_text(encoding="utf-8"))

            sch = build_expected_facts_schema(proj, "ep01", cfg, ep)
            self.assertEqual(sch["schemaVersion"], 3)
            self.assertIn("checkCatalog", sch)
            self.assertIn("grounding_ok", sch["checkCatalog"])
            self.assertIn("char_hero_traits", sch["checkCatalog"])
            self.assertIsInstance(sch["scenes"][0]["checks"][0], str)

            b0 = build_gate0_brief(proj, "ep01")
            self.assertEqual(len(b0["scenes"]), 5)
            b1 = build_gate1_brief(proj, "ep01", target_scenes=[2, 3])
            self.assertEqual(b1["auditedScenes"], [2, 3])
            self.assertEqual({c["id"] for c in b1["activeCharacters"]}, {"hero", "cat"})
            b2 = build_gate2_brief(proj, "ep01", target_scenes=[2])
            self.assertEqual(b2["auditedScenes"], [2])
            self.assertNotIn("prompt", b2["scenes"][0])

    def test_compile_ip_prerouting_and_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj = _make_mini_project(Path(td))
            res = compile_episode(proj, "ep01", write=True)
            self.assertEqual(res["compiled_count"], 5)
            man_p = proj / "episodes" / "ep01" / "_qa" / "generation_manifest.json"
            self.assertTrue(man_p.exists())
            man = json.loads(man_p.read_text(encoding="utf-8"))
            by_s = {s["scene"]: s for s in man["scenes"]}
            self.assertEqual(by_s[3]["route"], "two_stage_composite")
            self.assertEqual(by_s[5]["route"], "wide_2k_crop")
            self.assertEqual(by_s[5]["resolution"], "2k")

    def test_delta_qc_expand_cache_and_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj = _make_mini_project(Path(td))
            qa_dir = proj / "episodes" / "ep01" / "_qa"

            plan0 = compute_delta_qc_plan(proj, "ep01")
            self.assertFalse(plan0["anchor_audit_cached"])
            self.assertEqual(plan0["dirty_scenes_gate1"], [1, 2, 3, 4, 5])
            self.assertEqual(plan0["dirty_scenes_gate2"], [1, 2, 3, 4, 5])

            (qa_dir / "visual_facts_delta.json").write_text(
                json.dumps(
                    {
                        "schemaVersion": 3,
                        "episode": "ep01",
                        "anchor_sheet_passed": True,
                        "anchor_plates": [],
                        "audited_scenes": [1, 2, 3, 4, 5],
                        "scenes": [
                            {
                                "scene": i,
                                "summary": f"Wide day shelf scene {i}; hero grounded with crisp white-sclera eyes.",
                                "repairRoute": None,
                                "exceptions": {},
                            }
                            for i in range(1, 6)
                        ],
                    }
                ),
                encoding="utf-8",
            )
            (qa_dir / "alignment_facts_delta.json").write_text(
                json.dumps(
                    {
                        "schemaVersion": 3,
                        "episode": "ep01",
                        "passed": True,
                        "blocking_count": 0,
                        "audited_scenes": [1, 2, 3, 4, 5],
                        "exceptions": [],
                    }
                ),
                encoding="utf-8",
            )

            errs, _ = qa_expand_facts(
                proj,
                "ep01",
                gate1_id="11111111-2222-3333-4444-555555555555",
                gate1_model="Gemini Helium (Medium)",
                gate2_id="ext:gemini-api:run-20270102-01",
                gate2_model="Gemini Hydrogen (Medium)",
            )
            self.assertEqual(errs, [])
            self.assertTrue((proj / "episodes" / "ep01" / "QC_REPORT.md").exists())

            record_gate(
                proj,
                "ep01",
                "visual_qc",
                passed=True,
                details="Pass 1",
                report_path="episodes/ep01/QC_REPORT.md",
                qc_json_path="episodes/ep01/visual_qc_result.json",
            )

            # Mutate ONLY scene 3 -> verify-facts fails closed; delta-plan marks ONLY [2, 3, 4]
            (proj / "episodes" / "ep01" / "images" / "scene_03.jpg").write_bytes(b"SCENE_3_V2")
            stale_errs, _ = qa_verify_facts(proj, "ep01")
            self.assertTrue(any("Scene 03 [FACTS-STALE]" in e for e in stale_errs))

            plan1 = compute_delta_qc_plan(proj, "ep01")
            self.assertTrue(plan1["anchor_audit_cached"])
            self.assertEqual(plan1["dirty_scenes_gate1"], [2, 3, 4])
            self.assertEqual(plan1["reusable_scenes_gate1"], [1, 5])
            self.assertEqual(plan1["dirty_scenes_gate2"], [2, 3, 4])

            # Delta re-audit ONLY scenes [2, 3, 4]
            (qa_dir / "visual_facts_delta.json").write_text(
                json.dumps(
                    {
                        "schemaVersion": 3,
                        "episode": "ep01",
                        "anchor_sheet_passed": True,
                        "audited_scenes": [2, 3, 4],
                        "scenes": [
                            {
                                "scene": i,
                                "summary": f"Updated scene {i} verified crisp and grounded on shelf.",
                                "repairRoute": None,
                                "exceptions": {},
                            }
                            for i in (2, 3, 4)
                        ],
                    }
                ),
                encoding="utf-8",
            )
            (qa_dir / "alignment_facts_delta.json").write_text(
                json.dumps(
                    {
                        "schemaVersion": 3,
                        "episode": "ep01",
                        "passed": True,
                        "blocking_count": 0,
                        "audited_scenes": [2, 3, 4],
                        "exceptions": [],
                    }
                ),
                encoding="utf-8",
            )
            errs2, _ = qa_expand_facts(
                proj,
                "ep01",
                gate1_id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
                gate1_model="Gemini Helium (Medium)",
                gate2_id="ext:gemini-api:run-20270102-02",
                gate2_model="flash",
            )
            self.assertEqual(errs2, [])
            qc_res = json.loads((proj / "episodes" / "ep01" / "visual_qc_result.json").read_text(encoding="utf-8"))
            self.assertEqual(qc_res["reused_scenes_gate1"], [1, 5])
            self.assertEqual(qc_res["reused_scenes_gate2"], [1, 5])

            record_gate(
                proj,
                "ep01",
                "visual_qc",
                passed=True,
                details="Delta PASS",
                report_path="episodes/ep01/QC_REPORT.md",
                qc_json_path="episodes/ep01/visual_qc_result.json",
            )

            # Mutate ONLY cat.jpg anchor -> ONLY scene 3 invalidated for Gate 1; 0 invalidated for Gate 2
            (proj / "assets" / "cat.jpg").write_bytes(b"CAT_V2")
            plan2 = compute_delta_qc_plan(proj, "ep01", include_neighbors=False)
            self.assertFalse(plan2["anchor_audit_cached"])
            self.assertEqual(plan2["dirty_scenes_gate1"], [3])
            self.assertEqual(plan2["reusable_scenes_gate1"], [1, 2, 4, 5])
            self.assertEqual(plan2["dirty_scenes_gate2"], [])


if __name__ == "__main__":
    unittest.main()
