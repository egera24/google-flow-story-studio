"""
Google Flow Story Studio — Generation Telemetry & First-Pass Rate Tracker (v6)
Records every Google Flow generation, single-turn local edit, and 2K crop attempt into
append-only `episodes/<epXX>/generation_log.jsonl` BEFORE deleting failed error cards,
and summarizes episode First-Pass Rate (FPR), Single-Turn Edit Rescue Rate, and Defect
Pareto into `episodes/<epXX>/qa_metrics.json`.

Usage:
    python flow_telemetry.py <project_dir> ep01 log-attempt --scene 4 --attempt 1 \
        --action generate --resolution 1k --attachments "PLATE_Prep_v6,CHAR_Steve,CHAR_Clara" \
        --prompt-hash a1b2c3d4 --outcome downloaded --gate-verdict pass --kept-as-best
    python flow_telemetry.py <project_dir> ep01 summarize
"""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import sys
from pathlib import Path


def log_path(project_dir: Path, ep_id: str) -> Path:
    return project_dir / "episodes" / ep_id / "generation_log.jsonl"


def metrics_path(project_dir: Path, ep_id: str) -> Path:
    return project_dir / "episodes" / ep_id / "qa_metrics.json"


def append_attempt(
    project_dir: Path,
    ep_id: str,
    *,
    scene: int,
    attempt: int,
    action: str,
    resolution: str,
    attachments: list[str],
    prompt_hash: str,
    outcome: str,
    gate_verdict: str = "pending",
    defect_codes: list[str] | None = None,
    kept_as_best: bool = False,
    archived_path: str = "",
    notes: str = "",
) -> Path:
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "episode": ep_id,
        "scene": int(scene),
        "attempt": int(attempt),
        "action": action,
        "resolution": resolution,
        "attachments": [a for a in attachments if a],
        "promptHash": prompt_hash,
        "outcome": outcome,
        "gateVerdict": gate_verdict,
        "defectCodes": [d for d in (defect_codes or []) if d],
        "keptAsBest": bool(kept_as_best),
    }
    if archived_path:
        entry["archivedPath"] = archived_path
    if notes:
        entry["notes"] = notes

    lp = log_path(project_dir, ep_id)
    lp.parent.mkdir(parents=True, exist_ok=True)
    with lp.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return lp


def summarize_episode(project_dir: Path, ep_id: str, write: bool = True) -> dict:
    lp = log_path(project_dir, ep_id)
    records: list[dict] = []
    if lp.exists():
        for raw_line in lp.read_text(encoding="utf-8-sig").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                if isinstance(rec, dict):
                    records.append(rec)
            except json.JSONDecodeError:
                continue

    by_scene: dict[int, list[dict]] = {}
    defect_counter: Counter[str] = Counter()
    action_counter: Counter[str] = Counter()
    outcome_counter: Counter[str] = Counter()
    res_counter: Counter[str] = Counter()

    for rec in records:
        s = int(rec.get("scene", 0))
        by_scene.setdefault(s, []).append(rec)
        action_counter[str(rec.get("action", "unknown"))] += 1
        outcome_counter[str(rec.get("outcome", "unknown"))] += 1
        res_counter[str(rec.get("resolution", "unknown"))] += 1
        for code in rec.get("defectCodes") or []:
            defect_counter[str(code)] += 1

    total_scenes = len(by_scene)
    first_pass_scenes: list[int] = []
    edit_attempted_scenes: set[int] = set()
    edit_rescued_scenes: set[int] = set()

    for s, recs in sorted(by_scene.items()):
        recs_sorted = sorted(recs, key=lambda r: (int(r.get("attempt", 0)), str(r.get("timestamp", ""))))
        first = recs_sorted[0]
        if first.get("outcome") == "downloaded" and first.get("gateVerdict") == "pass":
            first_pass_scenes.append(s)
        for r in recs_sorted:
            if r.get("action") == "flow_local_edit":
                edit_attempted_scenes.add(s)
                if r.get("outcome") == "downloaded" and r.get("gateVerdict") == "pass":
                    edit_rescued_scenes.add(s)

    fpr = (len(first_pass_scenes) / total_scenes) if total_scenes else 0.0
    edit_rescue_rate = (
        (len(edit_rescued_scenes) / len(edit_attempted_scenes))
        if edit_attempted_scenes
        else 0.0
    )

    summary = {
        "schemaVersion": 2,
        "episode": ep_id,
        "generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "totalAttempts": len(records),
        "totalScenesLogged": total_scenes,
        "firstPassCount": len(first_pass_scenes),
        "firstPassRate": round(fpr, 4),
        "firstPassScenes": first_pass_scenes,
        "singleTurnEditAttemptedScenes": sorted(edit_attempted_scenes),
        "singleTurnEditRescuedScenes": sorted(edit_rescued_scenes),
        "singleTurnEditRescueRate": round(edit_rescue_rate, 4),
        "actionsBreakdown": dict(action_counter),
        "outcomesBreakdown": dict(outcome_counter),
        "resolutionBreakdown": dict(res_counter),
        "defectPareto": [
            {"code": code, "count": cnt} for code, cnt in defect_counter.most_common()
        ],
    }

    if write:
        mp = metrics_path(project_dir, ep_id)
        mp.parent.mkdir(parents=True, exist_ok=True)
        tmp = mp.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(mp)

    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Append-only generation telemetry & FPR metrics for Google Flow Story Studio")
    parser.add_argument("project_dir", help="Project directory containing story_config.json")
    parser.add_argument("episode", help="Episode ID, e.g. ep01")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_log = sub.add_parser("log-attempt", help="Append one generation/edit attempt to generation_log.jsonl")
    p_log.add_argument("--scene", type=int, required=True)
    p_log.add_argument("--attempt", type=int, required=True)
    p_log.add_argument("--action", choices=["generate", "flow_local_edit", "crop_2k"], required=True)
    p_log.add_argument("--resolution", choices=["1k", "2k"], default="1k")
    p_log.add_argument("--attachments", default="", help="Comma-separated attachment flowNames/IDs")
    p_log.add_argument("--prompt-hash", default="")
    p_log.add_argument("--outcome", choices=["downloaded", "ip_blocked", "ui_error"], required=True)
    p_log.add_argument("--gate-verdict", choices=["pass", "fail", "pending"], default="pending")
    p_log.add_argument("--defect-codes", default="", help="Comma-separated defect codes if failed")
    p_log.add_argument("--kept-as-best", action="store_true")
    p_log.add_argument("--archived-path", default="", help="Optional _trash/... relative path if image was stashed")
    p_log.add_argument("--notes", default="")

    sub.add_parser("summarize", help="Compute First-Pass Rate, Edit Rescue Rate & Defect Pareto -> qa_metrics.json")

    args = parser.parse_args()
    project_dir = Path(args.project_dir).resolve()

    if args.cmd == "log-attempt":
        atts = [x.strip() for x in args.attachments.split(",") if x.strip()]
        defs = [x.strip() for x in args.defect_codes.split(",") if x.strip()]
        lp = append_attempt(
            project_dir,
            args.episode,
            scene=args.scene,
            attempt=args.attempt,
            action=args.action,
            resolution=args.resolution,
            attachments=atts,
            prompt_hash=args.prompt_hash,
            outcome=args.outcome,
            gate_verdict=args.gate_verdict,
            defect_codes=defs,
            kept_as_best=args.kept_as_best,
            archived_path=args.archived_path,
            notes=args.notes,
        )
        print(f"[TELEMETRY] Logged Scene {args.scene:02d} attempt #{args.attempt} ({args.action}/{args.outcome}) -> {lp}")
        sys.exit(0)

    summary = summarize_episode(project_dir, args.episode, write=True)
    print(f"=== Flow Telemetry Summary: {project_dir.name} / {args.episode} ===")
    print(f"  Attempts logged:       {summary['totalAttempts']} across {summary['totalScenesLogged']} scene(s)")
    print(f"  First-Pass Rate (FPR): {summary['firstPassCount']}/{summary['totalScenesLogged']} ({summary['firstPassRate']:.1%})")
    print(
        f"  Single-Turn Edit Rate: {len(summary['singleTurnEditRescuedScenes'])}/{len(summary['singleTurnEditAttemptedScenes'])} "
        f"({summary['singleTurnEditRescueRate']:.1%})"
    )
    if summary["defectPareto"]:
        top = ", ".join(f"{d['code']}={d['count']}" for d in summary["defectPareto"][:5])
        print(f"  Top Defects:           {top}")
    print(f"  Saved metrics:         {metrics_path(project_dir, args.episode)}")


if __name__ == "__main__":
    main()
