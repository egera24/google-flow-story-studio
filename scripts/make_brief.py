"""
Google Flow Story Studio — Compact Per-Gate Context Brief Builder (`make_brief.py`)

Generates minimal, task-specific JSON brief packets under `episodes/<epXX>/_qa/` so
review subagents (Gate 0, Gate 1, Gate 2, Gate 3A) never reload the full 37 KB
`story_config.json`, 80 KB `episode.json`, or full `STORY_BIBLE.md` on every turn.

Usage:
    python make_brief.py <project_dir> ep02 --gate all --delta
    python make_brief.py <project_dir> ep02 --gate alignment --scenes 1,6,10
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gate_ledger import compute_delta_qc_plan  # noqa: E402
from qa_media import build_expected_facts_schema  # noqa: E402


def _load_json(path: Path) -> dict:
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _parse_scene_list(raw: str | None) -> list[int] | None:
    if not raw:
        return None
    out: list[int] = []
    for tok in raw.split(","):
        tok = tok.strip()
        if tok:
            out.append(int(tok))
    return sorted(set(out))


def _prev_episode_tail(project_dir: Path, ep_id: str, tail_count: int = 5) -> list[dict]:
    m = re.search(r"(\d+)$", ep_id)
    if not m:
        return []
    num = int(m.group(1))
    if num <= 1:
        return []
    prev_id = f"{ep_id[:m.start()]}{num - 1:0{len(m.group(1))}d}"
    prev_ep = _load_json(project_dir / "episodes" / prev_id / "episode.json")
    scenes = sorted(prev_ep.get("scenes", []) or [], key=lambda s: int(s.get("scene", 0)))
    return [
        {
            "scene": sc.get("scene"),
            "title": sc.get("title"),
            "speaker": sc.get("speaker"),
            "text": sc.get("text"),
            "cameraZone": (sc.get("visualSpec") or {}).get("cameraZone") or sc.get("cameraZone"),
        }
        for sc in scenes[-tail_count:]
    ]


def build_gate0_brief(project_dir: Path, ep_id: str) -> dict:
    cfg = _load_json(project_dir / "story_config.json")
    ep = _load_json(project_dir / "episodes" / ep_id / "episode.json")
    state = _load_json(project_dir / "story_state.json")

    chars = []
    for ch in (cfg.get("anchors") or {}).get("characters", []) or []:
        if isinstance(ch, dict):
            chars.append(
                {
                    "id": ch.get("id"),
                    "nonVerbal": ch.get("nonVerbal", False),
                    "voiceFingerprint": ch.get("voiceFingerprint"),
                }
            )

    scenes = []
    for sc in sorted(ep.get("scenes", []) or [], key=lambda s: int(s.get("scene", 0))):
        vs = sc.get("visualSpec") if isinstance(sc.get("visualSpec"), dict) else {}
        scenes.append(
            {
                "scene": sc.get("scene"),
                "title": sc.get("title"),
                "speaker": sc.get("speaker"),
                "speakerOffscreen": sc.get("speakerOffscreen", False),
                "text": sc.get("text"),
                "speechText": sc.get("speechText"),
                "cameraZone": vs.get("cameraZone") or sc.get("cameraZone"),
                "shotScale": vs.get("shotScale") or sc.get("shotScale"),
                "atomicAction": vs.get("atomicAction"),
            }
        )

    return {
        "schemaVersion": 1,
        "gate": "script_critic",
        "episode": ep_id,
        "title": ep.get("title"),
        "authoringMode": cfg.get("authoringMode", "ai"),
        "qualityControl": {
            "maxWordsPerScene": (cfg.get("qualityControl") or {}).get("maxWordsPerScene", 25),
            "minDialogueRatio": (cfg.get("qualityControl") or {}).get("minDialogueRatio", 0.4),
            "bannedSlopPhrases": (cfg.get("qualityControl") or {}).get("bannedSlopPhrases", []),
        },
        "characters": chars,
        "storyState": state,
        "previousEpisodeTail": _prev_episode_tail(project_dir, ep_id),
        "scenes": scenes,
    }


def build_gate1_brief(
    project_dir: Path,
    ep_id: str,
    target_scenes: list[int] | None = None,
    delta_plan: dict | None = None,
) -> dict:
    cfg = _load_json(project_dir / "story_config.json")
    ep = _load_json(project_dir / "episodes" / ep_id / "episode.json")
    ep_dir = project_dir / "episodes" / ep_id
    qa_dir = ep_dir / "_qa"

    schema_path = qa_dir / f"_expected_facts_schema_{ep_id}.json"
    schema = _load_json(schema_path) if schema_path.exists() else build_expected_facts_schema(project_dir, ep_id, cfg, ep)

    all_nums = sorted(int(sc["scene"]) for sc in (ep.get("scenes") or []) if "scene" in sc)
    if target_scenes is not None:
        audit_nums = sorted(set(target_scenes) & set(all_nums))
    elif delta_plan is not None:
        audit_nums = list(delta_plan.get("dirty_scenes_gate1") or [])
    else:
        audit_nums = all_nums
    audit_set = set(audit_nums)

    active_char_ids: set[str] = set()
    active_prop_ids: set[str] = set()
    active_zones: set[str] = set()
    scene_packets: list[dict] = []

    schema_by_scene = {int(s["scene"]): s for s in (schema.get("scenes") or []) if "scene" in s}

    for sc in sorted(ep.get("scenes", []) or [], key=lambda s: int(s.get("scene", 0))):
        num = int(sc.get("scene", 0))
        if num not in audit_set:
            continue
        vs = sc.get("visualSpec") if isinstance(sc.get("visualSpec"), dict) else {}
        zone = str(vs.get("cameraZone") or sc.get("cameraZone") or "").strip()
        if zone:
            active_zones.add(zone)
        for s in (vs.get("subjects") or []):
            if isinstance(s, dict) and s.get("id"):
                active_char_ids.add(str(s["id"]))
        for p in (vs.get("activeProps") or []):
            if isinstance(p, dict) and p.get("id"):
                active_prop_ids.add(str(p["id"]))
            elif isinstance(p, str):
                active_prop_ids.add(p)
        for a in (sc.get("anchors") or []):
            active_char_ids.add(str(a))
            active_prop_ids.add(str(a))
        for c in (sc.get("expectedContainerCast") or []):
            active_char_ids.add(str(c))

        sc_sch = schema_by_scene.get(num) or {}
        raw_checks = sc_sch.get("checks") or []
        check_ids = [c["id"] if isinstance(c, dict) else str(c) for c in raw_checks]
        scene_packets.append(
            {
                "scene": num,
                "image": sc.get("image", f"episodes/{ep_id}/images/scene_{num:02d}.jpg"),
                "cameraZone": zone or None,
                "statePlateId": vs.get("statePlateId") or sc.get("statePlateId"),
                "checks": check_ids,
                "checkContext": sc_sch.get("checkContext"),
            }
        )

    chars_subset = [
        {
            "id": ch.get("id"),
            "silhouetteLock": ch.get("silhouetteLock"),
            "scaleRuler": ch.get("scaleRuler"),
            "immutableTraits": ch.get("immutableTraits"),
            "forbiddenTraits": ch.get("forbiddenTraits"),
            "nonVerbal": ch.get("nonVerbal", False),
        }
        for ch in (cfg.get("anchors") or {}).get("characters", []) or []
        if isinstance(ch, dict) and str(ch.get("id")) in active_char_ids
    ]
    props_subset = [
        {
            "id": pr.get("id"),
            "continuityLock": pr.get("continuityLock"),
            "scaleRuler": pr.get("scaleRuler"),
            "immutableTraits": pr.get("immutableTraits"),
            "forbiddenTraits": pr.get("forbiddenTraits"),
        }
        for pr in (cfg.get("anchors") or {}).get("props", []) or []
        if isinstance(pr, dict) and str(pr.get("id")) in active_prop_ids
    ]

    # Collect existing QA visual sheets
    sheets = {
        "anchorsCast": str((qa_dir / "_anchors_cast.jpg").relative_to(project_dir).as_posix()) if (qa_dir / "_anchors_cast.jpg").exists() else None,
        "anchorsSets": str((qa_dir / "_anchors_sets.jpg").relative_to(project_dir).as_posix()) if (qa_dir / "_anchors_sets.jpg").exists() else None,
        "contactSheets": [str(p.relative_to(project_dir).as_posix()) for p in sorted(qa_dir.glob(f"_contact_sheet_{ep_id}*.jpg"))],
        "detailCrops": [str(p.relative_to(project_dir).as_posix()) for p in sorted(qa_dir.glob(f"_detail_crops_{ep_id}*.jpg"))],
        "scaleCheck": str((qa_dir / f"_scale_check_{ep_id}.jpg").relative_to(project_dir).as_posix()) if (qa_dir / f"_scale_check_{ep_id}.jpg").exists() else None,
    }

    # Filter checkCatalog down to only checks referenced by audit scenes
    used_check_ids = {cid for sp in scene_packets for cid in sp["checks"]}
    full_catalog = schema.get("checkCatalog") if isinstance(schema.get("checkCatalog"), dict) else {}
    slim_catalog = {k: v for k, v in full_catalog.items() if k in used_check_ids}

    return {
        "schemaVersion": 1,
        "gate": "continuity",
        "episode": ep_id,
        "anchorAuditCached": bool((delta_plan or {}).get("anchor_audit_cached", False)),
        "auditedScenes": audit_nums,
        "totalEpisodeScenes": len(all_nums),
        "outputDeltaPath": f"episodes/{ep_id}/_qa/visual_facts_delta.json",
        "sheets": sheets,
        "physicsRules": cfg.get("physicsRules") or [],
        "activeCharacters": chars_subset,
        "activeProps": props_subset,
        "checkCatalog": slim_catalog,
        "scenes": scene_packets,
    }


def build_gate2_brief(
    project_dir: Path,
    ep_id: str,
    target_scenes: list[int] | None = None,
    delta_plan: dict | None = None,
) -> dict:
    ep = _load_json(project_dir / "episodes" / ep_id / "episode.json")
    all_nums = sorted(int(sc["scene"]) for sc in (ep.get("scenes") or []) if "scene" in sc)
    if target_scenes is not None:
        audit_nums = sorted(set(target_scenes) & set(all_nums))
    elif delta_plan is not None:
        audit_nums = list(delta_plan.get("dirty_scenes_gate2") or [])
    else:
        audit_nums = all_nums
    audit_set = set(audit_nums)

    scenes = []
    for sc in sorted(ep.get("scenes", []) or [], key=lambda s: int(s.get("scene", 0))):
        num = int(sc.get("scene", 0))
        if num not in audit_set:
            continue
        vs = sc.get("visualSpec") if isinstance(sc.get("visualSpec"), dict) else {}
        scenes.append(
            {
                "scene": num,
                "title": sc.get("title"),
                "speaker": sc.get("speaker"),
                "speakerOffscreen": sc.get("speakerOffscreen", False),
                "text": sc.get("text"),
                "cameraZone": vs.get("cameraZone") or sc.get("cameraZone"),
                "shotScale": vs.get("shotScale") or sc.get("shotScale"),
                "lightingMood": vs.get("lightingMood") or sc.get("lightingMood"),
                "image": sc.get("image", f"episodes/{ep_id}/images/scene_{num:02d}.jpg"),
            }
        )

    return {
        "schemaVersion": 1,
        "gate": "alignment",
        "episode": ep_id,
        "episodeTitle": ep.get("title"),
        "auditedScenes": audit_nums,
        "totalEpisodeScenes": len(all_nums),
        "outputDeltaPath": f"episodes/{ep_id}/_qa/alignment_facts_delta.json",
        "scenes": scenes,
    }


def build_gate3a_brief(project_dir: Path, ep_id: str) -> dict:
    ep_dir = project_dir / "episodes" / ep_id
    qa_dir = ep_dir / "_qa"
    pmap = _load_json(qa_dir / "_qa_preview_map.json")
    metrics = _load_json(ep_dir / "qa_metrics.json")
    preview_mp3 = qa_dir / "_qa_preview.mp3"
    return {
        "schemaVersion": 1,
        "gate": "audio_review",
        "episode": ep_id,
        "previewAudioPath": str(preview_mp3.relative_to(project_dir).as_posix()) if preview_mp3.exists() else None,
        "totalDurationSec": pmap.get("total_duration_sec"),
        "previewMap": pmap.get("scenes") or pmap.get("entries") or pmap,
        "deterministicFlags": metrics.get("audio") or metrics,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Build compact per-gate JSON briefs for Google Flow Story Studio")
    parser.add_argument("project_dir", help="Project directory containing story_config.json")
    parser.add_argument("episode", help="Episode ID, e.g. ep02")
    parser.add_argument("--gate", choices=["script", "continuity", "alignment", "audio", "all"], default="all")
    parser.add_argument("--scenes", default=None, help="Optional comma-separated scene numbers override (e.g. 1,6,10)")
    parser.add_argument("--delta", action="store_true", help="Use gate_ledger.compute_delta_qc_plan() for dirty scenes")
    args = parser.parse_args()

    project_dir = Path(args.project_dir).resolve()
    qa_dir = project_dir / "episodes" / args.episode / "_qa"
    qa_dir.mkdir(parents=True, exist_ok=True)

    target_scenes = _parse_scene_list(args.scenes)
    delta_plan = compute_delta_qc_plan(project_dir, args.episode) if args.delta else None

    gates = ["script", "continuity", "alignment", "audio"] if args.gate == "all" else [args.gate]
    written: list[str] = []

    for g in gates:
        if g == "script":
            doc = build_gate0_brief(project_dir, args.episode)
            out_p = qa_dir / f"_brief_gate0_{args.episode}.json"
        elif g == "continuity":
            doc = build_gate1_brief(project_dir, args.episode, target_scenes=target_scenes, delta_plan=delta_plan)
            out_p = qa_dir / f"_brief_gate1_{args.episode}.json"
        elif g == "alignment":
            doc = build_gate2_brief(project_dir, args.episode, target_scenes=target_scenes, delta_plan=delta_plan)
            out_p = qa_dir / f"_brief_gate2_{args.episode}.json"
        else:
            doc = build_gate3a_brief(project_dir, args.episode)
            out_p = qa_dir / f"_brief_gate3a_{args.episode}.json"

        raw = json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
        out_p.write_text(raw, encoding="utf-8")
        written.append(f"{out_p.name} ({len(raw):,} B)")

    print(f"[BRIEF] {args.episode}: " + " | ".join(written))


if __name__ == "__main__":
    main()
