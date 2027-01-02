"""
Google Flow Story Studio — Resumable Episode DAG State Machine (`produce_episode.py`)

Eliminates mechanical `MAIN` orchestrator chatter by executing all deterministic
pipeline steps in one idempotent, content-hash-aware Python command, pausing ONLY
at explicit LLM judgment nodes (Gate 0, Visual QC, Gate 3A) or user acceptance.

Pipeline DAG:
  1. compile_prompts  -> emits compiled prompts + _qa/generation_manifest.json
  2. lint_prompts     -> records `lint` gate
  3. Gate 0 pause     -> emits _brief_gate0_epXX.json if `script_critic` not yet PASS
  4. flow_generate    -> runs Playwright for missing scenes (unless --skip-generate)
  5. qa_media images  -> records `images_precheck` + v3 schema + crops + scale sheet
  6. Visual QC pause  -> computes `delta-plan` + Gate 1/2 briefs if `visual_qc` not PASS
  7. Audio + QA       -> runs generate_audio (if missing) + qa_media audio + Gate 3A brief
  8. Gate 3A pause    -> pauses for `media-qa-reviewer` Mode A if `audio_review` not PASS
  9. Export Ready     -> runs flow_telemetry + telemetry_report + gate_ledger check --stage export
                         and pauses for explicit user approval before export_video.py

Usage:
    python produce_episode.py "<project_dir>" ep03
    python produce_episode.py "<project_dir>" ep03 --skip-generate
    python produce_episode.py "<project_dir>" ep03 --status-only
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS_DIR))

from compile_prompts import compile_episode  # noqa: E402
from gate_ledger import (  # noqa: E402
    STAGE_REQUIREMENTS,
    compute_delta_qc_plan,
    verify_gates,
)
from lint_prompts import lint_episode  # noqa: E402
from make_brief import (  # noqa: E402
    build_gate0_brief,
    build_gate1_brief,
    build_gate2_brief,
    build_gate3a_brief,
)


def _gate_ok(project_dir: Path, ep_id: str, gate: str) -> bool:
    ok, _ = verify_gates(project_dir, ep_id, [gate])
    return ok


def _run_py(script_name: str, args: list[str], log_lines: list[str]) -> tuple[int, str]:
    cmd = [sys.executable, str(SCRIPTS_DIR / script_name), *args]
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    out = (proc.stdout or "").strip()
    log_lines.append(f"$ {script_name} {' '.join(args)} -> rc={proc.returncode}\n{out}\n")
    return proc.returncode, out


def _write_json(path: Path, doc: dict[str, Any]) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return str(path)


def _load_fallbacks(project_dir: Path) -> dict[str, list[str]]:
    cfg_p = project_dir / "story_config.json"
    if not cfg_p.exists():
        return {}
    cfg = json.loads(cfg_p.read_text(encoding="utf-8-sig"))
    qc = cfg.get("qualityControl") or {}
    fb = qc.get("gateModelFallbacks")
    if isinstance(fb, dict):
        return fb
    pref = list(qc.get("criticModelPreference") or ["Gemini Helium (Medium)", "Gemini Hydrogen (High)"])
    return {
        "storyCritic": pref,
        "continuity": pref,
        "alignment": pref,
        "mediaQa": pref,
    }


def advance_episode(
    project_dir: Path,
    ep_id: str,
    *,
    skip_generate: bool = False,
    status_only: bool = False,
    headed: bool = False,
    pilot: bool = False,
) -> dict[str, Any]:
    ep_dir = project_dir / "episodes" / ep_id
    qa_dir = ep_dir / "_qa"
    qa_dir.mkdir(parents=True, exist_ok=True)
    log_lines: list[str] = []
    fallbacks = _load_fallbacks(project_dir)

    def _finish(action: str, message: str, **extra: Any) -> dict[str, Any]:
        if log_lines:
            (qa_dir / "_produce_log.txt").write_text("\n".join(log_lines), encoding="utf-8")
        res = {
            "episode": ep_id,
            "nextAction": action,
            "message": message,
            **extra,
        }
        return res

    # 1. Compile prompts + generation_manifest.json
    if not status_only:
        comp = compile_episode(project_dir, ep_id, write=True)
        log_lines.append(f"[compile_prompts] compiled={comp['compiled_count']} changed={len(comp['changed_scenes'])}")

    # 2. Lint prompts (if not already current PASS)
    if not _gate_ok(project_dir, ep_id, "lint"):
        if status_only:
            return _finish("RUN_LINT", "lint gate not passed or stale")
        rc, out = _run_py("lint_prompts.py", [str(project_dir), ep_id], log_lines)
        if rc != 0:
            return _finish("FIX_LINT_ERRORS", "lint_prompts.py reported blocking errors", details=out[-600:])

    # 3. Gate 0 — story-critic
    if not _gate_ok(project_dir, ep_id, "script_critic"):
        brief0 = _write_json(qa_dir / f"_brief_gate0_{ep_id}.json", build_gate0_brief(project_dir, ep_id))
        return _finish(
            "RUN_GATE0_STORY_CRITIC",
            "Run story-critic on compact Gate 0 brief, then record script_critic --pass.",
            briefPath=brief0,
            modelFallbacks=fallbacks.get("storyCritic", []),
        )

    # 4. Check missing images -> Playwright flow_generate.py (0 LLM tokens!)
    ep_doc = json.loads((ep_dir / "episode.json").read_text(encoding="utf-8-sig"))
    missing_scenes = [
        int(sc["scene"])
        for sc in sorted(ep_doc.get("scenes") or [], key=lambda s: int(s.get("scene", 0)))
        if not (project_dir / sc.get("image", f"episodes/{ep_id}/images/scene_{int(sc['scene']):02d}.jpg")).exists()
    ]
    if missing_scenes:
        if status_only or skip_generate:
            return _finish(
                "GENERATE_MISSING_IMAGES",
                f"{len(missing_scenes)} scene image(s) missing: {missing_scenes}. Run flow_generate.py --missing.",
                missingScenes=missing_scenes,
                manifestPath=str(qa_dir / "generation_manifest.json"),
            )
        gen_args = [str(project_dir), ep_id, "--pilot" if pilot else "--missing"]
        if headed:
            gen_args.append("--headed")
        rc, out = _run_py("flow_generate.py", gen_args, log_lines)
        gen_res_p = qa_dir / "generation_results.json"
        gen_res = json.loads(gen_res_p.read_text(encoding="utf-8-sig")) if gen_res_p.exists() else {}
        if rc != 0 or gen_res.get("escalated"):
            return _finish(
                "HANDLE_GENERATION_ESCALATIONS",
                "flow_generate.py escalated scene(s) to browser fallback or IP routing.",
                escalated=gen_res.get("escalated", []),
                downloaded=gen_res.get("downloaded", []),
                resultsPath=str(gen_res_p),
            )

    # 5. Deterministic images pre-check
    if not _gate_ok(project_dir, ep_id, "images_precheck"):
        if status_only:
            return _finish("RUN_IMAGES_PRECHECK", "images_precheck not passed or stale")
        rc, out = _run_py("qa_media.py", [str(project_dir), ep_id, "--mode", "images"], log_lines)
        if rc != 0:
            return _finish("FIX_IMAGES_PRECHECK", "qa_media.py --mode images found blocking errors", details=out[-600:])

    # 6. Visual QC (Gates 1 & 2) — Delta-scoped!
    if not _gate_ok(project_dir, ep_id, "visual_qc"):
        plan = compute_delta_qc_plan(project_dir, ep_id)
        _write_json(qa_dir / f"_delta_qc_plan_{ep_id}.json", plan)
        b1 = _write_json(qa_dir / f"_brief_gate1_{ep_id}.json", build_gate1_brief(project_dir, ep_id, delta_plan=plan))
        b2 = _write_json(qa_dir / f"_brief_gate2_{ep_id}.json", build_gate2_brief(project_dir, ep_id, delta_plan=plan))
        return _finish(
            "RUN_VISUAL_QC_DELTA",
            f"Run parallel Gate 1 ({len(plan['dirty_scenes_gate1'])} dirty) & Gate 2 ({len(plan['dirty_scenes_gate2'])} dirty), "
            "save delta JSONs, run qa_media --mode expand-facts, then record visual_qc --pass.",
            anchorAuditCached=plan["anchor_audit_cached"],
            dirtyScenesGate1=plan["dirty_scenes_gate1"],
            dirtyScenesGate2=plan["dirty_scenes_gate2"],
            gate1Brief=b1,
            gate2Brief=b2,
            gate1Fallbacks=fallbacks.get("continuity", []),
            gate2Fallbacks=fallbacks.get("alignment", []),
        )

    # 7. Audio generation + deterministic audio_qa
    if not _gate_ok(project_dir, ep_id, "audio_qa"):
        if status_only:
            return _finish("RUN_AUDIO_QA", "audio_qa not passed or stale")
        missing_aud = [
            int(sc["scene"])
            for sc in (ep_doc.get("scenes") or [])
            if not (project_dir / sc.get("audio", f"episodes/{ep_id}/audio/scene_{int(sc['scene']):02d}.mp3")).exists()
        ]
        if missing_aud:
            rc, out = _run_py("generate_audio.py", [str(project_dir), ep_id], log_lines)
            if rc != 0:
                return _finish("FIX_AUDIO_GEN", "generate_audio.py failed", details=out[-600:])
        rc, out = _run_py("qa_media.py", [str(project_dir), ep_id, "--mode", "audio"], log_lines)
        if rc != 0:
            return _finish("FIX_AUDIO_QA", "qa_media.py --mode audio found blocking errors", details=out[-600:])

    # 8. Gate 3A — media-qa-reviewer Mode A
    if not _gate_ok(project_dir, ep_id, "audio_review"):
        b3a = _write_json(qa_dir / f"_brief_gate3a_{ep_id}.json", build_gate3a_brief(project_dir, ep_id))
        return _finish(
            "RUN_GATE3A_AUDIO_REVIEW",
            "Run media-qa-reviewer Mode A on compact Gate 3A brief, then record audio_review --pass.",
            briefPath=b3a,
            modelFallbacks=fallbacks.get("mediaQa", []),
        )

    # 9. All pre-export gates PASS -> summarize telemetry & pause for user acceptance!
    if not status_only:
        _run_py("flow_telemetry.py", [str(project_dir), ep_id, "summarize"], log_lines)
        _run_py("telemetry_report.py", ["report", str(project_dir), "--scope", "episode", "--episode", ep_id, "--write"], log_lines)

    ok_exp, fails = verify_gates(project_dir, ep_id, STAGE_REQUIREMENTS["export"])
    if not ok_exp:
        return _finish("EXPORT_GATES_BLOCKED", "Export gate check failed", failures=fails)

    return _finish(
        "PAUSE_FOR_USER_ACCEPTANCE",
        "All pre-export gates PASS! Present qa_metrics.json & TELEMETRY_SCORECARD.md and ask user for export approval + audio mode.",
        scorecardPath=str(ep_dir / "TELEMETRY_SCORECARD.md"),
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Resumable DAG episode producer for Google Flow Story Studio")
    parser.add_argument("project_dir", help="Project directory containing story_config.json")
    parser.add_argument("episode", help="Episode ID, e.g. ep03")
    parser.add_argument("--skip-generate", action="store_true", help="Pause instead of launching Playwright flow_generate.py")
    parser.add_argument("--status-only", action="store_true", help="Inspect current DAG state without running mutating steps")
    parser.add_argument("--headed", action="store_true", help="Run Playwright flow_generate.py with visible Chrome")
    parser.add_argument("--pilot", action="store_true", help="Run 3-shot pilot only during generation step")
    args = parser.parse_args()

    res = advance_episode(
        Path(args.project_dir).resolve(),
        args.episode,
        skip_generate=args.skip_generate,
        status_only=args.status_only,
        headed=args.headed,
        pilot=args.pilot,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    sys.exit(0)


if __name__ == "__main__":
    main()
