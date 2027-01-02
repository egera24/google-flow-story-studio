"""
Google Flow Story Studio — Deterministic Positive Prompt & Attachment Manifest Compiler (v6)
Compiles structured `episode.json -> scenes[*].visualSpec` + `story_config.json` into:
  1. Concise, positive-only `scene.prompt` (target 60–110 words, zero ALL-CAPS headers,
     zero "no X / zero Y / without X" negation lists) with explicit Reference Role Map,
     physical scaleRuler, 1 atomicAction, and surfaceContact grounding.
  2. Minimal `scene.attachmentManifest` (1 plate or state_plate + <= 3 active isolated
     character/prop anchors = max 4 total), automatically excluding props in `bakedProps`.
  3. Synced `scene.anchors` and `scene.promptCompiledHash`.

Usage:
    python compile_prompts.py <project_dir> ep01
    python compile_prompts.py <project_dir> ep01 --check
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

SHOT_SCALE_PHRASES: dict[str, str] = {
    "wide": "Wide shot",
    "medium_wide": "Medium-wide shot",
    "medium": "Medium shot",
    "medium_close": "Medium close-up",
    "close_up": "Close-up",
    "insert": "Tight insert shot",
}

CAMERA_ANGLE_PHRASES: dict[str, str] = {
    "eye_level": "at eye level",
    "three_quarter": "from a three-quarter angle",
    "low_angle": "from a low upward angle",
    "high_angle": "from a high downward angle",
    "ots": "over the shoulder",
}

MAX_TOTAL_ATTACHMENTS = 4


def _clean_sentence(text: str) -> str:
    s = re.sub(r"\s+", " ", str(text or "").strip())
    return s.rstrip(". ")


def _find_anchor(cfg: dict, group: str, anchor_id: str) -> dict | None:
    for item in (cfg.get("anchors") or {}).get(group, []) or []:
        if isinstance(item, dict) and str(item.get("id", "")).strip() == anchor_id:
            return item
    return None


def _find_state_plate(ep: dict | None, state_plate_id: str) -> dict | None:
    if not isinstance(ep, dict) or not state_plate_id:
        return None
    sp = ep.get("statePlates")
    if isinstance(sp, dict):
        val = sp.get(state_plate_id)
        if isinstance(val, dict):
            out = dict(val)
            out.setdefault("id", state_plate_id)
            return out
    elif isinstance(sp, list):
        for item in sp:
            if isinstance(item, dict) and str(item.get("id", "")).strip() == state_plate_id:
                return dict(item)
    return None


def resolve_zone_info(
    cfg: dict,
    zone_id: str | None,
    ep: dict | None = None,
    state_plate_id: str | None = None,
) -> dict | None:
    """
    Resolves a scene's cameraZone / statePlateId into a normalized dict supporting:
      - episode.json -> statePlates (intra-episode persistent cast plates)
      - v6 unified setMaps.<setId>.cameraZones.<zoneId> object
      - legacy string cameraZones.<zoneId> + masterPlates.<zoneId>
    Returns None if the zone/statePlate cannot be found.
    """
    sp_obj = _find_state_plate(ep, state_plate_id or "") if state_plate_id else None
    effective_zone = (zone_id or (sp_obj.get("cameraZone") if sp_obj else None) or "").strip()

    base: dict | None = None
    for set_id, set_cfg in (cfg.get("setMaps") or {}).items():
        if not isinstance(set_cfg, dict):
            continue
        cz_map = set_cfg.get("cameraZones") or {}
        mp_map = set_cfg.get("masterPlates") or {}
        fp_poses = (set_cfg.get("floorplan") or {}).get("cameraPoses") or {}

        if effective_zone and (effective_zone in cz_map or effective_zone in mp_map):
            raw_z = cz_map.get(effective_zone)
            if isinstance(raw_z, dict):
                local_img = str(raw_z.get("localImage") or mp_map.get(effective_zone) or "").strip()
                flow_name = str(raw_z.get("flowName") or effective_zone).strip()
                base = {
                    "zoneId": effective_zone,
                    "setId": set_id,
                    "flowName": flow_name,
                    "localImage": local_img,
                    "lightingMood": str(raw_z.get("lightingMood") or "").strip(),
                    "defaultShotScale": str(raw_z.get("defaultShotScale") or "").strip(),
                    "bakedProps": [str(x) for x in (raw_z.get("bakedProps") or [])],
                    "bakedCast": [str(x) for x in (raw_z.get("bakedCast") or [])],
                    "bakedOccupants": [str(x) for x in (raw_z.get("bakedOccupants") or [])],
                    "inspectionRois": list(raw_z.get("inspectionRois") or []),
                    "visibleWalls": list(raw_z.get("visibleWalls") or []),
                    "occludedWalls": list(raw_z.get("occludedWalls") or []),
                    "isStatePlate": False,
                }
            else:
                # Legacy string cameraZones[z] -> flowName + masterPlates[z] -> localImage
                flow_name = str(raw_z or effective_zone).strip()
                local_img = str(mp_map.get(effective_zone) or "").strip()
                pose_cfg = fp_poses.get(effective_zone) if isinstance(fp_poses, dict) else None
                base = {
                    "zoneId": effective_zone,
                    "setId": set_id,
                    "flowName": flow_name,
                    "localImage": local_img,
                    "lightingMood": "",
                    "defaultShotScale": "",
                    "bakedProps": [],
                    "bakedCast": [],
                    "bakedOccupants": [],
                    "inspectionRois": list(set_cfg.get("detailCropRegions") or []),
                    "visibleWalls": list((pose_cfg or {}).get("visible_walls") or []),
                    "occludedWalls": list((pose_cfg or {}).get("occluded_walls") or []),
                    "isStatePlate": False,
                }
            break

    if sp_obj is not None:
        merged = dict(base) if base is not None else {
            "zoneId": effective_zone or str(sp_obj.get("id", "")),
            "setId": "",
            "flowName": "",
            "localImage": "",
            "lightingMood": "",
            "defaultShotScale": "",
            "bakedProps": [],
            "bakedCast": [],
            "bakedOccupants": [],
            "inspectionRois": [],
            "visibleWalls": [],
            "occludedWalls": [],
        }
        merged["statePlateId"] = str(sp_obj.get("id", state_plate_id))
        merged["flowName"] = str(sp_obj.get("flowName") or merged["flowName"] or merged["statePlateId"]).strip()
        merged["localImage"] = str(sp_obj.get("localImage") or merged["localImage"]).strip()
        if sp_obj.get("lightingMood"):
            merged["lightingMood"] = str(sp_obj["lightingMood"]).strip()
        if sp_obj.get("defaultShotScale"):
            merged["defaultShotScale"] = str(sp_obj["defaultShotScale"]).strip()
        if sp_obj.get("bakedProps") is not None:
            merged["bakedProps"] = sorted(set(merged.get("bakedProps", [])) | {str(x) for x in sp_obj["bakedProps"]})
        if sp_obj.get("bakedCast") is not None:
            merged["bakedCast"] = [str(x) for x in sp_obj["bakedCast"]]
        if sp_obj.get("bakedOccupants") is not None:
            merged["bakedOccupants"] = [str(x) for x in sp_obj["bakedOccupants"]]
        if sp_obj.get("inspectionRois"):
            merged["inspectionRois"] = list(sp_obj["inspectionRois"])
        merged["isStatePlate"] = True
        return merged

    return base


def compute_compiled_hash(prompt: str, manifest: list[dict]) -> str:
    payload = json.dumps(
        {"prompt": prompt, "attachmentManifest": manifest},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def compile_scene(cfg: dict, ep: dict, sc: dict) -> tuple[str, list[dict], list[str]]:
    """
    Deterministically compiles a scene containing `visualSpec` into:
      (prompt_text, attachment_manifest, synced_anchor_ids)
    """
    vs = sc.get("visualSpec")
    if not isinstance(vs, dict):
        raise ValueError(f"Scene {sc.get('scene')}: missing 'visualSpec' object")

    zone_id = str(vs.get("cameraZone") or sc.get("cameraZone") or "").strip()
    state_plate_id = str(vs.get("statePlateId") or sc.get("statePlateId") or "").strip() or None
    zone_info = resolve_zone_info(cfg, zone_id, ep=ep, state_plate_id=state_plate_id)
    if zone_info is None:
        raise ValueError(
            f"Scene {sc.get('scene')}: cameraZone='{zone_id}' / statePlateId='{state_plate_id}' could not be resolved"
        )

    res_policy = (cfg.get("flowSettings") or {}).get("resolutionPolicy") or {}
    route = str(vs.get("route") or "direct").strip().lower()
    target_res = (
        str(res_policy.get("wideCropSources", "2k"))
        if route == "wide_2k_crop"
        else str(res_policy.get("standardScenes", "1k"))
    )

    baked_props = {str(p) for p in (zone_info.get("bakedProps") or [])}
    baked_cast = {str(c) for c in (zone_info.get("bakedCast") or [])}

    # 1. Build attachmentManifest: 1 plate/state_plate + up to 3 isolated entities (max 4 total)
    manifest: list[dict] = [
        {
            "role": "state_plate" if zone_info.get("isStatePlate") else "plate",
            "id": zone_info.get("statePlateId") if zone_info.get("isStatePlate") else zone_info["zoneId"],
            "flowName": zone_info["flowName"],
            "localImage": zone_info.get("localImage", ""),
            "targetResolution": target_res,
        }
    ]
    attached_ids: set[str] = set()
    synced_anchors: list[str] = []

    # Map location anchor ID if one matches the plate's flowName or localImage
    for loc in (cfg.get("anchors") or {}).get("locations", []) or []:
        if not isinstance(loc, dict):
            continue
        if (
            loc.get("flowName") == zone_info["flowName"]
            or (zone_info.get("localImage") and loc.get("localImage") == zone_info["localImage"])
        ):
            synced_anchors.append(str(loc["id"]))
            break

    subjects = vs.get("subjects") or []
    active_props = vs.get("activeProps") or []

    # Attach active character references first (skipping static bakedCast unless activeChange/explicitly foreground)
    for subj in subjects:
        if not isinstance(subj, dict):
            continue
        cid = str(subj.get("id", "")).strip()
        if not cid or cid in attached_ids:
            continue
        if cid in baked_cast and subj.get("activeChange") is False:
            continue
        ch = _find_anchor(cfg, "characters", cid)
        if ch and len(manifest) < MAX_TOTAL_ATTACHMENTS:
            manifest.append(
                {
                    "role": "character_identity",
                    "id": cid,
                    "flowName": str(ch.get("flowName") or cid),
                    "localImage": str(ch.get("localImage") or ""),
                }
            )
            attached_ids.add(cid)
            synced_anchors.append(cid)

    # Attach non-baked active props up to cap
    for prop in active_props:
        if not isinstance(prop, dict):
            continue
        pid = str(prop.get("id", "")).strip()
        if not pid or pid in attached_ids or pid in baked_props:
            continue
        pr = _find_anchor(cfg, "props", pid)
        if pr and len(manifest) < MAX_TOTAL_ATTACHMENTS:
            manifest.append(
                {
                    "role": "prop_identity",
                    "id": pid,
                    "flowName": str(pr.get("flowName") or pid),
                    "localImage": str(pr.get("localImage") or ""),
                }
            )
            attached_ids.add(pid)
            synced_anchors.append(pid)

    # 2. Build concise positive-only prompt (target 60–110 words)
    parts: list[str] = []
    prefix = _clean_sentence((cfg.get("visualStyle") or {}).get("promptPrefix", ""))
    if prefix:
        parts.append(f"{prefix}.")

    shot_scale_key = str(vs.get("shotScale") or zone_info.get("defaultShotScale") or "medium").strip().lower()
    cam_angle_key = str(vs.get("cameraAngle") or "eye_level").strip().lower()
    shot_phrase = SHOT_SCALE_PHRASES.get(shot_scale_key, shot_scale_key.replace("_", " ").capitalize())
    angle_phrase = CAMERA_ANGLE_PHRASES.get(cam_angle_key, cam_angle_key.replace("_", " "))

    # Describe subjects concisely (alias + positiveSurfacePhrase + scaleRuler + pose/expression/gaze)
    subj_clauses: list[str] = []
    for subj in subjects:
        if not isinstance(subj, dict):
            continue
        cid = str(subj.get("id", "")).strip()
        ch = _find_anchor(cfg, "characters", cid) or {}
        framing = str(subj.get("framing") or "").strip().lower()
        is_hand_only = framing in ("hand_only", "forearm_only") or bool(subj.get("omitBodyDescriptors"))
        alias = _clean_sentence(ch.get("promptAlias") or cid)
        if is_hand_only:
            # Strip parenthetical outfit/glasses cues so Flow doesn't hallucinate a full head/torso
            alias = _clean_sentence(re.sub(r"\([^)]*\)", "", alias)) or cid
        details: list[str] = []
        if "surfaceOverride" in subj:
            pos_surf = _clean_sentence(subj.get("surfaceOverride") or "")
        elif is_hand_only:
            pos_surf = ""
        else:
            pos_surf = _clean_sentence(ch.get("positiveSurfacePhrase") or "")
        if pos_surf:
            details.append(pos_surf)
        ruler = "" if is_hand_only else _clean_sentence(subj.get("scaleRulerOverride") or ch.get("scaleRuler") or "")
        if ruler and (len(subjects) > 1 or active_props or shot_scale_key in ("wide", "medium_wide", "medium")):
            details.append(ruler)
        if subj.get("screenSide"):
            ss = _clean_sentence(subj["screenSide"])
            if re.match(r"^(?:in|inside|on|at|above|below|beside|behind|near|outside|front)\b", ss, re.IGNORECASE):
                details.append(ss)
            else:
                details.append(f"on the {ss}")
            if "inside" in ss.lower() and "strictly inside" not in str(subj.get("pose") or "").lower() and "pointing" in str(subj.get("pose") or "").lower():
                details.append("limbs strictly inside glass")
        if subj.get("pose"):
            details.append(_clean_sentence(subj["pose"]))
        if subj.get("expression"):
            details.append(f"with {_clean_sentence(subj['expression'])}")
        if subj.get("gaze"):
            details.append(f"looking {_clean_sentence(subj['gaze'])}")
        clause = f"{alias} ({', '.join(details)})" if details else alias
        subj_clauses.append(clause)

    prop_clauses: list[str] = []
    for prop in active_props:
        if not isinstance(prop, dict):
            continue
        pid = str(prop.get("id", "")).strip()
        pr = _find_anchor(cfg, "props", pid) or {}
        label = _clean_sentence(pr.get("promptAlias") or pid.replace("_", " "))
        pdet: list[str] = []
        if prop.get("state"):
            pdet.append(_clean_sentence(prop["state"]))
        if prop.get("interaction"):
            pdet.append(_clean_sentence(prop["interaction"]))
        prop_clauses.append(f"{label} ({', '.join(pdet)})" if pdet else label)

    action = _clean_sentence(vs.get("atomicAction") or "")
    lead = f"{shot_phrase} {angle_phrase}"
    if subj_clauses:
        lead += " showing " + "; ".join(subj_clauses)
    if prop_clauses:
        lead += " with " + "; ".join(prop_clauses)
    if action:
        lead += f": {action}"
    parts.append(f"{lead}.")

    contact = _clean_sentence(vs.get("surfaceContact") or "")
    if contact:
        if "shadow" not in contact.lower():
            contact += " with soft grounded contact shadows"
        parts.append(f"{contact}.")

    # Auto-preserve mandatory baked container/zone occupants + persistent container cast declared on the plate
    baked_occupants = [_clean_sentence(x) for x in (zone_info.get("bakedOccupants") or []) if _clean_sentence(x)]
    if baked_occupants:
        existing_low = " ".join(parts).lower()
        missing_occ = [occ for occ in baked_occupants if occ.lower() not in existing_low]
        if missing_occ:
            parts.append(f"Preserve {'; '.join(missing_occ)} in the background.")

    exp_cast = sc.get("expectedContainerCast") if "expectedContainerCast" in sc else zone_info.get("expectedContainerCast")
    if isinstance(exp_cast, list) and exp_cast:
        subj_id_set = {str(s.get("id", "")).strip() for s in subjects if isinstance(s, dict)}
        bg_cast = [str(cid).strip() for cid in exp_cast if str(cid).strip() and str(cid).strip() not in subj_id_set]
        if bg_cast:
            bg_names = [_clean_sentence((_find_anchor(cfg, "characters", c) or {}).get("promptAlias") or c) for c in bg_cast]
            parts.append(f"Keep {', '.join(bg_names)} visibly inside their container in the background.")

    # Explicit Reference Role Map (concise, never re-lists plate furniture inventory)
    mood_key = str(vs.get("lightingMood") or zone_info.get("lightingMood") or sc.get("mood") or "").strip()
    pal = ((cfg.get("colorPalettes") or {}).get(mood_key) or {}) if mood_key else {}
    mood_phrase = _clean_sentence(mood_key.replace("_", " ") or pal.get("description") or "matching")
    plate_name = zone_info["flowName"]
    parts.append(
        f"Match background architecture and {mood_phrase} palette from {plate_name}; "
        f"use attached character/prop refs strictly for identity and design, not relative scale."
    )

    prompt = re.sub(r"\s+", " ", " ".join(parts)).strip()
    return prompt, manifest, synced_anchors


def _infer_generation_route(cfg: dict, sc: dict, manifest: list[dict]) -> tuple[str, str]:
    """
    Determines the optimal generation route ('single', 'wide_2k_crop', 'two_stage_composite')
    and resolution ('1k' or '2k') to prevent upstream IP-block retries.
    """
    vs = sc.get("visualSpec") if isinstance(sc.get("visualSpec"), dict) else {}
    explicit_route = str(vs.get("route") or sc.get("route") or "").strip().lower()
    res_pol = (cfg.get("flowSettings") or {}).get("resolutionPolicy") or {}
    std_res = str(res_pol.get("standardScenes") or (cfg.get("flowSettings") or {}).get("resolution") or "1k").lower()
    wide_res = str(res_pol.get("wideCropSources") or "2k").lower()

    if explicit_route in ("wide_2k_crop", "crop_2k"):
        return "wide_2k_crop", wide_res
    if explicit_route in ("two_stage_composite", "two_stage"):
        return "two_stage_composite", std_res

    ip_risk_ids: set[str] = {str(x) for x in ((cfg.get("flowSettings") or {}).get("ipRiskCharacters") or [])}
    for ch in (cfg.get("anchors") or {}).get("characters", []) or []:
        if isinstance(ch, dict) and ch.get("ipSensitive") is True and ch.get("id"):
            ip_risk_ids.add(str(ch["id"]))

    if ip_risk_ids:
        char_refs = [m.get("id") for m in manifest if m.get("role") in ("character", "character_identity") and m.get("id")]
        risk_present = [c for c in char_refs if c in ip_risk_ids]
        non_risk_present = [c for c in char_refs if c not in ip_risk_ids]
        shot_scale = str(vs.get("shotScale") or "").lower()
        if risk_present and non_risk_present:
            return "two_stage_composite", std_res
        if risk_present and shot_scale in ("close_up", "insert"):
            return "wide_2k_crop", wide_res

    return (explicit_route or "single"), std_res


def compile_episode(project_dir: Path, ep_id: str, write: bool = True) -> dict:
    cfg_path = project_dir / "story_config.json"
    ep_path = project_dir / "episodes" / ep_id / "episode.json"
    if not cfg_path.exists():
        raise FileNotFoundError(f"Missing {cfg_path}")
    if not ep_path.exists():
        raise FileNotFoundError(f"Missing {ep_path}")

    cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    ep = json.loads(ep_path.read_text(encoding="utf-8-sig"))

    compiled_count = 0
    changed_scenes: list[int] = []
    word_counts: dict[int, int] = {}
    gen_manifest_items: list[dict] = []

    for sc in sorted(ep.get("scenes", []), key=lambda s: int(s.get("scene", 0))):
        num = int(sc.get("scene", 0))
        if isinstance(sc.get("visualSpec"), dict):
            prompt, manifest, anchors = compile_scene(cfg, ep, sc)
            c_hash = compute_compiled_hash(prompt, manifest)
            wc = len(re.findall(r"\b\w+(?:'\w+)?\b", prompt))
            word_counts[num] = wc
            compiled_count += 1

            if (
                sc.get("prompt") != prompt
                or sc.get("attachmentManifest") != manifest
                or sc.get("promptCompiledHash") != c_hash
            ):
                changed_scenes.append(num)
                if write:
                    sc["prompt"] = prompt
                    sc["attachmentManifest"] = manifest
                    if anchors:
                        sc["anchors"] = anchors
                    sc["promptCompiledHash"] = c_hash
                    if sc["visualSpec"].get("cameraZone") and not sc.get("cameraZone"):
                        sc["cameraZone"] = sc["visualSpec"]["cameraZone"]
        else:
            prompt = str(sc.get("prompt") or "")
            manifest = sc.get("attachmentManifest") if isinstance(sc.get("attachmentManifest"), list) else []
            c_hash = str(sc.get("promptCompiledHash") or compute_compiled_hash(prompt, manifest))

        route, res = _infer_generation_route(cfg, sc, manifest)
        gen_manifest_items.append(
            {
                "scene": num,
                "outputPath": sc.get("image", f"episodes/{ep_id}/images/scene_{num:02d}.jpg"),
                "route": route,
                "resolution": res,
                "prompt": prompt,
                "attachmentManifest": manifest,
                "promptCompiledHash": c_hash,
            }
        )

    if write and changed_scenes:
        tmp = ep_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(ep, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(ep_path)

    if write:
        ws = cfg.get("flowWorkspace") or {}
        prod_url = str(((ws.get("productionProject") or {}).get("url")) or cfg.get("flowProjectUrl") or "").strip()
        man_path = project_dir / "episodes" / ep_id / "_qa" / "generation_manifest.json"
        man_path.parent.mkdir(parents=True, exist_ok=True)
        man_doc = {
            "schemaVersion": 1,
            "episode": ep_id,
            "productionProjectUrl": prod_url,
            "flowSettings": {
                "mode": (cfg.get("flowSettings") or {}).get("mode", "image_only"),
                "aspectRatio": (cfg.get("flowSettings") or {}).get("aspectRatio", "16:9"),
                "model": (cfg.get("flowSettings") or {}).get("model", "Nano Banana 3"),
                "outputs": (cfg.get("flowSettings") or {}).get("outputs", 1),
            },
            "scenes": gen_manifest_items,
        }
        man_path.write_text(json.dumps(man_doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    return {
        "episode": ep_id,
        "compiled_count": compiled_count,
        "changed_scenes": changed_scenes,
        "word_counts": word_counts,
        "manifest_count": len(gen_manifest_items),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Compile visualSpec scenes into positive v6 prompts and attachmentManifests")
    parser.add_argument("project_dir", help="Project directory containing story_config.json")
    parser.add_argument("episode", help="Episode ID, e.g. ep01")
    parser.add_argument("--check", action="store_true", help="Check if prompts are up to date without modifying episode.json")
    args = parser.parse_args()

    try:
        res = compile_episode(Path(args.project_dir).resolve(), args.episode, write=not args.check)
    except Exception as exc:
        print(f"[COMPILE-ERROR] {exc}", file=sys.stderr)
        sys.exit(1)

    if args.check:
        if res["changed_scenes"]:
            print(f"[COMPILE-DRIFT] Out-of-date compiled scenes: {res['changed_scenes']}")
            sys.exit(1)
        print(f"[COMPILE-OK] All {res['compiled_count']} visualSpec scene(s) are up to date.")
        sys.exit(0)

    wcs = list(res["word_counts"].values())
    avg_w = (sum(wcs) / len(wcs)) if wcs else 0.0
    print(
        f"[COMPILE-OK] Compiled {res['compiled_count']} scene(s) "
        f"({len(res['changed_scenes'])} updated, avg {avg_w:.1f} words/prompt)."
    )


if __name__ == "__main__":
    main()
