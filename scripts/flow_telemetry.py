"""
Google Flow Story Studio — Generation Telemetry & First-Pass Rate Tracker (v6 / schema v3)
Records every Google Flow generation, single-turn local edit, and 2K crop attempt into
append-only `episodes/<epXX>/generation_log.jsonl` BEFORE deleting failed error cards,
and summarizes episode First-Pass Rate (strict & resolved), Edit Rescue Rate, Block/Error
Waste, HITL triggers, Escaped Defects, and Defect Pareto into `episodes/<epXX>/qa_metrics.json`.

Usage:
    python flow_telemetry.py <project_dir> ep01 log-attempt --scene 4 --attempt 1 \
        --action generate --resolution 1k --trigger initial --stage single \
        --attachments "PLATE_Prep_v6,CHAR_Steve,CHAR_Clara" \
        --prompt-hash a1b2c3d4 --outcome downloaded --gate-verdict pass --kept-as-best
    python flow_telemetry.py <project_dir> ep01 summarize
"""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import os
import statistics
import sys
import time
from pathlib import Path

VALID_TRIGGERS = (
    "initial",
    "ip_retry",
    "auto_qc",
    "human_review",
    "creative_change",
    "unspecified",
)
VALID_STAGES = ("single", "stage_a", "stage_b")


def log_path(project_dir: Path, ep_id: str) -> Path:
    return project_dir / "episodes" / ep_id / "generation_log.jsonl"


def metrics_path(project_dir: Path, ep_id: str) -> Path:
    return project_dir / "episodes" / ep_id / "qa_metrics.json"


def _append_jsonl_safe(path: Path, entry: dict) -> None:
    """Append a single JSON line safely across concurrent subagent processes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8")
    lock_path = path.with_suffix(path.suffix + ".lock")

    if os.name == "nt":
        import msvcrt

        lock_f = lock_path.open("a+b")
        try:
            acquired = False
            for _ in range(40):
                try:
                    lock_f.seek(0)
                    msvcrt.locking(lock_f.fileno(), msvcrt.LK_NBLCK, 1)
                    acquired = True
                    break
                except OSError:
                    time.sleep(0.05)
            with path.open("ab") as f:
                f.write(line)
                f.flush()
            if acquired:
                try:
                    lock_f.seek(0)
                    msvcrt.locking(lock_f.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        finally:
            lock_f.close()
    else:
        import fcntl

        with lock_path.open("a+b") as lock_f:
            try:
                fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
                with path.open("ab") as f:
                    f.write(line)
                    f.flush()
            finally:
                try:
                    fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass


def _load_json_optional(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return None


def _episode_scene_numbers(project_dir: Path, ep_id: str) -> list[int]:
    ep = _load_json_optional(project_dir / "episodes" / ep_id / "episode.json")
    if not isinstance(ep, dict):
        return []
    nums: list[int] = []
    for sc in ep.get("scenes") or []:
        if isinstance(sc, dict) and sc.get("scene") is not None:
            try:
                nums.append(int(sc["scene"]))
            except (TypeError, ValueError):
                pass
    return sorted(set(nums))


def _visual_qc_passed(project_dir: Path, ep_id: str) -> bool:
    ledger = _load_json_optional(project_dir / "episodes" / ep_id / "gate_status.json")
    if not isinstance(ledger, dict):
        return False
    vqc = (ledger.get("gates") or {}).get("visual_qc")
    return bool(isinstance(vqc, dict) and vqc.get("passed"))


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
    trigger: str = "",
    stage: str = "single",
    escaped_defect: bool = False,
) -> Path:
    eff_trigger = trigger.strip() if trigger else ("initial" if int(attempt) == 1 else "unspecified")
    if eff_trigger not in VALID_TRIGGERS:
        eff_trigger = "unspecified"
    eff_stage = stage.strip() if stage in VALID_STAGES else "single"

    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "episode": ep_id,
        "scene": int(scene),
        "attempt": int(attempt),
        "action": action,
        "resolution": resolution,
        "stage": eff_stage,
        "trigger": eff_trigger,
        "attachments": [a for a in attachments if a],
        "promptHash": prompt_hash,
        "outcome": outcome,
        "gateVerdict": gate_verdict,
        "defectCodes": [d for d in (defect_codes or []) if d],
        "keptAsBest": bool(kept_as_best),
    }
    if escaped_defect:
        entry["escapedDefect"] = True
    if archived_path:
        entry["archivedPath"] = archived_path
    if notes:
        entry["notes"] = notes

    lp = log_path(project_dir, ep_id)
    _append_jsonl_safe(lp, entry)
    return lp


def load_generation_records(project_dir: Path, ep_id: str) -> list[tuple[int, dict]]:
    lp = log_path(project_dir, ep_id)
    records: list[tuple[int, dict]] = []
    if lp.exists():
        for idx, raw_line in enumerate(lp.read_text(encoding="utf-8-sig").splitlines()):
            line = raw_line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                if isinstance(rec, dict):
                    records.append((idx, rec))
            except json.JSONDecodeError:
                continue
    return records


def summarize_episode(project_dir: Path, ep_id: str, write: bool = True) -> dict:
    indexed_records = load_generation_records(project_dir, ep_id)

    by_scene: dict[int, list[tuple[int, dict]]] = {}
    defect_counter: Counter[str] = Counter()
    action_counter: Counter[str] = Counter()
    outcome_counter: Counter[str] = Counter()
    res_counter: Counter[str] = Counter()
    trigger_counter: Counter[str] = Counter()
    stage_counter: Counter[str] = Counter()
    blocked_attachment_counter: Counter[str] = Counter()

    ip_block_count = 0
    ui_error_count = 0
    stage_b_count = 0
    escaped_defect_scenes: set[int] = set()
    escaped_defect_count = 0
    human_review_count = 0
    creative_change_count = 0

    for line_idx, rec in indexed_records:
        s = int(rec.get("scene", 0))
        by_scene.setdefault(s, []).append((line_idx, rec))

        action = str(rec.get("action", "unknown"))
        outcome = str(rec.get("outcome", "unknown"))
        resolution = str(rec.get("resolution", "unknown"))
        trigger = str(rec.get("trigger") or "unspecified")
        stage = str(rec.get("stage") or "single")

        action_counter[action] += 1
        outcome_counter[outcome] += 1
        res_counter[resolution] += 1
        trigger_counter[trigger] += 1
        stage_counter[stage] += 1

        if stage == "stage_b":
            stage_b_count += 1
        if trigger == "human_review":
            human_review_count += 1
        elif trigger == "creative_change":
            creative_change_count += 1
        if rec.get("escapedDefect"):
            escaped_defect_count += 1
            escaped_defect_scenes.add(s)

        if outcome == "ip_blocked":
            ip_block_count += 1
            atts = [a for a in (rec.get("attachments") or []) if a]
            if not atts:
                blocked_attachment_counter["(unrecorded)"] += 1
            else:
                for att in atts:
                    blocked_attachment_counter[str(att)] += 1
        elif outcome == "ui_error":
            ui_error_count += 1

        for code in rec.get("defectCodes") or []:
            defect_counter[str(code)] += 1

    ep_scenes = _episode_scene_numbers(project_dir, ep_id)
    vqc_passed = _visual_qc_passed(project_dir, ep_id)

    total_records = len(indexed_records)
    total_scenes_logged = len(by_scene)
    logged_scene_ids = sorted(by_scene.keys())
    unlogged_scenes = [s for s in ep_scenes if s not in by_scene]
    logged_coverage = (
        round(len([s for s in ep_scenes if s in by_scene]) / len(ep_scenes), 4)
        if ep_scenes
        else (1.0 if total_scenes_logged > 0 else 0.0)
    )

    fpr_eligible_scenes: list[int] = []
    partial_history_scenes: list[int] = []
    first_pass_strict_scenes: list[int] = []
    first_pass_resolved_scenes: list[int] = []
    pending_first_attempt_scenes: list[int] = []

    defect_edit_scenes: set[int] = set()
    first_edit_rescue_scenes: set[int] = set()
    local_edit_eventual_pass_scenes: set[int] = set()
    edits_to_pass_counts: list[int] = []

    for s, recs in sorted(by_scene.items()):
        # Chronological sort by (timestamp, line_index) — preserves true pass order even when attempt resets to 1
        recs_sorted = [
            r for _, r in sorted(recs, key=lambda pair: (str(pair[1].get("timestamp", "")), pair[0]))
        ]
        first = recs_sorted[0]
        first_att = int(first.get("attempt", 0))
        first_action = str(first.get("action", ""))
        first_outcome = str(first.get("outcome", ""))
        first_verdict = str(first.get("gateVerdict", "pending"))

        # Strict FPR eligibility: must begin at attempt 1 with generate or crop_2k
        if first_att == 1 and first_action in ("generate", "crop_2k"):
            fpr_eligible_scenes.append(s)
            if first_outcome == "downloaded":
                if first_verdict == "pass":
                    first_pass_strict_scenes.append(s)
                    first_pass_resolved_scenes.append(s)
                elif first_verdict == "pending":
                    pending_first_attempt_scenes.append(s)
                    # Count as resolved pass only if no subsequent retry/edit occurred AND visual_qc passed
                    non_stage_b_followups = [
                        r for r in recs_sorted[1:] if str(r.get("stage") or "single") != "stage_b"
                    ]
                    if vqc_passed and not non_stage_b_followups:
                        first_pass_resolved_scenes.append(s)
        else:
            partial_history_scenes.append(s)

        # Defect-repair local edits (exclude planned Two-Stage IP-Safe stage_b composites)
        defect_edits = [
            r
            for r in recs_sorted
            if str(r.get("action", "")) == "flow_local_edit"
            and str(r.get("stage") or "single") != "stage_b"
        ]
        if defect_edits:
            defect_edit_scenes.add(s)
            if defect_edits[0].get("outcome") == "downloaded" and defect_edits[0].get("gateVerdict") == "pass":
                first_edit_rescue_scenes.add(s)
            for idx_e, er in enumerate(defect_edits, start=1):
                if er.get("outcome") == "downloaded" and er.get("gateVerdict") == "pass":
                    local_edit_eventual_pass_scenes.add(s)
                    edits_to_pass_counts.append(idx_e)
                    break

    elig_n = len(fpr_eligible_scenes)
    fpr_strict = (len(first_pass_strict_scenes) / elig_n) if elig_n else 0.0
    fpr_resolved = (len(first_pass_resolved_scenes) / elig_n) if elig_n else 0.0

    edit_denom = len(defect_edit_scenes)
    first_edit_rescue_rate = (len(first_edit_rescue_scenes) / edit_denom) if edit_denom else 0.0
    eventual_edit_pass_rate = (len(local_edit_eventual_pass_scenes) / edit_denom) if edit_denom else 0.0
    median_edits_to_pass = float(statistics.median(edits_to_pass_counts)) if edits_to_pass_counts else 0.0

    non_stage_b_attempts = total_records - stage_b_count
    mean_attempts_effective = (non_stage_b_attempts / total_scenes_logged) if total_scenes_logged else 0.0
    raw_attempts_per_scene = (total_records / total_scenes_logged) if total_scenes_logged else 0.0

    ip_block_rate = (ip_block_count / total_records) if total_records else 0.0
    ui_error_rate = (ui_error_count / total_records) if total_records else 0.0
    block_waste_rate = ((ip_block_count + ui_error_count) / total_records) if total_records else 0.0

    summary = {
        "schemaVersion": 3,
        "episode": ep_id,
        "generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "episodeSceneCount": len(ep_scenes),
        "totalAttempts": total_records,
        "nonStageBAttempts": non_stage_b_attempts,
        "totalScenesLogged": total_scenes_logged,
        "loggedSceneCoverage": logged_coverage,
        "unloggedScenes": unlogged_scenes,
        "visualQcPassed": vqc_passed,
        "fprEligibleScenes": fpr_eligible_scenes,
        "partialHistoryScenes": partial_history_scenes,
        "pendingFirstAttemptScenes": pending_first_attempt_scenes,
        "firstPassCount": len(first_pass_strict_scenes),
        "firstPassRate": round(fpr_strict, 4),
        "firstPassScenes": first_pass_strict_scenes,
        "firstPassResolvedCount": len(first_pass_resolved_scenes),
        "firstPassRateResolved": round(fpr_resolved, 4),
        "firstPassResolvedScenes": first_pass_resolved_scenes,
        "meanAttemptsPerLoggedScene": round(mean_attempts_effective, 3),
        "rawAttemptsPerLoggedScene": round(raw_attempts_per_scene, 3),
        "ipBlockCount": ip_block_count,
        "ipBlockRate": round(ip_block_rate, 4),
        "uiErrorCount": ui_error_count,
        "uiErrorRate": round(ui_error_rate, 4),
        "blockWasteRate": round(block_waste_rate, 4),
        "topBlockedAttachments": [
            {"attachment": att, "count": cnt}
            for att, cnt in blocked_attachment_counter.most_common(10)
        ],
        "singleTurnEditAttemptedScenes": sorted(defect_edit_scenes),
        "singleTurnEditRescuedScenes": sorted(first_edit_rescue_scenes),
        "singleTurnEditRescueRate": round(first_edit_rescue_rate, 4),
        "localEditEventualPassScenes": sorted(local_edit_eventual_pass_scenes),
        "localEditEventualPassRate": round(eventual_edit_pass_rate, 4),
        "medianEditsToPass": round(median_edits_to_pass, 2),
        "humanReviewCount": human_review_count,
        "creativeChangeCount": creative_change_count,
        "escapedDefectCount": escaped_defect_count,
        "escapedDefectScenes": sorted(escaped_defect_scenes),
        "actionsBreakdown": dict(action_counter),
        "outcomesBreakdown": dict(outcome_counter),
        "resolutionBreakdown": dict(res_counter),
        "triggersBreakdown": dict(trigger_counter),
        "stagesBreakdown": dict(stage_counter),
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
    parser = argparse.ArgumentParser(
        description="Append-only generation telemetry & FPR metrics for Google Flow Story Studio"
    )
    parser.add_argument("project_dir", help="Project directory containing story_config.json")
    parser.add_argument("episode", help="Episode ID, e.g. ep01")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_log = sub.add_parser("log-attempt", help="Append one generation/edit attempt to generation_log.jsonl")
    p_log.add_argument("--scene", type=int, required=True)
    p_log.add_argument("--attempt", type=int, required=True)
    p_log.add_argument("--action", choices=["generate", "flow_local_edit", "crop_2k"], required=True)
    p_log.add_argument("--resolution", choices=["1k", "2k"], default="1k")
    p_log.add_argument(
        "--trigger",
        choices=list(VALID_TRIGGERS),
        default="",
        help="What triggered this attempt (default: initial for attempt 1, else unspecified)",
    )
    p_log.add_argument(
        "--stage",
        choices=list(VALID_STAGES),
        default="single",
        help="Composite stage: single (default), stage_a, or stage_b (planned 2-stage IP-safe composite)",
    )
    p_log.add_argument(
        "--escaped-defect",
        action="store_true",
        help="Flag this attempt as fixing a defect caught by the human AFTER automated QC passed",
    )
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
            trigger=args.trigger,
            stage=args.stage,
            escaped_defect=args.escaped_defect,
        )
        print(
            f"[TELEMETRY] Logged Scene {args.scene:02d} attempt #{args.attempt} "
            f"({args.action}/{args.outcome}, trigger={args.trigger or 'auto'}) -> {lp}"
        )
        sys.exit(0)

    summary = summarize_episode(project_dir, args.episode, write=True)
    elig_n = len(summary["fprEligibleScenes"])
    print(f"=== Flow Telemetry Summary: {project_dir.name} / {args.episode} ===")
    print(
        f"  Attempts logged:       {summary['totalAttempts']} across {summary['totalScenesLogged']}/"
        f"{summary['episodeSceneCount'] or '?'} scene(s) "
        f"(coverage {summary['loggedSceneCoverage']:.1%}, mean {summary['meanAttemptsPerLoggedScene']:.2f}/scene)"
    )
    print(
        f"  First-Pass Rate:       strict {summary['firstPassCount']}/{elig_n} ({summary['firstPassRate']:.1%}) | "
        f"resolved {summary['firstPassResolvedCount']}/{elig_n} ({summary['firstPassRateResolved']:.1%})"
    )
    print(
        f"  Block / Error Waste:   IP {summary['ipBlockCount']} ({summary['ipBlockRate']:.1%}) | "
        f"UI {summary['uiErrorCount']} ({summary['uiErrorRate']:.1%})"
    )
    print(
        f"  Defect Edit Rescue:    1st-edit {len(summary['singleTurnEditRescuedScenes'])}/"
        f"{len(summary['singleTurnEditAttemptedScenes'])} ({summary['singleTurnEditRescueRate']:.1%}) | "
        f"eventual {len(summary['localEditEventualPassScenes'])}/"
        f"{len(summary['singleTurnEditAttemptedScenes'])} ({summary['localEditEventualPassRate']:.1%})"
    )
    if summary["escapedDefectCount"]:
        print(
            f"  Escaped Defects:       {summary['escapedDefectCount']} "
            f"(scenes {summary['escapedDefectScenes']})"
        )
    if summary["defectPareto"]:
        top = ", ".join(f"{d['code']}={d['count']}" for d in summary["defectPareto"][:5])
        print(f"  Top Defects:           {top}")
    print(f"  Saved metrics:         {metrics_path(project_dir, args.episode)}")


if __name__ == "__main__":
    main()
