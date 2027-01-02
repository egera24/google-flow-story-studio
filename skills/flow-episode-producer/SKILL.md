---
name: flow-episode-producer
description: End-to-end episode production runbook for Google Flow story projects: supports user-written, AI-written, or co-written scripts; compiles positive v6 prompts; runs zero-cost prompt & TTS linting; batch-generates images in Google Flow (selective 2K/1K, 0 video credits, Keep-Best + Single-Turn Edit); runs Two-Gate + Physics QC subagents; and generates free narration audio before pausing for user acceptance.
---

# Flow Episode Producer — End-to-End Episode Pipeline (v6)

Use this skill to produce any episode (`ep01`..`epNN`) inside a project configured with `story_config.json`.
At episode start, link the active session for token/rework telemetry (idempotent):
```powershell
python "<plugin_dir>/scripts/telemetry_report.py" link-session "<project_dir>" --artifact-dir "<Artifact Directory Path>" --episode epXX --phase produce
```

## Step 1 — Author or Ingest `episodes/epXX/episode.json` & Compile `v6` Prompts
1. Support user-written, AI-written (**3-Pass Ear-First Writers' Room**), or co-written scripts:
   - **Pass 1 — Write-Backwards Spine & Breathing Room:** Lock the cliffhanger/finale twist first -> midpoint turn -> 3-second Cold Open hook -> beat pacing curve. Target typical beats of **6–18 words** (~2–6s hold; hard warn `> 25` words, avoid 3+ consecutive `> 18`-word holds), and intentionally plant **1–2 quiet/contrast holds** (`3–6` spoken words or `0`-word visual holds) after intense spikes.
   - **Pass 2 — Visual-Audio Split, Oblique Subtext & Syntactic Voice Contrast:** Draft `visualSpec.atomicAction` *before* writing dialogue/narration so audio supplies **counterpoint, off-screen sensory context, motive, or irony** (never caption what is visibly drawn). Differentiate speakers by **syntax** (contraction habits, clause length, interruptions — opt out formal characters with `"formalRegister": true`), use concrete-object subtext instead of on-the-nose feelings, and never undercut a fresh tense/emotional turn with quip-stacking. Target ~50–60% dialogue when multiple characters are active.
   - **Pass 3 — Table-Read Ear Pass & Dual-Field `text` / `speechText` Contract:** Keep `text` spotless for YouTube `.srt` captions (zero tags). Populate `speechText` whenever TTS needs direction: spell out digits/currency/abbreviations, replace stacked `?!`/`!!`, chained em-dashes, and Orpheus ellipses (`...`) with crisp `.`/`,`/`?`/`!`, expand `1–2` word spoken utterances on Orpheus/Chatterbox into `>= 3–4` word breath units (or use a `0`-word silent hold), avoid hyphenated phonetic guides (engines replace intra-word `-` with space; use `"Kee rahn"` or `"Keerahn"`), and place at most **0–1 semantically matched paralinguistic tag per sentence** (`<gasp>`, `<sigh>`, `<chuckle>`, `<laugh>`, `<groan>`, `<sniffle>`, `<cough>`, `<yawn>`; Chatterbox-Turbo also supports `<sniff>`, `<shush>`, `<clear throat>`).
2. Populate structured `visualSpec` on scenes (`shotScale`, `cameraAngle`, `cameraZone`, optional `statePlateId`, `lightingMood`, `subjects[]`, `activeProps[]`, `atomicAction`, `surfaceContact`, `route`, `lockedSequence`) and declare any mid-episode `statePlates[]` when characters permanently enter a shared container/set.
   - **Plate-Honest Staging, Decoupled Angle Plates, Reach-Distance Grounding & 3D Blockout Paint-Over:** Honor each zone's `plateGeometryContract` in `story_config.json` (never place a character torso behind a wall-mounted fixture or invent a foreground table on an open-floor plate). **Reach-Distance & Elevation Grounding:** Whenever a character interacts with a fixed wall/shelf/counter fixture on a plate, stage them within physical arm's reach at matching body elevation (e.g., `"standing right beside the shelf with shoulders at shelf height"`) and explicitly identify *that exact existing plate fixture* — placing them across the room causes the model to invent a duplicate lower furniture/prop at waist height. **Baked Container/Zone Occupants:** Declare persistent crowds/contents inside containers or background zones in `cameraZones.<zone>.bakedOccupants[]` so `compile_prompts.py` auto-injects them and `lint_prompts.py` enforces `[BAKED-OCCUPANTS-MISSING]`. **Oriented Prop Side-Facing Lock:** When a camera looks parallel along a wall past an oriented prop (`floorplan.orientedProps` with `frontNormal` parallel to `look_vector`), explicitly lock its smooth/plain side panel facing the lens (never its front dial/screen/face). If a beat truly needs a new camera angle or elevated downward pitch (e.g., flat-lying objects on a horizontal work surface), generate a character-free `2K` Master Plate in `00-LIB` first — and whenever strict architectural/fixture parity or exact camera elevation is required (or if text-only 2D re-angling drifts on module counts/trim/pitch), render a color-coded 3D blockout PNG via `scripts/render_blockout.py`, upload it headlessly into `00-LIB` via `python "<plugin_dir>/scripts/flow_upload.py" --project-dir "<project_dir>" --target library <blockout.png>`, and run a **2-reference paint-over** (`[Master Wide Plate] + [3D Blockout PNG]`), passing the 3-point story-agnostic **New-Plate Structural Audit** (fixture/module parity, camera elevation, foreground staging clearance — including auditing tall foreground prop boxes so they don't spawn phantom wall pillars) before compositing characters onto it.
   - **IP-Filter, Relative-Scale, Prop-Proximity & Story-Context Hygiene:** Use pure visual craft terms in `promptPrefix` (no `"TV show"`/studio nouns) and visual descriptors in `promptAlias` for IP-sensitive characters. To prevent multi-reference "size bleed" (tiny characters ballooning to match full-size refs), express `scaleRuler` as **concrete in-frame visual ratios anchored to an adjacent landmark at the SAME depth plane** (e.g., `"smaller than an adult hand (~65% of hand length)"`, `"~35% of lower cabinet height"` in a background doorway vs. `"~1.2x radio width"` on a foreground shelf — NEVER anchor a distant background character's scale to a foreground prop, which causes 2D pixel-ratio bleed and inverted perspective). Keep `"not relative scale"` in the reference-role footer, and verify pixel ratios on 1:1 ROI crops. **Never violate story continuity** (e.g., lifeless characters must stay flat/motionless) to dodge a probabilistic post-generation IP block. For hands manipulating small/flexible props (scarves, strings, lids, paperclips), state both exact prop scale and direct fingertip contact at the attachment point (or stage the beat as *"just finished"* with empty hands admiring nearby) to prevent prop-stretching across spatial gaps.
3. **Compile deterministic positive-only prompts & attachment manifests (`≤ 4` refs, excluding `bakedProps`):**
   ```powershell
   "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/compile_prompts.py" "<project_dir>" epXX
   ```

## Step 2 — Mandatory Pre-Flight Lint & Gate 0 `story-critic` (BEFORE Google Flow)
1. **Run the deterministic `v6` linter:**
   ```powershell
   "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/lint_prompts.py" "<project_dir>" epXX
   ```
   Enforces zero-plate closure (`[ZONE-NO-PLATE]`), `≤ 4` attachment cap, zero redundant `bakedProps`, positive-only prompts (zero negation lists), `surfaceContact` + `scaleRuler`, `wide_2k_crop` pre-routing, and shot-grammar diversity.
2. **Run Gate 0 — `story-critic` Subagent** on a cross-model critic from `criticModelPreference` (never `inherit`), then stamp the ledger:
   ```powershell
   "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/gate_ledger.py" "<project_dir>" epXX record script_critic --pass --details "Gate 0 PASS"
   ```

## Step 3 — Selective `2K`/`1K` Pilot-First Batch Generation, Keep-Best & Local Edit
Delegate to **fresh ephemeral** `browser` subagents (`Model: "flash"`, max **10–12 items per worker**), targeting `STORY | <STORY-SLUG> | S<NN>` (NEVER `00-LIB`):
- **Selective `2K` / `1K` Resolution (`0` Video Credits, Image-Only Mode, `16:9`, `Nano Banana 3`, `×1`):**
  - Generate **Intra-Episode `statePlates`** and **`wide_2k_crop` source frames** at **`2K`**.
  - Generate standard single/two-shot episode scenes at **`1K`**.
  - When cropping locally from a `2K` wide render, use `scripts/crop_scene.py` (which fails closed at `> 1.5×` upscale).
- **3-Shot Pilot-First Workflow:** Before running a large episode batch, generate 3 representative pilot scenes (e.g., establishing, medium dialogue, and scale-sensitive action), run a fast `qa_media.py --mode images` + quick check, and lock prompt/attachment settings before launching the remaining batches.
- **Keep-Best Retention, Stash-Before-Delete (`_trash/`) & Telemetry:**
  - Always download and retain Candidate 1 locally before attempting any retry.
  - **Stash-Before-Delete & Stash-Before-Overwrite (`scripts/flow_trash.py`):** Before deleting any rejected/superseded *rendered* image card in Google Flow OR overwriting an existing local `scene_XX.jpg` / `_wide_2k_sources/*`, stash it in one command into `<project_dir>/_trash/<epXX>/` (collision-proof filename `S<NN>_<epXX>_s<Scene>_<action>_<res>_a<Attempt>_<ts>.<ext>` + `_trash/trash_index.jsonl`, zero manual organizing):
    ```powershell
    python "<plugin_dir>/scripts/flow_trash.py" "<project_dir>" stash "<file.jpg>" --episode epXX --scene <N> --action generate --resolution 1k --attempt <A> --reason flow_delete
    ```
    (Add `--copy` when snapshotting a live file without moving it.) **Never inspect, open, or run QC on `_trash/` images** — spend zero extra agent turns on them.
  - Log **every** generation, local edit, or crop attempt via `scripts/flow_telemetry.py log-attempt` (pass `--trigger {initial,ip_retry,auto_qc,human_review,creative_change}`, `--stage {single,stage_a,stage_b}`, `--escaped-defect` when fixing a post-QC human catch, and `--archived-path "<_trash/...>"` when stashed) into `episodes/<epXX>/generation_log.jsonl` **before** deleting pixel-less failed error cards (`ip_blocked`, `ui_error`) in Flow.
  - Never delete approved episode images or completed projects in Google Flow.
- **Google Flow Single-Turn Local Edit (Root Image Rule, Lossless PNG, Anchor Attachment, Alignment-Checked ROI Compositing & 2K Wide Faces):**
  - If a downloaded frame has strong composition, lighting, and scale but a localized **in-place** defect (e.g., stray torso dot, flipped notch side, stretched prop, minor mouth/prop scrap, missing baked crowd), route it to **Google Flow's single-turn image edit** (`action: "flow_local_edit"`) instead of full-frame regeneration. Avoid asking local edits to relocate limbs across the frame while locking the torso.
  - **Root Image Rule & Lossless PNG Staging (Anti-VAE Drift):** Never chain 2+ `flow_local_edit` passes on a `1K` image (`edit → edit → edit`), because every Flow edit re-encodes the entire frame through the VAE/latent space and smears untouched small faces on the opposite side of the frame. Cap chained 1K local edits to **max 1** (if a second fix is needed, branch back from the clean root image with both fixes combined, or use `scripts/composite_edit.py` to alignment-register and feather-paste ONLY the edited ROI box back onto the original crisp frame so untouched characters stay 100% bit-for-bit preserved). Always stage local-edit source uploads as **lossless PNG** (never re-uploaded JPEG, which amplifies compression ringing into muddy eyes).
  - **Attach `[Source Frame] + [CHAR_Anchor]` on Face/Identity Edits & Use `2K` for Small Wide-Shot Faces:** Whenever a `flow_local_edit` touches a character's face, eyes, or facial markings, ALWAYS attach **both** the lossless PNG source frame AND that character's canonical `CHAR_*` anchor (never source-only). For wide establishing shots containing small named characters (`< 60 px` head height at 1K), prefer `2K` generation (or `2K` local edit) so facial/eye geometry has enough pixel budget.
  - **`wide_2k_crop` Local Edit 2K Download & Gallery Selection:** When running a single-turn local edit on an existing `wide_2k_crop` source card, explicitly select **`2K`** at edit/download (`2K Original Size`, never default 1K) so downstream `crop_scene.py` stays within `≤ 1.5×` upscale, and retrieve the edited version (`V2`/`V3`) stacked on that same gallery card.
  - **Two-Stage Decoupled Composite for IP-Sensitive Characters:** When a complex plate/POV combines both a non-IP character and a foreground IP-sensitive character (hitting repeated post-generation IP blocks on direct 3-ref generation), split into two `1K` passes: **Stage A** (`[Plate] + [Non-IP Character]`, ~0% IP block rate) -> **Stage B** (single-turn local edit on Stage A + `[IP-Sensitive Character]` in rear or true-scale framing). Note that background-only local edits on cards already containing a large front-facing IP-sensitive character can still trigger the IP classifier — always retain the Keep-Best download first.
  - Before approving any generated or edited frame during interactive review, always inspect a **1:1 native-resolution ROI crop** of the active character/hand/prop zone (never judge micro-details from shrunk contact-sheet thumbnails alone).
- **Clean 5-Folder Episode Layout:** Keep `episodes/epXX/images/` strictly for final `scene_01..NN.jpg` frames, `episodes/epXX/audio/` strictly for `scene_01..NN.mp3`, `episodes/epXX/plates/` for `2K` intra-episode `statePlates`, `episodes/epXX/_wide_2k_sources/` for uncropped `2K` `wide_2k_crop` masters, and `episodes/epXX/_qa/` for all regenerable `qa_media.py` sheets/previews. Run `scripts/housekeep_episode.py <project_dir> epXX --mode organize` if any intermediate files drift out of place.
- **Lean Orchestrator:** Do **NOT** read raw individual scene JPGs in `MAIN` — only read contact/crop sheets in `_qa/` and JSON/Markdown reports.

## Step 4 — Signal QA Pre-Check + Parallel Cross-Model Dual-Gate QC
1. **Run deterministic `v6` image pre-check:**
   ```powershell
   "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/qa_media.py" "<project_dir>" epXX --mode images
   ```
   Verifies studio isolation on `CHAR_*`/`PROP_*`, mood-grouped Laplacian sharpness (`>= 0.30×` median) & `bpp` (`>= 0.45×` median), resolution parity, exact/near duplicates, renders split `1024×576` `_anchors_cast.jpg` & `_anchors_sets.jpg`, paginated contact sheets, per-zone multi-ROI `_detail_crops_<epXX>.jpg`, and auto-emits `_expected_facts_schema_<epXX>.json` (`schemaVersion: 2`).
2. **Launch BOTH visual QC subagents in parallel on 100% of scenes** using a cross-model critic from `criticModelPreference`:
   - **`continuity-inspector` (Gate 1):** Blind Pass 0 on `_anchors_cast.jpg` & `_anchors_sets.jpg` (`high`), Pass 1 on contact sheets + `_detail_crops` (`high`), Pass 2 in batches of 3–4 (`medium`/`high`) against `_expected_facts_schema_<epXX>.json` -> outputs `visual_facts.json` (`schemaVersion: 2`), `visual_qc_result.json` (`schemaVersion: 2`), and `QC_REPORT.md`.
   - **`story-alignment-reviewer` (Gate 2):** Inspects all scenes at `medium` res against narration & beat intensity -> outputs `alignment_facts.json` (`schemaVersion: 2`) and Markdown report.
3. **Verify facts & stamp hash-bound ledger:**
   ```powershell
   "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/qa_media.py" "<project_dir>" epXX --mode verify-facts
   "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/gate_ledger.py" "<project_dir>" epXX record visual_qc --pass --details "Gates 1 & 2 PASS" --report episodes/epXX/QC_REPORT.md --qc-json episodes/epXX/visual_qc_result.json
   ```
   Ensure `visual_qc_result.json` carries `schemaVersion: 2`, exact `images_sha256`, `anchors_sha256`, `facts_sha256`, `alignment_sha256`, and distinct `gate1_auditor_id`/`gate1_model` + `gate2_auditor_id`/`gate2_model`.

## Step 5 — Narration Audio (Gate 3A), Telemetry Summary, `story_state.json`, & Mandatory Pause
1. Because `audio_qa` and `audio_review` bind to `spoken_script` hash (decoupled from visual prompts), only regenerate audio or re-run Gate 3A if audio files or spoken text changed:
   ```powershell
   "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/generate_audio.py" "<project_dir>" epXX
   "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/qa_media.py" "<project_dir>" epXX --mode audio
   ```
   Then invoke `media-qa-reviewer` (Mode A, cross-model critic) on `_qa_preview.mp3` and record `audio_review --pass`.
2. Summarize telemetry & generate scorecard:
   ```powershell
   "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/flow_telemetry.py" "<project_dir>" epXX summarize
   python "<plugin_dir>/scripts/telemetry_report.py" report "<project_dir>" --scope episode --episode epXX --write
   "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/gate_ledger.py" "<project_dir>" epXX check --stage export
   ```
3. Update `story_state.json`, present `qa_metrics.json` & `TELEMETRY_SCORECARD.md` (First-Pass Rate, Edit Rescue Rate, Token/Cache Efficiency, Top Bottlenecks), and **STOP / PAUSE before `export_video.py`** for explicit user approval and audio mode choice (`gentle_music` or `narration_only`).
