"""
Unit tests for P2 STRICT / ECONOMY Cascade Visual QC and disagreement tripwire.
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

from gate_ledger import compute_economy_audit_sample, record_gate  # noqa: E402
from qa_media import qa_expand_facts  # noqa: E402
from test_delta_qc_and_briefs import _make_mini_project  # noqa: E402


class TestP2CascadeQc(unittest.TestCase):
    def test_economy_audit_sampling_composition(self) -> None:
        sample = compute_economy_audit_sample(
            dirty_scenes=list(range(1, 21)),
            escalated_scenes=[3, 7],
            high_risk_scenes=[12],
            sample_rate=0.25,
            seed="ep02-test",
        )
        # Mandatory scenes always included
        self.assertTrue({3, 7, 12}.issubset(set(sample["audit_scenes"])))
        # 17 remaining clean scenes * 0.25 = ceil(4.25) = 5 clean samples
        self.assertEqual(len(sample["clean_sample_scenes"]), 5)
        self.assertEqual(len(sample["audit_scenes"]), 8)

    def test_economy_disagreement_tripwire_fails_closed_until_expanded(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj = _make_mini_project(Path(td))
            qa_dir = proj / "episodes" / "ep01" / "_qa"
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
                gate2_id="22222222-3333-4444-5555-666666666666",
                gate2_model="Gemini Hydrogen (Medium)",
            )
            self.assertEqual(errs, [])

            res_p = proj / "episodes" / "ep01" / "visual_qc_result.json"
            qc_res = json.loads(res_p.read_text(encoding="utf-8"))

            # 1. ECONOMY mode with 0 disagreements on 2 clean-sampled scenes -> PASS
            qc_res["qc_mode"] = "ECONOMY"
            qc_res["cascade_audit_scenes"] = [1, 3]
            qc_res["cascade_clean_sample_scenes"] = [1, 3]
            qc_res["cascade_disagreement_count"] = 0
            qc_res["cascade_critical_disagreement"] = 0
            res_p.write_text(json.dumps(qc_res, indent=2), encoding="utf-8")

            record_gate(
                proj,
                "ep01",
                "visual_qc",
                passed=True,
                details="ECONOMY PASS",
                report_path="episodes/ep01/QC_REPORT.md",
                qc_json_path="episodes/ep01/visual_qc_result.json",
            )

            # 2. ECONOMY mode with 1 disagreement on 2 sampled scenes (50% > 2%) and NOT expanded -> MUST FAIL CLOSED!
            qc_res["cascade_disagreement_count"] = 1
            res_p.write_text(json.dumps(qc_res, indent=2), encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                record_gate(
                    proj,
                    "ep01",
                    "visual_qc",
                    passed=True,
                    details="Should block",
                    report_path="episodes/ep01/QC_REPORT.md",
                    qc_json_path="episodes/ep01/visual_qc_result.json",
                )
            self.assertIn("disagreement tripwire", str(ctx.exception))

            # 3. Expand Pass 2 audit to 100% of scenes -> PASS allowed!
            qc_res["cascade_audit_scenes"] = [1, 2, 3, 4, 5]
            res_p.write_text(json.dumps(qc_res, indent=2), encoding="utf-8")
            record_gate(
                proj,
                "ep01",
                "visual_qc",
                passed=True,
                details="ECONOMY expanded to 100% PASS",
                report_path="episodes/ep01/QC_REPORT.md",
                qc_json_path="episodes/ep01/visual_qc_result.json",
            )


if __name__ == "__main__":
    unittest.main()
