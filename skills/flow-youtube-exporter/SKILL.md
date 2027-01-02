---
name: flow-youtube-exporter
description: Export any Google Flow Story Studio episode into a YouTube-ready 1080p MP4 video and broadcast-formatted SRT caption file locally via FFmpeg with 0 Google Flow video credits. Only run after explicit user acceptance.
---

# Flow YouTube Exporter — Zero-Credit 1080p MP4 + SRT Mastering

Use this skill **only after the user explicitly approves** exporting an episode to YouTube video.

## YouTube Storytelling Standards Built Into `export_video.py`
- **Story-Dependent Modern Intro (Zero Auto-Spoilers):** Auto-spliced cold opens are **OFF by default** so episodes never spoil their own payoff. Intro adapts to `episodeType`: `title_over_scene1` *(default for Ep 02+, 0.0s dead air — restrained tracked title fades over Scene 1)*, `micro_sting` *(1.8s atmospheric plate card for Pilots / Standalones)*, or `cold_start` *(direct in-media-res)*.
- **Anti-Slop Bundled OFL Typography (`title_renderer.py`):** 2× supersampled RGBA overlays using 6 bundled open-source OFL font archetypes (`gothic_whimsy`, `prestige_drama`, `noir_mystery`, `scifi_clean`, `cozy_storybook`, `pulp_adventure`) with native lining numerals, soft directional scrims (zero black outlines), story-derived palettes from `colorPalettes`, and subtle film grain.
- **Zero-Jitter Visual Comfort:** Uses a **true float32 sub-pixel bicubic camera engine** (OpenGL 3.3 GPU shader via `moderngl`, with PyTorch CPU bicubic and NumPy CPU bilinear fallbacks, cosine ease-in/out, piped to FFmpeg) — eliminating FFmpeg `zoompan`'s integer-truncation pixel-shudder completely (`0.000 px` wobble), with rock-steady `static` holds and no jarring oscillatory screen-shake.
- **Clean, Gentle Audio (Zero Harsh SFX):** Removes buzzy/synthetic procedural SFX. Supports:
  - `--audio-mode gentle_music` *(default)*: crisp narration + whisper-soft low-passed (`1.4 kHz`), 2 kHz vocal-pocket EQ-carved, auto-ducked ambient music bed.
  - `--audio-mode narration_only`: pure mastered narration with zero music or SFX.
- **Broadcast Mastering:** 2-pass EBU R128 loudness normalization to YouTube's **`-14 LUFS`** integrated loudness with a true-peak limiter (`<= -0.3 dBTP`), `48 kHz` stereo AAC `192 kbps`.
- **Video Compatibility:** `1920×1080`, `30 fps`, H.264 High (`yuv420p`, `bt709` TV color range, `+faststart`).
- **Two-Beat Outro & YouTube Safe-Zone End Screen:** Beat 1 narrative landing (`1.4s` smash-cut to black on `cliffhanger`, or `1.5s` slow linger on `standard`) + Beat 2 living `slow-drift` asymmetric `right_card` End Screen (`7.5–8.0s`, or `10.5s` on `season_finale`) keeping `x:1140–1790, y:320–686` clean for YouTube's native Next Episode card & Subscribe badge, with zero hardcoded `"TO BE CONTINUED..."` or `"SUBSCRIBE..."` slop copy + broadcast-wrapped `.srt` file (max 42 chars/line, 2 lines/cue).

## Export Command
`export_video.py` automatically verifies the fail-closed SHA-256 ledger (`episodes/epXX/gate_status.json`) for `lint`, `images_precheck`, `visual_qc`, `audio_qa`, and `audio_review` before rendering, and aborts if any upstream asset changed since its last QC pass.

```powershell
python "<plugin_dir>/scripts/telemetry_report.py" link-session "<project_dir>" --artifact-dir "<Artifact Directory Path>" --episode epXX --phase export
"<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/export_video.py" "<project_dir>" epXX --audio-mode gentle_music
```
Or pure narration (on macOS/Linux use `<plugin_dir>/.venv/bin/python`):
```powershell
"<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/export_video.py" "<project_dir>" epXX --audio-mode narration_only
```

## Post-Export Verification (Gate 3B — Deterministic + Multimodal Video QA)
After rendering finishes:
1. Run deterministic Video & SRT QA:
   ```powershell
   "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/qa_media.py" "<project_dir>" epXX --mode video
   ```
   Verifies `1920×1080`, `yuv420p`, `bt709`, `30 fps`, `48 kHz` stereo AAC, integrated loudness ≈ `-14.0 LUFS` (`<= -0.2 dBTP`), zero unexpected black dropouts, zero `vidstabdetect` motion shake/jitter, and clean `.srt` captions.
2. Invoke **`media-qa-reviewer` (Gate 3B — Mode B)** using a cross-model critic from `qualityControl.criticModelPreference` (never `inherit`) to watch and listen to the **entire** exported `.mp4` via `read_file` (`VideoOptions` with explicit `StartTime: 0, EndTime: <duration_ms>` at `FPS: 1` for videos `<= 10 min` or `FPS: 0.5` if longer, plus an `8 FPS` 5-second motion spot-check) and confirm A/V sync, mix balance, and smooth motion.
3. Run ledger-safe episode housekeeping (optional `--mode clean-qa` to prune regenerable `_qa/` caches once `video_qa` passes):
   ```powershell
   "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/housekeep_episode.py" "<project_dir>" epXX --mode organize
   ```
4. Report the verified clickable `.mp4` and `.srt` paths to the user.
