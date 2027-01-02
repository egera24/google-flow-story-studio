---
name: flow-story-init
description: Initialize a new Google Flow visual story project from scratch: scaffold folder structure, automatically populate story_config.json from the user's idea or notes, and lock canonical Character, Key Prop, and Location anchors in Google Flow before Episode 1. Use when the user wants to start a new Google Flow story project or set up anchors for a series.
---

# Flow Story Init — Project & Anchor Bootstrapper (v6)

Use this skill whenever the user wants to start a brand-new Google Flow visual story project (or migrate an existing story folder into `google-flow-story-studio` `v6`).

## Step 1 — Gather Minimal Creative Brief & Size the Series (Story-First)
If the user hasn't already provided them, ask concisely for:
1. **Series / Project Title** and short premise (or their own story notes/outline).
2. **Visual Style** (pure descriptive style phrase, zero trademarked studio/franchise names) and target episode count.
3. **Google Flow Projects (Hub-and-Spoke, Permanent Storage):** Either let the `browser` subagent create them automatically or paste existing URLs for:
   - Permanent Story Anchor Library: `STORY | <STORY-SLUG> | 00-LIB`
   - Permanent Season Production Project: `STORY | <STORY-SLUG> | S<NN>`
4. **Authoring Preference:** AI-written scripts, user-written scripts, or co-written.

## Step 2 — Scaffold Project Directory
```powershell
python "<plugin_dir>/scripts/scaffold_project.py" "<project_dir>" --title "<Series Title>" --season 1 --episodes <N>
python "<plugin_dir>/scripts/telemetry_report.py" link-session "<project_dir>" --artifact-dir "<Artifact Directory Path>" --episode init --phase init
```

## Step 3 — Author Story Bible, Populate `story_config.json` (`v6` Schema), & Run Gate 0 Bible Audit
1. **Story Bible (`STORY_BIBLE.md`) & Initial `story_state.json`:** Draft act structure, per-episode beat blueprints, a **mandatory foreshadowed Finale Plot Twist** backed by 2–3 planted clues in `clueLedger`, and initial `characterStates`.
2. **Auto-Populate `story_config.json` (`v6`):**
   - **`flowSettings.resolutionPolicy`**: `{ "plates": "2k", "statePlates": "2k", "wideCropSources": "2k", "standardScenes": "1k", "maxCropUpscaleFactor": 1.5 }`.
   - **`qualityControl`**: Set `criticModelPreference` (`["Gemini Helium (High)", "Gemini Hydrogen (High)", "Gemini Carbon (High)", "pro"]`), strict cross-model rule (never `inherit`).
   - **`anchors.characters` & `anchors.props`**: Every recurring character and prop MUST set:
     - `isolatedStudioBg: true` (verified by `qa_media.py` outer-6% border CV sensor!)
     - `positiveSurfacePhrase` (positive-only surface/costume wording used by `compile_prompts.py`)
     - `scaleRuler` (concrete physical size relative to room/props)
     - `immutableTraits[]` and `forbiddenTraits[]` (evaluated strictly in Gate 1 QC, never emitted as negations in prompts) — **MUST include an explicit Face & Eye Style Lock** for every character (e.g., `"large white-sclera cartoon eyes with black outlines and dark pupils"` in `immutableTraits`, `"solid black dot eyes, split/mangled eyeballs, or off-model face"` in `forbiddenTraits`). Never write ambiguous facial-scar phrases like `"crack through eye"` (models interpret `"through"` literally and split the eyeball); always write `"thin hairline crack/scar on brow above and cheek below an intact unbroken eye"`.
     - `voiceFingerprint` (`cadence`, `neverSays`, `sampleLines`) for speaking characters
   - **`setMaps.<setId>`**:
     - Unified **`cameraZones.<zoneId>`** objects: `{ flowName, localImage, lightingMood, defaultShotScale, bakedProps[], inspectionRois[], visibleWalls[], occludedWalls[] }`. Every `cameraZone` used by any scene MUST have a real plate image on disk (`[ZONE-NO-PLATE]` fails closed).
     - Declarative **`invariants[]`**: `[{ id, appliesToZones[], question, checkType, expected, allowedWhenCropped[], severity }]` so Gate 1 QC is 100% story-agnostic.
     - Optional `floorplan` (`orientedProps`, `cameraPoses`) for 3D spatial geometry validation.
   - **`video.titleDesign` & `video.packaging`**: Choose the matching bundled OFL typography preset (`gothic_whimsy`, `prestige_drama`, `noir_mystery`, `scifi_clean`, `cozy_storybook`, `pulp_adventure`) for the story's genre/tone; leave `coldOpen.enabled: false`, `intro.defaultStyle: "title_over_scene1"`, `intro.pilotStyle: "micro_sting"`, and `outro.endScreenLayout: "right_card"` with empty `headlineText`/`ctaText` (palette derives automatically from `colorPalettes`).
3. **Gate 0 Story Bible Audit:** Invoke `story-critic` (cross-model critic) in Mode A before locking anchors.

## Step 4 — Lock Isolated Anchors & `2K` Empty Master Set Plates in `00-LIB` (BEFORE Episode 1!)
Delegate to `browser` subagent (`Model: "flash"`), using language-independent UI actions (Image-only mode, `16:9`, `Nano Banana 3`, `×1`, `0` video credits):
1. **Hub-and-Spoke Projects:** Record `00-LIB` via `flow_workspace.py set-library` and `S<NN>` via `flow_workspace.py set-production`. Never generate episode scenes inside `00-LIB`.
2. **Isolated Characters & Key Props (`1K`, inside `00-LIB`):** Generate 1 clean **isolated** anchor image on a **plain neutral studio backdrop** for each `CHAR_<Name>` and `PROP_<Name>` (never full-room action shots). Register them in Google Flow's **Characters** tab.
3. **Pixel-Aligned **`2K`** Empty Master Set Plates (inside `00-LIB`, Zero Characters):** Generate all primary `PLATE_S<NN>_*` Master Set Plates at **`2K`** resolution (`Nano Banana 3`, `16:9`, `2K`, `×1`, `0` video credits), deriving secondary angles directly from the single canon establishing Master Wide Plate (never chained off a drifted secondary plate). Rename and **Favorite** every plate.
   - **When to use 3D Blockout ("Spatial Cage") → 2-Reference Paint-Over:** Whenever a secondary camera angle requires strict architectural/fixture parity (exact door/window/panel/shelf counts, trim colors, proportions) or a specific camera pitch (e.g., elevated downward view onto a horizontal work surface, side-profile angle, or interior-container POV), define the set once in a declarative `assets/<set>_3d.json`, render the deterministic camera blockout via `python "<plugin_dir>/scripts/render_blockout.py" "<set_3d.json>" --camera <zone> --out <out.png>`, and attach **both** `[Master Wide Plate]` (style/textures/lighting) + `[3D Blockout PNG]` (exact geometry/angle/door counts) in `00-LIB`.
   - **Mandatory 3-Point New-Plate Structural Audit (Story-Agnostic, BEFORE using any new plate):** Compare the new plate side-by-side against the Master Wide Plate to verify: (1) **Fixture & Module Parity** (module counts, proportions, and material/color splits match), (2) **Camera Elevation vs. Beat Compatibility** (pitch clearly exposes target surfaces), and (3) **Foreground Staging Clearance** (unobstructed space for characters to stand/act without wall collisions or invented furniture). Record the verified `plateGeometryContract` on the `cameraZone` in `story_config.json`.
4. **Mandatory Blind Pass 0 Audit (BEFORE Episode 1):** Run `qa_media.py --mode images` (which verifies `isolatedStudioBg` on all `CHAR_*`/`PROP_*` anchors and renders split `1024×576` `_anchors_cast.jpg` and `_anchors_sets.jpg`), then invoke `continuity-inspector` (cross-model critic) blind with zero leading hints.
5. **Local Image Uploads, Browser Sandbox Handoff & `_trash/00_anchors/` Archiving:** Copy downloaded anchors into `<project_dir>/assets/anchors/` and record their paths + `flowName`s in `story_config.json`. Before deleting any rejected/superseded `00-LIB` anchor or plate render in Google Flow (or overwriting an existing local anchor/plate file), stash it into `<project_dir>/_trash/00_anchors/` via `python "<plugin_dir>/scripts/flow_trash.py" "<project_dir>" stash "<file.jpg>" --anchor "<flowName>" --action generate --resolution 2k --attempt <A> --reason flow_delete` so no paid renders are lost. Because built-in sandboxed browsers block file uploads on `flow.google.com`, upload local files (such as 3D blockout PNGs or custom reference photos) headlessly via `python "<plugin_dir>/scripts/flow_upload.py" --project-dir "<project_dir>" --target library <file1.png> [file2.png ...]` (on a new machine, run `--login` once to save the persistent Chrome session in `~/.google-flow-story-studio/chrome-profile`).

## Step 4B — Voice Casting: Default Orpheus Presets vs. Custom Voice Anchors
Ask the user per speaking character whether to use an **Orpheus 3B** preset (`dan`, `zac`, `leo`, `leah`, `tara`, `jess`, `mia`, `zoe`) or a custom **Chatterbox-Turbo** voice anchor via `scripts/design_voice.py`.

Run `python "<plugin_dir>/scripts/flow_workspace.py" "<project_dir>" status` to confirm zero workspace errors before starting **`flow-episode-producer`**.
