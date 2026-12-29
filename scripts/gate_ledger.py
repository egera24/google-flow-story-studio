"""
Google Flow Story Studio — Fail-Closed Content-Hash Gate Ledger
Tracks SHA-256 content hashes of episode inputs/outputs across every QA gate
in <project_dir>/episodes/<epXX>/gate_status.json so downstream stages
(especially CPU/GPU-heavy export_video.py) fail closed if any upstream gate
was skipped, failed, or invalidated by a subsequent file edit.

Usage:
    python gate_ledger.py <project_dir> ep01 record visual_qc --pass --details "0 Critical/High"
    python gate_ledger.py <project_dir> ep01 record audio_review --pass --details "Mode A PASS"
    python gate_ledger.py <project_dir> ep01 check --stage export
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import re
import sys
from pathlib import Path

GATE_DEPENDENCIES: dict[str, tuple[str, ...]] = {
    "lint": ("script",),
    "script_critic": ("script", "state"),
    "images_precheck": ("images",),
    "visual_qc": ("images", "anchors", "script"),
    "audio_qa": ("audio", "script"),
    "audio_review": ("audio", "script"),
    "video_qa": ("video",),
}

STAGE_REQUIREMENTS: dict[str, list[str]] = {
    "images": ["lint", "script_critic"],
    "audio": ["lint", "script_critic"],
    "export": ["lint", "script_critic", "images_precheck", "visual_qc", "audio_qa", "audio_review"],
    "all": ["lint", "script_critic", "images_precheck", "visual_qc", "audio_qa", "audio_review", "video_qa"],
}


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _load_episode(project_dir: Path, ep_id: str) -> tuple[Path, dict | None]:
    ep_path = project_dir / "episodes" / ep_id / "episode.json"
    if not ep_path.exists():
        return ep_path, None
    return ep_path, json.loads(ep_path.read_text(encoding="utf-8-sig"))


def _canonical_json_bytes(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _load_json_optional(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return None


def compute_script_hash(project_dir: Path, ep_id: str) -> str | None:
    ep_path = project_dir / "episodes" / ep_id / "episode.json"
    if not ep_path.exists():
        return None
    h = hashlib.sha256()
    ep = _load_json_optional(ep_path)
    h.update(b"episode.json\0")
    h.update(_canonical_json_bytes(ep) if ep is not None else ep_path.read_bytes())

    # Hash only script/visual-relevant subtrees of story_config.json so cosmetic video/endCard tweaks
    # don't invalidate upstream lint, script_critic, visual_qc, or audio gates.
    cfg = _load_json_optional(project_dir / "story_config.json")
    if cfg is not None:
        script_cfg_view = {
            "visualStyle": cfg.get("visualStyle"),
            "setMaps": cfg.get("setMaps"),
            "anchors": cfg.get("anchors"),
            "qualityControl": cfg.get("qualityControl"),
            "physicsRules": cfg.get("physicsRules"),
            "language": cfg.get("language"),
            "authoringMode": cfg.get("authoringMode"),
        }
        h.update(b"\0story_config.script\0")
        h.update(_canonical_json_bytes(script_cfg_view))
    return h.hexdigest()


def compute_state_hash(project_dir: Path) -> str:
    state_path = project_dir / "story_state.json"
    if not state_path.exists():
        return "none"
    state = _load_json_optional(state_path)
    return hashlib.sha256(
        _canonical_json_bytes(state) if state is not None else state_path.read_bytes()
    ).hexdigest()


def compute_anchors_hash(project_dir: Path) -> str:
    cfg = _load_json_optional(project_dir / "story_config.json")
    if not cfg:
        return "none"
    paths: set[str] = set()
    for group in ("characters", "props", "locations"):
        entries = cfg.get("anchors", {}).get(group, [])
        if isinstance(entries, list):
            for item in entries:
                if isinstance(item, dict) and item.get("localImage"):
                    paths.add(str(item["localImage"]))
    for set_cfg in cfg.get("setMaps", {}).values():
        if isinstance(set_cfg, dict):
            for plate in (set_cfg.get("masterPlates") or {}).values():
                if plate:
                    paths.add(str(plate))
    h = hashlib.sha256()
    for rel in sorted(paths):
        p = project_dir / rel
        if p.exists() and p.is_file():
            h.update(f"{rel}:{_sha256_file(p)}\n".encode("utf-8"))
        else:
            h.update(f"{rel}:MISSING\n".encode("utf-8"))
    return h.hexdigest()


def compute_images_hash(project_dir: Path, ep_id: str) -> str | None:
    _, ep = _load_episode(project_dir, ep_id)
    if not ep or not ep.get("scenes"):
        return None
    h = hashlib.sha256()
    for sc in sorted(ep["scenes"], key=lambda s: int(s.get("scene", 0))):
        num = int(sc.get("scene", 0))
        img_rel = sc.get("image", f"episodes/{ep_id}/images/scene_{num:02d}.jpg")
        img_path = project_dir / img_rel
        if not img_path.exists():
            return None
        h.update(f"{num:02d}:{img_rel}:{_sha256_file(img_path)}\n".encode("utf-8"))
    return h.hexdigest()


def compute_audio_hash(project_dir: Path, ep_id: str) -> str | None:
    _, ep = _load_episode(project_dir, ep_id)
    if not ep or not ep.get("scenes"):
        return None
    h = hashlib.sha256()
    cfg = _load_json_optional(project_dir / "story_config.json")
    if cfg and "audio" in cfg:
        h.update(b"audio_cfg\0")
        h.update(_canonical_json_bytes(cfg.get("audio")))
        # Also hash binary bytes of any custom voiceCloneRef anchor files so redesigning a voice invalidates stale QA gates
        cast = (cfg.get("audio") or {}).get("orpheusCast") or {}
        ref_paths: set[str] = set()
        if isinstance(cast, dict):
            for prof in cast.values():
                if isinstance(prof, dict) and prof.get("voiceCloneRef"):
                    ref_paths.add(str(prof["voiceCloneRef"]).strip())
        for rel in sorted(ref_paths):
            p = Path(rel)
            if not p.is_absolute():
                p = (project_dir / p).resolve()
            if p.exists() and p.is_file():
                h.update(f"voice_ref:{rel}:{_sha256_file(p)}\n".encode("utf-8"))
            else:
                h.update(f"voice_ref:{rel}:MISSING\n".encode("utf-8"))
    for sc in sorted(ep["scenes"], key=lambda s: int(s.get("scene", 0))):
        num = int(sc.get("scene", 0))
        aud_rel = sc.get("audio", f"episodes/{ep_id}/audio/scene_{num:02d}.mp3")
        aud_path = project_dir / aud_rel
        if not aud_path.exists():
            return None
        h.update(f"{num:02d}:{aud_rel}:{_sha256_file(aud_path)}\n".encode("utf-8"))
    return h.hexdigest()


def _sanitize_filename(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_") or "Episode"


def find_export_mp4(project_dir: Path, ep_id: str) -> Path | None:
    exports_dir = project_dir / "exports"
    if not exports_dir.exists():
        return None

    manifest = _load_json_optional(project_dir / "season_manifest.json") or {}
    cfg = _load_json_optional(project_dir / "story_config.json") or {}
    _, ep = _load_episode(project_dir, ep_id)
    season = int(manifest.get("season", 1))

    ep_num_str = re.sub(r"\D", "", ep_id)
    ep_num = int(ep["number"]) if (ep and "number" in ep) else (int(ep_num_str) if ep_num_str else None)

    # 1. Exact expected export filename match
    if ep and ep_num is not None and ep.get("title"):
        series_title = cfg.get("projectTitle") or manifest.get("seriesTitle", "STORY")
        expected = exports_dir / f"{_sanitize_filename(series_title)}_S{season:02d}E{ep_num:02d}_{_sanitize_filename(ep['title'])}.mp4"
        if expected.exists():
            return expected

    # 2. Season+Episode bounded regex match, preferring most recently modified file
    if ep_num is not None:
        pat = re.compile(rf"(?:^|_)S{season:02d}E{ep_num:02d}(?:_|\.)", re.IGNORECASE)
        candidates = [
            p for p in exports_dir.glob("*.mp4")
            if not p.name.startswith("TEST_") and pat.search(p.name)
        ]
        if candidates:
            return max(candidates, key=lambda p: p.stat().st_mtime)

    # 3. Fallback: episode ID bounded token match, preferring most recently modified
    pat_fb = re.compile(rf"(?:^|_){re.escape(ep_id)}(?:_|\.)", re.IGNORECASE)
    candidates = [
        p for p in exports_dir.glob("*.mp4")
        if not p.name.startswith("TEST_") and pat_fb.search(p.name)
    ]
    return max(candidates, key=lambda p: p.stat().st_mtime) if candidates else None


def compute_video_hash(project_dir: Path, ep_id: str) -> str | None:
    mp4 = find_export_mp4(project_dir, ep_id)
    if mp4 is None:
        return None
    h = hashlib.sha256()
    h.update(f"{mp4.name}:{_sha256_file(mp4)}\n".encode("utf-8"))
    srt = mp4.with_suffix(".srt")
    if srt.exists():
        h.update(f"{srt.name}:{_sha256_file(srt)}\n".encode("utf-8"))
    return h.hexdigest()


def compute_all_hashes(project_dir: Path, ep_id: str) -> dict[str, str | None]:
    return {
        "script": compute_script_hash(project_dir, ep_id),
        "state": compute_state_hash(project_dir),
        "anchors": compute_anchors_hash(project_dir),
        "images": compute_images_hash(project_dir, ep_id),
        "audio": compute_audio_hash(project_dir, ep_id),
        "video": compute_video_hash(project_dir, ep_id),
    }


def ledger_path(project_dir: Path, ep_id: str) -> Path:
    return project_dir / "episodes" / ep_id / "gate_status.json"


def load_ledger(project_dir: Path, ep_id: str) -> dict:
    p = ledger_path(project_dir, ep_id)
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8-sig"))
        except Exception:
            pass
    return {"episode": ep_id, "gates": {}}


def _strict_nonneg_int(val, field: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        raise ValueError(f"Cannot record visual_qc PASS: '{field}' must be a non-negative integer (got {val!r})")
    return val


def _validate_visual_qc_evidence(
    project_dir: Path,
    ep_id: str,
    qc_json_path: str | None = None,
    report_path: str | None = None,
) -> dict:
    """
    Fail-closed validator for visual_qc --pass.
    Refuses stale, incomplete, or failing QC reports by requiring a machine-readable
    visual_qc_result.json covering 100% of episode.json scenes with 0 critical/high/schema
    defects, anchor_sheet_passed == True, and timestamp >= newest scene image mtime.
    """
    _, ep = _load_episode(project_dir, ep_id)
    if not ep or not ep.get("scenes"):
        raise ValueError(f"Cannot record visual_qc PASS: missing or empty episode.json for {ep_id}")

    expected_scenes = {int(sc["scene"]) for sc in ep["scenes"] if "scene" in sc}
    max_img_mtime = 0.0
    for sc in ep["scenes"]:
        num = int(sc.get("scene", 0))
        img_rel = sc.get("image", f"episodes/{ep_id}/images/scene_{num:02d}.jpg")
        img_p = project_dir / img_rel
        if not img_p.exists():
            raise ValueError(f"Cannot record visual_qc PASS: missing scene image {img_rel}")
        max_img_mtime = max(max_img_mtime, img_p.stat().st_mtime)

    jp = Path(qc_json_path) if qc_json_path else (project_dir / "episodes" / ep_id / "visual_qc_result.json")
    if not jp.is_absolute():
        jp = project_dir / jp
    if not jp.exists():
        raise ValueError(
            f"Cannot record visual_qc PASS: missing machine-readable QC manifest {jp}. "
            "Run continuity-inspector + qa_media.py --mode verify-facts to generate visual_qc_result.json."
        )
    qc_data = json.loads(jp.read_text(encoding="utf-8-sig"))
    if not isinstance(qc_data, dict):
        raise ValueError(f"Cannot record visual_qc PASS: {jp.name} must be a JSON object")

    critical = _strict_nonneg_int(qc_data.get("critical_count"), "critical_count")
    high = _strict_nonneg_int(qc_data.get("high_count"), "high_count")
    schema_v = _strict_nonneg_int(qc_data.get("schema_violations"), "schema_violations")
    sil_v = _strict_nonneg_int(qc_data.get("minor_silhouette_violations"), "minor_silhouette_violations")
    if critical != 0 or high != 0 or schema_v != 0 or sil_v != 0:
        raise ValueError(
            f"Cannot record visual_qc PASS: defects remain "
            f"(critical={critical}, high={high}, schema_violations={schema_v}, silhouette_violations={sil_v})"
        )
    if qc_data.get("anchor_sheet_passed") is not True:
        raise ValueError("Cannot record visual_qc PASS: anchor_sheet_passed must be true in visual_qc_result.json")

    # Provenance & dual-gate enforcement: block self-certification and skipped Gate 2
    uuid_re = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
    g1_id = str(qc_data.get("gate1_auditor_id", "") or "").strip()
    g1_model = str(qc_data.get("gate1_model", "") or "").strip()
    g2_passed = qc_data.get("gate2_passed")
    g2_id = str(qc_data.get("gate2_auditor_id", "") or "").strip()
    if not uuid_re.match(g1_id):
        raise ValueError(
            "Cannot record visual_qc PASS: missing valid UUID 'gate1_auditor_id' in visual_qc_result.json "
            "(visual_qc_result.json must be produced from an independent continuity-inspector subagent run, not self-written)"
        )
    if not g1_model:
        raise ValueError("Cannot record visual_qc PASS: missing 'gate1_model' in visual_qc_result.json")
    if g2_passed is not True or not uuid_re.match(g2_id):
        raise ValueError(
            "Cannot record visual_qc PASS: Gate 2 (story-alignment-reviewer) must pass with a valid UUID 'gate2_auditor_id' "
            "and 'gate2_passed': true in visual_qc_result.json"
        )
    if g1_id.lower() == g2_id.lower():
        raise ValueError("Cannot record visual_qc PASS: gate1_auditor_id and gate2_auditor_id must be distinct subagent runs")

    audited_raw = qc_data.get("audited_scenes")
    if not isinstance(audited_raw, list):
        raise ValueError("Cannot record visual_qc PASS: 'audited_scenes' must be a list of scene numbers")
    audited = {int(s) for s in audited_raw if not isinstance(s, bool)}
    missing_scenes = sorted(expected_scenes - audited)
    if missing_scenes:
        raise ValueError(
            f"Cannot record visual_qc PASS: visual_qc_result.json omits scenes {missing_scenes} "
            f"(audited {len(audited)}/{len(expected_scenes)})"
        )

    # Freshness check: QC manifest (and optional markdown report) must not predate newest scene image
    if jp.stat().st_mtime + 2.0 < max_img_mtime:
        raise ValueError(
            f"Cannot record visual_qc PASS: {jp.name} is STALE (older than newest scene image). Re-run visual QC."
        )
    if report_path:
        rp = Path(report_path)
        if not rp.is_absolute():
            rp = project_dir / rp
        if rp.exists() and rp.stat().st_mtime + 2.0 < max_img_mtime:
            raise ValueError(
                f"Cannot record visual_qc PASS: report {rp.name} is STALE (older than newest scene image). Re-run visual QC."
            )

    return {
        "qc_json": str(jp.relative_to(project_dir).as_posix()) if jp.is_relative_to(project_dir) else str(jp),
        "qc_json_sha256": _sha256_file(jp),
        "audited_count": len(audited),
        "gate1_auditor_id": g1_id,
        "gate1_model": g1_model,
        "gate2_auditor_id": g2_id,
    }


def record_gate(
    project_dir: Path,
    ep_id: str,
    gate_name: str,
    passed: bool,
    details: str = "",
    report_path: str | None = None,
    qc_json_path: str | None = None,
) -> Path:
    qc_meta: dict = {}
    if gate_name == "visual_qc" and passed:
        qc_meta = _validate_visual_qc_evidence(
            project_dir, ep_id, qc_json_path=qc_json_path, report_path=report_path
        )

    data = load_ledger(project_dir, ep_id)
    deps = GATE_DEPENDENCIES.get(gate_name, ("script",))
    cur = compute_all_hashes(project_dir, ep_id)
    recorded_hashes = {k: cur.get(k) for k in deps}

    entry: dict = {
        "passed": bool(passed),
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "hashes": recorded_hashes,
        "details": details,
    }
    entry.update(qc_meta)
    if report_path:
        rp = Path(report_path)
        if not rp.is_absolute():
            rp = project_dir / rp
        if not rp.exists() or rp.stat().st_size == 0:
            raise FileNotFoundError(f"Gate evidence report not found or empty: {rp}")
        entry["report"] = str(rp.relative_to(project_dir).as_posix()) if rp.is_relative_to(project_dir) else str(rp)
        entry["report_sha256"] = _sha256_file(rp)

    data.setdefault("gates", {})[gate_name] = entry
    p = ledger_path(project_dir, ep_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(p)
    return p


def verify_gates(
    project_dir: Path,
    ep_id: str,
    required_gates: list[str],
) -> tuple[bool, list[str]]:
    data = load_ledger(project_dir, ep_id)
    gates = data.get("gates", {})
    cur = compute_all_hashes(project_dir, ep_id)
    failures: list[str] = []

    for g in required_gates:
        rec = gates.get(g)
        if not rec:
            failures.append(f"[{g}] NOT RUN — no pass record in gate_status.json")
            continue
        if not rec.get("passed"):
            failures.append(f"[{g}] FAILED — {rec.get('details') or 'last run did not pass'}")
            continue
        rec_hashes = rec.get("hashes", {})
        deps = GATE_DEPENDENCIES.get(g, ())
        for dep in deps:
            now_h = cur.get(dep)
            old_h = rec_hashes.get(dep)
            if now_h is None:
                failures.append(f"[{g}] MISSING INPUT — '{dep}' files are incomplete or missing")
            elif old_h != now_h:
                failures.append(
                    f"[{g}] STALE — '{dep}' changed since {g} passed at {rec.get('timestamp', '?')}; re-run {g}"
                )

    return (len(failures) == 0), failures


def main() -> None:
    parser = argparse.ArgumentParser(description="Fail-closed content-hash gate ledger for Google Flow Story Studio")
    parser.add_argument("project_dir", help="Project directory containing story_config.json")
    parser.add_argument("episode", help="Episode ID, e.g. ep01")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_rec = sub.add_parser("record", help="Record a gate result stamped with current SHA-256 hashes")
    p_rec.add_argument("gate", choices=sorted(GATE_DEPENDENCIES.keys()))
    grp = p_rec.add_mutually_exclusive_group(required=True)
    grp.add_argument("--pass", dest="passed", action="store_true")
    grp.add_argument("--fail", dest="passed", action="store_false")
    p_rec.add_argument("--details", default="", help="Optional short summary")
    p_rec.add_argument("--report", default=None, help="Optional path to saved QC report markdown to hash as evidence")
    p_rec.add_argument("--qc-json", default=None, help="Path to machine-readable visual_qc_result.json (required for visual_qc --pass)")

    p_chk = sub.add_parser("check", help="Verify all required gates for a pipeline stage")
    p_chk.add_argument("--stage", choices=sorted(STAGE_REQUIREMENTS.keys()), default="export")

    args = parser.parse_args()
    project_dir = Path(args.project_dir).resolve()

    if args.cmd == "record":
        try:
            out = record_gate(
                project_dir,
                args.episode,
                args.gate,
                args.passed,
                args.details,
                report_path=args.report,
                qc_json_path=args.qc_json,
            )
        except (ValueError, FileNotFoundError, TypeError, json.JSONDecodeError) as exc:
            print(f"[GATE-LEDGER BLOCKED] {exc}")
            sys.exit(1)
        status = "PASS" if args.passed else "FAIL"
        print(f"[GATE-LEDGER] Recorded {args.gate}={status} in {out}")
        sys.exit(0)

    req = STAGE_REQUIREMENTS[args.stage]
    ok, failures = verify_gates(project_dir, args.episode, req)
    print(f"=== Gate Verification ({args.stage}): {project_dir.name} / {args.episode} ===")
    if ok:
        print(f"ALL REQUIRED GATES VERIFIED ({', '.join(req)}).")
        sys.exit(0)
    print(f"[BLOCKED: {len(failures)} gate issue(s)]")
    for f in failures:
        print(f"  - {f}")
    sys.exit(1)


if __name__ == "__main__":
    main()
