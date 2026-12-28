"""
Automated unit test suite for Google Flow Story Studio scripts.
Run with:
    python -m unittest discover -s tests -v
"""

from __future__ import annotations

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

import export_video
import gate_ledger
import generate_audio
import lint_prompts
import orpheus_engine
import qa_media
import seedvc_bridge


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
        # Build 3 valid 7-token frames, with frame 1 containing one out-of-range token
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
    def test_strip_emotion_tags_for_kokoro_and_edge(self) -> None:
        self.assertEqual(
            generate_audio._strip_emotion_tags("<gasp> Wait—who turned off the sun? <sigh>"),
            "Wait—who turned off the sun?",
        )

    def test_lint_checks_speech_text_speaker_cast_nonverbal_and_user_mode(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ep_dir = root / "episodes" / "ep01"
            ep_dir.mkdir(parents=True)
            cfg = {
                "projectTitle": "Test Show",
                "visualStyle": {"forbiddenKeywords": ["Disney"], "soloCloseupRiskWords": []},
                "setMaps": {"kitchen": {"fixedSides": {"radio": "right"}}},
                "anchors": {
                    "characters": [
                        {"id": "hero", "promptAlias": "the tiny biscuit hero", "nonVerbal": False},
                        {"id": "mime", "promptAlias": "the silent ivory mime", "nonVerbal": True},
                    ]
                },
                "audio": {
                    "engine": "kokoro",
                    "cast": {"narrator": {"voice": "bm_george"}, "hero": {"voice": "am_puck"}},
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
                        "prompt": "Near the cream radio as the tiny biscuit hero glances left.",
                        "text": "Normal caption text.",
                        "speechText": "Shhh! A weight settled over the room.",
                    },
                    {
                        "scene": 2,
                        "speaker": "unknown_actor",
                        "camera": "static",
                        "anchors": ["hero"],
                        "prompt": "The tiny biscuit hero stands still.",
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
            # speechText trap caught
            self.assertTrue(any("[TTS]" in e and "Shhh" in e for e in errors))
            # unknown speaker caught
            self.assertTrue(any("[SPEAKER]" in e and "unknown_actor" in e for e in errors))
            # nonVerbal character speaking caught
            self.assertTrue(any("[SPEAKER]" in e and "mime" in e for e in errors))
            # character glancing left near radio must NOT false-positive [SET-GEOGRAPHY]
            self.assertFalse(any("[SET-GEOGRAPHY]" in e for e in errors))
            # AI-slop warning present in default ai mode
            self.assertTrue(any("[AI-SLOP]" in w for w in warnings))

            # User-written mode suppresses AI-slop/pacing nags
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
                    {
                        "scene": 1,
                        "speaker": "narrator",
                        "camera": "static",
                        "text": "Hello world.",
                    }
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

            # 1. Valid analog tapeSpeed & valid voiceCloneRef on separate characters -> 0 errors
            errs = run_lint_with_cast(
                {
                    "narrator": {"voice": "dan", "temperature": 0.55},
                    "elder": {"voice": "leo", "tapeSpeed": 0.90, "bassGainDb": 3.0, "trebleGainDb": -1.5},
                    "hero": {"voice": "zac", "voiceCloneRef": "assets/voice_anchors/hero.wav", "voiceCloneSteps": 25},
                }
            )
            self.assertEqual(errs, [])

            # 2. Deprecated pitchSemitones is always rejected
            errs = run_lint_with_cast(
                {
                    "narrator": {"voice": "dan"},
                    "elder": {"voice": "leo", "pitchSemitones": -1.5},
                }
            )
            self.assertTrue(any("pitchSemitones" in e for e in errs), errs)

            # 3. tapeSpeed outside 0.85..1.08 is rejected (both too low and too high)
            errs_low = run_lint_with_cast(
                {"narrator": {"voice": "dan"}, "elder": {"voice": "leo", "tapeSpeed": 0.80}}
            )
            self.assertTrue(any("tapeSpeed" in e for e in errs_low), errs_low)

            errs_high = run_lint_with_cast(
                {"narrator": {"voice": "dan"}, "elder": {"voice": "leo", "tapeSpeed": 1.12}}
            )
            self.assertTrue(any("tapeSpeed" in e for e in errs_high), errs_high)

            # 4. Non-1.0 tapeSpeed + voiceCloneRef on same speaker is mutually exclusive
            errs_both = run_lint_with_cast(
                {
                    "narrator": {"voice": "dan"},
                    "hero": {
                        "voice": "zac",
                        "tapeSpeed": 0.92,
                        "voiceCloneRef": "assets/voice_anchors/hero.wav",
                    },
                }
            )
            self.assertTrue(any("mutually exclusive" in e for e in errs_both), errs_both)

            # 5. Missing voiceCloneRef path on disk is caught
            errs_missing = run_lint_with_cast(
                {
                    "narrator": {"voice": "dan"},
                    "ghost": {"voice": "leo", "voiceCloneRef": "assets/voice_anchors/missing.wav"},
                }
            )
            self.assertTrue(any("missing on disk" in e for e in errs_missing), errs_missing)

    def test_seedvc_bridge_raises_actionable_message_when_not_installed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_plugin = Path(td)
            src = fake_plugin / "in.wav"
            ref = fake_plugin / "ref.wav"
            out = fake_plugin / "out.wav"
            src.write_bytes(b"in")
            ref.write_bytes(b"ref")
            with self.assertRaises(RuntimeError) as ctx:
                seedvc_bridge.convert_voice(src, ref, out, plugin_dir=fake_plugin)
            self.assertIn("install_seedvc.ps1", str(ctx.exception))


class TestQaMediaAndGateLedger(unittest.TestCase):
    def test_normalize_words_possessive_and_contractions(self) -> None:
        self.assertEqual(
            qa_media._normalize_words("Steve's jar wasn't Aunt Clara's"),
            ["steves", "jar", "was", "not", "aunt", "claras"],
        )

    def test_proper_noun_prompt_uses_project_title_and_clean_names(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = {
                "projectTitle": "CRUMB HOUSE",
                "anchors": {
                    "characters": [
                        {"id": "steve", "flowName": "Steve_v2"},
                        {"id": "aunt_clara", "flowName": "Aunt Clara"},
                    ],
                    "locations": [{"id": "kitchen_day", "flowName": "Kitchen_Day_2Jar"}],
                    "props": [{"id": "glass_jar", "flowName": "Glass_Jar"}],
                },
            }
            (root / "story_config.json").write_text(json.dumps(cfg), encoding="utf-8")
            prompt = qa_media._build_proper_noun_prompt(root)
            assert prompt is not None
            self.assertIn("CRUMB HOUSE", prompt)
            self.assertIn("Steve", prompt)
            self.assertIn("Aunt Clara", prompt)
            self.assertNotIn("Kitchen_Day", prompt)
            self.assertNotIn("kitchen day", prompt)

    def test_find_export_mp4_respects_season_and_mtime(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "exports").mkdir()
            (root / "episodes" / "ep01").mkdir(parents=True)
            (root / "story_config.json").write_text(json.dumps({"projectTitle": "Show"}), encoding="utf-8")
            (root / "season_manifest.json").write_text(json.dumps({"season": 2}), encoding="utf-8")
            (root / "episodes" / "ep01" / "episode.json").write_text(
                json.dumps({"number": 1, "title": "Alpha", "scenes": []}), encoding="utf-8"
            )
            old_s1 = root / "exports" / "Show_S01E01_Zulu.mp4"
            new_s2 = root / "exports" / "Show_S02E01_Alpha.mp4"
            old_s1.write_bytes(b"s1")
            time.sleep(0.02)
            new_s2.write_bytes(b"s2")

            found = gate_ledger.find_export_mp4(root, "ep01")
            self.assertEqual(found, new_s2)

    def test_gate_ledger_scoped_hashing_and_anchor_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "assets" / "anchors").mkdir(parents=True)
            (root / "episodes" / "ep01" / "images").mkdir(parents=True)
            anchor_img = root / "assets" / "anchors" / "hero.jpg"
            scene_img = root / "episodes" / "ep01" / "images" / "scene_01.jpg"
            anchor_img.write_bytes(b"anchor-v1")
            scene_img.write_bytes(b"scene-v1")

            cfg = {
                "projectTitle": "Test",
                "anchors": {"characters": [{"id": "hero", "localImage": "assets/anchors/hero.jpg"}]},
                "video": {"endCardPrompt": "OLD PROMPT"},
            }
            ep = {
                "number": 1,
                "title": "Ep1",
                "scenes": [{"scene": 1, "image": "episodes/ep01/images/scene_01.jpg", "text": "Hi"}],
            }
            (root / "story_config.json").write_text(json.dumps(cfg), encoding="utf-8")
            (root / "episodes" / "ep01" / "episode.json").write_text(json.dumps(ep), encoding="utf-8")
            report = root / "episodes" / "ep01" / "QC_REPORT.md"
            report.write_text("# QC PASS\n", encoding="utf-8")

            gate_ledger.record_gate(root, "ep01", "visual_qc", True, "ok", report_path=str(report))
            ok, failures = gate_ledger.verify_gates(root, "ep01", ["visual_qc"])
            self.assertTrue(ok, failures)

            # Cosmetic video setting change must NOT invalidate visual_qc
            cfg["video"]["endCardPrompt"] = "NEW PROMPT"
            (root / "story_config.json").write_text(json.dumps(cfg), encoding="utf-8")
            ok, failures = gate_ledger.verify_gates(root, "ep01", ["visual_qc"])
            self.assertTrue(ok, failures)

            # Replacing an anchor image MUST invalidate visual_qc
            anchor_img.write_bytes(b"anchor-v2")
            ok, failures = gate_ledger.verify_gates(root, "ep01", ["visual_qc"])
            self.assertFalse(ok)
            self.assertTrue(any("anchors" in f for f in failures))

    def test_select_cold_open_graceful_fallback(self) -> None:
        scenes = [{"scene": 1, "mood": "cold", "speaker": "hero", "text": "Whoa!"}]
        shots, voice = export_video.select_cold_open_scenes(
            scenes, {"coldOpen": {"shotScenes": [99], "voiceScene": 99}}
        )
        self.assertEqual(len(shots), 3)
        self.assertEqual(voice["scene"], 1)


if __name__ == "__main__":
    unittest.main()
