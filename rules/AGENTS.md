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
- **Gate 0 — `story-critic` (Pre-Production, BEFORE Google Flow):** Run on Story Bibles during init (Mode A) and on **every** `episode.json` after `lint_prompts.py` and **before** generating any images — using **Mode B** for AI-written/co-written scripts (continuity/epistemic state, 3–5s pacing, `voiceFingerprint`, anti-slop; max 2 revision passes) and **Mode C (Read-Only, Zero-Rewrite Continuity Audit)** for user-written scripts (flags only objective timeline/epistemic/prop/staging discrepancies as margin notes for the author without ever rewriting their prose). Once approved, stamp `gate_ledger.py <project_dir> epXX record script_critic --pass`. Update `story_state.json` after each episode completes.
- **Gates 1 & 2 — Visual QC (After EVERY generation or regeneration batch):**
  1. Run `qa_media.py <project_dir> epXX --mode images` first (zero-cost decode, aspect/resolution, blank-frame, exact SHA-256 duplicate, and 64-bit `pHash` near-duplicate pre-check).
  2. Run BOTH bundled visual QC subagents in parallel before finalizing an episode:
     - **`continuity-inspector` (Gate 1 — Reference-Anchored Continuity & Physics):** Must read ALL local anchor images from `story_config.json` first, then check character silhouettes, prop hardware/counts, set geography, **surface-contact gravity** (no floating containers/props), **character footing/leverage** (no levitating/dangling limbs), and **relative scale**.
     - **`story-alignment-reviewer` (Gate 2 — Story & Staging Alignment):** Checks every frame side-by-side against its exact narration text as a first-time viewer (no confusing invisible POVs, exact narrated actions/props, mood match).
  3. Once Gates 1 & 2 pass with 0 Critical/High issues, stamp `gate_ledger.py <project_dir> epXX record visual_qc --pass`.
- **Gate 3 — Media QA (Audio & Exported Video) & Fail-Closed Gate Ledger:**
  1. After `generate_audio.py`, run `qa_media.py <project_dir> epXX --mode audio` (DSP silence/clipping/speaking-rate + default-ON `faster-whisper` `small.en` `int8` WER, literal emotion-tag leak, multi-word loop, and length-ratio checks + auto-builds `_qa_preview.mp3` & `_qa_preview_map.json`).
  2. **Always** invoke `media-qa-reviewer` (Mode A) in 1 single `read_file` (`AudioOptions`) call on `episodes/epXX/audio/_qa_preview.mp3` alongside `_qa_preview_map.json`, then stamp `gate_ledger.py <project_dir> epXX record audio_review --pass`.
  3. `export_video.py` enforces the fail-closed `episodes/epXX/gate_status.json` SHA-256 ledger automatically — if any upstream gate was skipped or an asset changed after QC, export blocks until re-verified.
  4. After `export_video.py`, run `qa_media.py <project_dir> epXX --mode video` (`ffprobe` + `loudnorm` + `blackdetect` + `vidstabdetect` jitter check + `.srt` check) and invoke `media-qa-reviewer` (Mode B) to watch/listen to the exported `.mp4` via `read_file` (`VideoOptions`).

## 4. User-Gated CPU Export & Gentle YouTube Audio
- **NEVER** run `export_video.py` automatically — wait for explicit user acceptance first because 1080p supersampled video encoding is CPU-intensive.
- Use true float32 sub-pixel bicubic Ken Burns motion (cosine ease-in/out, rock-steady `static` holds, zero `zoompan` integer shudder), no jarring oscillatory screen-shake, and **no harsh procedural SFX** (`gentle_music` or `narration_only`, mastered to YouTube's `-14 LUFS` standard).
