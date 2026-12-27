---
name: flow-story-init
description: Initialize a new Google Flow visual story project from scratch: scaffold folder structure, automatically populate story_config.json from the user's idea or notes, and lock canonical Character, Key Prop, and Location anchors in Google Flow before Episode 1. Use when the user wants to start a new Google Flow story project or set up anchors for a series.
---

# Flow Story Init — Project & Anchor Bootstrapper

Use this skill whenever the user wants to start a brand-new Google Flow visual story project (or migrate an existing story folder into `google-flow-story-studio`).

## Step 1 — Gather Minimal Creative Brief
If the user hasn't already provided them, ask concisely for:
1. **Series / Project Title** and short premise (or their own story notes/outline).
2. **Visual Style** (e.g., early-2000s 2D TV animation, 1990s anime, watercolor storybook, graphic novel) and **Episode count**.
3. **Google Flow Project URL** (user creates an empty project at `https://flow.google.com` and pastes the URL).
4. **Authoring Preference:** AI-written scripts, user-written scripts (user provides exact text), or co-written.

## Step 2 — Scaffold Project Directory
Locate the bundled `scaffold_project.py` inside this plugin's `scripts/` directory (next to `skills/`):
```powershell
python "<plugin_dir>/scripts/scaffold_project.py" "<project_dir>" --title "<Series Title>" --episodes <N>
```
This creates:
- `story_config.json`
- `season_manifest.json`
- `assets/anchors/`
- `episodes/ep01/` .. `episodes/epNN/` (`images/`, `audio/`)
- `exports/`

## Step 3 — Auto-Populate `story_config.json` for User Review
Automatically fill out `<project_dir>/story_config.json` based on the user's premise and style:
- **`visualStyle.promptPrefix`**: Pure descriptive style phrase with **zero trademarked studio/franchise names**.
- **`visualStyle.forbiddenKeywords`**: Franchise/studio names that could trip Google Flow's third-party IP filter.
- **`anchors.characters`**: Every recurring character with a concrete `silhouetteLock` (exact body proportions, clothing, limb/hand anatomy, distinguishing marks) and an IP-safe `promptAlias`.
- **`anchors.props`**: Every recurring container, vehicle, weapon, or central prop with a `continuityLock` (exact shape, lid/hardware, empty/full states, surface contact).
- **`anchors.locations` & `setMaps`**: Primary day/night sets with `layoutLock`, strict machine-checkable `leftToRight` and `fixedSides` maps (e.g., `"calendar": "right"` so `lint_prompts.py` catches spatial contradictions), and `colorPalettes` (4–5 HEX codes per mood).
- **`audio` & `video`**: Choose an appropriate `edge-tts` voice and title/accent colors.

Show the populated `story_config.json` summary to the user and get quick confirmation before opening Google Flow.

## Step 4 — Lock All Canonical Anchors & Empty Master Set Plates (BEFORE Episode 1!)
Delegate to the `browser` subagent (`Model: "flash"`), using **language-independent UI actions** (Image-only mode icon, `16:9`, `Nano Banana 3`, `1k`, `×1`, `0 credits`):
1. **Characters & Key Props:** Generate 1 clean isolated anchor image for each **Character** and **Key Prop** in `story_config.json`. Register them permanently in Google Flow's **Characters / Assets** picker (`+` menu → Create Character → Add from project).
2. **Multi-Angle Empty Master Set Plates (Zero Characters):** For each primary location, generate **3–4 empty, character-free Master Set Plates** derived from the same master establishing shot (so every background prop — calendars, radios, doors, windows — stays locked in exact position):
   - **Wide Establishing (Day & Night):** Full room/shelf showing the complete `leftToRight` blueprint.
   - **Medium Action Plate:** Tighter mid-shot derived from the Wide plate (background props outside the crop stay cleanly off-frame).
   - **Reverse Angle Plate:** Looking *out* from the main shelf/area toward the opposite wall/window (prevents duplicate shelves appearing behind characters!).
3. Visually inspect every anchor and Master Set Plate via `read_file` to verify zero unwanted traits or duplicate props.
4. Save every anchor and Master Set Plate under `<project_dir>/assets/anchors/` and record their paths in `story_config.json` (`anchors` and `setMaps.*.masterPlates`).

Once all anchors are locked and verified, the project is ready for **`flow-episode-producer`**.
