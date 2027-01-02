"""
Google Flow Story Studio — Portable Zero-Credit YouTube 1080p MP4 + SRT Exporter
Reads project styling, colors, and audio defaults from <project_dir>/story_config.json.

Features:
- Portable across Windows, macOS, and Linux (auto-detects system fonts)
- Optional 5-6s dramatic Cold-Open Tease + 2.2s Title Card
- True Float32 Sub-Pixel Bicubic Ken Burns motion (OpenGL 3.3 GPU shader via moderngl,
  with PyTorch CPU bicubic / NumPy CPU bilinear fallbacks — 0.000 px jitter, cosine ease-in/out)
- Viewer-friendly motion (no jarring oscillatory screen-shake; rock-steady static holds)
- Clean audio with zero harsh procedural SFX:
    --audio-mode gentle_music   (whisper-soft low-passed 1.4 kHz auto-ducked ambient music)
    --audio-mode narration_only (pure mastered narration)
- 2-pass EBU R128 loudness mastering to YouTube standard (-14 LUFS, true-peak limited, 48 kHz)
- BT.709 TV-range yuv420p H.264 High +faststart + 7.5s YouTube End Screen + broadcast .srt

Usage:
    python export_video.py <project_dir> ep01
    python export_video.py <project_dir> ep01 --audio-mode narration_only --no-cold-open
"""

from __future__ import annotations

from _venv_bootstrap import ensure_plugin_venv

ensure_plugin_venv()

import argparse
import json
import math
import os
import platform
import queue
import re
import struct
import subprocess
import sys
import tempfile
import threading
import wave
from pathlib import Path

from gate_ledger import STAGE_REQUIREMENTS, verify_gates
from title_renderer import (
    AnimatedLayer,
    TITLE_PRESETS,
    ResolvedTitleStyle,
    build_end_card_layers,
    build_micro_sting_layers,
    build_title_overlay_layers,
    composite_animated_layers,
    prepare_atmospheric_plate_rgb,
    resolve_title_style,
)

SAMPLE_RATE = 48000


def detect_video_encoder(preference: str = "auto") -> tuple[str, list[str], list[str]]:
    """
    Detects the best available H.264 encoder on this machine via a 0.2s FFmpeg probe.
    Returns (label, intermediate_enc_args, final_enc_args).
    Supports AMD AMF, NVIDIA NVENC, Intel QSV, macOS VideoToolbox, and CPU libx264 fallback.
    """
    null_sink = "NUL" if platform.system().lower().startswith("win") else "/dev/null"
    candidates: list[tuple[str, str, list[str], list[str]]] = [
        (
            "nvenc",
            "h264_nvenc",
            ["-c:v", "h264_nvenc", "-preset", "p4", "-rc", "constqp", "-qp", "17"],
            ["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "constqp", "-qp", "18", "-profile:v", "high", "-level", "4.1"],
        ),
        (
            "amf",
            "h264_amf",
            ["-c:v", "h264_amf", "-quality", "speed", "-rc", "cqp", "-qp_i", "17", "-qp_p", "17"],
            ["-c:v", "h264_amf", "-quality", "balanced", "-rc", "cqp", "-qp_i", "18", "-qp_p", "18", "-profile:v", "high", "-level", "4.1"],
        ),
        (
            "qsv",
            "h264_qsv",
            ["-c:v", "h264_qsv", "-global_quality", "18"],
            ["-c:v", "h264_qsv", "-global_quality", "19", "-profile:v", "high"],
        ),
        (
            "videotoolbox",
            "h264_videotoolbox",
            ["-c:v", "h264_videotoolbox", "-q:v", "65"],
            ["-c:v", "h264_videotoolbox", "-q:v", "65", "-profile:v", "high"],
        ),
    ]
    cpu_inter = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "16"]
    cpu_final = ["-c:v", "libx264", "-profile:v", "high", "-level", "4.1", "-preset", "medium", "-crf", "18"]

    if preference == "cpu":
        return "libx264 (CPU)", cpu_inter, cpu_final

    order = [c for c in candidates if preference == "auto" or c[0] == preference]
    for key, codec, inter_args, final_args in order:
        probe = subprocess.run(
            ["ffmpeg", "-y", "-f", "lavfi", "-i", "color=c=black:s=640x360:r=30:d=0.2", *inter_args, "-pix_fmt", "yuv420p", "-f", "mp4", null_sink],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if probe.returncode == 0:
            return f"{codec} (GPU)", inter_args, final_args

    return "libx264 (CPU fallback)", cpu_inter, cpu_final


def find_font(candidates: list[str]) -> str | None:
    for c in candidates:
        p = Path(c)
        if p.exists():
            # Escape Windows drive colon for FFmpeg drawtext
            s = p.as_posix()
            if len(s) >= 2 and s[1] == ":":
                s = s[0] + "\\:" + s[2:]
            return s
    return None


def resolve_fonts() -> tuple[str | None, str | None, str | None]:
    sys_name = platform.system().lower()
    if "windows" in sys_name:
        title = find_font(["C:/Windows/Fonts/impact.ttf", "C:/Windows/Fonts/arialbd.ttf"])
        sub = find_font(["C:/Windows/Fonts/georgiab.ttf", "C:/Windows/Fonts/segoeuib.ttf"])
        body = find_font(["C:/Windows/Fonts/segoeuib.ttf", "C:/Windows/Fonts/arialbd.ttf"])
    elif "darwin" in sys_name:
        title = find_font(["/System/Library/Fonts/Supplemental/Impact.ttf", "/System/Library/Fonts/Helvetica.ttc"])
        sub = find_font(["/System/Library/Fonts/Supplemental/Georgia Bold.ttf", "/System/Library/Fonts/Helvetica.ttc"])
        body = find_font(["/System/Library/Fonts/Helvetica.ttc"])
    else:
        title = find_font(["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"])
        sub = find_font(["/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"])
        body = title
    return title, sub, body


def run_cmd(cmd: list[str], capture: bool = False) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        print(f"\n[FFMPEG ERROR] Command failed:\n  {' '.join(cmd)}\n")
        if proc.stderr:
            print(proc.stderr[-2500:])
        sys.exit(proc.returncode)
    return proc


def probe_duration(path: Path) -> float:
    proc = run_cmd(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        capture=True,
    )
    return float(proc.stdout.strip())


def escape_drawtext(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("'", "\\'")
        .replace("%", "\\%")
    )


def sanitize_filename(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_") or "Episode"


# ---------------------------------------------------------------------------
# Gentle Procedural Stereo Music Bed (48 kHz, 16-bit PCM WAV)
# ---------------------------------------------------------------------------
def write_stereo_wav(path: Path, samples_l: list[float], samples_r: list[float]) -> None:
    n = min(len(samples_l), len(samples_r))
    buf = bytearray(n * 4)
    pack_into = struct.pack_into
    for i in range(n):
        lv = max(-1.0, min(1.0, samples_l[i]))
        rv = max(-1.0, min(1.0, samples_r[i]))
        pack_into("<hh", buf, i * 4, int(lv * 32767.0), int(rv * 32767.0))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(buf)


def add_tone(
    buf_l: list[float],
    buf_r: list[float],
    start_s: float,
    dur_s: float,
    freq: float,
    vol: float = 0.14,
    wave_type: str = "sine",
    pan: float = 0.0,
) -> None:
    start_i = max(0, int(start_s * SAMPLE_RATE))
    count = int(dur_s * SAMPLE_RATE)
    end_i = min(len(buf_l), start_i + count)
    if end_i <= start_i:
        return
    gain_l = vol * math.sqrt(0.5 * (1.0 - pan))
    gain_r = vol * math.sqrt(0.5 * (1.0 + pan))
    phase = 0.0
    two_pi = 2.0 * math.pi
    step = two_pi * freq / SAMPLE_RATE
    for idx in range(start_i, end_i):
        p = (idx - start_i) / count
        phase += step
        s = math.sin(phase) if wave_type == "sine" else (2.0 / math.pi) * math.asin(math.sin(phase))
        env = min(1.0, p / 0.06) * math.exp(-3.2 * p)
        buf_l[idx] += s * env * gain_l
        buf_r[idx] += s * env * gain_r


def synthesize_music_bed(
    total_dur: float,
    mood_spans: list[tuple[float, float, str]],
    speech_spans: list[tuple[float, float]],
    out_wav: Path,
) -> None:
    total_samples = int(math.ceil(total_dur * SAMPLE_RATE)) + SAMPLE_RATE
    buf_l = [0.0] * total_samples
    buf_r = [0.0] * total_samples

    warm_chords = [
        [130.81, 261.63, 329.63, 392.00],
        [110.00, 220.00, 261.63, 329.63],
        [174.61, 220.00, 261.63, 329.63],
        [196.00, 246.94, 293.66, 329.63],
    ]
    cold_chords = [
        [146.83, 220.00, 261.63, 349.23],
        [116.54, 174.61, 220.00, 293.66],
        [98.00, 196.00, 233.08, 293.66],
        [110.00, 164.81, 220.00, 293.66],
    ]

    for span_start, span_end, mood in mood_spans:
        chords = warm_chords if mood == "warm" else cold_chords
        step_dur = 2.4 if mood == "warm" else 3.6
        note_dur = 2.6 if mood == "warm" else 3.8
        peak = 0.16 if mood == "warm" else 0.14
        t = span_start
        step = 0
        while t < span_end - 0.15:
            chord = chords[step % len(chords)]
            d = min(note_dur, span_end - t + 0.35)
            for idx, freq in enumerate(chord):
                add_tone(
                    buf_l,
                    buf_r,
                    t,
                    d,
                    freq,
                    vol=peak / len(chord),
                    wave_type="sine" if idx == 0 else "triangle",
                    pan=-0.25 + 0.16 * idx,
                )
            t += step_dur
            step += 1

    block = 240
    n_blocks = (total_samples + block - 1) // block
    is_speech = [False] * n_blocks
    for s0, s1 in speech_spans:
        b0 = max(0, int((s0 - 0.08) * SAMPLE_RATE) // block)
        b1 = min(n_blocks, int((s1 + 0.12) * SAMPLE_RATE) // block)
        for b in range(b0, b1):
            is_speech[b] = True

    gain = 0.85
    for b in range(n_blocks):
        target = 0.28 if is_speech[b] else 0.85
        alpha = 0.22 if target < gain else 0.03
        gain += (target - gain) * alpha
        t_sec = (b * block) / SAMPLE_RATE
        fade = 1.0
        if t_sec < 0.35:
            fade = t_sec / 0.35
        elif t_sec > total_dur - 2.0:
            fade = max(0.0, (total_dur - t_sec) / 2.0)
        g = gain * fade
        i0 = b * block
        i1 = min(total_samples, i0 + block)
        for i in range(i0, i1):
            buf_l[i] *= g
            buf_r[i] *= g

    write_stereo_wav(out_wav, buf_l, buf_r)


# ---------------------------------------------------------------------------
# Broadcast SRT Formatting
# ---------------------------------------------------------------------------
def format_srt_time(seconds: float) -> str:
    ms = max(0, int(round(seconds * 1000)))
    hrs, ms = divmod(ms, 3600000)
    mins, ms = divmod(ms, 60000)
    secs, ms = divmod(ms, 1000)
    return f"{hrs:02d}:{mins:02d}:{secs:02d},{ms:03d}"


DANGLING_WORDS = {
    "a", "an", "the", "of", "in", "on", "to", "at", "by", "for", "with", "from",
    "into", "onto", "and", "but", "or", "nor", "so", "yet", "as", "if", "than",
    "that", "this", "these", "those", "my", "your", "his", "her", "its", "our",
    "their", "no", "not", "very", "just", "was", "were", "is", "are", "be",
}


def _balance_two_lines(phrase: str, max_line: int = 42) -> list[str]:
    """
    Wrap a phrase into 1 or 2 balanced lines without ending line 1 on a dangling word.
    Returns a list of 1+ broadcast subtitle blocks (never silently truncating words).
    """
    phrase = phrase.strip()
    if len(phrase) <= max_line:
        return [phrase]
    words = phrase.split()
    best_split = None
    best_score = 1e9
    for i in range(1, len(words)):
        l1 = " ".join(words[:i])
        l2 = " ".join(words[i:])
        if len(l1) > max_line or len(l2) > max_line:
            continue
        penalty = 0.0
        last_w = re.sub(r"[^a-z]", "", words[i - 1].lower())
        if last_w in DANGLING_WORDS:
            penalty += 25.0
        # Prefer slight bottom-heavy pyramid & balanced lengths
        score = abs(len(l1) - len(l2)) + (3.0 if len(l1) > len(l2) else 0.0) + penalty
        if score < best_score:
            best_score = score
            best_split = (l1, l2)
    if best_split:
        return [f"{best_split[0]}\n{best_split[1]}"]
    # Fallback greedy wrap grouped into 2-line blocks so zero words are ever dropped
    lines: list[str] = []
    cur = ""
    for w in words:
        if not cur:
            cur = w
        elif len(cur) + 1 + len(w) <= max_line:
            cur += " " + w
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return ["\n".join(lines[idx : idx + 2]) for idx in range(0, len(lines), 2)]


def wrap_caption_chunks(text: str, max_line: int = 42, max_lines: int = 2) -> list[str]:
    """
    Broadcast / Netflix-style grammatical subtitle chunker:
    1. Splits on sentence boundaries (. ! ?) first, then clause boundaries (, ; —) if needed.
    2. Never ends a subtitle block on a dangling article/preposition ('the', 'a', 'her', etc.).
    3. Iteratively splits overlong clauses so zero words are ever truncated.
    """
    max_block = max_line * max_lines - 4  # ~80 chars comfortable 2-line cap
    # Step 1: Split into sentences preserving punctuation
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s.strip()]
    if not sentences:
        return [text.strip()]

    # Step 2: Break any overlong sentence on clause punctuation, then safe word boundary
    segments: list[str] = []
    for sent in sentences:
        if len(sent) <= max_block:
            segments.append(sent)
            continue
        clauses = [c.strip() for c in re.split(r"(?<=[,;—])\s+", sent) if c.strip()]
        cur = ""
        for cl in clauses:
            if not cur:
                cur = cl
            elif len(cur) + 1 + len(cl) <= max_block:
                cur += " " + cl
            else:
                segments.append(cur)
                cur = cl
        if cur:
            segments.append(cur)

    # Step 3: Iteratively split any single clause still > max_block at a balanced non-dangling word boundary
    final_segs: list[str] = []
    pending = list(segments)
    while pending:
        seg = pending.pop(0)
        words = seg.split()
        if len(seg) <= max_block or len(words) < 2:
            final_segs.append(seg)
            continue
        mid = len(words) // 2
        best_i = mid
        best_pen = 1e9
        for i in range(max(1, mid - 4), min(len(words), mid + 5)):
            l1 = " ".join(words[:i])
            l2 = " ".join(words[i:])
            last_w = re.sub(r"[^a-z]", "", words[i - 1].lower())
            pen = abs(len(l1) - len(l2)) + (40.0 if last_w in DANGLING_WORDS else 0.0)
            if pen < best_pen:
                best_pen = pen
                best_i = i
        left_part = " ".join(words[:best_i])
        right_part = " ".join(words[best_i:])
        pending.insert(0, right_part)
        pending.insert(0, left_part)

    # Step 4: Merge tiny adjacent sentences (<= 24 chars) into previous/next if they fit cleanly
    merged: list[str] = []
    for seg in final_segs:
        if merged and len(merged[-1]) + 1 + len(seg) <= max_block and (len(seg) <= 24 or len(merged[-1]) <= 24):
            merged[-1] = f"{merged[-1]} {seg}"
        else:
            merged.append(seg)

    out_blocks: list[str] = []
    for seg in merged:
        out_blocks.extend(_balance_two_lines(seg, max_line=max_line))
    return out_blocks


def write_srt(cues: list[tuple[float, float, str]], out_path: Path) -> None:
    out_lines: list[str] = []
    idx = 1
    for start_s, end_s, raw_text in cues:
        # Strip inline Orpheus/Chatterbox emotion tags (<gasp>, <clear throat>, [sigh], etc.) from YouTube captions
        text = re.sub(r"<[a-zA-Z_ ]+>\s*", "", raw_text)
        text = re.sub(
            r"\[(?:gasp|sigh|chuckle|laugh|groan|sniff|sniffle|cough|yawn|shush|clear throat)\]\s*",
            "",
            text,
            flags=re.IGNORECASE,
        ).strip()
        chunks = wrap_caption_chunks(text)
        total_chars = sum(len(c) for c in chunks) or 1
        cur_t = start_s
        span = max(0.2, end_s - start_s)
        for ci, chunk in enumerate(chunks):
            nxt_t = end_s if ci == len(chunks) - 1 else cur_t + span * (len(chunk) / total_chars)
            out_lines.extend([str(idx), f"{format_srt_time(cur_t)} --> {format_srt_time(nxt_t)}", chunk, ""])
            idx += 1
            cur_t = nxt_t
    out_path.write_text("\n".join(out_lines), encoding="utf-8")


# ---------------------------------------------------------------------------
# True Float32 Sub-Pixel Bicubic Camera Engine (0.000 px Jitter)
# Priority: 1. OpenGL 3.3 GPU Shader (moderngl)  2. PyTorch CPU  3. NumPy CPU
# ---------------------------------------------------------------------------
try:
    import numpy as _np
except ImportError:
    _np = None

try:
    import moderngl as _mgl
except ImportError:
    _mgl = None

try:
    import torch as _torch
    import torch.nn.functional as _F
except ImportError:
    _torch = None
    _F = None

_GL_LOCAL = threading.local()

_GL_VERT_SRC = """
#version 330
in vec2 in_pos;
out vec2 v_uv;
void main() {
    gl_Position = vec4(in_pos, 0.0, 1.0);
    v_uv = in_pos * 0.5 + 0.5;
}
"""

_GL_FRAG_SRC = """
#version 330
uniform sampler2D u_tex;
uniform vec2 u_size;
uniform float u_zoom;
uniform vec2 u_center;
uniform float u_fade;
in vec2 v_uv;
out vec4 fragColor;

vec4 catmullRomWeights(float f) {
    float f2 = f * f;
    float f3 = f2 * f;
    return vec4(
        -0.5 * f3 + f2 - 0.5 * f,
         1.5 * f3 - 2.5 * f2 + 1.0,
        -1.5 * f3 + 2.0 * f2 + 0.5 * f,
         0.5 * f3 - 0.5 * f2
    );
}

vec3 sampleBicubic(vec2 uv) {
    vec2 coord = uv * u_size - 0.5;
    vec2 base = floor(coord);
    vec2 f = coord - base;
    vec4 wx = catmullRomWeights(f.x);
    vec4 wy = catmullRomWeights(f.y);
    ivec2 maxCoord = ivec2(u_size) - ivec2(1);

    vec3 col = vec3(0.0);
    for (int j = -1; j <= 2; j++) {
        int iy = clamp(int(base.y) + j, 0, maxCoord.y);
        vec3 row = vec3(0.0);
        for (int i = -1; i <= 2; i++) {
            int ix = clamp(int(base.x) + i, 0, maxCoord.x);
            row += texelFetch(u_tex, ivec2(ix, iy), 0).rgb * wx[i + 1];
        }
        col += row * wy[j + 1];
    }
    return clamp(col, 0.0, 1.0);
}

void main() {
    vec2 ndc = (v_uv * 2.0 - 1.0) / u_zoom + u_center;
    vec2 suv = ndc * 0.5 + 0.5;
    vec3 color = sampleBicubic(suv);

    // Smooth GPU vignette (matches FFmpeg vignette=PI/5)
    vec2 d = (v_uv - 0.5) * 2.0;
    float r = sqrt(dot(d, d) * 0.5);
    float vig = cos(min(r * 0.62831853, 1.57079633));
    color *= (vig * vig) * u_fade;

    fragColor = vec4(color, 1.0);
}
"""


def _probe_gl_renderer() -> str | None:
    if _mgl is None:
        return None
    try:
        ctx = _mgl.create_standalone_context()
        renderer = str(ctx.info.get("GL_RENDERER", "OpenGL 3.3 GPU"))
        ctx.release()
        return renderer
    except Exception:
        return None


def _release_gl_pipeline() -> None:
    state = getattr(_GL_LOCAL, "state", None)
    if state is None:
        return
    try:
        state["fbo"].release()
    except Exception:
        pass
    try:
        state["vao"].release()
    except Exception:
        pass
    try:
        state["prog"].release()
    except Exception:
        pass
    try:
        state["ctx"].release()
    except Exception:
        pass
    _GL_LOCAL.state = None


def _get_gl_pipeline(width: int, height: int):
    state = getattr(_GL_LOCAL, "state", None)
    if state is not None:
        if state["size"] == (width, height):
            return state
        _release_gl_pipeline()
    ctx = _mgl.create_standalone_context()
    prog = ctx.program(vertex_shader=_GL_VERT_SRC, fragment_shader=_GL_FRAG_SRC)
    quad = _np.array([-1.0, -1.0, 1.0, -1.0, -1.0, 1.0, 1.0, 1.0], dtype=_np.float32)
    vbo = ctx.buffer(quad.tobytes())
    vao = ctx.simple_vertex_array(prog, vbo, "in_pos")
    out_tex = ctx.texture((width, height), 3)
    fbo = ctx.framebuffer(color_attachments=[out_tex])
    read_buf = bytearray(width * height * 3)
    state = {
        "size": (width, height),
        "ctx": ctx,
        "prog": prog,
        "vao": vao,
        "fbo": fbo,
        "buf": read_buf,
    }
    _GL_LOCAL.state = state
    return state


def _render_image_clip_gpu(
    img_path: Path | None,
    out_mp4: Path,
    frames: int,
    camera: str,
    width: int,
    height: int,
    fps: int,
    enc_args: list[str],
    fade_in: float = 0.0,
    fade_out: float = 0.0,
    raw_rgb_override: bytes | None = None,
    overlays: list[AnimatedLayer] | None = None,
    overlay_start_s: float = 0.0,
    overlay_dur_s: float = 0.0,
) -> None:
    """
    All-in-one GPU shader pass (OpenGL 3.3 via moderngl):
    Exact float32 Catmull-Rom bicubic zoom/pan + vignette + fade-in/out on GPU,
    with optional staggered RGBA title/end-card compositing, piped straight into FFmpeg.
    """
    raw_rgb = raw_rgb_override if raw_rgb_override is not None else _decode_image_rgb(img_path, width, height)
    st = _get_gl_pipeline(width, height)
    ctx, prog, vao, fbo, buf = st["ctx"], st["prog"], st["vao"], st["fbo"], st["buf"]

    src_tex = ctx.texture((width, height), 3, raw_rgb)
    src_tex.use(location=0)
    prog["u_tex"].value = 0
    prog["u_size"].value = (float(width), float(height))

    cmd = [
        "ffmpeg", "-y",
        "-f", "rawvideo", "-vcodec", "rawvideo",
        "-pix_fmt", "rgb24", "-s", f"{width}x{height}", "-r", str(fps),
        "-i", "pipe:0",
        "-vf", "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p",
        "-frames:v", str(frames),
        *enc_args, "-an", str(out_mp4),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    assert proc.stdin is not None
    fmax = max(1, frames - 1)
    dur = frames / fps

    try:
        fbo.use()
        for i in range(frames):
            z, cx, cy = _camera_params(camera, i / fmax)
            t_sec = i / fps
            fade = 1.0
            if fade_in > 0.01 and t_sec < fade_in:
                fade = min(fade, max(0.0, t_sec / fade_in))
            if fade_out > 0.01 and t_sec > dur - fade_out:
                fade = min(fade, max(0.0, (dur - t_sec) / fade_out))
            prog["u_zoom"].value = float(z)
            prog["u_center"].value = (float(cx), float(cy))
            prog["u_fade"].value = float(fade)
            vao.render(_mgl.TRIANGLE_STRIP)
            fbo.read_into(buf, components=3)
            if overlays and overlay_dur_s > 0.0 and overlay_start_s <= t_sec <= overlay_start_s + overlay_dur_s:
                frame_arr = _np.frombuffer(buf, dtype=_np.uint8).reshape((height, width, 3))
                comp = composite_animated_layers(frame_arr, overlays, t_sec, overlay_start_s, overlay_dur_s)
                proc.stdin.write(comp.tobytes())
            else:
                proc.stdin.write(buf)
    finally:
        src_tex.release()
        proc.stdin.close()

    stderr = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
    ret = proc.wait()
    if ret != 0:
        print(f"\n[FFMPEG ERROR] GPU sub-pixel clip render failed for {img_path}:\n{stderr[-2500:]}")
        sys.exit(ret)


def _camera_params(camera: str, t: float) -> tuple[float, float, float]:
    """
    Returns (zoom, cx, cy) in normalized [-1, 1] coordinates with smooth cosine ease-in/out.
    """
    e = 0.5 - 0.5 * math.cos(math.pi * max(0.0, min(1.0, t)))
    if camera == "zoom-in":
        return 1.0 + 0.055 * e, 0.0, 0.0
    if camera == "zoom-out":
        return 1.055 - 0.055 * e, 0.0, 0.0
    if camera == "slow-drift":
        return 1.0 + 0.022 * e, 0.0, 0.0
    if camera == "pan-right":
        z = 1.05
        max_pan = 1.0 - 1.0 / z
        return z, (-0.65 + 1.30 * e) * max_pan, 0.0
    if camera == "pan-left":
        z = 1.05
        max_pan = 1.0 - 1.0 / z
        return z, (0.65 - 1.30 * e) * max_pan, 0.0
    if camera == "shake":
        # Viewer-friendly dramatic emphasis: smooth faster push-in (no jarring shake)
        return 1.0 + 0.07 * e, 0.0, 0.0
    # static: genuinely rock-steady hold
    return 1.0, 0.0, 0.0


def _decode_image_rgb(img_path: Path, width: int, height: int) -> bytes:
    """Decode any image to an exact width x height RGB24 buffer using Lanczos aspect-fill."""
    proc = subprocess.run(
        [
            "ffmpeg", "-v", "error", "-i", str(img_path),
            "-vf", f"scale={width}:{height}:force_original_aspect_ratio=increase:flags=lanczos,crop={width}:{height}",
            "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if proc.returncode != 0 or len(proc.stdout) != width * height * 3:
        raise RuntimeError(f"Failed to decode {img_path}: {proc.stderr.decode('utf-8', 'replace')[-500:]}")
    return proc.stdout


def _post_filters(frames: int, fps: int, fade_in: float, fade_out: float) -> str:
    filters = [
        "scale=out_color_matrix=bt709:out_range=tv",
        "vignette=PI/5",
    ]
    if fade_in > 0.01:
        filters.append(f"fade=t=in:st=0:d={fade_in:.2f}")
    if fade_out > 0.01:
        st = max(0.0, (frames / fps) - fade_out)
        filters.append(f"fade=t=out:st={st:.2f}:d={fade_out:.2f}")
    filters.append("format=yuv420p")
    return ",".join(filters)


def _render_image_clip_subpixel(
    img_path: Path | None,
    out_mp4: Path,
    frames: int,
    camera: str,
    width: int,
    height: int,
    fps: int,
    enc_args: list[str],
    fade_in: float = 0.0,
    fade_out: float = 0.0,
    raw_rgb_override: bytes | None = None,
    overlays: list[AnimatedLayer] | None = None,
    overlay_start_s: float = 0.0,
    overlay_dur_s: float = 0.0,
) -> None:
    """
    Renders a single scene clip with exact float32 sub-pixel bicubic sampling (PyTorch)
    or float32 bilinear sampling (NumPy fallback), piped directly into FFmpeg.
    Eliminates FFmpeg zoompan integer-truncation jitter completely (0.000 px wobble).
    """
    vf = _post_filters(frames, fps, fade_in, fade_out)

    # Truly rock-steady static hold (only bypass resampling when no animated overlays or override buffer)
    if (camera == "static" or frames <= 1) and not overlays and raw_rgb_override is None and img_path is not None:
        static_vf = (
            f"scale={width}:{height}:force_original_aspect_ratio=increase:flags=lanczos,"
            f"crop={width}:{height},{vf}"
        )
        run_cmd(
            [
                "ffmpeg", "-y", "-loop", "1", "-framerate", str(fps), "-i", str(img_path),
                "-vf", static_vf, "-frames:v", str(frames),
                *enc_args, "-an", str(out_mp4),
            ]
        )
        return

    raw_rgb = raw_rgb_override if raw_rgb_override is not None else _decode_image_rgb(img_path, width, height)
    arr = _np.frombuffer(raw_rgb, dtype=_np.uint8).reshape((height, width, 3))

    cmd = [
        "ffmpeg", "-y",
        "-f", "rawvideo", "-vcodec", "rawvideo",
        "-pix_fmt", "rgb24", "-s", f"{width}x{height}", "-r", str(fps),
        "-i", "pipe:0",
        "-vf", vf,
        "-frames:v", str(frames),
        *enc_args, "-an", str(out_mp4),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    assert proc.stdin is not None
    fmax = max(1, frames - 1)

    try:
        if camera == "static":
            for i in range(frames):
                t_sec = i / fps
                out_f = arr
                if overlays and overlay_dur_s > 0.0 and overlay_start_s <= t_sec <= overlay_start_s + overlay_dur_s:
                    out_f = composite_animated_layers(arr, overlays, t_sec, overlay_start_s, overlay_dur_s)
                proc.stdin.write(out_f.tobytes())
        elif _torch is not None and _F is not None:
            # Exact float32 bicubic sub-pixel sampling (align_corners=False -> pixel-center exact)
            src = _torch.from_numpy(arr.copy()).permute(2, 0, 1).unsqueeze(0).to(_torch.float32)
            xs_base = _torch.linspace(-1.0 + 1.0 / width, 1.0 - 1.0 / width, width, dtype=_torch.float32)
            ys_base = _torch.linspace(-1.0 + 1.0 / height, 1.0 - 1.0 / height, height, dtype=_torch.float32)
            grid = _torch.empty((1, height, width, 2), dtype=_torch.float32)

            with _torch.no_grad():
                for i in range(frames):
                    z, cx, cy = _camera_params(camera, i / fmax)
                    gx = xs_base / z + cx
                    gy = ys_base / z + cy
                    grid[0, :, :, 0] = gx.unsqueeze(0)
                    grid[0, :, :, 1] = gy.unsqueeze(1)
                    out = _F.grid_sample(src, grid, mode="bicubic", padding_mode="border", align_corners=False)
                    frame_u8 = out[0].clamp_(0.0, 255.0).round_().to(_torch.uint8).permute(1, 2, 0).contiguous().numpy()
                    t_sec = i / fps
                    if overlays and overlay_dur_s > 0.0 and overlay_start_s <= t_sec <= overlay_start_s + overlay_dur_s:
                        frame_u8 = composite_animated_layers(frame_u8, overlays, t_sec, overlay_start_s, overlay_dur_s)
                    proc.stdin.write(frame_u8.tobytes())
        else:
            # Pure-NumPy float32 bilinear sub-pixel fallback (still 0.000 px jitter)
            src_f = arr.astype(_np.float32)
            xs_base = _np.linspace(-1.0 + 1.0 / width, 1.0 - 1.0 / width, width, dtype=_np.float32)
            ys_base = _np.linspace(-1.0 + 1.0 / height, 1.0 - 1.0 / height, height, dtype=_np.float32)
            for i in range(frames):
                z, cx, cy = _camera_params(camera, i / fmax)
                px = _np.clip(((xs_base / z + cx) + 1.0) * 0.5 * width - 0.5, 0.0, width - 1.0001)
                py = _np.clip(((ys_base / z + cy) + 1.0) * 0.5 * height - 0.5, 0.0, height - 1.0001)
                x0 = px.astype(_np.int32)
                y0 = py.astype(_np.int32)
                x1 = _np.minimum(x0 + 1, width - 1)
                y1 = _np.minimum(y0 + 1, height - 1)
                wx = (px - x0)[None, :, None]
                wy = (py - y0)[:, None, None]
                top = src_f[y0[:, None], x0[None, :]] * (1.0 - wx) + src_f[y0[:, None], x1[None, :]] * wx
                bot = src_f[y1[:, None], x0[None, :]] * (1.0 - wx) + src_f[y1[:, None], x1[None, :]] * wx
                out = _np.clip(_np.rint(top * (1.0 - wy) + bot * wy), 0, 255).astype(_np.uint8)
                t_sec = i / fps
                if overlays and overlay_dur_s > 0.0 and overlay_start_s <= t_sec <= overlay_start_s + overlay_dur_s:
                    out = composite_animated_layers(out, overlays, t_sec, overlay_start_s, overlay_dur_s)
                proc.stdin.write(out.tobytes())
    finally:
        proc.stdin.close()

    stderr = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
    ret = proc.wait()
    if ret != 0:
        print(f"\n[FFMPEG ERROR] Sub-pixel clip render failed for {img_path}:\n{stderr[-2500:]}")
        sys.exit(ret)


def build_camera_filter(
    camera: str,
    frames: int,
    width: int,
    height: int,
    fps: int,
    upscale_w: int,
    fade_in: float = 0.0,
    fade_out: float = 0.0,
) -> str:
    """Fallback zoompan filter used only if neither PyTorch nor NumPy is installed."""
    fmax = max(1, frames - 1)
    if camera == "zoom-in":
        z, x, y = f"1.0+0.055*(on/{fmax})", "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"
    elif camera == "zoom-out":
        z, x, y = f"1.055-0.055*(on/{fmax})", "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"
    elif camera == "pan-right":
        z, x, y = "1.06", f"(iw-iw/zoom)*(0.20+0.60*(on/{fmax}))", "ih/2-(ih/zoom/2)"
    elif camera == "pan-left":
        z, x, y = "1.06", f"(iw-iw/zoom)*(0.80-0.60*(on/{fmax}))", "ih/2-(ih/zoom/2)"
    elif camera == "shake":
        z, x, y = f"1.0+0.07*(on/{fmax})", "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"
    else:
        z, x, y = f"1.0+0.02*(on/{fmax})", "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"

    filters = [
        f"scale={upscale_w}:-2:flags=lanczos",
        f"zoompan=z='{z}':x='{x}':y='{y}':d={frames}:s={width}x{height}:fps={fps}",
        _post_filters(frames, fps, fade_in, fade_out),
    ]
    return ",".join(filters)


def font_opt(font_path: str | None) -> str:
    return f"fontfile='{font_path}':" if font_path else ""


def render_image_clip(
    img_path: Path | None,
    out_mp4: Path,
    dur_s: float,
    camera: str,
    width: int,
    height: int,
    fps: int,
    upscale_w: int,
    enc_args: list[str],
    fade_in: float = 0.0,
    fade_out: float = 0.0,
    use_gpu_shader: bool = True,
    raw_rgb_override: bytes | None = None,
    overlays: list[AnimatedLayer] | None = None,
    overlay_start_s: float = 0.0,
    overlay_dur_s: float = 0.0,
) -> None:
    frames = max(1, int(round(dur_s * fps)))
    if use_gpu_shader and _mgl is not None and _np is not None:
        _render_image_clip_gpu(
            img_path, out_mp4, frames, camera, width, height, fps, enc_args, fade_in, fade_out,
            raw_rgb_override=raw_rgb_override, overlays=overlays,
            overlay_start_s=overlay_start_s, overlay_dur_s=overlay_dur_s,
        )
        return
    if _np is not None:
        _render_image_clip_subpixel(
            img_path, out_mp4, frames, camera, width, height, fps, enc_args, fade_in, fade_out,
            raw_rgb_override=raw_rgb_override, overlays=overlays,
            overlay_start_s=overlay_start_s, overlay_dur_s=overlay_dur_s,
        )
        return
    vf = build_camera_filter(camera, frames, width, height, fps, upscale_w, fade_in, fade_out)
    run_cmd(
        [
            "ffmpeg", "-y", "-loop", "1", "-i", str(img_path),
            "-vf", vf, "-frames:v", str(frames),
            *enc_args, "-an", str(out_mp4),
        ]
    )


def render_micro_sting_clip(
    bg_image: Path | None,
    out_mp4: Path,
    series_title: str,
    season_num: int,
    ep_number: int,
    ep_title: str,
    style: ResolvedTitleStyle,
    width: int,
    height: int,
    fps: int,
    upscale_w: int,
    enc_args: list[str],
    dur_s: float = 1.8,
    is_pilot: bool = False,
    use_gpu_shader: bool = True,
) -> None:
    """Renders an atmospheric micro-sting title card (0 credits, 2x supersampled OFL typography)."""
    plate_rgb = prepare_atmospheric_plate_rgb(
        bg_image, width, height, style, blur_sigma=6.0, brightness=0.38, saturation=0.72, seed=100 + ep_number
    )
    layers = build_micro_sting_layers(
        series_title, season_num, ep_number, ep_title, style,
        width=width, height=height, is_pilot=is_pilot,
    )
    render_image_clip(
        None, out_mp4, dur_s, "slow-drift", width, height, fps, upscale_w, enc_args,
        fade_in=0.22, fade_out=0.32, use_gpu_shader=use_gpu_shader,
        raw_rgb_override=plate_rgb.tobytes(),
        overlays=layers, overlay_start_s=0.0, overlay_dur_s=dur_s,
    )


def render_smash_black_clip(
    out_mp4: Path,
    style: ResolvedTitleStyle,
    width: int,
    height: int,
    fps: int,
    enc_args: list[str],
    dur_s: float = 1.4,
) -> None:
    """Beat 1 cliffhanger landing: crisp smash-cut to deep story-tinted black."""
    frames = max(1, int(round(dur_s * fps)))
    bg_hex = f"#{style.bg_rgb[0] // 2:02x}{style.bg_rgb[1] // 2:02x}{style.bg_rgb[2] // 2:02x}"
    run_cmd(
        [
            "ffmpeg", "-y", "-f", "lavfi",
            "-i", f"color=c={bg_hex}:s={width}x{height}:r={fps}:d={dur_s:.3f}",
            "-vf", "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p",
            "-frames:v", str(frames),
            *enc_args, "-an", str(out_mp4),
        ]
    )


def render_end_screen_clip(
    bg_image: Path | None,
    out_mp4: Path,
    series_title: str,
    season_num: int,
    next_ep_number: int | None,
    next_ep_title: str | None,
    style: ResolvedTitleStyle,
    width: int,
    height: int,
    fps: int,
    upscale_w: int,
    enc_args: list[str],
    dur_s: float = 8.0,
    layout: str = "right_card",
    episode_type: str = "standard",
    background_motion: str = "slow_drift",
    headline_text: str = "",
    cta_text: str = "",
    show_next_episode: bool = True,
    use_gpu_shader: bool = True,
) -> None:
    """Beat 2 living YouTube End Screen canvas with safe-zone framing & zero template slop."""
    use_plate = bg_image if background_motion == "slow_drift" else None
    plate_rgb = prepare_atmospheric_plate_rgb(
        use_plate, width, height, style, blur_sigma=4.8, brightness=0.72, saturation=0.80, seed=200 + (next_ep_number or 0)
    )
    layers = build_end_card_layers(
        series_title=series_title,
        season_num=season_num,
        next_ep_number=next_ep_number,
        next_ep_title=next_ep_title,
        style=style,
        width=width,
        height=height,
        layout=layout,
        episode_type=episode_type,
        headline_text=headline_text,
        cta_text=cta_text,
        show_next_episode=show_next_episode,
    )
    cam = "slow-drift" if background_motion == "slow_drift" else "static"
    render_image_clip(
        None, out_mp4, dur_s, cam, width, height, fps, upscale_w, enc_args,
        fade_in=0.45, fade_out=0.65, use_gpu_shader=use_gpu_shader,
        raw_rgb_override=plate_rgb.tobytes(),
        overlays=layers, overlay_start_s=0.0, overlay_dur_s=dur_s,
    )


def resolve_packaging(
    cfg: dict,
    ep_data: dict,
    ep_num: int,
    has_next_ep: bool,
    intro_override: str | None = None,
    outro_override: str | None = None,
    cold_open_override: bool | None = None,
) -> dict:
    """Resolves generalized story-dependent intro & outro packaging rules."""
    vcfg = cfg.get("video", {}) if isinstance(cfg, dict) else {}
    sp = vcfg.get("packaging", {}) if isinstance(vcfg.get("packaging"), dict) else {}
    ep_p = ep_data.get("packaging", {}) if isinstance(ep_data.get("packaging"), dict) else {}

    ep_type = str(ep_data.get("episodeType") or "").strip().lower()
    if ep_type not in {"pilot", "standard", "cliffhanger", "season_finale", "standalone"}:
        if ep_num == 1:
            ep_type = "pilot"
        elif not has_next_ep:
            ep_type = "season_finale"
        else:
            ep_type = "standard"

    co_cfg = {**(sp.get("coldOpen") or {}), **(ep_p.get("coldOpen") or {})}
    cold_open_enabled = bool(co_cfg.get("enabled", False))
    if cold_open_override is not None:
        cold_open_enabled = cold_open_override

    intro_cfg = {**(sp.get("intro") or {}), **(ep_p.get("intro") or {})}
    if intro_override:
        intro_style = intro_override
    elif intro_cfg.get("style"):
        intro_style = str(intro_cfg["style"])
    elif ep_type in {"pilot", "standalone"}:
        intro_style = str(intro_cfg.get("pilotStyle", "micro_sting"))
    else:
        intro_style = str(intro_cfg.get("defaultStyle", "title_over_scene1"))

    if cold_open_enabled and intro_style == "title_over_scene1":
        intro_style = "micro_sting"

    outro_cfg = {**(sp.get("outro") or {}), **(ep_p.get("outro") or {})}
    if outro_override:
        outro_style = outro_override
    elif outro_cfg.get("style"):
        outro_style = str(outro_cfg["style"])
    elif ep_type == "cliffhanger":
        outro_style = "smash_black_endscreen"
    elif ep_type == "season_finale":
        outro_style = "finale_credits"
    else:
        outro_style = str(outro_cfg.get("defaultStyle", "linger_endscreen"))

    default_end_sec = 7.5 if ep_type == "cliffhanger" else (
        float(outro_cfg.get("finaleEndScreenSec", 10.5)) if ep_type == "season_finale"
        else float(outro_cfg.get("endScreenSec", 8.0))
    )
    default_bg_motion = "dark_plate" if outro_style in {"smash_black_endscreen", "finale_credits"} else str(
        outro_cfg.get("backgroundMotion", "slow_drift")
    )

    return {
        "episodeType": ep_type,
        "coldOpenEnabled": cold_open_enabled,
        "introStyle": intro_style,
        "microStingSec": float(intro_cfg.get("microStingSec", 1.8)),
        "overlayDurationSec": float(intro_cfg.get("overlayDurationSec", 3.0)),
        "overlayPosition": str(intro_cfg.get("overlayPosition", "bottom_left")),
        "outroStyle": outro_style,
        "landingSec": float(outro_cfg.get("landingSec", 1.4 if ep_type == "cliffhanger" else 1.5)),
        "endScreenSec": float(outro_cfg.get("endScreenSec", default_end_sec)) if ep_p.get("outro", {}).get("endScreenSec") else default_end_sec,
        "backgroundMotion": str(ep_p.get("outro", {}).get("backgroundMotion") or default_bg_motion),
        "endScreenLayout": str(outro_cfg.get("endScreenLayout", "right_card")),
        "showNextEpisode": bool(outro_cfg.get("showNextEpisode", True)),
        "headlineText": str(outro_cfg.get("headlineText", "")),
        "ctaText": str(outro_cfg.get("ctaText", "")),
    }


def select_cold_open_scenes(scenes: list[dict], ep_data: dict) -> tuple[list[dict], dict]:
    if not scenes:
        raise ValueError("Cannot select cold-open scenes from an empty episode.")
    if "coldOpen" in ep_data and isinstance(ep_data["coldOpen"], dict):
        co = ep_data["coldOpen"]
        by_num = {int(s["scene"]): s for s in scenes}
        shots = [by_num[n] for n in co.get("shotScenes", []) if n in by_num]
        voice_sc = by_num.get(co.get("voiceScene"))
        if shots and voice_sc is not None:
            return shots, voice_sc

    cold_scenes = [s for s in scenes if s.get("mood") == "cold"]
    hook_voice = next((s for s in cold_scenes if s.get("speaker") != "narrator"), None)
    if hook_voice is None:
        hook_voice = cold_scenes[len(cold_scenes) // 2] if cold_scenes else scenes[0]

    shots = [cold_scenes[0], cold_scenes[min(2, len(cold_scenes) - 1)], hook_voice] if cold_scenes else scenes[:3]
    return shots, hook_voice


def export_episode(
    project_dir: Path,
    ep_id: str,
    enable_cold_open: bool | None = None,
    audio_mode: str | None = None,
    encoder_pref: str = "auto",
    workers: int = 4,
    skip_gates: bool = False,
    intro_style_override: str | None = None,
    outro_style_override: str | None = None,
    title_preset_override: str | None = None,
) -> None:
    cfg_path = project_dir / "story_config.json"
    ep_json = project_dir / "episodes" / ep_id / "episode.json"
    manifest_path = project_dir / "season_manifest.json"
    exports_dir = project_dir / "exports"
    exports_dir.mkdir(parents=True, exist_ok=True)

    if not ep_json.exists():
        print(f"Error: {ep_json} not found.")
        sys.exit(1)

    if not skip_gates:
        ok, gate_failures = verify_gates(project_dir, ep_id, STAGE_REQUIREMENTS["export"])
        if not ok:
            print(f"[BLOCKED — FAIL-CLOSED GATE CHECK] Cannot export {ep_id} until all upstream QA gates pass for the current file hashes:")
            for gf in gate_failures:
                print(f"  - {gf}")
            print("Re-run the missing/stale gate(s) above, or pass --skip-gates strictly for manual dev testing.")
            sys.exit(1)

    cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig")) if cfg_path.exists() else {}
    ep_data = json.loads(ep_json.read_text(encoding="utf-8-sig"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig")) if manifest_path.exists() else {}

    vcfg = cfg.get("video", {})
    width = int(vcfg.get("width", 1920))
    height = int(vcfg.get("height", 1080))
    fps = int(vcfg.get("fps", 30))
    upscale_w = int(vcfg.get("upscaleWidthBeforeZoompan", 3840))
    enc_label, inter_enc, final_enc = detect_video_encoder(encoder_pref)
    workers = max(1, min(workers, os.cpu_count() or 4))

    if audio_mode is None:
        audio_mode = cfg.get("audio", {}).get("defaultAudioMode", "gentle_music")

    series_title = cfg.get("projectTitle") or manifest.get("seriesTitle", "STORY")
    season_num = int(manifest.get("season", 1))
    ep_num = int(ep_data["number"])
    ep_title = ep_data["title"]
    scenes = ep_data["scenes"]

    next_ep_num: int | None = None
    next_ep_title: str | None = None
    for ep_m in manifest.get("episodes", []):
        if int(ep_m["number"]) == ep_num + 1:
            next_ep_num = ep_num + 1
            next_ep_title = str(ep_m["title"])
            break

    title_style = resolve_title_style(cfg, preset_override=title_preset_override)
    pkg = resolve_packaging(
        cfg, ep_data, ep_num, has_next_ep=(next_ep_num is not None),
        intro_override=intro_style_override,
        outro_override=outro_style_override,
        cold_open_override=enable_cold_open,
    )

    base_name = f"{sanitize_filename(series_title)}_S{season_num:02d}E{ep_num:02d}_{sanitize_filename(ep_title)}"
    out_mp4 = exports_dir / f"{base_name}.mp4"
    out_srt = exports_dir / f"{base_name}.srt"

    # Probe OpenGL once upfront BEFORE Intro so headless/VM hosts fall back cleanly
    gl_renderer = _probe_gl_renderer()
    use_gpu_shader = gl_renderer is not None

    print(f"=== Exporting {series_title} S{season_num:02d}E{ep_num:02d}: {ep_title} ===")
    print(
        f"Scenes: {len(scenes)} | Type: {pkg['episodeType']} | Intro: {pkg['introStyle']} "
        f"| Outro: {pkg['outroStyle']} ({pkg['endScreenLayout']}) | Preset: {title_style.preset} "
        f"| Audio: {audio_mode} | Encoder: {enc_label}"
    )

    with tempfile.TemporaryDirectory(prefix=f"flowstory_{ep_id}_") as tmp_str:
        tmp = Path(tmp_str)
        clip_paths: list[Path] = []
        voice_tracks: list[tuple[float, Path]] = []
        mood_spans: list[tuple[float, float, str]] = []
        speech_spans: list[tuple[float, float]] = []
        srt_cues: list[tuple[float, float, str]] = []
        cursor = 0.0

        # Step 1: Intro (Cold Open is OFF by default; title treatment is decoupled)
        if pkg["coldOpenEnabled"]:
            tease_shots, hook_voice_sc = select_cold_open_scenes(scenes, ep_data)
            hook_audio = project_dir / hook_voice_sc["audio"]
            hook_dur = probe_duration(hook_audio)
            tease_total = hook_dur + 0.55
            shot_dur = tease_total / len(tease_shots)

            print(f"[1/5] Rendering Opt-In Cold Open ({tease_total:.2f}s)...")
            voice_tracks.append((0.20, hook_audio))
            speech_spans.append((0.20, 0.20 + hook_dur))
            srt_cues.append((0.20, 0.20 + hook_dur, hook_voice_sc.get("text") or hook_voice_sc.get("speechText", "")))
            mood_spans.append((0.0, tease_total, "cold"))
            try:
                for idx, sh in enumerate(tease_shots):
                    cpath = tmp / f"clip_cold_{idx:02d}.mp4"
                    render_image_clip(
                        project_dir / sh["image"], cpath, shot_dur, "zoom-in",
                        width, height, fps, upscale_w, inter_enc,
                        fade_in=0.25 if idx == 0 else 0.0,
                        use_gpu_shader=use_gpu_shader,
                    )
                    clip_paths.append(cpath)
            finally:
                _release_gl_pipeline()
            cursor += tease_total

        if pkg["introStyle"] == "micro_sting":
            sting_dur = pkg["microStingSec"]
            print(f"[1/5] Rendering Atmospheric Micro-Sting ({sting_dur:.2f}s, preset={title_style.preset})...")
            sting_clip = tmp / "clip_title.mp4"
            try:
                render_micro_sting_clip(
                    project_dir / scenes[0]["image"] if scenes else None,
                    sting_clip, series_title, season_num, ep_num, ep_title, title_style,
                    width, height, fps, upscale_w, inter_enc,
                    dur_s=sting_dur, is_pilot=(pkg["episodeType"] == "pilot"),
                    use_gpu_shader=use_gpu_shader,
                )
            finally:
                _release_gl_pipeline()
            clip_paths.append(sting_clip)
            mood_spans.append((cursor, cursor + sting_dur, scenes[0].get("mood", "cold") if scenes else "cold"))
            cursor += sting_dur
        else:
            print(f"[1/5] Intro style: {pkg['introStyle']} (0.0s pre-roll; Scene 1 starts immediately).")

        scene1_overlays: list[AnimatedLayer] | None = None
        if pkg["introStyle"] == "title_over_scene1":
            scene1_overlays = build_title_overlay_layers(
                series_title, ep_num, ep_title, title_style,
                width=width, height=height,
                position=pkg["overlayPosition"],
                is_pilot=(pkg["episodeType"] == "pilot"),
            )

        eff_workers = min(workers, 2) if use_gpu_shader else workers
        motion_label = f"OpenGL 3.3 GPU ({gl_renderer})" if use_gpu_shader else ("PyTorch CPU bicubic" if _torch is not None else "NumPy CPU bilinear")
        print(f"[2/5] Rendering {len(scenes)} zero-jitter {height}p scenes ({motion_label}, {eff_workers} worker(s))...")
        scene_jobs: list[tuple[int, Path, Path, float, str, float, float, str, list[AnimatedLayer] | None, float, float]] = []
        prev_mood: str | None = None
        for idx, sc in enumerate(scenes):
            sc_num = int(sc["scene"])
            mood = sc.get("mood", "cold")
            camera = sc.get("camera", "zoom-in")
            aud_path = project_dir / sc["audio"]
            aud_dur = probe_duration(aud_path)
            lead_in = 0.22
            is_last = idx == len(scenes) - 1
            if is_last:
                if pkg["outroStyle"] == "smash_black_endscreen":
                    tail_pad = 0.55
                elif pkg["outroStyle"] in {"linger_endscreen", "finale_credits"}:
                    tail_pad = max(0.90, pkg["landingSec"])
                else:
                    tail_pad = 0.85
            else:
                tail_pad = 0.40
            scene_dur = lead_in + aud_dur + tail_pad

            fade_in = 0.35 if (idx == 0 or (prev_mood is not None and prev_mood != mood)) else 0.0
            next_mood = scenes[idx + 1].get("mood", "cold") if not is_last else mood
            if is_last:
                fade_out = 0.0 if pkg["outroStyle"] == "smash_black_endscreen" else 0.45
            else:
                fade_out = 0.30 if next_mood != mood else 0.0

            ov = scene1_overlays if idx == 0 else None
            ov_start = 0.35 if ov else 0.0
            ov_dur = min(pkg["overlayDurationSec"], max(1.8, scene_dur - 0.55)) if ov else 0.0

            cpath = tmp / f"clip_sc_{sc_num:02d}.mp4"
            clip_paths.append(cpath)
            scene_jobs.append((sc_num, project_dir / sc["image"], cpath, scene_dur, camera, fade_in, fade_out, mood, ov, ov_start, ov_dur))

            voice_start = cursor + lead_in
            voice_tracks.append((voice_start, aud_path))
            speech_spans.append((voice_start, voice_start + aud_dur))
            srt_cues.append((voice_start, voice_start + aud_dur, sc.get("text") or sc.get("speechText", "")))
            if mood_spans and mood_spans[-1][2] == mood and abs(mood_spans[-1][1] - cursor) < 0.05:
                mood_spans[-1] = (mood_spans[-1][0], cursor + scene_dur, mood)
            else:
                mood_spans.append((cursor, cursor + scene_dur, mood))
            cursor += scene_dur
            prev_mood = mood

        if not use_gpu_shader and _torch is not None:
            _torch.set_num_threads(max(1, (os.cpu_count() or 4) // max(1, eff_workers)))

        job_q: queue.Queue = queue.Queue()
        for job in scene_jobs:
            job_q.put(job)
        worker_errors: list[BaseException] = []
        err_lock = threading.Lock()

        def _scene_worker() -> None:
            try:
                while True:
                    try:
                        sc_n, img_p, out_p, dur, cam, fi, fo, md, ov, ov_st, ov_du = job_q.get_nowait()
                    except queue.Empty:
                        break
                    try:
                        render_image_clip(
                            img_p, out_p, dur, cam, width, height, fps, upscale_w, inter_enc, fi, fo, use_gpu_shader,
                            overlays=ov, overlay_start_s=ov_st, overlay_dur_s=ov_du,
                        )
                        print(f"  Scene {sc_n:02d}/{len(scenes)} done ({dur:.1f}s, {cam}, {md})")
                    finally:
                        job_q.task_done()
            except BaseException as exc:
                with err_lock:
                    worker_errors.append(exc)
            finally:
                # Guarantee each worker releases its thread-local OpenGL context on its owning thread
                _release_gl_pipeline()

        threads = [threading.Thread(target=_scene_worker, daemon=True) for _ in range(eff_workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        if worker_errors:
            raise worker_errors[0]

        # Step 3: Two-Beat Outro (Beat 1 Narrative Landing + Beat 2 Living YouTube End Screen)
        if pkg["outroStyle"] == "smash_black_endscreen":
            land_dur = pkg["landingSec"]
            print(f"[3/5] Rendering Two-Beat Outro: Smash-Black ({land_dur:.1f}s) + End Screen ({pkg['endScreenSec']:.1f}s)...")
            black_clip = tmp / "clip_end_landing.mp4"
            render_smash_black_clip(black_clip, title_style, width, height, fps, inter_enc, dur_s=land_dur)
            clip_paths.append(black_clip)
            mood_spans.append((cursor, cursor + land_dur, "cold"))
            cursor += land_dur

        if pkg["outroStyle"] != "hard_cut":
            end_dur = pkg["endScreenSec"]
            if pkg["outroStyle"] != "smash_black_endscreen":
                print(f"[3/5] Rendering Living YouTube End Screen ({end_dur:.1f}s, layout={pkg['endScreenLayout']}, bg={pkg['backgroundMotion']})...")
            end_clip = tmp / "clip_end.mp4"
            try:
                render_end_screen_clip(
                    project_dir / scenes[-1]["image"], end_clip,
                    series_title=series_title,
                    season_num=season_num,
                    next_ep_number=next_ep_num,
                    next_ep_title=next_ep_title,
                    style=title_style,
                    width=width, height=height, fps=fps, upscale_w=upscale_w, enc_args=inter_enc,
                    dur_s=end_dur,
                    layout=pkg["endScreenLayout"],
                    episode_type=pkg["episodeType"],
                    background_motion=pkg["backgroundMotion"],
                    headline_text=pkg["headlineText"],
                    cta_text=pkg["ctaText"],
                    show_next_episode=pkg["showNextEpisode"],
                    use_gpu_shader=use_gpu_shader,
                )
            finally:
                _release_gl_pipeline()
            clip_paths.append(end_clip)
            mood_spans.append((cursor, cursor + end_dur, "cold"))
            total_dur = cursor + end_dur
        else:
            print("[3/5] Outro style: hard_cut (no End Screen).")
            total_dur = cursor

        print("[4/5] Concatenating video & mixing broadcast audio...")
        concat_txt = tmp / "concat.txt"
        concat_txt.write_text("\n".join(f"file '{p.as_posix()}'" for p in clip_paths), encoding="utf-8")
        video_only = tmp / "video_only.mp4"
        run_cmd(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_txt), "-c", "copy", str(video_only)])

        voice_wav = tmp / "voice.wav"
        voice_cmd = ["ffmpeg", "-y"]
        filter_parts, mix_labels = [], []
        for i, (t_start, vpath) in enumerate(voice_tracks):
            voice_cmd.extend(["-i", str(vpath)])
            delay_ms = int(round(t_start * 1000))
            filter_parts.append(
                f"[{i}:a]aformat=sample_rates={SAMPLE_RATE}:channel_layouts=stereo,"
                f"adelay={delay_ms}|{delay_ms}[v{i}]"
            )
            mix_labels.append(f"[v{i}]")
        filter_parts.append(
            f"{''.join(mix_labels)}amix=inputs={len(voice_tracks)}:duration=longest:normalize=0,"
            f"apad=whole_dur={total_dur:.3f}[vout]"
        )
        fc_script = tmp / "voice_fc.txt"
        fc_script.write_text(";\n".join(filter_parts), encoding="utf-8")
        voice_cmd.extend(["-filter_complex_script", str(fc_script), "-map", "[vout]", "-c:a", "pcm_s16le", str(voice_wav)])
        run_cmd(voice_cmd)

        premix_wav = tmp / "premix.wav"
        if audio_mode == "narration_only":
            run_cmd(
                [
                    "ffmpeg", "-y", "-i", str(voice_wav),
                    "-filter_complex", f"[0:a]highpass=f=75,acompressor=threshold=-18dB:ratio=2.5:attack=10:release=120,atrim=0:{total_dur:.3f}[mix]",
                    "-map", "[mix]", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le", str(premix_wav),
                ]
            )
        else:
            music_wav = tmp / "music.wav"
            synthesize_music_bed(total_dur, mood_spans, speech_spans, music_wav)
            mix_fc = (
                "[0:a]highpass=f=75,acompressor=threshold=-18dB:ratio=2.5:attack=10:release=120[vo];"
                "[1:a]lowpass=f=1400,equalizer=f=2000:t=q:w=1.2:g=-4.5,volume=0.35[mus];"
                f"[vo][mus]amix=inputs=2:duration=longest:normalize=0,atrim=0:{total_dur:.3f}[mix]"
            )
            run_cmd(
                [
                    "ffmpeg", "-y", "-i", str(voice_wav), "-i", str(music_wav),
                    "-filter_complex", mix_fc, "-map", "[mix]", "-ar", str(SAMPLE_RATE),
                    "-c:a", "pcm_s16le", str(premix_wav),
                ]
            )

        print("[5/5] Mastering audio to -14 LUFS & muxing final YouTube MP4...")
        p1 = run_cmd(
            ["ffmpeg", "-y", "-i", str(premix_wav), "-af", "loudnorm=I=-14:TP=-1.0:LRA=11:print_format=json", "-f", "null", "-"],
            capture=True,
        )
        m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", p1.stderr, re.DOTALL)
        if m:
            st = json.loads(m.group(0))
            loud_filter = (
                f"loudnorm=I=-14:TP=-1.0:LRA=11:linear=true:"
                f"measured_I={st['input_i']}:measured_TP={st['input_tp']}:"
                f"measured_LRA={st['input_lra']}:measured_thresh={st['input_thresh']}:"
                f"offset={st['target_offset']}"
            )
        else:
            loud_filter = "loudnorm=I=-14:TP=-1.0:LRA=11"

        run_cmd(
            [
                "ffmpeg", "-y", "-i", str(video_only), "-i", str(premix_wav),
                "-map", "0:v:0", "-map", "1:a:0",
                *final_enc,
                "-pix_fmt", "yuv420p", "-colorspace", "bt709", "-color_primaries", "bt709",
                "-color_trc", "bt709", "-color_range", "tv",
                "-af", f"{loud_filter},alimiter=limit=0.88:attack=2:release=40:level=disabled",
                "-ar", str(SAMPLE_RATE), "-c:a", "aac", "-b:a", "192k",
                "-movflags", "+faststart", "-t", f"{total_dur:.3f}", str(out_mp4),
            ]
        )
        write_srt(srt_cues, out_srt)

    size_mb = out_mp4.stat().st_size / (1024 * 1024)
    print(f"\nDONE! YouTube package ready:\n  Video: {out_mp4} ({size_mb:.1f} MB, {total_dur:.1f}s)\n  SRT:   {out_srt}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Export a Google Flow Story Studio episode to YouTube MP4 + SRT")
    parser.add_argument("project_dir", help="Path to project directory containing story_config.json")
    parser.add_argument("episode", help="Episode ID, e.g. ep01")
    parser.add_argument("--no-cold-open", action="store_true", help="Disable cold-open tease (default)")
    parser.add_argument("--cold-open", action="store_true", help="Opt in to legacy cold-open tease")
    parser.add_argument(
        "--intro-style",
        choices=["title_over_scene1", "cold_start", "micro_sting"],
        default=None,
        help="Override intro style (default: micro_sting on pilot/standalone, title_over_scene1 on Ep 02+)",
    )
    parser.add_argument(
        "--outro-style",
        choices=["linger_endscreen", "smash_black_endscreen", "finale_credits", "hard_cut"],
        default=None,
        help="Override outro style (default: derived from episodeType)",
    )
    parser.add_argument(
        "--title-preset",
        choices=sorted(TITLE_PRESETS.keys()),
        default=None,
        help="Override typography/mood preset for titles and end screen",
    )
    parser.add_argument("--audio-mode", choices=["gentle_music", "narration_only"], default=None)
    parser.add_argument("--encoder", choices=["auto", "amf", "nvenc", "qsv", "videotoolbox", "cpu"], default="auto")
    parser.add_argument("--workers", type=int, default=4, help="Parallel scene rendering workers (default: 4)")
    parser.add_argument("--test-scene", type=int, default=0, help="Render only a single scene N as a quick smooth-motion test clip")
    parser.add_argument("--skip-gates", action="store_true", help="Bypass fail-closed gate_status.json check (dev testing only)")
    args = parser.parse_args()
    project_dir = Path(args.project_dir).resolve()
    if args.test_scene > 0:
        cfg = json.loads((project_dir / "story_config.json").read_text(encoding="utf-8-sig"))
        ep = json.loads((project_dir / "episodes" / args.episode / "episode.json").read_text(encoding="utf-8-sig"))
        vid = cfg.get("video", {})
        width, height, fps = int(vid.get("width", 1920)), int(vid.get("height", 1080)), int(vid.get("fps", 30))
        sc = next((s for s in ep["scenes"] if int(s["scene"]) == args.test_scene), None)
        if sc is None:
            print(f"[ERROR] Scene {args.test_scene} not found in {args.episode}")
            sys.exit(2)
        enc_label, _, final_enc = detect_video_encoder(args.encoder)
        out_test = project_dir / "exports" / f"TEST_{args.episode}_scene_{args.test_scene:02d}_subpixel.mp4"
        out_test.parent.mkdir(parents=True, exist_ok=True)
        cam = sc.get("camera", "zoom-in")
        gl_renderer = _probe_gl_renderer()
        use_gpu_shader = gl_renderer is not None
        engine = (
            f"OpenGL 3.3 GPU ({gl_renderer})"
            if use_gpu_shader
            else ("PyTorch float32 bicubic" if _torch is not None else ("NumPy float32 bilinear" if _np is not None else "FFmpeg zoompan fallback"))
        )
        print(f"Rendering 5.0s test clip ({engine} -> {enc_label}, camera={cam})...")
        try:
            render_image_clip(
                project_dir / sc["image"], out_test, 5.0, cam, width, height, fps, 3840, final_enc,
                use_gpu_shader=use_gpu_shader,
            )
        finally:
            _release_gl_pipeline()
        print(f"DONE! Test clip: {out_test}")
        return
    co_override = True if args.cold_open else (False if args.no_cold_open else None)
    export_episode(
        project_dir, args.episode, co_override, args.audio_mode, args.encoder, args.workers, args.skip_gates,
        intro_style_override=args.intro_style,
        outro_style_override=args.outro_style,
        title_preset_override=args.title_preset,
    )


if __name__ == "__main__":
    main()
