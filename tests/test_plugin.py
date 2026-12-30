"""
Automated unit test suite for Google Flow Story Studio scripts (v6).
Run with:
    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))
os.environ["FLOW_STUDIO_SKIP_VENV_REEXEC"] = "1"

import compile_prompts
import crop_scene
import export_video
import flow_telemetry
import flow_workspace
import gate_ledger
import generate_audio
import lint_prompts
import orpheus_engine
import qa_media
import scaffold_project


def _make_textured_image(path: Path, size: tuple[int, int] = (1280, 720), blur_radius: float = 0.0, seed: int = 0) -> None:
    from PIL import Image, ImageDraw, ImageFilter

    im = Image.new("RGB", size, (40 + seed * 15, 50 + seed * 10, 70))
    draw = ImageDraw.Draw(im)
    # Multi-color wall/floor/fixture regions reaching borders (full-room look)
    draw.rectangle([0, 0, size[0] // 2, size[1] // 2], fill=(210, 185, 140))
    draw.rectangle([size[0] // 2, size[1] // 2, size[0], size[1]], fill=(30, 60, 80))
    for x in range(0, size[0], 32):
        draw.line([(x, 0), (x, size[1])], fill=(180, 140, 90), width=3)
    for y in range(0, size[1], 32):
        draw.line([(0, y), (size[0], y)], fill=(90, 170, 150), width=3)
    draw.rectangle([size[0] // 4 + seed * 10, size[1] // 4, 3 * size[0] // 4, 3 * size[1] // 4], outline=(240, 220, 120), width=6)
    if blur_radius > 0:
        im = im.filter(ImageFilter.GaussianBlur(radius=blur_radius))
    path.parent.mkdir(parents=True, exist_ok=True)
    im.save(path, format="JPEG", quality=92)


def _make_isolated_studio_anchor(path: Path, size: tuple[int, int] = (1024, 576)) -> None:
    from PIL import Image, ImageDraw

    im = Image.new("RGB", size, (235, 232, 225))
    draw = ImageDraw.Draw(im)
    # Centered character silhouette, leaving clean neutral outer 6% border
    draw.ellipse([size[0] // 3, size[1] // 5, 2 * size[0] // 3, 4 * size[1] // 5], fill=(160, 100, 50), outline=(20, 20, 20), width=5)
    path.parent.mkdir(parents=True, exist_ok=True)
    im.save(path, format="JPEG", quality=92)


class TestSubtitleWrapping(unittest.TestCase):
    def test_long_unpunctuated_clause_never_truncates_words(self) -> None:
        long_line = " ".join(["unbelievable"] * 16)
        chunks = export_video.wrap_caption_chunks(long_line, max_line=42, max_lines=2)
        out_words = [w for c in chunks for w in c.split()]
        self.assertEqual(out_words, long_line.split())
        for chunk in chunks:
            lines = chunk.splitlines()
            self.assertLessEqual(len(lines), 2)
            for ln in lines:
                self.assertLessEqual(len(ln), 42)


class TestOrpheusFraming(unittest.TestCase):
    def test_glitched_token_drops_only_its_own_frame(self) -> None:
        def make_frame(val: int, bad_slot: int | None = None) -> str:
            toks = []
            for slot in range(7):
                c = 5000 if slot == bad_slot else val
                toks.append(f"<custom_token_{c + 10 + slot * 4096}>")
            return "".join(toks)

        raw = make_frame(100) + make_frame(200, bad_slot=2) + make_frame(300)
        l0, l1, l2 = orpheus_engine.decode_orpheus_token_frames(raw)
        self.assertEqual(l0, [100, 300])
        self.assertEqual(l1, [100, 100, 300, 300])
        self.assertEqual(l2, [100, 100, 100, 100, 300, 300, 300, 300])


class TestAudioAndLint(unittest.TestCase):
    def test_lint_checks_speech_text_speaker_cast_nonverbal_and_user_mode(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ep_dir = root / "episodes" / "ep01"
            ep_dir.mkdir(parents=True)
            cfg = {
                "projectTitle": "Test Show",
                "visualStyle": {"forbiddenKeywords": ["Disney"], "soloCloseupRiskWords": []},
                "setMaps": {"room": {"fixedSides": {"lantern": "right"}}},
                "anchors": {
                    "characters": [
                        {"id": "hero", "promptAlias": "the tiny wooden hero", "nonVerbal": False},
                        {"id": "mime", "promptAlias": "the silent ivory mime", "nonVerbal": True},
                    ]
                },
                "audio": {
                    "engine": "orpheus",
                    "orpheusCast": {"narrator": {"voice": "dan"}, "hero": {"voice": "zac"}},
                },
            }
            ep = {
                "number": 1,
                "title": "Pilot",
                "scenes": [
                    {
                        "scene": 1,
                        "speaker": "hero",
                        "camera": "zoom-in",
                        "anchors": ["hero"],
                        "prompt": "Near the brass lantern as the tiny wooden hero glances left.",
                        "text": "Normal caption text.",
                        "speechText": "Shhh! A weight settled over the room.",
                    },
                    {
                        "scene": 2,
                        "speaker": "unknown_actor",
                        "camera": "static",
                        "anchors": ["hero"],
                        "prompt": "The tiny wooden hero stands still.",
                        "text": "Hello there.",
                    },
                    {
                        "scene": 3,
                        "speaker": "mime",
                        "camera": "static",
                        "anchors": ["mime"],
                        "prompt": "The silent ivory mime waves.",
                        "text": "I should not talk.",
                    },
                ],
            }
            (root / "story_config.json").write_text(json.dumps(cfg), encoding="utf-8")
            (ep_dir / "episode.json").write_text(json.dumps(ep), encoding="utf-8")

            errors, warnings = lint_prompts.lint_episode(root, "ep01")
            self.assertTrue(any("[TTS]" in e and "Shhh" in e for e in errors))
            self.assertTrue(any("[SPEAKER]" in e and "unknown_actor" in e for e in errors))
            self.assertTrue(any("[SPEAKER]" in e and "mime" in e for e in errors))
            self.assertFalse(any("[SET-GEOGRAPHY]" in e for e in errors))
            self.assertTrue(any("[AI-SLOP]" in w for w in warnings))

            _, uw_warnings = lint_prompts.lint_episode(root, "ep01", authoring_mode="user_written")
            self.assertFalse(any("[AI-SLOP]" in w for w in uw_warnings))

    def test_lint_audio_cast_voice_shaping_rules(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ep_dir = root / "episodes" / "ep01"
            ep_dir.mkdir(parents=True)
            voice_dir = root / "assets" / "voice_anchors"
            voice_dir.mkdir(parents=True)
            valid_ref = voice_dir / "hero.wav"
            valid_ref.write_bytes(b"RIFF0000WAVEfmt ")

            ep = {
                "number": 1,
                "title": "Pilot",
                "scenes": [
                    {"scene": 1, "speaker": "narrator", "camera": "static", "anchors": ["hero"], "prompt": "Test.", "text": "Hello world."}
                ],
            }
            (ep_dir / "episode.json").write_text(json.dumps(ep), encoding="utf-8")

            def run_lint_with_cast(orpheus_cast: dict) -> list[str]:
                cfg = {
                    "projectTitle": "Test Show",
                    "audio": {"engine": "orpheus", "orpheusCast": orpheus_cast},
                }
                (root / "story_config.json").write_text(json.dumps(cfg), encoding="utf-8")
                errs, _ = lint_prompts.lint_episode(root, "ep01")
                return [e for e in errs if "[AUDIO-CAST]" in e]

            self.assertEqual(
                run_lint_with_cast({
                    "narrator": {"voice": "dan", "temperature": 0.55},
                    "elder": {"voice": "leo", "tapeSpeed": 0.90},
                    "hero": {"voice": "zac", "voiceCloneRef": "assets/voice_anchors/hero.wav"},
                }),
                [],
            )
            self.assertTrue(any("pitchSemitones" in e for e in run_lint_with_cast({"narrator": {"voice": "dan"}, "elder": {"voice": "leo", "pitchSemitones": -1.5}})))
            self.assertTrue(any("tapeSpeed" in e for e in run_lint_with_cast({"narrator": {"voice": "dan"}, "elder": {"voice": "leo", "tapeSpeed": 0.80}})))
            self.assertTrue(any("mutually exclusive" in e for e in run_lint_with_cast({"narrator": {"voice": "dan"}, "hero": {"voice": "zac", "tapeSpeed": 0.92, "voiceCloneRef": "assets/voice_anchors/hero.wav"}})))
            self.assertTrue(any("missing on disk" in e for e in run_lint_with_cast({"narrator": {"voice": "dan"}, "ghost": {"voice": "leo", "voiceCloneRef": "assets/voice_anchors/missing.wav"}})))

    def test_v6_compiler_and_zero_plate_loophole_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "assets" / "anchors").mkdir(parents=True)
            (root / "episodes" / "ep01").mkdir(parents=True)
            plate_file = root / "assets" / "anchors" / "plate_med.jpg"
            _make_textured_image(plate_file)

            cfg = {
                "projectTitle": "Clockwork Vault",
                "visualStyle": {
                    "promptPrefix": "2D hand-drawn animated TV still frame, bold ink outlines, gouache background",
                    "forbiddenKeywords": ["Disney"],
                    "soloCloseupRiskWords": ["panicking"],
                },
                "colorPalettes": {"warm_day": {"description": "warm amber daylight"}},
                "setMaps": {
                    "vault": {
                        "cameraZones": {
                            "med_day": {
                                "flowName": "PLATE_S01_Vault_Med",
                                "localImage": "assets/anchors/plate_med.jpg",
                                "lightingMood": "warm_day",
                                "defaultShotScale": "medium",
                                "bakedProps": ["brass_box"],
                                "inspectionRois": [[0.1, 0.1, 0.5, 0.6]],
                            }
                        },
                        "floorplan": {
                            "cameraPoses": {
                                "text_only_ceiling": {"visible_walls": ["northWall"]}
                            }
                        },
                    }
                },
                "anchors": {
                    "characters": [
                        {
                            "id": "pip",
                            "flowName": "CHAR_Pip",
                            "localImage": "assets/anchors/pip.jpg",
                            "isolatedStudioBg": True,
                            "promptAlias": "the small brass automaton Pip",
                            "positiveSurfacePhrase": "smooth brushed bronze torso",
                            "scaleRuler": "4 inches tall, reaching mid-height of the brass box",
                            "forbiddenTraits": ["rust spots"],
                        }
                    ],
                    "props": [
                        {"id": "brass_box", "flowName": "PROP_Brass_Box", "localImage": "assets/anchors/box.jpg"},
                        {"id": "silver_key", "flowName": "PROP_Silver_Key", "localImage": "assets/anchors/key.jpg"},
                    ],
                },
                "audio": {"engine": "orpheus", "orpheusCast": {"narrator": {"voice": "dan"}, "pip": {"voice": "zac"}}},
            }
            ep = {
                "number": 1,
                "title": "Gears",
                "scenes": [
                    {
                        "scene": 1,
                        "speaker": "pip",
                        "camera": "zoom-in",
                        "cameraZone": "med_day",
                        "text": "I found the key.",
                        "visualSpec": {
                            "shotScale": "medium",
                            "cameraAngle": "eye_level",
                            "cameraZone": "med_day",
                            "lightingMood": "warm_day",
                            "subjects": [{"id": "pip", "pose": "holding up a tiny key", "expression": "wide-eyed relief"}],
                            "activeProps": [{"id": "brass_box"}, {"id": "silver_key", "state": "gleaming"}],
                            "atomicAction": "Pip lifts the silver key beside the brass box",
                            "surfaceContact": "Pip's feet rest flat on the oak shelf",
                        },
                    },
                    {
                        "scene": 2,
                        "speaker": "narrator",
                        "camera": "static",
                        "cameraZone": "text_only_ceiling",
                        "anchors": ["pip"],
                        "prompt": "Upward view of the ceiling.",
                        "text": "The ceiling creaked.",
                    },
                ],
            }
            (root / "story_config.json").write_text(json.dumps(cfg), encoding="utf-8")
            (root / "episodes" / "ep01" / "episode.json").write_text(json.dumps(ep), encoding="utf-8")

            res = compile_prompts.compile_episode(root, "ep01", write=True)
            self.assertEqual(res["compiled_count"], 1)
            ep_after = json.loads((root / "episodes" / "ep01" / "episode.json").read_text(encoding="utf-8"))
            s1 = ep_after["scenes"][0]
            # bakedProps ('brass_box') automatically excluded from attachmentManifest, 'silver_key' kept
            att_ids = [a["id"] for a in s1["attachmentManifest"]]
            self.assertIn("med_day", att_ids)
            self.assertIn("pip", att_ids)
            self.assertIn("silver_key", att_ids)
            self.assertNotIn("brass_box", att_ids)
            self.assertLessEqual(len(s1["attachmentManifest"]), 4)
            self.assertIn("4 inches tall", s1["prompt"])
            self.assertIn("PLATE_S01_Vault_Med", s1["prompt"])

            # Lint catches text_only_ceiling zero-plate loophole
            errors, _ = lint_prompts.lint_episode(root, "ep01")
            self.assertTrue(any("[ZONE-NO-PLATE]" in e and "text_only_ceiling" in e for e in errors), errors)
            # Scene 1 compiled prompt passes without drift or baked-prop error
            self.assertFalse(any("Scene 01" in e for e in errors), errors)


class TestCropSceneV6(unittest.TestCase):
    def test_crop_rejects_upscale_above_1_5x_and_allows_2k_safe_crop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            img_1k = root / "wide_1k.jpg"
            img_2k = root / "wide_2k.jpg"
            _make_textured_image(img_1k, size=(1280, 720))
            _make_textured_image(img_2k, size=(2560, 1440))

            # Tight 0.45 box on 1K -> 576x324 cropped to 1920x1080 = 3.33x upscale -> BLOCKED
            with self.assertRaises(ValueError) as ctx:
                crop_scene.crop_to_aspect(img_1k, root / "out_fail.jpg", (0.1, 0.1, 0.55, 0.55))
            self.assertIn("[CROP-UPSCALE-BLOCKED]", str(ctx.exception))

            # 0.60 box on 2K -> 1536x864 cropped to 1920x1080 = 1.25x upscale -> PASSES
            out_ok, info = crop_scene.crop_to_aspect_with_info(img_2k, root / "out_ok.jpg", (0.1, 0.1, 0.7, 0.7))
            self.assertTrue(out_ok.exists())
            self.assertLessEqual(info["upscale_factor"], 1.5)


class TestQaMediaAndGateLedgerV6(unittest.TestCase):
    def test_normalize_words_possessive_and_contractions(self) -> None:
        self.assertEqual(
            qa_media._normalize_words("Hero's box wasn't Clara's"),
            ["heros", "box", "was", "not", "claras"],
        )

    def test_studio_isolation_and_laplacian_blur_sensors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ep_dir = root / "episodes" / "ep01"
            (ep_dir / "images").mkdir(parents=True)
            (root / "assets" / "anchors").mkdir(parents=True)

            good_anchor = root / "assets" / "anchors" / "char_ok.jpg"
            bad_anchor = root / "assets" / "anchors" / "prop_room.jpg"
            _make_isolated_studio_anchor(good_anchor)
            _make_textured_image(bad_anchor, size=(1280, 720))

            # 3 sharp distinct scenes + 1 heavily blurred scene in same mood
            for idx in (1, 2, 3):
                _make_textured_image(ep_dir / "images" / f"scene_{idx:02d}.jpg", size=(1280, 720), seed=idx)
            _make_textured_image(ep_dir / "images" / "scene_04.jpg", size=(1280, 720), blur_radius=8.0, seed=4)

            cfg = {
                "projectTitle": "Sensor Test",
                "anchors": {
                    "characters": [{"id": "hero", "localImage": "assets/anchors/char_ok.jpg", "isolatedStudioBg": True}],
                    "props": [{"id": "badprop", "localImage": "assets/anchors/prop_room.jpg", "isolatedStudioBg": True}],
                },
                "setMaps": {
                    "stage": {
                        "invariants": [
                            {"id": "wall_clock", "appliesToZones": [], "question": "Is clock intact?", "checkType": "bool", "expected": True, "severity": "hard_blocker"}
                        ]
                    }
                },
            }
            ep = {
                "number": 1,
                "title": "Sensors",
                "scenes": [
                    {"scene": i, "mood": "day", "image": f"episodes/ep01/images/scene_{i:02d}.jpg", "anchors": ["hero"], "text": f"Line {i}"}
                    for i in range(1, 5)
                ],
            }
            (root / "story_config.json").write_text(json.dumps(cfg), encoding="utf-8")
            (ep_dir / "episode.json").write_text(json.dumps(ep), encoding="utf-8")

            errors, _ = qa_media.qa_images(root, "ep01")
            self.assertTrue(any("[ANCHOR-NOT-ISOLATED]" in e and "badprop" in e for e in errors), errors)
            self.assertFalse(any("[ANCHOR-NOT-ISOLATED]" in e and "hero" in e for e in errors), errors)
            self.assertTrue(any("Scene 04" in e and "[IMG-BLUR-OUTLIER]" in e for e in errors), errors)
            self.assertTrue((ep_dir / "_anchors_cast.jpg").exists())
            self.assertTrue((ep_dir / "_expected_facts_schema_ep01.json").exists())

    def test_v6_verify_facts_and_spoken_script_hash_decoupling(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ep_dir = root / "episodes" / "ep01"
            (ep_dir / "images").mkdir(parents=True)
            (ep_dir / "audio").mkdir(parents=True)
            (root / "assets" / "anchors").mkdir(parents=True)

            anchor_img = root / "assets" / "anchors" / "hero.jpg"
            _make_isolated_studio_anchor(anchor_img)
            scene_img = ep_dir / "images" / "scene_01.jpg"
            _make_textured_image(scene_img)
            aud_file = ep_dir / "audio" / "scene_01.mp3"
            aud_file.write_bytes(b"ID3fakeaudio")

            cfg = {
                "projectTitle": "Decouple Test",
                "qualityControl": {"criticModelPreference": ["Gemini Helium (High)", "pro"]},
                "anchors": {
                    "characters": [{"id": "hero", "localImage": "assets/anchors/hero.jpg", "isolatedStudioBg": True, "immutableTraits": ["red scarf"]}]
                },
                "audio": {"engine": "orpheus", "orpheusCast": {"narrator": {"voice": "dan"}}},
            }
            ep = {
                "number": 1,
                "title": "Ep1",
                "scenes": [
                    {
                        "scene": 1,
                        "speaker": "narrator",
                        "image": "episodes/ep01/images/scene_01.jpg",
                        "audio": "episodes/ep01/audio/scene_01.mp3",
                        "anchors": ["hero"],
                        "prompt": "Original visual prompt.",
                        "text": "Spoken line one.",
                    }
                ],
            }
            (root / "story_config.json").write_text(json.dumps(cfg), encoding="utf-8")
            (ep_dir / "episode.json").write_text(json.dumps(ep), encoding="utf-8")

            # Record audio_qa & audio_review, then modify ONLY visual prompt -> audio gates MUST remain valid!
            gate_ledger.record_gate(root, "ep01", "audio_qa", True, "ok")
            gate_ledger.record_gate(root, "ep01", "audio_review", True, "ok")
            ep["scenes"][0]["prompt"] = "Updated visual prompt only."
            (ep_dir / "episode.json").write_text(json.dumps(ep), encoding="utf-8")
            ok_aud, fails_aud = gate_ledger.verify_gates(root, "ep01", ["audio_qa", "audio_review"])
            self.assertTrue(ok_aud, fails_aud)

            # Generate schema + valid v2 visual_facts.json + alignment_facts.json + hash-bound visual_qc_result.json
            qa_media.qa_images(root, "ep01")
            facts_p = ep_dir / "visual_facts.json"
            facts_p.write_text(
                json.dumps({
                    "schemaVersion": 2,
                    "episode": "ep01",
                    "anchor_sheet_passed": True,
                    "scenes": [
                        {
                            "scene": 1,
                            "checks": {
                                "grounding_ok": {"observation": "Hero feet rest squarely on floor.", "status": "pass"},
                                "scale_ok": {"observation": "Hero height matches room scale.", "status": "pass"},
                                "char_hero_traits": {"observation": "Red scarf is clearly visible around neck.", "status": "pass"},
                            },
                        }
                    ],
                }),
                encoding="utf-8",
            )
            align_p = ep_dir / "alignment_facts.json"
            align_p.write_text(
                json.dumps({
                    "schemaVersion": 2,
                    "episode": "ep01",
                    "passed": True,
                    "blocking_count": 0,
                    "scenes": [{"scene": 1, "observation": "Image matches spoken line.", "status": "pass", "severity": "none"}],
                }),
                encoding="utf-8",
            )

            f_errs, _ = qa_media.qa_verify_facts(root, "ep01")
            self.assertEqual(f_errs, [])

            qc_p = ep_dir / "visual_qc_result.json"
            qc_p.write_text(
                json.dumps({
                    "schemaVersion": 2,
                    "episode": "ep01",
                    "audited_scenes": [1],
                    "critical_count": 0,
                    "high_count": 0,
                    "minor_silhouette_violations": 0,
                    "schema_violations": 0,
                    "anchor_sheet_passed": True,
                    "gate1_auditor_id": "11111111-2222-3333-4444-555555555555",
                    "gate1_model": "Gemini Helium (High)",
                    "gate2_passed": True,
                    "gate2_auditor_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
                    "gate2_model": "Gemini Helium (High)",
                    "images_sha256": gate_ledger.compute_images_hash(root, "ep01"),
                    "anchors_sha256": gate_ledger.compute_anchors_hash(root, "ep01"),
                    "facts_sha256": hashlib.sha256(facts_p.read_bytes()).hexdigest(),
                    "alignment_sha256": hashlib.sha256(align_p.read_bytes()).hexdigest(),
                }),
                encoding="utf-8",
            )
            report = ep_dir / "QC_REPORT.md"
            report.write_text("# QC PASS\n", encoding="utf-8")
            gate_ledger.record_gate(root, "ep01", "visual_qc", True, "PASS", report_path=str(report), qc_json_path=str(qc_p))
            ok_v, fails_v = gate_ledger.verify_gates(root, "ep01", ["visual_qc"])
            self.assertTrue(ok_v, fails_v)

    def test_flow_telemetry_fpr_and_edit_rescue_rate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Scene 1: first-pass PASS
            flow_telemetry.append_attempt(
                root, "ep01", scene=1, attempt=1, action="generate", resolution="1k",
                attachments=["PLATE_A", "CHAR_X"], prompt_hash="h1", outcome="downloaded",
                gate_verdict="pass", kept_as_best=True,
            )
            # Scene 2: attempt 1 fail (trait_dot), attempt 2 flow_local_edit PASS
            flow_telemetry.append_attempt(
                root, "ep01", scene=2, attempt=1, action="generate", resolution="1k",
                attachments=["PLATE_A", "CHAR_X"], prompt_hash="h2", outcome="downloaded",
                gate_verdict="fail", defect_codes=["STRAY_DOT"], kept_as_best=True,
            )
            flow_telemetry.append_attempt(
                root, "ep01", scene=2, attempt=2, action="flow_local_edit", resolution="1k",
                attachments=["S02_cand1"], prompt_hash="h2e", outcome="downloaded",
                gate_verdict="pass", kept_as_best=True,
            )
            summary = flow_telemetry.summarize_episode(root, "ep01", write=True)
            self.assertEqual(summary["totalScenesLogged"], 2)
            self.assertEqual(summary["firstPassCount"], 1)
            self.assertAlmostEqual(summary["firstPassRate"], 0.5)
            self.assertAlmostEqual(summary["singleTurnEditRescueRate"], 1.0)
            self.assertEqual(summary["defectPareto"][0]["code"], "STRAY_DOT")


class TestFlowWorkspace(unittest.TestCase):
    def test_naming_conventions_and_slugs(self) -> None:
        slug = flow_workspace.make_story_slug("Clockwork Vault!")
        self.assertEqual(slug, "CLOCKWORK-VAULT")
        self.assertEqual(flow_workspace.library_project_title(slug), "STORY | CLOCKWORK-VAULT | 00-LIB")
        self.assertEqual(flow_workspace.production_project_title(slug, season=1), "STORY | CLOCKWORK-VAULT | S01")
        self.assertEqual(flow_workspace.canonical_anchor_name("characters", "Hero_v2"), "CHAR_Hero_v2")
        self.assertEqual(flow_workspace.canonical_anchor_name("props", "Lantern"), "PROP_Lantern")
        self.assertEqual(flow_workspace.canonical_anchor_name("locations", "Vault_Day", season=1), "PLATE_S01_Vault_Day")

    def test_scaffold_populates_flow_workspace_for_season_2(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "sky_pirates_s02"
            scaffold_project.scaffold_project(root, "Sky Pirates", episodes=3, season=2)
            cfg = json.loads((root / "story_config.json").read_text(encoding="utf-8"))
            fw = cfg["flowWorkspace"]
            self.assertEqual(fw["libraryProject"]["title"], "STORY | SKY-PIRATES | 00-LIB")
            self.assertEqual(fw["productionProject"]["title"], "STORY | SKY-PIRATES | S02")


class TestRenderBlockout(unittest.TestCase):
    def test_render_blockout_creates_valid_16x9_png_with_geometry(self) -> None:
        from PIL import Image
        import render_blockout

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            scene = {
                "setId": "test_room",
                "backgroundColor": "#EAE0CC",
                "cameras": {
                    "side_view": {
                        "pos": [1.0, 0.5, 1.5],
                        "lookAt": [1.5, 3.5, 1.1],
                        "vfovDeg": 50,
                        "width": 320,
                        "height": 180,
                    }
                },
                "elements": [
                    {"type": "checkered_floor", "min": [0, 0, 0], "size": [3, 4, 0], "tileSize": 0.5, "colorA": "#EFE3D4", "colorB": "#D6827B"},
                    {"type": "box", "min": [0.5, 3.2, 0.0], "size": [1.2, 0.6, 0.9], "color": "#6FA48A"},
                    {"type": "box", "min": [0.6, 3.18, 0.1], "size": [0.5, 0.03, 0.6], "color": "#E8BD70"},
                    {"type": "cylinder", "center": [0.8, 3.5, 0.9], "radius": 0.1, "height": 0.2, "color": "#F2EDE4"},
                ],
            }
            out_png = root / "blockout_side.png"
            res = render_blockout.render_camera(scene, "side_view", out_png)
            self.assertTrue(out_png.is_file())
            self.assertEqual(res["size"], [320, 180])
            self.assertGreater(res["polygons"], 10)
            with Image.open(out_png) as im:
                self.assertEqual(im.size, (320, 180))
                # Ensure non-uniform rendered output (multiple distinct colors present)
                self.assertGreater(len(set(im.getdata())), 4)


if __name__ == "__main__":
    unittest.main()
