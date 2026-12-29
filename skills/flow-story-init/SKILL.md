---
name: flow-story-init
description: Initialize a new Google Flow visual story project from scratch: scaffold folder structure, automatically populate story_config.json from the user's idea or notes, and lock canonical Character, Key Prop, and Location anchors in Google Flow before Episode 1. Use when the user wants to start a new Google Flow story project or set up anchors for a series.
---

# Flow Story Init — Project & Anchor Bootstrapper

Use this skill whenever the user wants to start a brand-new Google Flow visual story project (or migrate an existing story folder into `google-flow-story-studio`).

## Step 1 — Gather Minimal Creative Brief & Size the Series (Story-First)
If the user hasn't already provided them, ask concisely for:
1. **Series / Project Title** and short premise (or their own story notes/outline).
2. **Visual Style** (e.g., early-2000s 2D TV animation, 1990s anime, watercolor storybook, graphic novel) and target scope (if the user doesn't specify an episode count, recommend the **minimum episode count** that serves the premise without filler: e.g., 6–10 episodes for a tight mystery, 12–18 for a multi-location arc, 20–30 only when distinct episodic arcs + world zones justify it).
3. **Google Flow Projects (Hub-and-Spoke, Permanent Storage):** Either let the `browser` subagent create them automatically or paste existing URLs for:
   - Permanent Story Anchor Library: `STORY | <STORY-SLUG> | 00-LIB` (reused across all seasons of the story)
   - Permanent Season Production Project: `STORY | <STORY-SLUG> | S<NN>` (default `per_season`; optional `per_episode` uses `STORY | <STORY-SLUG> | S<NN>-EP<MM>`)
4. **Authoring Preference:** AI-written scripts, user-written scripts (user provides exact text), or co-written.

## Step 2 — Scaffold Project Directory
Locate the bundled `scaffold_project.py` inside this plugin's `scripts/` directory (next to `skills/`):
```powershell
python "<plugin_dir>/scripts/scaffold_project.py" "<project_dir>" --title "<Series Title>" --season 1 --episodes <N>
```
This creates:
- `story_config.json` (pre-populated with canonical `flowWorkspace` titles: `STORY | <SLUG> | 00-LIB` and `STORY | <SLUG> | S01`)
- `season_manifest.json`
- `story_state.json` (persistent world-state, character knowledge, prop states, and clue ledger)
- `assets/anchors/`
- `episodes/ep01/` .. `episodes/epNN/` (`images/`, `audio/`)
- `exports/`

## Step 3 — Author Story Bible, Populate `story_config.json`, & Run Gate 0 Bible Audit
1. **Story Bible (`STORY_BIBLE.md`) & Initial `story_state.json`:** For AI-written or co-written series, draft `STORY_BIBLE.md` containing:
   - Act structure & per-episode beat blueprints (each episode's goal, midpoint turn, and exact cliffhanger handoff into the next episode)
   - **Mandatory Finale Plot Twist:** Define a genuine end-of-story plot twist for the final episode (a reveal or reversal that reframes earlier events, motives, or stakes) backed by **at least 2–3 foreshadowed clues** seeded across earlier episodes.
   - **Clue & Payoff Ledger** (seeded into `story_state.json -> clueLedger` with `plantedIn` and `targetPayoff`, including every clue supporting the finale plot twist)
   - **Initial `characterStates`** (starting location, knowledge, and relationships in `story_state.json`)
2. **Auto-Populate `story_config.json`:**
   - **`qualityControl`**: Set `criticModelPreference` to `["Gemini Helium (High)", "Gemini Hydrogen (High)", "Gemini Carbon (High)", "pro"]` (strict cross-model rule: always pick the first model whose family differs from the active writer model — never `inherit`), plus `maxScriptRevisionPasses: 2`, `maxWordsPerScene: 25`, and `bannedSlopPhrases`.
   - **`visualStyle.promptPrefix`** & **`forbiddenKeywords`**: Pure descriptive style phrase with **zero trademarked studio/franchise names**.
   - **`anchors.characters`**: Every recurring character with `silhouetteLock`, IP-safe `promptAlias`, AND a **`voiceFingerprint`** (`cadence`, `neverSays`, and 1–2 canonical `sampleLines` to prevent homogeneous AI voices).
   - **`anchors.props`**: Every recurring container, vehicle, weapon, or central prop with a `continuityLock`.
   - **`anchors.locations` & `setMaps`**: Primary day/night sets with `layoutLock`, strict `leftToRight`, `fixedSides`, `roomInvariants`, **`floorplan`** (2D wall-compass `northWall`/`eastWall`/`southWall`/`westWall` + camera azimuths so `reverse_angle` and `prep_counter` plates are 3D-consistent!), `detailCropRegions` (normalized `[x1,y1,x2,y2]` for auto-zoom QA strips), and `colorPalettes` (4–5 HEX codes per mood).
   - **`audio` & `video`**: Choose an appropriate voice cast and title/accent colors.
3. **Gate 0 Story Bible Audit (AI/Co-Written Series):** Invoke the **`story-critic`** subagent (using `Model` from `story_config.json -> qualityControl.criticModel`) in **Mode A (Story Bible Audit)** to check for filler episodes, a mandatory foreshadowed finale plot twist, broken clue payoffs, or weak voice contrast before locking anchors. Fix any Blocking defects, then show the Story Bible + `story_config.json` summary to the user for quick confirmation.

## Step 4 — Lock All Canonical Anchors & Empty Master Set Plates in `00-LIB` (BEFORE Episode 1!)
Delegate to the `browser` subagent (`Model: "flash"`), using **language-independent UI actions** (works in English, Hungarian, or any locale — Image-only mode icon, `16:9`, `Nano Banana 3`, `1k`, `×1`, `0 credits`):
1. **Create / Rename the Two Hub-and-Spoke Projects (Zero Swarming, Zero Deletion):**
   - **Permanent Anchor Library (`STORY | <STORY-SLUG> | 00-LIB`):** Create (or rename) the library project and record its URL via:
     ```powershell
     python "<plugin_dir>/scripts/flow_workspace.py" "<project_dir>" set-library "<LIBRARY_URL>"
     ```
   - **Permanent Season Production Project (`STORY | <STORY-SLUG> | S<NN>`):** Create (or rename) the season project and record its URL via:
     ```powershell
     python "<plugin_dir>/scripts/flow_workspace.py" "<project_dir>" set-production "<SEASON_URL>" --season <N>
     ```
   - **Hard Invariant:** NEVER generate episode scenes inside `00-LIB`. Keep `00-LIB` strictly for canonical Characters, Key Props, and Master Set Plates (~10–25 items across all seasons).
2. **Characters & Key Props (inside `00-LIB`):** Generate 1 clean **isolated** anchor image on a neutral background for each **Character** and **Key Prop** in `story_config.json` (**NEVER** point a `characters[*].localImage` at a full-room action shot). Register them permanently in Google Flow's **Characters** tab (`+` menu → Create Character → Add from project) using consequent ASCII names:
   - Characters: `CHAR_<Name>` (e.g., `CHAR_Steve_v2`, `CHAR_Crumb`, `CHAR_Aunt_Clara`)
   - Key Props: `PROP_<Name>` (e.g., `PROP_Glass_Jar`)
3. **Pixel-Aligned Multi-Angle Empty Master Set Plates (inside `00-LIB`, Zero Characters):** For each primary location, generate **3–5 empty, character-free Master Set Plates** derived from the **same** master establishing shot (re-light Day ↔ Night from one master so walls, shelf height, upper shelves, calendars, radios, doors, sinks, and windows stay 100% pixel-aligned):
   - **Wide Establishing (Day & Night):** Full room/shelf showing the complete `leftToRight` blueprint and `roomInvariants`.
   - **Medium Action Plate (Day & Night):** Tighter mid-shot derived directly from the Wide plate (preserving populated neighboring containers and upper-shelf edges).
   - **Reverse Angle Plate (Day & Night):** Looking *out* from the main shelf/area toward the opposite wall/window/doorway (prevents hallucinated backgrounds or duplicate sinks!).
   - **Rename & Favorite Every Plate:** Immediately use the card's **Rename** action to name each plate `PLATE_S<NN>_<Location>_<Variant>` and mark it **Favorite** so it floats to the top in the `+` Assets/Ingredients picker.
4. **Mandatory Pass 0 Cross-Anchor Sheet Audit (BEFORE Episode 1):** Visually inspect all anchors and Master Set Plates side-by-side (`MediaResolution: "medium"`) to verify zero contradictions between Day/Night/Medium/Reverse plates, zero impossible physics (e.g. indoor snow on windowsills), and zero unwanted traits. Never promote an unverified episode generation into `assets/style_anchors/`. Delete only failed generation error cards (`Failed` / localized equivalent).
5. **Browser Sandbox Handoff:** Copy downloaded anchor images from the `browser` subagent's download sandbox into `<project_dir>/assets/anchors/` and record their paths + canonical `flowName`s in `story_config.json` (`anchors` and `setMaps.*.masterPlates`). Whenever uploading a local file to Google Flow via `browser`, first stage it under `<Artifact Directory Path>/browser_sandbox/uploads/<filename>` (cleared automatically after each turn).

## Step 4B — Voice Casting: Default Orpheus Presets vs. Custom Voice Anchors (User Choice!)
Ask the user **per speaking character** whether they want:
- **Option 1 — Default Orpheus 3B Preset Voice** (`dan`, `zac`, `leo`, `leah`, `tara`, `jess`, `mia`, `zoe` — fast Vulkan GPU, native `<gasp>`/`<chuckle>`/`<sigh>`/`<laugh>` tags, zero extra setup), **OR**
- **Option 2 — Brand-New Custom Voice Anchor** (designed once with `Qwen3-TTS-1.7B-VoiceDesign` and spoken consistently across every episode by **Chatterbox-Turbo** in 1 stage with native inline emotion tags):
  1. Generate 2 candidate ~10s `.wav` anchors on GPU:
     ```powershell
     python "<plugin_dir>/scripts/design_voice.py" "<project_dir>" --character <char> --instruction "<voice description>" --text "<~30-word sample line>" --variants 2
     ```
  2. Present the clickable candidate `.wav` links so the user can audition them.
  3. Lock the winning anchor permanently into `assets/voice_anchors/<char>.wav` and `story_config.json -> audio.orpheusCast.<char>.voiceCloneRef`:
     ```powershell
     python "<plugin_dir>/scripts/design_voice.py" "<project_dir>" --character <char> --select assets/voice_anchors/candidates/<char>_v1.wav
     ```
  4. *(Anytime later, the user can ask to redesign a character's voice or revert to an Orpheus preset via `--use-default`.)*

Once all visual and voice anchors are locked and verified, run `python "<plugin_dir>/scripts/flow_workspace.py" "<project_dir>" status` to confirm zero workspace errors — the project is ready for **`flow-episode-producer`**.
