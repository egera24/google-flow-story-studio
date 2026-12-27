# Google Flow Story Studio (Antigravity Plugin)

Turn any story idea — **written by you or co-written with AI** — into a visually consistent, YouTube-ready **1080p narrated animated episode** using **0 Google Flow video credits**.

Works in **any Google Flow UI language** (English, Hungarian, German, etc.) and runs portably on **Windows, macOS, and Linux**.

---

## What's Inside
- **Anchor-Locked Consistency (`story_config.json`)**: Lock canonical **Characters**, **Key Props**, and **Locations** in Google Flow *before* Episode 1 so shapes, outfits, hardware, and room layouts stay consistent.
- **Four-Gate Cross-Model Story, Visual & Media QC Subagents (`agents/`)** *(strict cross-model routing via `story_config.json -> qualityControl.criticModel` / `criticFallbackModel`, e.g., Neon writes → Helium critiques → Hydrogen fallback)*:
  - `story-critic` *(Gate 0 — Pre-Production)*: Audits Story Bibles and `episode.json` scripts **before** image generation using a behavioral-anchor rubric, `story_state.json` epistemic/world-state checks, character `voiceFingerprint` distinctness, and anti-slop / anti-sterilization guardrails.
  - `continuity-inspector` *(Gate 1 — Visual Continuity & Physics)*: Loads all local anchor images first, then audits every scene for character silhouettes, prop continuity, set geography, **surface-contact gravity** (no floating objects), **character footing/leverage**, and relative scale.
  - `story-alignment-reviewer` *(Gate 2 — Story & Staging Alignment)*: Checks every frame side-by-side against its exact narration text as a first-time viewer (catches confusing "invisible POV" shots, missing narrated actions/props, and mood mismatches).
  - `media-qa-reviewer` + `scripts/qa_media.py` *(Gate 3 — Audio & Exported Video QC)*: Deterministic DSP/speaking-rate/Whisper-WER audio checks + FFmpeg `vidstabdetect` jitter/`blackdetect`/`loudnorm`/`.srt` checks, paired with native multimodal audio & video playback review via `read_file`.
- **Persistent World-State Ledger (`story_state.json`)**: Tracks episode summaries, character locations/knowledge, prop states, and planted-clue payoffs across an entire season to prevent multi-episode "character amnesia."
- **Zero-Cost Pre-Flight Linter (`scripts/lint_prompts.py`)**: Catches IP-filter triggers, missing required anchor attachments, room-geography contradictions, TTS pronunciation traps (`Banzaiii`, `Shhh`, `Psst`, ALL-CAPS), stock AI-slop clichés, and still-frame pacing walls *before* generating images or audio.
- **Zero-Credit YouTube Video Exporter (`scripts/export_video.py`)**: Local FFmpeg renderer with 5s cold-open tease, zero-jitter `scale=5760:-2` Ken Burns motion (no jarring screen-shake), free `edge-tts` narration, gentle auto-ducked ambient music (no harsh procedural SFX), `-14 LUFS` YouTube loudness mastering, YouTube End Screen card, and broadcast `.srt` captions.

---

## Quick Install (2 Minutes)

### Prerequisites
- [Antigravity](https://antigravity.google) installed
- Signed into [Google Flow](https://flow.google.com) in your browser
- **Python 3.10+** and **FFmpeg** on your PATH

### 1. Clone or Download This Repo
```bash
git clone https://github.com/egera24/google-flow-story-studio.git
cd google-flow-story-studio
```

### 2. Run the 1-Click Installer
- **Windows (PowerShell):**
  ```powershell
  .\install.ps1
  ```
- **macOS / Linux:**
  ```bash
  bash install.sh
  ```

The installer copies the plugin into `~/.gemini/config/plugins/google-flow-story-studio/`, sets up an isolated Python `.venv` with `edge-tts`, and checks that `ffmpeg` is available.

---

## How to Use (3 Plain-English Prompts)

### Step 1 — Start a New Story Project
Open an empty folder in Antigravity and say:
> *"Start a new Google Flow story project about [your idea], 10 episodes, [visual style]."*

The agent activates **`flow-story-init`**, scaffolds the project, automatically fills out `story_config.json` for your review, and generates + locks your **Characters**, **Key Props**, and **Locations** in Google Flow before Episode 1 begins.

### Step 2 — Produce an Episode (AI-Written, User-Written, or Co-Written)
Say:
> *"Produce Episode 1"* — **or** paste your own script (`story.md` / `.txt`) and say *"Produce Episode 1 using my exact story text."*

The agent activates **`flow-episode-producer`** and automatically:
1. Creates `episodes/ep01/episode.json`
2. Runs `lint_prompts.py` (zero-cost IP + anchor + TTS check)
3. Generates all images in Google Flow (`Image-only`, `1k`, `×1`, `0 credits`, 2-retry cap, deletes failed cards)
4. Runs **both QC subagents** (`continuity-inspector` + `story-alignment-reviewer`) and fixes flagged scenes
5. Generates free narration audio (`generate_audio.py`) and **pauses for your review**.

### Step 3 — Export to YouTube 1080p MP4 + SRT
Once you approve the images, say:
> *"Export Episode 1 to YouTube video"* *(specify `gentle_music` or `narration_only`)*

Outputs `exports/<SERIES>_S01E01_<Title>.mp4` + `.srt`, ready to upload to YouTube.

---

## Updating Across Machines
After editing the plugin in your local git repo, re-run `.\install.ps1` (Windows) or `bash install.sh` (macOS/Linux) to sync the latest version into `~/.gemini/config/plugins/google-flow-story-studio/`.
