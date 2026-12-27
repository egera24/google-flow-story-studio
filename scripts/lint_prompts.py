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


def lint_episode(project_dir: Path, ep_id: str) -> tuple[list[str], list[str]]:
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

    vstyle = cfg.get("visualStyle", {})
    forbidden = [k.lower() for k in vstyle.get("forbiddenKeywords", []) if k]
    risk_words = [k.lower() for k in vstyle.get("soloCloseupRiskWords", []) if k]

    qc_cfg = cfg.get("qualityControl", {})
    slop_phrases = [
        p.lower() for p in qc_cfg.get("bannedSlopPhrases", DEFAULT_SLOP_PHRASES) if p
    ]
    max_words_per_scene = int(qc_cfg.get("maxWordsPerScene", 28))
    min_dialogue_ratio = float(qc_cfg.get("minDialogueRatio", 0.35))
    has_multi_cast = len(cfg.get("anchors", {}).get("characters", [])) >= 2

    # Collect configured anchor IDs for optional attachment checks
    known_anchors: set[str] = set()
    for group in ("characters", "props", "locations"):
        for item in cfg.get("anchors", {}).get(group, []):
            if item.get("id"):
                known_anchors.add(item["id"])

    # Collect fixed left/right room geography locks from setMaps
    fixed_sides: dict[str, str] = {}
    for set_cfg in cfg.get("setMaps", {}).values():
        for prop_key, side in set_cfg.get("fixedSides", {}).items():
            if side in ("left", "right"):
                fixed_sides[prop_key.lower().replace("_", " ")] = side

    scenes = ep.get("scenes", [])
    if not scenes:
        errors.append("Episode has 0 scenes.")
        return errors, warnings

    dialogue_scenes = 0
    for sc in scenes:
        num = sc.get("scene", "?")
        text = sc.get("text", "")
        speaker = str(sc.get("speaker", "narrator")).strip().lower()
        if speaker and speaker != "narrator":
            dialogue_scenes += 1
        prompt = sc.get("prompt", "")
        anchors = sc.get("anchors", None)

        # 1. TTS Pronunciation Checks (ignore valid Orpheus emotion tags like <gasp>, <sigh>, <chuckle>)
        clean_tts_text = re.sub(r"<(?:gasp|sigh|chuckle|laugh|groan|sniffle|cough|yawn)>", "", text, flags=re.IGNORECASE)
        for pat, reason in TTS_BAD_PATTERNS:
            for m in pat.finditer(clean_tts_text):
                token = m.group(0)
                if token in TTS_CAPS_ALLOWLIST:
                    continue
                errors.append(f"Scene {num:02d} [TTS]: '{token}' -> {reason}")

        # 1b. Deterministic Anti-Slop & Animatic Pacing Checks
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

        # 2. Prompt IP-Safety & Style Checks (if prompt is present in episode.json)
        if prompt:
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
            for prop_phrase, expected_side in fixed_sides.items():
                wrong_side = "left" if expected_side == "right" else "right"
                # Flag patterns like "calendar on the left", "left wall calendar", "left-side calendar"
                # while ignoring relative prepositions like "to the left of the radio" (which places
                # *another* object left of the radio, keeping the radio itself on the right).
                pat_after = re.compile(rf"\b{re.escape(prop_phrase)}\b[^.;,]{{0,28}}\b{wrong_side}\b")
                pat_before = re.compile(
                    rf"\b{wrong_side}\b(?!\s+of\b)(?:\s+\w+){{0,3}}\s+{re.escape(prop_phrase)}\b"
                )
                if pat_after.search(p_low) or pat_before.search(p_low):
                    errors.append(
                        f"Scene {num:02d} [SET-GEOGRAPHY]: '{prop_phrase}' placed on '{wrong_side}', "
                        f"but setMaps locks it to '{expected_side}'"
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

        # 3. Anchor Attachment Validation (if scene declares anchors)
        if anchors is not None:
            if not isinstance(anchors, list) or len(anchors) == 0:
                warnings.append(f"Scene {num:02d} [ANCHORS]: empty anchors list")
            else:
                for aid in anchors:
                    if known_anchors and aid not in known_anchors:
                        errors.append(
                            f"Scene {num:02d} [ANCHORS]: unknown anchor id '{aid}' "
                            f"(not defined in story_config.json)"
                        )

    # Episode-level dialogue ratio check (for multi-character casts)
    if has_multi_cast and len(scenes) >= 8:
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
    args = parser.parse_args()

    project_dir = Path(args.project_dir).resolve()
    errors, warnings = lint_episode(project_dir, args.episode)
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
