"""
Google Flow Story Studio — Fail-Closed Content-Hash Gate Ledger (v6)
Tracks SHA-256 content hashes of episode inputs/outputs across every QA gate
in <project_dir>/episodes/<epXX>/gate_status.json so downstream stages
(especially CPU/GPU-heavy export_video.py) fail closed if any upstream gate
was skipped, failed, or invalidated by a subsequent file edit.

v6 Enhancements:
  - Decoupled `spoken_script` hash: audio_qa & audio_review bind to ("audio", "spoken_script")
    so editing visual prompts or visualSpec NEVER invalidates valid audio gates.
  - Strict `visual_qc_result.json` (schemaVersion: 2) hash-bound provenance: verifies
    images_sha256, anchors_sha256, facts_sha256, alignment_sha256, distinct Gate 1 & Gate 2
    auditor UUIDs, and cross-model critic validation against `criticModelPreference`.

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
import math
import random
import re
import sys
from pathlib import Path

GATE_DEPENDENCIES: dict[str, tuple[str, ...]] = {
    "lint": ("script",),
    "script_critic": ("script", "state"),
    "images_precheck": ("images",),
    "visual_qc": ("images", "anchors", "script"),
    "audio_qa": ("audio", "spoken_script"),
    "audio_review": ("audio", "spoken_script"),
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


def compute_spoken_script_hash(project_dir: Path, ep_id: str) -> str | None:
    """
    Hashes ONLY spoken/audio-relevant fields of episode.json + story_config.json -> audio.
    Editing visual prompts, visualSpec, anchors, or cameraZones never invalidates passing audio gates.
    """
    _, ep = _load_episode(project_dir, ep_id)
    if ep is None:
        return None
    spoken_scenes = []
    for sc in sorted(ep.get("scenes", []), key=lambda s: int(s.get("scene", 0))):
        spoken_scenes.append({
            "scene": sc.get("scene"),
            "speaker": sc.get("speaker"),
            "text": sc.get("text"),
            "speechText": sc.get("speechText"),
            "sfx": sc.get("sfx"),
        })
    cfg = _load_json_optional(project_dir / "story_config.json") or {}
    payload = {
        "number": ep.get("number"),
        "title": ep.get("title"),
        "language": cfg.get("language"),
        "audio": cfg.get("audio"),
        "scenes": spoken_scenes,
    }
    return hashlib.sha256(_canonical_json_bytes(payload)).hexdigest()


def compute_state_hash(project_dir: Path) -> str:
    state_path = project_dir / "story_state.json"
    if not state_path.exists():
        return "none"
    state = _load_json_optional(state_path)
    return hashlib.sha256(
        _canonical_json_bytes(state) if state is not None else state_path.read_bytes()
    ).hexdigest()


def compute_anchors_hash(project_dir: Path, ep_id: str | None = None) -> str:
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
            for zval in (set_cfg.get("cameraZones") or {}).values():
                if isinstance(zval, dict) and zval.get("localImage"):
                    paths.add(str(zval["localImage"]))
    if ep_id:
        _, ep = _load_episode(project_dir, ep_id)
        sp = (ep or {}).get("statePlates")
        if isinstance(sp, dict):
            for v in sp.values():
                if isinstance(v, dict) and v.get("localImage"):
                    paths.add(str(v["localImage"]))
        elif isinstance(sp, list):
            for v in sp:
                if isinstance(v, dict) and v.get("localImage"):
                    paths.add(str(v["localImage"]))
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


def compute_scene_image_hashes(project_dir: Path, ep_id: str) -> dict[str, str]:
    """Returns {str(scene_num): sha256} for every scene whose image file exists."""
    _, ep = _load_episode(project_dir, ep_id)
    if not ep or not ep.get("scenes"):
        return {}
    out: dict[str, str] = {}
    for sc in sorted(ep["scenes"], key=lambda s: int(s.get("scene", 0))):
        num = int(sc.get("scene", 0))
        img_rel = sc.get("image", f"episodes/{ep_id}/images/scene_{num:02d}.jpg")
        img_path = project_dir / img_rel
        if img_path.exists() and img_path.is_file():
            out[str(num)] = _sha256_file(img_path)
    return out


def compute_scene_text_hashes(project_dir: Path, ep_id: str) -> dict[str, str]:
    """Returns {str(scene_num): sha256} over narration/alignment-relevant fields."""
    _, ep = _load_episode(project_dir, ep_id)
    if not ep or not ep.get("scenes"):
        return {}
    out: dict[str, str] = {}
    for sc in sorted(ep["scenes"], key=lambda s: int(s.get("scene", 0))):
        num = int(sc.get("scene", 0))
        vs = sc.get("visualSpec") if isinstance(sc.get("visualSpec"), dict) else {}
        payload = {
            "scene": num,
            "title": sc.get("title"),
            "speaker": sc.get("speaker"),
            "speakerOffscreen": sc.get("speakerOffscreen", False),
            "text": sc.get("text"),
            "shotScale": vs.get("shotScale") or sc.get("shotScale"),
            "lightingMood": vs.get("lightingMood") or sc.get("lightingMood"),
            "atomicAction": vs.get("atomicAction"),
        }
        out[str(num)] = hashlib.sha256(_canonical_json_bytes(payload)).hexdigest()
    return out


def compute_scene_continuity_dep_hashes(project_dir: Path, ep_id: str) -> dict[str, str]:
    """
    Returns {str(scene_num): sha256} over each scene's continuity dependencies:
    its active character/prop anchor images+traits, its cameraZone/statePlate image,
    and applicable setMap invariants. Changing an unrelated character anchor does NOT
    invalidate scenes where that character does not appear.
    """
    _, ep = _load_episode(project_dir, ep_id)
    cfg = _load_json_optional(project_dir / "story_config.json") or {}
    if not ep or not ep.get("scenes"):
        return {}

    anchor_index: dict[str, dict] = {}
    for grp in ("characters", "props", "locations"):
        for item in (cfg.get("anchors") or {}).get(grp, []) or []:
            if isinstance(item, dict) and item.get("id"):
                anchor_index[str(item["id"])] = item

    def _file_sig(rel: str | None) -> str:
        if not rel:
            return "none"
        p = project_dir / rel
        return _sha256_file(p) if (p.exists() and p.is_file()) else f"MISSING:{rel}"

    sp_map: dict[str, dict] = {}
    raw_sp = ep.get("statePlates")
    if isinstance(raw_sp, dict):
        for k, v in raw_sp.items():
            if isinstance(v, dict):
                sp_map[str(k)] = v
    elif isinstance(raw_sp, list):
        for v in raw_sp:
            if isinstance(v, dict) and v.get("id"):
                sp_map[str(v["id"])] = v

    out: dict[str, str] = {}
    for sc in sorted(ep["scenes"], key=lambda s: int(s.get("scene", 0))):
        num = int(sc.get("scene", 0))
        vs = sc.get("visualSpec") if isinstance(sc.get("visualSpec"), dict) else {}
        zone = str(vs.get("cameraZone") or sc.get("cameraZone") or "").strip()
        sp_id = str(vs.get("statePlateId") or sc.get("statePlateId") or "").strip()

        active_ids: set[str] = set()
        for s in (vs.get("subjects") or []):
            if isinstance(s, dict) and s.get("id"):
                active_ids.add(str(s["id"]))
        for p in (vs.get("activeProps") or []):
            if isinstance(p, dict) and p.get("id"):
                active_ids.add(str(p["id"]))
            elif isinstance(p, str):
                active_ids.add(p)
        for a in (sc.get("anchors") or []):
            active_ids.add(str(a))
        for c in (sc.get("expectedContainerCast") or []):
            active_ids.add(str(c))

        anchor_sigs = {}
        for aid in sorted(active_ids):
            item = anchor_index.get(aid)
            if item:
                anchor_sigs[aid] = {
                    "img": _file_sig(item.get("localImage")),
                    "immutableTraits": item.get("immutableTraits"),
                    "forbiddenTraits": item.get("forbiddenTraits"),
                    "silhouetteLock": item.get("silhouetteLock"),
                    "scaleRuler": item.get("scaleRuler"),
                }

        plate_sig = "none"
        invariants_sig = []
        for set_cfg in (cfg.get("setMaps") or {}).values():
            if not isinstance(set_cfg, dict):
                continue
            cz = (set_cfg.get("cameraZones") or {}).get(zone)
            mp = (set_cfg.get("masterPlates") or {}).get(zone)
            if cz is not None or mp is not None:
                rel = cz.get("localImage") if isinstance(cz, dict) else mp
                plate_sig = _file_sig(rel or mp)
                for inv in (set_cfg.get("invariants") or []):
                    if isinstance(inv, dict):
                        applies = inv.get("appliesToZones") or []
                        if not applies or not zone or zone in applies:
                            invariants_sig.append(inv)
                break

        sp_sig = _file_sig(sp_map[sp_id].get("localImage")) if sp_id in sp_map else "none"
        payload = {
            "zone": zone,
            "plate": plate_sig,
            "statePlate": sp_sig,
            "anchors": anchor_sigs,
            "invariants": invariants_sig,
            "physicsRules": cfg.get("physicsRules"),
        }
        out[str(num)] = hashlib.sha256(_canonical_json_bytes(payload)).hexdigest()
    return out


DEFAULT_QC_RUBRIC_VERSION = "visual-qc-v3"


def anchor_cache_path(project_dir: Path) -> Path:
    return project_dir / ".qa_cache" / "anchors_cache.json"


def load_anchor_audit_cache(
    project_dir: Path,
    anchors_sha256: str,
    rubric_version: str = DEFAULT_QC_RUBRIC_VERSION,
) -> dict | None:
    p = anchor_cache_path(project_dir)
    doc = _load_json_optional(p)
    if not isinstance(doc, dict):
        return None
    entry = (doc.get("entries") or {}).get(anchors_sha256)
    if not isinstance(entry, dict):
        return None
    if entry.get("anchor_sheet_passed") is not True:
        return None
    if entry.get("rubric_version") != rubric_version:
        return None
    return entry


def save_anchor_audit_cache(
    project_dir: Path,
    anchors_sha256: str,
    anchor_plates: list,
    rubric_version: str = DEFAULT_QC_RUBRIC_VERSION,
    model_id: str = "",
    auditor_id: str = "",
) -> Path:
    p = anchor_cache_path(project_dir)
    doc = _load_json_optional(p)
    if not isinstance(doc, dict):
        doc = {"schemaVersion": 1, "entries": {}}
    doc.setdefault("entries", {})[anchors_sha256] = {
        "anchor_sheet_passed": True,
        "anchor_plates": anchor_plates if isinstance(anchor_plates, list) else [],
        "rubric_version": rubric_version,
        "model_id": model_id,
        "auditor_id": auditor_id,
        "cached_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(p)
    return p


def compute_delta_qc_plan(
    project_dir: Path,
    ep_id: str,
    rubric_version: str = DEFAULT_QC_RUBRIC_VERSION,
    include_neighbors: bool = True,
) -> dict:
    """
    Computes which scenes actually require Gate 1 (continuity) and Gate 2 (alignment)
    re-auditing based on per-scene image hashes, continuity dependency hashes, and text hashes.
    Fail-closed: missing/malformed prior facts or failed/uncertain scenes are always marked dirty.
    """
    _, ep = _load_episode(project_dir, ep_id)
    if not ep or not ep.get("scenes"):
        raise ValueError(f"Missing or empty episode.json for {ep_id}")

    all_scenes = sorted(int(sc["scene"]) for sc in ep["scenes"] if "scene" in sc)
    all_set = set(all_scenes)
    img_hashes = compute_scene_image_hashes(project_dir, ep_id)
    txt_hashes = compute_scene_text_hashes(project_dir, ep_id)
    dep_hashes = compute_scene_continuity_dep_hashes(project_dir, ep_id)
    anchors_sha = compute_anchors_hash(project_dir, ep_id=ep_id)

    cached_anchor = load_anchor_audit_cache(project_dir, anchors_sha, rubric_version=rubric_version)
    anchor_audit_cached = cached_anchor is not None

    ep_dir = project_dir / "episodes" / ep_id
    prior_facts = _load_json_optional(ep_dir / "visual_facts.json") or {}
    prior_align = _load_json_optional(ep_dir / "alignment_facts.json") or {}

    facts_by_scene: dict[int, dict] = {}
    if prior_facts.get("anchor_sheet_passed") is True:
        for item in prior_facts.get("scenes", []) or []:
            if isinstance(item, dict) and "scene" in item:
                facts_by_scene[int(item["scene"])] = item

    align_by_scene: dict[int, dict] = {}
    for item in prior_align.get("scenes", []) or []:
        if isinstance(item, dict) and "scene" in item:
            align_by_scene[int(item["scene"])] = item

    g1_direct_dirty: set[int] = set()
    g2_direct_dirty: set[int] = set()

    for s in all_scenes:
        ks = str(s)
        cur_img = img_hashes.get(ks)
        if not cur_img:
            g1_direct_dirty.add(s)
            g2_direct_dirty.add(s)
            continue

        pf = facts_by_scene.get(s)
        g1_ok = False
        if pf and pf.get("image_sha256") == cur_img and pf.get("continuity_dep_sha256") == dep_hashes.get(ks):
            if pf.get("rubric_version", rubric_version) == rubric_version:
                checks = pf.get("checks") if isinstance(pf.get("checks"), dict) else {}
                if checks and all(
                    isinstance(v, dict) and str(v.get("status", "")).lower() in ("pass", "occluded", "not_applicable")
                    for v in checks.values()
                ):
                    g1_ok = True
        if not g1_ok:
            g1_direct_dirty.add(s)

        pa = align_by_scene.get(s)
        g2_ok = False
        if pa and pa.get("image_sha256") == cur_img and pa.get("text_sha256") == txt_hashes.get(ks):
            if pa.get("rubric_version", rubric_version) == rubric_version:
                if str(pa.get("status", "")).lower() == "pass":
                    g2_ok = True
        if not g2_ok:
            g2_direct_dirty.add(s)

    def _expand_neighbors(dirty: set[int]) -> list[int]:
        if not include_neighbors or not dirty or len(dirty) == len(all_scenes):
            return sorted(dirty)
        expanded = set(dirty)
        for s in list(dirty):
            if (s - 1) in all_set:
                expanded.add(s - 1)
            if (s + 1) in all_set:
                expanded.add(s + 1)
        return sorted(expanded)

    g1_dirty = _expand_neighbors(g1_direct_dirty)
    g2_dirty = _expand_neighbors(g2_direct_dirty)
    return {
        "schemaVersion": 1,
        "episode": ep_id,
        "rubric_version": rubric_version,
        "anchors_sha256": anchors_sha,
        "anchor_audit_cached": anchor_audit_cached,
        "total_scenes": len(all_scenes),
        "dirty_scenes_gate1": g1_dirty,
        "reusable_scenes_gate1": sorted(all_set - set(g1_dirty)),
        "dirty_scenes_gate2": g2_dirty,
        "reusable_scenes_gate2": sorted(all_set - set(g2_dirty)),
        "scene_image_hashes": img_hashes,
        "scene_text_hashes": txt_hashes,
        "scene_continuity_dep_hashes": dep_hashes,
    }


def compute_audio_hash(project_dir: Path, ep_id: str) -> str | None:
    _, ep = _load_episode(project_dir, ep_id)
    if not ep or not ep.get("scenes"):
        return None
    h = hashlib.sha256()
    cfg = _load_json_optional(project_dir / "story_config.json")
    if cfg and "audio" in cfg:
        h.update(b"audio_cfg\0")
        h.update(_canonical_json_bytes(cfg.get("audio")))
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

    if ep and ep_num is not None and ep.get("title"):
        series_title = cfg.get("projectTitle") or manifest.get("seriesTitle", "STORY")
        expected = exports_dir / f"{_sanitize_filename(series_title)}_S{season:02d}E{ep_num:02d}_{_sanitize_filename(ep['title'])}.mp4"
        if expected.exists():
            return expected

    if ep_num is not None:
        pat = re.compile(rf"(?:^|_)S{season:02d}E{ep_num:02d}(?:_|\.)", re.IGNORECASE)
        candidates = [
            p for p in exports_dir.glob("*.mp4")
            if not p.name.startswith("TEST_") and pat.search(p.name)
        ]
        if candidates:
            return max(candidates, key=lambda p: p.stat().st_mtime)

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
        "spoken_script": compute_spoken_script_hash(project_dir, ep_id),
        "state": compute_state_hash(project_dir),
        "anchors": compute_anchors_hash(project_dir, ep_id=ep_id),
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


def compute_economy_audit_sample(
    dirty_scenes: list[int],
    escalated_scenes: list[int],
    high_risk_scenes: list[int] | None = None,
    *,
    sample_rate: float = 0.25,
    seed: str | int = "economy-v1",
) -> dict:
    """
    Computes the mandatory Pass 2 independent cross-model audit set for ECONOMY Cascade QC:
      - 100% of escalated (fail/uncertain/low-confidence) scenes
      - 100% of high-risk scenes
      - Random `sample_rate` (default 25%, min 1 if clean scenes exist) of remaining clean scenes
    """
    dirty_set = sorted(set(int(s) for s in dirty_scenes))
    esc_set = sorted(set(int(s) for s in escalated_scenes) & set(dirty_set))
    hr_set = sorted(set(int(s) for s in (high_risk_scenes or [])) & set(dirty_set))
    mandatory = set(esc_set) | set(hr_set)
    clean_pool = [s for s in dirty_set if s not in mandatory]

    clean_sample: list[int] = []
    if clean_pool and sample_rate > 0:
        k = max(1, math.ceil(len(clean_pool) * sample_rate))
        rng = random.Random(str(seed))
        clean_sample = sorted(rng.sample(clean_pool, min(k, len(clean_pool))))

    audit_scenes = sorted(mandatory | set(clean_sample))
    return {
        "dirty_scenes": dirty_set,
        "escalated_scenes": esc_set,
        "high_risk_scenes": hr_set,
        "clean_sample_scenes": clean_sample,
        "audit_scenes": audit_scenes,
        "sample_rate": sample_rate,
    }


def _is_valid_auditor_id(auditor_id: str) -> bool:
    """Accepts Antigravity conversation UUIDs or external-agent run IDs (ext:<provider>:<run_id>)."""
    if not auditor_id:
        return False
    uuid_re = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
    ext_re = re.compile(r"^ext:[a-z0-9_.-]+:[A-Za-z0-9_.-]{3,}$", re.IGNORECASE)
    return bool(uuid_re.match(auditor_id) or ext_re.match(auditor_id))


def _validate_critic_model(model_name: str, field_name: str, cfg: dict | None, writer_family: str) -> None:
    if not model_name:
        raise ValueError(f"Cannot record visual_qc PASS: missing '{field_name}' in visual_qc_result.json")
    if model_name.strip().lower() == "inherit":
        raise ValueError(f"Cannot record visual_qc PASS: '{field_name}' cannot be 'inherit' (cross-model critic required)")
    if writer_family and writer_family.lower() in model_name.lower():
        raise ValueError(
            f"Cannot record visual_qc PASS: '{field_name}' ('{model_name}') matches writerModelFamily '{writer_family}'"
        )
    if cfg:
        qc = cfg.get("qualityControl") or {}
        allowed = list(qc.get("criticModelPreference") or [])
        for k in ("criticModel", "criticFallbackModel"):
            if qc.get(k) and qc[k] not in allowed:
                allowed.append(qc[k])
        gate_fb = qc.get("gateModelFallbacks")
        if isinstance(gate_fb, dict):
            for lst in gate_fb.values():
                if isinstance(lst, list):
                    for m in lst:
                        if m and m not in allowed:
                            allowed.append(m)
        if allowed and model_name not in allowed:
            raise ValueError(
                f"Cannot record visual_qc PASS: '{field_name}' ('{model_name}') is not in "
                f"story_config.json criticModelPreference / gateModelFallbacks {allowed}"
            )


def _validate_visual_qc_evidence(
    project_dir: Path,
    ep_id: str,
    qc_json_path: str | None = None,
    report_path: str | None = None,
) -> dict:
    """
    Fail-closed v6 validator for visual_qc --pass.
    Requires schemaVersion == 2 visual_qc_result.json bound by exact SHA-256 hashes to
    images, anchors, visual_facts.json, and alignment_facts.json, with distinct Gate 1 & Gate 2
    auditor UUIDs and cross-model critics, plus in-process qa_verify_facts() passing with 0 errors.
    """
    _, ep = _load_episode(project_dir, ep_id)
    if not ep or not ep.get("scenes"):
        raise ValueError(f"Cannot record visual_qc PASS: missing or empty episode.json for {ep_id}")
    cfg = _load_json_optional(project_dir / "story_config.json")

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
            "Run continuity-inspector + story-alignment-reviewer + qa_media.py --mode verify-facts."
        )
    qc_data = json.loads(jp.read_text(encoding="utf-8-sig"))
    if not isinstance(qc_data, dict):
        raise ValueError(f"Cannot record visual_qc PASS: {jp.name} must be a JSON object")

    if qc_data.get("schemaVersion") != 2:
        raise ValueError(
            f"Cannot record visual_qc PASS: {jp.name} must have schemaVersion=2 (got {qc_data.get('schemaVersion')!r})"
        )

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

    g1_id = str(qc_data.get("gate1_auditor_id", "") or "").strip()
    g1_model = str(qc_data.get("gate1_model", "") or "").strip()
    g2_passed = qc_data.get("gate2_passed")
    g2_id = str(qc_data.get("gate2_auditor_id", "") or "").strip()
    g2_model = str(qc_data.get("gate2_model", "") or "").strip()
    writer_family = str(
        qc_data.get("writer_model_family")
        or ((cfg or {}).get("qualityControl") or {}).get("writerModelFamily")
        or ""
    ).strip()

    if not _is_valid_auditor_id(g1_id):
        raise ValueError("Cannot record visual_qc PASS: missing valid UUID or ext:<provider>:<id> 'gate1_auditor_id'")
    if g2_passed is not True or not _is_valid_auditor_id(g2_id):
        raise ValueError(
            "Cannot record visual_qc PASS: Gate 2 (story-alignment-reviewer) must pass with valid 'gate2_auditor_id' and 'gate2_passed': true"
        )
    if g1_id.lower() == g2_id.lower():
        raise ValueError("Cannot record visual_qc PASS: gate1_auditor_id and gate2_auditor_id must be distinct subagent runs")

    _validate_critic_model(g1_model, "gate1_model", cfg, writer_family)
    _validate_critic_model(g2_model, "gate2_model", cfg, writer_family)

    # ECONOMY Cascade QC fail-closed disagreement tripwire
    qc_mode = str(
        qc_data.get("qc_mode")
        or ((cfg or {}).get("qualityControl") or {}).get("qcMode")
        or "STRICT"
    ).strip().upper()
    cascade_meta: dict = {"qc_mode": qc_mode}
    if qc_mode == "ECONOMY":
        audit_scenes_raw = qc_data.get("cascade_audit_scenes")
        clean_sample_raw = qc_data.get("cascade_clean_sample_scenes") or []
        if not isinstance(audit_scenes_raw, list) or not audit_scenes_raw:
            raise ValueError(
                "Cannot record visual_qc PASS in ECONOMY mode: 'cascade_audit_scenes' must list "
                "the scenes audited by the independent Pass 2 cross-model auditor"
            )
        audit_set = {int(s) for s in audit_scenes_raw if not isinstance(s, bool)}
        clean_sample_count = len([s for s in clean_sample_raw if not isinstance(s, bool)])
        disagree = _strict_nonneg_int(qc_data.get("cascade_disagreement_count", 0), "cascade_disagreement_count")
        crit_disagree = _strict_nonneg_int(
            qc_data.get("cascade_critical_disagreement", 0), "cascade_critical_disagreement"
        )
        disagree_rate = (disagree / max(1, clean_sample_count)) if clean_sample_count > 0 else (1.0 if disagree > 0 else 0.0)
        expanded_to_full = expected_scenes.issubset(audit_set)
        if (crit_disagree > 0 or disagree_rate > 0.02) and not expanded_to_full:
            raise ValueError(
                f"Cannot record visual_qc PASS in ECONOMY mode: Pass 2 disagreement tripwire fired "
                f"(critical={crit_disagree}, rate={disagree_rate:.1%} > 2.0%) — must expand Pass 2 audit to 100% of scenes"
            )
        cascade_meta.update(
            {
                "cascade_audit_count": len(audit_set),
                "cascade_clean_sample_count": clean_sample_count,
                "cascade_disagreement_count": disagree,
                "cascade_disagreement_rate": round(disagree_rate, 4),
                "cascade_expanded_to_full": expanded_to_full,
            }
        )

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

    facts_p = project_dir / "episodes" / ep_id / "visual_facts.json"
    align_p = project_dir / "episodes" / ep_id / "alignment_facts.json"
    if not facts_p.exists():
        raise ValueError(f"Cannot record visual_qc PASS: missing {facts_p.name}")
    if not align_p.exists():
        raise ValueError(f"Cannot record visual_qc PASS: missing {align_p.name}")

    # Content-hash binding checks (v6)
    cur_images = compute_images_hash(project_dir, ep_id)
    cur_anchors = compute_anchors_hash(project_dir, ep_id=ep_id)
    cur_facts = _sha256_file(facts_p)
    cur_align = _sha256_file(align_p)

    for key, expected_hash in (
        ("images_sha256", cur_images),
        ("anchors_sha256", cur_anchors),
        ("facts_sha256", cur_facts),
        ("alignment_sha256", cur_align),
    ):
        actual = str(qc_data.get(key) or "").strip()
        if not actual or actual != expected_hash:
            raise ValueError(
                f"Cannot record visual_qc PASS: '{key}' mismatch in {jp.name} "
                f"(recorded={actual[:12] or 'MISSING'}, current={(expected_hash or '')[:12]}). Re-run visual QC."
            )

    try:
        from qa_media import qa_verify_facts
        fact_errors, _ = qa_verify_facts(project_dir, ep_id)
    except Exception as exc:
        raise ValueError(f"Cannot record visual_qc PASS: qa_verify_facts failed to execute ({exc})") from exc
    if fact_errors:
        preview = "; ".join(fact_errors[:5])
        more = f" (+{len(fact_errors) - 5} more)" if len(fact_errors) > 5 else ""
        raise ValueError(
            f"Cannot record visual_qc PASS: verify-facts failed ({len(fact_errors)} error(s)): {preview}{more}"
        )

    reused_g1 = qc_data.get("reused_scenes_gate1") or []
    delta_hit_rate = round(len(reused_g1) / max(1, len(expected_scenes)), 4) if isinstance(reused_g1, list) else 0.0
    return {
        "qc_json": str(jp.relative_to(project_dir).as_posix()) if jp.is_relative_to(project_dir) else str(jp),
        "qc_json_sha256": _sha256_file(jp),
        "facts_sha256": cur_facts,
        "alignment_sha256": cur_align,
        "audited_count": len(audited),
        "delta_cache_hit_rate": delta_hit_rate,
        "gate1_auditor_id": g1_id,
        "gate1_model": g1_model,
        "gate2_auditor_id": g2_id,
        "gate2_model": g2_model,
        **cascade_meta,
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
        # Auto-cache passing Pass 0 anchor audit across episodes keyed by anchors_sha256
        try:
            facts_doc = _load_json_optional(project_dir / "episodes" / ep_id / "visual_facts.json") or {}
            if facts_doc.get("anchor_sheet_passed") is True:
                save_anchor_audit_cache(
                    project_dir,
                    compute_anchors_hash(project_dir, ep_id=ep_id),
                    facts_doc.get("anchor_plates") or [],
                    rubric_version=str(facts_doc.get("rubric_version") or DEFAULT_QC_RUBRIC_VERSION),
                    model_id=str(qc_meta.get("gate1_model") or ""),
                    auditor_id=str(qc_meta.get("gate1_auditor_id") or ""),
                )
        except OSError:
            pass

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

    # Append-only gate history for gate first-pass rate & rework window telemetry
    history_entry = {
        "timestamp": entry["timestamp"],
        "episode": ep_id,
        "gate": gate_name,
        "passed": entry["passed"],
        "details": entry["details"],
        "hashes": entry["hashes"],
    }
    hp = project_dir / "episodes" / ep_id / "gate_history.jsonl"
    try:
        with hp.open("a", encoding="utf-8") as hf:
            hf.write(json.dumps(history_entry, ensure_ascii=False) + "\n")
    except OSError:
        pass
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

    p_delta = sub.add_parser("delta-plan", help="Compute per-scene dirty vs reusable QC plan (JSON)")
    p_delta.add_argument("--no-neighbors", action="store_true", help="Do not include +/-1 continuity neighbor scenes")
    p_delta.add_argument("--rubric-version", default=DEFAULT_QC_RUBRIC_VERSION)
    p_delta.add_argument("--write", action="store_true", help="Also write episodes/<epXX>/_qa/_delta_qc_plan_<epXX>.json")

    args = parser.parse_args()
    project_dir = Path(args.project_dir).resolve()

    if args.cmd == "delta-plan":
        plan = compute_delta_qc_plan(
            project_dir,
            args.episode,
            rubric_version=args.rubric_version,
            include_neighbors=not args.no_neighbors,
        )
        if args.write:
            out_p = project_dir / "episodes" / args.episode / "_qa" / f"_delta_qc_plan_{args.episode}.json"
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(json.dumps(plan, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(
            f"[DELTA-QC] {args.episode}: anchors_cached={plan['anchor_audit_cached']} | "
            f"Gate1 dirty={len(plan['dirty_scenes_gate1'])}/{plan['total_scenes']} {plan['dirty_scenes_gate1']} | "
            f"Gate2 dirty={len(plan['dirty_scenes_gate2'])}/{plan['total_scenes']} {plan['dirty_scenes_gate2']}"
        )
        sys.exit(0)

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
    if args.stage in ("export", "all"):
        # Non-blocking telemetry completeness notice (CLI only; never alters verify_gates() or exit code)
        _, ep_data = _load_episode(project_dir, args.episode)
        ep_scene_nums = sorted(
            {
                int(sc["scene"])
                for sc in ((ep_data or {}).get("scenes") or [])
                if isinstance(sc, dict) and sc.get("scene") is not None
            }
        )
        gen_log = project_dir / "episodes" / args.episode / "generation_log.jsonl"
        logged_nums: set[int] = set()
        if gen_log.exists():
            for raw in gen_log.read_text(encoding="utf-8-sig").splitlines():
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    rec = json.loads(raw)
                    if isinstance(rec, dict) and rec.get("scene") is not None:
                        logged_nums.add(int(rec["scene"]))
                except (json.JSONDecodeError, TypeError, ValueError):
                    pass
        missing_tel = [n for n in ep_scene_nums if n not in logged_nums]
        if missing_tel:
            preview = ", ".join(str(n) for n in missing_tel[:10])
            suffix = f" (+{len(missing_tel) - 10} more)" if len(missing_tel) > 10 else ""
            print(
                f"  [TELEMETRY WARN] generation_log.jsonl is missing {len(missing_tel)}/{len(ep_scene_nums)} "
                f"episode scene(s): [{preview}{suffix}] (non-blocking)"
            )
    if ok:
        print(f"ALL REQUIRED GATES VERIFIED ({', '.join(req)}).")
        sys.exit(0)
    print(f"[BLOCKED: {len(failures)} gate issue(s)]")
    for f in failures:
        print(f"  - {f}")
    sys.exit(1)


if __name__ == "__main__":
    main()
