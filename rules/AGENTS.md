# Google Flow Story Studio — Active Production Guardrails

These rules apply **ONLY** when working inside a project containing `story_config.json` (or when the user explicitly asks to initialize, produce, or export a Google Flow visual story project). Ignore them on unrelated software projects.

## 1. Zero Video-Credit Discipline (Language-Independent)
- In Google Flow, **ALWAYS** use **Image-only mode** (the photo/image mode icon, never Video), `16:9` widescreen (or the aspect ratio in `story_config.json`), `1k` resolution, and `×1` output (`0` credits per image).
- Never assume a specific Google Flow UI language: refer to UI controls semantically (e.g., Image mode icon, `+` Ingredients/Assets picker → Characters / Images, warning/failed card → Delete/Trash action) so workflows succeed in English, Hungarian, German, or any UI locale.

## 2. Anchor-First, Master Set Plates & Zero-Cost Pre-Flight Gate
- Lock all canonical **Character**, **Key Prop**, and **Empty Master Set Plates** (wide, medium, and reverse-angle clean plates + `setMaps` left-to-right geography + `colorPalettes` HEX locks) in `story_config.json` and `assets/anchors/` **before** generating Episode 1.
- **Edit, Don't Re-Roll:** When a generated card is ~80% correct (right set/props, small hand or expression flaw), edit that card in Google Flow or chain from the previous approved frame instead of re-rolling from scratch.
- Before opening Google Flow for any episode, run `lint_prompts.py` against `story_config.json` + `episode.json` to catch forbidden IP keywords, solo-closeup IP-risk phrasing, **room-geography left/right contradictions**, missing anchor attachments, and TTS pronunciation traps.
- **2-Retry Cap:** If a Google Flow card fails (`Failed` / `Sikertelen` third-party IP filter), delete the failed card immediately and retry at most **2 times** using wider framing, a three-quarter angle, and calmer action phrasing. Never leave failed cards in the gallery.

## 3. Mandatory Four-Gate QC (Gate 0 Script + Gate 1 Continuity/Physics + Gate 2 Story Alignment + Gate 3 Media QA)
- **Strict Cross-Model Routing:** NEVER run QC subagents on the same model that wrote the story (`inherit` is forbidden for critics). Always invoke `story-critic`, `continuity-inspector`, `story-alignment-reviewer`, and `media-qa-reviewer` using `story_config.json -> qualityControl.criticModel` (default: **`Gemini Helium (High)`** when writing with Neon), falling back to `qualityControl.criticFallbackModel` (default: **`Gemini Hydrogen (High)`**) if the primary critic model is unavailable or matches the active writer.
- **Gate 0 — `story-critic` (Pre-Production, BEFORE Google Flow):** Run on Story Bibles during init and on every AI-written/co-written `episode.json` after `lint_prompts.py` and **before** generating any images. Audits continuity/epistemic state against `story_state.json`, episode splits/pacing (3–5s animatic beat rule), character `voiceFingerprint` distinctness, and anti-slop (max 2 revision passes). Update `story_state.json` after each episode completes.
- **Gates 1 & 2 — Visual QC (After EVERY generation or regeneration batch):** Run BOTH bundled visual QC subagents in parallel before finalizing an episode:
  1. **`continuity-inspector` (Gate 1 — Reference-Anchored Continuity & Physics):** Must read ALL local anchor images from `story_config.json` first, then check character silhouettes, prop hardware/counts, set geography, **surface-contact gravity** (no floating containers/props), **character footing/leverage** (no levitating/dangling limbs), and **relative scale**.
  2. **`story-alignment-reviewer` (Gate 2 — Story & Staging Alignment):** Checks every frame side-by-side against its exact narration text as a first-time viewer (no confusing invisible POVs, exact narrated actions/props, mood match).
- **Gate 3 — Media QA (Audio & Exported Video):**
  1. After `generate_audio.py`, run `qa_media.py <project_dir> epXX --mode audio` (DSP silence/clipping/speaking-rate + optional `--whisper` WER) and invoke `media-qa-reviewer` (Mode A) on flagged/concatenated audio if anomalies appear.
  2. After `export_video.py`, run `qa_media.py <project_dir> epXX --mode video` (`ffprobe` + `loudnorm` + `blackdetect` + `vidstabdetect` jitter check + `.srt` check) and invoke `media-qa-reviewer` (Mode B) to watch/listen to the exported `.mp4` via `read_file` (`VideoOptions`).

## 4. User-Gated CPU Export & Gentle YouTube Audio
- **NEVER** run `export_video.py` automatically — wait for explicit user acceptance first because 1080p supersampled video encoding is CPU-intensive.
- Use true float32 sub-pixel bicubic Ken Burns motion (cosine ease-in/out, rock-steady `static` holds, zero `zoompan` integer shudder), no jarring oscillatory screen-shake, and **no harsh procedural SFX** (`gentle_music` or `narration_only`, mastered to YouTube's `-14 LUFS` standard).
