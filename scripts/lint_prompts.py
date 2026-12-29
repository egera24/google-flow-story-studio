"""
Google Flow Story Studio — Zero-Cost Pre-Flight Prompt & TTS Linter
Checks an episode's episode.json against story_config.json BEFORE opening Google Flow
or running TTS, catching:
  1. TTS pronunciation traps (stretched repeated letters, ALL-CAPS words, non-dictionary
     interjections, chained em-dashes)
  2. Forbidden IP keywords in prompts (from story_config.json visualStyle.forbiddenKeywords)
  3. Solo-closeup IP-risk words (e.g. screaming/panicking/trapped) and ALL-CAPS shouting in prompts
  4. Missing required anchor attachments when a scene prompt references a locked character/prop

Usage:
    python lint_prompts.py <project_dir> <ep01>
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from flow_workspace import validate_workspace
from gate_ledger import record_gate

TTS_BAD_PATTERNS = [
    (re.compile(r"([A-Za-z])\1{2,}"), "stretched repeated letters (e.g. Banzaiii, Shhh, Mmm)"),
    (re.compile(r"\b[A-Z]{2,}\b"), "ALL-CAPS word (can trigger acronym spelling or weird TTS stress)"),
    (re.compile(r"\b(Psst|Gah|Ngh|Bzz|Hmph|Ughh)\b", re.IGNORECASE), "non-dictionary interjection"),
    (re.compile(r"\w+—\w+—\w+"), "chained em-dashes interrupting speech cadence"),
]

# Common valid abbreviations allowed in narration text
TTS_CAPS_ALLOWLIST = {"TV", "OK", "AI", "US", "UK", "AM", "PM", "ID", "II", "III", "IV"}

DEFAULT_SLOP_PHRASES = [
    "a weight settled",
    "something shifted",
    "testament to",
    "little did",
    "tapestry",
    "sent shivers down",
    "a lump formed in",
    "in that moment",
    "unbeknownst to",
    "couldn't shake the feeling",
]


VALID_CAMERAS = {"zoom-in", "zoom-out", "pan-left", "pan-right", "static", "shake"}
VALID_VOICE_CLONE_EXTS = {".wav", ".mp3", ".flac"}
TAPE_SPEED_MIN = 0.85
TAPE_SPEED_MAX = 1.08
EMOTION_TAG_RE = re.compile(r"<(?:gasp|sigh|chuckle|laugh|groan|sniffle|cough|yawn)>", re.IGNORECASE)
ANY_ANGLE_TAG_RE = re.compile(r"<([A-Za-z][A-Za-z0-9 _-]{1,24})>")
ELLIPSIS_RE = re.compile(r"\.\.\.|…")


def lint_episode(
    project_dir: Path,
    ep_id: str,
    authoring_mode: str | None = None,
) -> tuple[list[str], list[str]]:
    cfg_path = project_dir / "story_config.json"
    ep_path = project_dir / "episodes" / ep_id / "episode.json"

    if not cfg_path.exists():
        print(f"[ERROR] Missing {cfg_path}")
        sys.exit(2)
    if not ep_path.exists():
        print(f"[ERROR] Missing {ep_path}")
        sys.exit(2)

    cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    ep = json.loads(ep_path.read_text(encoding="utf-8-sig"))

    errors: list[str] = []
    warnings: list[str] = []

    ws_errors, ws_warnings = validate_workspace(cfg, ep_id=ep_id)
    errors.extend(ws_errors)
    warnings.extend(ws_warnings)

    mode = (authoring_mode or cfg.get("authoringMode") or "ai").strip().lower()
    is_user_written = mode in ("user_written", "user-written", "user")

    if "number" not in ep:
        errors.append("Episode [SCHEMA]: missing required top-level 'number' field")
    if not str(ep.get("title", "")).strip():
        errors.append("Episode [SCHEMA]: missing required top-level 'title' field")

    vstyle = cfg.get("visualStyle", {})
    forbidden = [k.lower() for k in vstyle.get("forbiddenKeywords", []) if k]
    risk_words = [k.lower() for k in vstyle.get("soloCloseupRiskWords", []) if k]

    qc_cfg = cfg.get("qualityControl", {})
    slop_phrases = [
        p.lower() for p in qc_cfg.get("bannedSlopPhrases", DEFAULT_SLOP_PHRASES) if p
    ]
    max_words_per_scene = int(qc_cfg.get("maxWordsPerScene", 25))
    min_dialogue_ratio = float(qc_cfg.get("minDialogueRatio", 0.40))
    has_multi_cast = len(cfg.get("anchors", {}).get("characters", [])) >= 2

    # Audio cast & non-verbal character validation (Orpheus 3B + Chatterbox-Turbo)
    audio_cfg = cfg.get("audio", {})
    audio_engine = str(audio_cfg.get("engine", "orpheus")).strip().lower()
    active_cast_dict = audio_cfg.get("orpheusCast", {})
    active_cast = {k.lower() for k in active_cast_dict.keys()}

    # Anti-robotic voice-shaping guardrails on active TTS cast
    for spk_name, prof in active_cast_dict.items():
        if not isinstance(prof, dict):
            continue
        pitch_raw = prof.get("pitchSemitones")
        if pitch_raw is not None:
            try:
                pitch_st = float(pitch_raw)
            except (TypeError, ValueError):
                pitch_st = 1.0
            if abs(pitch_st) > 1e-3:
                errors.append(
                    f"Config [AUDIO-CAST]: speaker '{spk_name}' sets deprecated pitchSemitones={pitch_raw} "
                    "(rubberband causes metallic phase-vocoder artifacts; use analog tapeSpeed 0.85..1.08 or voiceCloneRef instead)"
                )

        has_non_default_tape = False
        if prof.get("tapeSpeed") is not None:
            try:
                tape_speed = float(prof.get("tapeSpeed"))
            except (TypeError, ValueError):
                errors.append(
                    f"Config [AUDIO-CAST]: speaker '{spk_name}' has invalid tapeSpeed={prof.get('tapeSpeed')!r} "
                    f"(must be a float in {TAPE_SPEED_MIN}..{TAPE_SPEED_MAX})"
                )
            else:
                if not (TAPE_SPEED_MIN <= tape_speed <= TAPE_SPEED_MAX):
                    errors.append(
                        f"Config [AUDIO-CAST]: speaker '{spk_name}' sets tapeSpeed={tape_speed} outside "
                        f"allowed range {TAPE_SPEED_MIN}..{TAPE_SPEED_MAX}"
                    )
                if abs(tape_speed - 1.0) > 1e-3:
                    has_non_default_tape = True

        clone_ref_raw = str(prof.get("voiceCloneRef", "") or "").strip()
        if clone_ref_raw:
            if has_non_default_tape:
                errors.append(
                    f"Config [AUDIO-CAST]: speaker '{spk_name}' sets both tapeSpeed and voiceCloneRef "
                    "(mutually exclusive — choose either analog tapeSpeed or Chatterbox-Turbo voiceCloneRef)"
                )
            ref_path = Path(clone_ref_raw)
            if not ref_path.is_absolute():
                ref_path = (project_dir / ref_path).resolve()
            if ref_path.suffix.lower() not in VALID_VOICE_CLONE_EXTS:
                errors.append(
                    f"Config [AUDIO-CAST]: speaker '{spk_name}' voiceCloneRef '{clone_ref_raw}' "
                    "must point to a .wav, .mp3, or .flac audio file"
                )
            elif not ref_path.is_file():
                errors.append(
                    f"Config [AUDIO-CAST]: speaker '{spk_name}' voiceCloneRef '{clone_ref_raw}' "
                    f"is missing on disk ({ref_path})"
                )
            elif ref_path.suffix.lower() == ".wav":
                try:
                    import wave
                    with wave.open(str(ref_path), "rb") as wf:
                        dur_s = wf.getnframes() / float(max(wf.getframerate(), 1))
                    if dur_s < 4.0 or dur_s > 20.0:
                        warnings.append(
                            f"Config [AUDIO-CAST]: speaker '{spk_name}' voiceCloneRef '{clone_ref_raw}' is "
                            f"{dur_s:.1f}s (recommended 5-12s for optimal Chatterbox-Turbo cloning)"
                        )
                except Exception:
                    pass

    # Collect configured anchor IDs, location IDs, promptAliases, and non-verbal characters
    known_anchors: set[str] = set()
    location_ids: set[str] = set()
    non_verbal_ids: set[str] = set()
    char_aliases: list[tuple[str, str]] = []
    for group in ("characters", "props", "locations"):
        for item in cfg.get("anchors", {}).get(group, []):
            aid = item.get("id")
            if aid:
                known_anchors.add(aid)
                if group == "locations":
                    location_ids.add(aid)
                if group == "characters":
                    if item.get("nonVerbal") is True:
                        non_verbal_ids.add(aid.lower())
                    alias = str(item.get("promptAlias", "")).strip().lower()
                    if alias and len(alias) >= 6:
                        char_aliases.append((aid, alias))

    # Collect fixed left/right room geography locks, cameraZones, masterPlates, and roomInvariants from setMaps
    fixed_sides: dict[str, str] = {}
    known_plates: set[str] = set()
    known_zones: set[str] = set()
    room_invariants: dict = {}
    for set_cfg in cfg.get("setMaps", {}).values():
        if not isinstance(set_cfg, dict):
            continue
        for prop_key, side in set_cfg.get("fixedSides", {}).items():
            if side in ("left", "right"):
                fixed_sides[prop_key.lower().replace("_", " ")] = side
        for pk in (set_cfg.get("masterPlates") or {}).keys():
            known_plates.add(str(pk))
        for zk in (set_cfg.get("cameraZones") or {}).keys():
            known_zones.add(str(zk))
        if isinstance(set_cfg.get("roomInvariants"), dict):
            room_invariants.update(set_cfg["roomInvariants"])

    scenes = ep.get("scenes", [])
    if not scenes:
        errors.append("Episode has 0 scenes.")
        return errors, warnings

    seen_scene_nums: set[int] = set()
    dialogue_scenes = 0
    for sc in scenes:
        raw_num = sc.get("scene")
        try:
            num = int(raw_num)
        except (TypeError, ValueError):
            errors.append(f"Episode [SCHEMA]: invalid scene number '{raw_num}'")
            continue
        if num in seen_scene_nums:
            errors.append(f"Scene {num:02d} [SCHEMA]: duplicate scene number")
        seen_scene_nums.add(num)

        cam = str(sc.get("camera", "zoom-in")).strip().lower()
        if cam not in VALID_CAMERAS:
            warnings.append(f"Scene {num:02d} [SCHEMA]: unknown camera '{cam}' (valid: {', '.join(sorted(VALID_CAMERAS))})")

        text = str(sc.get("text", ""))
        speech_text = str(sc.get("speechText") or text)
        speaker = str(sc.get("speaker", "narrator")).strip().lower()
        if speaker and speaker != "narrator":
            dialogue_scenes += 1
            if speaker in non_verbal_ids:
                errors.append(
                    f"Scene {num:02d} [SPEAKER]: '{speaker}' is marked nonVerbal in story_config.json but assigned spoken dialogue"
                )
            elif active_cast and speaker not in active_cast:
                errors.append(
                    f"Scene {num:02d} [SPEAKER]: speaker '{speaker}' is missing from story_config.json audio cast "
                    f"for engine='{audio_engine}' (available: {', '.join(sorted(active_cast))}) — would silently fall back to narrator"
                )

        prompt = sc.get("prompt", "")
        anchors = sc.get("anchors", None)

        # 1. TTS Pronunciation Checks on actual spoken text (speechText if present, else text)
        clean_tts_text = EMOTION_TAG_RE.sub("", speech_text)
        for m in ANY_ANGLE_TAG_RE.finditer(clean_tts_text):
            warnings.append(
                f"Scene {num:02d} [TTS-TAG]: unsupported angle-bracket tag '<{m.group(1)}>' "
                "(supported: <gasp>, <sigh>, <chuckle>, <laugh>, <groan>, <sniffle>, <cough>, <yawn>)"
            )
        if ELLIPSIS_RE.search(clean_tts_text):
            warnings.append(
                f"Scene {num:02d} [TTS-ELLIPSIS]: ellipsis ('...') in spoken text can trigger awkward upward "
                "inflection in Orpheus (prefer a crisp comma, period, or question mark in speechText)"
            )
        for pat, reason in TTS_BAD_PATTERNS:
            for m in pat.finditer(clean_tts_text):
                token = m.group(0)
                if token in TTS_CAPS_ALLOWLIST:
                    continue
                errors.append(f"Scene {num:02d} [TTS]: '{token}' -> {reason}")

        # 1b. Deterministic Anti-Slop & Animatic Pacing Checks (skipped in user_written mode)
        if not is_user_written:
            text_low = clean_tts_text.lower()
            for phrase in slop_phrases:
                if phrase in text_low:
                    warnings.append(
                        f"Scene {num:02d} [AI-SLOP]: narration contains stock cliché '{phrase}' "
                        f"(replace with concrete action, sensory detail, or subtext)"
                    )

            word_count = len(re.findall(r"\b\w+(?:'\w+)?\b", clean_tts_text))
            if word_count > max_words_per_scene:
                warnings.append(
                    f"Scene {num:02d} [PACING]: {word_count} spoken words on a single still frame "
                    f"(limit {max_words_per_scene}; consider splitting to keep 3-6s animatic visual beats)"
                )

        # 2. Prompt IP-Safety, Style & Room-Invariant Checks (REQUIRED on every scene)
        if not str(prompt or "").strip():
            errors.append(
                f"Scene {num:02d} [PROMPT-MISSING]: missing 'prompt' field in episode.json "
                "(prompts are mandatory so pre-flight IP, geography, and invariant checks cannot silently skip)"
            )
        else:
            p_low = prompt.lower()
            for kw in forbidden:
                if re.search(rf"\b{re.escape(kw)}\b", p_low):
                    errors.append(f"Scene {num:02d} [IP-FORBIDDEN]: prompt contains '{kw}'")

            for rw in risk_words:
                if re.search(rf"\b{re.escape(rw)}\b", p_low):
                    warnings.append(
                        f"Scene {num:02d} [IP-RISK]: prompt contains '{rw}' "
                        f"(use calmer wording + 3/4 or wider framing to avoid visual IP blocks)"
                    )

            # Check for room geography left/right contradictions against setMaps.fixedSides
            # Require spatial placement prepositions ("on the left", "at the far left", "left wall/side/edge")
            # so character actions ("glances left", "leans left") don't trigger false positives.
            for prop_phrase, expected_side in fixed_sides.items():
                wrong_side = "left" if expected_side == "right" else "right"
                pat_after = re.compile(
                    rf"\b{re.escape(prop_phrase)}\b[^.;,]{{0,24}}\b(?:on|at|to|along|near)\s+(?:the\s+)?(?:far\s+)?{wrong_side}\b(?!\s+of\b)"
                )
                pat_before = re.compile(
                    rf"\b{wrong_side}(?:\s+(?:side|wall|edge|end|corner))?(?!\s+of\b)(?:\s+\w+){{0,2}}\s+{re.escape(prop_phrase)}\b"
                )
                if pat_after.search(p_low) or pat_before.search(p_low):
                    errors.append(
                        f"Scene {num:02d} [SET-GEOGRAPHY]: '{prop_phrase}' placed on '{wrong_side}', "
                        f"but setMaps locks it to '{expected_side}'"
                    )

            # Check architectural roomInvariants contradictions in prompt text (ignoring explicit negations like "no kitchen table")
            if room_invariants.get("kitchenTableExists") is False:
                if re.search(r"(?<!\bno )(?<!\bzero )(?<!\bwithout )(?<!\bwithout a )\b(?:kitchen|dining|wooden)\s+table\b", p_low):
                    errors.append(
                        f"Scene {num:02d} [SET-INVARIANT]: prompt mentions a table, but setMaps.roomInvariants.kitchenTableExists is false"
                    )
            if room_invariants.get("snowExteriorOnly") is True:
                if re.search(r"(?<!\bno )(?<!\bzero )(?<!\bwithout )\bsnow\s+(?:on|along)\s+(?:the\s+)?(?:inner|inside|interior)\s+(?:window\s*)?sill\b", p_low):
                    errors.append(
                        f"Scene {num:02d} [SET-INVARIANT]: prompt puts snow on interior sill, but snowExteriorOnly is true"
                    )

            # Flag known Google Flow third-party IP-filter triggers (single-frame edit phrasing or tight night closeups)
            if re.match(r"^\s*edit\s+the\s+attached\b", p_low):
                warnings.append(
                    f"Scene {num:02d} [FLOW-IP-RISK]: prompt starts with 'Edit the attached...' "
                    "(high Google Flow 3rd-party IP block rate ~80%; use full style prefix + Wide Master Plate)"
                )

            # Check for excessive ALL-CAPS emphasis in prompts (known to spike IP filters)
            caps_tokens = [
                m.group(0)
                for m in re.finditer(r"\b[A-Z]{4,}\b", prompt)
                if m.group(0) not in {"NONE", "ZERO"}
            ]
            if len(caps_tokens) >= 3:
                warnings.append(
                    f"Scene {num:02d} [PROMPT-CAPS]: multiple ALL-CAPS words {caps_tokens[:5]} "
                    f"(prefer natural lowercase phrasing)"
                )

            # Cross-check character promptAliases referenced in prompt against declared anchors
            if isinstance(anchors, list):
                anchor_set = set(anchors)
                for char_id, alias in char_aliases:
                    if alias in p_low and char_id not in anchor_set:
                        warnings.append(
                            f"Scene {num:02d} [ANCHORS]: prompt references '{char_id}' ({alias[:40]}...) "
                            f"but '{char_id}' is not listed in scene anchors"
                        )

        # 3. Anchor & CameraZone Plate Attachment Validation (REQUIRED on every scene)
        camera_zone = str(sc.get("cameraZone", "") or "").strip()
        if camera_zone and (known_zones or known_plates):
            valid_zones = known_zones | known_plates
            if camera_zone not in valid_zones:
                errors.append(
                    f"Scene {num:02d} [CAMERA-ZONE]: unknown cameraZone '{camera_zone}' "
                    f"(valid: {', '.join(sorted(valid_zones))})"
                )

        if not isinstance(anchors, list) or len(anchors) == 0:
            errors.append(
                f"Scene {num:02d} [ANCHORS-MISSING]: missing or empty 'anchors' list in episode.json"
            )
        else:
            for aid in anchors:
                if known_anchors and aid not in known_anchors:
                    errors.append(
                        f"Scene {num:02d} [ANCHORS]: unknown anchor id '{aid}' "
                        f"(not defined in story_config.json)"
                    )
            if (location_ids or known_zones or known_plates) and not camera_zone and not (set(anchors) & location_ids):
                errors.append(
                    f"Scene {num:02d} [ANCHORS-NO-PLATE]: scene has neither 'cameraZone' nor a location/set plate anchor "
                    f"(bare character+prop generation drifts room geometry)"
                )

    # Episode-level dialogue ratio check (for multi-character casts, AI/co-written only)
    if not is_user_written and has_multi_cast and len(scenes) >= 8:
        ratio = dialogue_scenes / len(scenes)
        if ratio < min_dialogue_ratio:
            warnings.append(
                f"Episode [DIALOGUE-RATIO]: only {dialogue_scenes}/{len(scenes)} scenes ({ratio:.0%}) "
                f"use non-narrator speakers (target >= {min_dialogue_ratio:.0%} for lively multi-character episodes)"
            )

    return errors, warnings


def main() -> None:
    parser = argparse.ArgumentParser(description="Lint episode.json for IP safety, anchors, and TTS hygiene")
    parser.add_argument("project_dir", help="Path to project directory containing story_config.json")
    parser.add_argument("episode", help="Episode ID, e.g. ep01")
    parser.add_argument(
        "--authoring-mode",
        choices=["ai", "co_written", "user_written"],
        default=None,
        help="Override story_config.json authoringMode (user_written skips stylistic AI-slop/pacing nags)",
    )
    args = parser.parse_args()

    project_dir = Path(args.project_dir).resolve()
    errors, warnings = lint_episode(project_dir, args.episode, authoring_mode=args.authoring_mode)
    record_gate(
        project_dir,
        args.episode,
        "lint",
        passed=(len(errors) == 0),
        details=f"{len(errors)} errors, {len(warnings)} warnings",
    )

    print(f"=== Pre-Flight Lint: {project_dir.name} / {args.episode} ===")
    if errors:
        print(f"\n[ERRORS: {len(errors)}] Must fix before generation/export:")
        for e in errors:
            print(f"  - {e}")
    if warnings:
        print(f"\n[WARNINGS: {len(warnings)}] Recommended to review:")
        for w in warnings:
            print(f"  - {w}")
    if not errors and not warnings:
        print("ALL CHECKS PASSED (0 errors, 0 warnings).")
    elif not errors:
        print("\nPASSED with warnings (0 blocking errors).")

    sys.exit(1 if errors else 0)


if __name__ == "__main__":
    main()
