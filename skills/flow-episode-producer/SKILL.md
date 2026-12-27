---
name: flow-episode-producer
description: End-to-end episode production runbook for Google Flow story projects: supports user-written, AI-written, or co-written scripts; runs zero-cost prompt & TTS linting; batch-generates images in Google Flow (language-independent, 0 video credits, 2-retry cap); runs Two-Gate + Physics QC subagents; and generates free narration audio before pausing for user acceptance.
---

# Flow Episode Producer — End-to-End Episode Pipeline

Use this skill to produce any episode (`ep01`..`epNN`) inside a project configured with `story_config.json`.

## Step 1 — Author or Ingest `episodes/epXX/episode.json`
Support all three authoring modes seamlessly:
- **User-Written:** If the user supplies `story.md`, `.txt`, or pasted story text, preserve their exact narration word-for-word and structure it into ~25–32 visual scenes in `episodes/epXX/episode.json`.
- **AI-Written:** Draft the episode scenes following the story bible and `story_config.json`, then confirm with the user if requested.
- **Co-Written:** Take the user's beats/dialogue, polish pacing & TTS hygiene, and add visual staging.

Each scene in `episode.json` should include:
- `scene` (1-based int), `title`, `speaker`, `mood` (`warm` / `cold` or custom), `camera` (`zoom-in`, `zoom-out`, `pan-left`, `pan-right`, `static`), `image` (`episodes/epXX/images/scene_NN.jpg`), `audio` (`episodes/epXX/audio/scene_NN.mp3`), `text` (TTS-friendly narration), and optionally `anchors` (list of anchor IDs from `story_config.json`) + `prompt`.

### Entertainment & Spoken-Script Craft (for AI-Written / Co-Written Scripts)
*(Never override a user-written script — apply these rules when drafting or polishing scripts for maximum YouTube entertainment:)*
- **Varied Rhythm & Contrast:** Mix flowing atmospheric sentences with crisp 3–6 word punches on reveals, scares, or jokes (avoid monotonous long walls of description OR choppy robot bullets).
- **Dialogue-First Casting:** With multi-character TTS (`kokoro` cast), aim for **~50–60% lively character dialogue/reactions** and **~40–50% tight narration** — characters arguing, panicking, or scheming is far more entertaining than a narrator summarizing them.
- **Show, Don't Over-Describe Visuals:** Let the artwork show props, outfits, and lighting; use narration for **subtext, sensory details (sound/smell), and inner thoughts**.
- **Micro-Hooks Every 60–90 Seconds:** Plant a mini-mystery, twist, or escalating obstacle every Act beat, and end every episode on a sharp cliffhanger.
- **Orpheus 3B Inline Emotion Tags (when `audio.engine == "orpheus"`):** Sprinkle natural inline emotion tags into `"speechText"` (or `"text"` — `export_video.py` strips them automatically from `.srt` subtitles): `<gasp>`, `<sigh>`, `<chuckle>`, `<laugh>`, `<groan>`, `<sniffle>`, `<cough>`, `<yawn>` (e.g., `"<gasp> Wait—who turned off the sun?"`). Use sparingly (1 tag per emotional beat, never every line).

## Step 2 — Mandatory Zero-Cost Pre-Flight Lint
Run the bundled linter BEFORE opening Google Flow:
```powershell
python "<plugin_dir>/scripts/lint_prompts.py" "<project_dir>" epXX
```
Fix every reported error:
- Forbidden IP keywords or ALL-CAPS prompt shouting
- Solo-closeup IP-risk phrasing (`screaming`, `panicking`, `trapped` → use 3/4 angles, wider shelf/room context, and calmer verbs like `startled`, `bracing`, `leaning`)
- Missing required character/prop anchor attachments
- TTS pronunciation traps (stretched letters like `Banzaiii`/`Shhh`, ALL-CAPS words, `Psst`/`Gah`, chained em-dashes)

## Step 3 — Language-Independent Batch Generation in Google Flow
Delegate to the `browser` subagent (`Model: "flash"`) in batches of **6–8 scenes**:
- **Settings (verify via icons/labels in ANY UI language):** Image-only mode (photo icon, NEVER Video), aspect ratio from `story_config.json` (`16:9`), `Nano Banana 3`, `1k`, `×1` (`0` credits).
- **Master Set Plate & Reference Discipline:**
  - Attach the matching **Empty Master Set Plate** (`wide`, `medium`, or `reverse_angle`) + ONLY the character & prop anchors needed for that shot via the `+` Assets/Ingredients picker (`Characters` / `Images`).
  - **Match Plate Framing to Subject Slot:** Never attach a center-slot prop plate (e.g., an empty center jar) when framing a different shelf/room position (e.g., a left-side jar), or Flow will swap the subject into the center slot and invert set geography. Instead, crop/chain from an approved wide or multi-prop shelf frame that preserves the exact left-to-right order.
  - **Avoid Bare Solo-Character + Prop IP Triggers:** When generating a solo character inside a prop, chain from an approved wider/medium scene frame rather than attaching only `[Character] + [Prop]` alone, and prefer natural lowercase phrasing (avoiding ALL-CAPS imperatives or words like `mouthless`).
  - Include `visualStyle.preservationSuffix` and the mood's `colorPalettes` HEX tokens so background architecture, wall props (e.g. calendars, radios), and colors never drift.
  - **Frame-Chaining:** For consecutive shots on the exact same camera angle (e.g., two dialogue beats in a row), attach the **previous approved scene** as the base image so background pixels stay 100% locked.
  - **Edit, Don't Re-Roll:** If a generated card is ~80% right (correct set, props, and colors, but wrong hand or expression), use Google Flow's card edit/modify workflow on that exact image instead of re-rolling from scratch.
- **2-Retry Cap & Cleanup:** If a card fails with a warning/third-party filter block (`Failed` / `Sikertelen`), immediately delete it via the trash/delete action (`Delete` / `Törlés`). Retry at most **2 times** with wider three-quarter framing and calmer wording. Leave `0` failed cards in the gallery.
- Copy downloaded images into `episodes/epXX/images/scene_01.jpg` .. `scene_NN.jpg`.

## Step 4 — Mandatory Two-Gate + Physics QC (Parallel)
Launch BOTH bundled QC subagents in parallel on **100% of the episode's images**:
1. **`continuity-inspector` (Gate 1 — Continuity & Physics):** Reads ALL local anchor images from `story_config.json` first, then checks character silhouettes, prop hardware/counts, set geography, surface-contact gravity (no floating objects), character footing/leverage, and relative scale.
2. **`story-alignment-reviewer` (Gate 2 — Story & Staging):** Compares every frame side-by-side with its exact `episode.json` narration text as a first-time viewer (no confusing invisible POVs, exact narrated actions/props, mood match).

Regenerate any Critical/High flagged scenes, re-verify them side-by-side against their canonical anchor images, and save the QC summary in `episodes/epXX/`.

## Step 5 — Generate Free Narration Audio & Pause for User Acceptance
Run the bundled `edge-tts` generator (uses the plugin's `.venv` Python):
```powershell
"<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/generate_audio.py" "<project_dir>" epXX
```
*(On macOS/Linux use `<plugin_dir>/.venv/bin/python`.)*

**STOP HERE AND PRESENT RESULTS TO THE USER.** Do **NOT** run `export_video.py` automatically — wait for explicit user acceptance (and their audio mode choice: `gentle_music` or `narration_only`) before starting CPU-heavy video encoding.
