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
    "script_critic": ("script",),
    "images_precheck": ("images",),
    "visual_qc": ("images", "script"),
    "audio_qa": ("audio", "script"),
    "audio_review": ("audio", "script"),
    "video_qa": ("video",),
}

STAGE_REQUIREMENTS: dict[str, list[str]] = {
    "images": ["lint", "script_critic"],
    "audio": ["lint", "script_critic", "images_precheck"],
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


def compute_script_hash(project_dir: Path, ep_id: str) -> str | None:
    ep_path = project_dir / "episodes" / ep_id / "episode.json"
    cfg_path = project_dir / "story_config.json"
    if not ep_path.exists():
        return None
    h = hashlib.sha256()
    h.update(b"episode.json\0")
    h.update(ep_path.read_bytes())
    if cfg_path.exists():
        h.update(b"\0story_config.json\0")
        h.update(cfg_path.read_bytes())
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
    for sc in sorted(ep["scenes"], key=lambda s: int(s.get("scene", 0))):
        num = int(sc.get("scene", 0))
        aud_rel = sc.get("audio", f"episodes/{ep_id}/audio/scene_{num:02d}.mp3")
        aud_path = project_dir / aud_rel
        if not aud_path.exists():
            return None
        h.update(f"{num:02d}:{aud_rel}:{_sha256_file(aud_path)}\n".encode("utf-8"))
    return h.hexdigest()


def compute_video_hash(project_dir: Path, ep_id: str) -> str | None:
    exports_dir = project_dir / "exports"
    if not exports_dir.exists():
        return None
    ep_num = re.sub(r"\D", "", ep_id)
    tag = f"E{int(ep_num):02d}" if ep_num else ep_id.upper()
    candidates = [
        p for p in sorted(exports_dir.glob("*.mp4"))
        if not p.name.startswith("TEST_") and (tag in p.name.upper() or ep_id.upper() in p.name.upper())
    ]
    if not candidates:
        return None
    mp4 = candidates[-1]
    h = hashlib.sha256()
    h.update(f"{mp4.name}:{_sha256_file(mp4)}\n".encode("utf-8"))
    srt = mp4.with_suffix(".srt")
    if srt.exists():
        h.update(f"{srt.name}:{_sha256_file(srt)}\n".encode("utf-8"))
    return h.hexdigest()


def compute_all_hashes(project_dir: Path, ep_id: str) -> dict[str, str | None]:
    return {
        "script": compute_script_hash(project_dir, ep_id),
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


def record_gate(
    project_dir: Path,
    ep_id: str,
    gate_name: str,
    passed: bool,
    details: str = "",
) -> Path:
    data = load_ledger(project_dir, ep_id)
    deps = GATE_DEPENDENCIES.get(gate_name, ("script",))
    cur = compute_all_hashes(project_dir, ep_id)
    recorded_hashes = {k: cur.get(k) for k in deps}

    data.setdefault("gates", {})[gate_name] = {
        "passed": bool(passed),
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "hashes": recorded_hashes,
        "details": details,
    }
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

    p_chk = sub.add_parser("check", help="Verify all required gates for a pipeline stage")
    p_chk.add_argument("--stage", choices=sorted(STAGE_REQUIREMENTS.keys()), default="export")

    args = parser.parse_args()
    project_dir = Path(args.project_dir).resolve()

    if args.cmd == "record":
        out = record_gate(project_dir, args.episode, args.gate, args.passed, args.details)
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
