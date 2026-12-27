---
name: flow-youtube-exporter
description: Export any Google Flow Story Studio episode into a YouTube-ready 1080p MP4 video and broadcast-formatted SRT caption file locally via FFmpeg with 0 Google Flow video credits. Only run after explicit user acceptance.
---

# Flow YouTube Exporter — Zero-Credit 1080p MP4 + SRT Mastering

Use this skill **only after the user explicitly approves** exporting an episode to YouTube video.

## YouTube Storytelling Standards Built Into `export_video.py`
- **Opening Hook:** Optional 5–6s dramatic cold-open tease (3-shot montage + voice hook) → 2.2s slam title card (`--no-cold-open` disables it).
- **Zero-Jitter Visual Comfort:** Uses a **true float32 sub-pixel bicubic camera engine** (`torch.nn.functional.grid_sample` with NumPy float32 fallback, cosine ease-in/out, piped to FFmpeg) — eliminating FFmpeg `zoompan`'s integer-truncation pixel-shudder completely (`0.000 px` wobble), with rock-steady `static` holds and no jarring oscillatory screen-shake.
- **Clean, Gentle Audio (Zero Harsh SFX):** Removes buzzy/synthetic procedural SFX. Supports:
  - `--audio-mode gentle_music` *(default)*: crisp narration + whisper-soft low-passed (`1.4 kHz`), 2 kHz vocal-pocket EQ-carved, auto-ducked ambient music bed.
  - `--audio-mode narration_only`: pure mastered narration with zero music or SFX.
- **Broadcast Mastering:** 2-pass EBU R128 loudness normalization to YouTube's **`-14 LUFS`** integrated loudness with a true-peak limiter (`<= -0.3 dBTP`), `48 kHz` stereo AAC `192 kbps`.
- **Video Compatibility:** `1920×1080`, `30 fps`, H.264 High (`yuv420p`, `bt709` TV color range, `+faststart`).
- **YouTube End Screen & SEO Captions:** 7.5s blurred atmospheric cliffhanger card (*Next Episode* teaser with clear lower zones for YouTube End Screen elements) + broadcast-wrapped `.srt` file (max 42 chars/line, 2 lines/cue).

## Export Command
```powershell
python "<plugin_dir>/scripts/export_video.py" "<project_dir>" epXX --audio-mode gentle_music
```
Or pure narration:
```powershell
python "<plugin_dir>/scripts/export_video.py" "<project_dir>" epXX --audio-mode narration_only
```

## Post-Export Verification
After rendering finishes:
1. Run `ffprobe` to verify `1920×1080`, `yuv420p`, `bt709`, `30/1` fps, `48000 Hz` stereo AAC, and full duration (including the 7.5s End Screen).
2. Run FFmpeg `loudnorm` measurement pass to confirm integrated loudness ≈ `-14.0 LUFS` and no clipping.
3. Spot-check the title card and end-screen card frames with `read_file` and report the clickable `.mp4` and `.srt` paths to the user.
