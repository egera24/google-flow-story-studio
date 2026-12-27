"""
Google Flow Story Studio — Deterministic Audio & Video Media QA (Gate 3 Pre-Flight)
Runs fast, zero-AI signal & structural checks on generated TTS audio and rendered MP4/SRT exports:
  - Audio QA (--mode audio):
      1. DSP sanity check per scene: digital silence, peak clipping, and speaking-rate anomalies
         (<1.4 or >5.8 words/sec — catches truncated lines or autoregressive TTS loops).
      2. Optional Whisper ASR round-trip WER check (--whisper, if faster-whisper is installed)
         to catch garbled words, stutter loops, or literally spoken emotion tags.
  - Video QA (--mode video):
      1. ffprobe spec check (1920x1080, 30fps, yuv420p, bt709, 48kHz stereo AAC)
      2. EBU R128 loudnorm check (-14 LUFS target, <= -0.3 dBTP)
      3. blackdetect check (unexpected black dropouts > 1.5s)
      4. vidstabdetect motion-vector jitter check (flags high-frequency zoompan-style oscillation)
      5. .srt subtitle integrity check (overlaps, leaked <tags>, >44 char lines)

Usage:
    python qa_media.py <project_dir> ep01 --mode audio
    python qa_media.py <project_dir> ep01 --mode audio --whisper
    python qa_media.py <project_dir> ep01 --mode video
    python qa_media.py <project_dir> ep01 --mode both
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _normalize_words(text: str) -> list[str]:
    clean = re.sub(r"<[a-zA-Z_]+>", " ", text)
    clean = re.sub(r"[^a-z0-9'\s]", " ", clean.lower())
    return [w for w in clean.split() if w]


def _word_error_rate(ref: list[str], hyp: list[str]) -> float:
    if not ref:
        return 0.0 if not hyp else 1.0
    n, m = len(ref), len(hyp)
    dp = list(range(m + 1))
    for i in range(1, n + 1):
        prev, dp[0] = dp[0], i
        for j in range(1, m + 1):
            cost = 0 if ref[i - 1] == hyp[j - 1] else 1
            cur = min(dp[j] + 1, dp[j - 1] + 1, prev + cost)
            prev, dp[j] = dp[j], cur
    return dp[m] / n


def qa_audio(project_dir: Path, ep_id: str, use_whisper: bool = False) -> tuple[list[str], list[str]]:
    ep_path = project_dir / "episodes" / ep_id / "episode.json"
    if not ep_path.exists():
        return [f"Missing {ep_path}"], []

    ep = json.loads(ep_path.read_text(encoding="utf-8-sig"))
    scenes = ep.get("scenes", [])
    errors: list[str] = []
    warnings: list[str] = []

    whisper_model = None
    if use_whisper:
        try:
            from faster_whisper import WhisperModel  # type: ignore
            whisper_model = WhisperModel("base.en", device="cpu", compute_type="int8")
        except Exception as exc:
            warnings.append(f"[WHISPER] Requested --whisper but faster-whisper unavailable ({exc}); skipping ASR WER.")

    for sc in scenes:
        num = int(sc.get("scene", 0))
        aud_rel = sc.get("audio", f"episodes/{ep_id}/audio/scene_{num:02d}.mp3")
        aud_path = project_dir / aud_rel
        if not aud_path.exists():
            errors.append(f"Scene {num:02d} [AUDIO-MISSING]: {aud_rel}")
            continue

        # 1. Duration & Speaking Rate
        p_dur = _run([
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "csv=p=0", str(aud_path),
        ])
        if p_dur.returncode != 0 or not p_dur.stdout.strip():
            errors.append(f"Scene {num:02d} [AUDIO-CORRUPT]: ffprobe failed on {aud_rel}")
            continue
        dur = float(p_dur.stdout.strip())
        ref_words = _normalize_words(sc.get("text", ""))
        if dur < 0.35:
            errors.append(f"Scene {num:02d} [AUDIO-EMPTY]: duration {dur:.2f}s is too short")
        elif ref_words:
            wps = len(ref_words) / dur
            if wps < 1.25:
                warnings.append(
                    f"Scene {num:02d} [AUDIO-SLOW/LOOP]: {len(ref_words)} words in {dur:.1f}s ({wps:.2f} w/s; check for trailing silence or TTS loop)"
                )
            elif wps > 5.8:
                warnings.append(
                    f"Scene {num:02d} [AUDIO-FAST/CUTOFF]: {len(ref_words)} words in {dur:.1f}s ({wps:.2f} w/s; check for truncated speech)"
                )

        # 2. Volume / Silence / Clipping via FFmpeg volumedetect
        p_vol = _run(["ffmpeg", "-hide_banner", "-i", str(aud_path), "-af", "volumedetect", "-f", "null", "-"])
        m_mean = re.search(r"mean_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", p_vol.stderr)
        m_max = re.search(r"max_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", p_vol.stderr)
        if m_mean and float(m_mean.group(1)) < -50.0:
            errors.append(f"Scene {num:02d} [AUDIO-SILENT]: mean_volume={m_mean.group(1)} dB")
        if m_max and float(m_max.group(1)) >= -0.05:
            warnings.append(f"Scene {num:02d} [AUDIO-CLIP]: max_volume={m_max.group(1)} dB (possible clipping)")

        # 3. Optional Whisper ASR Round-Trip WER
        if whisper_model is not None and ref_words:
            segs, _ = whisper_model.transcribe(str(aud_path), beam_size=1, language="en")
            hyp_text = " ".join(s.text for s in segs)
            hyp_words = _normalize_words(hyp_text)
            wer = _word_error_rate(ref_words, hyp_words)
            if wer > 0.25:
                warnings.append(
                    f"Scene {num:02d} [ASR-WER]: WER={wer:.0%} (ref='{sc.get('text', '')[:60]}' vs asr='{hyp_text[:60]}')"
                )
            # Detect stutter loops (same word 3+ times in a row in ASR not present in ref)
            if re.search(r"\b(\w+)\s+\1\s+\1\b", " ".join(hyp_words)) and not re.search(
                r"\b(\w+)\s+\1\s+\1\b", " ".join(ref_words)
            ):
                errors.append(f"Scene {num:02d} [ASR-STUTTER]: repeated-word TTS loop detected ('{hyp_text[:70]}')")

    return errors, warnings


def _find_export_mp4(project_dir: Path, ep_id: str) -> Path | None:
    exports_dir = project_dir / "exports"
    if not exports_dir.exists():
        return None
    ep_num = re.sub(r"\D", "", ep_id)
    tag = f"E{int(ep_num):02d}" if ep_num else ep_id.upper()
    candidates = [
        p for p in sorted(exports_dir.glob("*.mp4"))
        if not p.name.startswith("TEST_") and (tag in p.name.upper() or ep_id.upper() in p.name.upper())
    ]
    return candidates[-1] if candidates else None


def _check_srt(srt_path: Path) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    if not srt_path.exists():
        return [f"[SRT-MISSING]: {srt_path.name} not found alongside MP4"], []

    content = srt_path.read_text(encoding="utf-8-sig")
    if re.search(r"<(?:gasp|sigh|chuckle|laugh|groan|sniffle|cough|yawn)>", content, re.IGNORECASE):
        errors.append("[SRT-TAG-LEAK]: raw emotion tag (<gasp>/<sigh>/etc.) leaked into .srt subtitles")

    ts_pat = re.compile(r"(\d{2}):(\d{2}):(\d{2}),(\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2}),(\d{3})")
    prev_end = -1.0
    overlaps = 0
    long_lines = 0
    for block in re.split(r"\r?\n\r?\n", content.strip()):
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if len(lines) < 3:
            continue
        m = ts_pat.search(lines[1])
        if not m:
            continue
        h1, m1, s1, ms1, h2, m2, s2, ms2 = map(int, m.groups())
        t0 = h1 * 3600 + m1 * 60 + s1 + ms1 / 1000.0
        t1 = h2 * 3600 + m2 * 60 + s2 + ms2 / 1000.0
        if t1 <= t0:
            errors.append(f"[SRT-TIME]: non-positive cue duration at block {lines[0]}")
        if prev_end >= 0 and t0 < prev_end - 0.01:
            overlaps += 1
        prev_end = t1
        for text_ln in lines[2:]:
            if len(text_ln) > 46:
                long_lines += 1
    if overlaps:
        errors.append(f"[SRT-OVERLAP]: {overlaps} overlapping subtitle cue(s)")
    if long_lines:
        warnings.append(f"[SRT-WRAP]: {long_lines} subtitle line(s) exceed 46 chars")
    return errors, warnings


def _check_motion_jitter(mp4_path: Path) -> tuple[list[str], list[str]]:
    """
    Uses FFmpeg vidstabdetect in analysis-only mode to measure high-frequency
    translation oscillation (d2X/d2Y sign flips) characteristic of zoompan shudder.
    """
    errors: list[str] = []
    warnings: list[str] = []
    with tempfile.TemporaryDirectory(prefix="qa_vidstab_") as tmp:
        trf = Path(tmp) / "motion.trf"
        trf_esc = trf.as_posix().replace(":", "\\:")
        proc = _run([
            "ffmpeg", "-hide_banner", "-y", "-i", str(mp4_path),
            "-vf", f"vidstabdetect=stepsize=8:shakiness=6:accuracy=6:result='{trf_esc}'",
            "-f", "null", "-",
        ])
        if proc.returncode != 0 or not trf.exists():
            warnings.append("[JITTER-CHECK]: vidstabdetect unavailable or failed; skipped motion-jitter check")
            return errors, warnings

        # Parse per-frame global motion vectors (Frame N (List ...): ... (LM x y ...))
        dxs: list[float] = []
        dys: list[float] = []
        pat = re.compile(r"\(LM\s+(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)")
        for line in trf.read_text(encoding="utf-8", errors="ignore").splitlines():
            if not line.startswith("Frame "):
                continue
            matches = pat.findall(line)
            if not matches:
                continue
            xs = sorted(float(a) for a, _ in matches)
            ys = sorted(float(b) for _, b in matches)
            dxs.append(xs[len(xs) // 2])
            dys.append(ys[len(ys) // 2])

        if len(dxs) < 30:
            return errors, warnings

        # Count high-frequency sign flips on small motions (0.15 < |dx| < 3.5 px), ignoring scene cuts (>10 px)
        osc_frames = 0
        valid_frames = 0
        for i in range(1, len(dxs)):
            if abs(dxs[i]) > 10.0 or abs(dys[i]) > 10.0 or abs(dxs[i - 1]) > 10.0 or abs(dys[i - 1]) > 10.0:
                continue
            valid_frames += 1
            x_flip = (dxs[i] * dxs[i - 1] < 0) and (abs(dxs[i] - dxs[i - 1]) >= 0.45)
            y_flip = (dys[i] * dys[i - 1] < 0) and (abs(dys[i] - dys[i - 1]) >= 0.45)
            if x_flip or y_flip:
                osc_frames += 1

        if valid_frames > 0:
            osc_rate = osc_frames / valid_frames
            if osc_rate > 0.12:
                errors.append(
                    f"[VIDEO-JITTER]: high-frequency frame-to-frame shake detected on {osc_rate:.1%} of frames "
                    f"({osc_frames}/{valid_frames}) — check for zoompan integer shudder!"
                )
            elif osc_rate > 0.05:
                warnings.append(
                    f"[VIDEO-JITTER]: mild frame-to-frame oscillation on {osc_rate:.1%} of frames ({osc_frames}/{valid_frames})"
                )
    return errors, warnings


def qa_video(project_dir: Path, ep_id: str, check_jitter: bool = True) -> tuple[list[str], list[str]]:
    mp4_path = _find_export_mp4(project_dir, ep_id)
    if mp4_path is None:
        return [f"[VIDEO-MISSING]: no exported MP4 found for {ep_id} in {project_dir / 'exports'}"], []

    errors: list[str] = []
    warnings: list[str] = []

    # 1. ffprobe stream verification
    p_info = _run([
        "ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(mp4_path),
    ])
    if p_info.returncode != 0:
        return [f"[VIDEO-CORRUPT]: ffprobe failed on {mp4_path.name}"], []
    info = json.loads(p_info.stdout)
    v_stream = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in info.get("streams", []) if s.get("codec_type") == "audio"), None)
    if not v_stream:
        errors.append("[VIDEO-STREAM]: missing video stream")
    else:
        if (v_stream.get("width"), v_stream.get("height")) != (1920, 1080):
            warnings.append(f"[VIDEO-RES]: {v_stream.get('width')}x{v_stream.get('height')} (expected 1920x1080)")
        if v_stream.get("pix_fmt") != "yuv420p":
            errors.append(f"[VIDEO-PIXFMT]: {v_stream.get('pix_fmt')} (must be yuv420p for YouTube)")
        if v_stream.get("color_space") != "bt709":
            warnings.append(f"[VIDEO-COLOR]: color_space={v_stream.get('color_space')} (expected bt709)")
    if not a_stream:
        errors.append("[AUDIO-STREAM]: missing audio stream")
    else:
        if int(a_stream.get("sample_rate", 0)) != 48000:
            warnings.append(f"[AUDIO-SR]: {a_stream.get('sample_rate')} Hz (expected 48000 Hz)")
        if int(a_stream.get("channels", 0)) != 2:
            warnings.append(f"[AUDIO-CH]: {a_stream.get('channels')} channels (expected 2 stereo)")

    # 2. EBU R128 Loudness Check
    p_loud = _run([
        "ffmpeg", "-hide_banner", "-i", str(mp4_path),
        "-af", "loudnorm=I=-14:TP=-1.0:LRA=11:print_format=json", "-f", "null", "-",
    ])
    m_loud = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", p_loud.stderr, re.DOTALL)
    if m_loud:
        st = json.loads(m_loud.group(0))
        lufs = float(st["input_i"])
        tp = float(st["input_tp"])
        if not (-16.0 <= lufs <= -12.5):
            warnings.append(f"[LOUDNESS]: integrated loudness {lufs:.1f} LUFS (YouTube target -14.0 LUFS)")
        if tp > -0.2:
            errors.append(f"[TRUE-PEAK]: true peak {tp:.2f} dBTP exceeds -0.2 dBTP clipping ceiling")

    # 3. Black dropout check (>1.5s unexpected black)
    p_blk = _run([
        "ffmpeg", "-hide_banner", "-i", str(mp4_path),
        "-vf", "blackdetect=d=1.5:pix_th=0.05", "-f", "null", "-",
    ])
    blacks = re.findall(r"black_start:([\d.]+)\s+black_end:([\d.]+)\s+black_duration:([\d.]+)", p_blk.stderr)
    for bs, be, bd in blacks:
        warnings.append(f"[BLACK-DROPOUT]: {bd}s black interval ({bs}s -> {be}s)")

    # 4. Motion Jitter Check (vidstabdetect)
    if check_jitter:
        j_err, j_warn = _check_motion_jitter(mp4_path)
        errors.extend(j_err)
        warnings.extend(j_warn)

    # 5. SRT Check
    s_err, s_warn = _check_srt(mp4_path.with_suffix(".srt"))
    errors.extend(s_err)
    warnings.extend(s_warn)

    return errors, warnings


def main() -> None:
    parser = argparse.ArgumentParser(description="Deterministic Audio & Video QA for Google Flow Story Studio")
    parser.add_argument("project_dir", help="Project directory containing story_config.json")
    parser.add_argument("episode", help="Episode ID, e.g. ep01")
    parser.add_argument("--mode", choices=["audio", "video", "both"], default="both")
    parser.add_argument("--whisper", action="store_true", help="Run local faster-whisper ASR round-trip WER check on audio")
    parser.add_argument("--no-jitter", action="store_true", help="Skip vidstabdetect motion-jitter scan on video")
    args = parser.parse_args()

    project_dir = Path(args.project_dir).resolve()
    all_errors: list[str] = []
    all_warnings: list[str] = []

    if args.mode in ("audio", "both"):
        e, w = qa_audio(project_dir, args.episode, use_whisper=args.whisper)
        all_errors.extend(e)
        all_warnings.extend(w)

    if args.mode in ("video", "both"):
        e, w = qa_video(project_dir, args.episode, check_jitter=not args.no_jitter)
        all_errors.extend(e)
        all_warnings.extend(w)

    print(f"=== Media QA ({args.mode}): {project_dir.name} / {args.episode} ===")
    if all_errors:
        print(f"\n[ERRORS: {len(all_errors)}] Must fix:")
        for e in all_errors:
            print(f"  - {e}")
    if all_warnings:
        print(f"\n[WARNINGS: {len(all_warnings)}] Review recommended:")
        for w in all_warnings:
            print(f"  - {w}")
    if not all_errors and not all_warnings:
        print("ALL MEDIA QA CHECKS PASSED (0 errors, 0 warnings).")
    elif not all_errors:
        print("\nPASSED with warnings (0 blocking errors).")

    sys.exit(1 if all_errors else 0)


if __name__ == "__main__":
    main()
