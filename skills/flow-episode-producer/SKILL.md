---
name: flow-episode-producer
description: End-to-end episode production runbook for Google Flow story projects: supports user-written, AI-written, or co-written scripts; runs zero-cost prompt & TTS linting; batch-generates images in Google Flow (language-independent, 0 video credits, 2-retry cap); runs Two-Gate + Physics QC subagents; and generates free narration audio before pausing for user acceptance.
---

# Flow Episode Producer — End-to-End Episode Pipeline

Use this skill to produce any episode (`ep01`..`epNN`) inside a project configured with `story_config.json`.

## Step 1 — Author or Ingest `episodes/epXX/episode.json`
Support all three authoring modes seamlessly:
- **User-Written:** If the user supplies `story.md`, `.txt`, or pasted story text, preserve their exact narration word-for-word and structure it into ~25–32 visual scenes in `episodes/epXX/episode.json`.
- **AI-Written / Co-Written (3-Pass Write-Backwards Writers' Room):**
  1. **Pass 1 — State Load & Backwards Beat Sheet:** Read `story_state.json`, the Story Bible, `story_config.json`, and (if `epXX > ep01`) the last 5 scenes of `ep(XX-1)/episode.json`. **Write backwards:** lock the episode's **Climax & Cliffhanger Payoff FIRST** (or, for the **final episode**, the **foreshadowed Finale Plot Twist** paying off the planted `clueLedger` clues), then the **0–15s Cold-Open Hook**, then connect the 4-beat arc (*Cold Open → Escalation → Midpoint Turn → Climax/Cliffhanger or Finale Twist*) + any due clues from `story_state.json -> clueLedger`. Cut filler beats before drafting.
  2. **Pass 2 — Audio-First Script Draft:** Draft spoken dialogue & narration *before* image prompts, obeying every character's `voiceFingerprint` (`cadence`, `neverSays`, `sampleLines`).
  3. **Pass 3 — Visual Staging (`episode.json`):** Convert each spoken beat into a stageable single-frame scene with `scene`, `title`, `speaker`, `mood`, `camera`, `image`, `audio`, `text`, `anchors`, and `prompt`.

### Entertainment, Animatic Pacing & Spoken-Script Craft (for AI-Written / Co-Written Scripts)
*(Never override a user-written script — apply these rules when drafting or polishing scripts for maximum YouTube retention:)*
- **3–5 Second Still-Frame Beat Rule:** Keep most scenes to **~8–22 spoken words** (~3–6 seconds) so static drawings never drag; split longer monologues across expression/angle shifts.
- **Dialogue-First Casting:** With multi-character TTS (**Orpheus 3B** preset voices + optional **Chatterbox-Turbo** custom voice anchors), aim for **~50–60% lively character dialogue/reactions** and **~40–50% tight narration** — characters arguing, panicking, or scheming beats a narrator summarizing them.
- **Show, Don't Tell (Zero Redundancy & Zero Trait Repetition):** Let the artwork show props, poses, and lighting; use narration for **subtext, sensory details (sound/smell), irony, and inner thoughts**. Never read the character sheet aloud, and never describe the same recurring visual trait (e.g., glasses, scarf, head chip) more than once in an episode unless it actively changes.
- **Human Storytelling Cadence (No AI-Telegraph Lists):** Even while keeping scenes concise (`~8–22` words), write flowing read-aloud storytelling sentences with varied rhythm (*burstiness*) — never choppy 3-word bullet lists (*"The lights died. The radio stopped. Shadows grew."*). Give every newly introduced major character a visible entrance/emergence beat before foreground dialogue.
- **Hard-Cut Endings & Anti-Slop:** Never end scenes or episodes with a tidy moral/philosophical wrap-up (*"And in that moment, he realized..."*). Hard-cut on an action, sharp dialogue, or unanswered question. Avoid stock LLM clichés (`qualityControl.bannedSlopPhrases`).
- **Micro-Hooks Every 60–90 Seconds:** Plant a mini-mystery, twist, or escalating obstacle every Act beat; end every non-final episode on a sharp cliffhanger, and deliver the Story Bible's foreshadowed finale plot twist in the final episode.
- **Inline Emotion Tags (Orpheus 3B & Chatterbox-Turbo):** Sprinkle natural inline emotion tags into `"speechText"` (or `"text"` — `export_video.py` strips them automatically from `.srt` subtitles, and `chatterbox_bridge.py` auto-maps `<tag>` → `[tag]` for custom voices): `<gasp>`, `<sigh>`, `<chuckle>`, `<laugh>`, `<groan>`, `<sniffle>`, `<cough>`, `<yawn>` (e.g., `"<gasp> Wait—who turned off the sun?"`). Use sparingly (1 tag per emotional beat, never every line). Avoid ellipses (`...`) inside `speechText`, which can trigger awkward upward inflections.

## Step 2 — Mandatory Pre-Flight Lint & Gate 0 `story-critic` (BEFORE Google Flow)
1. **Run the deterministic linter first:**
   ```powershell
   "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/lint_prompts.py" "<project_dir>" epXX
   ```
   *(On macOS/Linux use `<plugin_dir>/.venv/bin/python`; add `--authoring-mode user_written` for user-written scripts to skip AI-slop/pacing nags.)*
   Fix every reported error (schema, speaker-cast mismatches, IP keywords, geography contradictions, anchor IDs, TTS traps) and review `[AI-SLOP]`, `[PACING]`, and `[DIALOGUE-RATIO]` warnings.
2. **Run Gate 0 — `story-critic` Subagent (ALL authoring modes):**
   Invoke `story-critic` using the first model in `story_config.json -> qualityControl.criticModelPreference` (or `criticModel` / `criticFallbackModel`) whose family differs from your active writer model. Never `inherit` the writer's model.
   - **AI-Written / Co-Written (`Mode B — Episode Script Audit`):** If verdict is `REVISE`, fix ONLY the flagged Blocking defects while preserving the lines listed under *"What Works (Preserve These!)"* (cap total revision loops at `qualityControl.maxScriptRevisionPasses`, default `2`).
   - **User-Written (`Mode C — Read-Only, Zero-Rewrite Continuity Audit`):** Audits **only** objective continuity (timeline handoff, `story_state.json` epistemic integrity, prop/blocking/set contradictions, and visual prompt stageability) with **zero prose rewrites**. If Mode C returns `AUTHOR_REVIEW`, present the margin-notes table to the user so they decide which items to edit surgically vs. keep as intentional choices.
   - Once Gate 0 passes (or the user confirms Mode C notes), stamp the fail-closed gate ledger:
     ```powershell
     "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/gate_ledger.py" "<project_dir>" epXX record script_critic --pass --details "Gate 0 PASS"
     ```

## Step 3 — Language-Independent Batch Generation in Google Flow (Hub-and-Spoke, Permanent Storage)
Delegate to **ephemeral** `browser` subagents (`Model: "flash"`), spawning a **fresh browser worker every 1–2 batches (max 12–16 scenes)** so browser context never balloons into repeated compactions, and using **language-independent UI actions** (works in English, Hungarian, or any locale):
- **Target Project (NEVER generate inside `00-LIB`):**
  - Open the season production project from `story_config.json -> flowWorkspace.productionProject.url` (`STORY | <STORY-SLUG> | S<NN>`, or `S<NN>-EP<MM>` if `projectGranularity == "per_episode"`). If starting a new season without a production URL yet, create and rename it to the canonical title from `flow_workspace.py status` and record its URL via `flow_workspace.py set-production`.
  - **Settings (verify via icons/labels in ANY UI language):** Image-only mode (photo icon, NEVER Video), aspect ratio from `story_config.json` (`16:9`), `Nano Banana 3`, `1k`, `×1` (`0` credits).
- **Wide-Plate-First, 1st-Fail Auto-Pivot & Local Crop Discipline (Anti-IP-Block):**
  - Pull canonical **Characters** (`CHAR_*`), **Props** (`PROP_*`), and Favorited **Master Set Plates** (`PLATE_S<NN>_*`) from **`STORY | <STORY-SLUG> | 00-LIB`** via the `+` Assets/Ingredients picker → project selector dropdown (`Select project` / localized equivalent) → `STORY | <STORY-SLUG> | 00-LIB`.
  - **Wide-Plate-First + Local Crop:** Tight night close-ups of IP-sensitive characters (`medium_*_night` + solo character, or single-frame `"Edit the attached..."` chains) trigger Google Flow's third-party IP filter 60–85% of the time, whereas **`Wide` Master Plates pass ~100%**. Default tense/night character scenes to **`PLATE_*_Wide` + 1 approved `S01` frame**, and whenever a tight close-up is needed, crop locally at zero credit cost via:
    ```powershell
    "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/crop_scene.py" "<wide_img>" "<out_img>" --box x1,y1,x2,y2
    ```
  - **1st-Fail Auto-Pivot (Stop Blind Retries):** Never burn 2 blind `Újra` retries on the exact same tight attachment pair. On the **1st** `Sikertelen` / third-party filter error, immediately delete the failed card and **swap the attachment to the `Wide` Master Plate + approved scene frame** before retrying (still respecting the 2-retry cap).
  - **Intra-Episode State Plates (Persistent Container Cast):** Whenever named characters permanently enter a shared container mid-episode (e.g., Crumb & Meringue stepping forward in EP02 S03), promote that approved frame as an intra-episode base (`PLATE_EP<MM>_PostS<NN>`) inside `S<NN>` and attach it to subsequent scenes instead of reverting to the empty/generic `00-LIB` plate.
  - **Consolidated Browser Actions & Lean Orchestrator:** Instruct browser workers to batch submit/poll/download steps cleanly (minimizing per-click screenshot turns). Keep the main orchestrator lean: **do NOT read raw individual scene JPGs in `MAIN`** (let Gate 1/2 subagents inspect images; `MAIN` reads only compact JSON/Markdown reports and at most 1 contact sheet) and call `update_focus` only on major phase transitions.
- **2-Retry Cap & Non-Destructive Hygiene:** If a card fails with a warning/third-party filter block (`Failed` / localized equivalent), immediately delete that failed card via the trash/delete action (`Move to trash` / `Delete` / localized equivalent). Retry at most **2 times** with wider three-quarter framing and calmer wording. Leave `0` failed error cards in the gallery, and **NEVER delete approved episode images or completed projects from Google Flow** (optionally organize episodes into `EP<MM>_<Episode-Slug>` Collections inside `S<NN>`).
- **Browser Sandbox Staging:** If uploading a local frame or Master Set Plate not already in Google Flow's cloud picker, stage a copy at `<Artifact Directory Path>/browser_sandbox/uploads/<filename>` before calling `browser` (remember `uploads/` clears after each subagent turn). Copy all downloaded images from the browser download sandbox into `episodes/epXX/images/scene_01.jpg` .. `scene_NN.jpg`.

## Step 4 — Deterministic Image Pre-Check + Mandatory Two-Gate Visual QC (Parallel)
1. **Run the zero-cost deterministic image pre-check first:**
   ```powershell
   "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/qa_media.py" "<project_dir>" epXX --mode images
   ```
   Catches corrupt downloads, wrong aspect ratio/resolution, blank/solid frames, exact SHA-256 duplicate downloads, anchor-copy duplicates, and `pHash` near-duplicates, **auto-renders `_anchors_sheet.jpg` and `_contact_sheet_epXX.jpg`**, and stamps `images_precheck` in `gate_status.json`. Fix any reported errors before proceeding.
2. **Launch BOTH bundled visual QC subagents in parallel on 100% of the episode's images** (passing `Model` from `story_config.json -> qualityControl.criticModel` when configured):
   - **`continuity-inspector` (Gate 1 — 3-Pass Hybrid Continuity & Physics):** Audits `_anchors_sheet.jpg` (Pass 0), `_contact_sheet_epXX.jpg` (Pass 1), and all scenes at `medium` resolution against their assigned `cameraZone` plate + `roomInvariants` (Pass 2), outputting `visual_facts.json` + `visual_qc_result.json` + Markdown report.
   - **`story-alignment-reviewer` (Gate 2 — Story & Staging):** Compares every frame side-by-side with its exact `episode.json` narration text as a first-time viewer (no confusing invisible POVs, exact narrated actions/props, mood match).
3. Save `episodes/epXX/visual_facts.json`, `episodes/epXX/visual_qc_result.json`, and `episodes/epXX/QC_REPORT.md`, then run deterministic fact verification:
   ```powershell
   "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/qa_media.py" "<project_dir>" epXX --mode verify-facts
   ```
4. Regenerate any Critical/High/Silhouette/Fact-Violating scenes, re-run `qa_media.py --mode images`, **re-invoke BOTH `continuity-inspector` (Gate 1) and `story-alignment-reviewer` (Gate 2) on the updated scenes (NEVER self-author `visual_facts.json` or `visual_qc_result.json` from the orchestrator!)**, record their real `gate1_auditor_id` and `gate2_auditor_id` UUIDs in `visual_qc_result.json`, re-run `verify-facts`, and stamp the fail-closed gate ledger:
   ```powershell
   "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/gate_ledger.py" "<project_dir>" epXX record visual_qc --pass --details "Gates 1 & 2 PASS" --report episodes/epXX/QC_REPORT.md --qc-json episodes/epXX/visual_qc_result.json
   ```

## Step 5 — Generate Free Narration Audio, Run Always-On Audio QA (Gate 3A), Update `story_state.json`, & Pause
1. Run the bundled audio generator (uses the plugin's `.venv` Python):
   ```powershell
   "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/generate_audio.py" "<project_dir>" epXX
   ```
   *(On macOS/Linux use `<plugin_dir>/.venv/bin/python`.)*
2. **Run Gate 3A — Deterministic Audio QA + Always-On Multimodal Audio Review:**
   ```powershell
   "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/qa_media.py" "<project_dir>" epXX --mode audio
   ```
   This runs DSP checks + **default-ON `faster-whisper` (`small.en` `int8`)** ASR verification (literal emotion-tag leaks, multi-word loops, length ratios, normalized WER with proper-noun `initial_prompt`), stamps `audio_qa`, and auto-generates `episodes/epXX/audio/_qa_preview.mp3` + `_qa_preview_map.json`.
   - Regenerate any scenes with Blocking errors (`--scenes N,M --force`) and re-run `qa_media.py --mode audio`.
   - **Always invoke `media-qa-reviewer` (Mode A)** using a cross-model critic from `criticModelPreference` to listen to `_qa_preview.mp3` in **1 single `read_file` (`AudioOptions`) call** with explicit `StartTime: 0, EndTime: <ceil(total_duration_sec * 1000) + 1000>` alongside `_qa_preview_map.json`. Once Mode A returns `PASS`, stamp the ledger:
     ```powershell
     "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/gate_ledger.py" "<project_dir>" epXX record audio_review --pass --details "Mode A PASS"
     ```
3. **Update `story_state.json`:** Record `epXX`'s 2–3 sentence summary, updated `characterStates` (locations, physical status, new knowledge), `propStates`, and `clueLedger` / `openLoops` transitions so `ep(XX+1)` starts with 100% continuity.

**STOP HERE AND PRESENT RESULTS TO THE USER.** Do **NOT** run `export_video.py` automatically — wait for explicit user acceptance (and their audio mode choice: `gentle_music` or `narration_only`) before starting CPU-heavy video encoding.
