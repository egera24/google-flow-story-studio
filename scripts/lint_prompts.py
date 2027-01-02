"""
Google Flow Story Studio — Zero-Cost Pre-Flight Prompt, Plate & TTS Linter (v6)
Checks an episode's episode.json against story_config.json BEFORE opening Google Flow
or running TTS, catching:
  1. TTS pronunciation traps, unsupported emotion tags, ellipses, speaker-cast mismatches
  2. Forbidden IP keywords, negative-trait prompt lists, prompt drift vs compile_prompts.py
  3. Zero-plate cameraZone loophole ([ZONE-NO-PLATE]) — every zone/statePlate must resolve
     to an existing plate image on disk
  4. Attachment cap (<=4, warn 5, error >5), redundant bakedProps attachments, hidden speakers
  5. Physics grounding (surfaceContact), scaleRuler presence, wide_2k_crop pre-routing, and
     shot-grammar diversity (>3 warn, >5 error consecutive identical (cameraZone, shotScale))

Usage:
    python lint_prompts.py <project_dir> <ep01>
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from compile_prompts import compile_scene, compute_compiled_hash, resolve_zone_info
from flow_workspace import validate_workspace
from gate_ledger import record_gate

TTS_BAD_PATTERNS = [
    (re.compile(r"([A-Za-z])\1{2,}"), "stretched repeated letters (e.g. Banzaiii, Shhh, Mmm)"),
    (re.compile(r"\b[A-Z]{2,}\b"), "ALL-CAPS word (can trigger acronym spelling or weird TTS stress)"),
    (re.compile(r"\b(Psst|Gah|Ngh|Bzz|Hmph|Ughh)\b", re.IGNORECASE), "non-dictionary interjection"),
    (re.compile(r"(?:—|--).+(?:—|--)"), "chained em-dashes (2+ in one line fragment neural TTS prosody)"),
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
CHATTERBOX_TAG_RE = re.compile(
    r"(?:<|\[)(?:gasp|sigh|chuckle|laugh|groan|sniffle|sniff|cough|yawn|shush|clear throat)(?:>|\])",
    re.IGNORECASE,
)
ANY_ANGLE_TAG_RE = re.compile(r"<([A-Za-z][A-Za-z0-9 _-]{1,24})>")
BRACKET_EMOTION_RE = re.compile(
    r"\[(?:gasp|sigh|chuckle|laugh|groan|sniffle|sniff|cough|yawn|shush|clear throat)\]",
    re.IGNORECASE,
)
ELLIPSIS_RE = re.compile(r"\.\.\.|…")
STACKED_PUNCT_RE = re.compile(r"[!?]{2,}")
TTS_NSW_RE = re.compile(r"(?:[$€£%&#@]|\b\d{1,2}:\d{2}\b|\b\d+(?:[.,]\d+)?(?:st|nd|rd|th|[A-Za-z])?\b|\b(?:Dr|Mr|Mrs|Ms|St|vs|etc|approx|ft|lb|kg|km)\.)")
AI_ANTITHESIS_RE = re.compile(
    r"\b(?:not|wasn't|isn't|aren't|weren't)\s+just\s+[^.!?\n]{2,45}[,;—]\s*(?:it's|it\s+was|they're|they\s+were)\b",
    re.IGNORECASE,
)
QUIP_CLICHES = [
    "that just happened",
    "well, that escalated",
    "so that's a thing",
    "not ideal",
    "remind me why",
    "awkward silence",
    "you might be wondering",
]
THERAPY_CLICHES = [
    "hold space",
    "holding space",
    "unpack this",
    "emotional bandwidth",
    "my boundaries",
    "validating your",
]
UNCONTRACTED_RE = re.compile(r"\b(?:do not|is not|are not|will not|cannot|did not|have not|it is|that is|I am|we are)\b", re.IGNORECASE)
CONTRACTED_RE = re.compile(r"\b[A-Za-z]+(?:'t|'s|'m|'re|'ll|'ve|'d)\b")

# Detects stacked negative-trait lists ("no buttons, zero icing, without mouth") in image prompts
NEGATION_LIST_RE = re.compile(
    r"\b(?:no|zero|without)\s+(?:any\s+)?[a-z][a-z\-]*(?:\s+[a-z][a-z\-]*){0,2}\s*,\s*(?:no|zero|without)\b",
    re.IGNORECASE,
)


def _check_negative_traits(prompt_low: str, forbidden_traits: list[str]) -> str | None:
    m = NEGATION_LIST_RE.search(prompt_low)
    if m:
        return m.group(0)
    for trait in forbidden_traits:
        t = trait.strip().lower()
        if not t or len(t) < 3:
            continue
        if re.search(rf"\b(?:no|zero|without)\s+(?:any\s+)?{re.escape(t)}\b", prompt_low):
            return f"negated forbiddenTrait '{trait}'"
    return None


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
    active_cast_dict = audio_cfg.get("orpheusCast") or audio_cfg.get("cast") or {}
    active_cast = {k.lower() for k in active_cast_dict.keys()}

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

    # Collect configured anchor IDs, location IDs, promptAliases, scaleRulers, forbiddenTraits, non-verbal characters
    known_anchors: set[str] = set()
    location_ids: set[str] = set()
    location_images: dict[str, str] = {}
    non_verbal_ids: set[str] = set()
    char_aliases: list[tuple[str, str]] = []
    char_scale_rulers: dict[str, str] = {}
    all_forbidden_traits: list[str] = []
    for group in ("characters", "props", "locations"):
        for item in cfg.get("anchors", {}).get(group, []) or []:
            if not isinstance(item, dict):
                continue
            aid = item.get("id")
            if aid:
                known_anchors.add(aid)
                if group == "locations":
                    location_ids.add(aid)
                    if item.get("localImage"):
                        location_images[aid] = str(item["localImage"])
                if group == "characters":
                    if item.get("nonVerbal") is True:
                        non_verbal_ids.add(aid.lower())
                    alias = str(item.get("promptAlias", "")).strip().lower()
                    if alias and len(alias) >= 6:
                        char_aliases.append((aid, alias))
                    if item.get("scaleRuler"):
                        char_scale_rulers[aid] = str(item["scaleRuler"]).strip()
                for ft in item.get("forbiddenTraits") or []:
                    if isinstance(ft, str) and ft.strip():
                        all_forbidden_traits.append(ft.strip())

    # Collect fixed left/right room geography locks, oriented props, and real plate-backed zones from setMaps
    fixed_sides: dict[str, str] = {}
    known_plate_zones: set[str] = set()
    text_only_poses: set[str] = set()
    oriented_props_by_set: dict[str, dict[str, dict]] = {}
    camera_poses_by_set: dict[str, dict[str, dict]] = {}
    for set_id, set_cfg in cfg.get("setMaps", {}).items():
        if not isinstance(set_cfg, dict):
            continue
        for prop_key, side in (set_cfg.get("fixedSides") or {}).items():
            if side in ("left", "right"):
                fixed_sides[prop_key.lower().replace("_", " ")] = side
        cz_map = set_cfg.get("cameraZones") or {}
        mp_map = set_cfg.get("masterPlates") or {}
        for zk in set(cz_map.keys()) | set(mp_map.keys()):
            known_plate_zones.add(str(zk))
        fp = set_cfg.get("floorplan") or {}
        fp_poses = fp.get("cameraPoses") or {}
        if isinstance(fp_poses, dict):
            camera_poses_by_set[str(set_id)] = fp_poses
            for pk in fp_poses.keys():
                if str(pk) not in known_plate_zones:
                    text_only_poses.add(str(pk))
        fp_oriented = fp.get("orientedProps") or {}
        if isinstance(fp_oriented, dict):
            oriented_props_by_set[str(set_id)] = fp_oriented

    scenes = ep.get("scenes", [])
    if not scenes:
        errors.append("Episode has 0 scenes.")
        return errors, warnings

    seen_scene_nums: set[int] = set()
    dialogue_scenes = 0
    scene_word_counts: list[int] = []
    heavy_word_run: list[int] = []
    speaker_contraction_stats: dict[str, list[int]] = {}  # spk -> [lines, contracted_hits, uncontracted_hits]
    formal_speakers: set[str] = {
        str(k).lower() for k, v in active_cast_dict.items() if isinstance(v, dict) and v.get("formalRegister") is True
    }
    for ch_item in (cfg.get("anchors") or {}).get("characters", []) or []:
        if isinstance(ch_item, dict) and ch_item.get("formalRegister") is True and ch_item.get("id"):
            formal_speakers.add(str(ch_item["id"]).lower())
    chatterbox_speakers: set[str] = {
        str(k).lower() for k, v in active_cast_dict.items() if isinstance(v, dict) and str(v.get("voiceCloneRef") or "").strip()
    }

    # Track consecutive (cameraZone, shotScale) runs for shot-grammar diversity
    run_key: tuple[str, str] | None = None
    run_scenes: list[tuple[int, bool]] = []

    def _flush_diversity_run() -> None:
        if run_key is None or not run_key[0]:
            return
        if any(locked for _, locked in run_scenes):
            return
        run_len = len(run_scenes)
        if run_len > 5:
            first_s, last_s = run_scenes[0][0], run_scenes[-1][0]
            errors.append(
                f"Scenes {first_s:02d}-{last_s:02d} [SHOT-DIVERSITY]: {run_len} consecutive scenes share "
                f"identical cameraZone='{run_key[0]}' & shotScale='{run_key[1]}' (max 5; vary framing or set lockedSequence: true)"
            )
        elif run_len > 3:
            first_s, last_s = run_scenes[0][0], run_scenes[-1][0]
            warnings.append(
                f"Scenes {first_s:02d}-{last_s:02d} [SHOT-DIVERSITY]: {run_len} consecutive scenes share "
                f"identical cameraZone='{run_key[0]}' & shotScale='{run_key[1]}' (consider varying angle/scale)"
            )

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
        vs = sc.get("visualSpec") if isinstance(sc.get("visualSpec"), dict) else None

        # 1. TTS Pronunciation & Dual-Field (text vs speechText) Checks
        uses_chatterbox = speaker in chatterbox_speakers
        tag_re = CHATTERBOX_TAG_RE if uses_chatterbox else EMOTION_TAG_RE
        found_tags = tag_re.findall(speech_text)
        if len(found_tags) > 1:
            warnings.append(
                f"Scene {num:02d} [TTS-MULTI-TAG]: {len(found_tags)} emotion tags in one scene "
                "(target 0-1 tag per sentence to prevent neural TTS instability)"
            )
        if sc.get("speechText") and (ANY_ANGLE_TAG_RE.search(text) or BRACKET_EMOTION_RE.search(text)):
            errors.append(
                f"Scene {num:02d} [CAPTION-TAG-LEAK]: visible caption 'text' contains emotion tag(s); "
                "keep emotion tags strictly inside 'speechText'"
            )
        elif not sc.get("speechText") and (ANY_ANGLE_TAG_RE.search(text) or BRACKET_EMOTION_RE.search(text)):
            warnings.append(
                f"Scene {num:02d} [TTS-TAG-IN-TEXT]: emotion tag placed directly in 'text' instead of 'speechText'"
            )

        clean_tts_text = tag_re.sub("", speech_text)
        for m in ANY_ANGLE_TAG_RE.finditer(clean_tts_text):
            allowed_hint = (
                "<gasp>, <sigh>, <chuckle>, <laugh>, <groan>, <sniffle>, <sniff>, <cough>, <yawn>, <shush>, <clear throat>"
                if uses_chatterbox
                else "<gasp>, <sigh>, <chuckle>, <laugh>, <groan>, <sniffle>, <cough>, <yawn>"
            )
            warnings.append(
                f"Scene {num:02d} [TTS-TAG]: unsupported angle-bracket tag '<{m.group(1)}>' (supported: {allowed_hint})"
            )
        if ELLIPSIS_RE.search(clean_tts_text) and not uses_chatterbox:
            warnings.append(
                f"Scene {num:02d} [TTS-ELLIPSIS]: ellipsis ('...') in spoken text can trigger awkward upward "
                "inflection in Orpheus (prefer a crisp comma, period, or question mark in speechText)"
            )
        if STACKED_PUNCT_RE.search(clean_tts_text) and not uses_chatterbox:
            warnings.append(
                f"Scene {num:02d} [TTS-STACKED-PUNCT]: stacked punctuation ('?!'/'!!') in Orpheus speechText "
                "can spike pitch or clip (use a single '?' or '!')"
            )
        if TTS_NSW_RE.search(clean_tts_text):
            warnings.append(
                f"Scene {num:02d} [TTS-NSW]: unnormalized digit/symbol/abbreviation in speechText "
                "(keep clean digits in 'text' and spell out spoken words in 'speechText')"
            )
        if speaker == "narrator" and ('"' in clean_tts_text or "\u201c" in clean_tts_text or "\u201d" in clean_tts_text):
            warnings.append(
                f"Scene {num:02d} [TTS-QUOTES]: quotation marks inside narrator speechText can trigger Orpheus tone shifts"
            )
        spoken_words_list = re.findall(r"\b\w+(?:'\w+)?\b", clean_tts_text)
        spoken_wc = len(spoken_words_list)
        if 1 <= spoken_wc <= 2 and audio_engine in ("orpheus", "chatterbox"):
            warnings.append(
                f"Scene {num:02d} [TTS-SHORT]: {spoken_wc}-word utterance in speechText risks autoregressive TTS "
                "alignment instability (pair with a short carrier phrase or use a 0-word silent beat)"
            )
        stripped_end = clean_tts_text.strip().rstrip("\"'”’)")
        if stripped_end and stripped_end[-1] not in ".!?,;:":
            warnings.append(
                f"Scene {num:02d} [TTS-TERMINAL-PUNCT]: speechText lacks terminal punctuation ('.', '!', '?')"
            )
        if sc.get("speechText"):
            cap_wc = len(re.findall(r"\b\w+(?:'\w+)?\b", tag_re.sub("", text)))
            if cap_wc >= 4 and spoken_wc >= 1 and (spoken_wc < cap_wc * 0.5 or spoken_wc > cap_wc * 1.8):
                warnings.append(
                    f"Scene {num:02d} [SPEECHTEXT-DRIFT]: speechText ({spoken_wc}w) diverges sharply from text ({cap_wc}w)"
                )
        for pat, reason in TTS_BAD_PATTERNS:
            for m in pat.finditer(clean_tts_text):
                token = m.group(0)
                if token in TTS_CAPS_ALLOWLIST:
                    continue
                errors.append(f"Scene {num:02d} [TTS]: '{token}' -> {reason}")

        # 1b. Deterministic Anti-Slop, AI Dialogue Tells & Animatic Pacing Checks
        scene_word_counts.append(spoken_wc)
        if not is_user_written:
            text_low = clean_tts_text.lower()
            for phrase in slop_phrases:
                if phrase in text_low:
                    warnings.append(
                        f"Scene {num:02d} [AI-SLOP]: narration contains stock cliché '{phrase}' "
                        f"(replace with concrete action, sensory detail, or subtext)"
                    )
            for phrase in QUIP_CLICHES:
                if phrase in text_low:
                    warnings.append(
                        f"Scene {num:02d} [QUIP-CLICHE]: dialogue contains stock ironic quip '{phrase}' "
                        "(let tension breathe or use character-specific humor)"
                    )
            for phrase in THERAPY_CLICHES:
                if phrase in text_low:
                    warnings.append(
                        f"Scene {num:02d} [AI-TELL-THERAPY]: dialogue contains therapy-speak '{phrase}' "
                        "(replace with oblique subtext or concrete action)"
                    )
            if AI_ANTITHESIS_RE.search(clean_tts_text):
                warnings.append(
                    f"Scene {num:02d} [AI-TELL-ANTITHESIS]: LLM negative parallelism ('not just X; it was Y') — "
                    "rephrase as direct spoken language"
                )

            if spoken_wc > max_words_per_scene:
                warnings.append(
                    f"Scene {num:02d} [PACING]: {spoken_wc} spoken words on a single still frame "
                    f"(limit {max_words_per_scene}; consider splitting to keep 3-6s animatic visual beats)"
                )
            if spoken_wc > 18:
                heavy_word_run.append(num)
                if len(heavy_word_run) == 3:
                    warnings.append(
                        f"Scenes {heavy_word_run[0]:02d}-{heavy_word_run[-1]:02d} [PACING-RUN]: 3+ consecutive scenes "
                        "exceed 18 spoken words (~18+s of heavy static holds; insert a brisk reactive cut or quiet beat)"
                    )
            else:
                heavy_word_run.clear()

            if speaker and speaker != "narrator" and speaker not in formal_speakers:
                st = speaker_contraction_stats.setdefault(speaker, [0, 0, 0])
                st[0] += 1
                st[1] += len(CONTRACTED_RE.findall(clean_tts_text))
                st[2] += len(UNCONTRACTED_RE.findall(clean_tts_text))

        # 2. Resolve cameraZone / statePlateId & CLOSE v5 zero-plate loophole
        camera_zone = str((vs.get("cameraZone") if vs else None) or sc.get("cameraZone") or "").strip()
        state_plate_id = str((vs.get("statePlateId") if vs else None) or sc.get("statePlateId") or "").strip() or None
        zone_info = resolve_zone_info(cfg, camera_zone or None, ep=ep, state_plate_id=state_plate_id)

        if camera_zone or state_plate_id:
            if zone_info is None:
                if camera_zone in text_only_poses:
                    errors.append(
                        f"Scene {num:02d} [ZONE-NO-PLATE]: cameraZone '{camera_zone}' exists only in floorplan.cameraPoses "
                        "without a backing Master Set Plate image (mint a 2K plate and register it in cameraZones)"
                    )
                else:
                    errors.append(
                        f"Scene {num:02d} [CAMERA-ZONE]: unknown cameraZone='{camera_zone}' / statePlateId='{state_plate_id}'"
                    )
            else:
                plate_rel = str(zone_info.get("localImage") or "").strip()
                if not plate_rel:
                    errors.append(
                        f"Scene {num:02d} [ZONE-NO-PLATE]: cameraZone '{camera_zone or state_plate_id}' has no localImage path"
                    )
                else:
                    plate_path = Path(plate_rel)
                    if not plate_path.is_absolute():
                        plate_path = (project_dir / plate_path).resolve()
                    if not plate_path.is_file():
                        errors.append(
                            f"Scene {num:02d} [ZONE-NO-PLATE]: plate image '{plate_rel}' for cameraZone "
                            f"'{camera_zone or state_plate_id}' does not exist on disk ({plate_path})"
                        )

        # 3. Prompt, visualSpec, Negation, Physics & Pre-Routing Checks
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

            if re.match(r"^\s*edit\s+the\s+attached\b", p_low):
                warnings.append(
                    f"Scene {num:02d} [FLOW-IP-RISK]: prompt starts with 'Edit the attached...' "
                    "(high Google Flow 3rd-party IP block rate; use full style prefix + Master Plate or Flow's single-turn local edit)"
                )

            caps_tokens = [
                m.group(0)
                for m in re.finditer(r"\b[A-Z]{4,}\b", prompt)
                if m.group(0) not in {"NONE", "ZERO", "PLATE", "CHAR", "PROP"}
            ]
            if len(caps_tokens) >= 3:
                warnings.append(
                    f"Scene {num:02d} [PROMPT-CAPS]: multiple ALL-CAPS words {caps_tokens[:5]} "
                    f"(prefer natural lowercase phrasing)"
                )

            # Block negative trait lists when visualSpec is active (or warn on legacy prompts)
            neg_hit = _check_negative_traits(p_low, all_forbidden_traits)
            if neg_hit:
                if vs is not None:
                    errors.append(
                        f"Scene {num:02d} [PROMPT-NEGATION]: prompt contains negative trait phrasing ({neg_hit}); "
                        "keep prompts positive-only and evaluate forbiddenTraits strictly in Gate 1 QC"
                    )
                else:
                    warnings.append(
                        f"Scene {num:02d} [PROMPT-NEGATION]: prompt contains negative trait phrasing ({neg_hit}); "
                        "consider migrating scene to visualSpec + compile_prompts.py"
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

            # Enforce mandatory baked container/zone occupants declared on the active plate
            if zone_info is not None:
                for occ in zone_info.get("bakedOccupants") or []:
                    occ_clean = str(occ).strip()
                    if not occ_clean:
                        continue
                    occ_tokens = [t for t in re.findall(r"[a-z]{4,}", occ_clean.lower()) if t not in {"with", "from", "into", "that", "this", "inside", "behind", "background"}]
                    if occ_clean.lower() not in p_low:
                        matched = sum(1 for t in occ_tokens if t in p_low)
                        if not occ_tokens or (matched / len(occ_tokens)) < 0.6:
                            errors.append(
                                f"Scene {num:02d} [BAKED-OCCUPANTS-MISSING]: zone '{camera_zone or state_plate_id}' "
                                f"requires preserving baked occupant '{occ_clean}' in prompt"
                            )

                # Advisory check: oriented prop side-facing lock when camera looks parallel to prop's frontNormal
                set_id = str(zone_info.get("setId") or "")
                pose_info = (camera_poses_by_set.get(set_id) or {}).get(camera_zone)
                look_vec = str((pose_info or {}).get("look_vector") or "")
                for prop_key, oprop in (oriented_props_by_set.get(set_id) or {}).items():
                    if not isinstance(oprop, dict):
                        continue
                    front_norm = str(oprop.get("frontNormal") or "").strip()
                    if not front_norm or not look_vec or front_norm not in look_vec:
                        continue
                    prop_words = [w for w in prop_key.lower().replace("_", " ").split() if len(w) >= 4]
                    if prop_words and any(w in p_low for w in prop_words):
                        mentions_front = bool(re.search(r"\b(front\s+dial|dial\s+face|front\s+grille|front\s+face|facing\s+the\s+(?:camera|lens))\b", p_low))
                        mentions_side = bool(re.search(r"\b(side\s+panel|side-facing|side\s+view|smooth\s+.*side)\b", p_low))
                        if mentions_front and not mentions_side:
                            warnings.append(
                                f"Scene {num:02d} [ORIENTED-PROP-SIDE]: oriented prop '{prop_key}' has frontNormal='{front_norm}' "
                                f"parallel to camera look_vector ('{look_vec}'); lock its smooth side panel facing the lens instead of its front face"
                            )

        # 3b. visualSpec-specific compiler, physics, word-budget, speaker & pre-route checks
        if vs is not None:
            if not str(vs.get("surfaceContact") or "").strip():
                errors.append(
                    f"Scene {num:02d} [PHYSICS-NO-CONTACT]: visualSpec.surfaceContact is required for solid grounding"
                )
            atomic_action = str(vs.get("atomicAction") or "").strip()
            if re.search(r"\band\s+then\b|,\s*then\b", atomic_action, re.IGNORECASE) or atomic_action.count(";") >= 2:
                warnings.append(
                    f"Scene {num:02d} [MULTI-ACTION]: visualSpec.atomicAction chains multiple sequential actions "
                    "(keep 1 single atomic moment per still frame)"
                )

            # Compiler parity & prompt length check
            if zone_info is not None:
                try:
                    exp_prompt, exp_manifest, _ = compile_scene(cfg, ep, sc)
                    exp_hash = compute_compiled_hash(exp_prompt, exp_manifest)
                    if sc.get("prompt") != exp_prompt or sc.get("promptCompiledHash") != exp_hash:
                        errors.append(
                            f"Scene {num:02d} [PROMPT-DRIFT]: scene.prompt / promptCompiledHash does not match "
                            "compile_prompts.py output (run scripts/compile_prompts.py)"
                        )
                    p_words = len(re.findall(r"\b\w+(?:'\w+)?\b", exp_prompt))
                    if p_words > 150:
                        errors.append(
                            f"Scene {num:02d} [PROMPT-LENGTH]: compiled prompt is {p_words} words (hard max 150)"
                        )
                    elif p_words > 120:
                        warnings.append(
                            f"Scene {num:02d} [PROMPT-LENGTH]: compiled prompt is {p_words} words (target 60-110)"
                        )
                except Exception as exc:
                    errors.append(f"Scene {num:02d} [COMPILE-FAIL]: {exc}")

            # Speaker visibility check (non-narrator, non-offscreen)
            if speaker and speaker != "narrator" and sc.get("speakerOffscreen") is not True:
                subj_ids = {str(s.get("id", "")).strip().lower() for s in (vs.get("subjects") or []) if isinstance(s, dict)}
                baked_c = {str(c).strip().lower() for c in (zone_info.get("bakedCast") or [])} if zone_info else set()
                present_ids = subj_ids | baked_c
                speaker_present = any(speaker == pid or speaker in pid.split("_") for pid in present_ids)
                if not speaker_present:
                    errors.append(
                        f"Scene {num:02d} [SPEAKER-HIDDEN]: speaker '{speaker}' is not in visualSpec.subjects "
                        "or statePlate.bakedCast (add speaker to subjects or set speakerOffscreen: true)"
                    )

            # Pre-route tight dark solo close-ups with risk words to wide_2k_crop
            shot_scale = str(vs.get("shotScale") or "").strip().lower()
            mood_str = str(vs.get("lightingMood") or sc.get("mood") or "").strip().lower()
            route = str(vs.get("route") or "direct").strip().lower()
            is_dark = any(tok in mood_str for tok in ("night", "cold", "dark"))
            has_risk = any(re.search(rf"\b{re.escape(rw)}\b", (prompt or "").lower()) for rw in risk_words)
            if shot_scale == "close_up" and is_dark and has_risk and route != "wide_2k_crop":
                warnings.append(
                    f"Scene {num:02d} [PRE-ROUTE-2K-CROP]: dark close_up with IP risk word should set "
                    "visualSpec.route='wide_2k_crop' (generate 2K wide + local crop <=1.5x)"
                )

            # Check scaleRuler presence when a scaled character appears alongside another subject/prop
            subj_list = [s for s in (vs.get("subjects") or []) if isinstance(s, dict)]
            present_ids_lower = {str(s.get("id", "")).strip().lower() for s in subj_list} | {
                str(c).strip().lower() for c in ((zone_info or {}).get("bakedCast") or [])
            }
            rulers_lower = {str(k).strip().lower(): str(v) for k, v in char_scale_rulers.items()}
            has_human_present = any("human" in rulers_lower.get(pid, "").lower() for pid in present_ids_lower)
            if len(subj_list) > 1 or (vs.get("activeProps") or []):
                for subj in subj_list:
                    cid = str(subj.get("id", "")).strip()
                    framing = str(subj.get("framing") or "").strip().lower()
                    if framing in ("hand_only", "forearm_only") or bool(subj.get("omitBodyDescriptors")):
                        continue
                    if cid in char_scale_rulers:
                        ruler = str(subj.get("scaleRulerOverride") or char_scale_rulers[cid]).strip()
                        if ruler and ruler.lower() not in (prompt or "").lower():
                            errors.append(
                                f"Scene {num:02d} [SCALE-RULER]: character '{cid}' defines scaleRuler but it is missing from prompt"
                            )
                        # Warn when scaleRuler references an off-screen human body part with no human present
                        if ruler and not has_human_present and re.search(r"\b(adult hand|human hand|adult palm)\b", ruler, re.IGNORECASE):
                            warnings.append(
                                f"Scene {num:02d} [SCALE-RULER-OFFSCREEN]: character '{cid}' scaleRuler '{ruler}' "
                                "references an off-screen human hand; prefer a same-depth in-frame fixture ratio"
                            )

            # Warn when a plot-critical micro-prop is mentioned in atomicAction without an activeProps entry
            act_low = str(vs.get("atomicAction") or "").lower()
            act_prop_ids = {str(p.get("id", "")).strip().lower() for p in (vs.get("activeProps") or []) if isinstance(p, dict)}
            m_prop = re.search(r"\b(paperclip|safety pin|needle|key|locket|coin|ring)\b", act_low)
            if m_prop and not any(m_prop.group(1).replace(" ", "_") in pid or m_prop.group(1) in pid for pid in act_prop_ids):
                warnings.append(
                    f"Scene {num:02d} [PROP-UNTRACKED]: micro-prop '{m_prop.group(1)}' appears in atomicAction "
                    "without an activeProps entry (add activeProps + explicit contact/scale description)"
                )

        # 4. Attachment Manifest & Baked Prop Hygiene
        manifest = sc.get("attachmentManifest")
        baked_props = {str(p) for p in (zone_info.get("bakedProps") or [])} if zone_info else set()
        if isinstance(manifest, list):
            if len(manifest) > 5:
                errors.append(
                    f"Scene {num:02d} [ATTACH-CAP]: attachmentManifest has {len(manifest)} attachments (hard max 5, target <= 4)"
                )
            elif len(manifest) == 5:
                warnings.append(
                    f"Scene {num:02d} [ATTACH-CAP]: attachmentManifest has 5 attachments (target <= 4 to avoid reference crowding)"
                )
            for item in manifest:
                if isinstance(item, dict) and item.get("role") == "prop_identity":
                    pid = str(item.get("id", "")).strip()
                    if pid in baked_props:
                        errors.append(
                            f"Scene {num:02d} [ATTACH-BAKED-PROP]: prop '{pid}' is already baked into plate "
                            f"'{camera_zone or state_plate_id}' — omit it from attachmentManifest"
                        )

        # 5. Anchor list & Plate backing validation
        if not isinstance(anchors, list) or len(anchors) == 0:
            errors.append(
                f"Scene {num:02d} [ANCHORS-MISSING]: missing or empty 'anchors' list in episode.json"
            )
        else:
            for aid in anchors:
                if known_anchors and aid not in known_anchors:
                    errors.append(
                        f"Scene {num:02d} [ANCHORS]: unknown anchor id '{aid}' (not defined in story_config.json)"
                    )
                if aid in baked_props and manifest is None:
                    errors.append(
                        f"Scene {num:02d} [ATTACH-BAKED-PROP]: prop '{aid}' is already baked into plate "
                        f"'{camera_zone or state_plate_id}' — remove from scene.anchors"
                    )
            if (location_ids or known_plate_zones) and not camera_zone and not state_plate_id and not (set(anchors) & location_ids):
                errors.append(
                    f"Scene {num:02d} [ANCHORS-NO-PLATE]: scene has neither 'cameraZone', 'statePlateId', nor a location plate anchor"
                )

        # 6. Shot-Grammar Diversity tracking
        eff_scale = str(
            (vs.get("shotScale") if vs else None)
            or (zone_info.get("defaultShotScale") if zone_info else None)
            or "default"
        ).strip().lower()
        cur_key = (camera_zone or state_plate_id or "", eff_scale)
        is_locked = bool((vs.get("lockedSequence") if vs else False) or sc.get("lockedSequence"))
        if cur_key == run_key:
            run_scenes.append((num, is_locked))
        else:
            _flush_diversity_run()
            run_key = cur_key
            run_scenes = [(num, is_locked)]

    _flush_diversity_run()

    # Episode-level dialogue ratio, cadence variety, and contraction checks (AI/co-written only)
    if not is_user_written:
        if has_multi_cast and len(scenes) >= 8:
            ratio = dialogue_scenes / len(scenes)
            if ratio < min_dialogue_ratio:
                warnings.append(
                    f"Episode [DIALOGUE-RATIO]: only {dialogue_scenes}/{len(scenes)} scenes ({ratio:.0%}) "
                    f"use non-narrator speakers (target >= {min_dialogue_ratio:.0%} for lively multi-character episodes)"
                )
        if len(scene_word_counts) >= 10:
            mean_w = sum(scene_word_counts) / len(scene_word_counts)
            var_w = sum((w - mean_w) ** 2 for w in scene_word_counts) / len(scene_word_counts)
            if (var_w ** 0.5) < 2.2:
                warnings.append(
                    f"Episode [CADENCE-FLATLINE]: spoken word-count stdev is {var_w ** 0.5:.2f} (<2.2); "
                    "vary short reactive/quiet beats against longer beats for natural musical rhythm"
                )
        for spk, (n_lines, n_contr, n_uncontr) in speaker_contraction_stats.items():
            if n_lines >= 5 and n_uncontr >= 3 and n_uncontr > n_contr:
                warnings.append(
                    f"Episode [LOW-CONTRACTIONS]: speaker '{spk}' has {n_uncontr} uncontracted forms vs "
                    f"{n_contr} contractions across {n_lines} lines (use contractions for natural speech, "
                    "or set formalRegister: true in story_config.json)"
                )

        # Deterministic Gate 0 checks migrated from story-critic (zero LLM tokens):
        # 1. Breathing-room / quiet contrast beats
        if len(scene_word_counts) >= 14 and not any(w <= 6 for w in scene_word_counts):
            warnings.append(
                "Episode [BREATHING-ROOM-MISSING]: 0 quiet/short contrast beats (<=6 spoken words) across "
                f"{len(scene_word_counts)} scenes; plant 1-2 short holds after intense spikes"
            )

        # 2. Caption-duplicating-atomicAction heuristic
        _stop = {"the", "and", "that", "with", "from", "into", "onto", "over", "under", "their", "there", "this", "while", "about", "around"}
        for sc in scenes:
            vs = sc.get("visualSpec") if isinstance(sc.get("visualSpec"), dict) else None
            act = str((vs or {}).get("atomicAction") or "").strip()
            txt = str(sc.get("text") or "").strip()
            if act and txt:
                act_w = {w for w in re.findall(r"[a-z]{5,}", act.lower()) if w not in _stop}
                txt_w = {w for w in re.findall(r"[a-z]{5,}", txt.lower()) if w not in _stop}
                if len(txt_w) >= 4 and len(act_w & txt_w) / len(txt_w) >= 0.65:
                    warnings.append(
                        f"Scene {int(sc.get('scene', 0)):02d} [CAPTION-DUP-ACTION]: spoken text heavily overlaps "
                        "visualSpec.atomicAction (aim for audio-visual counterpoint instead of captioning the image)"
                    )

        # 3. Vocative name-stuffing in dialogue
        char_names = [
            str(ch.get("id", "")).replace("_", " ").strip()
            for ch in (cfg.get("anchors") or {}).get("characters", []) or []
            if isinstance(ch, dict) and len(str(ch.get("id", "")).strip()) >= 3
        ]
        if char_names and dialogue_scenes >= 6:
            voc_pat = re.compile(
                r"(?:^|[,.!?]\s+)(?:" + "|".join(re.escape(n) for n in char_names) + r")\s*[,!?]",
                re.IGNORECASE,
            )
            voc_hits = sum(
                1
                for sc in scenes
                if str(sc.get("speaker") or "narrator").strip().lower() != "narrator"
                and voc_pat.search(str(sc.get("text") or ""))
            )
            if voc_hits / dialogue_scenes >= 0.40:
                warnings.append(
                    f"Episode [VOCATIVE-STUFFING]: {voc_hits}/{dialogue_scenes} dialogue lines ({voc_hits / dialogue_scenes:.0%}) "
                    "address characters by name; trim repetitive face-to-face name-calling"
                )

    return errors, warnings


def main() -> None:
    parser = argparse.ArgumentParser(description="Lint episode.json for IP safety, plates, anchors, and TTS hygiene")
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
