"""Unit tests for flow_telemetry.py (v3), gate_ledger.py (history), and telemetry_report.py."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import flow_telemetry  # noqa: E402
import gate_ledger  # noqa: E402
import telemetry_report  # noqa: E402


def _write_transcript(brain_dir: Path, cid: str, records: list[dict]) -> Path:
    tf = brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"
    tf.parent.mkdir(parents=True, exist_ok=True)
    tf.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return tf


class TestFlowTelemetryV3(unittest.TestCase):
    def test_fpr_eligibility_pending_two_stage_and_multi_edit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "season_01"
            ep_dir = proj / "episodes" / "ep01"
            ep_dir.mkdir(parents=True)
            # 5 scenes in episode.json (scene 5 will be unlogged)
            (ep_dir / "episode.json").write_text(
                json.dumps({"scenes": [{"scene": i} for i in range(1, 6)]}),
                encoding="utf-8",
            )
            # Mark visual_qc passed in gate_status.json
            (ep_dir / "gate_status.json").write_text(
                json.dumps({"episode": "ep01", "gates": {"visual_qc": {"passed": True}}}),
                encoding="utf-8",
            )

            log_rows = [
                # Scene 1: true first-pass strict
                {
                    "timestamp": "2026-12-29T09:00:00+00:00",
                    "episode": "ep01",
                    "scene": 1,
                    "attempt": 1,
                    "action": "generate",
                    "resolution": "1k",
                    "attachments": ["PLATE_A"],
                    "outcome": "downloaded",
                    "gateVerdict": "pass",
                },
                # Scene 2: downloaded+pending with no retries + visual_qc passed -> resolved pass, not strict
                {
                    "timestamp": "2026-12-29T09:01:00+00:00",
                    "episode": "ep01",
                    "scene": 2,
                    "attempt": 1,
                    "action": "generate",
                    "resolution": "1k",
                    "stage": "stage_a",
                    "attachments": ["PLATE_A"],
                    "outcome": "downloaded",
                    "gateVerdict": "pending",
                },
                # Scene 2 planned Stage B composite (must NOT count as defect edit or break resolved FPR)
                {
                    "timestamp": "2026-12-29T09:02:00+00:00",
                    "episode": "ep01",
                    "scene": 2,
                    "attempt": 2,
                    "action": "flow_local_edit",
                    "resolution": "1k",
                    "stage": "stage_b",
                    "attachments": ["CHAR_Steve"],
                    "outcome": "downloaded",
                    "gateVerdict": "pass",
                },
                # Scene 3: attempt 1 IP block (empty attachments), then 2 defect edits (2nd passes -> NOT 1st-edit rescue)
                {
                    "timestamp": "2026-12-29T09:03:00+00:00",
                    "episode": "ep01",
                    "scene": 3,
                    "attempt": 1,
                    "action": "generate",
                    "resolution": "1k",
                    "attachments": [],
                    "outcome": "ip_blocked",
                    "gateVerdict": "fail",
                    "defectCodes": ["IP_BLOCK"],
                },
                {
                    "timestamp": "2026-12-29T09:04:00+00:00",
                    "episode": "ep01",
                    "scene": 3,
                    "attempt": 2,
                    "action": "flow_local_edit",
                    "resolution": "1k",
                    "trigger": "auto_qc",
                    "attachments": ["PLATE_A"],
                    "outcome": "downloaded",
                    "gateVerdict": "fail",
                    "defectCodes": ["PROP_SCALE"],
                },
                {
                    "timestamp": "2026-12-29T09:05:00+00:00",
                    "episode": "ep01",
                    "scene": 3,
                    "attempt": 3,
                    "action": "flow_local_edit",
                    "resolution": "1k",
                    "trigger": "human_review",
                    "escapedDefect": True,
                    "attachments": ["PLATE_A"],
                    "outcome": "downloaded",
                    "gateVerdict": "pass",
                },
                # Scene 4: partial history (only attempt 5 local edit) -> NOT eligible for FPR!
                {
                    "timestamp": "2026-12-29T09:06:00+00:00",
                    "episode": "ep01",
                    "scene": 4,
                    "attempt": 5,
                    "action": "flow_local_edit",
                    "resolution": "1k",
                    "trigger": "creative_change",
                    "attachments": ["PLATE_A"],
                    "outcome": "downloaded",
                    "gateVerdict": "pass",
                },
            ]
            (ep_dir / "generation_log.jsonl").write_text(
                "\n".join(json.dumps(r) for r in log_rows) + "\n", encoding="utf-8"
            )

            s = flow_telemetry.summarize_episode(proj, "ep01", write=False)
            self.assertEqual(s["fprEligibleScenes"], [1, 2, 3])
            self.assertEqual(s["partialHistoryScenes"], [4])
            self.assertEqual(s["unloggedScenes"], [5])
            self.assertAlmostEqual(s["loggedSceneCoverage"], 0.8)
            self.assertEqual(s["firstPassScenes"], [1])
            self.assertEqual(s["firstPassResolvedScenes"], [1, 2])
            self.assertEqual(s["singleTurnEditAttemptedScenes"], [3, 4])
            self.assertEqual(s["singleTurnEditRescuedScenes"], [4])  # Scene 3 took 2 edits, Scene 4 passed on 1st edit
            self.assertEqual(s["localEditEventualPassScenes"], [3, 4])
            self.assertEqual(s["escapedDefectCount"], 1)
            self.assertEqual(s["escapedDefectScenes"], [3])
            self.assertEqual(s["creativeChangeCount"], 1)
            self.assertEqual(s["topBlockedAttachments"][0]["attachment"], "(unrecorded)")
            self.assertEqual(s["nonStageBAttempts"], 6)


class TestTelemetryReportAndSubagents(unittest.TestCase):
    def test_parallel_stringified_subagents_and_shared_episode_rollup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            brain = root / "brain"
            story = root / "MyStory"
            s1 = story / "season_01"
            s1.mkdir(parents=True)
            (s1 / "story_config.json").write_text(
                json.dumps({"projectTitle": "MY STORY"}), encoding="utf-8"
            )
            for ep in ("ep01", "ep02"):
                (s1 / "episodes" / ep).mkdir(parents=True)
                (s1 / "episodes" / ep / "episode.json").write_text(
                    json.dumps({"scenes": [{"scene": 1}, {"scene": 2}]}), encoding="utf-8"
                )

            main_id = "11111111-1111-1111-1111-111111111111"
            sub_b_id = "22222222-2222-2222-2222-222222222222"
            sub_c_id = "33333333-3333-3333-3333-333333333333"
            missing_id = "44444444-4444-4444-4444-444444444444"

            # Main launches 2 subagents in parallel, responses arrive in REVERSE order!
            _write_transcript(brain, main_id, [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-30T10:00:00Z", "content": "Produce ep01 and ep02"},
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-30T10:00:10Z",
                    "model": "gemini-4-neon-medium",
                    "input_tokens": 10000,
                    "cache_read_tokens": 0,
                    "output_tokens": 500,
                    "tool_calls": [
                        {
                            "name": "invoke_subagent",
                            "args": {
                                "TypeName": "\"browser\"",
                                "Role": "\"Browser Worker\"",
                                "Prompt": "\"Generate images for ep01 scene 1\"",
                            },
                        },
                        {
                            "name": "invoke_subagent",
                            "args": {
                                "TypeName": "\"continuity-inspector\"",
                                "Role": "\"Gate 1 Auditor\"",
                                "Prompt": "\"Audit ep02 visual continuity\"",
                            },
                        },
                    ],
                },
                # Returned in reverse order (sub_c first, then sub_b)
                {"step_index": 2, "type": "GENERIC", "content": f'Created the following subagent: {{ "conversationId": "{sub_c_id}" }}'},
                {"step_index": 3, "type": "GENERIC", "content": f'Created the following subagent: {{ "conversationId": "{sub_b_id}" }}'},
                {"step_index": 4, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-30T10:10:00Z", "content": "yes"},
                {
                    "step_index": 5,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-30T10:10:05Z",
                    "model": "gemini-4-neon-medium",
                    "input_tokens": 8000,
                    "cache_read_tokens": 2000,
                    "output_tokens": 400,
                    "tool_calls": [
                        {
                            "name": "invoke_subagent",
                            "args": {"TypeName": "\"story-critic\"", "Prompt": "\"Missing child\""},
                        }
                    ],
                },
                {"step_index": 6, "type": "GENERIC", "content": f'Created the following subagent: {{ "conversationId": "{missing_id}" }}'},
            ])

            _write_transcript(brain, sub_b_id, [
                {"step_index": 0, "type": "SYSTEM_MESSAGE", "content": "Generate images for ep01 scene 1"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-30T10:01:00Z", "model": "gemini-4-hydrogen-tiered-high", "input_tokens": 20000, "cache_read_tokens": 80000, "output_tokens": 1000},
            ])
            _write_transcript(brain, sub_c_id, [
                {"step_index": 0, "type": "SYSTEM_MESSAGE", "content": "Audit ep02 visual continuity"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-30T10:02:00Z", "model": "gemini-helium-high", "input_tokens": 5000, "cache_read_tokens": 15000, "output_tokens": 800},
            ])

            # Link main_id to BOTH ep01 and ep02 (shared session!)
            telemetry_report.link_session(s1, conversation_id=main_id, episode="ep01", phase="produce")
            telemetry_report.link_session(s1, conversation_id=main_id, episode="ep02", phase="produce")
            # Idempotent duplicate link must return added=False
            _, added = telemetry_report.link_session(s1, conversation_id=main_id, episode="ep01", phase="produce")
            self.assertFalse(added)

            pricing = telemetry_report.load_pricing(telemetry_report.default_pricing_path())
            ep1 = telemetry_report.build_episode_report(s1, "ep01", brain_dir=brain, pricing_table=pricing)
            ep2 = telemetry_report.build_episode_report(s1, "ep02", brain_dir=brain, pricing_table=pricing)
            season = telemetry_report.build_season_report(s1, brain_dir=brain, pricing_table=pricing)
            story_rep = telemetry_report.build_story_report(story, brain_dir=brain, pricing_table=pricing)

            # Prompt-based matching must assign browser -> ep01 and continuity-inspector -> ep02 despite reverse return order!
            self.assertIn("browser", ep1["tokens"]["byRole"])
            self.assertNotIn("continuity-inspector", ep1["tokens"]["byRole"])
            self.assertIn("continuity-inspector", ep2["tokens"]["byRole"])
            self.assertNotIn("browser", ep2["tokens"]["byRole"])
            # Shared main reported separately at episode scope
            self.assertIsNotNone(ep1["sharedMainSessions"])
            self.assertEqual(ep1["sharedMainSessions"]["totals"]["inputUncached"], 18000)
            # Season & Story deduplicate main_id strictly (18000 + 20000 + 5000 = 43000)
            self.assertEqual(season["tokens"]["totals"]["inputUncached"], 43000)
            self.assertEqual(story_rep["tokens"]["totals"]["inputUncached"], 43000)
            self.assertEqual(season["missingSubagentTranscripts"], [missing_id])
            # Idle gap > 300s (10:00:10 -> 10:10:05) with 20% cache hit -> 1 spike
            self.assertEqual(season["tokens"]["totals"]["cacheMissSpikes"], 1)

    def test_bounded_rework_window_ignores_pre_gen_lint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "season_01"
            ep_dir = proj / "episodes" / "ep01"
            ep_dir.mkdir(parents=True)
            hist = [
                # Pre-gen lint fail -> must NOT create rework window
                {"timestamp": "2026-12-30T09:00:00+00:00", "episode": "ep01", "gate": "lint", "passed": False},
                {"timestamp": "2026-12-30T09:05:00+00:00", "episode": "ep01", "gate": "lint", "passed": True},
                # Post-gen visual_qc fail -> pass window
                {"timestamp": "2026-12-30T10:00:00+00:00", "episode": "ep01", "gate": "visual_qc", "passed": False},
                {"timestamp": "2026-12-30T10:30:00+00:00", "episode": "ep01", "gate": "visual_qc", "passed": True},
            ]
            (ep_dir / "gate_history.jsonl").write_text(
                "\n".join(json.dumps(r) for r in hist) + "\n", encoding="utf-8"
            )
            gfp, windows = telemetry_report.compute_gate_metrics_and_rework_windows(proj, "ep01")
            self.assertFalse(gfp["lint"]["firstRunPassed"])
            self.assertFalse(gfp["visual_qc"]["firstRunPassed"])
            self.assertEqual(len(windows), 1)

    def test_story_discovery_single_and_multi_season(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Single-season scaffold root
            single = root / "Single"
            single.mkdir()
            (single / "story_config.json").write_text("{}", encoding="utf-8")
            self.assertEqual(telemetry_report.discover_season_dirs(single), [single])

            # Multi-season story dir
            multi = root / "Multi"
            (multi / "season_01").mkdir(parents=True)
            (multi / "season_01" / "story_config.json").write_text("{}", encoding="utf-8")
            (multi / "_trash").mkdir()
            (multi / "_trash" / "story_config.json").write_text("{}", encoding="utf-8")
            self.assertEqual(telemetry_report.discover_season_dirs(multi), [multi / "season_01"])


if __name__ == "__main__":
    unittest.main()
